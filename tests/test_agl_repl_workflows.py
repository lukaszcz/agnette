"""Whole REPL sessions as a user types them: develop, fail, repair, save, reset and replay."""

from __future__ import annotations

from pathlib import Path

from tests._agl_helpers import repl_session
from tests._repl_helpers import loop_output

_TASKS = (
    "enum Status\n  | Open\n  | Done(by: text)",
    "record Task\n  title: text\n  status: Status = Open",
    "def Task::label(self) -> text =\n  case self.status of\n"
    '    | Open => "[ ] %{self.title}"\n    | Done(by) => "[x] %{self.title} (%{by})"',
    'var tasks = [Task("write"), Task("review", Done("kim"))]',
)
_LABELS = "tasks.map(fn t => t.label())"


def test_a_session_repaired_after_failures_saves_and_replays_alike(tmp_path: Path) -> None:
    session = repl_session(cwd=tmp_path)
    transcript = tmp_path / "tasks.agl"
    loop_output(session, *_TASKS)

    failures = loop_output(
        session,
        "tasks[0] := Task(1)",
        "tasks[7].label()",
        'let extra = Task("test")\nlet first = [extra][3]',
        "enum Status\n  | Open(since: Missing)",
    )
    assert len(failures) == 4

    loop_output(session, 'tasks.push(Task("ship", Done("lee")))', "let count = tasks.size()")
    before = loop_output(session, "extra.label()", _LABELS, "count", ":bindings")
    assert before[0] == '"[ ] test"'
    assert "[ ] write" in before[1] and "[x] ship (lee)" in before[1]
    assert before[2] == "3"

    loop_output(session, f":save {transcript}", ":reset")
    assert loop_output(session, ":bindings") != before[3:]
    loop_output(session, f":load {transcript}")

    # The saved session holds the entries that succeeded, so not the binding a failed one left.
    after = loop_output(session, _LABELS, "count", ":info Task", "extra")
    assert after[:2] == before[1:3]
    assert "title: text" in after[2] and "status: Status" in after[2]
    assert "extra" in after[3]


def test_a_file_that_fails_to_load_is_repaired_and_loaded_again(tmp_path: Path) -> None:
    session = repl_session(cwd=tmp_path)
    source = tmp_path / "steps.agl"
    source.write_text(
        "var total = 1\ntotal := total + 1\nlet half: int = total / 2\nlet last = 1\n"
    )

    loop_output(session, f":load {source}")
    assert loop_output(session, "total")[-1] == "2"
    assert "error" in loop_output(session, "last")[-1]

    source.write_text(source.read_text().replace("total / 2", "total * 2"))
    loop_output(session, f":load {source}")

    assert loop_output(session, "total", "half", "last") == ["2", "4", "1"]


def test_redesigning_a_type_leaves_old_values_and_functions_usable(tmp_path: Path) -> None:
    session = repl_session(cwd=tmp_path)
    loop_output(
        session,
        "record Point\n  x: int",
        "let old = Point(3)",
        "def Point::twice(self) -> int = self.x * 2",
        "def shift(p: Point) -> Point = Point(p.x + 1)",
        "record Point\n  x: int\n  y: int",
        "let new = Point(1, 2)",
    )

    assert loop_output(session, "old.twice()", "shift(old).x", "new.y") == ["6", "4", "2"]
    rejected = loop_output(session, "new.twice()", "shift(new)", "old == new", "old.y")
    assert all("error" in line for line in rejected)

    loop_output(session, "def Point::twice(self) -> int = self.y * 2")
    assert loop_output(session, "new.twice()", "shift(old).x") == ["4", "4"]


def test_an_edited_library_is_used_after_a_reset(tmp_path: Path) -> None:
    session = repl_session(cwd=tmp_path)
    library = tmp_path / "greet.agl"
    library.write_text(
        'var calls = 0\ndef hello(n: text) -> text =\n  calls := calls + 1\n  "hi %{n}"\n'
    )
    use = ("import greet", 'greet::hello("kim")', "greet::calls")
    assert loop_output(session, *use, *use[1:])[-1] == "2"

    library.write_text(library.read_text().replace("hi %{n}", "hello %{n}!"))
    # The session keeps the module it loaded, however often it is imported.
    assert loop_output(session, *use)[-2:] == ['"hi kim"', "3"]

    loop_output(session, ":reset")
    assert loop_output(session, *use)[-2:] == ['"hello kim!"', "1"]
