#!/usr/bin/env bash
# Downloads the AI upscaler model used for low-resolution product photos (images/enhance.py).
# Same file and checksum as docker/Dockerfile. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")/.."
URL="https://github.com/Saafke/EDSR_Tensorflow/raw/master/models/EDSR_x2.pb"
SHA="585623221baa070279a0d1e7e113a4c3faba0f318ca7fdd9a65d9afc0763d9b4"
DEST="models/EDSR_x2.pb"
mkdir -p models
if [ -f "$DEST" ] && echo "$SHA  $DEST" | shasum -a 256 -c - >/dev/null 2>&1; then
  echo "$DEST already present and verified"; exit 0
fi
curl -fsSL -o "$DEST.tmp" "$URL"
echo "$SHA  $DEST.tmp" | shasum -a 256 -c - >/dev/null || { rm -f "$DEST.tmp"; echo "checksum mismatch" >&2; exit 1; }
mv "$DEST.tmp" "$DEST"
echo "downloaded $DEST"
