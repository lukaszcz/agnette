"""AgM's disposable cache directory."""

from __future__ import annotations

import os

TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path


def agm_cache_path() -> str:
    """``$XDG_CACHE_HOME/agm``, with ``~/.cache`` standing in for an unset or empty variable."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "agm")


def agm_cache_dir() -> Path:
    """:func:`agm_cache_path` as a ``Path``."""
    from pathlib import Path

    return Path(agm_cache_path())
