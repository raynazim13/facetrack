# app/core/logger.py
import logging
from pathlib import Path
from datetime import datetime
import os

# =========================
# Custom File Handler
# =========================
class DailySizeRotatingHandler(logging.Handler):
    """
    Creates log files per day and splits when size exceeds limit.
    Example:
        20260409.log
        20260409_1.log
        20260409_2.log
    """

    def __init__(self, log_dir: Path, max_bytes: int = 5 * 1024 * 1024, level=logging.NOTSET):
        super().__init__(level)
        self.log_dir = log_dir
        self.max_bytes = max_bytes
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self.current_date = None
        self.file_handler = None

    def _get_log_file(self, date_str: str) -> Path:
        base_file = self.log_dir / f"{date_str}.log"

        if not base_file.exists() or os.path.getsize(base_file) < self.max_bytes:
            return base_file

        i = 1
        while True:
            new_file = self.log_dir / f"{date_str}_{i}.log"
            if not new_file.exists() or os.path.getsize(new_file) < self.max_bytes:
                return new_file
            i += 1

    def _should_rollover(self):
        if not self.file_handler:
            return False
        try:
            return os.path.getsize(self.file_handler.baseFilename) >= self.max_bytes
        except Exception:
            return False

    def emit(self, record):
        today = datetime.now().strftime("%Y%m%d")

        if self.current_date != today or self._should_rollover():
            if self.file_handler:
                self.file_handler.close()

            log_file = self._get_log_file(today)
            self.file_handler = logging.FileHandler(log_file, encoding="utf-8")
            self.file_handler.setFormatter(self.formatter)
            self.current_date = today

        if self.file_handler:
            self.file_handler.emit(record)

    def close(self):
        if self.file_handler:
            self.file_handler.close()
        super().close()


# =========================
# Setup Logging
# =========================
def setup_logger(log_base_path: str = "logs", max_file_size_mb: int = 5):
    """
    Initialize logging system for the whole project.
    """

    log_base = Path(log_base_path)
    errors_dir = log_base / "errors"
    system_dir = log_base / "system"

    errors_dir.mkdir(parents=True, exist_ok=True)
    system_dir.mkdir(parents=True, exist_ok=True)

    max_bytes = max_file_size_mb * 1024 * 1024

    # Clear existing handlers
    root_logger = logging.getLogger()
    root_logger.handlers.clear()

    # =========================
    # Formatters
    # =========================
    detailed_formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(funcName)s:%(lineno)d | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    console_formatter = logging.Formatter(
        "%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%H:%M:%S"
    )

    # =========================
    # Handlers
    # =========================

    # System logs (INFO and above)
    system_handler = DailySizeRotatingHandler(system_dir, max_bytes=max_bytes)
    system_handler.setLevel(logging.INFO)
    system_handler.setFormatter(detailed_formatter)

    # Error logs (ERROR only)
    error_handler = DailySizeRotatingHandler(errors_dir, max_bytes=max_bytes)
    error_handler.setLevel(logging.ERROR)
    error_handler.setFormatter(detailed_formatter)

    # Console logs
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(console_formatter)

    # =========================
    # Root Logger Config
    # =========================
    root_logger.setLevel(logging.DEBUG)  # allow all logs
    root_logger.addHandler(system_handler)
    root_logger.addHandler(error_handler)
    root_logger.addHandler(console_handler)

    # Startup log
    logging.info("=" * 60)
    logging.info("Logging initialized")
    logging.info(f"Log path: {log_base.resolve()}")
    logging.info(f"Max file size: {max_file_size_mb}MB")
    logging.info("=" * 60)

    return root_logger


# =========================
# Helper to get logger
# =========================
def get_logger(name: str):
    return logging.getLogger(name)