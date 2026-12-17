"""Pure image processing with Pillow (SRS 8.2-8.4). No I/O, no DB: bytes in, results out.

All size/dimension limits are checked from the image *header* before any pixel data is
decoded, which protects against decompression bombs.
"""

import hashlib
import io
from dataclasses import dataclass, field

from PIL import Image, ImageFilter, ImageOps, ImageStat, UnidentifiedImageError

from app.modules.images.models import QualityStatus
from app.modules.images.settings import ImageSettings

# MPO is what phones save as ".jpg" (a JPEG plus extra frames); GIF/BMP are decoded to one frame.
SUPPORTED_FORMATS = {"JPEG", "MPO", "PNG", "WEBP", "GIF", "BMP", "AVIF"}
MAX_ASPECT_RATIO = 5.0  # longer side / shorter side; beyond this it's a banner, not a product photo


class InvalidImageError(Exception):
    """Corrupt, unsupported or out-of-limits image (-> quality_status = invalid)."""


@dataclass(slots=True)
class Inspection:
    width: int
    height: int
    format: str
    file_size: int
    content_hash: str
    perceptual_hash: str
    sharpness: float
    has_alpha: bool
    quality_status: QualityStatus
    quality_notes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class RenderedVariant:
    name: str
    width: int
    height: int
    data: bytes
    fmt: str = "webp"


def _open_checked(data: bytes, s: ImageSettings) -> Image.Image:
    if len(data) > s.max_input_bytes:
        raise InvalidImageError(f"file is {len(data)} bytes (limit {s.max_input_bytes})")
    Image.MAX_IMAGE_PIXELS = s.max_dimension_px * s.max_dimension_px  # bomb guard
    try:
        img = Image.open(io.BytesIO(data))  # lazy: reads header only
    except (UnidentifiedImageError, OSError) as exc:
        raise InvalidImageError("not a readable image") from exc
    except Image.DecompressionBombError as exc:
        raise InvalidImageError("image exceeds pixel limit") from exc
    if img.format not in SUPPORTED_FORMATS:
        raise InvalidImageError(f"unsupported format {img.format}")
    w, h = img.size
    if w < 1 or h < 1 or max(w, h) > s.max_dimension_px:
        raise InvalidImageError(f"dimensions {w}x{h} exceed limit {s.max_dimension_px}px")
    return img


def _load(data: bytes, s: ImageSettings, target_box: int | None = None) -> Image.Image:
    """Fully decode (after header checks), verifying integrity and applying EXIF orientation."""
    _open_checked(data, s).verify()  # integrity check consumes the object
    img = _open_checked(data, s)
    if target_box and img.format in ("JPEG", "MPO"):
        img.draft("RGB", (target_box, target_box))  # fast DCT downscale for huge JPEGs
    try:
        img.load()
        img = ImageOps.exif_transpose(img) or img
    except (OSError, Image.DecompressionBombError, SyntaxError) as exc:
        raise InvalidImageError(f"corrupted image: {exc}") from exc
    return img


def _has_alpha(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        lowest = img.convert("RGBA").getchannel("A").getextrema()[0]
        return isinstance(lowest, int | float) and lowest < 255  # some pixel actually transparent
    return False


def _dhash(img: Image.Image) -> str:
    small = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = small.tobytes()  # mode L: one byte per pixel
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return f"{bits:016x}"


def hamming(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


_LAPLACIAN = ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128)
MIN_CONTRAST_STDDEV = 8.0  # flatter than this: nothing to judge sharpness on


def _sharpness(img: Image.Image) -> tuple[float, float]:
    """(Laplacian variance, grayscale stddev) on a normalized-size grayscale copy.

    Offset 128 keeps negative responses; the 2px border is cropped to drop edge artifacts.
    Calibrated: sharp product photos score ~150-600, visibly blurred ones < 10.
    """
    gray = img.convert("L")
    gray.thumbnail((512, 512), Image.Resampling.LANCZOS)
    edges = gray.filter(_LAPLACIAN)
    w, h = edges.size
    if w > 4 and h > 4:
        edges = edges.crop((2, 2, w - 2, h - 2))
    return float(ImageStat.Stat(edges).var[0]), float(ImageStat.Stat(gray).stddev[0])


def inspect(data: bytes, s: ImageSettings) -> tuple[Inspection, Image.Image]:
    """Validate + measure. Returns the decoded, orientation-corrected image for reuse."""
    img = _load(data, s)
    fmt = _open_checked(data, s).format or "UNKNOWN"
    w, h = img.size
    notes: list[str] = []
    status = QualityStatus.APPROVED
    sharp, contrast = _sharpness(img)
    if max(w, h) / min(w, h) > MAX_ASPECT_RATIO:
        status = QualityStatus.INVALID
        notes.append(f"aspect ratio {w}x{h} exceeds {MAX_ASPECT_RATIO}:1")
    elif max(w, h) < s.min_dimension_px:
        status = QualityStatus.LOW_RESOLUTION
        notes.append(f"{w}x{h} below {s.min_dimension_px}px")
    elif contrast >= MIN_CONTRAST_STDDEV and sharp < s.blur_threshold:
        status = QualityStatus.BLURRY
        notes.append(f"sharpness {sharp:.1f} below {s.blur_threshold}")
    return (
        Inspection(
            width=w,
            height=h,
            format=fmt,
            file_size=len(data),
            content_hash=hashlib.sha256(data).hexdigest(),
            perceptual_hash=_dhash(img),
            sharpness=round(sharp, 2),
            has_alpha=_has_alpha(img),
            quality_status=status,
            quality_notes=notes,
        ),
        img,
    )


def supported_variants(width: int, height: int, profiles: dict[str, int]) -> dict[str, dict[str, int]]:
    """Variants the original can produce *without upscaling*.

    A profile is supported when the original is at least that large. The smallest profile is
    always supported (rendered at original size if the source is tiny) so every image has one.
    """
    longest = max(width, height)
    out: dict[str, dict[str, int]] = {}
    for i, (name, box) in enumerate(sorted(profiles.items(), key=lambda kv: kv[1])):
        if longest >= box or i == 0:
            scale = min(1.0, box / longest)
            out[name] = {"width": max(1, round(width * scale)), "height": max(1, round(height * scale))}
    return out


OUTPUT_FORMATS = ("webp", "avif")
MEDIA_TYPES = {"webp": "image/webp", "avif": "image/avif"}


def render_variant(
    img: Image.Image, name: str, box: int, quality: int, has_alpha: bool, fmt: str = "webp"
) -> RenderedVariant:
    """Resize to fit `box` (aspect preserved, never upscaled) and encode without metadata.

    AVIF is ~20-30% smaller than WebP at the same visual quality but slower to encode, so it is
    only produced on demand for browsers that ask for it (see media endpoint).
    """
    out = img.convert("RGBA" if has_alpha else "RGB")
    out.thumbnail((box, box), Image.Resampling.LANCZOS)  # thumbnail() never enlarges
    buf = io.BytesIO()
    if fmt == "avif":
        out.save(buf, format="AVIF", quality=quality, speed=6)  # speed 6: good size/CPU trade-off
    else:
        out.save(buf, format="WEBP", quality=quality, method=4)  # no exif/icc passed -> stripped
    return RenderedVariant(name=name, width=out.width, height=out.height, data=buf.getvalue(), fmt=fmt)


def avif_supported() -> bool:
    from PIL import features

    return bool(features.check("avif"))
