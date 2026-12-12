"""Camera discovery: the browser asks, the edge box (inside the restaurant network) scans and answers."""
import re
from datetime import timedelta

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import audit
from .db import get_db
from .deps import current_user, edge_location, location_access
from .models import Camera, DiscoveryJob, Location, User, utcnow

router = APIRouter()


def mask(uri: str) -> str:
    return re.sub(r"(://[^:/@\s]+:)[^@/\s]+@", r"\1***@", uri)


def _job(db: Session, user: User, jid: int) -> DiscoveryJob:
    j = db.get(DiscoveryJob, jid)
    if not j:
        raise HTTPException(404, "Not found")
    location_access(db, user, j.location_id)
    return j


@router.post("/api/locations/{loc_id}/discovery/scan")
def start_scan(loc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    loc = location_access(db, user, loc_id)
    if not loc.edge_last_seen or utcnow() - loc.edge_last_seen > timedelta(seconds=90):
        raise HTTPException(409, "The camera box at this restaurant is offline, so it can't look for cameras. "
                                 "Start it first (see Settings → Camera box connection).")
    j = DiscoveryJob(location_id=loc_id, kind="scan")
    db.add(j)
    db.commit()
    return {"id": j.id}


@router.post("/api/locations/{loc_id}/discovery/resolve")
def start_resolve(loc_id: int, body: dict = Body(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Ask the camera (via the edge box) for its RTSP addresses, using the camera's own user/password."""
    loc = location_access(db, user, loc_id)
    ip = str(body.get("ip", "")).strip()
    if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip):
        raise HTTPException(422, "Camera IP address is required")
    params = {"ip": ip, "xaddr": str(body.get("xaddr") or ""), "username": str(body.get("username", ""))[:80],
              "password": str(body.get("password", ""))[:120]}
    if params["xaddr"] and not params["xaddr"].startswith("http://"):
        raise HTTPException(422, "Bad camera service address")
    j = DiscoveryJob(location_id=loc_id, kind="resolve", params=params)
    db.add(j)
    audit.log(db, user.org_id, "camera.discovery_resolve", actor=audit.actor_of(user), location_id=loc_id, detail={"ip": ip})
    db.commit()
    return {"id": j.id}


@router.get("/api/discovery/{jid}")
def job_status(jid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    j = _job(db, user, jid)
    res = j.result
    if j.status == "done" and j.kind == "resolve" and res:   # never send the camera password back to the browser
        res = {"streams": [{**s, "uri": mask(s["uri"])} for s in res.get("streams", [])], "guessed": res.get("guessed", False)}
    return {"id": j.id, "kind": j.kind, "status": j.status, "result": res}


@router.post("/api/discovery/{jid}/use")
def use_stream(jid: int, body: dict = Body(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Create the camera from a discovered stream (the real address, with credentials, stays server-side)."""
    j = _job(db, user, jid)
    streams = (j.result or {}).get("streams", []) if j.status == "done" and j.kind == "resolve" else []
    idx = body.get("index")
    if not isinstance(idx, int) or not 0 <= idx < len(streams):
        raise HTTPException(422, "Pick one of the discovered streams")
    name = str(body.get("name") or "Camera").strip()[:80] or "Camera"
    c = Camera(location_id=j.location_id, name=name, url=streams[idx]["uri"], status="testing", snapshot_requested=True)
    db.add(c)
    db.flush()
    audit.log(db, user.org_id, "camera.add", actor=audit.actor_of(user), location_id=j.location_id, entity=f"camera:{c.id}",
              detail={"name": name, "url": mask(c.url), "via": "discovery"})
    db.commit()
    return {"id": c.id}


# ------------------------------------------------------------------ edge side
@router.post("/edge/discovery/{jid}")
def edge_job_result(jid: int, body: dict = Body(...), loc: Location = Depends(edge_location), db: Session = Depends(get_db)):
    j = db.get(DiscoveryJob, jid)
    if not j or j.location_id != loc.id:
        raise HTTPException(404, "Not found")
    j.status = "done" if body.get("status") == "done" else "failed"
    j.result = body.get("result")
    if j.params and "password" in j.params:                  # don't keep the camera password around
        j.params = {**j.params, "password": "***"}
    db.commit()
    return {"ok": True}


def pending_jobs(db: Session, loc_id: int) -> list[dict]:
    db.execute(delete(DiscoveryJob).where(DiscoveryJob.created_at < utcnow() - timedelta(hours=1)))
    rows = db.scalars(select(DiscoveryJob).where(DiscoveryJob.location_id == loc_id, DiscoveryJob.status == "pending")
                      .order_by(DiscoveryJob.id).limit(5))
    return [{"id": j.id, "kind": j.kind, "params": j.params} for j in rows]
