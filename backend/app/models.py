"""Multi-tenant data model: Org -> Location -> Camera / Table(zone) -> Session / Event."""
import secrets
from datetime import datetime

from sqlalchemy import (JSON, Boolean, Column, DateTime, Float, ForeignKey,
                        Integer, String, Text, false, true, text)
from sqlalchemy.orm import relationship

from .db import Base


def utcnow() -> datetime:
    # Naive UTC everywhere in the DB; converted to the location tz only for reports.
    return datetime.utcnow()


def new_token() -> str:
    return secrets.token_urlsafe(24)


class Org(Base):
    __tablename__ = "orgs"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    created_at = Column(DateTime, default=utcnow)


class User(Base):
    """Only two roles log in: 'owner' and 'manager'. Waiters never log in (see Staff)."""
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("orgs.id"), nullable=False, index=True)
    email = Column(String, unique=True, nullable=False)
    name = Column(String, default="")
    pw_hash = Column(String, nullable=False)
    role = Column(String, nullable=False)  # owner | manager
    created_at = Column(DateTime, default=utcnow)
    # account safety
    email_verified = Column(Boolean, default=False, server_default=false())
    token_version = Column(Integer, default=0, server_default=text("0"))   # bump = sign out everywhere
    failed_logins = Column(Integer, default=0, server_default=text("0"))
    locked_until = Column(DateTime, nullable=True)
    totp_secret = Column(String, nullable=True)
    totp_enabled = Column(Boolean, default=False, server_default=false())
    recovery_codes = Column(JSON, nullable=True)   # sha256 hashes of unused one-time codes


class UserLocation(Base):
    """Which locations a manager may access (owners access all)."""
    __tablename__ = "user_locations"
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    location_id = Column(Integer, ForeignKey("locations.id"), primary_key=True)


class Location(Base):
    __tablename__ = "locations"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("orgs.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    address = Column(String, default="")
    tz = Column(String, default="UTC")
    open_hour = Column(Integer, default=9)     # local hour, 0-23
    close_hour = Column(Integer, default=23)   # local hour, 1-24 (must be > open_hour)
    edge_key = Column(String, default=new_token, unique=True)
    # alert rules
    wait_alert_min = Column(Float, default=5.0)    # seated, not served -> alert waiter
    clean_alert_min = Column(Float, default=3.0)   # empty, not cleaned -> alert staff
    default_dwell_min = Column(Float, default=45.0)  # used for ETA until history exists
    # edge-detector tuning (served to the edge box)
    seat_confirm_s = Column(Integer, default=60)   # person must stay this long -> seated
    leave_confirm_s = Column(Integer, default=30)  # zone empty this long -> vacated
    # automatic served/cleaned from dishes seen on the table (off until you've verified accuracy)
    auto_status = Column(Boolean, default=False, server_default=false())
    auto_served_items = Column(Integer, default=2, server_default=text("2"))   # new items vs. table setting => served
    auto_clean_wait_s = Column(Integer, default=60, server_default=text("60"))  # table bare this long => cleaned
    # detection tuning (served to the edge box, no code change needed to adjust)
    det_conf = Column(Float, default=0.35, server_default=text("0.35"))        # person confidence
    dish_conf = Column(Float, default=0.25, server_default=text("0.25"))       # dish confidence
    still_window_s = Column(Float, default=10.0, server_default=text("10"))    # must sit still this long...
    still_max_move = Column(Float, default=0.06, server_default=text("0.06"))  # ...moving less than this (fraction of frame)
    # POS webhook
    pos_key = Column(String, nullable=True, unique=True)
    pos_secret = Column(String, nullable=True)
    # ops
    offline_alerted = Column(Boolean, default=False, server_default=false())
    queue_count = Column(Integer, default=0)
    queue_updated = Column(DateTime, nullable=True)
    edge_last_seen = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)

    cameras = relationship("Camera", cascade="all, delete-orphan")
    tables = relationship("Table", cascade="all, delete-orphan")


