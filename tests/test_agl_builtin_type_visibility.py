"""What the built-in records, enums and exceptions are called, with and without the prelude."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglError, HiddenMemberError
from agnette.agl.repl.session import ReplSession
from agnette.agl.scope.symbols import NoVisibleConstructorError
from agnette.agl.semantics.values import BoolValue, IntValue, TextValue, Value
from tests._agl_helpers import check_agl_program, eval_ok, repl_session_with_root
from tests.agl.ir_harness import evaluate_ir_graph
from tests.agl.module_graph import resolve_and_check_entry
from tests.agl.qualifier_support import span_text

# Each position a built-in type is named in, with the name it uses bare.
_POSITIONS = [
    pytest.param("let f = fn(x: Abort) => 1", "Abort", id="annotation"),
    pytest.param('let x = Abort(message = "a")', "Abort", id="constructor"),
    pytest.param("let x = ShellResult", "ShellResult", id="constructor-value"),
    pytest.param("let x = AgentPi()", "AgentPi", id="enum-member"),
    pytest.param("let x = try 1 catch Abort as e => 2", "catch Abort as e => 2", id="catch"),
    pytest.param('let x = "a" as Agent', "Agent", id="cast"),
    pytest.param("type A = Abort", "Abort", id="alias"),
    pytest.param(
        "exception X extends Abort\n  n: int", "exception X extends Abort\n  n: int", id="base"
    ),
]


def _rejection(tmp_path: Path, entry: str) -> tuple[AglError, str | None]:
    with pytest.raises(AglError) as raised:
        check_agl_program(tmp_path, {"entry": entry})
    return raised.value, span_text(entry, raised.value.span)


class TestWithPrelude:
    """A module importing the prelude reads it only as that import brings it."""

    @pytest.mark.parametrize(("statement", "spelled"), _POSITIONS)
    @pytest.mark.parametrize(
        "header",
        [
            "import std/prelude\n\n",
            "import std/*\n\n",
            "scope S\n  import std/prelude::*\nend S\n\n",
        ],
        ids=["qualified", "wildcard", "region"],
    )
    def test_a_name_it_brings_only_qualified_is_not_read_bare(
        self, tmp_path: Path, header: str, statement: str, spelled: str
    ) -> None:
        error, text = _rejection(tmp_path, header + statement)
        assert text == spelled
        assert not isinstance(error, HiddenMemberError)
        assert "reachable as" in str(error)

    @pytest.mark.parametrize(("statement", "spelled"), _POSITIONS)
    def test_a_name_it_hides_is_hidden(self, tmp_path: Path, statement: str, spelled: str) -> None:
        header = "import std/prelude::* hiding Abort, ShellResult, Agent\n\n"
        error, text = _rejection(tmp_path, header + statement)
        assert (type(error), text) == (HiddenMemberError, spelled)

    @pytest.mark.parametrize(
        ("tail", "error"),
        [("", NoVisibleConstructorError), ("::* hiding Agent::AgentPi", HiddenMemberError)],
        ids=["qualified", "hidden"],
    )
    @pytest.mark.parametrize(
        ("test", "spelled"),
        [
            ("a is AgentPi", "a is AgentPi"),
            ("case a of | AgentPi(provider) => 1 | _ => 2", "AgentPi"),
        ],
    )
    def test_a_test_or_pattern_reads_a_member_like_any_other_name(
        self, tmp_path: Path, tail: str, error: type[AglError], test: str, spelled: str
    ) -> None:
        entry = f"import std/prelude{tail}\n\nlet f = fn(a: prelude::Agent) => {test}"
        rejection, text = _rejection(tmp_path, entry)
        assert type(rejection) is error
        assert text is not None and text.startswith(spelled)

    def test_the_qualified_names_denote_one_type(self, tmp_path: Path) -> None:
        entry = """\
import std/prelude

let e: prelude::Exception = prelude::KeyError(message = "a", key = "k")
let shown = "%{e}"
let abort = e is prelude::Abort
let key = e is prelude::KeyError
"""
        bindings = evaluate_ir_graph(entry, {}, tmp_path)
        assert bindings["shown"] == TextValue('KeyError(message = "a", key = "k")')
        assert (bindings["abort"], bindings["key"]) == (BoolValue(False), BoolValue(True))

    def test_a_region_reads_bare_what_its_own_import_brings(self, tmp_path: Path) -> None:
        entry = """\
scope S
  import std/prelude::*

  let message = Abort(message = "a").message
end S

let r = S::message
"""
        assert evaluate_ir_graph(entry, {}, tmp_path)["r"] == TextValue("a")


# Raises and returns the library's own ``Abort``, by its qualified name.
_QUALIFYING = """\
import std/prelude

def fail() -> int = raise prelude::Abort(message = "f")

def made() -> prelude::Abort = prelude::Abort(message = "m")
"""

# The same, by its bare name.
_BARE = """\
def fail() -> int = raise Abort(message = "f")

