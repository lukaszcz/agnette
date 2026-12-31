"""Direct tests for the UI-free REPL loop core (``agnette.agl.repl.loop``).

Both front ends (the prompt_toolkit console and the plain line console) drive
this module and are exercised through their own test files
(``tests/test_agl_repl_console.py``, ``tests/test_agl_repl_plain_console.py``),
which cover ``run_repl_loop`` end to end with a real ``on_theme_change`` hook.
This file covers what a front end cannot: calling :func:`run_repl_loop`
directly with a bare reader/writer seam, including the case neither front end
exercises — no ``on_theme_change`` hook at all — plus direct, driver-free tests
of the other names ``agnette.agl.repl.loop`` exports: :func:`format_banner`,
:func:`is_incomplete`, and :func:`has_runnable_statements`.
"""

from __future__ import annotations

import pytest

from agnette.agl.repl import ReplSession
from agnette.agl.repl.loop import (
    format_banner,
    has_runnable_statements,
    is_incomplete,
    run_repl_loop,
)
from tests._repl_helpers import loop_output, scripted_reader


@pytest.mark.parametrize("anchored", ["::x", "  ::x"])
def test_a_line_leading_with_double_colon_is_an_entry_not_a_meta_command(anchored: str) -> None:
    baseline: list[str] = []
    run_repl_loop(
        ReplSession(),
        reader=scripted_reader(["let x = 7", ":quit"]),
        writer=baseline.append,
    )
    session = ReplSession()
    written: list[str] = []
    reader = scripted_reader(["let x = 7", anchored, ":quit"])

    run_repl_loop(session, reader=reader, writer=written.append)

    assert any(line.rstrip().endswith("7") for line in written[len(baseline) :])
    assert session.bindings()


def test_theme_switch_with_no_on_setting_change_hook_is_tolerated() -> None:
    # ``on_setting_change`` defaults to ``None``; a ``:theme`` switch must not
    # crash when there is nothing to notify.
    session = ReplSession()
    written: list[str] = []
    reader = scripted_reader([":theme dark", ":quit"])

    run_repl_loop(session, reader=reader, writer=written.append)

    assert any("Theme" in line for line in written)


@pytest.mark.parametrize("line", [":info", ":info one two", ":type", ":load", ":save", ":set"])
def test_a_meta_command_given_wrong_arguments_answers_and_the_loop_continues(line: str) -> None:
    output = loop_output(ReplSession(), "let kept = 20", line, "kept + 3")

    assert len(output) == 3 and output[1]
    assert output[-1] == "23"


def test_a_setting_that_cannot_be_saved_is_reported_and_the_loop_continues() -> None:
    def fail(key: str, value: str | bool) -> None:
        raise OSError("read-only home")

    written: list[str] = []
    reader = scripted_reader([":theme dark", "1 + 1", ":quit"])

    run_repl_loop(ReplSession(), reader=reader, writer=written.append, on_setting_change=fail)

    assert any("not saved" in line and "read-only home" in line for line in written)
    assert written[-1].rstrip().endswith("2")


def test_on_setting_change_is_called_for_every_explicit_theme_switch() -> None:
    session = ReplSession()
    written: list[str] = []
    changes: list[tuple[str, str | bool]] = []
    reader = scripted_reader([":theme dark", ":theme dark", ":quit"])

    run_repl_loop(
        session,
        reader=reader,
        writer=written.append,
        on_setting_change=lambda key, value: changes.append((key, value)),
    )

    # Both switches report, even the second (a no-op on the live session):
    # an explicit ``:theme`` always persists its target.
    assert changes == [("theme", "dark"), ("theme", "dark")]


def test_on_setting_change_reports_echo_and_echo_unit_changes() -> None:
    session = ReplSession()
    written: list[str] = []
    changes: list[tuple[str, str | bool]] = []
    reader = scripted_reader([":set echo off", ":set echo-unit on", ":quit"])

    run_repl_loop(
        session,
        reader=reader,
        writer=written.append,
        on_setting_change=lambda key, value: changes.append((key, value)),
    )

    assert changes == [("echo", False), ("echo-unit", True)]


def test_info_uses_the_rich_front_end_highlighter_when_available() -> None:
    session = ReplSession()
    written: list[str] = []
    highlighted: list[str] = []
    reader = scripted_reader(["let count = 1", ":info count", ":quit"])

    run_repl_loop(
        session,
        reader=reader,
        writer=written.append,
        highlighted_writer=lambda text, _ranges: highlighted.append(text),
    )

    assert highlighted == [
        "count is a binding.\nBinding:\n  let count\nType:\n  int\nValue:\n  1\n"
        "Location: <repl>:1:1"
    ]
    assert all("count is a binding" not in text for text in written)


