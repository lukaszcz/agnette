"""Identity of the code that computes cached results.

The compiler's artifact cache and the help page cache reuse a result only under the code that
computed it. ``agm`` reads the latter before anything else, so this module imports neither
``pathlib``, ``typing`` nor ``hashlib``.
"""

from __future__ import annotations

import os
import sys
from _blake2 import blake2b
from importlib.machinery import PathFinder

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

_fingerprints: dict[tuple[str, ...], bytes] = {}


def fingerprint(files: Iterable[str]) -> bytes:
    """Digest *files* by path, size and modification time, as CPython validates bytecode.

    Reading them all would cost every run more than most reuse saves.
    """
    digest = blake2b(digest_size=32)
    for path in files:
        stat = os.stat(path)
        digest.update(f"{path}\0{stat.st_size}\0{stat.st_mtime_ns}\0".encode())
    return digest.digest()


def code_fingerprint(dependencies: tuple[str, ...]) -> bytes:
    """Identify Python, Agnette's code and grammar, and the installed packages *dependencies*.

    Computed once per process for each *dependencies*.
    """
    known = _fingerprints.get(dependencies)
    if known is None:
        root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        files = [*_sources(root), *map(_package_marker, dependencies)]
        known = blake2b(sys.version.encode() + fingerprint(files), digest_size=32).digest()
        _fingerprints[dependencies] = known
    return known


def _sources(root: str) -> Iterator[str]:
    for directory, subdirectories, names in os.walk(root):
        subdirectories[:] = sorted(name for name in subdirectories if name != "__pycache__")
        for name in sorted(names):
            if name.endswith((".py", ".lark")):
                yield os.path.join(directory, name)


def _package_marker(name: str) -> str:
    """The ``__init__.py`` of the package *name*, installed with Agnette."""
    spec = PathFinder.find_spec(name)
    assert spec is not None and spec.origin is not None
    return spec.origin
