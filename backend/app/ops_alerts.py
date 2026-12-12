"""Tell the operator (and the restaurant owner) when a camera box goes offline during opening hours."""
import logging
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import mailer
from .models import Camera, Location, User

log = logging.getLogger("tablewatch.ops")
OFFLINE_AFTER = timedelta(minutes=float(os.environ.get("TW_EDGE_OFFLINE_MIN", "3")))


def is_open_now(loc: Location, now_utc: datetime, slack_h: int = 1) -> bool:
    """Opening hours +/- 1 h in the restaurant's own timezone. A box that is off at night is not an incident."""
    try:
        local = now_utc.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(loc.tz or "UTC"))
    except Exception:
        return True
    return (loc.open_hour or 0) - slack_h <= local.hour + local.minute / 60 < (loc.close_hour or 24) + slack_h


def check_edges(db: Session, now: datetime) -> list[tuple[Location, str]]:
    """Flip the offline_alerted flag and return the messages to send ('down' / 'up')."""
    out = []
    for loc in db.scalars(select(Location)):
        if not loc.edge_last_seen:
            continue
        if not db.scalar(select(Camera.id).where(Camera.location_id == loc.id).limit(1)):
            continue
        age = now - loc.edge_last_seen
        if age > OFFLINE_AFTER and not loc.offline_alerted and is_open_now(loc, now):
            loc.offline_alerted = True
            out.append((loc, f"The camera box at {loc.name} has been offline for {int(age.total_seconds() // 60)} minutes. "
                             "Table status there is out of date until it reconnects."))
        elif age <= timedelta(seconds=60) and loc.offline_alerted:
            loc.offline_alerted = False
            out.append((loc, f"The camera box at {loc.name} is back online."))
    return out


def send_ops_messages(db: Session, items: list[tuple[Location, str]]) -> None:
    """Blocking (mail/HTTP): call from a worker thread."""
    for loc, msg in items:
        owners = [u.email for u in db.scalars(select(User).where(User.org_id == loc.org_id, User.role == "owner"))]
        for e in owners:
            mailer.send_mail(e, f"TableWatch: {loc.name}", msg)
        hook = os.environ.get("TW_ALERT_WEBHOOK")
        if hook:  # Slack / Discord / Teams style incoming webhook
            try:
                httpx.post(hook, json={"text": f"[TableWatch] {msg}", "content": f"[TableWatch] {msg}"}, timeout=10)
            except Exception:
                log.exception("alert webhook failed")
