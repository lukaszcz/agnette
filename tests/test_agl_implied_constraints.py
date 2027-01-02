"""Hidden ``Show`` and ``Complete`` evidence of generic functions, across compilations."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import artifact_cache
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.semantics.values import ArrayValue, TextValue
from tests._agl_helpers import agl_roots, run_inline_code
from tests.test_agl_repl_session import open_session


def _output(tmp_path: Path, source: str, capsys: pytest.CaptureFixture[str]) -> str:
    """What *source* prints, run with the modules in *tmp_path*."""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source, roots=agl_roots(tmp_path))
    assert result.ok, result.diagnostics
    return capsys.readouterr().out


def test_needs_of_a_cached_module_reach_a_new_importer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "lib.agl").write_text(
        "def shown[T](x: T) -> text = show(x)\ndef twice[T](x: T) = shown(x) ++ shown(x)\n"
        'def offered[T]() -> array[text] = completions::[T]("")\n'
        'def optional[T]() -> array[text] = completions::[Optional[T]]("")\n'
    )
    declarations = (
        'import lib::*\nrecord R\ninstance Show[R]\n  def show(self) = "r"\n'
        'instance Complete[R]\n  def completions(prefix) = ["r"]\n'
    )

    def output(*calls: str) -> str:
        prints = "".join(f"print({call})\n" for call in calls)
        return _output(tmp_path, declarations + prints, capsys)

    artifact_cache.clear_retained_artifacts()
    assert output("twice(R())", "offered::[R]()") == 'rr\n["r"]\n'
    assert output("shown(R())", "optional::[R]()") == 'r\n["r", "default"]\n'
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    assert output("twice([R()])", "optional::[R]()") == '["r"]["r"]\n["r", "default"]\n'


def test_an_instance_entered_after_a_generic_function_applies_to_later_calls() -> None:
    session = open_session()
    for entry in (
        "record R\n  n: int",
        "def shown[T](x: T) -> text = show(x)",
        "def outer[T](x: T) -> text = shown(x)",
        "def named() -> text = show(R(0))",
    ):
        assert session.eval_entry(entry).ok, entry

    derived = session.eval_entry("outer(R(1))")
    assert session.eval_entry('instance Show[R]\n  def show(self) = "first %{self.n}"').ok
    first = session.eval_entry("outer(R(2))")
    assert session.eval_entry('instance Show[R]\n  def show(self) = "second %{self.n}"').ok
    second = session.eval_entry("outer(R(3))")
    compiled = session.eval_entry("named()")
    assert session.eval_entry('def shown[T](x: T) -> text = "redefined"').ok
    kept = session.eval_entry("outer(R(4))")
    replaced = session.eval_entry("shown(R(5))")

    assert derived.value == TextValue("R(n = 1)")
    assert first.value == TextValue("first 2")
    assert second.value == TextValue("second 3")
    assert compiled.value == TextValue("R(n = 0)")  # keeps what it was compiled with
    assert kept.value == TextValue("second 4")
    assert replaced.value == TextValue("redefined")


def test_editing_a_library_body_moves_its_needs_to_callers_and_back(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A caller through an import cycle and a default body both follow ``leaf``, modules away."""
    modules = {
        "ping": "import leaf::*\nimport pong\n"
        "def ping[T](x: T, n: int) -> text =\n"
        "  if n == 0 => leaf(x) else => pong::pong(x, n - 1)\n",
        "pong": "import ping\ndef pong[T](x: T, n: int) -> text = ping::ping(x, n)\n",
        "top": "import pong::*\ndef top[T](x: T) -> text = pong(x, 2)\n",
        "mid": "import leaf::*\ndef mid[T](x: T) = leaf(x)\n",
        "named": "import mid::*\ntrait Named[T]\n  def name(self) -> text = mid(self)\n",
    }
    for name, source in modules.items():
        (tmp_path / f"{name}.agl").write_text(source)
    program = (
        'import top::*\nimport named::*\nrecord R\ninstance Show[R]\n  def show(self) = "r"\n'
        "instance Named[R]\nprint(top(R()))\nprint(R().name())\n"
    )

    for body, expected in (('"none"', "none"), ("show(x)", "r"), ('"none"', "none")):
        (tmp_path / "leaf.agl").write_text(f"def leaf[T](x: T) -> text = {body}\n")
        artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
        assert _output(tmp_path, program, capsys) == f"{expected}\n{expected}\n"


def test_a_completion_instance_entered_later_applies_to_later_calls() -> None:
    session = open_session()
    for entry in (
        "record R\n  n: int",
        'def offered[T]() -> array[text] = completions::[T]("")',
        "def outer[T]() -> array[text] = offered::[T]()",
    ):
        assert session.eval_entry(entry).ok, entry

    derived = session.eval_entry("outer::[R]()")
    assert session.eval_entry('instance Complete[R]\n  def completions(prefix) = ["r"]').ok
    custom = session.eval_entry("outer::[R]()")

    assert derived.value == ArrayValue([])
    assert custom.value == ArrayValue([TextValue("r")])
