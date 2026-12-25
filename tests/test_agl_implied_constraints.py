"""Hidden ``Show`` and ``Complete`` evidence of generic functions, across compilations."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import artifact_cache
from agnette.agl.ir.program import IrFunctionBody
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.semantics.values import ArrayValue, TextValue
from agnette.agl.syntax.nodes import FuncDef
from tests._agl_helpers import agl_roots, run_inline_code
from tests.agl.ir_harness import compile_checked_module, lower_compiled_module
from tests.agl.module_graph import (
    check_resolved,
    resolve_and_check_inline_entry,
    resolve_and_check_repl_entry,
    resolve_inline_entry,
)
from tests.test_agl_repl_session import open_session


def test_only_functions_that_need_evidence_take_it() -> None:
    source = """
def same[T](x: T) -> T = x
def boxed[T](x: T) -> array[T] = [same(x)]
def shown[T](x: T) -> text = show(x)
def relayed[A, B](a: A, b: B) -> text = shown(b)
def offered[T]() -> array[text] = completions::[T]("")
def optional[T]() -> array[text] = completions::[Option[T]]("")
def listed[T]() -> array[text] = completions::[array[T]]("")
def closed[T](x: T) -> text = "%{1} %{[2]}"
def held[T](x: T) -> text = "%{x}"
"""
    program = lower_compiled_module(
        compile_checked_module(resolve_and_check_inline_entry(source)), source_text=source
    )

    counts = {
        program.symbols[function.function_symbol].public_name: function.impl.evidence_count
        for function in program.functions.values()
        if isinstance(function.impl, IrFunctionBody)
    }

    expected = {
        "same": 0,
        "boxed": 0,
        "shown": 1,
        "relayed": 1,
        "offered": 1,
        "optional": 1,
        "listed": 0,
        "closed": 0,
        "held": 1,
    }
    assert {name: counts[name] for name in expected} == expected


def test_checking_a_resolved_entry_inherits_seed_evidence() -> None:
    first = resolve_and_check_repl_entry(
        "def unused(x: int) -> int = x\ndef shown[T](x: T) -> text = show(x)"
    )
    resolved = resolve_inline_entry(
        "def outer[T](x: T) -> text = shown(x)", parent_scope=first.resolved.root_scope
    )

    seed_constraints = dict(first.type_env.implied_constraints)
    checked = check_resolved(resolved, seed_env=first.type_env)
    checked_again = check_resolved(resolved, seed_env=first.type_env)

    assert first.type_env.implied_constraints == seed_constraints
    assert checked_again.implied_constraints == checked.implied_constraints
    outer = resolved.program.body.items[0]
    assert isinstance(outer, FuncDef)
    assert len(checked.implied_constraints[outer.node_id]) == 1


def test_needs_of_a_cached_module_reach_a_new_importer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "lib.agl").write_text(
        "def shown[T](x: T) -> text = show(x)\ndef twice[T](x: T) = shown(x) ++ shown(x)\n"
    )
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    declarations = 'import lib::*\nrecord R\ninstance Show[R]\n  def show(self) = "r"\n'

    artifact_cache.clear_retained_artifacts()
    for call, expected in (("twice(R())", "rr\n"), ("shown(R())", "r\n")):
        result = run_inline_code(runtime, f"{declarations}print({call})\n", roots=roots)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == expected
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    result = run_inline_code(runtime, f"{declarations}print(twice([R()]))\n", roots=roots)

    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == '["r"]["r"]\n'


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    # `leaf` is called two modules up, through an import cycle.
    (tmp_path / "ping.agl").write_text(
        "import leaf::*\nimport pong\n"
        "def ping[T](x: T, n: int) -> text =\n"
        "  if n == 0 => leaf(x) else => pong::pong(x, n - 1)\n"
    )
    (tmp_path / "pong.agl").write_text(
        "import ping\ndef pong[T](x: T, n: int) -> text = ping::ping(x, n)\n"
    )
    (tmp_path / "top.agl").write_text("import pong::*\ndef top[T](x: T) -> text = pong(x, 2)\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    program = 'import top::*\nrecord R\ninstance Show[R]\n  def show(self) = "r"\nprint(top(R()))\n'

    for body, expected in (('"none"', "none\n"), ("show(x)", "r\n"), ('"gone"', "gone\n")):
        (tmp_path / "leaf.agl").write_text(f"def leaf[T](x: T) -> text = {body}\n")
        artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
        result = run_inline_code(runtime, program, roots=roots)

        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == expected


def test_completion_needs_of_a_cached_module_reach_a_new_importer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "lib.agl").write_text(
        'def offered[T]() -> array[text] = completions::[T]("")\n'
        'def optional[T]() -> array[text] = completions::[Optional[T]]("")\n'
    )
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    declarations = (
        'import lib::*\nrecord R\ninstance Complete[R]\n  def completions(prefix) = ["r"]\n'
    )

    artifact_cache.clear_retained_artifacts()
    for call, expected in (
        ("offered::[R]()", '["r"]\n'),
        ("optional::[R]()", '["r", "default"]\n'),
    ):
        result = run_inline_code(runtime, f"{declarations}print({call})\n", roots=roots)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == expected
        artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists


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


def test_a_default_body_follows_the_needs_of_a_module_two_imports_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "mid.agl").write_text("import leaf::*\ndef mid[T](x: T) = leaf(x)\n")
    (tmp_path / "top.agl").write_text(
        "import mid::*\ntrait Named[T]\n  def name(self) -> text = mid(self)\n"
    )
    source = (
        'import top::*\nrecord R\ninstance Show[R]\n  def show(self) = "r"\n'
        "instance Named[R]\nprint(R().name())\n"
    )
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    for body, expected in (('"x"', "x\n"), ("show(x)", "r\n"), ('"x"', "x\n")):
        (tmp_path / "leaf.agl").write_text(f"def leaf[T](x: T) -> text = {body}\n")
        artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == expected
