# app/core/config.py
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import ValidationInfo, field_validator
from pathlib import Path
import os
import secrets

# Dynamically resolve project root
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
ENV_FILE = PROJECT_ROOT / ".env"

# FaceTrack: fixed lists from the report (DR3 sample departments, DR14 entrances)
DEPARTMENTS = [
    "Engineering", "Finance", "Human Resources",
    "Operations", "Marketing", "Customer Support",
]
ENTRANCES = {"welcome": "Welcome Door", "second": "Second Door"}


def ensure_env_secrets(env_path: Path = ENV_FILE) -> None:
    """FaceTrack: create .env with a Fernet key and session secret on first run.
    Values already set in the OS environment or in .env are never overwritten.
    The .env file is git-ignored and must never be committed."""
    from cryptography.fernet import Fernet

    existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    lines = existing.splitlines()

    def _key(line: str) -> str:
        return line.split("=", 1)[0].strip().upper() if "=" in line and not line.lstrip().startswith("#") else ""

    # A key counts as set only with a value: .env.example ships the secrets empty.
    keys_in_file = {_key(line) for line in lines if _key(line) and line.split("=", 1)[1].strip()}
    to_add = []
    if "FERNET_KEY" not in keys_in_file and not os.environ.get("FERNET_KEY"):
        to_add.append(f"FERNET_KEY={Fernet.generate_key().decode()}")
    if "SESSION_SECRET" not in keys_in_file and not os.environ.get("SESSION_SECRET"):
        to_add.append(f"SESSION_SECRET={secrets.token_urlsafe(32)}")
    if "POSTGRES_PASSWORD" not in keys_in_file and not os.environ.get("POSTGRES_PASSWORD"):
        # Stage 3: password for the PostgreSQL container (docker-compose.yml reads it from .env).
        # URL-safe characters only, so it can go straight into DATABASE_URL.
        pg_password = secrets.token_urlsafe(24)
        to_add.append(f"POSTGRES_PASSWORD={pg_password}")
        to_add.append("# To use PostgreSQL instead of SQLite, start it with `docker compose up -d`, then uncomment:")
        # 127.0.0.1, not localhost: on Windows "localhost" tries IPv6 (::1) first, where
        # Docker does not publish the port, and each connection then stalls.
        # sslmode=verify-full: TLS to the database, checked against the local certificate (NFR3)
        to_add.append(f"# DATABASE_URL=postgresql://facetrack:{pg_password}@127.0.0.1:5432/facetrack"
                      "?sslmode=verify-full&sslrootcert=certs/dev-cert.pem")
    # Hybrid split: database passwords for office-db and cloud-db, and the service token
    # office-api uses to call cloud-api. Each container gets only the secrets it needs
    # (docker-compose.yml); the cloud never receives FERNET_KEY.
    for key in ("OFFICE_DB_PASSWORD", "CLOUD_DB_PASSWORD", "SYNC_SERVICE_TOKEN"):
        if key not in keys_in_file and not os.environ.get(key):
            to_add.append(f"{key}={secrets.token_urlsafe(24 if key != 'SYNC_SERVICE_TOKEN' else 32)}")
    if not to_add:
        return
    # Fill empty KEY= lines (copied from .env.example) in place; append the rest.
    for i, line in enumerate(lines):
        value = next((a for a in to_add if _key(line) and a.startswith(_key(line) + "=")), None)
        if value:
            lines[i] = value
            to_add.remove(value)
    header = [] if existing else [
        "# FaceTrack local secrets. Generated on first run. Never commit this file.",
        "# Losing FERNET_KEY makes stored face templates unreadable (re-register faces).",
        "# ADMIN_PASSWORD=facetrack-demo",
    ]
    env_path.write_text("\n".join(header + lines + to_add) + "\n", encoding="utf-8")


# Containers get their secrets from docker-compose.yml and must never write a .env of their own.
if os.environ.get("FACETRACK_SKIP_ENV_FILE") != "1":
    ensure_env_secrets()


