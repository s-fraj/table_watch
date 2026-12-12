import asyncio
import re
from contextlib import asynccontextmanager
from datetime import date, datetime

from fastapi import (Body, Depends, FastAPI, HTTPException, Request, Response,
                     WebSocket, WebSocketDisconnect)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import audit, config, floor, ops_alerts, reports, state_machine as sm
from .db import Base, SessionLocal, engine, ensure_columns, get_db
from .deps import (current_user, edge_location, location_access, owner_only,
                   user_from_token)
from .models import (Camera, Correction, Event, Location, Notification, Org, Staff, Table,
                     TableSession, User, UserLocation, new_token, utcnow)
from .live import push_floor
from .notifier import deliver, hub
from .routes_auth import router as auth_router, user_json
from .routes_discovery import pending_jobs, router as discovery_router
from .routes_features import router as features_router
from .routes_ops import router as ops_router
from .security import hash_pw


# --------------------------------------------------------------------------- engine
async def ticker() -> None:
    while True:
        await asyncio.sleep(config.TICK_SECONDS)
        try:
            with SessionLocal() as db:
                now = utcnow()
                auto_changed = sm.run_auto(db, now)
                notifs = sm.check_timers(db, now)
                ops = ops_alerts.check_edges(db, now)
                db.commit()
                if ops:
                    await asyncio.to_thread(ops_alerts.send_ops_messages, db, ops)
                for n in notifs:
                    db.refresh(n)
            for lid in auto_changed:
                await push_floor(lid)
            if notifs:
                await deliver(notifs)
        except Exception:
            import logging
            logging.getLogger("tablewatch").exception("ticker failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    import logging
    if config.ENV == "production":
        for w in config.validate_production():
            logging.getLogger("tablewatch").warning("config: %s", w)
        from .db import schema_status
        cur, head = schema_status()
        if cur != head:
            raise RuntimeError(f"Database schema is at {cur!r} but the code needs {head!r}. Run:  alembic upgrade head")
    else:
        Base.metadata.create_all(engine)   # development convenience; production uses Alembic migrations
        ensure_columns()
    task = asyncio.create_task(ticker())
    yield
    task.cancel()


app = FastAPI(title="TableWatch", lifespan=lifespan, docs_url=None if config.ENV == "production" else "/docs",
              redoc_url=None, openapi_url=None if config.ENV == "production" else "/openapi.json")
@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    h.setdefault("Content-Security-Policy",
                 "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                 "connect-src 'self' ws: wss:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.url.path.startswith("/api/") or request.url.path.startswith("/edge/"):
        h.setdefault("Cache-Control", "no-store")
    return resp


app.include_router(auth_router)
app.include_router(ops_router)
app.include_router(features_router)
app.include_router(discovery_router)

from .routes_auth import EMAIL_RE


def mask_url(url: str) -> str:
    return re.sub(r"(://[^:/@\s]+:)[^@/\s]+@", r"\1***@", url)


# --------------------------------------------------------------------------- schemas
class InviteIn(BaseModel):
    email: str
    name: str = ""
    password: str = Field(min_length=8)
    location_ids: list[int] = []


class LocationIn(BaseModel):
    name: str = Field(min_length=1)
    address: str = ""
    tz: str = "UTC"
    open_hour: int = 9
    close_hour: int = 23


class CameraIn(BaseModel):
    name: str = Field(min_length=1)
    url: str = Field(min_length=1)


class TableIn(BaseModel):
    name: str = Field(min_length=1)
    area: str = ""
    kind: str = "table"
    camera_id: int | None = None
    polygon: list[list[float]] = []


class StaffIn(BaseModel):
    name: str = Field(min_length=1)


class EdgeEventIn(BaseModel):
    table_id: int
    type: str  # occupancy | dishes | served | cleaned
    occupied: bool | None = None
    count: int | None = None  # for type=dishes
    resync: bool = False      # periodic re-send of the edge's current belief (never overrides a recent manual fix)


class EdgeBatch(BaseModel):
    events: list[EdgeEventIn] = []
    queue_count: int | None = None


class CameraStatusIn(BaseModel):
    camera_id: int
    status: str
    msg: str = ""


# --------------------------------------------------------------------------- users (owner)
@app.get("/api/users")
def list_users(user: User = Depends(owner_only), db: Session = Depends(get_db)):
    return [user_json(db, u) for u in db.scalars(select(User).where(User.org_id == user.org_id))]


@app.post("/api/users")
def invite_manager(body: InviteIn, user: User = Depends(owner_only), db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(422, "Invalid email")
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "Email already registered")
    m = User(org_id=user.org_id, email=email, name=body.name, pw_hash=hash_pw(body.password), role="manager")
    db.add(m)
    db.flush()
    _set_manager_locations(db, user, m, body.location_ids)
    audit.log(db, user.org_id, "user.invite_manager", actor=audit.actor_of(user), entity=f"user:{m.id}",
              detail={"email": email, "locations": body.location_ids})
    db.commit()
    return user_json(db, m)


def _set_manager_locations(db: Session, owner: User, m: User, ids: list[int]) -> None:
    valid = set(db.scalars(select(Location.id).where(Location.org_id == owner.org_id, Location.id.in_(ids or [0]))))
    db.execute(delete(UserLocation).where(UserLocation.user_id == m.id))
    for i in valid:
        db.add(UserLocation(user_id=m.id, location_id=i))


@app.put("/api/users/{uid}/locations")
def set_locations(uid: int, location_ids: list[int] = Body(...), owner: User = Depends(owner_only),
                  db: Session = Depends(get_db)):
    m = db.get(User, uid)
    if not m or m.org_id != owner.org_id or m.role != "manager":
        raise HTTPException(404, "Manager not found")
    _set_manager_locations(db, owner, m, location_ids)
    audit.log(db, owner.org_id, "user.set_locations", actor=audit.actor_of(owner), entity=f"user:{m.id}", detail={"locations": location_ids})
    db.commit()
    return user_json(db, m)


@app.delete("/api/users/{uid}")
def delete_user(uid: int, owner: User = Depends(owner_only), db: Session = Depends(get_db)):
    m = db.get(User, uid)
    if not m or m.org_id != owner.org_id or m.role != "manager":
        raise HTTPException(404, "Manager not found")
    db.execute(delete(UserLocation).where(UserLocation.user_id == uid))
    audit.log(db, owner.org_id, "user.remove_manager", actor=audit.actor_of(owner), entity=f"user:{uid}", detail={"email": m.email})
    db.delete(m)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------- locations
def loc_json(loc: Location, user: User) -> dict:
    d = {c: getattr(loc, c) for c in (
        "id", "name", "address", "tz", "open_hour", "close_hour", "wait_alert_min", "clean_alert_min",
        "default_dwell_min", "seat_confirm_s", "leave_confirm_s", "auto_served_items", "auto_clean_wait_s",
        "det_conf", "dish_conf", "still_window_s", "still_max_move")}
    d["auto_status"] = bool(loc.auto_status)
    d["edge_last_seen"] = loc.edge_last_seen.isoformat() + "Z" if loc.edge_last_seen else None
    if user.role == "owner":
        d["edge_key"] = loc.edge_key
    return d


@app.get("/api/locations")
def list_locations(user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(Location).where(Location.org_id == user.org_id).order_by(Location.id)
    locs = db.scalars(q).all()
    if user.role != "owner":
        allowed = set(db.scalars(select(UserLocation.location_id).where(UserLocation.user_id == user.id)))
        locs = [l for l in locs if l.id in allowed]
    return [loc_json(l, user) for l in locs]


def _check_hours(o: int, c: int) -> None:
    if not (0 <= o <= 23 and 1 <= c <= 24 and c > o):
        raise HTTPException(422, "Opening hours must satisfy 0 <= open < close <= 24")


def _check_tz(tz: str) -> None:
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(tz)
    except Exception:
        raise HTTPException(422, f"Unknown timezone '{tz}' (e.g. Africa/Lagos)")


@app.post("/api/locations")
def create_location(body: LocationIn, user: User = Depends(owner_only), db: Session = Depends(get_db)):
    _check_hours(body.open_hour, body.close_hour)
    _check_tz(body.tz)
    loc = Location(org_id=user.org_id, **body.model_dump())
    db.add(loc)
    db.flush()
    audit.log(db, user.org_id, "location.create", actor=audit.actor_of(user), location_id=loc.id, detail=body.model_dump())
    db.commit()
    return loc_json(loc, user)


OWNER_FIELDS = {"name", "address", "tz", "open_hour", "close_hour"}
MANAGER_FIELDS = {"wait_alert_min", "clean_alert_min", "default_dwell_min", "seat_confirm_s", "leave_confirm_s",
                  "auto_status", "auto_served_items", "auto_clean_wait_s",
                  "det_conf", "dish_conf", "still_window_s", "still_max_move"}


@app.patch("/api/locations/{loc_id}")
def patch_location(loc_id: int, body: dict = Body(...), user: User = Depends(current_user),
                   db: Session = Depends(get_db)):
    loc = location_access(db, user, loc_id)
    allowed = OWNER_FIELDS | MANAGER_FIELDS if user.role == "owner" else MANAGER_FIELDS
    before = {k: getattr(loc, k) for k in body if k in allowed}
    for k, v in body.items():
        if k not in allowed:
            raise HTTPException(403, f"'{k}' can only be changed by the owner" if k in OWNER_FIELDS else f"Unknown field '{k}'")
        if k in ("wait_alert_min", "clean_alert_min", "default_dwell_min"):
            v = float(v)
            if v <= 0:
                raise HTTPException(422, f"{k} must be > 0")
        if k in ("seat_confirm_s", "leave_confirm_s", "auto_clean_wait_s"):
            v = int(v)
            if v < 0:
                raise HTTPException(422, f"{k} must be >= 0")
        if k == "auto_served_items":
            v = int(v)
            if v < 1:
                raise HTTPException(422, "auto_served_items must be >= 1")
        if k == "auto_status":
            v = bool(v)
        if k in ("det_conf", "dish_conf", "still_max_move"):
            v = float(v)
            if not 0 < v < 1:
                raise HTTPException(422, f"{k} must be between 0 and 1")
        if k == "still_window_s":
            v = float(v)
            if not 1 <= v <= 120:
                raise HTTPException(422, "still_window_s must be between 1 and 120")
        if k == "tz":
            _check_tz(v)
        setattr(loc, k, v)
    _check_hours(loc.open_hour, loc.close_hour)
    audit.log(db, user.org_id, "settings.update", actor=audit.actor_of(user), location_id=loc.id,
              detail={"before": before, "after": {k: getattr(loc, k) for k in before}})
    db.commit()
    return loc_json(loc, user)


@app.post("/api/locations/{loc_id}/rotate-edge-key")
def rotate_key(loc_id: int, user: User = Depends(owner_only), db: Session = Depends(get_db)):
    loc = location_access(db, user, loc_id)
    loc.edge_key = new_token()
    audit.log(db, user.org_id, "location.rotate_edge_key", actor=audit.actor_of(user), location_id=loc.id)
    db.commit()
    return {"edge_key": loc.edge_key}


@app.post("/api/locations/{loc_id}/reset-data")
def reset_data(loc_id: int, user: User = Depends(owner_only), db: Session = Depends(get_db)):
    """Owner-only: wipe history (sessions, events, notifications) and set all tables free."""
    loc = location_access(db, user, loc_id)
    for m in (TableSession, Event, Notification):
        db.execute(delete(m).where(m.location_id == loc.id))
    for t in db.scalars(select(Table).where(Table.location_id == loc.id)):
        t.state, t.state_since, t.seated_at, t.served_at = "free", utcnow(), None, None
        t.alerted_wait = t.alerted_clean = False
    audit.log(db, user.org_id, "location.reset_data", actor=audit.actor_of(user), location_id=loc.id)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------- cameras
def cam_json(c: Camera) -> dict:
    return {"id": c.id, "name": c.name, "url": mask_url(c.url), "status": c.status, "status_msg": c.status_msg,
            "has_snapshot": c.snapshot_at is not None,
            "snapshot_at": c.snapshot_at.isoformat() + "Z" if c.snapshot_at else None,
            "last_seen": c.last_seen.isoformat() + "Z" if c.last_seen else None}


@app.get("/api/locations/{loc_id}/cameras")
def list_cameras(loc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    location_access(db, user, loc_id)
    return [cam_json(c) for c in db.scalars(select(Camera).where(Camera.location_id == loc_id).order_by(Camera.id))]


@app.post("/api/locations/{loc_id}/cameras")
def add_camera(loc_id: int, body: CameraIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    location_access(db, user, loc_id)
    c = Camera(location_id=loc_id, name=body.name.strip(), url=body.url.strip(), status="testing",
               snapshot_requested=True)
    db.add(c)
    db.flush()
    audit.log(db, user.org_id, "camera.add", actor=audit.actor_of(user), location_id=loc_id, entity=f"camera:{c.id}",
              detail={"name": c.name, "url": mask_url(c.url)})
    db.commit()
    return cam_json(c)


def _cam(db: Session, user: User, cam_id: int) -> Camera:
    c = db.get(Camera, cam_id)
    if not c:
        raise HTTPException(404, "Camera not found")
    location_access(db, user, c.location_id)
    return c


@app.post("/api/cameras/{cam_id}/test")
def test_camera(cam_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _cam(db, user, cam_id)
    c.status, c.status_msg, c.snapshot_requested = "testing", "", True
    db.commit()
    return cam_json(c)


@app.get("/api/cameras/{cam_id}/snapshot")
def camera_snapshot(cam_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _cam(db, user, cam_id)
    f = config.SNAP_DIR / f"{c.id}.jpg"
    if not f.exists():
        raise HTTPException(404, "No snapshot yet")
    return Response(f.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.delete("/api/cameras/{cam_id}")
def delete_camera(cam_id: int, owner_user: User = Depends(owner_only), db: Session = Depends(get_db)):
    user = owner_user
    c = _cam(db, user, cam_id)
    for t in db.scalars(select(Table).where(Table.camera_id == c.id)):
        t.camera_id = None
    (config.SNAP_DIR / f"{c.id}.jpg").unlink(missing_ok=True)
    audit.log(db, owner_user.org_id, "camera.delete", actor=audit.actor_of(owner_user), location_id=c.location_id,
              entity=f"camera:{c.id}", detail={"name": c.name})
    db.delete(c)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------- tables / zones
def table_json(t: Table) -> dict:
    return {"id": t.id, "name": t.name, "area": t.area, "kind": t.kind, "camera_id": t.camera_id,
            "polygon": t.polygon or [], "state": t.state, "pos_ref": t.pos_ref or ""}


def _valid_polygon(poly: list[list[float]]) -> None:
    if poly and (len(poly) < 3 or any(len(p) != 2 or not (0 <= p[0] <= 1 and 0 <= p[1] <= 1) for p in poly)):
        raise HTTPException(422, "Polygon needs >= 3 points with x,y between 0 and 1")


@app.get("/api/locations/{loc_id}/tables")
def list_tables(loc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    location_access(db, user, loc_id)
    return [table_json(t) for t in db.scalars(select(Table).where(Table.location_id == loc_id).order_by(Table.kind, Table.name))]


def _check_cam(db: Session, loc_id: int, cam_id: int | None) -> None:
    if cam_id is not None:
        c = db.get(Camera, cam_id)
        if not c or c.location_id != loc_id:
            raise HTTPException(422, "Camera does not belong to this location")


@app.post("/api/locations/{loc_id}/tables")
async def add_table(loc_id: int, body: TableIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    location_access(db, user, loc_id)
    if body.kind not in ("table", "queue"):
        raise HTTPException(422, "kind must be table or queue")
    _valid_polygon(body.polygon)
    _check_cam(db, loc_id, body.camera_id)
    t = Table(location_id=loc_id, **body.model_dump())
    t.name = t.name.strip()
    db.add(t)
    db.flush()
    audit.log(db, user.org_id, "table.add", actor=audit.actor_of(user), location_id=loc_id, entity=f"table:{t.id}",
              detail={"name": t.name, "kind": t.kind, "area": t.area, "polygon_points": len(t.polygon or [])})
    db.commit()
    await push_floor(loc_id)
    return table_json(t)


def _tbl(db: Session, user: User, tid: int) -> Table:
    t = db.get(Table, tid)
    if not t:
        raise HTTPException(404, "Table not found")
    location_access(db, user, t.location_id)
    return t


@app.patch("/api/tables/{tid}")
async def patch_table(tid: int, body: dict = Body(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _tbl(db, user, tid)
    for k, v in body.items():
        if k == "polygon":
            _valid_polygon(v)
        elif k == "camera_id":
            _check_cam(db, t.location_id, v)
        elif k not in ("name", "area", "pos_ref"):
            raise HTTPException(422, f"Cannot change '{k}'")
        setattr(t, k, v)
    audit.log(db, user.org_id, "table.update", actor=audit.actor_of(user), location_id=t.location_id, entity=f"table:{t.id}",
              detail={k: v for k, v in body.items() if k != "polygon"})
    db.commit()
    await push_floor(t.location_id)
    return table_json(t)


@app.delete("/api/tables/{tid}")
async def delete_table(tid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _tbl(db, user, tid)
    loc_id = t.location_id
    audit.log(db, user.org_id, "table.delete", actor=audit.actor_of(user), location_id=loc_id, entity=f"table:{tid}", detail={"name": t.name})
    db.execute(delete(TableSession).where(TableSession.table_id == tid))
    db.delete(t)
    db.commit()
    await push_floor(loc_id)
    return {"ok": True}


# --------------------------------------------------------------------------- floor + manual actions
@app.get("/api/locations/{loc_id}/floor")
def get_floor(loc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    loc = location_access(db, user, loc_id)
    return floor.floor_snapshot(db, loc, utcnow())


ACTIONS = {"served": sm.mark_served, "cleaned": sm.mark_cleaned, "reset": sm.reset_table}


@app.post("/api/tables/{tid}/{action}")
async def table_action(tid: int, action: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if action not in ACTIONS:
        raise HTTPException(404, "Unknown action")
    t = _tbl(db, user, tid)
    changed = ACTIONS[action](db, t, utcnow(), source=f"user:{user.id}")
    if changed:
        audit.log(db, user.org_id, f"table.{action}", actor=audit.actor_of(user), location_id=t.location_id,
                  entity=f"table:{t.id}", detail={"name": t.name})
    db.commit()
    if changed:
        await push_floor(t.location_id)
    return {"changed": changed, "state": t.state}


@app.get("/api/locations/{loc_id}/notifications")
def list_notifications(loc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    location_access(db, user, loc_id)
    rows = db.scalars(select(Notification).where(Notification.location_id == loc_id)
                      .order_by(Notification.id.desc()).limit(50))
    return [{"id": n.id, "kind": n.kind, "message": n.message, "ts": n.ts.isoformat() + "Z"} for n in rows]


# --------------------------------------------------------------------------- reports
@app.get("/api/locations/{loc_id}/report")
def get_report(loc_id: int, day: date | None = None, user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    loc = location_access(db, user, loc_id)
    if day is None:
        from zoneinfo import ZoneInfo
        day = datetime.now(ZoneInfo(loc.tz)).date()
    return reports.build_report(db, loc, day)


@app.get("/api/org/overview")
def org_overview(user: User = Depends(owner_only), db: Session = Depends(get_db)):
    """Multi-location comparison for the owner."""
    from zoneinfo import ZoneInfo
    out = []
    for loc in db.scalars(select(Location).where(Location.org_id == user.org_id).order_by(Location.id)):
        fl = floor.floor_snapshot(db, loc, utcnow())
        rep = reports.build_report(db, loc, datetime.now(ZoneInfo(loc.tz)).date())
        out.append({"id": loc.id, "name": loc.name, "counts": fl["counts"], "queue": fl["queue"]["count"],
                    "parties": rep["parties"], "avg_dwell_min": rep["avg_dwell_min"],
                    "avg_time_to_served_min": rep["avg_time_to_served_min"],
                    "wait_alerts": rep["wait_alerts"], "peak": rep["peak"], "table_turns": rep["table_turns"],
                    "edge_last_seen": fl["edge_last_seen"]})
    return out


# --------------------------------------------------------------------------- staff (waiters, no login)
@app.get("/api/locations/{loc_id}/staff")
def list_staff(loc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    location_access(db, user, loc_id)
    return [{"id": s.id, "name": s.name, "token": s.token, "push": bool(s.push_sub),
             "areas": s.areas or [], "on_shift": s.on_shift is not False}
            for s in db.scalars(select(Staff).where(Staff.location_id == loc_id).order_by(Staff.id))]


@app.post("/api/locations/{loc_id}/staff")
def add_staff(loc_id: int, body: StaffIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    location_access(db, user, loc_id)
    s = Staff(location_id=loc_id, name=body.name.strip())
    db.add(s)
    db.flush()
    audit.log(db, user.org_id, "staff.add", actor=audit.actor_of(user), location_id=loc_id, entity=f"staff:{s.id}", detail={"name": s.name})
    db.commit()
    return {"id": s.id, "name": s.name, "token": s.token, "push": False}


@app.delete("/api/staff/{sid}")
def delete_staff(sid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = db.get(Staff, sid)
    if not s:
        raise HTTPException(404, "Not found")
    location_access(db, user, s.location_id)
    audit.log(db, user.org_id, "staff.remove", actor=audit.actor_of(user), location_id=s.location_id, entity=f"staff:{sid}", detail={"name": s.name})
    db.delete(s)
    db.commit()
    return {"ok": True}


def _staff(db: Session, token: str) -> Staff:
    s = db.scalar(select(Staff).where(Staff.token == token))
    if not s:
        raise HTTPException(404, "Invalid link")
    return s


@app.get("/api/push/key")
def push_key():
    return {"key": config.VAPID_PUBLIC or None}


@app.get("/api/join/{token}")
def join_info(token: str, db: Session = Depends(get_db)):
    s = _staff(db, token)
    loc = db.get(Location, s.location_id)
    notes = db.scalars(select(Notification).where(Notification.location_id == loc.id)
                       .order_by(Notification.id.desc()).limit(30))
    tables = [t for t in db.scalars(select(Table).where(Table.location_id == loc.id, Table.kind == "table",
                                                        Table.state.in_(["seated", "dirty"])).order_by(Table.name))
              if not s.areas or t.area in s.areas]
    return {"name": s.name, "location": loc.name, "push": bool(s.push_sub),
            "areas": s.areas or [], "on_shift": s.on_shift is not False,
            "notifications": [{"id": n.id, "kind": n.kind, "message": n.message,
                               "ts": n.ts.isoformat() + "Z"} for n in notes],
            "todo": [{"id": t.id, "name": t.name, "area": t.area, "state": t.state,
                      "since": t.state_since.isoformat() + "Z"} for t in tables]}


@app.post("/api/join/{token}/push")
def join_push(token: str, sub: dict = Body(...), db: Session = Depends(get_db)):
    s = _staff(db, token)
    s.push_sub = sub
    db.commit()
    return {"ok": True}


@app.post("/api/join/{token}/tables/{tid}/{action}")
async def join_action(token: str, tid: int, action: str, db: Session = Depends(get_db)):
    """Waiter taps 'Served' / cleaner taps 'Cleaned' on their phone - this is the 'served' signal."""
    s = _staff(db, token)
    if action not in ("served", "cleaned"):
        raise HTTPException(404, "Unknown action")
    t = db.get(Table, tid)
    if not t or t.location_id != s.location_id:
        raise HTTPException(404, "Table not found")
    changed = ACTIONS[action](db, t, utcnow(), source=f"staff:{s.id}")
    if changed:
        loc = db.get(Location, s.location_id)
        audit.log(db, loc.org_id, f"table.{action}", actor=f"staff:{s.id} {s.name}", location_id=t.location_id,
                  entity=f"table:{t.id}", detail={"name": t.name})
    db.commit()
    if changed:
        await push_floor(t.location_id)
    return {"changed": changed, "state": t.state}


@app.websocket("/ws/staff/{token}")
async def ws_staff(ws: WebSocket, token: str):
    with SessionLocal() as db:
        s = db.scalar(select(Staff).where(Staff.token == token))
        loc_id = s.location_id if s else None
        staff_id = s.id if s else None
    if loc_id is None:
        await ws.close(code=4401)
        return
    await ws.accept()
    await hub.join(loc_id, ws, staff_id)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        hub.leave(loc_id, ws)


@app.websocket("/ws/{loc_id}")
async def ws_floor(ws: WebSocket, loc_id: int, token: str = ""):
    with SessionLocal() as db:
        user = user_from_token(db, token)
        try:
            loc = location_access(db, user, loc_id) if user else None
        except HTTPException:
            loc = None
        initial = floor.floor_snapshot(db, loc, utcnow()) if loc else None
    if not initial:
        await ws.close(code=4401)
        return
    await ws.accept()
    await hub.join(loc_id, ws)
    await ws.send_text(__import__("json").dumps({"type": "floor", "data": initial}))
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        hub.leave(loc_id, ws)


# --------------------------------------------------------------------------- edge box API
@app.get("/edge/config")
def edge_config(loc: Location = Depends(edge_location), db: Session = Depends(get_db)):
    loc.edge_last_seen = utcnow()
    cams = db.scalars(select(Camera).where(Camera.location_id == loc.id)).all()
    zones = db.scalars(select(Table).where(Table.location_id == loc.id, Table.camera_id.is_not(None))).all()
    out = {
        "location_id": loc.id, "name": loc.name,
        "seat_confirm_s": loc.seat_confirm_s, "leave_confirm_s": loc.leave_confirm_s,
        "cameras": [{"id": c.id, "name": c.name, "url": c.url, "snapshot_requested": c.snapshot_requested}
                    for c in cams],
        "zones": [{"id": z.id, "camera_id": z.camera_id, "kind": z.kind, "name": z.name,
                   "polygon": z.polygon or [], "state": z.state} for z in zones],
        "tuning": {"det_conf": loc.det_conf or 0.35, "dish_conf": loc.dish_conf or 0.25,
                   "still_window_s": loc.still_window_s or 10.0, "still_max_move": loc.still_max_move or 0.06},
        "discovery_jobs": pending_jobs(db, loc.id),
        "pending_corrections": [{"id": c.id, "camera_id": c.camera_id} for c in db.scalars(
            select(Correction).where(Correction.location_id == loc.id, Correction.frame_path.is_(None),
                                     Correction.camera_id.is_not(None)).order_by(Correction.id.desc()).limit(20))],
    }
    db.commit()
    return out


@app.post("/edge/events")
async def edge_events(body: EdgeBatch, loc: Location = Depends(edge_location), db: Session = Depends(get_db)):
    """Edge sends text events only - never video. Also the hook a POS can call ('served')."""
    now = utcnow()
    loc.edge_last_seen = now
    changed = False
    for e in body.events:
        t = db.get(Table, e.table_id)
        if not t or t.location_id != loc.id:
            continue
        if e.type == "occupancy" and e.occupied is not None:
            if e.resync and t.manual_at and (now - t.manual_at).total_seconds() < 900:
                continue  # a person corrected this table in the last 15 min; trust them over a re-sync
            changed |= sm.apply_occupancy(db, t, e.occupied, now, source="edge")
        elif e.type == "dishes" and e.count is not None:
            changed |= sm.apply_dish_count(db, t, e.count, now, loc)
        elif e.type == "served":
            changed |= sm.mark_served(db, t, now, source="pos")
        elif e.type == "cleaned":
            changed |= sm.mark_cleaned(db, t, now, source="pos")
    if body.queue_count is not None and body.queue_count != loc.queue_count:
        loc.queue_count, changed = max(0, body.queue_count), True
    if body.queue_count is not None:
        loc.queue_updated = now
    db.commit()
    if changed:
        await push_floor(loc.id)
    return {"ok": True, "changed": changed}


@app.post("/edge/camera-status")
def edge_camera_status(body: CameraStatusIn, loc: Location = Depends(edge_location), db: Session = Depends(get_db)):
    c = db.get(Camera, body.camera_id)
    if not c or c.location_id != loc.id:
        raise HTTPException(404, "Camera not found")
    c.status, c.status_msg, c.last_seen = body.status[:20], body.msg[:200], utcnow()
    c.snapshot_requested = False  # the edge answered; don't ask again until the user presses Test
    db.commit()
    return {"ok": True}


@app.post("/edge/cameras/{cam_id}/snapshot")
async def edge_snapshot(cam_id: int, request: Request, loc: Location = Depends(edge_location),
                        db: Session = Depends(get_db)):
    c = db.get(Camera, cam_id)
    if not c or c.location_id != loc.id:
        raise HTTPException(404, "Camera not found")
    data = await request.body()
    if not data or len(data) > 5_000_000 or data[:2] != b"\xff\xd8":
        raise HTTPException(422, "Expected a JPEG under 5MB")
    (config.SNAP_DIR / f"{c.id}.jpg").write_bytes(data)
    c.snapshot_at, c.snapshot_requested, c.last_seen = utcnow(), False, utcnow()
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------- frontend (must be last)
app.mount("/", StaticFiles(directory=config.FRONTEND_DIR, html=True), name="frontend")
