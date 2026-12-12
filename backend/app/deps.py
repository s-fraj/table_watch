from fastapi import Depends, Header, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import get_db
from .models import Location, User, UserLocation
from .security import decode_token


def user_from_token(db: Session, token: str | None) -> User | None:
    d = decode_token(token) if token else None
    if not d:
        return None
    user = db.get(User, d[0])
    # A password change / "sign out everywhere" bumps token_version, which kills older tokens.
    return user if user and (user.token_version or 0) == d[1] else None


def current_user(authorization: str | None = Header(default=None), db: Session = Depends(get_db)) -> User:
    token = authorization[7:] if authorization and authorization.lower().startswith("bearer ") else None
    user = user_from_token(db, token)
    if not user:
        raise HTTPException(401, "Not signed in")
    return user


def owner_only(user: User = Depends(current_user)) -> User:
    if user.role != "owner":
        raise HTTPException(403, "Owner only")
    return user


def location_access(db: Session, user: User, loc_id: int) -> Location:
    loc = db.get(Location, loc_id)
    if not loc or loc.org_id != user.org_id:
        raise HTTPException(404, "Location not found")
    if user.role != "owner":
        ok = db.get(UserLocation, (user.id, loc_id))
        if not ok:
            raise HTTPException(404, "Location not found")
    return loc


def edge_location(x_edge_key: str | None = Header(default=None), db: Session = Depends(get_db)) -> Location:
    loc = db.scalar(select(Location).where(Location.edge_key == x_edge_key)) if x_edge_key else None
    if not loc:
        raise HTTPException(401, "Bad edge key")
    return loc
