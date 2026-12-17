import io

import httpx
import pytest
from PIL import Image

from app.modules.images import fetcher
from app.modules.images.fetcher import BlockedURLError, FetchError, TooLargeError, fetch_image, host_allowed
from app.modules.images.models import QualityStatus
from app.modules.images.processing import (
    InvalidImageError,
    avif_supported,
    hamming,
    inspect,
    render_variant,
    supported_variants,
)
from app.modules.images.service import pick_variant
from app.modules.images.settings import DEFAULT_PROFILES, ImageSettings
from app.modules.images.storage.base import InvalidKeyError
from app.modules.images.storage.local_fs import LocalFSStorage
from tests.images_helpers import blurry_jpeg, encode, jpeg, noise_image

S = ImageSettings(
    webp_quality=85,
    cache_ttl_days=7,
    cache_max_gb=1,
    max_input_mb=5,
    max_dimension_px=4000,
    min_dimension_px=300,
    blur_threshold=25,
)


def test_sharp_image_approved_and_variants_never_upscale() -> None:
    info, img = inspect(jpeg(1000, 800), S)
    assert info.quality_status == QualityStatus.APPROVED
    assert (info.width, info.height, info.format) == (1000, 800, "JPEG")
    variants = supported_variants(info.width, info.height, S.profiles)
    assert list(variants) == ["thumbnail", "small", "medium", "large"]  # no detail/zoom (would upscale)
    assert variants["medium"] == {"width": 500, "height": 400}  # aspect ratio kept

    out = render_variant(img, "medium", 500, 85, info.has_alpha)
    decoded = Image.open(io.BytesIO(out.data))
    assert decoded.format == "WEBP" and decoded.size == (500, 400)
    assert not decoded.info.get("exif")


def test_low_resolution_is_marked_not_enlarged() -> None:
    info, img = inspect(jpeg(120, 100), S)
    assert info.quality_status == QualityStatus.LOW_RESOLUTION
    variants = supported_variants(120, 100, S.profiles)
    assert variants == {"thumbnail": {"width": 120, "height": 100}}
    assert render_variant(img, "thumbnail", 150, 85, False).width == 120


def test_blurry_detected() -> None:
    info, _ = inspect(blurry_jpeg(800, 800), S)
    assert info.quality_status == QualityStatus.BLURRY


def test_plain_image_not_flagged_blurry() -> None:
    assert inspect(encode(Image.new("RGB", (800, 800), "white"), "PNG"), S)[0].quality_status == (
        QualityStatus.APPROVED
    )


def test_extreme_aspect_ratio_invalid() -> None:
    assert inspect(jpeg(2000, 300), S)[0].quality_status == QualityStatus.INVALID


def test_transparency_preserved() -> None:
    rgba = noise_image(400, 400, mode="RGBA")
    rgba.putpixel((0, 0), (0, 0, 0, 0))
    info, img = inspect(encode(rgba, "PNG"), S)
    assert info.has_alpha
    out = render_variant(img, "small", 300, 85, True)
    assert Image.open(io.BytesIO(out.data)).mode == "RGBA"


def test_exif_orientation_applied() -> None:
    img = noise_image(600, 400)
    exif = img.getexif()
    exif[0x0112] = 6  # rotate 90 CW
    info, _ = inspect(encode(img, "JPEG", exif=exif.tobytes()), S)
    assert (info.width, info.height) == (400, 600)


@pytest.mark.parametrize(
    "data",
    [
        b"definitely not an image",
        jpeg(400, 400)[:500],  # truncated
        encode(noise_image(50, 50), "TIFF"),  # unsupported format
        jpeg(4100, 10),  # beyond max dimension: rejected from the header, before decoding
    ],
)
def test_invalid_inputs_rejected(data: bytes) -> None:
    with pytest.raises(InvalidImageError):
        inspect(data, S)


@pytest.mark.parametrize("fmt", ["GIF", "BMP", "AVIF"])
def test_other_vendor_formats_are_accepted(fmt: str) -> None:
    """Vendors send AVIF/GIF/BMP too: they are read like any photo and re-encoded as WebP/AVIF."""
    if fmt == "AVIF" and not avif_supported():
        pytest.skip("Pillow built without AVIF")
    img = noise_image(600, 600, seed=5, mode="RGB")
    if fmt == "GIF":
        img = img.convert("P")
    info, decoded = inspect(encode(img, fmt), S)
    assert info.format == fmt and (info.width, info.height) == (600, 600)
    assert render_variant(decoded, "small", 300, 80, False).data[:4] == b"RIFF"  # WebP out


def test_phone_jpeg_mpo_is_accepted() -> None:
    """iPhone/Android ".jpg" files are MPO (a JPEG with extra frames), not plain JPEG."""
    buf = io.BytesIO()
    noise_image(400, 400, seed=6).save(
        buf, format="MPO", save_all=True, append_images=[noise_image(400, 400, seed=7)]
    )
    info, _ = inspect(buf.getvalue(), S)
    assert info.format == "MPO" and info.width == 400


