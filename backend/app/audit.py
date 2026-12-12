"""Audit trail: one helper, called from every route that changes something."""
from sqlalchemy.orm import Session

from .models import AuditLog, utcnow

SECRET_KEYS = {"password", "pw_hash", "token", "edge_key", "pos_secret", "pos_key", "totp_secret", "code"}


def clean(d):
    if isinstance(d, dict):
        return {k: ("***" if k in SECRET_KEYS else clean(v)) for k, v in d.items()}
    if isinstance(d, list):
        return [clean(x) for x in d]
    return d


def log(db: Session, org_id: int | None, action: str, *, actor: str = "system", location_id: int | None = None,
        entity: str = "", detail: dict | None = None, ip: str = "") -> None:
    db.add(AuditLog(org_id=org_id, location_id=location_id, actor=actor[:80], action=action, entity=entity[:80],
                    detail=clean(detail) if detail else None, ip=ip[:64], ts=utcnow()))


def actor_of(user) -> str:
    return f"user:{user.id} {user.name or user.email}"