class Camera(Base):
    __tablename__ = "cameras"
    id = Column(Integer, primary_key=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    # rtsp://user:pass@ip:554/stream, http://phone:8080/video, a video file path, or "0" for a webcam
    url = Column(String, nullable=False)
    status = Column(String, default="untested")  # untested | testing | ok | failed
    status_msg = Column(String, default="")
    snapshot_requested = Column(Boolean, default=True)
    snapshot_at = Column(DateTime, nullable=True)
    last_seen = Column(DateTime, nullable=True)
    capture_requested = Column(Boolean, default=False, server_default=false())  # edge: upload a frame for a correction


class Table(Base):
    """A zone drawn on a camera view. kind='table' has a state machine; kind='queue' counts people."""
    __tablename__ = "tables"
    id = Column(Integer, primary_key=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=False, index=True)
    camera_id = Column(Integer, ForeignKey("cameras.id"), nullable=True)
    kind = Column(String, default="table")      # table | queue
    name = Column(String, nullable=False)       # T01
    area = Column(String, default="")           # "Terrace", "Main room"
    polygon = Column(JSON, default=list)        # [[x,y],...] normalised 0..1
    state = Column(String, default="free")      # free | seated | served | dirty
    state_since = Column(DateTime, default=utcnow)
    seated_at = Column(DateTime, nullable=True)
    served_at = Column(DateTime, nullable=True)
    alerted_wait = Column(Boolean, default=False)
    alerted_clean = Column(Boolean, default=False)
    # dish counting (objects such as cups/plates/cutlery inside the zone, smoothed by the edge box)
    dish_count = Column(Integer, nullable=True)
    dish_changed_at = Column(DateTime, nullable=True)
    dish_free_count = Column(Integer, nullable=True)  # count while the table was free = the table setting
    dish_baseline = Column(Integer, nullable=True)    # setting recorded when the party sat down
    pos_ref = Column(String, nullable=True)           # the POS system's name/id for this table
    manual_at = Column(DateTime, nullable=True)       # last manual reset/correction (edge re-syncs must not undo it)
    # floor map (fractions of the map canvas, 0..1)
    layout_x = Column(Float, nullable=True)
    layout_y = Column(Float, nullable=True)
    layout_w = Column(Float, nullable=True)
    layout_h = Column(Float, nullable=True)
    shape = Column(String, default="rect", server_default=text("'rect'"))  # rect | round


class TableSession(Base):
    """One party's stay at a table. Source for reports and dwell-time ETA."""
    __tablename__ = "table_sessions"
    id = Column(Integer, primary_key=True)
    location_id = Column(Integer, ForeignKey("locations.id"), index=True)
    table_id = Column(Integer, ForeignKey("tables.id"), index=True)
    seated_at = Column(DateTime, nullable=False)
    served_at = Column(DateTime, nullable=True)
    left_at = Column(DateTime, nullable=True)


class Event(Base):
    __tablename__ = "events"
    id = Column(Integer, primary_key=True)
    location_id = Column(Integer, ForeignKey("locations.id"), index=True)
    table_id = Column(Integer, nullable=True)
    type = Column(String)  # seated | served | vacated | cleaned | reset
    source = Column(String, default="")
    ts = Column(DateTime, default=utcnow, index=True)


class Staff(Base):
    """Waiters / cleaners. No password: they open a personal link and get push alerts."""
    __tablename__ = "staff"
    id = Column(Integer, primary_key=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    token = Column(String, default=new_token, unique=True)
    push_sub = Column(JSON, nullable=True)  # Web Push subscription
    areas = Column(JSON, nullable=True)     # sections this person covers; empty/None = everything
    on_shift = Column(Boolean, default=True, server_default=true())


class Notification(Base):
    __tablename__ = "notifications"
    id = Column(Integer, primary_key=True)
    location_id = Column(Integer, ForeignKey("locations.id"), index=True)
    table_id = Column(Integer, nullable=True)
    kind = Column(String)  # wait | clean
    message = Column(Text)
    ts = Column(DateTime, default=utcnow, index=True)


class AuditLog(Base):
    """Who changed what. Never edited; shown to owners (all) and managers (their locations)."""
    __tablename__ = "audit_log"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, index=True)
    location_id = Column(Integer, index=True, nullable=True)
    actor = Column(String, default="")      # "user:3 Mary", "staff:2 Ada", "edge", "pos", "system"
    action = Column(String, index=True)     # table.served, settings.update, auth.login ...
    entity = Column(String, default="")     # table:12
    detail = Column(JSON, nullable=True)    # before/after etc. (never secrets)
    ip = Column(String, default="")
    ts = Column(DateTime, default=utcnow, index=True)


class Correction(Base):
    """'This was wrong': what the system said vs. the truth, plus a camera frame to learn from."""
    __tablename__ = "corrections"
    id = Column(Integer, primary_key=True)
    location_id = Column(Integer, ForeignKey("locations.id"), index=True)
    table_id = Column(Integer, nullable=True)
    camera_id = Column(Integer, nullable=True)
    system_state = Column(String)
    true_state = Column(String)
    dish_count = Column(Integer, nullable=True)
    by = Column(String, default="")
    frame_path = Column(String, nullable=True)   # set when the edge box uploads the frame
    ts = Column(DateTime, default=utcnow)


class DiscoveryJob(Base):
    """Cloud <-> edge mailbox for camera discovery (the browser can't scan the restaurant network)."""
    __tablename__ = "discovery_jobs"
    id = Column(Integer, primary_key=True)
    location_id = Column(Integer, ForeignKey("locations.id"), index=True)
    kind = Column(String)                 # scan | resolve
    params = Column(JSON, nullable=True)  # resolve: {ip, port, username, password, xaddr}
    status = Column(String, default="pending")  # pending | done | failed
    result = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class AuthToken(Base):
    """One-time tokens for e-mail verification and password reset (only the hash is stored)."""
    __tablename__ = "auth_tokens"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    purpose = Column(String)              # verify | reset
    token_hash = Column(String, index=True)
    expires_at = Column(DateTime)
    used_at = Column(DateTime, nullable=True)
