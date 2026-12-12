"""End-of-day report: busy hours, empty/full hours, dwell and service stats."""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Location, Notification, Table, TableSession

BUSY_PCT = 70
QUIET_PCT = 25


def _tz(loc: Location) -> ZoneInfo:
    try:
        return ZoneInfo(loc.tz or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def _to_utc_naive(local_dt: datetime) -> datetime:
    return local_dt.astimezone(timezone.utc).replace(tzinfo=None)


def local_day_window(loc: Location, day: date) -> tuple[datetime, datetime]:
    tz = _tz(loc)
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    return _to_utc_naive(start), _to_utc_naive(start + timedelta(days=1))


def _overlap_s(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> float:
    return max(0.0, (min(a1, b1) - max(a0, b0)).total_seconds())


def build_report(db: Session, loc: Location, day: date, now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    tz = _tz(loc)
    open_h = max(0, min(23, loc.open_hour or 0))
    close_h = max(open_h + 1, min(24, loc.close_hour or 24))
    n_tables = db.scalar(select(func.count()).select_from(Table).where(
        Table.location_id == loc.id, Table.kind == "table")) or 0

    day_start, day_end = local_day_window(loc, day)
    sessions = db.scalars(select(TableSession).where(
        TableSession.location_id == loc.id,
        TableSession.seated_at < day_end,
        (TableSession.left_at.is_(None)) | (TableSession.left_at > day_start),
    )).all()

    midnight_local = datetime(day.year, day.month, day.day, tzinfo=tz)
    hours = []
    for h in range(open_h, close_h):
        h0 = _to_utc_naive(midnight_local + timedelta(hours=h))
        h1 = _to_utc_naive(midnight_local + timedelta(hours=h + 1))
        if h0 >= now:  # hour hasn't happened yet
            hours.append({"hour": h, "label": f"{h:02d}:00", "occupancy_pct": None, "sessions": 0, "future": True})
            continue
        occ_s = sum(_overlap_s(s.seated_at, s.left_at or now, h0, min(h1, now)) for s in sessions)
        capacity_s = n_tables * (min(h1, now) - h0).total_seconds()
        pct = round(100 * occ_s / capacity_s) if capacity_s > 0 else 0
        starts = sum(1 for s in sessions if h0 <= s.seated_at < h1)
        hours.append({"hour": h, "label": f"{h:02d}:00", "occupancy_pct": min(100, pct),
                      "sessions": starts, "future": False})

    elapsed = [h for h in hours if not h["future"]]
    busy = [h["label"] for h in elapsed if h["occupancy_pct"] >= BUSY_PCT]
    quiet = [h["label"] for h in elapsed if h["occupancy_pct"] <= QUIET_PCT]
    peak = max(elapsed, key=lambda h: h["occupancy_pct"], default=None)

    done = [s for s in sessions if s.left_at and day_start <= s.seated_at < day_end]
    dwell = [(s.left_at - s.seated_at).total_seconds() / 60 for s in done]
    wait = [(s.served_at - s.seated_at).total_seconds() / 60 for s in sessions
            if s.served_at and day_start <= s.seated_at < day_end]
    started_today = [s for s in sessions if day_start <= s.seated_at < day_end]
    alerts = db.scalar(select(func.count()).select_from(Notification).where(
        Notification.location_id == loc.id, Notification.kind == "wait",
        Notification.ts >= day_start, Notification.ts < day_end)) or 0

    return {
        "location_id": loc.id, "location": loc.name, "date": day.isoformat(),
        "open_hour": open_h, "close_hour": close_h, "tables": n_tables,
        "hours": hours,
        "busy_hours": busy, "quiet_hours": quiet,
        "peak": {"label": peak["label"], "occupancy_pct": peak["occupancy_pct"]} if peak else None,
        "parties": len(started_today),
        "avg_dwell_min": round(sum(dwell) / len(dwell), 1) if dwell else None,
        "avg_time_to_served_min": round(sum(wait) / len(wait), 1) if wait else None,
        "wait_alerts": alerts,
        "table_turns": round(len(started_today) / n_tables, 2) if n_tables else 0,
    }
