"""Liveness score distribution for a set of live or spoof samples.

Each image (or webcam frame) goes through the same path as a kiosk frame:
fitted into 640x480 with black bars, JPEG quality 90 (as the kiosk browser
sends it), then the kiosk's own face detection and liveness check
(app/services/liveness.py), with the current threshold and heuristic settings.

Usage (from the project folder):
  .venv\\Scripts\\python scripts\\liveness_eval.py --webcam 60 --label live --compare
      Captures kiosk-style scans for 60 seconds: each scan is a window of
      liveness_window_frames frames (default 3) taken liveness_frame_interval_ms
      apart (default 100), judged like the kiosk: every frame live, lowest score at
      least the threshold plus the borderline margin. Frames are only held in
      memory and never saved.
  .venv\\Scripts\\python scripts\\liveness_eval.py data\\liveness_samples --window 5
      A folder of images. If it has subfolders (for example live, phone, print),
      each subfolder is reported as its own group.
Options:
  --compare       score every frame twice, with the senior's model input ("legacy")
                  and the model's reference input ("reference"), so before and
                  after are measured on the same frames
  --window 5      folder mode: also judge windows of 5 consecutive images
                  (file-name order) by their lowest score
  --csv out.csv   write one row of scores per frame (numbers only, no images)

Keep sample photos in data\\ (git-ignored). Never commit face photos.
"""
import argparse
import csv
import statistics
import sys
import time
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
THRESHOLDS = [0.5, 0.6, 0.7, 0.8, 0.9, 0.95]


def as_kiosk_frame(img: np.ndarray) -> np.ndarray:
    """Fit into 640x480 keeping the aspect ratio (black bars), then JPEG q90, like kiosk.js."""
    h, w = img.shape[:2]
    s = min(640 / w, 480 / h)
    nw, nh = max(1, round(w * s)), max(1, round(h * s))
    canvas = np.zeros((480, 640, 3), np.uint8)
    x, y = (640 - nw) // 2, (480 - nh) // 2
    canvas[y:y + nh, x:x + nw] = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA)
    ok, jpg = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, 90])
    return cv2.imdecode(jpg, cv2.IMREAD_COLOR)


def score(img: np.ndarray, min_px: float, modes=(None,)) -> list[dict]:
    """One result per input mode (None = the current setting)."""
    from app.services.liveness import verify_frame
    from app.services.anti_spoofing import antiSpoofing, load_spoof_config
    current = "reference" if load_spoof_config()["spoof_crop_reference_enabled"] else "legacy"
    modes = [m or current for m in modes]
    frame = as_kiosk_frame(img)
    faces = verify_frame(frame, min_face_px=min_px, embed=False)
    if not faces:
        return [{"mode": m, "result": "no_face"} for m in modes]
    f = faces[0]
    if f.get("too_small"):
        return [{"mode": m, "result": "too_small", "face_px": f["face_px"]} for m in modes]
    r4 = lambda v: None if v is None else round(float(v), 4)
    thr = f["liveness"]["threshold"]
    out = []
    for m in modes:
        d = f["liveness"] if m == current else antiSpoofing.check_detail(frame, f["bbox"], mode=m)
        out.append({"mode": m, "result": "live" if d["conf"] >= thr else "spoof",
                    "face_px": f["face_px"], "model": r4(d["model"]), "attack": r4(d["attack"]),
                    "conf": r4(d["conf"]), "threshold": thr,
                    "penalties": ";".join(f"{k}={v:.2f}" for k, v in d["breakdown"].items() if v) or "none"})
    return out


def folder_groups(folder: Path) -> dict[str, list[Path]]:
    subs = sorted(p for p in folder.iterdir() if p.is_dir())
    groups = {s.name: sorted(p for p in s.iterdir() if p.suffix.lower() in IMAGE_TYPES) for s in subs}
    top = sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_TYPES)
    if top:
        groups[folder.name] = top
    return {k: v for k, v in groups.items() if v}


