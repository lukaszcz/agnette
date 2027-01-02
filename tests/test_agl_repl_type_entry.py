"""REPL bare type entries: unopened sessions, inner attributes, and open-failure recovery."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglError, Diagnostic
from agnette.agl.repl.session import ReplSession, SessionOpenError
from agnette.agl.warning_policy import WarningPolicy
from agnette.packages.layout import MODULE_TREE_DIRNAME

UNUSED_MODULE_DOC = "unused-module-doc"


def _session(*, deny: bool = False) -> ReplSession:
    session = ReplSession(warning_policy=WarningPolicy({UNUSED_MODULE_DOC: "deny"} if deny else {}))
    session.open()
    return session


@pytest.mark.parametrize("reset", [False, True])
def test_a_bare_generic_type_displays_in_a_session_that_has_not_opened(reset: bool) -> None:
    session = ReplSession()
    if reset:
        session.open()
        session.reset()

    result = session.eval_entry("Option")

    assert result.ok
    assert result.kind == "type"
    assert result.type_display is not None


@pytest.mark.parametrize("deny", [False, True])
def test_an_attributed_bare_generic_type_is_governed(deny: bool) -> None:
    session = _session(deny=deny)
    session.eval_entry("record Box[T]\n  value: T")

    for generic in ("Option", "Box"):
        result = session.eval_entry(f'@!doc("x")\n{generic}')

        assert result.ok is not deny, generic
        assert (result.kind == "type") is not deny, generic
        assert [w.warning_name for w in result.warnings] == ([] if deny else [UNUSED_MODULE_DOC])


def test_attributes_may_head_a_type_that_is_no_value() -> None:
    session = _session()
    for type_text in ("int -> int", "(int, text) -> int", "dict[text, int]"):
        result = session.eval_entry(f'@!doc("x")\n{type_text}')

        assert result.ok, type_text
        assert result.kind == "type", type_text
        assert [w.warning_name for w in result.warnings] == [UNUSED_MODULE_DOC]

    allowed = session.eval_entry(f'@!allow("{UNUSED_MODULE_DOC}")\n@!doc("x")\nOption')

    assert allowed.ok
    assert allowed.warnings == []


def test_an_invalid_attribute_heading_a_type_is_what_is_reported() -> None:
    session = _session()
    for header in ("@!allow(1)", "@!foo", "@!doc(1)", '@!doc("a")\n@!doc("b")'):
        result = session.eval_entry(f"{header}\nint")
        reference = session.eval_entry(f"{header}\n1")

        assert not result.ok, header
        assert not reference.ok, header
        assert result.diagnostics[0].line == reference.diagnostics[0].line


def test_a_scope_region_is_no_expression_for_type_of() -> None:
    with pytest.raises(AglError):
        _session().type_of("scope s\n  def f() -> int = 1\nend s")


@pytest.mark.parametrize("recovery", ["int", "zz", "1"])
def test_a_checked_entry_clears_a_remembered_open_failure(tmp_path: Path, recovery: str) -> None:
    prelude = tmp_path / MODULE_TREE_DIRNAME / "prelude.agl"
    prelude.parent.mkdir()
    good = "def shown() -> int = 1\n"
    prelude.write_text(f'{good}let broken: int = "x"\n')
    session = ReplSession(stdlib_root=tmp_path)
    with pytest.raises(SessionOpenError):
        session.info_of("shown")
    prelude.write_text(good)

    session.eval_entry(recovery)

    assert session.info_of("shown")


def test_type_of_reports_a_module_doc_like_an_entry() -> None:
    session = _session()

    warnings: list[Diagnostic] = []
    shown = session.type_of('@!doc("x")\n1', warnings=warnings)

    assert shown == session.type_of("1")
    assert [w.warning_name for w in warnings] == [UNUSED_MODULE_DOC]
    plain: list[Diagnostic] = []
    session.type_of("1", warnings=plain)
    assert plain == []


def test_type_of_honours_an_allow_and_a_deny_policy() -> None:
    warnings: list[Diagnostic] = []
    _session().type_of(f'@!allow("{UNUSED_MODULE_DOC}")\n@!doc("x")\n1', warnings=warnings)
    assert warnings == []

    with pytest.raises(AglError) as denied:
        _session(deny=True).type_of('@!doc("x")\n1')

    assert [d.warning_name for d in denied.value.diagnostics()] == [UNUSED_MODULE_DOC]
