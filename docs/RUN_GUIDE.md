# FaceTrack run guide

For setting up FaceTrack on a fresh Windows laptop. Run every command in **PowerShell** from the project folder.

FaceTrack runs in two ways:
- **Hybrid deployment** (section 2a): an office zone and a simulated cloud zone in Docker, started with one `docker compose up -d`. See `docs/HYBRID_DESIGN.md` for the design.
- **Single process** (sections 2 and 3): one server on the host with SQLite (or PostgreSQL). Used for development, the unit tests and the end-to-end scripts.

The screens look and behave the same in both.

## 1. Install (once)

1. Install **Python 3.12** from python.org (tick "Add python.exe to PATH") and **Git**.
2. Get the code and create the virtual environment:
   ```
   git clone https://github.com/raynazim13/facetrack.git FaceTrack
   cd FaceTrack
   copy .env.example .env
   py -3.12 -m venv .venv
   .venv\Scripts\python -m pip install --upgrade pip
   .venv\Scripts\python -m pip install -r requirements-min.txt
   ```
3. If the install fails while building **insightface**, install the **Microsoft C++ Build Tools** (workload "Desktop development with C++"), then run the last command again.

## 2. First run

FaceTrack runs over **HTTPS** with a local certificate. Create the certificate once, then start the server with it:

```
.venv\Scripts\python scripts\make_dev_cert.py
.venv\Scripts\python -m uvicorn main:app --ssl-keyfile certs\dev-key.pem --ssl-certfile certs\dev-cert.pem
```

`make_dev_cert.py` writes `certs\dev-cert.pem` and `certs\dev-key.pem`, valid for `localhost` and `127.0.0.1` for one year. It needs no external tools, and the `certs` folder is never committed.

**One-time browser warning.** The first time you open https://localhost:8000, the browser says the connection is not private, because the certificate is self-signed rather than issued by a trusted authority. Choose **Advanced**, then **Continue to localhost** (in Edge: "Continue to localhost (unsafe)"). Each browser asks once.

**Use https.** Plain `http://localhost:8000` no longer answers. The admin login cookie is marked Secure, so it is only sent over HTTPS.

On the first start, the server:
- creates `.env` with the encryption key, the session secret and a PostgreSQL password (never commit it; if you lose the encryption key, faces must be registered again);
- creates the database: the SQLite file `data/db/faces.db`, or the PostgreSQL tables if `DATABASE_URL` is set (section 3);
- creates the admin account: username `admin`, password `facetrack-demo` (local demo only; set `ADMIN_PASSWORD` in `.env` to change it).

**Model download.** The first face registration or kiosk scan downloads about 600 MB of models into `models/` (InsightFace `buffalo_l` and the anti-spoofing model). You need internet for that one time, and that first request takes noticeably longer.

## 2a. Hybrid deployment (office zone and cloud zone, Docker)

Six containers on one laptop. Nothing biometric (photos, camera frames, embeddings) ever leaves the office zone.

| Zone | Containers | Address |
|---|---|---|
| Office (on premise) | office-api (kiosk, face engine, photo upload, door simulation, sync worker), office-db, office-backup | https://localhost:8000 |
| Cloud (simulated) | cloud-api (admin portal, login, history, dashboard, export, manual entries, audit), cloud-db, cloud-backup | https://localhost:8443 |

### First setup (once)

1. Install **Docker Desktop**.
2. Create the certificate, fill the empty secrets in `.env` and download the models (about 600 MB, once; the containers do not download them):
   ```
   .venv\Scripts\python scripts\make_dev_cert.py
   .venv\Scripts\python -c "import app.services.face_analyzer, app.services.anti_spoofing"
   ```
   The certificate also covers the container names (`office-api`, `cloud-api`, `office-db`, `cloud-db`); an older certificate without them is replaced automatically, and the browser then warns once more. `.env` gains `OFFICE_DB_PASSWORD`, `CLOUD_DB_PASSWORD` and `SYNC_SERVICE_TOKEN`.
3. Build and start everything:
   ```
   docker compose up -d --build
   ```
   The first build takes a few minutes (InsightFace is compiled in the image).
4. Add the sample data, in the cloud zone:
   ```
   docker compose exec cloud-api python scripts/seed_demo.py
   ```
   The office receives the employee list within a few seconds (no attendance history: the office keeps only recent records).
5. Open https://localhost:8000/kiosk?entrance=welcome and https://localhost:8443/admin and accept the certificate warning on **both** (the admin page sends face photos to port 8000, so the browser must trust it too).

### Start-up order after a cold boot (hybrid)

1. Open **Docker Desktop** and wait until the engine is running.
2. From the project folder: `docker compose up -d`
3. Docker starts them in this order by itself: office-db and cloud-db (wait until healthy), then office-api (needs only office-db) and cloud-api (needs only cloud-db), and the two backup containers. `docker compose ps` shows all six as `Up`, the databases and APIs as `(healthy)`, after about 30 seconds.
4. Open the kiosk (port 8000) and the admin portal (port 8443).