def made() -> Abort = Abort(message = "m")
"""


class TestWithoutPrelude:
    """A module without the prelude reads the built-in types bare: the program's own."""

    @pytest.mark.parametrize(
        "modules",
        [
            {"lib": _QUALIFYING},
            {"lib": _BARE},
            {"lib": "import std/errors\n\n" + _BARE},
            {"lib": _BARE, "other": _QUALIFYING},
        ],
        ids=["library-declares", "nothing-declares", "unrelated-import", "declared-elsewhere"],
    )
    def test_every_module_names_one_type(self, tmp_path: Path, modules: dict[str, str]) -> None:
        entry = (
            "".join(f"import {name}\n" for name in modules)
            + """
exception Mine extends Abort
  n: int

let caught = try lib::fail() catch Abort as e => 5
let made: Abort = lib::made()
let up: Exception = made
let same = made == Abort(message = "m")
let is-abort = up is Abort
let is-key = up is KeyError
let mine = try raise Mine(message = "q", n = 7) catch Abort as e => 6
"""
        )
        bindings = evaluate_ir_graph(entry, modules, tmp_path, default_stdlib=False)
        shown: dict[str, Value] = {
            "caught": IntValue(5),
            "same": BoolValue(True),
            "is-abort": BoolValue(True),
            "is-key": BoolValue(False),
            "mine": IntValue(6),
        }
        assert {name: bindings[name] for name in shown} == shown

    @pytest.mark.parametrize(
        ("module", "hidden", "use"),
        [
            ("session", "SessionTransport", "let x = Cli"),
            ("session", "SessionTransport::Cli", "let x = Cli"),
            ("session", "SessionTransport", "type T = SessionTransport"),
            ("agent", "Agent", "let x = AgentPi()"),
            ("exec", "ShellResult", "let x = ShellResult"),
            ("errors", "Abort", 'let x = Abort(message = "a")'),
        ],
    )
    def test_a_name_an_import_hides_is_still_read_bare(
        self, module: str, hidden: str, use: str
    ) -> None:
        """``hiding`` removes it from that import alone, not from what needs no import."""
        source = f"import std/{module}::* hiding {hidden}\n\n{use}"
        resolve_and_check_entry(source, default_stdlib=False)

    def test_an_enum_an_import_hides_qualifies_nothing(self) -> None:
        source = "import std/session::* hiding SessionTransport\n\nlet x = SessionTransport::Cli"
        with pytest.raises(HiddenMemberError):
            resolve_and_check_entry(source, default_stdlib=False)

    @pytest.mark.parametrize("modules", [{}, {"lib": _QUALIFYING}], ids=["reserved", "declared"])
    def test_an_enum_is_matched_by_its_bare_members(
        self, tmp_path: Path, modules: dict[str, str]
    ) -> None:
        entry = (
            "".join(f"import {name}\n" for name in modules)
            + """
type A = Agent

let a: A = AgentPi()
let matched =
  case a of
    | AgentClaude(model) => 1
    | AgentPi(provider) => 2
    | _ => 3
"""
        )
        bindings = evaluate_ir_graph(entry, modules, tmp_path, default_stdlib=False)
        assert bindings["matched"] == IntValue(2)

    def test_a_host_raised_exception_is_caught(self, tmp_path: Path) -> None:
        entry = "import lib\n\nlet r = try [1][4] catch IndexError as e => 5"
        bindings = evaluate_ir_graph(entry, {"lib": _QUALIFYING}, tmp_path, default_stdlib=False)
        assert bindings["r"] == IntValue(5)

    def test_a_declaration_of_the_program_is_the_built_in(self, tmp_path: Path) -> None:
        lib = """\
builtin record ShellResult
  stdout: text
  exit-code: int
  stderr: text

def code(result: ShellResult) -> int = result.exit-code
"""
        entry = """\
import lib

let r = lib::code(ShellResult(stdout = "", exit-code = 3, stderr = ""))
"""
        bindings = evaluate_ir_graph(entry, {"lib": lib}, tmp_path, default_stdlib=False)
        assert bindings["r"] == IntValue(3)


class TestSession:
    """What the entries of a session read, as its imports change."""

    @staticmethod
    def _value(session: ReplSession, entry: str) -> Value | None:
        return eval_ok(session, entry).value

    def test_a_retained_qualified_prelude_import_governs_later_entries(
        self, tmp_path: Path
    ) -> None:
        session = repl_session_with_root(tmp_path)
        eval_ok(session, 'let e: Exception = Abort(message = "a")')
        eval_ok(session, "import std/prelude")
        assert session.eval_entry("e is Abort").failure is not None
        assert self._value(session, "e is prelude::Abort") == BoolValue(True)
        assert self._value(session, "e is prelude::KeyError") == BoolValue(False)
        eval_ok(session, "import std/prelude::*")
        assert self._value(session, "e is Abort") == BoolValue(True)

    def test_an_import_loading_the_library_type_leaves_later_entries_one_type(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "lib.agl").write_text(_QUALIFYING)
        session = repl_session_with_root(tmp_path, default_stdlib=False)
        eval_ok(session, "import lib")
        assert self._value(session, "try lib::fail() catch Abort as e => 5") == IntValue(5)
        assert self._value(session, 'lib::made() == Abort(message = "m")') == BoolValue(True)

    def test_loading_the_library_type_redeclares_the_one_used_before(self, tmp_path: Path) -> None:
        session = repl_session_with_root(tmp_path, default_stdlib=False)
        eval_ok(session, "type Old = Abort")
        eval_ok(session, 'let e: Exception = Abort(message = "a")')
        eval_ok(session, "import std/errors")
        failure = session.eval_entry("let g: Exception = e").failure
        assert failure is not None
        assert "Exception#1" in str(failure)
        assert self._value(session, "e is Old") == BoolValue(True)
        eval_ok(session, 'let g: Exception = Abort(message = "b")')
        assert self._value(session, "g is Abort") == BoolValue(True)
        assert self._value(session, "g is errors::Abort") == BoolValue(True)
