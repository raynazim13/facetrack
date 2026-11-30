# FaceTrack

Face recognition attendance for the office: look at the kiosk, get checked in, and the door opens.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.136-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-4169E1?logo=postgresql&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)

## Overview

FaceTrack is a working prototype of a face identification attendance system for an office with two entrances. An employee looks at a kiosk camera. The system checks that the face is live, identifies the employee, records the clock-in time and unlocks the door. The kiosk then shows the clock-in time, the expected clock-out time (clock-in plus 9 hours) and a live timer. Administrators manage employees and attendance in a web portal.

It replaces sign-in sheets and access cards with a check that is fast for employees and hard to fake. It also keeps biometric data under control: face photos are deleted as soon as a template is made, templates are encrypted at rest, and nothing biometric ever leaves the office.

## Features

**Kiosk (no login)**
- Face check-in and check-out, with the employee ID, department and entrance on every result
- Liveness check over several frames, so a printed photo or a screen is refused ("Live face not detected")
- Lockout: three failed scans in a row lock that entrance for 30 seconds
- Live elapsed and remaining timer, worked out in the browser and shown only to the employee
- Simulated door unlock for the Welcome Door and the Second Door
- First-time guide, help page, front desk route, privacy notice and a task-flow map

**Admin portal (login required)**
- Employee registration with consent and identity checks before any photo upload
- Face data replace and delete, with a confirmation step
- Attendance history with filters (employee, department, dates, status, entrance) and Excel export
- Manual entries with a required reason; the original value is kept when a record is edited
- Dashboard: average clock-in, clock-ins by hour, on time vs late, average working day, missing clock-outs
- Append-only, hash-chained audit log

## Screenshots

| Kiosk: start | Kiosk: checked in |
|---|---|
| ![Kiosk start screen](docs/screenshots/kiosk-start.png) | ![Kiosk checked-in screen with live timer](docs/screenshots/kiosk-checked-in.png) |
| **Kiosk: already checked in** | **Kiosk: live face not detected** |
| ![Kiosk already checked in screen](docs/screenshots/kiosk-already-checked-in.png) | ![Kiosk spoof detected screen](docs/screenshots/kiosk-spoof-detected.png) |
| **Admin: attendance history** | **Admin: dashboard** |
| ![Admin attendance history](docs/screenshots/admin-attendance-history.png) | ![Admin dashboard](docs/screenshots/admin-dashboard.png) |
| **Admin: register employee** | **Admin: employees** |
| ![Admin register employee](docs/screenshots/admin-register.png) | ![Admin employees list](docs/screenshots/admin-employees.png) |

All names and records in the screenshots are fictional sample data.

## Architecture

FaceTrack runs as a hybrid deployment, simulated on one machine with Docker Compose: an office zone next to the kiosks and doors, and a cloud zone for administration. Both zones run the same code base; `FACETRACK_ROLE` picks the zone.

- **Six containers:** office-api, office-db and office-backup in the office zone; cloud-api, cloud-db and cloud-backup in the cloud zone.
- **Three networks:** `edge-net` (office only) and `cloud-net` (cloud only) are internal networks with no route out. `link-net` joins only office-api and cloud-api and stands in for the office internet link.
- **Outbox sync:** a check-in and its outbox event are written in one transaction. The office pushes events to the cloud with retries, so the kiosk keeps working when the cloud is down and each event arrives exactly once.
- **Allow-listed fields:** both sides refuse any payload that has a key outside the allow-list in `app/services/sync_contract.py`.
- **Face data stays in the office:** photos, camera frames and embeddings never enter a cloud container, network or database. The cloud never receives the encryption key.

```mermaid
flowchart LR
  subgraph office["Office zone (edge-net)"]
    kiosk["Kiosk browser"] -->|"HTTPS :8000"| oapi["office-api<br/>kiosk, face engine, outbox"]
    oapi --> odb[("office-db<br/>PostgreSQL")]
    obak["office-backup"] --> odb
  end
  subgraph cloud["Cloud zone (cloud-net)"]
    admin["Admin browser"] -->|"HTTPS :8443"| capi["cloud-api<br/>admin portal, history, dashboard"]
    capi --> cdb[("cloud-db<br/>PostgreSQL")]
    cbak["cloud-backup"] --> cdb
  end
  admin -->|"face photos, HTTPS :8000"| oapi
  oapi -->|"link-net: allow-listed events"| capi
  capi -.->|"link-net: non-biometric commands, pulled by the office"| oapi
```

The full design (route map, table map, data flow rules and the allow-list) is in [docs/HYBRID_DESIGN.md](docs/HYBRID_DESIGN.md).

## Tech stack

| Layer | Technology |
|---|---|
| Backend | Python 3.12, FastAPI, Uvicorn |
| Face engine | InsightFace (`buffalo_l`: detection and 512-dimension embeddings), FAISS for matching |
| Liveness | ONNX Runtime with a MiniFASNet anti-spoofing model |
| Database | PostgreSQL 17 (psycopg 3), SQLite fallback for single-process development |
| Security | HTTPS and database TLS, Fernet-encrypted embeddings, bcrypt passwords, JWT admin sessions |
| Front end | Plain HTML, CSS and JavaScript served by FastAPI (no build step) |
| Deployment | Docker Compose: six containers, three networks |
| Tests | pytest, Playwright (end-to-end in Microsoft Edge) |

## Getting started