The office does not wait for the cloud: if cloud-api is down, the kiosk still checks people in and out and opens the door; the events are sent when the cloud is back. Admin actions that need the cloud (login, saving consent while registering a face) show an error until it is back.

To shut down: `docker compose down` (data stays in the named volumes). To start from empty databases: `docker compose down -v` (deletes all hybrid data, including the office backups).

### Demonstrating a cloud outage

```
docker compose stop cloud-api      # the cloud is "down"
                                   # check in at the kiosk: it works, the door opens
docker compose start cloud-api     # within about 30 seconds the check-in appears in Attendance History
```

### Evidence

```
powershell -ExecutionPolicy Bypass -File scripts\hybrid_evidence.ps1
```
Saves `docker ps`, the networks and their members, isolation probes, the cloud-db and office-db table lists, and a log of every event and command that crossed between the zones into `docs/hybrid-evidence/` (git-ignored).

### Hybrid pages

| Page | Address |
|---|---|
| Kiosk, Welcome Door / Second Door | https://localhost:8000/kiosk?entrance=welcome / `?entrance=second` |
| Admin portal (https://localhost:8000/admin redirects here) | https://localhost:8443/admin |
| Dashboard | https://localhost:8443/admin#/dashboard |

## 3. Database: PostgreSQL, or the SQLite fallback

This section is for the **single-process** app only. The hybrid deployment always uses its own two PostgreSQL containers.

FaceTrack uses **PostgreSQL** when `DATABASE_URL` is set in `.env`, and a **SQLite** file when it is not. SQLite needs nothing else, so the demo always works without Docker.

To use PostgreSQL (needs **Docker Desktop** running, and the certificate from section 2):

1. Start the app once (section 2) so `.env` contains `POSTGRES_PASSWORD`, then stop it.
2. Start the database:
   ```
   docker compose --profile monolith up -d db
   ```
   (Plain `docker compose up -d` now starts the hybrid deployment instead, section 2a.) This runs PostgreSQL 17 (`pgvector/pgvector:pg17`) on `127.0.0.1:5432` only. Data is kept in a Docker volume between restarts (`docker compose down` stops it; the data stays).
3. In `.env`, remove the `# ` in front of the `DATABASE_URL=` line the app wrote. It uses `127.0.0.1` (not `localhost`, which stalls on Windows) and `sslmode=verify-full`, so the connection is encrypted and the server's certificate is checked.
4. Optional: copy existing SQLite data across (it refuses a non-empty database unless you add `--replace`):
   ```
   .venv\Scripts\python scripts\migrate_sqlite_to_pg.py
   ```
   It copies every table with the same ids, keeps face templates encrypted, and checks that the audit log's hash chain still verifies.
5. Start the app again (section 2). The log says "Schema ready · PostgreSQL".

To go back to SQLite at any time, put the `# ` back in front of `DATABASE_URL` and restart the app.

### Start-up order after a cold boot (single process on PostgreSQL)

Once the setup above is done, start FaceTrack in this order every time the laptop has been switched off:

1. Open **Docker Desktop** and wait until it says the engine is running.
2. In PowerShell, from the project folder, start the database:
   ```
   docker compose --profile monolith up -d db
   ```
   `docker ps` should show `facetrack-db` as `(healthy)` after a few seconds.
3. Activate the virtual environment:
   ```
   .venv\Scripts\Activate.ps1
   ```
   If PowerShell refuses to run the script, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, or skip this step and type `.venv\Scripts\python` instead of `python` below.
4. Start the app:
   ```
   python -m uvicorn main:app --ssl-keyfile certs\dev-key.pem --ssl-certfile certs\dev-cert.pem
   ```
   Wait for "Application startup complete", then open https://localhost:8000/admin.

If the app is started before the database, it logs "connection timeout expired" and, after about 15 seconds, stops with "Application startup failed". Start the database (steps 1 and 2) and run step 4 again. To shut down: press Ctrl+C in the app window, then `docker compose --profile monolith stop db` (the data stays in the Docker volume). The single-process app and office-api both use port 8000, so stop one before starting the other.

## 3a. Sample data

```
.venv\Scripts\python scripts\seed_demo.py          # add 30 fictional employees and 60 weekdays of attendance (safe to run again)
.venv\Scripts\python scripts\seed_demo.py --clear  # remove only the sample data
```

The script writes to whichever database the app uses (section 3). In the hybrid deployment run it inside cloud-api (section 2a); it refuses to run in the office zone. Sample rows are labelled "Sample" in the admin portal and "Sample data" on the dashboard. Refresh the admin page after seeding.

## 4. Pages

| Page | Address |
|---|---|
| Kiosk, Welcome Door | https://localhost:8000/kiosk?entrance=welcome |
| Kiosk, Second Door | https://localhost:8000/kiosk?entrance=second |
| Kiosk screen preview (sample data, nothing saved) | https://localhost:8000/kiosk?entrance=welcome&preview=checked-in |
| Admin portal | https://localhost:8000/admin |
| Dashboard | https://localhost:8000/admin#/dashboard |

Preview screen names: `start`, `scanning`, `checked-in`, `already-checked-in`, `checked-out`, `already-checked-out`, `not-identified`, `repeat-fail`, `spoof`, `front-desk`, `guide-1`, `guide-2`, `guide-3`, `help`, `privacy`, `flow-map`, `camera-denied`. The bar at the top of a preview lets you switch screens.

**The camera works over HTTPS.** Browsers only allow the camera on a secure page, and the kiosk now is one. Allow camera access when the browser asks. The certificate only covers this laptop (`localhost`, `127.0.0.1`): a tablet opening the server by its network address would need a certificate made for that address.

## 5. Register an employee (with consent)

1. Log in to the admin portal and open **Register employee**.
2. Fill in the full name, employee ID, department, work email and role, then click **Save employee details**.
3. Tell the employee how their face data is used (the kiosk's privacy notice explains it) and check their ID card.
4. Tick both boxes, consent and identity check. The photo upload unlocks only when both are ticked.
5. Choose a front-facing photo (required; left and right are optional). Use a recent JPEG or PNG with one clear, well-lit face and no mask or sunglasses.
6. Click **Register face**. Each photo shows "Accepted" or "Rejected" with the reason. If one is rejected, nothing is saved: replace that photo and try again. Accepted photos are deleted once the face template is made.

## 6. Tests

```
.venv\Scripts\python -m pytest -q                                   # 255 tests on SQLite (about 30 s), plus 7 Docker tests when the hybrid stack is up
.venv\Scripts\python -m pip install -r requirements-dev.txt         # once, for the two scripts below
.venv\Scripts\python tests\e2e_kiosk.py --out C:\temp\e2e-kiosk     # kiosk in Edge with a fake camera
.venv\Scripts\python tests\e2e_admin.py --out C:\temp\e2e-admin     # admin portal and dashboard in Edge, with screenshots
```

The hybrid split has two test files:
- `tests/test_hybrid.py` (14 tests, always run): an office app and a cloud app in one process, each with its own database, joined by a fake link that can be cut. Covers the schemas, routes per zone, registration across zones, check-in while the cloud is down arriving exactly once, the allow-list, manual entry and face delete commands.
- `tests/test_hybrid_docker.py` (7 tests, skipped unless `docker compose up -d` is running and healthy): the same checks on the real containers, PostgreSQL and networks. It stops and restarts cloud-api, and uses a throwaway employee `HYBTEST-xxxx` that it deactivates at the end.

To run the same unit tests on PostgreSQL, create a test database once (`docker exec facetrack-db psql -U facetrack -d postgres -c "CREATE DATABASE facetrack_test"`) and set `FACETRACK_TEST_DATABASE_URL` to its URL (the same as `DATABASE_URL` but ending `/facetrack_test?...`). The suite empties every table before each test, so it refuses a database whose name does not contain "test". Both end-to-end scripts accept `--database-url` with a scratch database whose name contains "e2e" or "test" (they drop and recreate it).

The two end-to-end scripts need Microsoft Edge and the downloaded models. Each starts its own HTTPS server, with its own certificate, on a scratch database inside `--out`, so your `data/` folder and `certs/` are never touched. Screenshots are saved in the `--out` folder.

## 7. Demo walkthrough (10 steps)

Before recording:
- Run the seed script so the history and dashboard have data.
- Try one live scan and one photo scan first, so you know liveness works on your webcam.
- Have a printed photo or a phone photo of the presenter ready, and a second person who is not registered.

1. **Register.** In the admin portal, register the presenter: details, both consent boxes, front photo, "Face registered".
2. **Check in.** Open the Welcome Door kiosk (https), tap Start face scan, and show "Welcome, [name]" with the employee ID, department and "Door unlocked · Welcome Door".
3. **Timer.** Point out the clock-in time, expected clock-out (plus 9 hours) and the live elapsed and remaining timer. Mention that only the employee sees it.
4. **Already checked in.** Tap Done, scan again, and show "You're already checked in" with no duplicate record.
5. **Check out.** Tap Check out now and show the clock-in, clock-out and total working duration.
6. **Not identified.** The unregistered person scans: "We couldn't identify you" with tips. Show the front desk option after three tries.
7. **Spoof.** Hold up the printed or phone photo: "Live face not detected", and the door stays locked.
8. **Admin history.** In Attendance history, filter by department and status, show the presenter's record, and download the Excel file.
9. **Manual entry.** Edit a Missing out record: add a clock-out and a reason, confirm, and show the original value kept and the "Manually entered" status.
10. **Dashboard.** Show the average clock-in, on time vs late, clock-ins by hour and the department chart. Point out the "Sample data" label and that it shows totals only, then click Export for Power BI.
