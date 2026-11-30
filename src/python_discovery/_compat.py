"""Platform compatibility utilities for Python discovery."""

from __future__ import annotations

__lazy_modules__ = [
    "pathlib",
    "tempfile",
    "typing",
]

import functools
import logging
import pathlib
import tempfile
from typing import Final

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


def fs_path_id(path: str) -> str:
    return path.casefold() if not fs_is_case_sensitive() else path


@functools.lru_cache(maxsize=1)
def fs_is_case_sensitive() -> bool:
    # Probe in a private directory: the shared temp dir may hold another user's lower-cased twin of the name.
    with tempfile.TemporaryDirectory() as folder:
        probe = pathlib.Path(folder, "TmP")
        probe.touch()
        result = not probe.with_name(probe.name.lower()).exists()
    _LOGGER.debug("filesystem is %scase-sensitive", "" if result else "not ")
    return result


__all__ = [
    "fs_is_case_sensitive",
    "fs_path_id",
]
