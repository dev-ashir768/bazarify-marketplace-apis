"""2x AI upscaling for low-resolution product photos (EDSR through OpenCV's dnn_superres, CPU only).

Only a last resort: a bigger copy from the vendor is always better than a guess, so the pipeline
tries that first (see upgrade.py). The network sharpens edges and fills in plausible texture, so a
250 px photo becomes a clean 500 px one; it cannot bring back detail that was never captured (small
print on packaging stays unreadable).

The model file (`EDSR_x2.pb`, ~38 MB) is not in git: the Dockerfile downloads it with a pinned
checksum, and `scripts/download_models.sh` does the same locally. When it is missing the feature is
simply off and images stay "low resolution" as before.
"""

import threading
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)

SCALE = 2
MAX_SOURCE_PX = 300  # longest side we accept: time AND memory grow with area (250 px ~ 10 s and ~1.5 GB)
THREADS = 2  # leave the rest of the CPU to the API and other workers

_lock = threading.Lock()  # the OpenCV network is not thread-safe
_model: Any = None


def model_path() -> Path:
    return Path(get_settings().image_enhance_model_path)


def available() -> bool:
    s = get_settings()
    return bool(s.image_enhance_enabled) and model_path().is_file()


def _load() -> Any:
    global _model
    if _model is not None:
        return _model
    import cv2

    cv2.setNumThreads(THREADS)
    sr = cv2.dnn_superres.DnnSuperResImpl_create()  # type: ignore[attr-defined]  # contrib module
    sr.readModel(str(model_path()))
    sr.setModel("edsr", SCALE)
    _model = sr
    return sr


def can_reach(width: int, height: int, target_px: int) -> bool:
    """Would a 2x upscale of this size be worth it (it ends up at `target_px`) and affordable?"""
    longest = max(width, height)
    return longest <= MAX_SOURCE_PX and longest * SCALE >= target_px


def enhance_2x(img: Image.Image) -> Image.Image | None:
    """The image at twice the size, or None if the model is missing or fails (caller keeps the original)."""
    if not available():
        return None
    try:
        alpha = img.getchannel("A") if img.mode in ("RGBA", "LA") or "transparency" in img.info else None
        bgr = np.ascontiguousarray(np.asarray(img.convert("RGB"))[:, :, ::-1])
        with _lock:
            out = _load().upsample(bgr)
        result = Image.fromarray(np.ascontiguousarray(out[:, :, ::-1]), "RGB")
        if alpha is not None:  # transparency is smooth: a plain resize is right for it
            result = result.convert("RGBA")
            result.putalpha(alpha.resize(result.size, Image.Resampling.LANCZOS))
        return result
    except Exception:
        log.exception("image_enhance_failed")
        return None
