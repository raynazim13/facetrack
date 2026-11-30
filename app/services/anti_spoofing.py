# app/services/anti_spoofing.py
import cv2
import numpy as np
import onnxruntime as ort
import requests
from pathlib import Path
from app.core.config import settings
from app.core.logger import get_logger

logger = get_logger(__name__)

# Stronger anti-spoofing cues for photo / screen attacks.
# We keep the live-face score as the main signal, but add a structured penalty
# when the crop looks like a flat printed photo or a high-quality display.
#
# FaceTrack: the constants that were hard-coded here are now adjustable settings
# (defaults in config.py, overrides through the settings API). The skin-hue share
# and colour saturation rules are OFF by default, because both vary with skin tone
# and lighting and could refuse real employees unevenly. Their code is kept.


def load_spoof_config() -> dict:
    """All heuristic settings in one read (DB override, else config.py default)."""
    from app.services.settings_service import FACETRACK_KEYS, get_many
    return get_many([k for k in FACETRACK_KEYS if k.startswith("spoof_")])


def photo_attack_breakdown(crop: np.ndarray, cfg: dict) -> dict:
    """Penalty added by each rule for an RGB face crop (0 when a rule is off or not triggered).
    Their sum, capped at 1, is the attack score: higher means more photo-like."""
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
    out = {"sharpness": 0.0, "edges": 0.0, "moire": 0.0, "saturation": 0.0, "skin": 0.0, "glare": 0.0}

    # 1. Laplacian sharpness penalty (blurry out-of-focus display or static photo print)
    if cfg["spoof_sharpness_enabled"]:
        lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        if lap_var < cfg["spoof_low_sharpness"]:
            out["sharpness"] = cfg["spoof_sharpness_penalty"]

    # 2. Edge density check
    if cfg["spoof_edge_enabled"]:
        edges = cv2.Canny(gray, cfg["spoof_canny_low"], cfg["spoof_canny_high"])
        edge_density = float(np.count_nonzero(edges) / max(1, edges.size))
        if edge_density < cfg["spoof_low_edge_density"]:
            out["edges"] = cfg["spoof_low_edge_penalty"]
        elif edge_density > cfg["spoof_high_edge_density"]:
            out["edges"] = cfg["spoof_high_edge_penalty"]

    # 3. FFT Moire Pattern Analysis (detect periodic digital display grid lines)
    if cfg["spoof_moire_enabled"]:
        try:
            h, w = gray.shape
            if h >= 64 and w >= 64:
                f = np.fft.fft2(gray)
                fshift = np.fft.fftshift(f)
                magnitude_spectrum = 20 * np.log(np.abs(fshift) + 1)
                cy, cx = h // 2, w // 2
                r = max(1, int(min(h, w) * cfg["spoof_moire_center_fraction"]))
                # Exclude center low frequencies (DC component and basic shapes)
                magnitude_spectrum[cy-r:cy+r, cx-r:cx+r] = 0
                # Exclude horizontal and vertical axes (contains camera sensor borders)
                magnitude_spectrum[cy-1:cy+2, :] = 0
                magnitude_spectrum[:, cx-1:cx+2] = 0
                peak_to_average = np.max(magnitude_spectrum) / max(1.0, np.mean(magnitude_spectrum))
                if peak_to_average > cfg["spoof_moire_high"]:
                    out["moire"] = cfg["spoof_moire_high_penalty"]
                elif peak_to_average > cfg["spoof_moire_low"]:
                    out["moire"] = cfg["spoof_moire_low_penalty"]
        except Exception as e:
            logger.debug(f"[AntiSpoofing] FFT calculation skipped: {e}")

    # 4. HSV Saturation check (screen glow saturation). OFF by default (see above).
    if cfg["spoof_saturation_enabled"]:
        mean_sat = float(np.mean(hsv[:, :, 1]))
        if mean_sat > cfg["spoof_saturation_high"]:
            out["saturation"] = cfg["spoof_saturation_high_penalty"]
        elif mean_sat > cfg["spoof_saturation_low"]:
            out["saturation"] = cfg["spoof_saturation_low_penalty"]

    # 5. Skin Color Ratio check in HSV (real skin tones vs screen backlight tints).
    #    OFF by default (see above).
    if cfg["spoof_skin_enabled"]:
        skin_mask = hsv[:, :, 0] <= cfg["spoof_skin_hue_max"]
        skin_mask &= (hsv[:, :, 1] >= cfg["spoof_skin_sat_min"]) & (hsv[:, :, 1] <= cfg["spoof_skin_sat_max"])
        skin_mask &= (hsv[:, :, 2] >= cfg["spoof_skin_val_min"]) & (hsv[:, :, 2] <= cfg["spoof_skin_val_max"])
        skin_ratio = float(np.count_nonzero(skin_mask) / max(1, skin_mask.size))
        if skin_ratio < cfg["spoof_skin_low"]:
            out["skin"] = cfg["spoof_skin_low_penalty"]
        elif skin_ratio < cfg["spoof_skin_mid"]:
            out["skin"] = cfg["spoof_skin_mid_penalty"]

    # 6. Flat display glare check (pure white specular reflections on screen surface)
    if cfg["spoof_glare_enabled"]:
        glare_mask = (hsv[:, :, 2] > cfg["spoof_glare_val_min"]) & (hsv[:, :, 1] < cfg["spoof_glare_sat_max"])
        glare_ratio = float(np.count_nonzero(glare_mask) / max(1, glare_mask.size))
        if glare_ratio > cfg["spoof_glare_high"]:
            out["glare"] = cfg["spoof_glare_high_penalty"]
        elif glare_ratio > cfg["spoof_glare_low"]:
            out["glare"] = cfg["spoof_glare_low_penalty"]
    return out


