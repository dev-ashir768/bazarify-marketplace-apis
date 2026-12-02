"""Synthetic test images (no network, no fixtures on disk)."""

import io
import random

from PIL import Image, ImageDraw, ImageFilter


def noise_image(w: int, h: int, seed: int = 1, mode: str = "RGB") -> Image.Image:
    rnd = random.Random(seed)
    img = Image.new(mode, (w, h))
    px = [tuple(rnd.randrange(256) for _ in mode) for _ in range(w * h)] if w * h <= 250_000 else None
    if px is not None:
        img.putdata(px)
        return img
    # Large: tile a small noise patch (fast) -> still sharp.
    patch = noise_image(200, 200, seed, mode)
    for x in range(0, w, 200):
        for y in range(0, h, 200):
            img.paste(patch, (x, y))
    return img


def encode(img: Image.Image, fmt: str = "JPEG", **kw: object) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kw)
    return buf.getvalue()


def jpeg(w: int, h: int, seed: int = 1) -> bytes:
    return encode(noise_image(w, h, seed), "JPEG", quality=90)


def photo_like(w: int, h: int, blur: float = 0) -> Image.Image:
    """Shapes + outlines on a light background: behaves like a product photo for blur metrics."""
    img = Image.new("RGB", (w, h), (240, 240, 240))
    d = ImageDraw.Draw(img)
    for i in range(12):
        x, y = int(w * (0.05 + i * 0.06)), int(h * (0.12 + i * 0.04))
        d.rectangle(
            (x, y, x + w // 5, y + h // 4), fill=(20 * i % 255, 90, 200 - i * 10), outline=(0, 0, 0), width=3
        )
        d.ellipse((w // 3, h // 3 + i * 10, w * 2 // 3, h * 2 // 3), outline=(10, 10, 10), width=2)
    return img.filter(ImageFilter.GaussianBlur(blur)) if blur else img


def blurry_jpeg(w: int, h: int) -> bytes:
    return encode(photo_like(w, h, blur=4), "JPEG", quality=90)
