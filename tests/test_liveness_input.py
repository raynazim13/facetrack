"""Liveness model input (anti_spoofing.py): the reference crop matches the model's own code."""
import numpy as np

from app.services.anti_spoofing import AntiSpoofing


def _engine():
    a = object.__new__(AntiSpoofing)  # no model needed to build the input
    a.input_size = (128, 128)
    return a


def test_reference_input_shape_range_and_colour_order():
    frame = np.zeros((480, 640, 3), np.uint8)
    frame[:, :, 0] = 255  # pure blue in BGR
    t = _engine()._preprocess(frame, [270, 190, 370, 290], mode="reference", scale=1.5)
    assert t.shape == (1, 3, 128, 128) and t.dtype == np.float32
    assert 0.0 <= t.min() and t.max() <= 1.0
    # RGB order: blue ends up in the last channel
    assert t[0, 2].mean() == 1.0 and t[0, 0].mean() == 0.0


def test_reference_crop_side_is_scale_times_largest_box_side():
    # a 100 x 60 box, scale 1.5: square crop of 150 px around the box centre
    frame = np.zeros((480, 640, 3), np.uint8)
    frame[240 - 75:240 + 75, 320 - 75:320 + 75] = 200  # exactly the expected crop
    t = _engine()._preprocess(frame, [270, 210, 370, 270], mode="reference", scale=1.5)
    assert np.allclose(t, 200 / 255, atol=1e-6)  # nothing from outside the 150 px square


def test_reference_fills_outside_the_image_by_reflection_not_black():
    frame = np.full((480, 640, 3), 120, np.uint8)
    t = _engine()._preprocess(frame, [0, 0, 100, 100], mode="reference", scale=1.5)
    assert t.min() > 0.4  # the legacy input pads with black here
    legacy = _engine()._preprocess(frame, [0, 0, 100, 100], mode="legacy")
    assert legacy.min() == 0.0
