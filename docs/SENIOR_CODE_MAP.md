# Senior code map

FaceTrack was built on a senior student's face recognition project (25 files). This table records what happened to each of their files, so their work is credited.

Status: **kept** (used unchanged), **changed** (used, with our changes), **not published** (no longer used by FaceTrack, so left out of this repository). No senior file was deleted.

## Senior files (all 25)

| File | Status | Reason |
|---|---|---|
| `main.py` | changed | Same FastAPI app. Now creates the FaceTrack tables, purges the senior's stored photos and unencrypted embeddings, marks Missing out, protects admin routers, and serves the kiosk and admin pages. Their enroll, camera and recognize routers and the cleanup scheduler are no longer started. |
| `app/__init__.py` | kept | Empty package file. |
| `app/core/__init__.py` | kept | Empty package file. |
| `app/core/config.py` | changed | Senior's settings and thresholds kept. Added `.env` secret generation, time zone, 9-hour rule, check-out token lifetime, kiosk minimum face size, late cutoff, anti-spoofing heuristic settings, department and entrance lists. |
| `app/core/logger.py` | kept | Logging setup reused as is. |
| `app/services/__init__.py` | kept | Empty package file. |
| `app/services/face_analyzer.py` | kept | InsightFace detection and 512-dimension embedding wrapper reused as is. |
| `app/services/anti_spoofing.py` | changed | ONNX liveness model and download kept. The photo-attack heuristic was moved into functions with every constant made an adjustable setting; the skin-hue and saturation rules are off by default (they vary with skin tone and lighting). Added `check_detail()`, which returns the model score, attack score and each rule's penalty; `check()` returns the same final score as before. |
| `app/services/liveness.py` | changed | Frames are padded to 4:3 before resizing instead of being stretched (wide or tall frames lost their faces); optional minimum face size; models load on first use. Largest-face, liveness and embedding logic unchanged; each result also carries the liveness score parts for the temporary score log. Added `verify_window()` for the kiosk's multi-frame liveness check (detection only on the extra frames, embedding on the last). |
| `app/services/face_recognizer.py` | changed | Same FAISS matching and adjustable threshold, but the index is built in memory from encrypted templates and no longer saved to disk unencrypted; looks up the `employees` table. |
| `app/services/enrollment.py` | changed | Embedding extraction kept. Photos are now processed in memory and never saved (DR6), one encrypted template per employee (DR7), one clear face per photo (FR9), consent and identity check first (DR8, DR9), replace and delete (FR16). Its `_get_conn` now returns a connection to SQLite or PostgreSQL. |
| `app/services/settings_service.py` | changed | Threshold overrides reused. Added range rules and a single-query read for the new settings, and switched to the shared connection helper so it works on SQLite and PostgreSQL (and closes its connections). The auto-capture and cleanup settings are still listed but no longer do anything. |
| `app/services/attendance_service.py` | changed | One-row-per-day logic replaced by clock-in, clock-out, check-out tokens, statuses, manual entries with audit, filters and Excel export (FR4 to FR8, FR11 to FR13). The CSV export was dropped in favour of Excel. |
| `app/services/auto_capture.py` | not published | It saved face crops during recognition, which conflicts with NFR3 and NFR4. Not imported anywhere and no longer importable. |
| `app/services/cleanup.py` | not published | Its scheduler only deleted auto-captured photos, which no longer exist. Not started. |
| `app/controller/settings.py` | changed | Threshold settings API reused; now admin-only, and accepts the new kiosk, dashboard and anti-spoofing settings with range checks. |
| `app/controller/enroll.py` | not published | Saved photos to disk. Replaced by `app/controller/employees.py`; not registered and no longer importable. |
| `app/controller/recognize.py` | not published | Read the old attendance table. Replaced by `app/controller/attendance.py` and `scan_log`; not registered and no longer importable. |
| `app/controller/camera.py` | not published | Launched the OpenCV desktop window. Replaced by the browser kiosk (`app/controller/kiosk.py`); not registered. |
| `app/scripts/camera_stream.py` | not published | OpenCV desktop recognition loop, replaced by the browser kiosk. We removed its auto-capture call so frames can never be saved; it no longer imports. |
| `app/scripts/enroll_cli.py` | not published | Batch enrollment from photo folders, which conflicts with DR6. No longer importable. |
| `app/gui.py` | not published | Streamlit admin, replaced by the web admin portal at `/admin` (NFR9). |
| `requirements.txt` | not published | Senior's full environment (115 packages). FaceTrack installs the smaller `requirements-min.txt`. |
| `README.md` | changed | Replaced by the FaceTrack README. |
| `.gitignore` | changed | Already ignored `data/`, `models/`, `.venv/` and `.env`; extended for certificates, logs and media. |

## Files added by the FaceTrack team

