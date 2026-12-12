"""Delivery of live updates (WebSocket) and alerts (Web Push to waiters' phones), routed by waiter section."""
import asyncio
import json
import logging
from collections import defaultdict

from fastapi import WebSocket
from sqlalchemy import select

from . import config
from .db import SessionLocal
from .models import Notification, Staff, Table

log = logging.getLogger("tablewatch.notify")


class Hub:
    def __init__(self) -> None:
        self.rooms: dict[int, dict[WebSocket, int | None]] = defaultdict(dict)   # ws -> staff_id (None = manager/owner screen)

    async def join(self, loc_id: int, ws: WebSocket, staff_id: int | None = None) -> None:
        self.rooms[loc_id][ws] = staff_id

    def leave(self, loc_id: int, ws: WebSocket) -> None:
        self.rooms[loc_id].pop(ws, None)

    async def broadcast(self, loc_id: int, payload: dict, staff_ids: set[int] | None = None) -> None:
        """staff_ids=None -> everyone; otherwise manager screens + only those staff."""
        msg, dead = json.dumps(payload), []
        for ws, sid in list(self.rooms.get(loc_id, {}).items()):
            if sid is not None and staff_ids is not None and sid not in staff_ids:
                continue
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.leave(loc_id, ws)


hub = Hub()


def eligible_staff(db, loc_id: int, area: str | None) -> list[Staff]:
    """Waiters on shift whose section covers this table (no sections set = covers everything).
    If nobody qualifies, fall back to everyone on shift so an alert is never silently lost."""
    on = [s for s in db.scalars(select(Staff).where(Staff.location_id == loc_id)) if s.on_shift is not False]
    mine = [s for s in on if not s.areas or (area or "") in s.areas]
    return mine or on


def _send_push_sync(sub: dict, body: dict) -> bool:
    try:
        from pywebpush import webpush
        webpush(subscription_info=sub, data=json.dumps(body),
                vapid_private_key=config.VAPID_PRIVATE, vapid_claims={"sub": config.VAPID_SUBJECT})
        return True
    except Exception as e:  # expired subscription, offline phone, ...
        log.warning("push failed: %s", e)
        return False


async def deliver(notifs: list[Notification]) -> None:
    """Called after commit. Never raises: alert delivery must not break the engine."""
    for n in notifs:
        payload = {"type": "notification", "data": {
            "id": n.id, "kind": n.kind, "message": n.message, "table_id": n.table_id,
            "ts": n.ts.isoformat() + "Z"}}
        try:
            with SessionLocal() as db:
                t = db.get(Table, n.table_id) if n.table_id else None
                staff = eligible_staff(db, n.location_id, t.area if t else None)
                ids = {s.id for s in staff}
                subs = [s.push_sub for s in staff if s.push_sub]
            await hub.broadcast(n.location_id, payload, ids)
            if config.VAPID_PRIVATE:
                for sub in subs:
                    await asyncio.to_thread(_send_push_sync, sub, {
                        "title": "Table alert" if n.kind == "wait" else "Cleaning needed", "body": n.message})
        except Exception:
            log.exception("deliver failed")
