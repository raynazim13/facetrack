# app/services/liveness.py
import cv2
import numpy as np
from app.services.settings_service import get_setting
from app.core.config import settings
from app.core.logger import get_logger

logger = get_logger(__name__)

# Recognition uses one primary face at a time.
# Keep only the largest detected face to avoid accidental multi-person
# recognition in a single camera frame.


def _clip_bbox(bbox: list[int], w: int, h: int) -> list[int] | None:
    x1, y1, x2, y2 = bbox
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 <= x1 or y2 <= y1:
        return None
    return [x1, y1, x2, y2]


def _engine():
    """FaceTrack: load the face models on first use (not at import), so the
    kiosk API and tests can import this module without loading InsightFace."""
    from app.services.face_analyzer import faceAnalyzer
    from app.services.anti_spoofing import antiSpoofing
    return faceAnalyzer, antiSpoofing


DETECT_W, DETECT_H = 640, 480   # detector input, 4:3


def letterbox_4_3(frame: np.ndarray) -> tuple[np.ndarray, float, int, int]:
    """FaceTrack: fit a frame of any shape into 640x480 WITHOUT stretching it.
    The frame is padded with black to a 4:3 canvas, then scaled down.
    Returns (detector_frame, scale, pad_x, pad_y) so that
        original_x = detector_x * scale - pad_x  (same for y).
    The senior's version resized straight to 640x480, which squashed wide or
    tall frames until faces were no longer detected."""
    h, w = frame.shape[:2]
    target = DETECT_W / DETECT_H
    if w / h > target:            # too wide: pad top and bottom
        canvas_w, canvas_h = w, int(round(w / target))
    else:                         # too tall (or exact): pad left and right
        canvas_w, canvas_h = int(round(h * target)), h
    pad_x, pad_y = (canvas_w - w) // 2, (canvas_h - h) // 2
    if pad_x or pad_y:
        frame = cv2.copyMakeBorder(frame, pad_y, canvas_h - h - pad_y, pad_x, canvas_w - w - pad_x,
                                   cv2.BORDER_CONSTANT, value=(0, 0, 0))
    scale = canvas_w / DETECT_W
    return cv2.resize(frame, (DETECT_W, DETECT_H)), scale, pad_x, pad_y


def _normalise(embedding: np.ndarray) -> np.ndarray:
    """L2-normalise a 512-dim embedding to unit length.
    Consistent with enrollment.py — callers can use the vector directly
    without a separate normalisation step.
    """
    norm = np.linalg.norm(embedding)
    return (embedding / norm).astype(np.float32) if norm > 0 else embedding.astype(np.float32)


def _detect(faceAnalyzer, img: np.ndarray, embed: bool) -> list:
    """FaceTrack: full InsightFace analysis (detection and embedding) when embed is True,
    otherwise detection only, which is about 40% of the cost. Used for the extra frames
    of a liveness window, where only the box is needed."""
    if embed:
        return faceAnalyzer.app.get(img)
    from types import SimpleNamespace
    boxes, _ = faceAnalyzer.app.det_model.detect(img, max_num=0, metric="default")
    return [SimpleNamespace(bbox=b[:4], det_score=float(b[4]), embedding=None) for b in boxes]


def verify_window(frames: list[np.ndarray], min_face_px: float = 0) -> list[list[dict]]:
    """FaceTrack: liveness window. Runs verify_frame on each frame of one scan; only the
    last frame is embedded (the caller uses its embedding when the whole window is live)."""
    return [verify_frame(f, min_face_px, embed=(i == len(frames) - 1)) for i, f in enumerate(frames)]