def test_unit_entries_echo_nothing_by_default() -> None:
    session = ReplSession()
    written: list[str] = []
    reader = scripted_reader(["()", 'print "x"', "let u = ()", ":quit"])

    run_repl_loop(session, reader=reader, writer=written.append)

    # Only the banner and print's own stdout-bound output land in ``written``
    # (``print`` here is the loop's writer callback, not the REPL entry's own
    # ``print``, whose effect is not captured by this reader/writer seam);
    # none of the three unit-typed entries produces an echo line.
    assert written == [format_banner()]


def test_set_echo_unit_on_makes_unit_entries_echo() -> None:
    session = ReplSession()
    written: list[str] = []
    reader = scripted_reader([":set echo-unit on", "()", 'print "x"', "let u = ()", ":quit"])

    run_repl_loop(session, reader=reader, writer=written.append)

    # ``()`` and ``print "x"`` are both bare unit-typed expressions, echoed as
    # the bare value; ``let u = ()`` is a unit-typed binding, echoed with its
    # name and type. All three echo once echo-unit is on.
    assert written.count("()") == 2
    assert "u : unit = ()" in written


def test_set_echo_unit_off_suppresses_after_being_on(capsys: pytest.CaptureFixture[str]) -> None:
    session = ReplSession()
    written: list[str] = []
    changes: list[tuple[str, str | bool]] = []
    reader = scripted_reader(
        [
            ":set echo-unit on",
            "()",
            "let before = ()",
            ":set echo-unit off",
            "()",
            'print "still runs"',
            "let after = ()",
            "7",
            ":quit",
        ]
    )

    run_repl_loop(
        session,
        reader=reader,
        writer=written.append,
        on_setting_change=lambda key, value: changes.append((key, value)),
    )

    assert written.count("()") == 1
    assert "before : unit = ()" in written
    assert "after : unit = ()" not in written
    assert "7" in written
    assert capsys.readouterr().out == "still runs\n"
    assert any(name == "after" for name, _type, _value in session.bindings())
    assert changes == [("echo-unit", True), ("echo-unit", False)]


def test_entry_evaluation_and_rendering() -> None:
    session = ReplSession()
    written: list[str] = []
    reader = scripted_reader(["1 + 2"])

    run_repl_loop(session, reader=reader, writer=written.append)

    assert any("3" in line for line in written)


def test_blank_and_comment_only_entries_are_never_evaluated() -> None:
    # A blank line (or a comment-only entry) has nothing to run: the loop must
    # give a fresh prompt without handing the entry to the evaluator, whose
    # parser rejects it.  Anything the evaluator produced would reach the
    # writer, so the banner must remain the only output.
    session = ReplSession()
    written: list[str] = []
    reader = scripted_reader(["", "   ", "\t", "# just a comment", "  # indented"])

    run_repl_loop(session, reader=reader, writer=written.append)

    assert len(written) == 1
    assert written[0].startswith("AgL REPL")


def test_keyboard_interrupt_cancels_entry_without_exiting() -> None:
    session = ReplSession()
    written: list[str] = []
    calls = {"n": 0}

    def reader() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt
        if calls["n"] == 2:
            return "1 + 1"
        raise EOFError

    run_repl_loop(session, reader=reader, writer=written.append)

    assert any("2" in line for line in written)


@pytest.mark.parametrize("line", ["let x = 1", ":bindings"])
def test_keyboard_interrupt_while_printing_a_result_does_not_exit(line: str) -> None:
    written: list[str] = []
    interrupts = iter([False, True])

    def writer(text: str) -> None:
        if next(interrupts, False):
            raise KeyboardInterrupt
        written.append(text)

    run_repl_loop(ReplSession(), reader=scripted_reader([line, "20 + 3"]), writer=writer)

    assert written[-1] == "23"


# ---------------------------------------------------------------------------
# format_banner
# ---------------------------------------------------------------------------


def test_format_banner_starts_with_stable_prefix() -> None:
    assert format_banner().startswith("AgL REPL")


# ---------------------------------------------------------------------------
# is_incomplete
# ---------------------------------------------------------------------------


