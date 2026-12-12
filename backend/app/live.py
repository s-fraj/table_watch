"""Shared live-update helper (kept out of main.py so routers can import it)."""
from . import floor
from .db import SessionLocal
from .models import Location, utcnow
from .notifier import hub


async def push_floor(loc_id: int) -> None:
    with SessionLocal() as db:
        loc = db.get(Location, loc_id)
        if loc:
            await hub.broadcast(loc_id, {"type": "floor", "data": floor.floor_snapshot(db, loc, utcnow())})