def verify_frame(frame: np.ndarray, min_face_px: float = 0, embed: bool = True) -> list[dict]:
    """
    Detect the single primary face in the frame.
    Run anti-spoofing and embedding extraction on that one face only.

    The detector runs on a 640x480 letterboxed frame (aspect ratio kept) for consistency and speed,
    but the returned bbox is scaled back to the original camera frame size so
    overlays and auto-capture work on the real webcam resolution.

    Returns list of dicts — one per detected face:
        face_index  (int)              — detection order (0 = largest face)
        bbox        (list)             — [x1, y1, x2, y2] clipped to original frame
        is_live     (bool | None)      — True/False if checked, None if bbox invalid
        confidence  (float | None)     — MiniFASNetV2 score
        embedding   (np.ndarray | None)— 512-dim vector if is_live=True, else None
    """
    faceAnalyzer, antiSpoofing = _engine()
    # FaceTrack: aspect-preserving resize (pad to 4:3, then scale) instead of stretching
    frame_resized, scale, pad_x, pad_y = letterbox_4_3(frame)
    h, w = frame_resized.shape[:2]

    # Read threshold from DB if admin changed it via UI, else fall back to config.py
    threshold = get_setting(
        "anti_spoofing_threshold",
        fallback=settings.anti_spoofing_threshold
    )

    # Raw InsightFace call — gives bbox + keypoints + embedding per face
    try:
        raw_faces = _detect(faceAnalyzer, frame_resized, embed)
    except Exception as e:
        logger.error(f"[Liveness] Detection failed: {e}")
        return []

    if not raw_faces:
        logger.warning("[Liveness] No faces detected")
        return []

    # Keep only the largest face in the frame for office-style single-person recognition.
    raw_faces = sorted(raw_faces, key=lambda f: (
        (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])
    ), reverse=True)[:1]

    results = []

    for i, face in enumerate(raw_faces):
        bbox = _clip_bbox([int(v) for v in face.bbox], w, h)
        if bbox is None:
            logger.warning(f"[Liveness] Face {i+1}: invalid bbox after clip, skipping")
            continue

        # FaceTrack: face size measured at the detector scale (640x480), so the
        # kiosk minimum means the same for any camera resolution.
        face_px = min(bbox[2] - bbox[0], bbox[3] - bbox[1])
        too_small = face_px < min_face_px

        # Scale the bbox back to the original frame size so the UI and auto-capture
        # operate on the real webcam resolution instead of the internal 640x480 view.
        bbox = _clip_bbox([
            int(round(bbox[0] * scale - pad_x)),
            int(round(bbox[1] * scale - pad_y)),
            int(round(bbox[2] * scale - pad_x)),
            int(round(bbox[3] * scale - pad_y)),
        ], frame.shape[1], frame.shape[0])
        if bbox is None:  # face only in the padding (should not happen)
            continue

        if too_small:
            # FaceTrack: too far from the camera. No liveness check or embedding.
            results.append({"face_index": i, "bbox": bbox, "face_px": face_px, "too_small": True,
                            "is_live": None, "confidence": None, "embedding": None})
            continue

        # Anti-spoofing uses the original camera frame + original bbox.
        detail = antiSpoofing.check_detail(frame, bbox)
        conf = detail["conf"]

        is_live = conf >= threshold

        logger.info(
            f"[Liveness] Face {i+1}: {'REAL' if is_live else 'SPOOF'} "
            f"· conf={conf:.2f} · bbox={bbox}"
        )

        # Extract and normalise embedding only for live faces.
        # Normalised here so callers can use the vector directly without
        # a second normalisation step — consistent with enrollment.py's
        # _extract_embedding(). face_recognizer.py also normalises on its
        # side, so double-normalising a unit vector is a no-op.
        embedding = None
        if is_live and embed:
            raw_emb = face.embedding
            if raw_emb is not None:
                embedding = _normalise(raw_emb)

        results.append({
            "face_index": i,          # 0 = largest face in frame
            "bbox":       bbox,
            "face_px":    face_px,    # FaceTrack: shortest side at 640x480
            "too_small":  False,
            "is_live":    is_live,
            "confidence": round(conf, 4),
            "embedding":  embedding,
            # FaceTrack: score parts and threshold, for the temporary liveness score log
            "liveness":   {**detail, "threshold": threshold},
        })
        
    return results