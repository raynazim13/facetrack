# FaceTrack hybrid deployment design (simulated on one machine)

FaceTrack is split into an **office zone** (on premise, next to the kiosks and doors) and a
**cloud zone** (simulated: Docker containers on the same laptop). Both zones run the same code
base; the environment variable `FACETRACK_ROLE` picks the zone (`office`, `cloud`, or `all` for
the original single-process app, still used for local development and the main test suite).

## 1. The one rule

Face photos, camera frames and face embeddings never leave the office zone. They never enter a
cloud container, a cloud network or the cloud database. Backups of embeddings stay on premise.

## 2. Containers and networks

| Container | Zone | Networks | Published port |
|---|---|---|---|
| office-api | office | edge-net, link-net | https://localhost:8000 (kiosk) |
| office-db (PostgreSQL) | office | edge-net only | none |
| office-backup | office | edge-net only | none |
| cloud-api | cloud | cloud-net, link-net | https://localhost:8443 (admin portal) |
| cloud-db (PostgreSQL) | cloud | cloud-net only | none |
| cloud-backup | cloud | cloud-net only | none |

- edge-net and cloud-net are internal Docker networks (no route out).
- link-net joins only office-api and cloud-api. It stands in for the office internet link.
- office-api opens every connection to the cloud (push events, pull commands). The cloud never
  connects to the office, so no inbound firewall opening is needed at the office.
- Docker bridge networks cannot allow traffic in one direction only. On link-net, cloud-api could
  open a TCP connection to office-api's HTTPS port (the same port the kiosk uses; face routes
  still need an admin JWT). "The cloud never calls the office" is therefore enforced by the code
  (cloud-api has no client for the office), not by a firewall. A real site would add a firewall
  rule that blocks inbound connections from the cloud.
- Every connection uses TLS: browser to each API, office-api to cloud-api (certificate checked
  against certs/dev-cert.pem, plus a shared service token), and each API to its database
  (sslmode=verify-full).

## 3. Route map

