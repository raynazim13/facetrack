# tests/test_kiosk.py
# Task 6a: kiosk scan and checkout API with a fake face engine.
# The fake replaces only the models (InsightFace detector and anti-spoof ONNX model),
# so the real verify_frame code runs, including the aspect-preserving letterbox.
# Test frames are solid colours; the colour tells the fake engine what to "see".
from datetime import datetime, timedelta
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.core import timeutil
from app.core import database
from app.core.database import get_db
from conftest import db_contains
from app.services import attendance_service, audit_service, liveness
from app.services.face_recognizer import faceRecognizer
from app.services.face_templates import save_template

KNOWN, NO_FACE, SPOOF, STRANGER, FAR_AWAY, BORDER = 10, 20, 30, 40, 50, 60  # BORDER: known face, liveness 0.65
DET_BOX = [270.0, 190.0, 370.0, 290.0]  # face box the fake detector reports, in 640x480 space


def _emb(seed):
    v = np.random.default_rng(seed).standard_normal(512).astype(np.float32)
    return v / np.linalg.norm(v)


class FakeAnalyzer:
    def __init__(self):
        self.app = self
        self.det_model = self
        self.seen_shapes = []
        self.embedded = 0  # frames analysed with embedding (the last frame of each window)

    def detect(self, img, max_num=0, metric="default"):
        # detection only (the extra frames of a liveness window): boxes, no embedding
        faces = self._faces(img)
        return np.array([[*f.bbox, f.det_score] for f in faces]).reshape(-1, 5), None

    def get(self, img):
        self.embedded += 1
        return self._faces(img)

    def _faces(self, img):
        self.seen_shapes.append(img.shape)
        v = int(img[240, 320, 0])  # centre pixel: never part of the black padding
        if v == NO_FACE:
            return []
        if v == FAR_AWAY:  # a known face, but only 60 px tall at 640x480
            return [SimpleNamespace(bbox=np.array([300.0, 200.0, 360.0, 260.0]), det_score=0.9,
                                    embedding=_emb(KNOWN) * 25)]
        emb = _emb(KNOWN if v in (KNOWN, SPOOF, BORDER) else 777) * 25
        return [SimpleNamespace(bbox=np.array(DET_BOX), det_score=0.9, embedding=emb)]