class Settings(BaseSettings):
    PROJECT_ROOT: Path = PROJECT_ROOT

    # Model
    model_dir: Path = PROJECT_ROOT / "models"
    analysis_model: str = "buffalo_l"
    antispoof_model: Path = PROJECT_ROOT / "models/antispoof/best_model_quantized.onnx"

    # Thresholds
    similarity_threshold: float = 0.5
    anti_spoofing_threshold: float = 0.6
    auto_capture_threshold: float = 0.8

    # Storage paths
    enrollment_dir: Path = PROJECT_ROOT / "data/enrollment"
    db_path: Path = PROJECT_ROOT / "data/db/faces.db"
    # FaceTrack stage 3: PostgreSQL connection string, for example
    # postgresql://facetrack:<password>@127.0.0.1:5432/facetrack?sslmode=verify-full&sslrootcert=certs/dev-cert.pem
    # (use 127.0.0.1, not localhost; a relative sslrootcert is resolved from the project folder)
    # Empty means SQLite at db_path, exactly as before (the fallback).
    database_url: str = ""
    index_path: Path = PROJECT_ROOT / "data/db/faiss.index"

    # CORS configuration
    allowed_origins: list[str] = ["http://localhost:7860", "http://localhost:8501"]

    # Camera daemon path
    camera_script_path: Path = PROJECT_ROOT / "app" / "scripts" / "camera_stream.py"

    # Log memory limit
    recognition_log_max_len: int = 100

    # FaceTrack, TEMPORARY (liveness investigation): per-scan liveness scores, numbers only
    liveness_log_dir: Path = PROJECT_ROOT / "logs" / "liveness"

    # Auto-capture configurations
    auto_capture_images_per_session: int = 5
    auto_capture_cooldown: float = 30.0

    # Cleanup configurations
    cleanup_retention_days: int = 7
    cleanup_interval_hours: int = 24

    # FaceTrack secrets (loaded from .env, see ensure_env_secrets)
    fernet_key: str = ""          # encrypts face embeddings at rest (NFR3, DR7)
    session_secret: str = ""      # HS256 key that signs the admin login JWT (stage 2); 32+ characters
    admin_password: str = "facetrack-demo"  # seed admin password, local demo only
    bcrypt_rounds: int = 12                 # password hash cost (tests lower it for speed)

    # FaceTrack hybrid split (docs/HYBRID_DESIGN.md). "all" = the single-process app (default,
    # SQLite fallback, main test suite); "office" = kiosk, face engine and live attendance;
    # "cloud" = admin portal, long-term attendance, audit. Nothing biometric in the cloud.
    facetrack_role: str = "all"
    cloud_api_url: str = "https://cloud-api:8443"   # office -> cloud over link-net (TLS)
    office_public_url: str = ""    # cloud: where the admin's browser reaches office-api (photo upload)
    cloud_public_url: str = ""     # office: where /admin redirects to
    sync_service_token: str = ""   # shared secret on office -> cloud calls
    sync_ca_file: Path = PROJECT_ROOT / "certs/dev-cert.pem"   # trusted root for cloud-api's certificate
    sync_interval_seconds: float = 2.0    # outbox push and command pull period
    sync_worker_enabled: bool = True      # tests switch the background worker off
    sync_timeout_seconds: float = 5.0
    office_attendance_keep_days: int = 35  # office keeps only recent attendance; the cloud keeps all

    # FaceTrack attendance rule (FR5, DR12)
    required_work_hours: int = 9
    timezone: str = "Asia/Kuala_Lumpur"   # attendance dates and times are office-local
    scan_token_seconds: int = 60          # checkout token lifetime, single use

    # FaceTrack kiosk: smallest face accepted, shortest side in pixels at 640x480 (detector size)
    kiosk_min_face_px: float = 90.0

    # FaceTrack liveness window: each scan sends this many frames, taken this far apart,
    # and is judged live only if EVERY frame is live: the lowest score must reach
    # anti_spoofing_threshold. Retrying therefore cannot pick one lucky frame.
    # Demo-safe defaults (not tuned or validated):
    # 3 frames, no borderline band, threshold 0.6, senior's model input.
    liveness_window_frames: float = 3
    liveness_frame_interval_ms: float = 100
    # Borderline: a window whose lowest score is at or above the threshold but less than
    # this much above it is treated as NOT live, with "Try again or use the front desk".
    liveness_borderline_margin: float = 0.0   # 0 = no borderline band

    # FaceTrack kiosk lockout: after this many failed scans in a row at one entrance
    # (not identified or live face not detected), that kiosk refuses scans for this long.
    kiosk_lockout_failures: float = 3
    kiosk_lockout_seconds: float = 30

    # FaceTrack dashboard: a clock-in later than this (minutes after midnight, office time)
    # counts as late. 540 = 09:00. Adjustable through the settings API.
    late_after_minutes: float = 540.0

    # FaceTrack: the senior's anti-spoofing "photo-attack" heuristic (anti_spoofing.py),
    # previously hard-coded. All values are adjustable through the settings API.
    # Each rule adds a penalty to an attack score (capped at 1); a high attack score
    # then multiplies the model's live-face confidence down. *_enabled: 1 = on, 0 = off.
    # Model input: 1 = crop as in the model's reference code (scale below, reflected edges,
    # area resize); 0 = the senior's crop (scale 1.8, black edges). See anti_spoofing.py.
    spoof_crop_reference_enabled: float = 0
    spoof_crop_scale: float = 1.5               # reference crop side = max(box w, h) * this
    spoof_sharpness_enabled: float = 1          # blurry crop (printed photo, out-of-focus screen)
    spoof_low_sharpness: float = 45.0           # Laplacian variance below this is penalised
    spoof_sharpness_penalty: float = 0.45
    spoof_edge_enabled: float = 1               # too few or too many edges
    spoof_canny_low: float = 50.0
    spoof_canny_high: float = 150.0
    spoof_low_edge_density: float = 0.018
    spoof_low_edge_penalty: float = 0.35
    spoof_high_edge_density: float = 0.08
    spoof_high_edge_penalty: float = 0.25
    spoof_moire_enabled: float = 1              # periodic screen pattern in the frequency domain
    spoof_moire_center_fraction: float = 0.1    # low frequencies ignored (share of crop size)
    spoof_moire_high: float = 4.5               # peak-to-average ratio
    spoof_moire_high_penalty: float = 0.50
    spoof_moire_low: float = 3.0
    spoof_moire_low_penalty: float = 0.25
    spoof_saturation_enabled: float = 0         # OFF: varies with skin tone and lighting
    spoof_saturation_high: float = 130.0        # mean HSV saturation (0 to 255)
    spoof_saturation_high_penalty: float = 0.30
    spoof_saturation_low: float = 115.0
    spoof_saturation_low_penalty: float = 0.15
    spoof_skin_enabled: float = 0               # OFF: varies with skin tone and lighting
    spoof_skin_hue_max: float = 20.0            # skin pixels: hue 0 to this (OpenCV 0 to 179)
    spoof_skin_sat_min: float = 40.0
    spoof_skin_sat_max: float = 170.0
    spoof_skin_val_min: float = 40.0
    spoof_skin_val_max: float = 230.0
    spoof_skin_low: float = 0.45                # share of skin pixels below this is penalised
    spoof_skin_low_penalty: float = 0.40
    spoof_skin_mid: float = 0.60
    spoof_skin_mid_penalty: float = 0.20
    spoof_glare_enabled: float = 1              # white specular reflection on a screen
    spoof_glare_val_min: float = 240.0
    spoof_glare_sat_max: float = 30.0
    spoof_glare_high: float = 0.04
    spoof_glare_high_penalty: float = 0.35
    spoof_glare_low: float = 0.015
    spoof_glare_low_penalty: float = 0.15
    spoof_attack_strong: float = 0.85           # attack score at or above this...
    spoof_attack_strong_factor: float = 0.01    # ...multiplies live confidence by this
    spoof_attack_medium: float = 0.65
    spoof_attack_medium_factor: float = 0.15
    spoof_attack_weak: float = 0.40
    spoof_attack_weak_factor: float = 0.40

    @field_validator("facetrack_role")
    @classmethod
    def validate_role(cls, value: str) -> str:
        if value not in ("all", "office", "cloud"):
            raise ValueError("FACETRACK_ROLE must be all, office or cloud")
        return value

    @field_validator("similarity_threshold", "anti_spoofing_threshold", "auto_capture_threshold")
    @classmethod
    def validate_thresholds(cls, value: float, info: ValidationInfo) -> float:
        if not (0.0 <= value <= 1.0):
            raise ValueError(f"{info.field_name} must be between 0 and 1")
        return value

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),  # FaceTrack: absolute path so it works from any cwd
        env_file_encoding="utf-8",
        extra="ignore",
    )

settings = Settings()