class TestIsIncomplete:
    @pytest.mark.parametrize("source", ['@!doc("x")', '@!doc("x")\n@!allow("y")'])
    def test_a_header_of_inner_attributes_is_unfinished(self, source: str) -> None:
        assert is_incomplete(source) is True

    @pytest.mark.parametrize("source", ['1\n@!doc("x")', 'def f() -> int = 1\n@!doc("x")'])
    def test_an_inner_attribute_after_an_item_is_an_error_not_unfinished(self, source: str) -> None:
        assert is_incomplete(source) is False

    @pytest.mark.parametrize(
        "source",
        [
            "ask $",
            "ask::[text] $",
            "let reply = ask $",
            "ask $\n  echo hi",
            "ask $   \n  echo hi",
            "def f() =>\n  ask $\n    body",
            "let a = $\n  one\nlet b = $\n  two",
        ],
    )
    def test_dollar_verbatim_headers_open_blocks(self, source: str) -> None:
        assert is_incomplete(source) is True

    @pytest.mark.parametrize(
        "source",
        [
            "ask $ echo hi",
            "ask $\n  echo hi\nnext",
            "let x: text = ask $\n    echo hi\n# trailing comment",
            "ask $  # c",
            "ask $\n  echo\n  ",
            "let a = $\n  one\nlet b = $ two",
        ],
    )
    def test_closed_dollar_verbatim_blocks_submit(self, source: str) -> None:
        assert is_incomplete(source) is False

    @pytest.mark.parametrize(
        "source",
        [
            "record R",
            "record R[T]",
            "trait T[A]",
            "trait T[A]\n  def f(x: A) -> int =",
            "instance Show[int]",
            "instance s[A]{Show[A]}: Show[array[A]]",
            "instance Show[int]\n  def show(x) =",
            "instance def s: Show[int] =",
            "exception E extends B",
            '@doc("d")\nbuiltin record R',
            "scope S\n  let x = 1\nend S\n\nrecord R",
            "enum E",
            "case x of",
            "try",
            "try\n  x",
            "try x\nfinally =>",
            "do agent",
            "if x == 1 =>",
            "1 +",
            "f::{d",
        ],
    )
    def test_incomplete_sources(self, source: str) -> None:
        assert is_incomplete(source) is True

    @pytest.mark.parametrize(
        "source",
        [
            "1 + 2",
            "let x = 1",
            "trait T[A]\n  def f(x: A) -> int",
            "trait T[A]\n  def f(x: A) -> int\n  def g(self) -> A",
            "instance Show[int]\n  def show(x) = x",
            "instance def s: Show[int] = x",
            "let = 5",
            "x == y",
            "record R\n  x: int",
            "record R()",
            "record R\nlet x = 1",
            "scope S\n  record R\nend S",
            "f::{d}(1)",
            "let g = f::[int]::{_, d}",
        ],
    )
    def test_complete_sources(self, source: str) -> None:
        assert is_incomplete(source) is False

    @pytest.mark.parametrize("source", ["", "   ", "\t", "  \n  "])
    def test_blank_input_force_submits(self, source: str) -> None:
        # Blank / whitespace-only input force-submits so Enter on an empty prompt
        # gives a fresh prompt instead of inserting a newline.
        assert is_incomplete(source) is False

    @pytest.mark.parametrize(
        "source",
        ["try x finally => y", "try\n  x\nfinally =>\n  y\n", "try x catch _ => 1\nfinally => 2"],
    )
    def test_complete_try_finally_submits(self, source: str) -> None:
        assert is_incomplete(source) is False

    def test_blank_line_force_submits_incomplete(self) -> None:
        # A buffer still ending in an unfinished header is incomplete, but once
        # the user presses Enter on a blank continuation line (buffer ends with
        # a newline) ``is_incomplete`` force-submits.
        assert is_incomplete("record R") is True
        assert is_incomplete("record R\n") is False

    @pytest.mark.parametrize("quote", ['"""', "'''"])
    def test_unterminated_triple_quoted_string_keeps_prompting(self, quote: str) -> None:
        # An open triple-quoted string is a lexical EOF condition, but in the
        # REPL it is a natural multiline entry and must keep accepting lines
        # until the matching delimiter is typed.
        assert is_incomplete(f"let text = {quote}first") is True
        assert is_incomplete(f"let text = {quote}first\n") is True
        assert is_incomplete(f"let text = {quote}first\n\nsecond") is True
        assert is_incomplete(f"let text = {quote}first\n\nsecond{quote}") is False


# ---------------------------------------------------------------------------
# has_runnable_statements
# ---------------------------------------------------------------------------


class TestHasRunnableStatements:
    @pytest.mark.parametrize(
        "source",
        ["", "   ", "\t", "# a comment", "  # indented comment", "# one\n# two"],
    )
    def test_blank_or_comment_only_has_nothing_to_run(self, source: str) -> None:
        assert has_runnable_statements(source) is False

    @pytest.mark.parametrize(
        "source",
        ["1 + 1", "let x = 1", "# lead\nlet y = 2", "record R\n  x: int"],
    )
    def test_real_entry_has_statements(self, source: str) -> None:
        assert has_runnable_statements(source) is True

    def test_lexer_error_is_treated_as_runnable(self) -> None:
        # An odd/unlexable entry is conservatively runnable so it reaches the
        # evaluator and surfaces a real diagnostic rather than being dropped.
        assert has_runnable_statements("@") is True
