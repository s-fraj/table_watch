import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import state_machine as sm
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Staff, utcnow


@pytest.fixture()
def c():
    Base.metadata.drop_all(engine)
    with TestClient(app) as client:
        yield client


def setup(c):
    r = c.post("/api/auth/register", json={"restaurant": "R", "email": "o@x.com", "password": "password1"}).json()
    h = {"Authorization": "Bearer " + r["token"]}
    loc = c.get("/api/locations", headers=h).json()[0]
    cam = c.post(f"/api/locations/{loc['id']}/cameras", headers=h, json={"name": "C", "url": "0"}).json()
    tb = lambda n, a: c.post(f"/api/locations/{loc['id']}/tables", headers=h, json={"name": n, "area": a, "camera_id": cam["id"],
                                                                                   "polygon": [[.1, .1], [.3, .1], [.3, .3]]}).json()
    return h, loc, cam, tb("T01", "Terrace"), tb("T02", "Main room")


def state_of(c, h, loc, name):
    return next(t["state"] for t in c.get(f"/api/locations/{loc['id']}/floor", headers=h).json()["tables"] if t["name"] == name)


def ek(loc):
    return {"X-Edge-Key": loc["edge_key"]}


def occupy(c, loc, t, resync=False):
    return c.post("/edge/events", headers=ek(loc), json={"events": [
        {"table_id": t["id"], "type": "occupancy", "occupied": True, "resync": resync}]}).json()


# ---------------------------------------------------------------- audit + corrections
def test_audit_log_records_who_changed_what_and_hides_secrets(c):
    h, loc, cam, t1, t2 = setup(c)
    c.patch(f"/api/locations/{loc['id']}", headers=h, json={"wait_alert_min": 7})
    occupy(c, loc, t1)
    c.post(f"/api/tables/{t1['id']}/served", headers=h)
    rows = c.get("/api/audit", headers=h).json()
    acts = [r["action"] for r in rows]
    assert {"auth.register", "camera.add", "table.add", "settings.update", "table.served"} <= set(acts)
    upd = next(r for r in rows if r["action"] == "settings.update")
    assert upd["detail"]["before"]["wait_alert_min"] == 5.0 and upd["detail"]["after"]["wait_alert_min"] == 7.0
    assert "edge_key" not in json.dumps(rows)
    assert c.get("/api/audit?action=table.", headers=h).json()[0]["action"].startswith("table.")


def test_manager_sees_only_own_location_audit(c):
    h, loc, *_ = setup(c)
    loc2 = c.post("/api/locations", headers=h, json={"name": "B"}).json()
    c.post("/api/users", headers=h, json={"email": "m@x.com", "password": "password1", "location_ids": [loc["id"]]})
    mh = {"Authorization": "Bearer " + c.post("/api/auth/login", json={"email": "m@x.com", "password": "password1"}).json()["token"]}
    assert all(r["location_id"] == loc["id"] for r in c.get("/api/audit", headers=mh).json())
    assert c.get(f"/api/audit?location_id={loc2['id']}", headers=mh).status_code == 404


def test_this_was_wrong_fixes_state_logs_it_and_collects_a_training_frame(c):
    h, loc, cam, t1, t2 = setup(c)
    occupy(c, loc, t1)                                           # camera thinks T01 is seated (false positive)
    r = c.post(f"/api/tables/{t1['id']}/correct", headers=h, json={"true_state": "free"})
    assert r.status_code == 200 and r.json()["state"] == "free" and r.json()["frame_requested"]
    cfg = c.get("/edge/config", headers=ek(loc)).json()
    pend = cfg["pending_corrections"]
    assert len(pend) == 1 and pend[0]["camera_id"] == cam["id"]
    assert c.post(f"/edge/corrections/{pend[0]['id']}/frame", headers={**ek(loc), "X-Detections": json.dumps({"people": [[1, .2, .2]]})},
                  content=b"\xff\xd8\xff\xe0jpegdata").status_code == 200
    assert c.get("/edge/config", headers=ek(loc)).json()["pending_corrections"] == []
    lst = c.get(f"/api/locations/{loc['id']}/corrections", headers=h).json()
    assert lst[0]["system_state"] == "seated" and lst[0]["true_state"] == "free" and lst[0]["has_frame"]
    assert c.get(f"/api/corrections/{lst[0]['id']}/frame", headers=h).content.startswith(b"\xff\xd8")
    assert any(a["action"] == "table.correction" for a in c.get("/api/audit", headers=h).json())
    assert c.post(f"/api/tables/{t1['id']}/correct", headers=h, json={"true_state": "bogus"}).status_code == 422


