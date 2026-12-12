"""Automatic served / cleaned from dish counts."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "edge"))
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from app.db import Base, SessionLocal, engine, ensure_columns
from app import state_machine as sm
from app.models import Location, Org, Table

T0 = datetime(2026, 11, 20, 12, 0, 0)


@pytest.fixture()
def env():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    with SessionLocal() as db:
        org = Org(name="o"); db.add(org); db.flush()
        loc = Location(org_id=org.id, name="L", auto_status=True, auto_served_items=2, auto_clean_wait_s=60,
                       edge_last_seen=T0)
        db.add(loc); db.flush()
        t = Table(location_id=loc.id, name="T01"); db.add(t); db.commit()
        yield db, loc, t


def beat(loc, now):  # camera box is alive
    loc.edge_last_seen = now


def test_full_automatic_cycle_with_preset_table(env):
    db, loc, t = env
    sm.apply_dish_count(db, t, 2, T0, loc)                       # table set with 2 glasses while free
    sm.apply_occupancy(db, t, True, T0 + timedelta(minutes=1))   # guests sit
    assert t.dish_baseline == 2
    now = T0 + timedelta(minutes=2); beat(loc, now)
    assert not sm.apply_dish_count(db, t, 3, now, loc) and t.state == "seated"   # +1 item: not yet
    now += timedelta(minutes=3); beat(loc, now)
    assert sm.apply_dish_count(db, t, 6, now, loc) and t.state == "served"        # +4: food arrived
    now += timedelta(minutes=30); beat(loc, now)
    sm.apply_occupancy(db, t, False, now)
    assert t.state == "dirty"
    sm.apply_dish_count(db, t, 6, now + timedelta(seconds=10), loc)               # dishes still there
    assert not sm.run_auto(db, now + timedelta(minutes=10))                       # ...never auto-cleaned
    assert t.state == "dirty"
    cleared = now + timedelta(minutes=12); beat(loc, cleared)
    sm.apply_dish_count(db, t, 2, cleared, loc)                                   # cleaner clears back to setting
    assert t.state == "dirty"                                                     # needs to stay clear first
    later = cleared + timedelta(seconds=61); beat(loc, later)
    assert sm.run_auto(db, later) == {loc.id} and t.state == "free"


def test_preset_items_alone_do_not_mean_served(env):
    db, loc, t = env
    sm.apply_dish_count(db, t, 4, T0, loc)
    sm.apply_occupancy(db, t, True, T0 + timedelta(seconds=70))
    now = T0 + timedelta(minutes=10); beat(loc, now)
    sm.apply_dish_count(db, t, 4, now, loc)
    assert t.state == "seated"


def test_off_by_default_changes_nothing(env):
    db, loc, t = env
    loc.auto_status = False
    sm.apply_dish_count(db, t, 0, T0, loc); sm.apply_occupancy(db, t, True, T0)
    sm.apply_dish_count(db, t, 9, T0 + timedelta(minutes=1), loc)
    assert t.state == "seated"


def test_stale_camera_box_blocks_auto_actions(env):
    db, loc, t = env
    sm.apply_dish_count(db, t, 0, T0, loc); sm.apply_occupancy(db, t, True, T0)
    loc.edge_last_seen = T0                                   # box silent for 10 minutes
    assert not sm.apply_dish_count(db, t, 9, T0 + timedelta(minutes=10), loc) and t.state == "seated"


def test_bare_table_cleans_even_if_no_dishes_ever_seen(env):
    db, loc, t = env
    sm.apply_dish_count(db, t, 0, T0, loc); sm.apply_occupancy(db, t, True, T0)
    sm.apply_occupancy(db, t, False, T0 + timedelta(minutes=20))
    now = T0 + timedelta(minutes=22); beat(loc, now)
    assert sm.run_auto(db, now) == {loc.id} and t.state == "free"


def test_new_party_at_dirty_table_counts_leftovers_as_baseline(env):
    db, loc, t = env
    sm.apply_dish_count(db, t, 0, T0, loc); sm.apply_occupancy(db, t, True, T0)
    sm.apply_dish_count(db, t, 7, T0 + timedelta(minutes=5), loc)
    sm.apply_occupancy(db, t, False, T0 + timedelta(minutes=30))
    sm.apply_occupancy(db, t, True, T0 + timedelta(minutes=31))     # sat before cleaning
    assert t.dish_baseline == 7
    now = T0 + timedelta(minutes=32); beat(loc, now)
    sm.apply_dish_count(db, t, 7, now, loc)
    assert t.state == "seated"                                      # leftovers are not "new food"


def test_manual_buttons_still_work_with_auto_on(env):
    db, loc, t = env
    sm.apply_occupancy(db, t, True, T0)
    assert sm.mark_served(db, t, T0 + timedelta(minutes=2)) and t.state == "served"


def test_ensure_columns_upgrades_an_old_database(env):
    db, loc, t = env
    db.close()
    with engine.begin() as c:
        c.execute(text("ALTER TABLE tables DROP COLUMN dish_count"))
        c.execute(text("ALTER TABLE locations DROP COLUMN auto_clean_wait_s"))
    added = ensure_columns()
    assert "tables.dish_count" in added and "locations.auto_clean_wait_s" in added
    with SessionLocal() as d2:                      # and old rows get the default
        assert d2.query(Location).one().auto_clean_wait_s == 60


# ---- edge side
from zones import Item
import edge as E

SQ = [[0.2, 0.2], [0.6, 0.2], [0.6, 0.6], [0.2, 0.6]]


def test_edge_counts_dishes_in_zone_and_smooths():
    ev = []
    w = E.CameraWorker({"id": 1, "url": "x", "name": "c"}, lambda: None, ev.append, fps=3, seat_s=20, leave_s=10)
    w.set_zones([{"id": 10, "kind": "table", "name": "T01", "polygon": SQ, "state": "free"}], 20, 10)
    on = [Item("cup", .3, .3), Item("bowl", .4, .4), Item("cup", .5, .5)]
    out_of_zone = Item("cup", .9, .9)
    t = 0.0
    while t < 12:
        flicker = on[:2] if abs(t - 5) < 0.2 else on          # one frame misses a cup
        w.process([], t, flicker + [out_of_zone]); t += 0.33
    dish = [e for e in ev if e.get("type") == "dishes"]
    assert dish == [{"table_id": 10, "type": "dishes", "count": 3}]   # smoothed; ignores items off the table
    while t < 30:
        w.process([], t, [on[0]]); t += 0.33
    assert dish + [{"table_id": 10, "type": "dishes", "count": 1}] == [e for e in ev if e.get("type") == "dishes"]
    ev.clear(); w.resync()
    assert {"table_id": 10, "type": "dishes", "count": 1} in ev


def test_yolo_wrapper_maps_names_and_splits_people_from_dishes(monkeypatch):
    import types, numpy as np, detector as D

    class T:  # tiny stand-in for torch tensors
        def __init__(s, a): s.a = np.array(a)
        def tolist(s): return s.a.tolist()
        def int(s): return T(s.a.astype(int))

    class FakeBoxes:
        id = T([7, 7 + 1]); cls = T([0, 41]); conf = T([0.9, 0.3])
        xyxy = T([[100, 100, 200, 300], [300, 200, 340, 240]])
        def __len__(s): return 2

    class FakeModel:
        names = {0: "person", 41: "cup", 56: "chair"}
        def __init__(s, *_): pass
        def track(s, frame, **kw):
            assert sorted(kw["classes"]) == [0, 41]            # chairs are not requested
            return [types.SimpleNamespace(boxes=FakeBoxes())]

    fake_mod = types.SimpleNamespace(YOLO=FakeModel)
    monkeypatch.setitem(sys.modules, "ultralytics", fake_mod)
    d = D.YoloTracker()
    people, items = d.detect(np.zeros((400, 800, 3), np.uint8))
    assert [(p.track_id, round(p.cx, 3), round(p.cy, 3)) for p in people] == [(7, 0.188, 0.5)]
    assert [(i.label, round(i.cx, 3)) for i in items] == [("cup", 0.4)]
