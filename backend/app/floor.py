"""Live floor snapshot + queue / next-free-table estimate."""
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Location, Table, TableSession


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() + "Z" if d else None


def avg_dwell_minutes(db: Session, loc: Location) -> float:
    rows = db.scalars(
        select(TableSession)
        .where(TableSession.location_id == loc.id, TableSession.left_at.is_not(None))
        .order_by(TableSession.id.desc()).limit(50)
    ).all()
    mins = [(r.left_at - r.seated_at).total_seconds() / 60 for r in rows]
    mins = [m for m in mins if 2 <= m <= 240]  # ignore flickers and overnight artefacts
    return sum(mins) / len(mins) if len(mins) >= 5 else loc.default_dwell_min


def floor_snapshot(db: Session, loc: Location, now: datetime) -> dict:
    tables = db.scalars(
        select(Table).where(Table.location_id == loc.id, Table.kind == "table").order_by(Table.area, Table.name)
    ).all()
    dwell = avg_dwell_minutes(db, loc)

    free = [t for t in tables if t.state == "free"]
    next_free = None
    if not free:
        # Table that will most likely free up first: oldest seating vs average dwell time.
        best = None
        for t in tables:
            if t.state in ("seated", "served") and t.seated_at:
                eta = max(0.0, dwell * 60 - (now - t.seated_at).total_seconds())
            elif t.state == "dirty":
                eta = 0.0
            else:
                continue
            if best is None or eta < best[1]:
                best = (t, eta)
        if best:
            next_free = {"table": best[0].name, "area": best[0].area, "eta_s": int(best[1])}

    queue_age = (now - loc.queue_updated).total_seconds() if loc.queue_updated else None
    return {
        "location_id": loc.id,
        "server_time": _iso(now),
        "tables": [
            {
                "id": t.id, "name": t.name, "area": t.area, "state": t.state,
                "since": _iso(t.state_since), "seated_at": _iso(t.seated_at),
                "served_at": _iso(t.served_at), "dishes": t.dish_count,
                "dish_baseline": t.dish_baseline,
                "x": t.layout_x, "y": t.layout_y, "w": t.layout_w, "h": t.layout_h, "shape": t.shape or "rect",
            }
            for t in tables
        ],
        "counts": {
            "total": len(tables),
            "free": len(free),
            "occupied": sum(t.state in ("seated", "served") for t in tables),
            "dirty": sum(t.state == "dirty" for t in tables),
        },
        "queue": {"count": loc.queue_count or 0, "age_s": queue_age},
        "next_free": next_free,
        "auto_status": bool(loc.auto_status),
        "avg_dwell_min": round(dwell, 1),
        "edge_last_seen": _iso(loc.edge_last_seen),
    }
