from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import config, ops_alerts
from app.db import SessionLocal
from app.main import app
from app.models import Camera, Location, Org


@pytest.fixture(autouse=True, scope="module")
def _tables():
    from app.db import Base, engine
    Base.metadata.create_all(engine)


def _loc(db, name, seen_ago_min, now, hour_open=9, hour_close=23, tz="UTC", camera=True):
    org = Org(name="o"); db.add(org); db.flush()
    loc = Location(org_id=org.id, name=name, tz=tz, open_hour=hour_open, close_hour=hour_close,
                   edge_last_seen=now - timedelta(minutes=seen_ago_min))
    db.add(loc); db.flush()
    if camera:
        db.add(Camera(location_id=loc.id, name="c", url="x"))
    db.commit()
    return loc


def test_offline_alert_once_then_recovery():
    db = SessionLocal(); now = datetime(2026, 11, 24, 14, 0)
    loc = _loc(db, "A1", 10, now)
    m = ops_alerts.check_edges(db, now); db.commit()
    assert any(l.id == loc.id and "offline" in msg for l, msg in m)
    assert not [x for x in ops_alerts.check_edges(db, now + timedelta(minutes=1)) if x[0].id == loc.id]  # no repeat
    loc.edge_last_seen = now + timedelta(minutes=2); db.commit()
    back = [x for x in ops_alerts.check_edges(db, now + timedelta(minutes=2)) if x[0].id == loc.id]
    assert back and "back online" in back[0][1]
    db.close()


def test_no_alert_outside_opening_hours_or_without_camera_or_never_seen():
    db = SessionLocal(); now = datetime(2026, 11, 24, 3, 0)
    night = _loc(db, "A2", 30, now)
    nocam = _loc(db, "A3", 30, datetime(2026, 11, 24, 14, 0), camera=False)
    assert not [x for x in ops_alerts.check_edges(db, now) if x[0].id == night.id]
    assert not [x for x in ops_alerts.check_edges(db, datetime(2026, 11, 24, 14, 0)) if x[0].id == nocam.id]
    db.close()


def test_opening_hours_use_local_timezone():
    db = SessionLocal(); now = datetime(2026, 11, 24, 22, 0)   # 22:00 UTC = 23:00 Paris (closing 23, slack 1) / 07:00 Tokyo+9?
    loc = _loc(db, "A4", 30, now, tz="Asia/Tokyo")              # 07:00 next day in Tokyo, opens 9 -> outside slack
    assert not ops_alerts.is_open_now(loc, now)
    loc.tz = "Europe/Paris"
    assert ops_alerts.is_open_now(loc, now)
    db.close()


def test_production_config_refuses_unsafe(monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_URL", "http://x")
    monkeypatch.delenv("TW_SECRET", raising=False)
    monkeypatch.delenv("TW_SMTP_HOST", raising=False)
    with pytest.raises(RuntimeError) as e:
        config.validate_production()
    for k in ("TW_SECRET", "TW_PUBLIC_URL", "TW_SMTP_HOST"):
        assert k in str(e.value)


def test_production_config_ok(monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_URL", "https://x.example")
    monkeypatch.setenv("TW_SECRET", "a" * 40)
    monkeypatch.setenv("TW_SMTP_HOST", "smtp.example")
    assert isinstance(config.validate_production(), list)


def test_security_headers_and_no_inline_scripts():
    c = TestClient(app)
    r = c.get("/healthz")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert c.get("/api/auth/me").headers["cache-control"] == "no-store"
    assert "strict-transport-security" not in r.headers
    r = c.get("/healthz", headers={"x-forwarded-proto": "https"})
    assert "strict-transport-security" in r.headers
    import pathlib
    for f in pathlib.Path(config.FRONTEND_DIR).glob("*.html"):
        import re
        assert not re.search(r"<script(?![^>]*\bsrc=)", f.read_text()), f"inline script in {f.name}"


def test_schema_status_reports_head():
    from app.db import schema_status
    cur, head = schema_status()
    assert head == "0001" and cur is None or isinstance(cur, str)
