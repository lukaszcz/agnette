"""Library files shared by the qualifier checks of a worker.

It imports little, so that every worker can set its directory up cheaply.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path

#: The directory the libraries are written in, which the test session sets.
directory: Path | None = None
_roots: dict[tuple[tuple[str, str], ...], Path] = {}


def module_root(tmp_path: Path, modules: Mapping[str, str]) -> Path:
    """The directory holding *modules* but ``entry``, in *tmp_path* outside a test session.

    Checks share immutable library files, never session state.
    """
    sources = tuple(sorted((name, source) for name, source in modules.items() if name != "entry"))
    if directory is not None and sources in _roots:
        return _roots[sources]
    root = (
        tmp_path / "modules"
        if directory is None
        else directory / hashlib.sha256(repr(sources).encode()).hexdigest()
    )
    root.mkdir(parents=True, exist_ok=True)
    for name, source in sources:
        path = root / f"{name}.agl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    if directory is not None:
        _roots[sources] = root
    return root
