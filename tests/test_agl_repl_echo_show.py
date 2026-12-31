"""REPL echo controls evaluation of custom Show instances."""

from pathlib import Path

import pytest

from agnette.agl.repl.loop import run_repl_loop
from agnette.agl.repl.meta import MetaContext, dispatch_meta
from agnette.agl.semantics.values import BoolValue, IntValue
from tests._agl_helpers import eval_ok, repl_session
from tests._repl_helpers import loop_output, scripted_reader, trace_records


@pytest.mark.parametrize("mode", ["quiet", "echo-off", "load"])
def test_repl_does_not_show_values_when_echo_is_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    session = repl_session(cwd=tmp_path)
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
    output: list[str] = []

    run_repl_loop(
        session, reader=scripted_reader(entries), writer=output.append, echo=mode != "quiet"
    )
    assert capsys.readouterr().out.count("SHOW-RAN") == 1
    assert any("value" in line or "loaded" in line for line in output)


@pytest.mark.parametrize("command", [":bindings", ":info item", "echo"])
@pytest.mark.parametrize("fails", [False, True])
def test_show_persists_binding_and_engine_setting_writes(
    tmp_path: Path, command: str, fails: bool
) -> None:
    session = repl_session(cwd=tmp_path)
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


# Its ``Show`` casts the payload, so an echo needs the JSON encoding of a type its entry
# has none for.
_BOX = (
    "record Box[T]\n  payload: T\n"
    "instance[A] Show[Box[A]]\n  def show(self) =\n"
    "    std/config::debug := true\n"
    '    print("showing")\n'
    "    show(self.payload as json) ++ show(std/config::strict-json)"
)


def test_echo_encoding_a_type_new_to_its_entry_keeps_the_writes_of_entry_and_show(
    tmp_path: Path,
) -> None:
    session = repl_session(cwd=tmp_path)
    for entry in ("import std/config", _BOX, "record Tag\n  label: text"):
        eval_ok(session, entry)

    output = loop_output(
        session,
        'std/config::strict-json := true\nlet box = Box(Tag("a"))',
        ":bindings",
        "std/config::strict-json",
        "std/config::debug",
    )

    assert output == ['box : Box[Tag] = {"label": "a"}true'] * 2 + ["true"] * 2


def test_each_run_in_the_trace_starts_and_ends_when_a_show_runs(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    session = repl_session(cwd=tmp_path, trace_path=trace)
    for entry in ("import std/config", _BOX, "record Tag\n  label: text"):
        eval_ok(session, entry)
    trace.unlink()

    loop_output(session, 'let box = Box(Tag("a"))', ":bindings", ":info box")

    run = ["run_start", "print", "run_end"]
    assert [record["kind"] for record in trace_records(trace)] == run * 3


def test_an_exception_shown_by_its_base_shows_its_fields_by_their_instances() -> None:
    session = repl_session()
    entries = [
        "record Tag\n  label: text",
        "exception Tagged extends Exception\n  tag: Tag",
        'let raised: Exception = Tagged(message = "m", tag = Tag("a"))',
        # The entry fails, and its instance with it: it needs the binding that did not complete.
        'let mark = [""][1]\ninstance Show[Tag]\n  def show(self) = mark ++ self.label',
        ":bindings",
        'instance Show[Tag]\n  def show(self) = "#" ++ self.label',
        ":bindings",
        "raised",
    ]

    before, _, after, echo = loop_output(session, *entries)[-4:]

    assert 'label = "a"' in before
    assert '"#a"' in after and "label" not in after
    assert after.endswith(echo)