def webcam_rows(seconds: float, camera: int, min_px: float, label: str, modes,
                frames: int, interval_ms: float) -> list[dict]:
    """Kiosk-style scans: windows of `frames` frames, interval_ms apart."""
    cap = cv2.VideoCapture(camera, cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    if not cap.isOpened():
        sys.exit("Could not open the webcam.")
    rows, end, w = [], time.time() + seconds, 0
    print(f"Capturing for {seconds:.0f} s, scans of {frames} frames {interval_ms:.0f} ms apart. "
          f"Hold the {label} sample in front of the camera...")
    try:
        while time.time() < end:
            for _ in range(3):
                cap.grab()   # drop frames buffered while the last window was being scored
            grabbed = []
            for i in range(frames):
                if i:
                    time.sleep(interval_ms / 1000)
                ok, frame = cap.read()
                if ok:
                    grabbed.append(frame)
            if len(grabbed) < frames:
                continue
            w += 1
            for i, frame in enumerate(grabbed, 1):
                rows += [{"group": label, "source": f"scan {w} frame {i}", "window": w, **r}
                         for r in score(frame, min_px, modes)]
            grabbed.clear()  # never kept
    finally:
        cap.release()
    return rows


def pct(values, q):
    v = sorted(values)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def report(group: str, rows: list[dict], window: int, margin: float) -> None:
    scored = [r for r in rows if r["result"] in ("live", "spoof")]
    conf = [r["conf"] for r in scored]
    print(f"\n=== {group}: {len(rows)} frames, {len(scored)} scored, "
          f"{sum(r['result'] == 'no_face' for r in rows)} no face, "
          f"{sum(r['result'] == 'too_small' for r in rows)} too small")
    if not conf:
        return
    thr = scored[0]["threshold"]
    model = [r["model"] for r in scored]
    print(f"final score:  min {min(conf):.3f}  p10 {pct(conf, .1):.3f}  p25 {pct(conf, .25):.3f}  "
          f"median {statistics.median(conf):.3f}  p75 {pct(conf, .75):.3f}  p90 {pct(conf, .9):.3f}  max {max(conf):.3f}")
    print(f"model only:   min {min(model):.3f}  median {statistics.median(model):.3f}  max {max(model):.3f}"
          f"   (heuristic penalty applied on {sum(r['conf'] < r['model'] - 1e-9 for r in scored)} frames)")
    print("histogram (final score):")
    for lo in np.arange(0, 1, 0.1):
        n = sum(lo <= c < lo + 0.1 or (lo >= 0.9 and c == 1.0) for c in conf)
        print(f"  {lo:.1f}-{lo + 0.1:.1f} {n:4d} {'#' * round(40 * n / len(conf))}")
    print(f"single frames judged live at the threshold {thr:.2f}: {sum(c >= thr for c in conf)}/{len(conf)} "
          f"({100 * sum(c >= thr for c in conf) / len(conf):.1f}%)")
    print("single frames judged live at other thresholds: " + "  ".join(
        f"{t:.2f}: {100 * sum(c >= t for c in conf) / len(conf):.0f}%" for t in THRESHOLDS))

    if any("window" in r for r in rows):   # webcam: real kiosk-style scans
        scans = {}
        for r in rows:
            scans.setdefault(r["window"], []).append(r)
        judged = {k: [r["conf"] for r in v] for k, v in scans.items() if all(r["result"] in ("live", "spoof") for r in v)}
        mins = list(judged.values()) and [min(v) for v in judged.values()]
        print(f"kiosk scans: {len(scans)} captured, {len(judged)} judged "
              f"({len(scans) - len(judged)} not judged: face lost or too small in some frame)")
        if mins:
            live = sum(m >= thr + margin for m in mins)
            border = sum(thr <= m < thr + margin for m in mins)
            print(f"kiosk decision (threshold {thr:.2f}, borderline margin {margin:.2f}): "
                  f"live {live}/{len(mins)} ({100 * live / len(mins):.0f}%), borderline {border}, "
                  f"not live {len(mins) - live - border}")
            print("scans accepted if lowest score >= t: " + "  ".join(
                f"{t:.2f}: {100 * sum(m >= t for m in mins) / len(mins):.0f}%" for t in THRESHOLDS))
    elif window and len(conf) >= window:
        mins = [min(conf[i:i + window]) for i in range(len(conf) - window + 1)]
        print(f"windows of {window} consecutive images judged live by their lowest score ({len(mins)} windows): "
              + "  ".join(f"{t:.2f}: {100 * sum(m >= t for m in mins) / len(mins):.0f}%" for t in THRESHOLDS))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", nargs="?", type=Path, help="folder of sample images")
    ap.add_argument("--webcam", type=float, metavar="SECONDS", help="capture kiosk-style scans for this long")
    ap.add_argument("--label", default="webcam", help="group name for a webcam capture (live, phone, print)")
    ap.add_argument("--camera", type=int, default=0, help="webcam index (default 0)")
    ap.add_argument("--compare", action="store_true", help="score with both the legacy and the reference model input")
    ap.add_argument("--window", type=int, default=0, help="folder mode: judge windows of N consecutive images")
    ap.add_argument("--csv", type=Path, help="write per-frame scores to this CSV file")
    a = ap.parse_args()
    if not a.folder and not a.webcam:
        ap.error("give a folder of images or --webcam SECONDS")

    from app.services.settings_service import get_many
    cfg = get_many(["kiosk_min_face_px", "liveness_window_frames", "liveness_frame_interval_ms",
                    "liveness_borderline_margin"])
    modes = ("legacy", "reference") if a.compare else (None,)

    rows = []
    if a.folder:
        if not a.folder.is_dir():
            sys.exit(f"Not a folder: {a.folder}")
        groups = folder_groups(a.folder)
        if not groups:
            sys.exit(f"No images found in {a.folder}")
        for group, files in groups.items():
            for p in files:
                img = cv2.imread(str(p), cv2.IMREAD_COLOR)
                rs = ([{"mode": m, "result": "unreadable"} for m in modes] if img is None
                      else score(img, cfg["kiosk_min_face_px"], modes))
                rows += [{"group": group, "source": p.name, **r} for r in rs]
    if a.webcam:
        rows += webcam_rows(a.webcam, a.camera, cfg["kiosk_min_face_px"], a.label, modes,
                            int(cfg["liveness_window_frames"]), cfg["liveness_frame_interval_ms"])

    for key in dict.fromkeys((r["group"], r["mode"]) for r in rows):
        title = f"{key[0]} [{key[1]} input]" if key[1] else key[0]
        report(title, [r for r in rows if (r["group"], r["mode"]) == key], a.window,
               cfg["liveness_borderline_margin"])

    if a.csv:
        fields = ["group", "source", "mode", "result", "face_px", "model", "attack", "penalties", "conf", "threshold"]
        with a.csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        print(f"\nPer-frame scores written to {a.csv}")


if __name__ == "__main__":
    main()