def test_input_size_limit() -> None:
    tiny_limit = S.model_copy(update={"max_input_mb": 1})
    with pytest.raises(InvalidImageError):
        inspect(b"\xff" * (2 * 1024 * 1024), tiny_limit)


def test_perceptual_hash_matches_resized_copy() -> None:
    a, _ = inspect(jpeg(800, 800, seed=3), S)
    b, _ = inspect(encode(Image.open(io.BytesIO(jpeg(800, 800, seed=3))).resize((600, 600)), "JPEG"), S)
    c, _ = inspect(jpeg(800, 800, seed=4), S)
    assert hamming(a.perceptual_hash, b.perceptual_hash) <= 4
    assert hamming(a.perceptual_hash, c.perceptual_hash) > 4


def test_pick_variant_falls_back_to_smaller() -> None:
    available = supported_variants(1000, 1000, DEFAULT_PROFILES)
    assert pick_variant("medium", available, DEFAULT_PROFILES) == "medium"
    assert pick_variant("zoom", available, DEFAULT_PROFILES) == "large"


async def test_storage_rejects_path_traversal(tmp_path: object) -> None:
    storage = LocalFSStorage(str(tmp_path))
    with pytest.raises(InvalidKeyError):
        await storage.put("../../etc/passwd", b"x")
    key = "a" * 64
    await storage.put(key, b"data")
    assert await storage.get(key) == b"data"


# Fetcher -------------------------------------------------------------------


def test_host_allowlist() -> None:
    assert host_allowed("cdn.provider.com", ["provider.com"])
    assert host_allowed("provider.com", ["provider.com"])
    assert not host_allowed("evilprovider.com", ["provider.com"])
    assert not host_allowed("provider.com.evil.io", ["provider.com"])


async def test_blocks_disallowed_urls() -> None:
    with pytest.raises(BlockedURLError):
        await fetcher.validate_url("http://provider.com/a.jpg", ["provider.com"])  # http
    with pytest.raises(BlockedURLError):
        await fetcher.validate_url("https://other.com/a.jpg", ["provider.com"])
    with pytest.raises(BlockedURLError):
        await fetcher.validate_url("https://localhost/a.jpg", ["localhost"])  # resolves to loopback
    with pytest.raises(BlockedURLError):
        await fetcher.validate_url("https://user:pw@provider.com/a.jpg", ["provider.com"])


@pytest.fixture
def no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ok(host: str, port: int) -> None:
        return None

    monkeypatch.setattr(fetcher, "_check_public_ip", _ok)


async def test_fetch_size_limit_and_redirect_checks(no_dns: None) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/big.jpg":
            return httpx.Response(200, content=b"x" * 5000, headers={"content-type": "image/jpeg"})
        if req.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "https://internal.evil/x.jpg"})
        if req.url.path == "/same.jpg":
            return httpx.Response(304)
        return httpx.Response(404)

    t = httpx.MockTransport(handler)
    kw = {"allowed_domains": ["cdn.test"], "transport": t}
    with pytest.raises(TooLargeError):
        await fetch_image("https://cdn.test/big.jpg", max_bytes=1000, **kw)  # type: ignore[arg-type]
    with pytest.raises(BlockedURLError):
        await fetch_image("https://cdn.test/redirect", max_bytes=1000, **kw)  # type: ignore[arg-type]
    with pytest.raises(FetchError):
        await fetch_image("https://cdn.test/missing.jpg", max_bytes=1000, **kw)  # type: ignore[arg-type]
    res = await fetch_image("https://cdn.test/same.jpg", max_bytes=1000, etag='"v1"', **kw)  # type: ignore[arg-type]
    assert res.not_modified


def test_enhance_2x_doubles_size_and_keeps_transparency() -> None:
    """The real EDSR model on a tiny image (skipped where the model file isn't downloaded)."""
    from app.modules.images import enhance

    if not enhance.available():
        pytest.skip("models/EDSR_x2.pb not downloaded (scripts/download_models.sh)")
    out = enhance.enhance_2x(noise_image(48, 40, seed=9))
    assert out is not None and out.size == (96, 80) and out.mode == "RGB"
    rgba = noise_image(48, 40, seed=9).convert("RGBA")
    rgba.putalpha(Image.new("L", rgba.size, 128))
    out = enhance.enhance_2x(rgba)
    assert out is not None and out.mode == "RGBA" and out.getchannel("A").getextrema() == (128, 128)


def test_enhance_only_when_it_can_reach_the_floor() -> None:
    from app.modules.images import enhance

    assert enhance.can_reach(250, 200, 300)  # 500 >= 300
    assert enhance.can_reach(150, 100, 300)  # exactly 300
    assert not enhance.can_reach(120, 100, 300)  # 240: still too small, don't bother
    assert not enhance.can_reach(500, 500, 300)  # too big a source (slow, and not low-res anyway)
    assert not enhance.can_reach(350, 300, 300)  # over the memory-safe source size
