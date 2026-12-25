"""REPL echo controls evaluation of custom Show instances."""

from pathlib import Path
from typing import Any

import pytest

from agnette.agl.repl.loop import run_repl_loop
from agnette.agl.repl.meta import MetaContext, dispatch_meta
from agnette.agl.semantics.values import BoolValue, IntValue
from tests.test_agl_repl_session import open_session


@pytest.mark.parametrize("mode", ["quiet", "echo-off", "load"])
def test_repl_does_not_show_values_when_echo_is_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    session = open_session(cwd=tmp_path)
    source = tmp_path / "values.agl"
    source.write_text('let item = Tag("loaded")\n')
    entries = [
        "record Tag\n  label: text",
        'instance Show[Tag]\n  def show(self) =\n    print("SHOW-RAN")\n    self.label',
        *([":set echo off"] if mode != "quiet" else []),
        f":load {source}" if mode == "load" else 'let item = Tag("value")',
        ":set echo on",
        "item",
    ]
    lines = iter(entries)
    output: list[str] = []

    def read() -> str:
        try:
            return next(lines)
        except StopIteration:
            raise EOFError from None

    run_repl_loop(session, reader=read, writer=output.append, echo=mode != "quiet")
    assert capsys.readouterr().out.count("SHOW-RAN") == 1
    assert any("value" in line or "loaded" in line for line in output)


@pytest.mark.parametrize("command", [":bindings", ":info item", "echo"])
@pytest.mark.parametrize("fails", [False, True])
def test_show_persists_binding_and_engine_setting_writes(
    tmp_path: Path, command: str, fails: bool
) -> None:
    session = open_session(cwd=tmp_path)
    for entry in (
        "import std/config",
        "var count = 0",
        "record Tag\n  label: text",
        "instance Show[Tag]\n  def show(self) =\n    count := count + 1\n"
        "    std/config::strict-json := true\n"
        + ("    let bad = [1][9]\n" if fails else "")
        + "    self.label",
        'let item = Tag("value")',
    ):
        with session.entry_echo(echo=False, echo_unit=False):
            result = session.eval_entry(entry)
        assert result.ok, result.diagnostics

    if command == "echo":
        with session.entry_echo(echo=True, echo_unit=False):
            assert session.eval_entry("item").ok
    else:
        outcome = dispatch_meta(command, MetaContext(session=session))
        assert outcome.text is not None and "item" in outcome.text

    assert session.eval_entry("count").value == IntValue(1)
    assert session.eval_entry("std/config::strict-json").value == BoolValue(True)


def test_echo_with_fresh_interpreter_preserves_entry_and_show_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = open_session(cwd=tmp_path)
    for entry in (
        "import std/config",
        "record Tag\n  label: text",
        "instance Show[Tag]\n  def show(self) =\n    std/config::debug := true\n"
        "    self.label ++ show(std/config::strict-json)",
    ):
        assert session.eval_entry(entry).ok

    original = session.shown_value

    def fresh_show(*args: Any, **kwargs: Any) -> str | None:
        kwargs["interp"] = None
        return original(*args, **kwargs)

    monkeypatch.setattr(session, "shown_value", fresh_show)
    result = session.eval_entry('std/config::strict-json := true\nTag("value")')
    assert result.ok
    assert result.shown == "valuetrue"
    assert session.eval_entry("std/config::strict-json").value == BoolValue(True)
    assert session.eval_entry("std/config::debug").value == BoolValue(True)
