import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("TW_DATA_DIR", ROOT / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
SNAP_DIR = DATA_DIR / "snapshots"
SNAP_DIR.mkdir(parents=True, exist_ok=True)

def _normalize_db_url(u: str) -> str:
    # Accept what hosting providers hand out (postgres://, postgresql://) and use the modern psycopg driver.
    if u.startswith("postgres://"):
        u = "postgresql://" + u[len("postgres://"):]
    if u.startswith("postgresql://"):
        u = "postgresql+psycopg://" + u[len("postgresql://"):]
    return u


DB_URL = _normalize_db_url(os.environ.get("TW_DB_URL", f"sqlite:///{DATA_DIR / 'tablewatch.db'}"))


def _secret() -> str:
    env = os.environ.get("TW_SECRET")
    if env:
        return env
    f = DATA_DIR / ".secret"
    if not f.exists():
        f.write_text(secrets.token_hex(32))
    return f.read_text().strip()


SECRET = _secret()
TOKEN_HOURS = 24 * 7

# Web Push (optional). Generate keys with: python scripts/gen_vapid.py
VAPID_PUBLIC = os.environ.get("TW_VAPID_PUBLIC", "")
VAPID_PRIVATE = os.environ.get("TW_VAPID_PRIVATE", "")
VAPID_SUBJECT = os.environ.get("TW_VAPID_SUBJECT", "mailto:admin@example.com")

TICK_SECONDS = float(os.environ.get("TW_TICK_SECONDS", "5"))
FRONTEND_DIR = ROOT / "frontend"

PUBLIC_URL = os.environ.get("TW_PUBLIC_URL", "").rstrip("/")   # e.g. https://app.tablewatch.example (used in e-mail links)
ENV = os.environ.get("TW_ENV", "development")
LOCK_AFTER = 8          # failed logins before the account is locked
LOCK_MINUTES = 15


def validate_production() -> list[str]:
    """Refuse to start in production with an unsafe setup; returns warnings for softer problems."""
    errors, warnings = [], []
    if not os.environ.get("TW_SECRET") or len(os.environ["TW_SECRET"]) < 32:
        errors.append("TW_SECRET must be set to a long random string (32+ chars): openssl rand -hex 32")
    if not PUBLIC_URL.startswith("https://"):
        errors.append("TW_PUBLIC_URL must be your https:// address (used in e-mails; HTTPS is required for phone alerts)")
    if DB_URL.startswith("sqlite"):
        warnings.append("Using SQLite. Fine for one small site; use PostgreSQL (TW_DB_URL) for several restaurants.")
    if not os.environ.get("TW_SMTP_HOST"):
        errors.append("TW_SMTP_HOST is not set: password-reset and verification e-mails could not be sent")
    if not VAPID_PRIVATE:
        warnings.append("No Web Push keys (scripts/gen_vapid.py): waiters only get alerts while their page is open.")
    if not os.environ.get("TW_METRICS_TOKEN"):
        warnings.append("TW_METRICS_TOKEN not set: /metrics is public. Set a token or block it at the proxy.")
    if os.environ.get("TW_TRUSTED_PROXY") != "1":
        warnings.append("TW_TRUSTED_PROXY=1 is not set: behind a proxy every visitor looks like one IP to the rate limiter.")
    if errors:
        raise RuntimeError("Unsafe production configuration:\n  - " + "\n  - ".join(errors))
    return warnings