def test_edge_resync_does_not_undo_a_fresh_manual_correction(c):
    h, loc, cam, t1, t2 = setup(c)
    occupy(c, loc, t1)
    c.post(f"/api/tables/{t1['id']}/correct", headers=h, json={"true_state": "free"})
    occupy(c, loc, t1, resync=True)                              # the edge's 60-second "I still see someone"
    assert state_of(c, h, loc, "T01") == "free"
    occupy(c, loc, t1, resync=False)                             # a genuine new sit-down is accepted
    assert state_of(c, h, loc, "T01") == "seated"


def test_force_state_all_transitions_keep_sessions_consistent():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    from app.models import Location, Org, Table, TableSession
    with SessionLocal() as db:
        o = Org(name="o"); db.add(o); db.flush()
        l = Location(org_id=o.id, name="L"); db.add(l); db.flush()
        t = Table(location_id=l.id, name="T"); db.add(t); db.flush()
        now = utcnow()
        for target in ["served", "seated", "dirty", "free", "dirty", "seated", "free"]:
            sm.force_state(db, t, target, now); db.flush()
            assert t.state == target, target
        assert db.query(TableSession).filter(TableSession.left_at.is_(None)).count() == 0


# ---------------------------------------------------------------- sections + shifts
def test_alerts_go_only_to_the_waiter_covering_that_section(c):
    from app.notifier import eligible_staff
    h, loc, cam, t1, t2 = setup(c)
    ada = c.post(f"/api/locations/{loc['id']}/staff", headers=h, json={"name": "Ada"}).json()
    tun = c.post(f"/api/locations/{loc['id']}/staff", headers=h, json={"name": "Tunde"}).json()
    assert c.patch(f"/api/staff/{ada['id']}", headers=h, json={"areas": ["Terrace"]}).json()["areas"] == ["Terrace"]
    c.patch(f"/api/staff/{tun['id']}", headers=h, json={"areas": ["Main room"]})
    with SessionLocal() as db:
        assert [s.name for s in eligible_staff(db, loc["id"], "Terrace")] == ["Ada"]
        assert [s.name for s in eligible_staff(db, loc["id"], "Main room")] == ["Tunde"]
    c.post(f"/api/join/{ada['token']}/shift", json={"on_shift": False})        # Ada goes on break
    with SessionLocal() as db:
        assert [s.name for s in eligible_staff(db, loc["id"], "Terrace")] == ["Tunde"]   # falls back, never lost
    c.post(f"/api/join/{tun['token']}/shift", json={"on_shift": False})
    with SessionLocal() as db:
        assert eligible_staff(db, loc["id"], "Terrace") == []
    assert c.patch(f"/api/staff/{ada['id']}", headers=h, json={"token": "x"}).status_code == 422
    assert sorted(c.get(f"/api/locations/{loc['id']}/areas", headers=h).json()) == ["Main room", "Terrace"]


def test_waiter_page_only_lists_own_section_and_ws_routing(c):
    h, loc, cam, t1, t2 = setup(c)
    ada = c.post(f"/api/locations/{loc['id']}/staff", headers=h, json={"name": "Ada"}).json()
    tun = c.post(f"/api/locations/{loc['id']}/staff", headers=h, json={"name": "Tunde"}).json()
    c.patch(f"/api/staff/{ada['id']}", headers=h, json={"areas": ["Terrace"]})
    c.patch(f"/api/staff/{tun['id']}", headers=h, json={"areas": ["Main room"]})
    occupy(c, loc, t1); occupy(c, loc, t2)
    assert [t["name"] for t in c.get(f"/api/join/{ada['token']}").json()["todo"]] == ["T01"]
    assert [t["name"] for t in c.get(f"/api/join/{tun['token']}").json()["todo"]] == ["T02"]


def test_alert_is_delivered_only_to_the_right_sockets():
    """Hub-level routing with fake sockets (same event loop), so no real network is needed."""
    import asyncio
    from app.models import Notification, Table
    from app.notifier import deliver, hub

    class FakeWS:
        def __init__(self): self.got = []
        async def send_text(self, m): self.got.append(json.loads(m))

    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    from app.models import Location, Org
    with SessionLocal() as db:
        o = Org(name="o"); db.add(o); db.flush()
        l = Location(org_id=o.id, name="L"); db.add(l); db.flush()
        t = Table(location_id=l.id, name="T01", area="Terrace"); db.add(t)
        ada = Staff(location_id=l.id, name="Ada", areas=["Terrace"]); tun = Staff(location_id=l.id, name="Tunde", areas=["Main room"])
        db.add_all([ada, tun]); db.flush()
        n = Notification(location_id=l.id, table_id=t.id, kind="wait", message="T01 (Terrace) ...", ts=utcnow()); db.add(n)
        db.commit(); db.refresh(n)
        lid, aid, tid = l.id, ada.id, tun.id

    async def run():
        mgr, wa, wt = FakeWS(), FakeWS(), FakeWS()
        await hub.join(lid, mgr, None); await hub.join(lid, wa, aid); await hub.join(lid, wt, tid)
        await deliver([n])
        await hub.broadcast(lid, {"type": "floor"})                 # floor updates go to everyone
        return mgr.got, wa.got, wt.got

    mgr, wa, wt = asyncio.run(run())
    assert [m["type"] for m in mgr] == ["notification", "floor"]    # the manager screen always sees alerts
    assert [m["type"] for m in wa] == ["notification", "floor"]     # Ada covers the Terrace
    assert [m["type"] for m in wt] == ["floor"]                     # Tunde does not get Ada's alert


