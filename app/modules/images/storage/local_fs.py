"""Optimized-image cache on the VPS filesystem (persistent Docker volume in production)."""

import asyncio
import os
import shutil
import tempfile
from functools import lru_cache
from pathlib import Path

from app.core.config import get_settings
from app.modules.images.storage.base import ImageStorage, check_key


class LocalFSStorage(ImageStorage):
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        check_key(key)
        # Fan out into subdirectories to keep directory sizes small: ab/cd/<key>.webp
        return self.root / key[:2] / key[2:4] / f"{key}.webp"

    def local_path(self, key: str) -> Path | None:
        return self._path(key)

    async def put(self, key: str, data: bytes) -> None:
        await asyncio.to_thread(self._put_sync, self._path(key), data)

    @staticmethod
    def _put_sync(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic: readers never see a half-written file.
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._path(key).is_file)

    async def get(self, key: str) -> bytes | None:
        path = self._path(key)
        try:
            return await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError:
            return None

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._path(key).unlink, True)

    async def clear(self) -> None:
        def _clear() -> None:
            for child in self.root.iterdir():
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()

        await asyncio.to_thread(_clear)


@lru_cache
def get_storage() -> ImageStorage:
    return LocalFSStorage(get_settings().image_cache_dir)
