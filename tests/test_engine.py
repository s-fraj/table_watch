from datetime import date, datetime, timedelta

import pytest

from app.db import Base, SessionLocal, engine
from app import state_machine as sm, reports, floor
from app.models import Location, Org, Table


@pytest.fixture()
def db():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    with SessionLocal() as s:
        org = Org(name="o"); s.add(org); s.flush()
        loc = Location(org_id=org.id, name="L", tz="UTC", open_hour=9, close_hour=17)
        s.add(loc); s.flush()
        s.add_all([Table(location_id=loc.id, name="T01", area="Terrace"), Table(location_id=loc.id, name="T02")])
        s.commit()
        yield s


T0 = datetime(2026, 11, 20, 12, 0, 0)


def tbl(db, name="T01"):
    return db.query(Table).filter_by(name=name).one()


def test_full_cycle(db):
    t = tbl(db)
    assert sm.apply_occupancy(db, t, True, T0) and t.state == "seated"
    assert not sm.apply_occupancy(db, t, True, T0 + timedelta(seconds=5))  # idempotent
    assert sm.mark_served(db, t, T0 + timedelta(minutes=2)) and t.state == "served"
    assert sm.apply_occupancy(db, t, False, T0 + timedelta(minutes=40)) and t.state == "dirty"
    assert sm.mark_cleaned(db, t, T0 + timedelta(minutes=42)) and t.state == "free"


def test_served_only_from_seated_and_cleaned_only_from_dirty(db):
    t = tbl(db)
    assert not sm.mark_served(db, t, T0)
    assert not sm.mark_cleaned(db, t, T0)


def test_left_without_being_served_goes_dirty(db):
    t = tbl(db)
    sm.apply_occupancy(db, t, True, T0)
    sm.apply_occupancy(db, t, False, T0 + timedelta(minutes=10))
    assert t.state == "dirty"


def test_sit_at_dirty_table_starts_new_party(db):
    t = tbl(db)
    sm.apply_occupancy(db, t, True, T0); sm.apply_occupancy(db, t, False, T0 + timedelta(minutes=30))
    assert sm.apply_occupancy(db, t, True, T0 + timedelta(minutes=31))
    assert t.state == "seated" and t.seated_at == T0 + timedelta(minutes=31)


def test_wait_alert_fires_once_at_5_min_with_table_and_place(db):
    t = tbl(db)
    sm.apply_occupancy(db, t, True, T0)
    assert sm.check_timers(db, T0 + timedelta(minutes=4, seconds=59)) == []
    n = sm.check_timers(db, T0 + timedelta(minutes=5))
    assert len(n) == 1 and n[0].kind == "wait"
    assert "T01 (Terrace)" in n[0].message and "5 minutes" in n[0].message
    assert sm.check_timers(db, T0 + timedelta(minutes=9)) == []  # only once


def test_no_wait_alert_if_served_in_time(db):
    t = tbl(db)
    sm.apply_occupancy(db, t, True, T0); sm.mark_served(db, t, T0 + timedelta(minutes=3))
    assert sm.check_timers(db, T0 + timedelta(minutes=10)) == []


def test_clean_alert(db):
    t = tbl(db)
    sm.apply_occupancy(db, t, True, T0); sm.apply_occupancy(db, t, False, T0 + timedelta(minutes=30))
    assert sm.check_timers(db, T0 + timedelta(minutes=32)) == []
    n = sm.check_timers(db, T0 + timedelta(minutes=34))
    assert len(n) == 1 and n[0].kind == "clean"


def test_reset_discards_false_session(db):
    t = tbl(db)
    sm.apply_occupancy(db, t, True, T0)
    assert sm.reset_table(db, t, T0 + timedelta(seconds=30)) and t.state == "free"
    db.flush()
    assert db.query(sm.TableSession).count() == 0


def test_report_hourly_occupancy(db):
    loc = db.query(Location).one()
    t1, t2 = tbl(db, "T01"), tbl(db, "T02")
    # T01 occupied 12:00-13:00 (full hour of 2 tables => 50%); T02 12:30-13:00 => 75% at 12h
    sm.apply_occupancy(db, t1, True, datetime(2026, 11, 20, 12, 0)); sm.mark_served(db, t1, datetime(2026, 11, 20, 12, 4))
    sm.apply_occupancy(db, t1, False, datetime(2026, 11, 20, 13, 0))
    sm.apply_occupancy(db, t2, True, datetime(2026, 11, 20, 12, 30)); sm.apply_occupancy(db, t2, False, datetime(2026, 11, 20, 13, 0))
    db.commit()
    r = reports.build_report(db, loc, date(2026, 11, 20), now=datetime(2026, 11, 20, 18, 0))
    h = {x["hour"]: x for x in r["hours"]}
    assert h[12]["occupancy_pct"] == 75 and h[9]["occupancy_pct"] == 0
    assert r["parties"] == 2 and r["avg_time_to_served_min"] == 4.0
    assert r["peak"]["label"] == "12:00" and "09:00" in r["quiet_hours"]


def test_report_future_hours_not_counted_as_empty(db):
    loc = db.query(Location).one()
    r = reports.build_report(db, loc, date(2026, 11, 20), now=datetime(2026, 11, 20, 10, 30))
    assert [x["future"] for x in r["hours"]][:3] == [False, False, True]
    assert "12:00" not in r["quiet_hours"]


def test_next_free_estimate(db):
    loc = db.query(Location).one()
    a, b = tbl(db, "T01"), tbl(db, "T02")
    sm.apply_occupancy(db, a, True, T0); sm.apply_occupancy(db, b, True, T0 + timedelta(minutes=20))
    fs = floor.floor_snapshot(db, loc, T0 + timedelta(minutes=30))
    assert fs["next_free"]["table"] == "T01" and fs["next_free"]["eta_s"] == 15 * 60  # default 45 min dwell
    assert fs["counts"]["free"] == 0