class FakeAntiSpoof:
    def __init__(self):
        self.calls = []

    def check(self, frame, bbox):
        self.calls.append((frame.shape, bbox))
        h, w = frame.shape[:2]
        v = int(frame[h // 2, w // 2, 0])
        return 0.12 if v == SPOOF else 0.65 if v == BORDER else 0.97

    def check_detail(self, frame, bbox):
        conf = self.check(frame, bbox)
        return {"model": conf, "attack": 0.0, "breakdown": {}, "conf": conf}


@pytest.fixture
def engine(monkeypatch):
    analyzer, spoof = FakeAnalyzer(), FakeAntiSpoof()
    monkeypatch.setattr(liveness, "_engine", lambda: (analyzer, spoof))
    return SimpleNamespace(analyzer=analyzer, spoof=spoof)


@pytest.fixture
def clock(monkeypatch):
    c = SimpleNamespace(t=datetime(2026, 11, 13, 8, 55, tzinfo=timeutil.TZ))
    monkeypatch.setattr(timeutil, "now", lambda: c.t)
    attendance_service._tokens.clear()
    return c


@pytest.fixture
def client(engine, clock):
    with get_db() as conn:
        conn.execute("INSERT INTO employees (employee_id, full_name, department, face_status, created_at) "
                     "VALUES ('E1', 'Maya Calloway', 'Engineering', 'registered', '2026-01-01T00:00:00+08:00')")
        save_template(conn, "E1", _emb(KNOWN))
    faceRecognizer.reload()
    import main
    with TestClient(main.app, base_url="https://testserver") as c:  # no login: the kiosk is open (FR10)
        yield c


def frame(value, w=640, h=480):
    ok, buf = cv2.imencode(".jpg", np.full((h, w, 3), value, dtype=np.uint8))
    return buf.tobytes()


WINDOW = 3  # liveness_window_frames default


def scan(client, value=KNOWN, entrance="welcome", values=None, **size):
    """One kiosk scan: a liveness window of WINDOW frames (all `value`, or `values`)."""
    values = values or [value] * WINDOW
    return client.post("/api/kiosk/scan", data={"entrance": entrance},
                       files=[("image", ("frame.jpg", frame(v, **size), "image/jpeg")) for v in values])


def rows(table):
    with get_db() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]


# States -----------------------------------------------------------------------

def test_checked_in(client):
    r = scan(client, entrance="second")
    assert r.status_code == 200
    b = r.json()
    assert b["state"] == "checked_in" and b["message"] == "Attendance recorded successfully"
    assert (b["full_name"], b["employee_id"], b["department"]) == ("Maya Calloway", "E1", "Engineering")
    assert b["clock_in"] == "2026-11-13T08:55:00+08:00"
    assert b["expected_clock_out"] == "2026-11-13T17:55:00+08:00"
    assert b["entrance"] == "Second Door" and b["door_unlocked"] is True
    assert b["offer_guide"] is True and isinstance(b["elapsed_ms"], int)
    assert "score" not in b and "embedding" not in b
    [att] = rows("attendance")
    assert att["source"] == "face" and att["entrance_id"] == "Second Door"
    [log] = rows("scan_log")
    assert log["result"] == "identified" and log["employee_id"] == "E1" and log["score"] > 0.99
    [door] = rows("door_events")  # DR17
    assert door == {**door, "entrance_id": "Second Door", "employee_id": "E1", "result": "unlocked_simulated"}


def test_already_checked_in(client, clock):
    scan(client)
    clock.t += timedelta(hours=3, minutes=5)
    b = scan(client, entrance="second").json()
    assert b["state"] == "already_checked_in"
    assert b["clock_in"] == "2026-11-13T08:55:00+08:00" and b["expected_clock_out"].endswith("17:55:00+08:00")
    assert b["working_duration_so_far"] == "3h 05m"
    assert b["scan_token"] and b["token_expires_in"] == 60
    assert b["door_unlocked"] is True and b["offer_guide"] is False
    assert len(rows("attendance")) == 1
    assert [r["result"] for r in rows("scan_log")] == ["identified", "already_checked_in"]
    assert [d["entrance_id"] for d in rows("door_events")] == ["Welcome Door", "Second Door"]


def test_checkout_with_fresh_token(client, clock):
    scan(client)
    clock.t += timedelta(hours=9, minutes=2)
    token = scan(client).json()["scan_token"]
    clock.t += timedelta(seconds=20)
    r = client.post("/api/kiosk/checkout", json={"employee_id": "e1", "scan_token": token})
    assert r.status_code == 200
    b = r.json()
    assert b["state"] == "checked_out" and b["status"] == "Complete"
    assert b["clock_in"] == "2026-11-13T08:55:00+08:00" and b["clock_out"] == "2026-11-13T17:57:20+08:00"
    assert b["duration"] == "9h 02m" and b["department"] == "Engineering"
    # single use
    again = client.post("/api/kiosk/checkout", json={"employee_id": "E1", "scan_token": token})
    assert again.status_code == 403 and again.json()["code"] == "invalid_token"


def test_checkout_rejected_without_valid_token(client, clock):
    scan(client)
    clock.t += timedelta(hours=9)
    token = scan(client).json()["scan_token"]
    for body in ({"employee_id": "E1", "scan_token": "guess"},
                 {"employee_id": "E2", "scan_token": token}):
        assert client.post("/api/kiosk/checkout", json=body).status_code == 403
    # the token above was consumed by the wrong-employee attempt; a new scan gives a new one
    token = scan(client).json()["scan_token"]
    clock.t += timedelta(seconds=61)
    r = client.post("/api/kiosk/checkout", json={"employee_id": "E1", "scan_token": token})
    assert r.status_code == 403 and r.json()["code"] == "expired_token"
    assert rows("attendance")[0]["clock_out"] is None


def test_already_checked_out(client, clock):
    scan(client)
    clock.t += timedelta(hours=9)
    token = scan(client).json()["scan_token"]
    client.post("/api/kiosk/checkout", json={"employee_id": "E1", "scan_token": token})
    before = rows("attendance")
    clock.t += timedelta(minutes=10)
    b = scan(client).json()
    assert b["state"] == "already_checked_out" and b["duration"] == "9h 00m"
    assert "scan_token" not in b
    assert rows("attendance") == before


def test_spoof_detected(client):
    b = scan(client, SPOOF).json()
    assert b["state"] == "spoof_detected" and b["message"] == "Live face not detected"
    assert b["door_unlocked"] is False and "employee_id" not in b
    assert rows("attendance") == [] and rows("door_events") == []
    [log] = rows("scan_log")
    assert log["result"] == "spoof_detected" and log["employee_id"] is None and log["score"] == 0.12
    entry = audit_service.list_audit(action="spoof_attempt")[0]
    assert entry["target"] == "Welcome Door"


def test_not_identified(client):
    b = scan(client, STRANGER).json()
    assert b["state"] == "not_identified" and b["message"] == "We couldn't identify you"
    assert len(b["tips"]) == 3 and b["door_unlocked"] is False
    assert rows("attendance") == [] and rows("door_events") == []
    [log] = rows("scan_log")
    assert log["result"] == "not_identified" and log["employee_id"] is None and log["score"] < 0.5


def test_temporary_liveness_log_has_scores_only(client):
    # TEMPORARY liveness investigation log: one line per frame of a judged scan, numbers only
    from app.core.config import settings
    scan(client, KNOWN)
    scan(client, values=[KNOWN, SPOOF, KNOWN])
    scan(client, NO_FACE)  # nothing judged, no line
    [path] = list(settings.liveness_log_dir.iterdir())
    header, *lines = path.read_text(encoding="utf-8").splitlines()
    cols = header.split(",")
    assert cols[:5] == ["time", "entrance", "state", "frame", "face_px"]
    col = lambda name: [l.split(",")[cols.index(name)] for l in lines]
    assert col("state") == ["checked_in"] * WINDOW + ["spoof_detected"] * WINDOW
    assert col("frame")[:2] == ["1/3", "2/3"]
    assert col("final_score")[WINDOW:] == ["0.9700", "0.1200", "0.9700"]
    assert col("window_min") == ["0.9700"] * WINDOW + ["0.1200"] * WINDOW
    text = path.read_text(encoding="utf-8")
    assert "E1" not in text and "Maya Calloway" not in text  # no employee ID or name


# Liveness window (all frames must be live) --------------------------------------

def test_one_spoof_frame_fails_the_whole_window(client):
    b = scan(client, values=[KNOWN, KNOWN, SPOOF]).json()
    assert b["state"] == "spoof_detected" and b["door_unlocked"] is False
    assert rows("attendance") == []
    [log] = rows("scan_log")
    assert log["result"] == "spoof_detected" and log["score"] == 0.12  # the window's lowest score


def test_all_live_frames_pass_and_only_the_last_frame_is_embedded(client, engine):
    assert scan(client, KNOWN).json()["state"] == "checked_in"
    assert engine.analyzer.embedded == 1  # the other frames: detection only
    assert len(engine.spoof.calls) == WINDOW  # but every frame gets a liveness check


def test_face_lost_in_part_of_the_window_is_not_judged(client):
    b = scan(client, values=[KNOWN, NO_FACE, KNOWN]).json()
    assert b["state"] == "no_face" and b["hint"] == "hold_still"
    assert rows("scan_log") == [] and rows("attendance") == []


def test_scan_needs_exactly_the_window_size(client):
    r = scan(client, values=[KNOWN] * 2)
    assert r.status_code == 422 and "must send 3 camera frames" in r.json()["detail"]
    assert rows("scan_log") == []


def test_demo_safe_liveness_defaults():
    # demo-safe defaults (not tuned or validated): 3 frames, no borderline band,
    # threshold 0.6, senior's model input
    from app.core.config import settings
    from app.services.settings_service import get_many
    v = get_many(["liveness_window_frames", "liveness_borderline_margin", "spoof_crop_reference_enabled",
                  "kiosk_lockout_failures", "kiosk_lockout_seconds"])
    assert v == {"liveness_window_frames": 3, "liveness_borderline_margin": 0.0,
                 "spoof_crop_reference_enabled": 0, "kiosk_lockout_failures": 3, "kiosk_lockout_seconds": 30}
    assert settings.anti_spoofing_threshold == 0.6


def test_window_size_is_a_setting_and_published_for_the_kiosk(client):
    from app.services.settings_service import update_setting, validate_facetrack_value
    assert client.get("/api/kiosk/config").json() == {"frames": 3, "interval_ms": 100}
    update_setting("liveness_window_frames", validate_facetrack_value("liveness_window_frames", 5))
    assert client.get("/api/kiosk/config").json()["frames"] == 5
    assert scan(client, values=[KNOWN] * 5).json()["state"] == "checked_in"
    for bad in (2.5, 0, 11):
        with pytest.raises(ValueError):
            validate_facetrack_value("liveness_window_frames", bad)


def test_borderline_window_is_not_live_and_offers_the_front_desk(client):
    # with a margin of 0.10 (default 0): a window whose lowest score is 0.65 is too close to call
    from app.services.settings_service import update_setting
    update_setting("liveness_borderline_margin", 0.10)
    b = scan(client, values=[KNOWN, BORDER, KNOWN]).json()
    assert b["state"] == "spoof_detected" and b["borderline"] is True
    assert b["message"] == "We couldn't confirm a live face. Try again or use the front desk."
    assert b["door_unlocked"] is False and rows("attendance") == []
    [log] = rows("scan_log")
    assert log["result"] == "spoof_detected" and log["score"] == 0.65
    assert audit_service.list_audit(action="spoof_attempt")


def test_no_borderline_band_by_default(client):
    assert scan(client, BORDER).json()["state"] == "checked_in"   # 0.65 >= 0.6 is live


def test_clear_spoof_is_not_marked_borderline(client):
    assert "borderline" not in scan(client, SPOOF).json()


# Lockout after repeated failed scans ----------------------------------------------

def test_three_failed_scans_lock_that_entrance_for_30_seconds(client, clock):
    assert "lockout_seconds" not in scan(client, SPOOF).json()
    assert "lockout_seconds" not in scan(client, STRANGER).json()   # both kinds of failure count
    third = scan(client, SPOOF).json()
    assert third["state"] == "spoof_detected" and third["lockout_seconds"] == 30
    [entry] = audit_service.list_audit(action="kiosk_lockout")
    assert entry["target"] == "Welcome Door" and "3 failed scans in a row" in entry["reason"]
    logged = len(rows("scan_log"))

    clock.t += timedelta(seconds=10)
    b = scan(client, KNOWN).json()   # even a registered, live face is refused while locked
    assert b["state"] == "locked" and b["lockout_seconds"] == 20 and b["door_unlocked"] is False
    assert "front desk" in b["message"]
    assert len(rows("scan_log")) == logged and rows("attendance") == []   # not analysed, not logged
    assert scan(client, KNOWN, entrance="second").json()["state"] == "checked_in"  # other entrance unaffected

    clock.t += timedelta(seconds=21)
    assert scan(client, KNOWN).json()["state"] == "already_checked_in"   # lock over
    assert audit_service.verify_chain()["ok"]


def test_success_resets_the_failure_count_and_no_face_does_not_count(client):
    scan(client, SPOOF)
    scan(client, SPOOF)
    scan(client, NO_FACE)
    assert scan(client, KNOWN).json()["state"] == "checked_in"   # resets the count
    scan(client, SPOOF)
    assert "lockout_seconds" not in scan(client, SPOOF).json()
    assert audit_service.list_audit(action="kiosk_lockout") == []


def test_after_a_lock_the_count_starts_again(client, clock):
    for _ in range(3):
        scan(client, SPOOF)
    clock.t += timedelta(seconds=31)
    assert "lockout_seconds" not in scan(client, SPOOF).json()   # 1 of a fresh 3


def test_lockout_is_adjustable(client):
    from app.services.settings_service import update_setting
    update_setting("kiosk_lockout_failures", 2)
    update_setting("kiosk_lockout_seconds", 45)
    scan(client, STRANGER)
    assert scan(client, STRANGER).json()["lockout_seconds"] == 45
    update_setting("kiosk_lockout_seconds", 0)   # 0 = never lock
    for _ in range(4):
        assert scan(client, STRANGER, entrance="second").json()["state"] == "not_identified"


def test_no_face_is_not_logged(client):
    b = scan(client, NO_FACE).json()
    assert b["state"] == "no_face" and b["door_unlocked"] is False
    assert rows("scan_log") == [] and rows("attendance") == []


# Input checks -----------------------------------------------------------------

def test_entrance_validation(client):
    r = scan(client, entrance="back")
    assert r.status_code == 422 and "entrance" in r.json()["detail"].lower()
    assert scan(client, entrance="Second Door").json()["entrance"] == "Second Door"


def test_bad_or_missing_image(client):
    r = client.post("/api/kiosk/scan", data={"entrance": "welcome"},
                    files=[("image", ("frame.jpg", b"not an image", "image/jpeg"))] * WINDOW)
    assert r.status_code == 422 and "could not be read" in r.json()["detail"]
    assert client.post("/api/kiosk/scan", data={"entrance": "welcome"}).status_code == 422
    assert rows("scan_log") == []


def test_kiosk_needs_no_login(client):
    assert client.get("/api/auth/me").status_code == 401  # not logged in...
    assert scan(client).status_code == 200                 # ...and the kiosk still works


def test_frames_never_stored(client, temp_db):
    sent = frame(KNOWN)
    r = client.post("/api/kiosk/scan", data={"entrance": "welcome"},
                    files=[("image", ("frame.jpg", sent, "image/jpeg"))] * WINDOW)
    assert r.json()["state"] == "checked_in"
    scan(client, SPOOF)
    scan(client, STRANGER)
    assert [p.name for p in temp_db.parent.iterdir() if p.name != "test.db"] == []
    assert not db_contains(sent[200:400], temp_db)
    with get_db() as conn:
        for table in ("scan_log", "door_events", "attendance", "audit_log"):
            for name, typ in database.column_types(conn, table).items():
                assert typ not in ("BLOB", "BYTEA"), (table, name)


# Aspect-preserving resize (4:3 letterbox) -------------------------------------

def test_letterbox_wide_frame():
    out, scale, pad_x, pad_y = liveness.letterbox_4_3(np.full((720, 1280, 3), 9, np.uint8))
    assert out.shape == (480, 640, 3) and scale == 2.0 and (pad_x, pad_y) == (0, 120)
    assert out[0, 320, 0] == 0 and out[240, 320, 0] == 9  # black bars top, picture in the middle


def test_letterbox_tall_frame():
    out, scale, pad_x, pad_y = liveness.letterbox_4_3(np.full((640, 480, 3), 9, np.uint8))
    assert out.shape == (480, 640, 3) and (pad_x, pad_y) == (186, 0)
    assert out[240, 0, 0] == 0 and out[240, 320, 0] == 9


def test_letterbox_4_3_frame_unchanged():
    src = np.random.default_rng(1).integers(0, 255, (480, 640, 3), dtype=np.uint8)
    out, scale, pad_x, pad_y = liveness.letterbox_4_3(src)
    assert (scale, pad_x, pad_y) == (1.0, 0, 0) and np.array_equal(out, src)


@pytest.mark.parametrize("w,h,expected_bbox", [
    (640, 480, [270, 190, 370, 290]),     # 4:3 webcam frame
    (1280, 960, [540, 380, 740, 580]),    # 4:3, larger
    (1280, 720, [540, 260, 740, 460]),    # 16:9: padded top and bottom (pad_y = 120 at full size)
    (480, 640, [174, 253, 307, 387]),     # portrait: padded left and right
])
def test_bbox_mapped_back_to_original_frame(client, engine, w, h, expected_bbox):
    b = scan(client, KNOWN, w=w, h=h).json()
    assert b["state"] == "checked_in"
    assert engine.analyzer.seen_shapes[-1] == (480, 640, 3)  # detector always gets 640x480
    frame_shape, bbox = engine.spoof.calls[-1]
    assert frame_shape == (h, w, 3)                          # liveness runs on the original frame
    assert bbox == expected_bbox


# Minimum face size -------------------------------------------------------------

def test_small_face_asks_to_move_closer_and_is_not_logged(client, engine):
    b = scan(client, FAR_AWAY).json()
    assert b["state"] == "no_face" and b["hint"] == "move_closer"
    assert b["message"] == "Please move closer to the camera."
    assert rows("scan_log") == [] and rows("attendance") == [] and rows("door_events") == []
    assert engine.spoof.calls == []  # no liveness check on a face that is too small


def test_minimum_face_size_is_adjustable(client):
    from app.services.settings_service import update_setting
    update_setting("kiosk_min_face_px", 50)
    assert scan(client, FAR_AWAY).json()["state"] == "checked_in"


def test_default_minimum_is_90_px(client):
    from app.services.settings_service import get_many
    assert get_many(["kiosk_min_face_px"])["kiosk_min_face_px"] == 90.0
    assert scan(client, KNOWN).json()["state"] == "checked_in"  # 100 px face passes