def photo_attack_score(crop: np.ndarray, cfg: dict) -> float:
    # Cap it so normal live faces are not over-penalized.
    return max(0.0, min(1.0, sum(photo_attack_breakdown(crop, cfg).values())))


def apply_attack_penalty(real_conf: float, attack_score: float, cfg: dict) -> float:
    """Apply a more aggressive penalty to photo-like attacks."""
    if attack_score >= cfg["spoof_attack_strong"]:
        return real_conf * cfg["spoof_attack_strong_factor"]
    if attack_score >= cfg["spoof_attack_medium"]:
        return real_conf * cfg["spoof_attack_medium_factor"]
    if attack_score >= cfg["spoof_attack_weak"]:
        return real_conf * cfg["spoof_attack_weak_factor"]
    return real_conf


class AntiSpoofing:
    def __init__(self):
        try:
            # Check if model file exists, else download if not
            if not settings.antispoof_model.exists():
                logger.info(f"[AntiSpoofing] Model not found, downloading from GitHub...")
                self._download_model()

            self.session = ort.InferenceSession(
                str(settings.antispoof_model),
                providers=["CPUExecutionProvider"]
            )
            self.input_name = self.session.get_inputs()[0].name
            self.input_size = (128, 128)   # MiniFASNet fixed input size

            logger.info(
                f"[AntiSpoofing] ONNX model loaded · "
                f"{settings.antispoof_model.name} · "
                f"input={self.input_size}"
            )

        except Exception as e:
            logger.error(f"[AntiSpoofing] Failed to initialize: {e}")
            self.session = None

    def _download_model(self):
        """Download the anti-spoofing model from GitHub realeases."""
        url = "https://github.com/facenox/face-antispoof-onnx/releases/download/v1.0.0/best_model_quantized.onnx"
        settings.antispoof_model.parent.mkdir(parents=True, exist_ok=True)

        try:
            response = requests.get(url, stream= True)
            response.raise_for_status()

            with open(settings.antispoof_model, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    f.write(chunk)
            logger.info(f"[AntiSpoofing] Downloaded model to {settings.antispoof_model}")
        except Exception as e:
            raise FileNotFoundError(
                f"Failed to download anti-spoofing model: {e}"
                f"Please manually download from {url}\n"
                f"and save to {settings.antispoof_model}"
            )
        

    # ─ BBox expansion ─

    def _expand_bbox(self, bbox: list, scale: float, img_shape: tuple) -> list:
        """
        Expand bbox by scale factor from its centre point.
        Clamped to frame boundaries.

        MiniFASNet requires surrounding context (forehead, ears, chin)
        to detect moiré patterns and flat-surface reflections.
        Scale of 2.7 is the value used in the original MiniFAS paper.
        """
        x1, y1, x2, y2 = bbox
        w = x2 - x1
        h = y2 - y1

        cx = x1 + w / 2
        cy = y1 + h / 2

        new_w = w * scale
        new_h = h * scale

        new_x1 = int(max(0, cx - new_w / 2))
        new_y1 = int(max(0, cy - new_h / 2))
        new_x2 = int(min(img_shape[1], cx + new_w / 2))
        new_y2 = int(min(img_shape[0], cy + new_h / 2))

        return [new_x1, new_y1, new_x2, new_y2]

    # ─ Preprocessing ─

    def _preprocess(self, frame: np.ndarray, bbox: list, mode: str = "legacy",
                    scale: float = 1.5) -> np.ndarray | None:
        """FaceTrack: two ways to build the model input.
        "reference": as in the model's own code (github.com/facenox/face-antispoof-onnx,
            src/inference/preprocess.py): square crop of max(w, h) * scale (1.5 there),
            out-of-image parts filled by reflection (BORDER_REFLECT_101), resized with
            INTER_AREA when shrinking (INTER_LANCZOS4 when enlarging), RGB, divided by 255.
        "legacy": the senior's version below (scale 1.8, black padding, default resize)."""
        if mode == "reference":
            return self._preprocess_reference(frame, bbox, scale)
        return self._preprocess_legacy(frame, bbox)

    def _preprocess_reference(self, frame: np.ndarray, bbox: list, scale: float) -> np.ndarray | None:
        x1, y1, x2, y2 = bbox
        w, h = x2 - x1, y2 - y1
        if w <= 0 or h <= 0:
            return None
        img_h, img_w = frame.shape[:2]
        size = int(max(w, h) * scale)
        cx, cy = x1 + w / 2, y1 + h / 2
        sx, sy = int(cx - max(w, h) * scale / 2), int(cy - max(w, h) * scale / 2)
        cx1, cy1 = max(0, sx), max(0, sy)
        cx2, cy2 = min(img_w, sx + size), min(img_h, sy + size)
        crop = frame[cy1:cy2, cx1:cx2]
        if crop.size == 0:
            return None
        top, left = cy1 - sy, cx1 - sx
        bottom, right = (sy + size) - cy2, (sx + size) - cx2
        if top or left or bottom or right:
            crop = cv2.copyMakeBorder(crop, top, bottom, left, right, cv2.BORDER_REFLECT_101)
        crop = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        side = self.input_size[0]
        interp = cv2.INTER_LANCZOS4 if side > max(crop.shape[:2]) else cv2.INTER_AREA
        crop = cv2.resize(crop, self.input_size, interpolation=interp)
        crop = crop.transpose(2, 0, 1).astype(np.float32) / 255.0
        return np.expand_dims(crop, axis=0)

    def _preprocess_legacy(self, frame: np.ndarray, bbox: list) -> np.ndarray | None:
        """
        Crop expanded bbox region from full frame.
        Resize to 128×128 RGB, normalise to [0,1], convert to NCHW float32.
        Preserves aspect ratio by making the crop square and padding out-of-bounds areas with black.
        """
        x1, y1, x2, y2 = bbox
        w = x2 - x1
        h = y2 - y1
        
        # Make the crop a perfect square based on the larger dimension
        size = max(w, h)
        cx = x1 + w / 2
        cy = y1 + h / 2
        
        # Expand the size by the scale factor (1.8 is standard for this MiniFASNet model)
        expanded_size = int(size * 1.8)
        
        # Calculate crop coordinates
        src_x1 = int(cx - expanded_size / 2)
        src_y1 = int(cy - expanded_size / 2)
        src_x2 = src_x1 + expanded_size
        src_y2 = src_y1 + expanded_size
        
        # Determine overlap with the frame
        img_h, img_w = frame.shape[:2]
        
        # If the crop fits perfectly, do a direct crop
        if src_x1 >= 0 and src_y1 >= 0 and src_x2 <= img_w and src_y2 <= img_h:
            crop = frame[src_y1:src_y2, src_x1:src_x2]
        else:
            # Otherwise, crop the overlapping area and pad the rest with black
            crop_x1 = max(0, src_x1)
            crop_y1 = max(0, src_y1)
            crop_x2 = min(img_w, src_x2)
            crop_y2 = min(img_h, src_y2)
            
            sub_crop = frame[crop_y1:crop_y2, crop_x1:crop_x2]
            if sub_crop.size == 0:
                return None
                
            # Create a black square canvas
            crop = np.zeros((expanded_size, expanded_size, 3), dtype=np.uint8)
            
            # Calculate where to paste the sub_crop onto the canvas
            pad_x1 = max(0, -src_x1)
            pad_y1 = max(0, -src_y1)
            pad_x2 = pad_x1 + (crop_x2 - crop_x1)
            pad_y2 = pad_y1 + (crop_y2 - crop_y1)
            
            crop[pad_y1:pad_y2, pad_x1:pad_x2] = sub_crop

        # Model expects RGB — camera frame is BGR
        crop = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        crop = cv2.resize(crop, self.input_size)

        # Normalise + NCHW float32
        crop = crop.astype(np.float32) / 255.0
        crop = crop.transpose(2, 0, 1)        # HWC → CHW
        crop = np.expand_dims(crop, axis=0)   # CHW → NCHW (1, 3, 128, 128)

        return crop

    def _photo_attack_score(self, crop: np.ndarray, cfg: dict | None = None) -> float:
        """Estimate how photo-like the crop appears (flat photo, print, or screen display).
        Returns a value in [0, 1], where higher means more suspicious.
        FaceTrack: the rules now live in photo_attack_breakdown() and use adjustable settings."""
        return photo_attack_score(crop, cfg or load_spoof_config())

    # ─ Softmax ─

    @staticmethod
    def _softmax(logits: np.ndarray) -> np.ndarray:
        """Convert raw logits to probabilities. Stable against large values."""
        exp = np.exp(logits - np.max(logits))
        return exp / exp.sum()

    # ─Public API ─
    def check(self, face_img: np.ndarray, bbox: list[int]) -> float:
        """
        Returns:
         confidence (float) — real-class probability 0.0–1.0
         Returns 0.0 on failure (treated as spoof by caller)
        """
        return self.check_detail(face_img, bbox)["conf"]

    def check_detail(self, face_img: np.ndarray, bbox: list[int], mode: str | None = None) -> dict:
        """FaceTrack: same result as check(), plus the parts it is made of, for the
        liveness investigation: model (raw model live probability), attack (photo-attack
        score), breakdown (penalty per heuristic rule) and conf (final score).
        mode: "reference" or "legacy" input (see _preprocess); None = the setting."""
        detail = {"model": None, "attack": None, "breakdown": {}, "conf": 0.0}
        if self.session is None:
            return detail

        try:
            cfg = load_spoof_config()  # FaceTrack: adjustable heuristic settings
            if mode is None:
                mode = "reference" if cfg["spoof_crop_reference_enabled"] else "legacy"
            detail["input"] = mode
            tensor = self._preprocess(face_img, bbox, mode, cfg["spoof_crop_scale"])
            if tensor is None:
                return detail

            outputs   = self.session.run(None, {self.input_name: tensor})
            # index 0 = real, 1 = spoof. softmax(...)[0] >= p is the same rule as the
            # reference's logit difference >= log(p / (1 - p)).
            scores    = self._softmax(outputs[0][0])
            real_conf = float(scores[0])
            detail["model"] = real_conf

            # Stronger penalty for obviously photo-like surfaces.
            face_crop = face_img[max(0, bbox[1]):min(face_img.shape[0], bbox[3]),
                                 max(0, bbox[0]):min(face_img.shape[1], bbox[2])]
            if face_crop.size > 0:
                crop_resized = cv2.resize(face_crop, self.input_size)
                crop_rgb = cv2.cvtColor(crop_resized, cv2.COLOR_BGR2RGB)
                breakdown = photo_attack_breakdown(crop_rgb, cfg)
                attack_score = max(0.0, min(1.0, sum(breakdown.values())))
            else:
                breakdown, attack_score = {}, 0.0

            # Apply a more aggressive penalty to photo-like attacks (FaceTrack: adjustable).
            real_conf = apply_attack_penalty(real_conf, attack_score, cfg)
            detail.update(attack=attack_score, breakdown=breakdown, conf=real_conf)

            logger.info(
                f"[AntiSpoofing] conf={real_conf:.4f} attack_score={attack_score:.3f}"
            )
            return detail

        except Exception as e:
            logger.error(f"[AntiSpoofing] Inference failed: {e}")
            return detail

antiSpoofing = AntiSpoofing()