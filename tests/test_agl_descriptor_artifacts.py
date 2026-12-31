"""Module artifacts stay self-contained when descriptors come from another module."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.program_host import RunResult
from tests._agl_helpers import agl_roots, eval_ok, repl_session_with_root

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


def _run(root: Path) -> RunResult:
    """Run ``main.agl`` as a fresh process would: with no in-memory compiler state."""
    clear_parsed_module_cache()
    clear_retained_artifacts()
    main = root / "main.agl"
    prepared = PipelineDriver.prepare_program(
        main.read_text(), entry_path=main, roots=agl_roots(root)
    )
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    return driver.run_prepared(prepared, select_default_program=True)


def test_a_module_cached_after_another_derived_its_descriptor_runs_from_the_cache_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``b`` reuses the descriptor ``a`` derived. Once ``a`` stops using it, ``b``'s cached
    artifact is the only provider, so it must carry the descriptor and the shapes of every
    nominal it reaches (``Point``, ``Inner``) itself; the extern reads them to build its
    contract."""
    sources = {"shapes": _SHAPES, "lib": _LIB, "a": _A, "b": _B, "main": _MAIN}
    for name, source in sources.items():
        (tmp_path / f"{name}.agl").write_text(source)
    (tmp_path / "lib.py").write_text(_COMPANION)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    assert _run(tmp_path).ok
    assert capsys.readouterr().out == "14\n"
    (tmp_path / "a.agl").write_text("def make-a() -> int = 5\n")
    (tmp_path / "main.agl").write_text(_MAIN_B_ONLY)
    second = _run(tmp_path)
    assert second.ok, second.diagnostics
    assert capsys.readouterr().out == "12\n"


_ERRORS = """\
exception LibErr extends Exception
  level: int
extern def fresh() -> LibErr
def report() -> unit =
  try
    raise LibErr(message = "bad", level = 1)
  catch LibErr as e =>
    print(e.level)
"""
_EXTENSION = """\
import errors::*
exception Bad extends LibErr
  f: int -> int
extern def freshbad() -> Bad
"""


def _write_error_modules(root: Path) -> None:
    """Write ``errors`` and ``extension``, whose externs publish their exceptions' shapes."""
    (root / "errors.agl").write_text(_ERRORS)
    (root / "errors.py").write_text("def fresh(): ...\n")
    (root / "extension.agl").write_text(_EXTENSION)
    (root / "extension.py").write_text("def freshbad(): ...\n")


def test_programs_sharing_a_cache_may_declare_different_exception_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A descendant in one program changes nothing another program caches of its base."""
    _write_error_modules(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    main = tmp_path / "main.agl"
    for imports in ("import errors\n", "import errors\nimport extension\n"):
        main.write_text(imports + "program def main() = errors::report()\n")
        result = _run(tmp_path)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == "1\n"


def test_a_session_may_extend_an_imported_exception_after_using_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_error_modules(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    clear_retained_artifacts()
    session = repl_session_with_root(tmp_path)
    assert session.open() == ()
    try:
        eval_ok(session, "import errors")
        eval_ok(session, "errors::report()")
        eval_ok(session, "import extension")
        eval_ok(session, "errors::report()")
    finally:
        session.close()
    assert capsys.readouterr().out == "1\n1\n"
