from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker

from .config import DB_URL

connect_args = {"check_same_thread": False} if DB_URL.startswith("sqlite") else {}
engine = create_engine(DB_URL, connect_args=connect_args, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def ensure_columns() -> list[str]:
    """Add columns that newer code expects to an older database (SQLite/Postgres). Not a full migration tool."""
    added = []
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(engine.dialect)}'
                if col.server_default is not None:
                    arg = col.server_default.arg
                    ddl += " DEFAULT " + (arg.text if hasattr(arg, "text") else
                                          str(arg.compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True})))
                conn.execute(text(ddl))
                added.append(f"{table.name}.{col.name}")
    return added


def schema_status() -> tuple[str | None, str | None]:
    """(database revision, code revision). Production refuses to start unless they match (run: alembic upgrade head)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from .config import ROOT
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    head = ScriptDirectory.from_config(cfg).get_current_head()
    with engine.connect() as conn:
        try:
            cur = conn.execute(text("select version_num from alembic_version")).scalar()
        except Exception:
            cur = None
    return cur, head
