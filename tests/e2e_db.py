# tests/e2e_db.py
# Database helpers shared by tests/e2e_kiosk.py and tests/e2e_admin.py (stage 3).
#
# Without --database-url the end-to-end scripts use a new SQLite file in their --out
# folder, as before. With --database-url they use that PostgreSQL database, which is
# dropped and created again first, so its name must contain "e2e" or "test".
# The server is always started with DATABASE_URL set explicitly (empty for SQLite), so a
# DATABASE_URL enabled in .env can never send an end-to-end run to the real database.
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DATABASE_URL = ""
SQLITE_FILE: Path | None = None


def configure(database_url: str, out: Path) -> str:
    """Choose the database for this run; recreate it when it is PostgreSQL. Returns a label."""
    global DATABASE_URL, SQLITE_FILE
    DATABASE_URL = database_url or ""
    SQLITE_FILE = out / "e2e.db"
    if not DATABASE_URL:
        return f"SQLite ({SQLITE_FILE.name} in --out)"
    import psycopg
    name = urlparse(DATABASE_URL).path.lstrip("/")
    if not name or not ("e2e" in name or "test" in name):
        raise SystemExit("--database-url must name a scratch database (its name must contain 'e2e' or 'test'): "
                         "it is dropped and created again.")
    admin_url = urlunparse(urlparse(DATABASE_URL)._replace(path="/postgres"))
    from app.core.database import resolve_url
    with psycopg.connect(resolve_url(admin_url), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{name}"')
    host = urlparse(DATABASE_URL).hostname
    return f"PostgreSQL (database {name} on {host}, created fresh)"


def server_env(base: dict, out: Path) -> dict:
    """Environment for the app server and scripts: database plus scratch paths."""
    env = dict(base, INDEX_PATH=str(out / "e2e.index"), ENROLLMENT_DIR=str(out / "enrollment"),
               DATABASE_URL=DATABASE_URL, DB_PATH=str(SQLITE_FILE),
               LIVENESS_LOG_DIR=str(out / "liveness_log"))   # keep the real logs/ folder clean
    return env


def connect():
    """A connection to this run's database. execute() takes '?' placeholders on both."""
    if not DATABASE_URL:
        conn = sqlite3.connect(SQLITE_FILE)
        conn.row_factory = sqlite3.Row
        return conn
    import psycopg
    from app.core.database import PgConnection, _pg_row_factory
    from app.core.database import resolve_url
    return PgConnection(psycopg.connect(resolve_url(DATABASE_URL), row_factory=_pg_row_factory))