**Prerequisites**
- Python 3.12 (on Windows, InsightFace may need the Microsoft C++ Build Tools)
- Docker Desktop
- About 600 MB of disk space and internet access once, for the models

**Setup (Windows PowerShell; on macOS or Linux use `cp` and `.venv/bin/python`)**

```
git clone https://github.com/raynazim13/facetrack.git
cd facetrack
copy .env.example .env
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-min.txt
.venv\Scripts\python scripts\make_dev_cert.py
.venv\Scripts\python -c "import app.services.face_analyzer, app.services.anti_spoofing"
```

The last two commands create a self-signed certificate in `certs/`, fill every empty secret in `.env` with a random value, and download the models into `models/`. None of these are committed.

**Run**

```
docker compose up -d --build
docker compose exec cloud-api python scripts/seed_demo.py
```

The first build takes a few minutes. The seed script adds 30 fictional employees and 60 working days of sample attendance.

| Page | Address |
|---|---|
| Kiosk, Welcome Door | https://localhost:8000/kiosk?entrance=welcome |
| Kiosk, Second Door | https://localhost:8000/kiosk?entrance=second |
| Admin portal | https://localhost:8443/admin |
| Dashboard | https://localhost:8443/admin#/dashboard |

Accept the certificate warning once on both ports. Demo login: username `admin`, password `facetrack-demo` (the throwaway value from `.env.example`; change `ADMIN_PASSWORD` for anything beyond a local demo).

For a single process without Docker (SQLite), run `.venv\Scripts\python -m uvicorn main:app --ssl-keyfile certs\dev-key.pem --ssl-certfile certs\dev-cert.pem` and open https://localhost:8000. See [docs/RUN_GUIDE.md](docs/RUN_GUIDE.md) for both modes, PostgreSQL, the start-up order after a reboot and a demo walkthrough.

## Running tests

```
.venv\Scripts\python -m pytest -q
```

255 tests pass in about 30 seconds with a mocked face engine on SQLite. Seven more Docker tests run when the hybrid stack is up (262 in total). End-to-end scripts for the kiosk and the admin portal in Microsoft Edge are in `tests/e2e_kiosk.py` and `tests/e2e_admin.py` (install `requirements-dev.txt` first).

## Project structure

```
facetrack/
├── main.py                  FastAPI app; mounts the routers for the zone in FACETRACK_ROLE
├── app/
│   ├── controller/          API routes: kiosk, auth, employees, attendance, dashboard, sync
│   ├── core/                settings, database schema, encryption, auth checks, time zone
│   ├── services/            face engine, liveness, attendance rules, audit log, outbox sync
│   └── static/              kiosk and admin portal (HTML, CSS, JavaScript)
├── scripts/                 certificate, sample data, SQLite to PostgreSQL copy, evidence capture
├── tests/                   pytest suite and Edge end-to-end scripts
├── docker/                  app Dockerfile and PostgreSQL access rules
├── docker-compose.yml       six containers, three networks, backups
├── docs/                    run guide, hybrid design, original code map, screenshots
├── .env.example             every environment variable, with empty secrets
└── requirements-min.txt     runtime packages (requirements-dev.txt adds Playwright)
```

## Design notes

The interface applies Nielsen's 10 usability heuristics. Short on-screen cues name the heuristic each screen supports.

| Heuristic | Where it shows |
|---|---|
| Visibility of system status | Scan progress and plain-language status, door state, live timer, record counts |
| Match between system and the real world | Entrance names, office-local times, everyday wording ("Door unlocked") |
| User control and freedom | Cancel scan, Back and Skip in the guide, a confirmation before deleting face data |
| Consistency and standards | One palette, header and button style across every kiosk and admin screen |
| Error prevention | Consent and identity checks before photo upload, a required reason for manual entries |
| Recognition rather than recall | Dropdown filters, fixed department and entrance lists, date range presets |
| Flexibility and efficiency of use | Last 7, 30 and 90 day presets, Excel export with the same filters |
| Aesthetic and minimalist design | Large kiosk text, one accent colour, only the details needed at each step |
| Help users recognize, diagnose and recover from errors | "We couldn't identify you" with tips, Try again, and the front desk route |
| Help and documentation | First-time guide, help page, privacy notice and task-flow map at the kiosk |

## Notes and limitations

- All data in the demo is fictional sample data, flagged `is_demo = 1` and labelled "Sample" in the portal. `seed_demo.py --clear` removes it.
- The door unlock is simulated on screen. There is no door controller.
- The camera only works on a secure page (HTTPS or localhost). The certificate is self-signed for localhost, so browsers warn once.
- Both zones run on one machine. A real deployment needs separate hosts and a certificate from a trusted authority.
- Liveness thresholds are demo-safe defaults, not tuned or validated on measured data. Accuracy and the 3-second scan target are measured informally.
- The privacy notice states 30-day face data deletion and 6-year attendance retention; neither is automated.
- Models are downloaded at setup and are not part of this repository. The InsightFace pretrained models are licensed for non-commercial research use only.

## License

MIT, see [LICENSE](LICENSE). The license covers the code in this repository, not the third-party models.

## Author

Rayn, Taylor's University.

FaceTrack builds on a senior student's face recognition project (InsightFace, FAISS, ONNX anti-spoofing and FastAPI). [docs/SENIOR_CODE_MAP.md](docs/SENIOR_CODE_MAP.md) records what was kept, changed or left out.
