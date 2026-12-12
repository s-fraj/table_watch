"""Audit log, 'this was wrong' corrections (+ training frames), health and metrics."""
import json
import os
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from . import audit, config, edge_package, state_machine as sm
from .db import engine, get_db
from .deps import current_user, edge_location, location_access, owner_only
from .live import push_floor
from .models import (AuditLog, Camera, Correction, Location, Notification, Table, User, UserLocation, utcnow)

router = APIRouter()
CORR_DIR = config.DATA_DIR / "corrections"
CORR_DIR.mkdir(exist_ok=True)


# ------------------------------------------------------------------ audit log
@router.get("/api/audit")
def list_audit(location_id: int | None = None, action: str | None = None, limit: int = Query(100, le=500),
               before_id: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(AuditLog).where(AuditLog.org_id == user.org_id)
    if user.role != "owner":  # managers only see their own locations
        allowed = list(db.scalars(select(UserLocation.location_id).where(UserLocation.user_id == user.id)))
        q = q.where(AuditLog.location_id.in_(allowed or [0]))
    if location_id is not None:
        location_access(db, user, location_id)
        q = q.where(AuditLog.location_id == location_id)
    if action:
        q = q.where(AuditLog.action.like(action.replace("%", "") + "%"))
    if before_id:
        q = q.where(AuditLog.id < before_id)
    rows = db.scalars(q.order_by(AuditLog.id.desc()).limit(limit)).all()
    return [{"id": r.id, "ts": r.ts.isoformat() + "Z", "actor": r.actor, "action": r.action, "entity": r.entity,
             "location_id": r.location_id, "detail": r.detail, "ip": r.ip if user.role == "owner" else ""} for r in rows]


# ------------------------------------------------------------------ corrections
class CorrectIn(BaseModel):
    true_state: str  # what the table really is: free | seated | served | dirty


@router.post("/api/tables/{tid}/correct")
async def correct_table(tid: int, body: CorrectIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """'This was wrong': fix the state now AND ask the camera box for a frame so the model can learn from it."""
    t = db.get(Table, tid)
    if not t or t.kind != "table":
        raise HTTPException(404, "Table not found")
    location_access(db, user, t.location_id)
    if body.true_state not in ("free", "seated", "served", "dirty"):
        raise HTTPException(422, "true_state must be free, seated, served or dirty")
    system_state, now = t.state, utcnow()
    changed = sm.force_state(db, t, body.true_state, now, source=f"user:{user.id}")
    corr = Correction(location_id=t.location_id, table_id=t.id, camera_id=t.camera_id, system_state=system_state,
                      true_state=body.true_state, dish_count=t.dish_count, by=audit.actor_of(user), ts=now)
    db.add(corr)
    db.flush()
    audit.log(db, user.org_id, "table.correction", actor=audit.actor_of(user), location_id=t.location_id,
              entity=f"table:{t.id}", detail={"name": t.name, "system_said": system_state, "truth": body.true_state,
                                              "correction_id": corr.id})
    db.commit()
    if changed:
        await push_floor(t.location_id)
    return {"id": corr.id, "state": t.state, "frame_requested": t.camera_id is not None}


@router.get("/api/locations/{loc_id}/corrections")
def list_corrections(loc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    location_access(db, user, loc_id)
    rows = db.scalars(select(Correction).where(Correction.location_id == loc_id).order_by(Correction.id.desc()).limit(100))
    names = {t.id: t.name for t in db.scalars(select(Table).where(Table.location_id == loc_id))}
    return [{"id": c.id, "table": names.get(c.table_id, "?"), "system_state": c.system_state, "true_state": c.true_state,
             "by": c.by, "ts": c.ts.isoformat() + "Z", "has_frame": bool(c.frame_path)} for c in rows]


@router.get("/api/corrections/{cid}/frame")
def correction_frame(cid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(Correction, cid)
    if not c:
        raise HTTPException(404, "Not found")
    location_access(db, user, c.location_id)
    if not c.frame_path or not os.path.exists(c.frame_path):
        raise HTTPException(404, "No frame yet")
    return Response(open(c.frame_path, "rb").read(), media_type="image/jpeg")


@router.post("/edge/corrections/{cid}/frame")
async def edge_correction_frame(cid: int, request: Request, loc: Location = Depends(edge_location),
                                db: Session = Depends(get_db)):
    c = db.get(Correction, cid)
    if not c or c.location_id != loc.id:
        raise HTTPException(404, "Not found")
    data = await request.body()
    if not data or len(data) > 5_000_000 or data[:2] != b"\xff\xd8":
        raise HTTPException(422, "Expected a JPEG under 5MB")
    d = CORR_DIR / str(loc.id)
    d.mkdir(exist_ok=True)
    path = d / f"{c.id}.jpg"
    path.write_bytes(data)
    meta = {"correction_id": c.id, "location_id": loc.id, "table_id": c.table_id, "camera_id": c.camera_id,
            "system_state": c.system_state, "true_state": c.true_state, "dish_count": c.dish_count,
            "ts": c.ts.isoformat() + "Z", "edge_detections": None}
    try:
        meta["edge_detections"] = json.loads(request.headers.get("x-detections", "null"))
    except Exception:
        pass
    path.with_suffix(".json").write_text(json.dumps(meta, indent=1))
    c.frame_path = str(path)
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ health + metrics
@router.get("/healthz")
def healthz():
    return {"ok": True}


@router.get("/readyz")
def readyz(db: Session = Depends(get_db)):
    try:
        db.execute(text("select 1"))
    except Exception:
        raise HTTPException(503, "database unavailable")
    return {"ok": True}


@router.get("/metrics")
def metrics(request: Request, db: Session = Depends(get_db)):
    """Prometheus text format. Protect with TW_METRICS_TOKEN (Authorization: Bearer ...) when exposed publicly."""
    tok = os.environ.get("TW_METRICS_TOKEN")
    if tok and request.headers.get("authorization") != f"Bearer {tok}":
        raise HTTPException(401, "Unauthorized")
    now = utcnow()
    lines = ["# TYPE tablewatch_edge_online gauge"]
    for l in db.scalars(select(Location)):
        up = 1 if l.edge_last_seen and (now - l.edge_last_seen) < timedelta(seconds=90) else 0
        lines.append(f'tablewatch_edge_online{{location_id="{l.id}",location="{l.name}"}} {up}')
    lines += ["# TYPE tablewatch_tables gauge"]
    for st, n in db.execute(select(Table.state, func.count()).where(Table.kind == "table").group_by(Table.state)):
        lines.append(f'tablewatch_tables{{state="{st}"}} {n}')
    day = now - timedelta(days=1)
    n_alerts = db.scalar(select(func.count()).select_from(Notification).where(Notification.ts > day)) or 0
    lines += ["# TYPE tablewatch_alerts_24h gauge", f"tablewatch_alerts_24h {n_alerts}"]
    return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


# ------------------------------------------------------------------ edge self-update
@router.get("/edge/version")
def edge_version(loc: Location = Depends(edge_location)):
    if os.environ.get("TW_EDGE_AUTO_UPDATE", "1") != "1":
        return {"version": None, "sha256": None}
    import hashlib
    return {"version": edge_package.compute_version(), "sha256": hashlib.sha256(edge_package.build_tarball()).hexdigest()}


@router.get("/edge/package")
def edge_package_download(loc: Location = Depends(edge_location)):
    if os.environ.get("TW_EDGE_AUTO_UPDATE", "1") != "1":
        raise HTTPException(404, "Auto-update is disabled on this server")
    return Response(edge_package.build_tarball(), media_type="application/gzip")
