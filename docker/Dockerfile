# syntax=docker/dockerfile:1
FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.9.0 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN uv sync --frozen --no-dev

FROM python:3.12-slim
RUN useradd --system --uid 1001 --create-home app && mkdir -p /data/image-cache /data/review-images /data/banner-images \
    && chown app /data/image-cache /data/review-images /data/banner-images
WORKDIR /app
COPY --from=builder --chown=app /app /app
# AI upscaler for low-resolution photos (images/enhance.py): ~38 MB, pinned by checksum so a changed
# file upstream fails the build instead of shipping. Without it the feature is simply off.
ADD --chown=app --checksum=sha256:585623221baa070279a0d1e7e113a4c3faba0f318ca7fdd9a65d9afc0763d9b4 \
    https://github.com/Saafke/EDSR_Tensorflow/raw/master/models/EDSR_x2.pb /app/models/EDSR_x2.pb
# Gunicorn reads WEB_CONCURRENCY: workers ~= CPU cores of the VPS (each is one Python process).
ENV WEB_CONCURRENCY=4
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 IMAGE_CACHE_DIR=/data/image-cache \
    REVIEW_IMAGES_DIR=/data/review-images BANNER_IMAGES_DIR=/data/banner-images
USER app
EXPOSE 8000
# --forwarded-allow-ips: the API is only reachable through nginx on the internal Docker network,
# so X-Forwarded-For is trusted -> real client IPs for rate limits and audit logs.
CMD ["gunicorn", "app.main:app", "-k", "uvicorn.workers.UvicornWorker", "-b", "0.0.0.0:8000", \
     "--forwarded-allow-ips", "*", "--access-logfile", "-"]
