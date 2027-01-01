"""An exception's base is shown by a spelling that names it where one exists."""

from __future__ import annotations

from pathlib import Path

from agnette.agl.repl.session import ReplSession
from agnette.agl.semantics.types import ExceptionType
from tests._agl_helpers import eval_ok, repl_session
from tests.agl.loop_steps import loop_steps_in


def test_a_redeclared_cycle_of_bases_is_displayed() -> None:
    session = repl_session()
    for entry in ["exception B", "exception C extends B", "exception B extends C"]:
        assert session.eval_entry(entry).ok

    shown = session.eval_entry("C")
    info = session.info_of("C")

    assert shown.ok
    assert shown.type_display == "exception C extends B"
    assert _extends_line(info) == shown.type_display


def test_a_deep_chain_of_bases_is_spelled() -> None:
    session = repl_session()
    declarations = ["exception E0"]
    declarations.extend(f"exception E{i} extends E{i - 1}" for i in range(1, 80))
    eval_ok(session, "\n".join(declarations))

    shown = eval_ok(session, "E79").type_display

    assert shown == "exception E79 extends E78"
    _redefines_same_base(session, "E79", declaration=shown)


def test_a_scoped_base_without_an_alias_keeps_its_bare_name() -> None:
    session = repl_session()
    eval_ok(session, "scope sc\n  exception E\n  exception F extends E\nend sc\n\ntype A = int")

    assert _extends_line(session.info_of("sc::F")) == "exception sc::F extends E"


def test_a_redeclared_base_is_not_spelled_by_aliases_of_imported_types(tmp_path: Path) -> None:
    (tmp_path / "lib.agl").write_text("record LR\ntype LA = LR\n", encoding="utf-8")
    session = repl_session(cwd=tmp_path)
    for entry in ["import lib", "exception X", "exception Y extends X", "exception X"]:
        eval_ok(session, entry)
    eval_ok(session, "type A = lib::LA\ntype B = lib::LA")

    # Y retains the old X, which has no reachable spelling after redeclaration.
    assert eval_ok(session, "Y").type_display == "exception Y extends X"


def test_a_base_is_spelled_by_an_alias_when_its_own_name_is_out_of_reach() -> None:
    session = repl_session()
    assert session.eval_entry("scope sc\n  exception E\nend sc").ok
    assert session.eval_entry("type Alias = sc::E").ok
    assert session.eval_entry("exception F extends Alias").ok

    shown = session.info_of("F")

    assert shown is not None
    declaration = next(line.strip() for line in shown.splitlines() if "extends" in line)
    assert session.eval_entry(declaration.replace("exception F", "exception G", 1)).ok


def test_a_base_is_spelled_by_an_alias_of_an_alias() -> None:
    session = repl_session()
    for entry in [
        "scope sc\n  exception E\nend sc",
        "exception Other",
        "type OtherAlias = Other",
        "type OtherAgain = OtherAlias",
        "type First = sc::E",
        "type Second = First",
        "exception F extends Second",
    ]:
        assert session.eval_entry(entry).ok

    shown = session.info_of("F")

    assert shown is not None
    declaration = next(line.strip() for line in shown.splitlines() if "extends" in line)
    assert session.eval_entry(declaration.replace("exception F", "exception G", 1)).ok


def _extends_line(shown: str | None) -> str:
    assert shown is not None
    return next(line.strip() for line in shown.splitlines() if "extends" in line)


def _base_of(session: ReplSession, name: str) -> object:
    """The base of exception *name*, as the type table registers it."""
    shown = session.eval_entry(name)
    assert isinstance(shown.value_type, ExceptionType) and shown.type_table is not None
    return shown.type_table.exception_def(shown.value_type).base


def _redefines_same_base(
    session: ReplSession, name: str, *, declaration: str | None = None
) -> None:
    """Re-evaluating *name*'s printed declaration defines an exception with *name*'s base."""
    if declaration is None:
        declaration = _extends_line(session.info_of(name))
    assert session.eval_entry(declaration.replace(f"exception {name}", "exception Again", 1)).ok
    assert _base_of(session, "Again") == _base_of(session, name)


def test_a_base_is_spelled_by_an_alias_chain_whose_middle_alias_was_redeclared() -> None:
    session = repl_session()
    for entry in [
        "exception X",
        "type K0 = X",
        "type K1 = K0",
        "exception Y extends X",
        "exception X",
        "type K0 = int",
    ]:
        assert session.eval_entry(entry).ok

    _redefines_same_base(session, "Y")


def test_a_base_is_spelled_by_an_alias_of_an_imported_alias(tmp_path: Path) -> None:
    (tmp_path / "lib.agl").write_text("exception LE\ntype LA = LE\n", encoding="utf-8")
    session = repl_session(cwd=tmp_path)
    for entry in ["import lib", "type B = lib::LA", "exception G extends B"]:
        assert session.eval_entry(entry).ok

    _redefines_same_base(session, "G")


def test_a_base_is_spelled_afresh_after_a_reset() -> None:
    session = repl_session()
    for entry in ["exception X", "type K = X", "exception Y extends K"]:
        assert session.eval_entry(entry).ok
    session.reset()
    session.open()
    for entry in ["exception Z", "type K = Z", "exception Y extends K"]:
        assert session.eval_entry(entry).ok

    shown = _extends_line(session.info_of("Y"))

    assert shown.endswith(("Z", "K"))


def test_aliases_of_other_types_leave_the_work_of_spelling_a_base_alone() -> None:
    def steps(aliases: int) -> int:
        session = repl_session()
        for entry in ["exception X", "exception Y extends X", "exception X"]:
            eval_ok(session, entry)
        eval_ok(session, "\n".join(f"type A{i} = int" for i in range(aliases)))
        eval_ok(session, "Y")
        return loop_steps_in(lambda: eval_ok(session, "Y"))

    assert steps(20) < 1.5 * steps(5)
