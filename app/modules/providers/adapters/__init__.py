"""Importing this package registers every adapter."""

from app.modules.providers.adapters.mock import adapter as _mock  # noqa: F401
from app.modules.providers.adapters.orio import adapter as _orio  # noqa: F401
