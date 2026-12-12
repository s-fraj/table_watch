import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

import jwt

from .config import SECRET, TOKEN_HOURS


def hash_pw(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return salt.hex() + "$" + dk.hex()


def verify_pw(password: str, stored: str) -> bool:
    try:
        salt_hex, dk_hex = stored.split("$")
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 200_000)
    return hmac.compare_digest(dk.hex(), dk_hex)


_DUMMY = hash_pw("dummy-password-for-timing")


def burn_time(password: str) -> None:
    """Spend the same time as a real check so 'unknown email' isn't distinguishable by speed."""
    verify_pw(password, _DUMMY)


def make_token(user, kind: str = "access", minutes: int | None = None) -> str:
    exp = datetime.now(timezone.utc) + (timedelta(minutes=minutes) if minutes else timedelta(hours=TOKEN_HOURS))
    return jwt.encode({"sub": str(user.id), "v": user.token_version or 0, "k": kind, "exp": exp}, SECRET, algorithm="HS256")


def decode_token(token: str, kind: str = "access") -> tuple[int, int] | None:
    """Returns (user_id, token_version) or None."""
    try:
        d = jwt.decode(token, SECRET, algorithms=["HS256"])
        if d.get("k", "access") != kind:
            return None
        return int(d["sub"]), int(d.get("v", 0))
    except Exception:
        return None


def new_one_time_token() -> tuple[str, str]:
    """(token to e-mail, hash to store)."""
    t = secrets.token_urlsafe(32)
    return t, hashlib.sha256(t.encode()).hexdigest()


def hash_token(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()
