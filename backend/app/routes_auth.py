"""Sign-up, sign-in, e-mail verification, password reset, lockout, rate limits and two-factor login."""
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, config, mailer, ratelimit, totp
from .db import get_db
from .deps import current_user
from .models import AuthToken, Location, Org, User, utcnow
from .security import (burn_time, decode_token, hash_pw, hash_token, make_token,
                       new_one_time_token, verify_pw)

router = APIRouter(prefix="/api/auth")

import re
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def user_json(db: Session, u: User) -> dict:
    from .models import UserLocation
    org = db.get(Org, u.org_id)
    if u.role == "owner":
        loc_ids = list(db.scalars(select(Location.id).where(Location.org_id == u.org_id)))
    else:
        loc_ids = list(db.scalars(select(UserLocation.location_id).where(UserLocation.user_id == u.id)))
    return {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "org": org.name if org else "",
            "location_ids": loc_ids, "email_verified": bool(u.email_verified), "totp_enabled": bool(u.totp_enabled),
            "mfa_recommended": u.role == "owner" and not u.totp_enabled}


def _base(request: Request) -> str:
    return config.PUBLIC_URL or str(request.base_url).rstrip("/")


def _issue(db: Session, user: User, purpose: str, hours: float) -> str:
    raw, h = new_one_time_token()
    db.add(AuthToken(user_id=user.id, purpose=purpose, token_hash=h, expires_at=utcnow() + timedelta(hours=hours)))
    return raw


def _send_verification(db: Session, user: User, request: Request) -> None:
    raw = _issue(db, user, "verify", 48)
    mailer.send_mail(user.email, "Confirm your TableWatch e-mail",
                     f"Hello {user.name or ''},\n\nConfirm your e-mail address:\n{_base(request)}/#/verify?token={raw}\n\n"
                     "The link works for 48 hours. If you didn't create an account, ignore this message.")


class RegisterIn(BaseModel):
    restaurant: str = Field(min_length=1, max_length=120)
    name: str = Field(default="", max_length=120)
    email: str = Field(max_length=200)
    password: str = Field(min_length=8, max_length=200)


class LoginIn(BaseModel):
    email: str
    password: str


@router.post("/register")
def register(body: RegisterIn, request: Request, db: Session = Depends(get_db)):
    ratelimit.hit(f"reg:{ratelimit.client_ip(request)}", 10, 3600)
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(422, "Invalid email")
    if body.password.lower() == email:
        raise HTTPException(422, "Password must not be your e-mail address")
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "Email already registered")
    org = Org(name=body.restaurant.strip())
    db.add(org)
    db.flush()
    user = User(org_id=org.id, email=email, name=body.name, pw_hash=hash_pw(body.password), role="owner")
    db.add(user)
    db.add(Location(org_id=org.id, name=body.restaurant.strip()))
    db.flush()
    _send_verification(db, user, request)
    audit.log(db, org.id, "auth.register", actor=audit.actor_of(user), ip=ratelimit.client_ip(request))
    db.commit()
    return {"token": make_token(user), "user": user_json(db, user)}


