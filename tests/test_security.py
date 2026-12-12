import re
import time

import pytest
from fastapi.testclient import TestClient

from app import config, ratelimit, totp
from app.db import Base, engine
from app.main import app


@pytest.fixture()
def c():
    Base.metadata.drop_all(engine)
    for f in (config.DATA_DIR / "outbox").glob("*") if (config.DATA_DIR / "outbox").exists() else []:
        f.unlink()
    with TestClient(app) as client:
        yield client


def mails():
    d = config.DATA_DIR / "outbox"
    return sorted(d.glob("*.txt"), key=lambda f: f.stat().st_mtime_ns) if d.exists() else []


def last_link(kind):
    for f in reversed(mails()):
        m = re.search(rf"#/{kind}\?token=([\w-]+)", f.read_text())
        if m:
            return m.group(1)


def reg(c, email="o@x.com", pw="password1"):
    r = c.post("/api/auth/register", json={"restaurant": "R", "email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_email_verification_flow(c):
    h = reg(c)
    assert c.get("/api/auth/me", headers=h).json()["email_verified"] is False
    tok = last_link("verify")
    assert c.post("/api/auth/verify", json={"token": "nonsense"}).status_code == 400
    assert c.post("/api/auth/verify", json={"token": tok}).status_code == 200
    assert c.get("/api/auth/me", headers=h).json()["email_verified"] is True
    assert c.post("/api/auth/verify", json={"token": tok}).status_code == 400   # single use


def test_password_reset_flow_and_old_sessions_die(c):
    h = reg(c)
    assert c.post("/api/auth/forgot", json={"email": "nobody@x.com"}).status_code == 200   # no leak
    assert len(mails()) == 1                                                                # only the verify mail
    assert c.post("/api/auth/forgot", json={"email": "o@x.com"}).status_code == 200
    tok = last_link("reset")
    assert c.post("/api/auth/reset", json={"token": tok, "password": "short"}).status_code == 422
    assert c.post("/api/auth/reset", json={"token": tok, "password": "brand-new-pass"}).status_code == 200
    assert c.post("/api/auth/reset", json={"token": tok, "password": "again-again-1"}).status_code == 400
    assert c.get("/api/auth/me", headers=h).status_code == 401                              # old token revoked
    assert c.post("/api/auth/login", json={"email": "o@x.com", "password": "password1"}).status_code == 401
    assert c.post("/api/auth/login", json={"email": "o@x.com", "password": "brand-new-pass"}).status_code == 200


def test_lockout_after_repeated_wrong_passwords_and_reset_unlocks(c):
    reg(c)
    for _ in range(config.LOCK_AFTER):
        assert c.post("/api/auth/login", json={"email": "o@x.com", "password": "wrong-wrong"}).status_code == 401
        ratelimit.reset()    # isolate the lockout from the rate limiter
    r = c.post("/api/auth/login", json={"email": "o@x.com", "password": "password1"})
    assert r.status_code == 423 and "locked" in r.json()["detail"]    # even the right password is refused
    c.post("/api/auth/forgot", json={"email": "o@x.com"})
    c.post("/api/auth/reset", json={"token": last_link("reset"), "password": "fresh-pass-99"})
    assert c.post("/api/auth/login", json={"email": "o@x.com", "password": "fresh-pass-99"}).status_code == 200


def test_login_rate_limit(c):
    reg(c)
    codes = [c.post("/api/auth/login", json={"email": "o@x.com", "password": "bad-bad-bad"}).status_code for _ in range(18)]
    assert 429 in codes and codes[0] == 401


def test_register_rate_limit_and_password_rules(c):
    assert c.post("/api/auth/register", json={"restaurant": "R", "email": "abc@x.com", "password": "abc@x.com"}).status_code == 422
    codes = [c.post("/api/auth/register", json={"restaurant": "R", "email": f"u{i}@x.com", "password": "password1"}).status_code for i in range(12)]
    assert codes.count(200) == 9 and 429 in codes     # the rejected attempt above used one of the 10 slots


def test_two_factor_login_and_recovery_codes(c):
    h = reg(c)
    s = c.post("/api/auth/2fa/setup", headers=h).json()
    assert s["secret"] and s["uri"].startswith("otpauth://totp/") and (s["qr_svg"] or "").startswith("<svg")
    assert c.post("/api/auth/2fa/enable", headers=h, json={"code": "000000"}).status_code == 400
    codes = c.post("/api/auth/2fa/enable", headers=h, json={"code": totp.now_code(s["secret"])}).json()["recovery_codes"]
    assert len(codes) == 8
    r = c.post("/api/auth/login", json={"email": "o@x.com", "password": "password1"}).json()
    assert r["mfa_required"] and "token" not in r
    assert c.post("/api/auth/mfa", json={"mfa_token": r["mfa_token"], "code": "123456"}).status_code == 401
    ok = c.post("/api/auth/mfa", json={"mfa_token": r["mfa_token"], "code": totp.now_code(s["secret"])})
    assert ok.status_code == 200 and ok.json()["user"]["totp_enabled"]
    # the half-signed-in token is useless as a real session
    assert c.get("/api/auth/me", headers={"Authorization": "Bearer " + r["mfa_token"]}).status_code == 401
    # recovery code: works once
    r2 = c.post("/api/auth/login", json={"email": "o@x.com", "password": "password1"}).json()
    assert c.post("/api/auth/mfa", json={"mfa_token": r2["mfa_token"], "code": codes[0]}).status_code == 200
    r3 = c.post("/api/auth/login", json={"email": "o@x.com", "password": "password1"}).json()
    assert c.post("/api/auth/mfa", json={"mfa_token": r3["mfa_token"], "code": codes[0]}).status_code == 401
    # disabling needs password AND a code
    assert c.post("/api/auth/2fa/disable", headers=h, json={"password": "password1", "code": "000000"}).status_code == 403
    assert c.post("/api/auth/2fa/disable", headers=h, json={"password": "password1", "code": totp.now_code(s["secret"])}).status_code == 200


def test_totp_matches_rfc6238_vector():
    import base64
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp.now_code(secret, at=59) == "287082" and totp.now_code(secret, at=1111111109) == "081804"
    assert totp.verify(secret, "287082", at=59) and not totp.verify(secret, "287082", at=59 + 120)


def test_change_password_signs_out_other_devices_not_this_one(c):
    h = reg(c)
    r = c.post("/api/auth/password", headers=h, json={"current": "password1", "new": "another-pass-2"})
    assert r.status_code == 200
    assert c.get("/api/auth/me", headers=h).status_code == 401
    assert c.get("/api/auth/me", headers={"Authorization": "Bearer " + r.json()["token"]}).status_code == 200
    assert c.post("/api/auth/password", headers={"Authorization": "Bearer " + r.json()["token"]},
                  json={"current": "wrong", "new": "whatever-123"}).status_code == 403
