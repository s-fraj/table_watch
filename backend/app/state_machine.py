"""Table state machine - plain rules, no AI.

    free --(occupied)--> seated --(served)--> served --(vacated)--> dirty --(cleaned)--> free
                           \\------------(vacated)-----------------^

Detection only supplies two signals: occupied / vacated. "served" and "cleaned" come from
a staff tap in the app, or later from a POS webhook hitting the same /edge/events endpoint.
"""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Event, Location, Notification, Table, TableSession

FREE, SEATED, SERVED, DIRTY = "free", "seated", "served", "dirty"


def _set(table: Table, state: str, now: datetime) -> None:
    table.state = state
    table.state_since = now


def _open_session(db: Session, table: Table) -> TableSession | None:
    db.flush()  # sessions use autoflush=False; make same-request changes visible
    return db.scalars(
        select(TableSession)
        .where(TableSession.table_id == table.id, TableSession.left_at.is_(None))
        .order_by(TableSession.id.desc())
    ).first()


def _log(db: Session, table: Table, type_: str, source: str, now: datetime) -> None:
    db.add(Event(location_id=table.location_id, table_id=table.id, type=type_, source=source, ts=now))


def apply_occupancy(db: Session, table: Table, occupied: bool, now: datetime, source: str = "edge") -> bool:
    """Returns True if the table state changed."""
    if table.kind != "table":
        return False
    if occupied and table.state in (FREE, DIRTY):
        # DIRTY + occupied = guests sat down before it was cleaned; still a new party.
        # Table setting = what was on the table before this party (glasses, cutlery...). Leftovers count if dirty.
        if table.state == FREE and table.dish_free_count is not None:
            table.dish_baseline = table.dish_free_count
        else:
            table.dish_baseline = table.dish_count or 0
        _set(table, SEATED, now)
        table.seated_at, table.served_at = now, None
        table.alerted_wait = table.alerted_clean = False
        db.add(TableSession(location_id=table.location_id, table_id=table.id, seated_at=now))
        _log(db, table, "seated", source, now)
        return True
    if not occupied and table.state in (SEATED, SERVED):
        s = _open_session(db, table)
        if s:
            s.left_at = now
        _set(table, DIRTY, now)
        table.alerted_clean = False
        _log(db, table, "vacated", source, now)
        return True
    return False


def mark_served(db: Session, table: Table, now: datetime, source: str = "staff") -> bool:
    if table.kind != "table" or table.state != SEATED:
        return False
    s = _open_session(db, table)
    if s:
        s.served_at = now
    table.served_at = now
    _set(table, SERVED, now)
    _log(db, table, "served", source, now)
    return True


def mark_cleaned(db: Session, table: Table, now: datetime, source: str = "staff") -> bool:
    if table.kind != "table" or table.state != DIRTY:
        return False
    _set(table, FREE, now)
    table.seated_at = table.served_at = None
    _log(db, table, "cleaned", source, now)
    return True


def reset_table(db: Session, table: Table, now: datetime, source: str = "staff") -> bool:
    """Manager override when the camera got it wrong."""
    if table.kind != "table" or table.state == FREE:
        return False
    s = _open_session(db, table)
    if s:
        # A false 'seated' shouldn't pollute dwell statistics.
        db.delete(s)
    _set(table, FREE, now)
    table.seated_at = table.served_at = None
    table.alerted_wait = table.alerted_clean = False
    table.manual_at = now
    _log(db, table, "reset", source, now)
    return True


def table_label(table: Table) -> str:
    return f"{table.name} ({table.area})" if table.area else table.name


def check_timers(db: Session, now: datetime) -> list[Notification]:
    """Fire waiter / cleaning alerts. Each alert fires once per table state."""
    out: list[Notification] = []
    db.flush()
    locs = {l.id: l for l in db.scalars(select(Location))}
    tables = db.scalars(select(Table).where(Table.kind == "table", Table.state.in_([SEATED, DIRTY])))
    for t in tables:
        loc = locs.get(t.location_id)
        if not loc:
            continue
        if t.state == SEATED and not t.alerted_wait and t.seated_at:
            mins = (now - t.seated_at).total_seconds() / 60
            if mins >= loc.wait_alert_min:
                t.alerted_wait = True
                if loc.wait_alert_min < 1:
                    shown = f"{int(round(loc.wait_alert_min * 60))} seconds"
                else:
                    m = int(round(loc.wait_alert_min))
                    shown = f"{m} minute{'s' if m != 1 else ''}"
                n = Notification(
                    location_id=t.location_id, table_id=t.id, kind="wait", ts=now,
                    message=f"{table_label(t)}, seated for {shown}. Check in with your guests.")
                db.add(n)
                out.append(n)
        elif t.state == DIRTY and not t.alerted_clean:
            mins = (now - t.state_since).total_seconds() / 60
            if mins >= loc.clean_alert_min:
                t.alerted_clean = True
                n = Notification(
                    location_id=t.location_id, table_id=t.id, kind="clean", ts=now,
                    message=f"{table_label(t)} is empty and needs cleaning.")
                db.add(n)
                out.append(n)
    return out