# ---------------------------------------------------------------- POS webhook
def pos_post(c, url, secret, payload, sig=None):
    raw = json.dumps(payload).encode()
    s = sig or "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return c.post("/pos/" + url.rsplit("/", 1)[1], content=raw, headers={"X-Signature": s, "Content-Type": "application/json"})


def test_pos_webhook_signed_served_and_cleaned(c):
    h, loc, cam, t1, t2 = setup(c)
    c.patch(f"/api/tables/{t1['id']}", headers=h, json={"pos_ref": "12"})
    pos = c.get(f"/api/locations/{loc['id']}/pos", headers=h).json()
    occupy(c, loc, t1)
    assert pos_post(c, pos["url"], pos["secret"], {"event": "served", "table": "12"}, sig="sha256=bad").status_code == 401
    r = pos_post(c, pos["url"], pos["secret"], {"event": "served", "table": "12"}).json()
    assert r["results"][0]["state"] == "served" and r["results"][0]["changed"]
    r = pos_post(c, pos["url"], pos["secret"], {"events": [{"event": "check_paid", "table": "T01"}, {"event": "served", "table": "99"},
                                                           {"event": "dance", "table": "T01"}]}).json()
    assert [x.get("error") for x in r["results"]] == [None, "unknown_table", "unknown_event"]
    c.post("/edge/events", headers=ek(loc), json={"events": [{"table_id": t1["id"], "type": "occupancy", "occupied": False}]})
    assert pos_post(c, pos["url"], pos["secret"], {"event": "table_cleaned", "table": "12"}).json()["results"][0]["state"] == "free"
    assert c.get(f"/api/locations/{loc['id']}/pos", headers={"Authorization": "Bearer x"}).status_code == 401
    assert c.post("/pos/unknownkey", content=b"{}").status_code == 404
    acts = [a["action"] for a in c.get("/api/audit", headers=h).json()]
    assert "pos.served" in acts and "pos.table_cleaned" in acts


def test_pos_credentials_owner_only_and_rotation_invalidates_old_url(c):
    h, loc, *_ = setup(c)
    pos = c.get(f"/api/locations/{loc['id']}/pos", headers=h).json()
    c.post("/api/users", headers=h, json={"email": "m@x.com", "password": "password1", "location_ids": [loc["id"]]})
    mh = {"Authorization": "Bearer " + c.post("/api/auth/login", json={"email": "m@x.com", "password": "password1"}).json()["token"]}
    assert c.get(f"/api/locations/{loc['id']}/pos", headers=mh).status_code == 403
    c.post(f"/api/locations/{loc['id']}/pos/rotate", headers=h)
    assert pos_post(c, pos["url"], pos["secret"], {"event": "served", "table": "T01"}).status_code == 404


# ---------------------------------------------------------------- layout
def test_layout_saved_validated_and_in_floor_snapshot(c):
    h, loc, cam, t1, t2 = setup(c)
    ok = c.put(f"/api/locations/{loc['id']}/layout", headers=h, json=[
        {"id": t1["id"], "x": .2, "y": .3, "w": .1, "h": .12, "shape": "round"}, {"id": t2["id"], "x": .6, "y": .3}])
    assert ok.status_code == 200
    ts = {t["name"]: t for t in c.get(f"/api/locations/{loc['id']}/floor", headers=h).json()["tables"]}
    assert ts["T01"]["x"] == .2 and ts["T01"]["shape"] == "round" and ts["T02"]["w"] == .1
    assert c.put(f"/api/locations/{loc['id']}/layout", headers=h, json=[{"id": t1["id"], "x": 2, "y": 0}]).status_code == 422
    assert c.put(f"/api/locations/{loc['id']}/layout", headers=h, json=[{"id": 9999, "x": .1, "y": .1}]).status_code == 422


def test_health_and_metrics(c):
    assert c.get("/healthz").json() == {"ok": True} and c.get("/readyz").status_code == 200
    h, loc, *_ = setup(c)
    ek_ = ek(loc); c.get("/edge/config", headers=ek_)
    m = c.get("/metrics").text
    assert f'tablewatch_edge_online{{location_id="{loc["id"]}",location="R"}} 1' in m and 'tablewatch_tables{state="free"} 2' in m
