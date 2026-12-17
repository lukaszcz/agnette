"""AgM's disposable cache directory."""

from __future__ import annotations

import os
from pathlib import Path


def agm_cache_dir() -> Path:
    """``$XDG_CACHE_HOME/agm``, with ``~/.cache`` standing in for an unset or empty variable."""
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".cache") / "agm"