| File | Purpose |
|---|---|
| `requirements-min.txt`, `requirements-dev.txt` | Runtime packages (including PyJWT for login tokens and psycopg with its pool for PostgreSQL); test-only tools (Playwright). |
| `docker-compose.yml`, `docker/postgres/pg_hba.conf` | PostgreSQL 17 (`pgvector/pgvector:pg17`) on 127.0.0.1 with TLS; plaintext network connections refused. |
| `app/core/database.py` | Schema (users, revoked_tokens, employees, face_templates, attendance, scan_log, door_events, audit_log) for SQLite and PostgreSQL, the psycopg adapter and pool, portable table and column helpers, admin seed, and the migration that lets older audit tables accept new actions. |
| `app/core/security.py` | Fernet encryption of embeddings, bcrypt password hashing. |
| `app/core/timeutil.py` | One clock in Asia/Kuala_Lumpur time; storage format, parsing, durations. |
| `app/core/auth.py` | `current_user` (401) and `require_admin` (403) route protection. |
| `app/services/audit_service.py` | Append-only, hash-chained audit log. |
| `app/services/face_templates.py` | Save, replace, delete and load encrypted face templates. |
| `app/services/employee_service.py` | Employee details validation, registration and list. |
| `app/services/auth_service.py` | Login with signed JWTs (HS256), token checks, logout by revoking the token ID, login audit. |
| `app/services/kiosk_service.py` | Kiosk scan: in-memory frames, liveness window (every frame must be live; lowest score used), match, attendance state, and the per-entrance lockout after repeated failed scans. Temporary liveness score log (`logs/liveness/`, numbers only) for the liveness investigation. |
| `app/services/dashboard_service.py` | Dashboard aggregates and the Power BI export. |
| `app/controller/employees.py`, `attendance.py`, `auth.py`, `kiosk.py`, `dashboard.py`, `pages.py` | API routes and the `/kiosk` and `/admin` pages. |
| `app/static/css/theme.css` | Shared palette and components. |
| `app/static/kiosk/` | Kiosk screens 1 to 14, camera handling, live timer, preview mode. |
| `app/static/admin/` | Admin portal: login, history, manual entry, register, employees, delete confirmation, dashboard. |
| `scripts/seed_demo.py` | Sample data (`is_demo = 1`) and `--clear`. |
| `scripts/make_dev_cert.py` | Self-signed TLS certificate for HTTPS and the database's TLS on localhost. |
| `scripts/liveness_eval.py` | Liveness score distribution for a folder of sample images or a short webcam capture, using the kiosk's own frame path. |
| `scripts/migrate_sqlite_to_pg.py` | Copies a SQLite database into PostgreSQL with the same ids and checks counts, templates and the audit hash chain. |
| `tests/` | 255 tests (241 unit tests plus `test_hybrid.py`) and 7 Docker tests (`test_hybrid_docker.py`) (`test_*.py`) for SQLite and PostgreSQL, and the end-to-end scripts `e2e_kiosk.py` and `e2e_admin.py` with their database helper `e2e_db.py`. |
| `README.md`, `docs/RUN_GUIDE.md`, `docs/HYBRID_DESIGN.md`, `docs/SENIOR_CODE_MAP.md`, `.env.example` | Project documentation and configuration template. |

## Hybrid split (November 2026)

| File | What changed and why |
|---|---|
| `main.py` (senior) | Now `create_app(role)`: mounts only the routers of the zone set by `FACETRACK_ROLE` (office, cloud or all), starts the office sync worker. The senior's lifespan and exception handler are kept. |
| `app/core/config.py` (senior) | New settings for the zone, the cloud address, the service token and sync timing; `.env` gains the two database passwords and the service token; containers skip `.env` writing. |
| `app/services/enrollment.py` (adapted from the senior) | Refuses photos outside the office zone; face delete in the cloud queues a command instead of touching templates. |
| `app/core/database.py`, `app/core/auth.py`, `app/services/audit_service.py`, `attendance_service.py`, `employee_service.py`, `app/controller/employees.py`, `pages.py`, `app/static/admin/admin.js`, `index.html` | Zone-specific tables; office checks admin tokens with the cloud; office audit writes become events; check-in, check-out, manual entry and employee changes queue events or commands; photo upload sent to office-api. |
| New: `app/core/zone.py`, `app/services/sync_contract.py`, `sync_outbox.py`, `sync_office.py`, `sync_cloud.py`, `cloud_client.py`, `app/controller/internal.py` | The allow-list, the office outbox and worker, the cloud event and command handling, and the service-token endpoints. |
| New: `docker/app/Dockerfile`, `.dockerignore`, `docker-compose.yml` (rewritten), `scripts/hybrid_evidence.ps1`, `docs/HYBRID_DESIGN.md` | Containers, networks, evidence script (its output in `docs/hybrid-evidence/` is git-ignored). |
