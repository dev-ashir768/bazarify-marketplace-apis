"""Storage abstraction for optimized image files (SRS 8.8).

The catalog and image pipeline only talk to `ImageStorage`. The VPS filesystem is the first
implementation; SeaweedFS / MinIO / R2 / S3 can be added as new implementations.

Keys are opaque lowercase hex strings (sha256), validated by every implementation, so callers
can never address arbitrary paths.
"""

import re
from abc import ABC, abstractmethod
from pathlib import Path

KEY_RE = re.compile(r"^[0-9a-f]{64}$")


class InvalidKeyError(ValueError):
    pass


def check_key(key: str) -> str:
    if not KEY_RE.fullmatch(key):
        raise InvalidKeyError("invalid storage key")
    return key


class ImageStorage(ABC):
    @abstractmethod
    async def put(self, key: str, data: bytes) -> None: ...

    @abstractmethod
    async def exists(self, key: str) -> bool: ...

    @abstractmethod
    async def delete(self, key: str) -> None: ...

    @abstractmethod
    def local_path(self, key: str) -> Path | None:
        """Filesystem path for efficient serving, or None for remote backends."""

    @abstractmethod
    async def get(self, key: str) -> bytes | None: ...

    @abstractmethod
    async def clear(self) -> None:
        """Remove every stored object."""