@router.post("/login")
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    ip = ratelimit.client_ip(request)
    email = body.email.strip().lower()
    ratelimit.hit(f"login-ip:{ip}", 30, 300)
    ratelimit.hit(f"login-email:{email}", 15, 900)
    user = db.scalar(select(User).where(User.email == email))
    now = utcnow()
    if user and user.locked_until and user.locked_until > now:
        mins = int((user.locked_until - now).total_seconds() // 60) + 1
        raise HTTPException(423, f"Too many wrong passwords. Account locked for about {mins} more minutes. "
                                 "You can reset your password by e-mail.")
    if not user or not verify_pw(body.password, user.pw_hash):
        if not user:
            burn_time(body.password)
        else:
            user.failed_logins = (user.failed_logins or 0) + 1
            if user.failed_logins >= config.LOCK_AFTER:
                user.locked_until, user.failed_logins = now + timedelta(minutes=config.LOCK_MINUTES), 0
                audit.log(db, user.org_id, "auth.locked", actor=audit.actor_of(user), ip=ip)
            audit.log(db, user.org_id, "auth.login_failed", actor=audit.actor_of(user), ip=ip)
            db.commit()
        raise HTTPException(401, "Wrong email or password")
    user.failed_logins, user.locked_until = 0, None
    if user.totp_enabled:
        db.commit()
        return {"mfa_required": True, "mfa_token": make_token(user, "mfa", minutes=5)}
    audit.log(db, user.org_id, "auth.login", actor=audit.actor_of(user), ip=ip)
    db.commit()
    return {"token": make_token(user), "user": user_json(db, user)}


class MfaIn(BaseModel):
    mfa_token: str
    code: str


@router.post("/mfa")
def mfa(body: MfaIn, request: Request, db: Session = Depends(get_db)):
    d = decode_token(body.mfa_token, "mfa")
    if not d:
        raise HTTPException(401, "Sign-in expired. Start again.")
    ratelimit.hit(f"mfa:{d[0]}", 10, 600)
    user = db.get(User, d[0])
    if not user or (user.token_version or 0) != d[1] or not user.totp_enabled:
        raise HTTPException(401, "Sign-in expired. Start again.")
    code = body.code.strip()
    ok = totp.verify(user.totp_secret, code)
    if not ok:  # a one-time recovery code works too, once
        h = totp.hash_code(code)
        codes = list(user.recovery_codes or [])
        if h in codes:
            codes.remove(h)
            user.recovery_codes = codes
            ok = True
            audit.log(db, user.org_id, "auth.recovery_code_used", actor=audit.actor_of(user), ip=ratelimit.client_ip(request))
    if not ok:
        audit.log(db, user.org_id, "auth.mfa_failed", actor=audit.actor_of(user), ip=ratelimit.client_ip(request))
        db.commit()
        raise HTTPException(401, "That code is not right")
    audit.log(db, user.org_id, "auth.login", actor=audit.actor_of(user) + " (2fa)", ip=ratelimit.client_ip(request))
    db.commit()
    return {"token": make_token(user), "user": user_json(db, user)}


@router.get("/me")
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return user_json(db, user)


# ---- e-mail verification
class TokenIn(BaseModel):
    token: str


def _consume(db: Session, raw: str, purpose: str) -> User:
    t = db.scalar(select(AuthToken).where(AuthToken.token_hash == hash_token(raw), AuthToken.purpose == purpose))
    if not t or t.used_at or t.expires_at < utcnow():
        raise HTTPException(400, "This link is invalid or has expired. Request a new one.")
    t.used_at = utcnow()
    return db.get(User, t.user_id)


@router.post("/verify")
def verify_email(body: TokenIn, db: Session = Depends(get_db)):
    user = _consume(db, body.token, "verify")
    user.email_verified = True
    audit.log(db, user.org_id, "auth.email_verified", actor=audit.actor_of(user))
    db.commit()
    return {"ok": True}


@router.post("/resend-verification")
def resend(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ratelimit.hit(f"resend:{user.id}", 3, 3600)
    if not user.email_verified:
        _send_verification(db, user, request)
        db.commit()
    return {"ok": True}


# ---- password reset
class ForgotIn(BaseModel):
    email: str


@router.post("/forgot")
def forgot(body: ForgotIn, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    ratelimit.hit(f"forgot-ip:{ratelimit.client_ip(request)}", 10, 3600)
    ratelimit.hit(f"forgot-email:{email}", 3, 3600)
    user = db.scalar(select(User).where(User.email == email))
    if user:  # same answer either way: don't reveal which e-mails have accounts
        raw = _issue(db, user, "reset", 1)
        mailer.send_mail(user.email, "Reset your TableWatch password",
                         f"Reset your password (valid for 1 hour):\n{_base(request)}/#/reset?token={raw}\n\n"
                         "If you didn't ask for this, ignore this message - your password is unchanged.")
        audit.log(db, user.org_id, "auth.reset_requested", actor=audit.actor_of(user), ip=ratelimit.client_ip(request))
        db.commit()
    return {"ok": True}


class ResetIn(BaseModel):
    token: str
    password: str = Field(min_length=8, max_length=200)


@router.post("/reset")
def reset(body: ResetIn, request: Request, db: Session = Depends(get_db)):
    ratelimit.hit(f"reset:{ratelimit.client_ip(request)}", 10, 3600)
    user = _consume(db, body.token, "reset")
    user.pw_hash = hash_pw(body.password)
    user.token_version = (user.token_version or 0) + 1   # every old session ends
    user.failed_logins, user.locked_until = 0, None
    user.email_verified = True                           # they proved they own the mailbox
    audit.log(db, user.org_id, "auth.password_reset", actor=audit.actor_of(user), ip=ratelimit.client_ip(request))
    db.commit()
    return {"ok": True}


class PasswordIn(BaseModel):
    current: str
    new: str = Field(min_length=8, max_length=200)


@router.post("/password")
def change_password(body: PasswordIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ratelimit.hit(f"chpw:{user.id}", 10, 900)
    if not verify_pw(body.current, user.pw_hash):
        raise HTTPException(403, "Current password is wrong")
    user.pw_hash = hash_pw(body.new)
    user.token_version = (user.token_version or 0) + 1
    audit.log(db, user.org_id, "auth.password_changed", actor=audit.actor_of(user), ip=ratelimit.client_ip(request))
    db.commit()
    return {"token": make_token(user)}   # this device stays signed in; all others are signed out


@router.post("/logout-all")
def logout_all(user: User = Depends(current_user), db: Session = Depends(get_db)):
    user.token_version = (user.token_version or 0) + 1
    audit.log(db, user.org_id, "auth.logout_all", actor=audit.actor_of(user))
    db.commit()
    return {"ok": True}


# ---- two-factor
@router.post("/2fa/setup")
def setup_2fa(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.totp_enabled:
        raise HTTPException(409, "Two-factor is already on")
    user.totp_secret = totp.new_secret()
    db.commit()
    u = totp.uri(user.totp_secret, user.email)
    return {"secret": user.totp_secret, "uri": u, "qr_svg": totp.qr_svg(u)}


class CodeIn(BaseModel):
    code: str


@router.post("/2fa/enable")
def enable_2fa(body: CodeIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ratelimit.hit(f"2fa-enable:{user.id}", 10, 600)
    if not user.totp_secret or user.totp_enabled:
        raise HTTPException(409, "Start the setup first")
    if not totp.verify(user.totp_secret, body.code):
        raise HTTPException(400, "That code is not right. Check the time on your phone and try again.")
    codes = totp.new_recovery_codes()
    user.totp_enabled, user.recovery_codes = True, [totp.hash_code(c) for c in codes]
    audit.log(db, user.org_id, "auth.2fa_enabled", actor=audit.actor_of(user))
    db.commit()
    return {"recovery_codes": codes}   # shown once


class DisableIn(BaseModel):
    password: str
    code: str


@router.post("/2fa/disable")
def disable_2fa(body: DisableIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ratelimit.hit(f"2fa-disable:{user.id}", 10, 600)
    if not verify_pw(body.password, user.pw_hash) or not (
            totp.verify(user.totp_secret or "", body.code) or totp.hash_code(body.code) in (user.recovery_codes or [])):
        raise HTTPException(403, "Password or code is wrong")
    user.totp_enabled, user.totp_secret, user.recovery_codes = False, None, None
    audit.log(db, user.org_id, "auth.2fa_disabled", actor=audit.actor_of(user))
    db.commit()
    return {"ok": True}
