"""Waiter sections/shifts, POS webhook, floor layout."""
import hashlib
import hmac
import secrets

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, ratelimit, state_machine as sm
from .db import get_db
from .deps import current_user, location_access, owner_only
from .live import push_floor
from .models import Location, Staff, Table, User, utcnow

router = APIRouter()


# ------------------------------------------------------------------ waiter sections + shifts
@router.patch("/api/staff/{sid}")
def patch_staff(sid: int, body: dict = Body(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = db.get(Staff, sid)
    if not s:
        raise HTTPException(404, "Not found")
    loc = location_access(db, user, s.location_id)
    before = {"name": s.name, "areas": s.areas, "on_shift": s.on_shift}
    for k, v in body.items():
        if k == "areas":
            if not isinstance(v, list) or not all(isinstance(a, str) for a in v):
                raise HTTPException(422, "areas must be a list of section names")
            s.areas = sorted(set(a.strip() for a in v if a.strip()))
        elif k == "on_shift":
            s.on_shift = bool(v)
        elif k == "name" and str(v).strip():
            s.name = str(v).strip()
        else:
            raise HTTPException(422, f"Cannot change '{k}'")
    audit.log(db, loc.org_id, "staff.update", actor=audit.actor_of(user), location_id=loc.id, entity=f"staff:{s.id}",
              detail={"before": before, "after": {"name": s.name, "areas": s.areas, "on_shift": s.on_shift}})
    db.commit()
    return {"id": s.id, "name": s.name, "areas": s.areas or [], "on_shift": s.on_shift is not False}


@router.get("/api/locations/{loc_id}/areas")
def list_areas(loc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    location_access(db, user, loc_id)
    return sorted({a for a in db.scalars(select(Table.area).where(Table.location_id == loc_id, Table.kind == "table")) if a})


@router.post("/api/join/{token}/shift")
def join_shift(token: str, body: dict = Body(...), db: Session = Depends(get_db)):
    """A waiter can switch themselves off shift (break) so alerts go to colleagues."""
    s = db.scalar(select(Staff).where(Staff.token == token))
    if not s:
        raise HTTPException(404, "Invalid link")
    s.on_shift = bool(body.get("on_shift", True))
    loc = db.get(Location, s.location_id)
    audit.log(db, loc.org_id, "staff.shift", actor=f"staff:{s.id} {s.name}", location_id=loc.id, detail={"on_shift": s.on_shift})
    db.commit()
    return {"on_shift": s.on_shift}


# ------------------------------------------------------------------ POS webhook
def _pos_creds(db: Session, loc: Location) -> Location:
    if not loc.pos_key:
        loc.pos_key, loc.pos_secret = secrets.token_urlsafe(18), secrets.token_urlsafe(32)
        db.commit()
    return loc


@router.get("/api/locations/{loc_id}/pos")
def get_pos(loc_id: int, request: Request, user: User = Depends(owner_only), db: Session = Depends(get_db)):
    loc = _pos_creds(db, location_access(db, user, loc_id))
    return {"url": f"{str(request.base_url).rstrip('/')}/pos/{loc.pos_key}", "secret": loc.pos_secret}


@router.post("/api/locations/{loc_id}/pos/rotate")
def rotate_pos(loc_id: int, user: User = Depends(owner_only), db: Session = Depends(get_db)):
    loc = location_access(db, user, loc_id)
    loc.pos_key, loc.pos_secret = secrets.token_urlsafe(18), secrets.token_urlsafe(32)
    audit.log(db, user.org_id, "pos.rotate_credentials", actor=audit.actor_of(user), location_id=loc.id)
    db.commit()
    return {"ok": True}


SERVED = {"served", "food_served", "order_served", "food_delivered", "delivered", "order_delivered"}
CLEANED = {"cleaned", "table_cleaned", "bussed", "table_bussed"}
OPENED = {"seated", "table_opened", "check_opened", "order_opened"}
INFO_ONLY = {"check_paid", "paid", "table_closed", "check_closed", "order_sent", "order_placed"}  # recorded, no state change


def _find_table(db: Session, loc_id: int, ref: str) -> Table | None:
    ref = (ref or "").strip().lower()
    if not ref:
        return None
    ts = db.scalars(select(Table).where(Table.location_id == loc_id, Table.kind == "table")).all()
    return next((t for t in ts if (t.pos_ref or "").lower() == ref), None) or next((t for t in ts if t.name.lower() == ref), None)


@router.post("/pos/{pos_key}")
async def pos_webhook(pos_key: str, request: Request, db: Session = Depends(get_db)):
    """Generic POS hook.   POST {"event":"served","table":"12"}   or   {"events":[{...},{...}]}
    Header  X-Signature: sha256=<hex HMAC-SHA256 of the raw body using your secret>"""
    ratelimit.hit(f"pos:{pos_key}", 300, 60)
    loc = db.scalar(select(Location).where(Location.pos_key == pos_key))
    raw = await request.body()
    if not loc or not loc.pos_secret:
        raise HTTPException(404, "Unknown endpoint")
    given = (request.headers.get("x-signature") or "").removeprefix("sha256=").strip().lower()
    want = hmac.new(loc.pos_secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(given, want):
        raise HTTPException(401, "Bad signature")
    try:
        import json
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(400, "Body must be JSON")
    events = body["events"] if isinstance(body, dict) and isinstance(body.get("events"), list) else [body]
    results, now, changed_any = [], utcnow(), False
    for e in events[:100]:
        ev = str(e.get("event", "")).strip().lower().replace(" ", "_").replace("-", "_")
        t = _find_table(db, loc.id, str(e.get("table", e.get("table_id", ""))))
        if not t:
            results.append({"event": ev, "error": "unknown_table"})
            continue
        changed = False
        if ev in SERVED:
            changed = sm.mark_served(db, t, now, source="pos")
        elif ev in CLEANED:
            changed = sm.mark_cleaned(db, t, now, source="pos")
        elif ev in OPENED:
            changed = sm.apply_occupancy(db, t, True, now, source="pos")
        elif ev not in INFO_ONLY:
            results.append({"event": ev, "table": t.name, "error": "unknown_event"})
            continue
        audit.log(db, loc.org_id, f"pos.{ev}", actor="pos", location_id=loc.id, entity=f"table:{t.id}",
                  detail={"table": t.name, "changed": changed})
        changed_any |= changed
        results.append({"event": ev, "table": t.name, "changed": changed, "state": t.state})
    db.commit()
    if changed_any:
        await push_floor(loc.id)
    return {"ok": True, "results": results}


# ------------------------------------------------------------------ floor layout
class LayoutItem(BaseModel):
    id: int
    x: float
    y: float
    w: float = 0.1
    h: float = 0.1
    shape: str = "rect"


@router.put("/api/locations/{loc_id}/layout")
async def set_layout(loc_id: int, items: list[LayoutItem], user: User = Depends(current_user), db: Session = Depends(get_db)):
    loc = location_access(db, user, loc_id)
    tables = {t.id: t for t in db.scalars(select(Table).where(Table.location_id == loc_id))}
    for it in items:
        if it.id not in tables:
            raise HTTPException(422, f"Unknown table {it.id}")
        if it.shape not in ("rect", "round") or not (0 <= it.x <= 1 and 0 <= it.y <= 1 and 0.02 <= it.w <= 0.5 and 0.02 <= it.h <= 0.5):
            raise HTTPException(422, "Layout values out of range")
        t = tables[it.id]
        t.layout_x, t.layout_y, t.layout_w, t.layout_h, t.shape = it.x, it.y, it.w, it.h, it.shape
    audit.log(db, loc.org_id, "layout.update", actor=audit.actor_of(user), location_id=loc_id, detail={"tables": len(items)})
    db.commit()
    await push_floor(loc_id)
    return {"ok": True}
