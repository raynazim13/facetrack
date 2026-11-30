# scripts/migrate_sqlite_to_pg.py
# Copy a FaceTrack SQLite database into PostgreSQL (stage 3).
#
#   .venv\Scripts\python scripts\migrate_sqlite_to_pg.py --database-url postgresql://facetrack:<password>@127.0.0.1:5432/facetrack
#   .venv\Scripts\python scripts\migrate_sqlite_to_pg.py --sqlite data\db\faces.db --database-url ... --replace
#
# --sqlite         source file (default: the app's db_path, data\db\faces.db)
# --database-url   target PostgreSQL database (default: DATABASE_URL from .env)
# --replace        empty the target's FaceTrack tables first (otherwise a non-empty target is refused)
#
# What it does, in one transaction (all or nothing):
#   1. creates the FaceTrack schema in the target if needed (no admin is seeded, so the
#      source's users keep their ids);
#   2. copies every FaceTrack table in foreign-key order with the original ids. Face
#      templates are copied byte for byte: they stay Fernet-encrypted (DR7) and the key
#      in .env still decrypts them;
#   3. moves each id counter past the highest copied id;
#   4. checks row counts, that every template is byte-identical, and that the audit
#      log's hash chain still verifies in the target (its hashes do not include the ids).
# Tables from the senior's version (persons, enrollment_images, embedding_sessions) and
# the old sessions table are not copied.
import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg  # noqa: E402

from app.core import database  # noqa: E402
from app.core.config import settings  # noqa: E402

ID_TABLES = ["users", "attendance", "scan_log", "door_events", "audit_log"]


def target_columns(pg, table: str) -> list[str]:
    rows = pg.execute("SELECT column_name FROM information_schema.columns "
                      "WHERE table_schema = current_schema() AND table_name = %s ORDER BY ordinal_position",
                      (table,)).fetchall()
    return [r[0] for r in rows]


def migrate(sqlite_path: Path, url: str, replace: bool = False) -> dict:
    if not sqlite_path.exists():
        raise SystemExit(f"Source not found: {sqlite_path}")
    src = sqlite3.connect(sqlite_path)
    src.row_factory = sqlite3.Row
    src_tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    report = {"copied": {}, "checks": {}}

    with psycopg.connect(database.resolve_url(url)) as pg:   # one transaction: committed only if everything succeeds
        for stmt in database.schema_statements("postgres"):
            pg.execute(stmt)
        existing = {t: pg.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in database.TABLES}
        if any(existing.values()):
            if not replace:
                filled = ", ".join(f"{t} {n}" for t, n in existing.items() if n)
                raise SystemExit(f"The target already has FaceTrack data ({filled}). Use --replace to empty it first.")
            pg.execute(f"TRUNCATE {', '.join(database.TABLES)} RESTART IDENTITY CASCADE")

        for table in database.TABLES:
            if table not in src_tables:
                report["copied"][table] = 0
                continue
            cols = [c for c in target_columns(pg, table)
                    if c in {r[1] for r in src.execute(f"PRAGMA table_info({table})")}]
            order = " ORDER BY id" if "id" in cols else ""
            rows = [tuple(r) for r in src.execute(f"SELECT {', '.join(cols)} FROM {table}{order}")]
            if rows:
                marks = ", ".join(["%s"] * len(cols))
                with pg.cursor() as cur:
                    cur.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks})", rows)
            report["copied"][table] = len(rows)

        for table in ID_TABLES:   # next new row gets an id after the copied ones
            pg.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                       f"COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)")

        # Checks before committing
        for table in database.TABLES:
            n = pg.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if n != report["copied"][table]:
                raise SystemExit(f"Row count mismatch in {table}: copied {report['copied'][table]}, found {n}")
        report["checks"]["row counts"] = "match"
        if "face_templates" in src_tables:
            src_t = {r[0]: bytes(r[1]) for r in src.execute("SELECT employee_id, embedding FROM face_templates")}
            dst_t = {r[0]: bytes(r[1]) for r in pg.execute("SELECT employee_id, embedding FROM face_templates")}
            if src_t != dst_t:
                raise SystemExit("Face templates differ after copying")
            report["checks"]["face templates"] = f"{len(dst_t)} byte-identical (still encrypted)"
    src.close()

    # Audit chain, checked through the app's own code against the target database
    previous = settings.database_url
    settings.database_url = url
    try:
        from app.services import audit_service
        chain = audit_service.verify_chain()
    finally:
        settings.database_url = previous
        database.close_pools()
    if not chain["ok"]:
        raise SystemExit(f"Audit hash chain does not verify in the target (first bad id {chain['first_bad_id']})")
    report["checks"]["audit hash chain"] = f"verifies ({chain['checked']} entries)"
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Copy a FaceTrack SQLite database into PostgreSQL.")
    ap.add_argument("--sqlite", type=Path, default=Path(settings.db_path), help="source SQLite file")
    ap.add_argument("--database-url", default=settings.database_url, help="target PostgreSQL URL (default: DATABASE_URL)")
    ap.add_argument("--replace", action="store_true", help="empty the target's FaceTrack tables first")
    args = ap.parse_args()
    if not args.database_url:
        raise SystemExit("No target: pass --database-url or set DATABASE_URL in .env")
    report = migrate(args.sqlite, args.database_url, args.replace)
    print(f"Migrated {args.sqlite} to PostgreSQL")
    for table, n in report["copied"].items():
        print(f"  {table:15s} {n} rows")
    for name, result in report["checks"].items():
        print(f"  check: {name}: {result}")


if __name__ == "__main__":
    main()
