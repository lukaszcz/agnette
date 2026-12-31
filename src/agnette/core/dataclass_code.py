"""Compiled dataclass methods, cached across processes.

Defining a dataclass compiles the source of its generated methods (``__init__``,
``__repr__``, ``__eq__``, …) afresh in every process: for Agnette's hundreds of
classes, about a third of an ``agm`` start. :func:`install_code_cache` serves that
code from a marshal file instead, keyed by the exact source, so a known class
compiles nothing; a new one compiles as before and joins the file at exit.

``dataclasses`` runs that source through ``exec``, a name the cache shadows in the
module's globals; a Python whose ``dataclasses`` stops doing so bypasses the cache.
The file is per interpreter version, as bytecode is.
"""

from __future__ import annotations

import atexit
import builtins
import dataclasses
import marshal
import os
import sys
from contextlib import suppress
from pathlib import Path
from types import CodeType

from agnette.core.cache import agm_cache_dir

#: Saving trims the file to the entries in use once it holds more than this many.
MAX_ENTRIES = 4096


def default_code_cache_path() -> Path:
    """This interpreter's cache file."""
    tag = f"{sys.implementation.cache_tag}-{sys.hexversion:x}"
    return agm_cache_dir() / f"dataclass-code-{tag}.marshal"


class CodeCache:
    """Code compiled from source, keyed by that source, backed by the file at *path*."""

    def __init__(self, path: Path) -> None:
        self.path = path
        # Decoded only for the classes a run defines: the file holds many more.
        self._codes = _load(path)
        self._used: set[str] = set()
        self._added = False

    def exec(self, source: str, globals: dict[str, object], locals: dict[str, object], /) -> None:
        """``exec`` *source*, compiling it only if no earlier process did."""
        code = _decode(self._codes.get(source))
        if code is None:
            # No inherited ``__future__`` flags: ``exec`` would compile with none.
            code = compile(source, "<string>", "exec", dont_inherit=True)
            self._codes[source] = marshal.dumps(code)
            self._added = True
        self._used.add(source)
        builtins.exec(code, globals, locals)

    def save(self) -> None:
        """Publish the entries atomically, if any were added; unavailable storage is harmless."""
        if not self._added:
            return
        codes = self._codes
        if len(codes) > MAX_ENTRIES:
            codes = {source: code for source, code in codes.items() if source in self._used}
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(marshal.dumps(codes))
            temporary.replace(self.path)
        except OSError:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def _decode(data: bytes | None) -> CodeType | None:
    """The code marshalled as *data*; ``None`` if there is none or it is damaged."""
    if data is None:
        return None
    try:
        code: object = marshal.loads(data)
    except (EOFError, ValueError, TypeError):
        return None
    return code if isinstance(code, CodeType) else None


def _load(path: Path) -> dict[str, bytes]:
    """The marshalled code by source saved at *path*; none when it is missing or unreadable."""
    try:
        loaded: object = marshal.loads(path.read_bytes())
    except (OSError, EOFError, ValueError, TypeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {
        source: code
        for source, code in loaded.items()
        if isinstance(source, str) and isinstance(code, bytes)
    }


def install_code_cache(path: Path | None = None) -> CodeCache:
    """Serve every later dataclass definition from the cache at *path*, saved at exit.

    *path* defaults to :func:`default_code_cache_path`.
    """
    cache = CodeCache(default_code_cache_path() if path is None else path)
    setattr(dataclasses, "exec", cache.exec)
    atexit.register(cache.save)
    return cache
