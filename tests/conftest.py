# tests/conftest.py
# Every test gets its own empty database and a throwaway encryption key,
# so tests never touch data/ or the real .env.
#
# Databases (stage 3):
#   - SQLite (default): a new file per test in pytest's tmp_path.
#   - PostgreSQL: set FACETRACK_TEST_DATABASE_URL to a dedicated test database, e.g.
#       postgresql://facetrack:<password>@127.0.0.1:5432/facetrack_test
#     Every FaceTrack table is emptied before each test. The database name must contain
#     "test", so the suite can never wipe the real database.
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from cryptography.fernet import Fernet

# Set secrets before any app module is imported, so config.py never writes .env during tests.
os.environ.setdefault("FERNET_KEY", Fernet.generate_key().decode())
os.environ.setdefault("SESSION_SECRET", "test-session-secret-for-jwt-signing-0123456789")  # 32+ chars
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-pass")
os.environ.setdefault("BCRYPT_ROUNDS", "4")  # fast hashing in tests only
os.environ.setdefault("POSTGRES_PASSWORD", "test-only-not-used")
# Never let tests reach the real database named in .env: SQLite unless a dedicated
# test database is given in FACETRACK_TEST_DATABASE_URL (environment beats .env).
TEST_DATABASE_URL = os.environ.get("FACETRACK_TEST_DATABASE_URL", "")
if TEST_DATABASE_URL and "test" not in urlparse(TEST_DATABASE_URL).path:
    raise RuntimeError("FACETRACK_TEST_DATABASE_URL must name a test database (its name must contain 'test'): "
                       "the suite empties every table before each test.")
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
ON_POSTGRES = bool(TEST_DATABASE_URL)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from app.core import database  # noqa: E402
from app.core.config import settings  # noqa: E402


def login_as(client, username="admin", password=None):
    """Log a TestClient in; the session cookie is then sent automatically."""
    r = client.post("/api/auth/login",
                    json={"username": username, "password": password or settings.admin_password})
    assert r.status_code == 200, r.json()
    return r


def _reset_postgres() -> None:
    """Empty every FaceTrack table (and drop tables some tests create) in the test database."""
    with database._raw_connection() as conn:
        for legacy in ("persons", "enrollment_images", "embedding_sessions", "users_new"):
            conn.execute(f"DROP TABLE IF EXISTS {legacy}")
        present = [t for t in database.TABLES if t in database.table_names(conn)]
        if present:
            conn.execute(f"TRUNCATE {', '.join(present)} RESTART IDENTITY CASCADE")


def db_contains(needle: bytes, db_file: Path) -> bool:
    """True if these bytes are stored anywhere in the test database.
    SQLite: searches the whole database file. PostgreSQL: searches every text and
    binary column of every FaceTrack table (live rows)."""
    if not ON_POSTGRES:
        return needle in Path(db_file).read_bytes()
    with database.get_db() as conn:
        for table in database.TABLES:
            for col, typ in database.column_types(conn, table).items():
                if typ == "BYTEA":
                    expr = col
                elif typ in ("TEXT", "CHARACTER VARYING"):
                    expr = f"convert_to({col}, 'UTF8')"
                else:
                    continue
                if conn.execute(f"SELECT 1 FROM {table} WHERE position(? IN {expr}) > 0 LIMIT 1",
                                (needle,)).fetchone():
                    return True
    return False


@pytest.fixture(autouse=True)
def temp_db(tmp_path, tmp_path_factory, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    # temporary liveness score log: outside tmp_path, so "no files stored" checks stay exact
    monkeypatch.setattr(settings, "liveness_log_dir", tmp_path_factory.mktemp("liveness_log"))
    from app.services import kiosk_service
    kiosk_service._fails.clear()          # kiosk lockout state lives in server memory
    kiosk_service._locked_until.clear()
    monkeypatch.setattr(settings, "index_path", tmp_path / "test.index")
    monkeypatch.setattr(settings, "enrollment_dir", tmp_path / "enrollment")
    if ON_POSTGRES:
        _reset_postgres()
    database._initialised.clear()
    database.init_db()
    from app.services.face_recognizer import faceRecognizer
    faceRecognizer._loaded = False  # rebuild the in-memory index from this test's DB
    yield tmp_path / "test.db"
    database._initialised.clear()
    faceRecognizer._loaded = False