# ----------------------------------------------------------------------------- automatic served / cleaned
EDGE_FRESH_S = 120  # ignore dish counts if the camera box hasn't reported recently (stale = unsafe)


def _auto_ready(loc: Location, table: Table, now: datetime) -> bool:
    return bool(loc.auto_status and table.kind == "table" and table.dish_count is not None
                and loc.edge_last_seen and (now - loc.edge_last_seen) <= timedelta(seconds=EDGE_FRESH_S))


def evaluate_auto(db: Session, table: Table, loc: Location, now: datetime) -> bool:
    """Served / cleaned from dishes, relative to the table setting recorded when the party sat down.

    seated -> served : at least `auto_served_items` more items than the baseline (food/drinks arrived)
    dirty  -> free   : item count back to <= baseline and unchanged for `auto_clean_wait_s` (table cleared)
    """
    if not _auto_ready(loc, table, now):
        return False
    base = table.dish_baseline or 0
    if table.state == SEATED and table.dish_count - base >= (loc.auto_served_items or 2):
        return mark_served(db, table, now, source="auto")
    if table.state == DIRTY and table.dish_count <= base:
        since = max(table.state_since, table.dish_changed_at or table.state_since)
        if (now - since).total_seconds() >= (loc.auto_clean_wait_s or 60):
            return mark_cleaned(db, table, now, source="auto")
    return False


def apply_dish_count(db: Session, table: Table, count: int, now: datetime, loc: Location) -> bool:
    """Store the smoothed item count from the edge box; may trigger an automatic served/cleaned."""
    if table.kind != "table":
        return False
    count = max(0, int(count))
    if table.dish_count != count:
        table.dish_changed_at = now
    table.dish_count = count
    if table.state == FREE:
        table.dish_free_count = count
    return evaluate_auto(db, table, loc, now)


def run_auto(db: Session, now: datetime) -> set[int]:
    """Periodic pass (the 'table has been bare for 60 s' rule is time based). Returns location ids that changed."""
    db.flush()
    changed: set[int] = set()
    locs = {l.id: l for l in db.scalars(select(Location).where(Location.auto_status.is_(True)))}
    if not locs:
        return changed
    for t in db.scalars(select(Table).where(Table.kind == "table", Table.location_id.in_(list(locs)),
                                            Table.state.in_([SEATED, DIRTY]))):
        if evaluate_auto(db, t, locs[t.location_id], now):
            changed.add(t.location_id)
    return changed


def force_state(db: Session, table: Table, target: str, now: datetime, source: str = "correction") -> bool:
    """A human says what the table's real state is. Keeps sessions and timers consistent."""
    if table.kind != "table" or target not in (FREE, SEATED, SERVED, DIRTY) or table.state == target:
        return False
    cur = table.state
    if target == FREE:
        if cur == DIRTY:
            mark_cleaned(db, table, now, source)
        else:
            reset_table(db, table, now, source)
    elif target == SEATED:
        if cur in (FREE, DIRTY):
            apply_occupancy(db, table, True, now, source)
        else:  # was 'served' but isn't
            table.served_at = None
            s = _open_session(db, table)
            if s:
                s.served_at = None
            _set(table, SEATED, now)
            table.seated_at = table.seated_at or now
            table.alerted_wait = False
            _log(db, table, "unserved", source, now)
    elif target == SERVED:
        if cur in (FREE, DIRTY):
            apply_occupancy(db, table, True, now, source)
        mark_served(db, table, now, source)
    elif target == DIRTY:
        if cur in (SEATED, SERVED):
            apply_occupancy(db, table, False, now, source)
        else:  # free but actually needs cleaning
            _set(table, DIRTY, now)
            table.alerted_clean = False
            _log(db, table, "dirty", source, now)
    table.manual_at = now
    return True