| Route | Zone | Notes |
|---|---|---|
| GET /kiosk, /static/kiosk/* | office | Kiosk screens 1 to 14, unchanged |
| GET /api/kiosk/config | office | Liveness window settings |
| POST /api/kiosk/scan | office | Liveness, embedding, FAISS match, live attendance, simulated door. Never waits on the cloud |
| POST /api/kiosk/checkout | office | Single-use scan token (office memory) |
| POST /api/employees/{id}/face | office | Photo upload from the admin page, straight from the browser to office-api. Office validates the admin JWT |
| PUT /api/employees/{id}/face | office | Replace face photos, same as above |
| GET, PUT, DELETE /api/settings/* | office and cloud | Office: liveness and matching thresholds. Cloud: dashboard late cut-off. Admin JWT on both |
| GET /admin (office) | office | Redirects to the cloud admin portal |
| GET /admin, /admin/zone.js, /static/admin/* | cloud | Admin portal, unchanged look. zone.js tells the page where office-api is |
| POST /api/auth/login, logout, GET /api/auth/me | cloud | Users, bcrypt hashes, JWT issue and revocation |
| GET /api/employees, POST /api/employees, GET /api/employees/{id} | cloud | Employee details, consent flags |
| DELETE /api/employees/{id}/face | cloud | Closes consent, audits, queues a face_delete command for the office |
| DELETE /api/employees/{id} | cloud | Deactivate (API only, no new screen). Queues employee_deactivate |
| GET /api/attendance, /api/attendance/export.xlsx | cloud | Long-term history and Excel export |
| POST /api/attendance/manual | cloud | Manual entries, audited, queued to the office |
| GET /api/dashboard/* | cloud | Dashboard and Power BI export |
| GET /api/audit | cloud | Append-only audit log |
| POST /internal/events | cloud | Office pushes events (service token) |
| GET /internal/commands | cloud | Office pulls commands (service token) |
| POST /internal/employees/{id}/consent | cloud | Office forwards the consent and identity ticks from the photo form |
| POST /internal/auth/check | cloud | Office asks whether an admin JWT is still valid (not revoked, user unchanged) |

## 4. Table map

| Table | office-db | cloud-db | Notes |
|---|---|---|---|
| face_templates | yes | **no** | Fernet-encrypted embedding, one per employee |
| employees | replica | master | Office copy holds only what the kiosk and enrolment need (name, ID, department, role, consent flags, face status, first-time-guide flag). Fed by commands |
| attendance | live store | long-term store | Office keeps recent days for the kiosk (today's status, timer, expected clock-out). Cloud keeps everything (6-year retention policy) |
| scan_log | yes | no | Every scan result, no image |
| door_events | yes | no | Simulated door unlocks |
| outbox | yes | no | Events waiting to be sent, with retry state |
| applied_commands | yes | no | Commands already applied (idempotency) |
| sync_state | yes | no | Last command id pulled |
| users, revoked_tokens | no | yes | Admin accounts, logged-out JWTs |
| audit_log | no | yes | Hash-chained, append only. Office audit events arrive through the outbox |
| commands | no | yes | Commands waiting for the office to pull |
| sync_inbox | no | yes | Every event received, keyed by event_id (exactly-once and crossing log) |
| app_settings | yes | yes | Each zone keeps the thresholds it uses |

## 5. Data flow rules

1. Check-in, the result screen and the door unlock use only office-api and office-db. The
   attendance row and its outbox event are written in one transaction; sending happens later in
   a background worker.
2. Office to cloud: events, pushed through the outbox. Retries with back-off while the cloud is
   down. The cloud stores each event_id once (sync_inbox primary key), so a resend is a no-op.
3. Cloud to office: commands. The office pulls them in id order and records each command_id it
   has applied, so a repeat is a no-op.
4. Face registration: the cloud portal saves the employee details (no photos). On the same
   Register screen the photos are sent by the browser straight to office-api, which checks the
   admin JWT, confirms the consent and identity ticks with the cloud, builds the embedding,
   deletes the photos and stores the encrypted template. The office then reports
   `face_registered` back to the cloud.
5. Admin actions that need the cloud (login, consent check during enrolment) fail closed when
   the cloud is unreachable. Kiosk check-in and check-out do not.

## 6. Allow-list: the only fields that may cross

### Office to cloud: events (`POST /internal/events`)

Every event has exactly these keys (values may be null):

| Field | Meaning |
|---|---|
| event_id | UUID made by the office, idempotency key |
| employee_id | Employee ID (null for kiosk-level events) |
| timestamp | Office-local ISO time of the event |
| direction | `in`, `out` or null |
| entrance | `Welcome Door`, `Second Door` or null |
| status | `checked_in`, `checked_out`, `spoof_detected`, `kiosk_lockout`, `face_registered`, `face_replaced`, `face_deleted` |
| actor_admin_id | Admin user id for face_registered and face_replaced (non-biometric attribution), else null |

### Office to cloud: admin requests

| Request | Fields |
|---|---|
| POST /internal/employees/{id}/consent | employee_id, consent_confirmed, identity_checked, actor_admin_id |
| POST /internal/auth/check | token (the admin's own JWT, to check it has not been revoked) |
| GET /internal/commands | after (last command id seen) |

### Cloud to office: non-biometric admin commands (`GET /internal/commands`)

| Command type | Fields |
|---|---|
| employee_upsert | command_id, type, employee_id, full_name, department, role, consent_status, identity_checked, deleted |
| employee_deactivate | command_id, type, employee_id |
| face_delete | command_id, type, employee_id, consent_withdrawn |
| manual_entry | command_id, type, employee_id, date, entrance, clock_in, clock_out, status |

Both sides check that every payload has exactly the listed keys; anything else (for example an
`embedding` or `photo` key) is refused. The constants live in `app/services/sync_contract.py`.

Never crossing: photos, camera frames, embeddings, liveness or similarity scores, the Fernet key,
scan_log and door_events rows, manual entry reasons, password hashes.

## 7. Backups

- office-backup dumps office-db (embeddings stay Fernet-encrypted inside the dump) to the
  office-backups volume. It is on edge-net only, so the dump cannot leave the office zone.
- cloud-backup dumps cloud-db to the cloud-backups volume (the "backup copy" of long-term
  attendance). Daily, keeping the last 7.
