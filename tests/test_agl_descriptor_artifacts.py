"""Module artifacts stay self-contained when descriptors come from another module."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_SHAPES = "record Inner\n  y: int\nrecord Point\n  x: int\n  inner: Inner\n"
_LIB = "extern def capture[T]{Decodable[T]}(question: text) -> T\n"
_COMPANION = """\
def capture(contract, question):
    if contract.kind == "int":
        return 7
    fields = {f.name: capture(f.contract, question) for f in contract.fields.values()}
    return contract.nominal(**fields)
"""
_A = 'import shapes\nimport lib\ndef make-a() -> shapes::Point = lib::capture("a")\n'
_B = 'import shapes\nimport lib\ndef make-b() -> shapes::Point = lib::capture("b")\n'
_MAIN = "import a\nimport b\nprogram def main() =\n  print(a::make-a().x + b::make-b().inner.y)\n"
_MAIN_B_ONLY = _MAIN.replace("a::make-a().x", "a::make-a()")


def _run(root: Path, cache: Path) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "agnette.agm.cli", "exec", "main.agl"],
        cwd=root,
        env={**os.environ, "XDG_CACHE_HOME": str(cache)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_a_module_cached_after_another_derived_its_descriptor_runs_from_the_cache_alone(
    tmp_path: Path,
) -> None:
    """``b`` reuses the descriptor ``a`` derived. Once ``a`` stops using it, ``b``'s cached
    artifact is the only provider, so it must carry the descriptor and the shapes of every
    nominal it reaches (``Point``, ``Inner``) itself; the extern reads them to build its
    contract."""
    sources = {"shapes": _SHAPES, "lib": _LIB, "a": _A, "b": _B, "main": _MAIN}
    for name, source in sources.items():
        (tmp_path / f"{name}.agl").write_text(source)
    (tmp_path / "lib.py").write_text(_COMPANION)
    cache = tmp_path / "cache"
    assert _run(tmp_path, cache) == "14\n"
    (tmp_path / "a.agl").write_text("def make-a() -> int = 5\n")
    (tmp_path / "main.agl").write_text(_MAIN_B_ONLY)
    assert _run(tmp_path, cache) == "12\n"
