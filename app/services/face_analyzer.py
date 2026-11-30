# app/services/face_analyzer.py
# detection, alignment, embedding extraction using InsightFace
# image -> detect faces -> return face objects

import numpy as np  # images are handled as numpy arrays
from insightface.app import FaceAnalysis

from app.core.logger import get_logger
from app.core.config import settings

logger = get_logger(__name__)


class FaceAnalyzer:
    def __init__(self, model_dir: str, model_name: str):
        # NOTE: InsightFace resolves models at {root}/models/{name}/.
        # model_dir is set to "models" in config.py, so the effective
        # path becomes models/models/buffalo_l/ — which matches the
        # directory structure in this project (models/models/buffalo_l/).
        # Do NOT change model_dir to "models/models" to "fix" this;
        # it would break the path resolution.
        self.app = FaceAnalysis(
            name=model_name,
            root=model_dir,  # str required — Path causes silent failures in some InsightFace versions
            allowed_modules=["detection", "recognition"],
        )
        self.app.prepare(ctx_id=-1)  # -1 = CPU | 0 = primary GPU | 1 = secondary GPU
        logger.info(
            f"[FaceAnalyzer] Model loaded · "
            f"name={model_name} · "
            f"root={model_dir}"
        )


faceAnalyzer = FaceAnalyzer(
    model_dir=str(settings.model_dir),   # explicit str() — InsightFace expects str, not Path
    model_name=settings.analysis_model,
)