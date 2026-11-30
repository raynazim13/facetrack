# tests/test_antispoof_settings.py
# Anti-spoofing heuristic: adjustable settings, skin-hue and saturation rules OFF by default.
import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import login_as

from app.core.config import settings
from app.services.anti_spoofing import (
    apply_attack_penalty, load_spoof_config, photo_attack_breakdown, photo_attack_score,
)
from app.services.settings_service import FACETRACK_KEYS, update_setting


def crop(rgb, noise=0, seed=0):
    """128x128 RGB face-sized crop of one colour, optionally with texture."""
    img = np.full((128, 128, 3), rgb, dtype=np.int16)
    if noise:
        img += np.random.default_rng(seed).integers(-noise, noise + 1, img.shape, dtype=np.int16)
    return np.clip(img, 0, 255).astype(np.uint8)


# A saturated warm skin tone: HSV saturation about 178, above both the saturation
# limits (115 / 130) and the skin-pixel saturation range (40 to 170). With the
# senior's rules on, this real-skin colour is penalised twice.
WARM_SKIN = (200, 120, 60)


def test_defaults_skin_and_saturation_off_others_on():
    cfg = load_spoof_config()
    assert cfg["spoof_skin_enabled"] == 0 and cfg["spoof_saturation_enabled"] == 0
    for rule in ("sharpness", "edge", "moire", "glare"):
        assert cfg[f"spoof_{rule}_enabled"] == 1
    assert cfg["spoof_low_sharpness"] == 45.0 and cfg["spoof_high_edge_density"] == 0.08


@pytest.mark.parametrize("rgb", [WARM_SKIN, (40, 40, 255), (90, 60, 45)])
def test_skin_and_saturation_rules_apply_no_penalty_by_default(rgb):
    parts = photo_attack_breakdown(crop(rgb, noise=6), load_spoof_config())
    assert parts["skin"] == 0.0 and parts["saturation"] == 0.0


def test_same_crop_is_penalised_when_rules_switched_on():
    c = crop(WARM_SKIN, noise=6)
    before = photo_attack_breakdown(c, load_spoof_config())
    update_setting("spoof_skin_enabled", 1)
    update_setting("spoof_saturation_enabled", 1)
    after = photo_attack_breakdown(c, load_spoof_config())
    assert after["skin"] == 0.40 and after["saturation"] == 0.30
    assert sum(after.values()) == pytest.approx(sum(before.values()) + 0.70)


def test_sharpness_and_edge_rules_on_by_default():
    flat = crop((128, 128, 128))  # no texture at all: blurry and edge-free
    parts = photo_attack_breakdown(flat, load_spoof_config())
    assert parts["sharpness"] == 0.45 and parts["edges"] == 0.35
    assert photo_attack_score(flat, load_spoof_config()) == pytest.approx(0.80)


def test_sharpness_and_edge_rules_adjustable():
    flat = crop((128, 128, 128))
    update_setting("spoof_low_sharpness", 0)       # nothing counts as blurry any more
    update_setting("spoof_low_edge_penalty", 0.1)
    parts = photo_attack_breakdown(flat, load_spoof_config())
    assert parts["sharpness"] == 0 and parts["edges"] == 0.1
    update_setting("spoof_edge_enabled", 0)
    assert photo_attack_breakdown(flat, load_spoof_config())["edges"] == 0


def test_attack_penalty_tiers_default_and_adjustable():
    cfg = load_spoof_config()
    assert apply_attack_penalty(1.0, 0.90, cfg) == pytest.approx(0.01)
    assert apply_attack_penalty(1.0, 0.70, cfg) == pytest.approx(0.15)
    assert apply_attack_penalty(1.0, 0.45, cfg) == pytest.approx(0.40)
    assert apply_attack_penalty(1.0, 0.30, cfg) == 1.0
    update_setting("spoof_attack_weak", 0.5)
    assert apply_attack_penalty(1.0, 0.45, load_spoof_config()) == 1.0


def test_every_heuristic_constant_is_a_setting():
    import inspect
    from app.services import anti_spoofing
    src = inspect.getsource(anti_spoofing.photo_attack_breakdown) + inspect.getsource(anti_spoofing.apply_attack_penalty)
    # no numeric thresholds left in the rules except structural ones (0, 1, 2, 20 in log, 64 min size)
    import re
    numbers = set(re.findall(r"(?<![\w.])\d+\.\d+(?![\w])", src))
    assert numbers <= {"0.0", "1.0"}, numbers
    spoof_keys = [k for k in FACETRACK_KEYS if k.startswith("spoof_") and not k.startswith("spoof_crop_")]
    assert len(spoof_keys) >= 40 and all(k in src for k in spoof_keys if k != "spoof_")
    # the model input settings are used where the input is built
    detail_src = inspect.getsource(anti_spoofing.AntiSpoofing.check_detail)
    assert all(k in detail_src for k in FACETRACK_KEYS if k.startswith("spoof_crop_"))


# Settings API (admin) --------------------------------------------------------

@pytest.fixture
def admin():
    import main
    with TestClient(main.app, base_url="https://testserver") as c:
        login_as(c)
        yield c


def test_settings_api_lists_new_settings(admin):
    body = admin.get("/api/settings/").json()
    assert body["settings"]["spoof_skin_enabled"] == 0
    assert body["defaults"]["kiosk_min_face_px"] == 90.0
    assert "0 = rule off" in body["descriptions"]["spoof_skin_enabled"]


@pytest.mark.parametrize("key,value,ok", [
    ("spoof_skin_enabled", 1, True),
    ("spoof_skin_enabled", 2, False),
    ("spoof_low_sharpness", 60, True),
    ("spoof_low_sharpness", -1, False),
    ("spoof_high_edge_density", 1.5, False),
    ("kiosk_min_face_px", 120, True),
    ("kiosk_min_face_px", 500, False),
])
def test_settings_api_validation(admin, key, value, ok):
    r = admin.put(f"/api/settings/{key}", json={"value": value})
    assert (r.status_code == 200) == ok, r.json()


def test_settings_api_reset(admin):
    admin.put("/api/settings/spoof_skin_enabled", json={"value": 1})
    assert load_spoof_config()["spoof_skin_enabled"] == 1
    r = admin.delete("/api/settings/spoof_skin_enabled")
    assert r.status_code == 200 and r.json()["restored_default"] == settings.spoof_skin_enabled == 0
    assert load_spoof_config()["spoof_skin_enabled"] == 0
