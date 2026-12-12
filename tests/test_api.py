import pytest
from fastapi.testclient import TestClient

from app.db import Base, engine
from app.main import app


@pytest.fixture()
def c():
    Base.metadata.drop_all(engine)
    with TestClient(app) as client:   # lifespan creates tables
        yield client


def reg(c, email="o@x.com", name="Chez Test"):
    r = c.post("/api/auth/register", json={"restaurant": name, "email": email, "password": "password1"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}, r.json()["user"]


def setup(c):
    h, u = reg(c)
    loc = c.get("/api/locations", headers=h).json()[0]
    cam = c.post(f"/api/locations/{loc['id']}/cameras", headers=h, json={"name": "Cam1", "url": "rtsp://a:secret@1.2.3.4/s"}).json()
    t1 = c.post(f"/api/locations/{loc['id']}/tables", headers=h, json={"name": "T01", "area": "Terrace", "camera_id": cam["id"], "polygon": [[.1,.1],[.4,.1],[.4,.4]]}).json()
    q = c.post(f"/api/locations/{loc['id']}/tables", headers=h, json={"name": "Door", "kind": "queue", "camera_id": cam["id"], "polygon": [[.6,.6],[.9,.6],[.9,.9]]}).json()
    return h, loc, cam, t1, q


def test_register_login_and_duplicate(c):
    reg(c)
    assert c.post("/api/auth/register", json={"restaurant": "x", "email": "o@x.com", "password": "password1"}).status_code == 409
    assert c.post("/api/auth/login", json={"email": "o@x.com", "password": "wrongpass"}).status_code == 401
    assert c.post("/api/auth/login", json={"email": "O@x.com", "password": "password1"}).status_code == 200
    assert c.get("/api/locations").status_code == 401


def test_camera_password_masked_but_edge_gets_real_url(c):
    h, loc, cam, t1, q = setup(c)
    assert "secret" not in c.get(f"/api/locations/{loc['id']}/cameras", headers=h).text
    cfg = c.get("/edge/config", headers={"X-Edge-Key": loc["edge_key"]}).json()
    assert cfg["cameras"][0]["url"] == "rtsp://a:secret@1.2.3.4/s"
    assert {z["kind"] for z in cfg["zones"]} == {"table", "queue"}


def test_edge_flow_updates_floor_and_queue(c):
    h, loc, cam, t1, q = setup(c)
    ek = {"X-Edge-Key": loc["edge_key"]}
    r = c.post("/edge/events", headers=ek, json={"events": [{"table_id": t1["id"], "type": "occupancy", "occupied": True}], "queue_count": 3})
    assert r.json()["changed"]
    fl = c.get(f"/api/locations/{loc['id']}/floor", headers=h).json()
    assert fl["tables"][0]["state"] == "seated" and fl["queue"]["count"] == 3 and fl["counts"]["occupied"] == 1
    assert c.post(f"/api/tables/{t1['id']}/served", headers=h).json()["state"] == "served"
    c.post("/edge/events", headers=ek, json={"events": [{"table_id": t1["id"], "type": "occupancy", "occupied": False}]})
    assert c.get(f"/api/locations/{loc['id']}/floor", headers=h).json()["tables"][0]["state"] == "dirty"
    assert c.post(f"/api/tables/{t1['id']}/cleaned", headers=h).json()["state"] == "free"
    assert c.post("/edge/events", headers={"X-Edge-Key": "nope"}, json={}).status_code == 401


def test_snapshot_upload_and_fetch(c):
    h, loc, cam, t1, q = setup(c)
    ek = {"X-Edge-Key": loc["edge_key"]}
    assert c.post(f"/edge/cameras/{cam['id']}/snapshot", headers=ek, content=b"not a jpeg").status_code == 422
    assert c.post(f"/edge/cameras/{cam['id']}/snapshot", headers=ek, content=b"\xff\xd8\xff\xe0fake").status_code == 200
    assert c.get(f"/api/cameras/{cam['id']}/snapshot", headers=h).status_code == 200
    c.post("/edge/camera-status", headers=ek, json={"camera_id": cam["id"], "status": "failed", "msg": "no RTSP"})
    assert c.get(f"/api/locations/{loc['id']}/cameras", headers=h).json()[0]["status"] == "failed"


def test_roles_and_tenant_isolation(c):
    h, loc, cam, t1, q = setup(c)
    loc2 = c.post("/api/locations", headers=h, json={"name": "Airport", "tz": "Africa/Lagos"}).json()
    m = c.post("/api/users", headers=h, json={"email": "m@x.com", "name": "Mo", "password": "password1", "location_ids": [loc["id"]]})
    assert m.status_code == 200
    mh = {"Authorization": "Bearer " + c.post("/api/auth/login", json={"email": "m@x.com", "password": "password1"}).json()["token"]}
    assert [l["id"] for l in c.get("/api/locations", headers=mh).json()] == [loc["id"]]
    assert "edge_key" not in c.get("/api/locations", headers=mh).json()[0]
    # manager: can configure, view report, edit alert rules...
    assert c.get(f"/api/locations/{loc['id']}/report", headers=mh).status_code == 200
    assert c.patch(f"/api/locations/{loc['id']}", headers=mh, json={"wait_alert_min": 7}).status_code == 200
    # ...but not business settings, other locations, deleting cameras, billing-ish owner endpoints
    assert c.patch(f"/api/locations/{loc['id']}", headers=mh, json={"name": "Hacked"}).status_code == 403
    assert c.get(f"/api/locations/{loc2['id']}/floor", headers=mh).status_code == 404
    assert c.delete(f"/api/cameras/{cam['id']}", headers=mh).status_code == 403
    assert c.get("/api/org/overview", headers=mh).status_code == 403
    assert c.post("/api/users", headers=mh, json={"email": "z@x.com", "password": "password1"}).status_code == 403
    assert c.post(f"/api/locations/{loc['id']}/reset-data", headers=mh).status_code == 403
    # another restaurant can't see ours
    h2, _ = reg(c, "other@x.com", "Other")
    assert c.get(f"/api/locations/{loc['id']}/floor", headers=h2).status_code == 404
    assert c.post(f"/api/tables/{t1['id']}/served", headers=h2).status_code == 404
    # owner overview works across locations
    assert len(c.get("/api/org/overview", headers=h).json()) == 2


def test_validation(c):
    h, loc, cam, t1, q = setup(c)
    bad = c.post(f"/api/locations/{loc['id']}/tables", headers=h, json={"name": "X", "polygon": [[0, 0], [2, 2], [1, 1]]})
    assert bad.status_code == 422
    assert c.post("/api/locations", headers=h, json={"name": "L", "open_hour": 20, "close_hour": 10}).status_code == 422
    assert c.post("/api/locations", headers=h, json={"name": "L", "tz": "Mars/Base"}).status_code == 422
    assert c.post("/api/auth/register", json={"restaurant": "x", "email": "bad", "password": "password1"}).status_code == 422


def test_staff_link_alerts_and_actions(c):
    h, loc, cam, t1, q = setup(c)
    s = c.post(f"/api/locations/{loc['id']}/staff", headers=h, json={"name": "Ada"}).json()
    ek = {"X-Edge-Key": loc["edge_key"]}
    c.post("/edge/events", headers=ek, json={"events": [{"table_id": t1["id"], "type": "occupancy", "occupied": True}]})
    info = c.get(f"/api/join/{s['token']}").json()
    assert info["todo"][0]["state"] == "seated"
    assert c.post(f"/api/join/{s['token']}/tables/{t1['id']}/served").json()["state"] == "served"
    assert c.get("/api/join/bogus").status_code == 404


def test_ticker_alert_reaches_websocket(c):
    from datetime import timedelta
    from app import state_machine as sm
    from app.db import SessionLocal
    from app.models import Table, utcnow
    h, loc, cam, t1, q = setup(c)
    token = h["Authorization"][7:]
    c.patch(f"/api/locations/{loc['id']}", headers=h, json={"wait_alert_min": 5})
    c.post("/edge/events", headers={"X-Edge-Key": loc["edge_key"]}, json={"events": [{"table_id": t1["id"], "type": "occupancy", "occupied": True}]})
    with c.websocket_connect(f"/ws/{loc['id']}?token={token}") as ws:
        assert ws.receive_json()["type"] == "floor"
        with SessionLocal() as db:
            sm.check_timers(db, utcnow() + timedelta(minutes=6)); db.commit()
            notes = db.query(sm.Notification).all()
        assert "T01 (Terrace)" in notes[0].message
    assert c.get(f"/api/locations/{loc['id']}/notifications", headers=h).json()[0]["kind"] == "wait"
    with pytest.raises(Exception):
        with c.websocket_connect(f"/ws/{loc['id']}?token=bad"):
            pass
