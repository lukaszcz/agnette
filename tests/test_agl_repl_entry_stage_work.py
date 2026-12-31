"""Entries typed at the REPL or loaded from files give the same results at the same positions."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.lexer import LexedSource, lex_source
from agnette.agl.repl.loop import has_runnable_statements, is_incomplete
from agnette.agl.repl.session import ReplSession
from agnette.agl.semantics.values import IntValue
from tests._agl_helpers import repl_session


def test_a_file_that_is_no_program_loads_into_a_session_that_was_never_opened(
    tmp_path: Path,
) -> None:
    path = tmp_path / "t.agl"
    path.write_text("int -> int\n")

    results = ReplSession().load_file(path)

    assert [(r.ok, r.kind) for r in results] == [(True, "type")]


def test_a_syntax_error_file_reports_the_error_at_file_positions(
    tmp_path: Path,
) -> None:
    session = repl_session()
    path = tmp_path / "bad.agl"
    path.write_text("let a = 1\nlet b = (\n")

    (result,) = session.load_file(path)

    assert not result.ok
    assert {d.source_label for d in result.diagnostics} == {str(path)}


@pytest.mark.parametrize("text", ["int;", "Option[int];", "int -> int;"])
def test_a_bare_type_entry_may_end_with_a_semicolon(text: str) -> None:
    session = repl_session()

    result = session.eval_entry(text)

    assert result.kind == "type"
    assert result.ok


def test_an_unknown_name_followed_by_a_semicolon_is_rejected_not_crashed() -> None:
    session = repl_session()

    result = session.eval_entry("nope;")

    assert not result.ok


@pytest.mark.parametrize("text", ["let x = 42", "record R", "ask $", "def f() -> int ="])
def test_an_entry_and_its_lex_are_classified_alike(text: str) -> None:
    lexed = lex_source(text)

    assert is_incomplete(lexed) == is_incomplete(text)
    assert has_runnable_statements(lexed) == has_runnable_statements(text)


@pytest.mark.parametrize("text", ["def f() -> int =\n\t1\n", "let = 5", "let a = 1\n\tbad"])
def test_an_entry_classified_first_reports_what_an_unclassified_one_does(text: str) -> None:
    def report(lexed: LexedSource | None) -> tuple[object, ...]:
        result = repl_session().eval_entry(text, lexed=lexed)
        return (
            result.ok,
            [d.message for d in result.diagnostics],
            [w.message for w in result.warnings],
        )

    classified = lex_source(text)
    is_incomplete(classified)

    assert report(classified) == report(None)


def test_a_loaded_entry_reports_file_positions_after_other_entries_on_its_line(
    tmp_path: Path,
) -> None:
    session = repl_session()
    path = tmp_path / "t.agl"
    path.write_text("let a = 1; let b: text = 1\nlet c = 2\n")

    results = session.load_file(path)

    assert [r.ok for r in results] == [True, False]
    (diagnostic,) = results[1].diagnostics
    assert (diagnostic.line, diagnostic.column) == (1, 12)
    assert diagnostic.source_label == str(path)


def test_a_loaded_entry_with_a_tab_warns_at_its_file_position(tmp_path: Path) -> None:
    session = repl_session()
    path = tmp_path / "t.agl"
    path.write_text("let a = 1\ndef f() -> int =\n\ta\nf()\n")

    results = session.load_file(path)

    assert all(r.ok for r in results)
    (warning,) = results[1].warnings
    assert (warning.line, warning.column) == (3, 1)


def test_loaded_entries_with_tabs_warn_at_their_file_positions(tmp_path: Path) -> None:
    session = repl_session()
    path = tmp_path / "t.agl"
    path.write_text("let a = 1\ndef f() -> int =\n\ta\nlet b = 2\ndef g() -> int =\n\tb\ng()\n")

    results = session.load_file(path)

    assert all(r.ok for r in results)
    assert [(w.line, w.column) for r in results for w in r.warnings] == [(3, 1), (6, 1)]


def test_a_loaded_entry_with_a_spaced_qualifier_reports_file_positions(tmp_path: Path) -> None:
    session = repl_session()
    path = tmp_path / "t.agl"
    path.write_text("let a = 1\nlet z = 2\nlet b = app/config ::x\nlet c = 3\n")

    results = session.load_file(path)

    assert [r.ok for r in results] == [True, True, False]
    (diagnostic,) = results[2].diagnostics
    assert (diagnostic.line, diagnostic.column) == (3, 9)


def _transcript(*entries: str) -> str:
    return "# agm:repl-transcript:v1\n" + "".join(
        f"# agm:entry:{len(entry)}\n{entry}\n" for entry in entries
    )


@pytest.mark.parametrize(
    ("transcript", "oks"),
    [
        (_transcript("let a = 1", "let b = 2", "def f() -> int = a + b", "f()"), [True] * 4),
        (_transcript("let a = 1", 'let b: int = "x"', "let c = 1\t", "let d = 2"), [True, False]),
        (_transcript("let a = 1", 'let b: int = "x"'), [True, False]),
    ],
    ids=("complete", "halted", "halted-in-last"),
)
def test_a_loaded_transcript_stops_at_its_first_failing_entry(
    tmp_path: Path, transcript: str, oks: list[bool]
) -> None:
    path = tmp_path / "t.agl"
    path.write_text(transcript)

    results = repl_session().load_file(path)

    assert [r.ok for r in results] == oks


_MULTI_ITEM = _transcript("let a = 1; let b = 2", "let c = a + b", "c")
_PLAIN_FILES = {
    "complete": "let a = 1\nlet b = 2\ndef f() -> int = a + b\nf()\n",
    "attributes": '@!allow("tab-indentation")\nlet a = 1\nlet b = 2\t\n',
}


@pytest.mark.parametrize(("name", "entries"), [("complete", 4), ("attributes", 2)])
def test_a_loaded_file_is_an_entry_per_item(tmp_path: Path, name: str, entries: int) -> None:
    path = tmp_path / "t.agl"
    path.write_text(_PLAIN_FILES[name])

    results = _denying_session().load_file(path)

    assert [r.ok for r in results] == [True] * entries


def test_a_transcript_of_multi_item_entries_evaluates_each_entry_whole(tmp_path: Path) -> None:
    path = tmp_path / "t.agl"
    path.write_text(_MULTI_ITEM)

    results = repl_session().load_file(path)

    assert [r.ok for r in results] == [True] * 3
    assert results[-1].value == IntValue(3)


def test_a_transcript_entry_that_does_not_parse_fails_alone(tmp_path: Path) -> None:
    path = tmp_path / "t.agl"
    path.write_text(_transcript("let a = 1", "let b = = 1", "let c = 2"))

    results = repl_session().load_file(path)

    assert [r.ok for r in results] == [True, False]


_DEEP = "(" * 1500 + "1" + ")" * 1500


@pytest.mark.own_thread
@pytest.mark.parametrize(
    ("source", "oks"),
    [
        (f"let x = {_DEEP}\nlet y = 2\n", [False]),
        (f"let y = 2\nlet x = {_DEEP}\n", [True, False]),
        (f'let b: int = "x"\nlet c = 1\t\nlet x = {_DEEP}\n', [False]),
    ],
    ids=("first", "late", "unrun"),
)
def test_a_deeply_nested_item_fails_its_entry_without_crashing_the_load(
    tmp_path: Path, source: str, oks: list[bool]
) -> None:
    session = repl_session()
    path = tmp_path / "t.agl"
    path.write_text(source)

    results = session.load_file(path)

    assert [r.ok for r in results] == oks


_TYPE = "array[" * 200 + "int" + "]" * 200


def _denying_session() -> ReplSession:
    from agnette.agl.warning_policy import WarningPolicy

    session = ReplSession(warning_policy=WarningPolicy({"tab-indentation": "deny"}))
    session.open()
    return session


@pytest.mark.parametrize("transcribed", [False, True], ids=("plain", "transcript"))
@pytest.mark.parametrize(
    "later", [("let a = 1", "let b = 2\t"), ("# only a comment",)], ids=("items", "no-items")
)
def test_a_halted_load_whose_first_entry_is_a_type_reports_the_later_advisories(
    tmp_path: Path, transcribed: bool, later: tuple[str, ...]
) -> None:
    path = tmp_path / "t.agl"
    entries = (f"{_TYPE}\t", *later)
    path.write_text(_transcript(*entries) if transcribed else "\n".join(entries) + "\n")

    results = _denying_session().load_file(path)

    assert not results[0].ok
    assert len(results) == 1


def test_the_leading_allow_of_a_file_whose_first_entry_is_a_type_governs_later_entries(
    tmp_path: Path,
) -> None:
    path = tmp_path / "t.agl"
    path.write_text(f'@!allow("tab-indentation")\n{_TYPE}\nlet a = 1\t\n')

    results = _denying_session().load_file(path)

    assert [r.ok for r in results] == [True, True]


_BLOCK_ENTRIES = {
    "def": ("let a = 1", "def f() -> int =\n  a + 1", "def g(x: int) -> int =\n  f() + x", "g(3)"),
    "nested": (
        "def f(x: int) -> int =\n  if x > 1 =>\n    let y = x * 2\n    y\n  else =>\n    0",
        "f(3)",
    ),
    "scope": ("scope S\n  def q() -> int = 9\nend S", "S::q()"),
    "verbatim": ("let s = $\n  raw\n  more", "let t = 2", "s"),
}


@pytest.mark.parametrize("name", sorted(_BLOCK_ENTRIES))
def test_a_transcript_evaluates_entries_holding_blocks(tmp_path: Path, name: str) -> None:
    path = tmp_path / "t.agl"
    path.write_text(_transcript(*_BLOCK_ENTRIES[name]))

    results = repl_session().load_file(path)

    assert [r.ok for r in results] == [True] * len(_BLOCK_ENTRIES[name])


def test_a_transcript_pairs_each_entry_with_its_own_items(tmp_path: Path) -> None:
    saved = repl_session()
    for entry in ('@!allow("unused-module-doc")', "let a = 1; let b = a + 1", "let c = b * 10"):
        assert saved.eval_entry(entry).ok
    path = tmp_path / "t.agl"
    path.write_text(saved.dump_source())
    loaded = repl_session()

    results = loaded.load_file(path)

    assert [r.ok for r in results] == [True] * 3
    assert loaded.eval_entry("c").value == IntValue(20)


_HEADER = '@!allow("tab-indentation")\n'


@pytest.mark.parametrize(
    ("body", "oks"),
    [
        (f"{_TYPE}\t\nlet a = 1\t\n", [True, True]),
        ("let z = 1\t\nlet a = 1\t\n", [True, True]),
        ("let z = nope\nlet a = 1\t\n", [False]),
        ("use a::{}\nlet a = 1\t\n", [False]),
    ],
    ids=("type", "item", "failing-item", "unconvertible-item"),
)
def test_the_leading_allow_governs_every_entry_of_a_file(
    tmp_path: Path, body: str, oks: list[bool]
) -> None:
    path = tmp_path / "t.agl"
    path.write_text(_HEADER + body)

    results = _denying_session().load_file(path)

    assert [r.ok for r in results] == oks
    assert not any(d.warning_name == "tab-indentation" for r in results for d in r.diagnostics)


def test_the_leading_allow_governs_the_advisories_after_a_type_entry_and_a_failing_entry(
    tmp_path: Path,
) -> None:
    path = tmp_path / "t.agl"
    path.write_text(f'{_HEADER}{_TYPE}\nlet b: int = "x"\nlet c = 1\t\n')

    results = _denying_session().load_file(path)

    assert [r.ok for r in results] == [True, False]
    assert not any(w.warning_name == "tab-indentation" for r in results for w in r.warnings)
    assert not any(d.warning_name == "tab-indentation" for r in results for d in r.diagnostics)


def test_a_transcript_entry_ending_in_a_block_loads_beside_an_entry_that_does_not_parse(
    tmp_path: Path,
) -> None:
    path = tmp_path / "t.agl"
    path.write_text(_transcript("def g() -> int =\n  0", "let e = )", "g()"))

    results = repl_session().load_file(path)

    assert [(r.ok, r.name) for r in results] == [(True, "g"), (False, None)]
