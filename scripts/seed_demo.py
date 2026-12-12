#!/usr/bin/env python3
"""Create a demo restaurant group: 2 locations, tables, a drawn camera snapshot and a day of history.

    python scripts/seed_demo.py          (run from the project root; safe to re-run: it resets the demo data)
Logins:  owner@demo.com / demo12345   manager@demo.com / demo12345
"""
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import cv2
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
from app import config  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.models import (Camera, Location, Org, Staff, Table, TableSession, User,  # noqa: E402
                        UserLocation)
from app.security import hash_pw  # noqa: E402

TZ = "Africa/Lagos"
random.seed(7)


def draw_room(path, tables, w=960, h=540):
    img = np.full((h, w, 3), (196, 205, 214), np.uint8)
    cv2.rectangle(img, (20, 20), (w - 20, h - 20), (120, 132, 145), 3)
    cv2.rectangle(img, (w - 240, h - 200), (w - 30, h - 30), (214, 220, 226), -1)
    cv2.putText(img, "ENTRANCE / QUEUE", (w - 232, h - 100), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (90, 100, 110), 1)
    for name, (x, y, tw, th) in tables:
        cv2.rectangle(img, (x, y), (x + tw, y + th), (86, 118, 160), -1)
        cv2.putText(img, name, (x + 8, y + th // 2 + 6), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1)
    cv2.imwrite(str(path), img)


def make_location(db, org, name, ntables, areas):
    loc = Location(org_id=org.id, name=name, address="Demo street", tz=TZ, open_hour=9, close_hour=23,
                   wait_alert_min=0.5, clean_alert_min=0.25, seat_confirm_s=20, leave_confirm_s=10)
    db.add(loc); db.flush()
    cam = Camera(location_id=loc.id, name="Main room camera", url="demo://simulated", status="ok", snapshot_requested=False,
                 snapshot_at=datetime.utcnow(), last_seen=datetime.utcnow())
    db.add(cam); db.flush()
    W, H = 960, 540
    layout, tables = [], []
    cols = 4
    for i in range(ntables):
        r, c = divmod(i, cols)
        x, y, tw, th = 60 + c * 190, 60 + r * 150, 120, 80
        n = f"T{i + 1:02d}"
        layout.append((n, (x, y, tw, th)))
        pad = 14
        poly = [[(x - pad) / W, (y - pad) / H], [(x + tw + pad) / W, (y - pad) / H],
                [(x + tw + pad) / W, (y + th + pad) / H], [(x - pad) / W, (y + th + pad) / H]]
        t = Table(location_id=loc.id, camera_id=cam.id, name=n, area=areas[i % len(areas)], polygon=poly)
        db.add(t); tables.append(t)
    qx, qy = W - 240, H - 200
    db.add(Table(location_id=loc.id, camera_id=cam.id, kind="queue", name="Door queue", polygon=[
        [qx / W, qy / H], [(W - 30) / W, qy / H], [(W - 30) / W, (H - 30) / H], [qx / W, (H - 30) / H]]))
    draw_room(config.SNAP_DIR / f"{cam.id}.jpg", layout)
    db.flush()
    for nm in ("Ada", "Tunde"):
        db.add(Staff(location_id=loc.id, name=nm))
    return loc, tables


def history(db, loc, tables, days_back):
    """Fake sessions shaped like a real day: lunch (12-15) and dinner (19-22) rushes."""
    tz = ZoneInfo(TZ)
    now_local = datetime.now(tz)
    day = (now_local - timedelta(days=days_back)).replace(hour=0, minute=0, second=0, microsecond=0)
    weight = {9: .05, 10: .1, 11: .2, 12: .8, 13: .95, 14: .6, 15: .25, 16: .15, 17: .3, 18: .5, 19: .85, 20: .95, 21: .7, 22: .3}
    for h, wgt in weight.items():
        for t in tables:
            if random.random() < wgt:
                start = day + timedelta(hours=h, minutes=random.randint(0, 40))
                dwell = timedelta(minutes=random.randint(25, 70))
                end = start + dwell
                if start > now_local or end > now_local:
                    continue
                u = lambda d: d.astimezone(timezone.utc).replace(tzinfo=None)
                db.add(TableSession(location_id=loc.id, table_id=t.id, seated_at=u(start),
                                    served_at=u(start + timedelta(minutes=random.uniform(2, 9))), left_at=u(end)))


def main():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    with SessionLocal() as db:
        org = Org(name="Demo Restaurants"); db.add(org); db.flush()
        owner = User(org_id=org.id, email="owner@demo.com", name="Olu (owner)", pw_hash=hash_pw("demo12345"), role="owner", email_verified=True)
        mgr = User(org_id=org.id, email="manager@demo.com", name="Mary (manager)", pw_hash=hash_pw("demo12345"), role="manager", email_verified=True)
        db.add_all([owner, mgr]); db.flush()
        a, ta = make_location(db, org, "Downtown", 8, ["Main room", "Terrace"])
        b, tb = make_location(db, org, "Airport", 6, ["Hall"])
        db.add(UserLocation(user_id=mgr.id, location_id=a.id))
        for d in (0, 1, 2):
            history(db, a, ta, d); history(db, b, tb, d)
        db.commit()
        print("Demo ready.\n  owner:   owner@demo.com / demo12345\n  manager: manager@demo.com / demo12345 (Downtown only)")
        for l in (a, b):
            print(f"  edge key {l.name:9s}: {l.edge_key}")
        print("\nNote: demo alert rules are 30 s (waiter) / 15 s (cleaning) so alerts fire quickly.")


if __name__ == "__main__":
    main()
