"""REPL library linking follows changes in wildcard dependencies."""

from pathlib import Path

import pytest

from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import IntValue, TextValue
from agnette.agl.warnings import TAB_INDENTATION
from tests._agl_helpers import eval_ok, repl_session


def test_unrelated_builtin_import_preserves_library_state(tmp_path: Path) -> None:
    (tmp_path / "lib.agl").write_text("var n: int = 0\n")
    (tmp_path / "other.agl").write_text(
        "scope Custom\n  builtin record ShellResult\n    stdout: text\n"
        "    exit-code: int\n    stderr: text\nend Custom\n"
    )
    session = ReplSession(cwd=tmp_path)
    assert session.open() == ()
    try:
        assert session.eval_entry("import lib\nlib::n := 7").ok
        result = session.eval_entry("import other\nlib::n")
        assert result.ok, result.diagnostics
        assert result.value == IntValue(7)
    finally:
        session.close()


def test_relinked_record_uses_new_dependency_type(tmp_path: Path) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text("record R\n  x: int\n")
    (tmp_path / "lib.agl").write_text("import deps/* as dep\nrecord Box\n  value: dep::R\n")
    session = ReplSession(cwd=tmp_path)
    assert session.open() == ()
    try:
        result = session.eval_entry("import lib\nimport deps/* as dep\nlib::Box(dep::R(1))")
        assert result.ok, result.diagnostics
        old.unlink()
        (deps / "new.agl").write_text("record R\n  x: int\n  y: int\n")
        result = session.eval_entry("lib::Box(dep::R(1, 2)).value.y")
        assert result.ok, result.diagnostics
        assert result.value == IntValue(2)
    finally:
        session.close()


def test_type_of_checks_relinked_shapes_before_evaluation(tmp_path: Path) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text("record R\n  x: int\n")
    (tmp_path / "lib.agl").write_text("import deps/* as dep\nrecord Box\n  value: dep::R\n")
    session = ReplSession(cwd=tmp_path, default_stdlib=False)
    try:
        eval_ok(session, "import lib\nimport deps/* as dep\nlet previous = lib::Box(dep::R(1))")
        old.unlink()
        (deps / "new.agl").write_text("record R\n  x: int\n  y: text\n")
        expression = 'lib::Box(dep::R(1, "new")).value.y'

        assert session.type_of(expression) == "text"
        assert session.type_of("previous.value.x") == "int"
        assert eval_ok(session, expression).value == TextValue("new")
    finally:
        session.close()


def test_old_record_keeps_its_dependency_type_after_relink(tmp_path: Path) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text("record R\n  x: int\n")
    (tmp_path / "lib.agl").write_text("import deps/* as dep\nrecord Box\n  value: dep::R\n")
    session = ReplSession(cwd=tmp_path)
    assert session.open() == ()
    try:
        assert session.eval_entry(
            "import lib\nimport deps/* as dep\nlet previous = lib::Box(dep::R(1))"
        ).ok
        old.unlink()
        (deps / "new.agl").write_text("record R\n  x: int\n  y: int\n")
        current = session.eval_entry("lib::Box(dep::R(1, 2)).value.y")
        assert current.ok, current.diagnostics
        assert current.value == IntValue(2)
        assert session.eval_entry("previous.value.x").value == IntValue(1)
        assert not session.eval_entry("previous.value.y").ok
    finally:
        session.close()


def test_relinked_alias_has_a_new_identity_and_keeps_its_previous_generation(
    tmp_path: Path,
) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text("record R\n  value: int\n")
    (tmp_path / "lib.agl").write_text("import deps/* as dep\ntype Item = dep::R\n")
    session = ReplSession(cwd=tmp_path, default_stdlib=False)
    try:
        eval_ok(session, "import lib\nlet previous = lib::Item(value = 1)")
        current_name = session.type_of("previous")
        assert current_name == "lib::Item"

        old.unlink()
        (deps / "new.agl").write_text("record R\n  value: text\n")
        eval_ok(session, 'let current = lib::Item(value = "new")')

        assert session.type_of("current") == current_name
        assert session.type_of("previous").startswith(f"{current_name}#")
        assert eval_ok(session, "previous.value + 1").value == IntValue(2)
        assert eval_ok(session, "let checked: text = current.value\nchecked").value == TextValue(
            "new"
        )
    finally:
        session.close()


def test_library_relinks_when_wildcard_dependency_is_replaced(tmp_path: Path) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text("def value() -> int = 42\n")
    (tmp_path / "lib.agl").write_text("import deps/* as dep\ndef f() = dep::value()\n")
    session = ReplSession(cwd=tmp_path)
    assert session.open() == ()
    try:
        first = session.eval_entry("import lib\nlib::f()")
        assert first.ok, first.diagnostics
        assert first.value == IntValue(42)
        assert session.eval_entry("let previous = lib::f").ok
        old.unlink()
        (deps / "new.agl").write_text('def value() -> text = "hello"\n')
        result = session.eval_entry('lib::f() ++ "!"')
        assert result.ok, (result.diagnostics, result.error)
        assert result.value == TextValue("hello!")
        previous = session.eval_entry("previous()")
        assert previous.ok, previous.diagnostics
        assert previous.value == IntValue(42)
        repeated = session.eval_entry('lib::f() ++ "?"')
        assert repeated.ok, repeated.diagnostics
        assert repeated.value == TextValue("hello?")
    finally:
        session.close()


@pytest.mark.parametrize("reset", [False, True], ids=["same-session", "after-reset"])
def test_relink_does_not_repeat_lexical_warnings(tmp_path: Path, reset: bool) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text("def value() -> int = 1\n")
    lib = tmp_path / "lib.agl"
    lib.write_text(
        "import deps/* as dep\n"
        "infixl <+> at 5\n"
        "def <+>(a: int, b: int) -> int = a + b\n"
        "def f() -> int =\n\tdep::value() <+> 1\n"
    )
    session = ReplSession(cwd=tmp_path, default_stdlib=False)
    try:
        entry = "import lib\nlib::f()"
        first = session.eval_entry(entry)
        assert first.ok, first.diagnostics
        assert first.value == IntValue(2)
        assert [w.warning_name for w in first.warnings] == [TAB_INDENTATION.name]

        old.unlink()
        (deps / "new.agl").write_text("def value() -> int = 2\n")
        if reset:
            session.reset()

        current = session.eval_entry(entry)
        assert current.ok, current.diagnostics
        assert current.value == IntValue(3)
        # A reset loads the file once; an in-session relink does not load it at all.
        assert [w.warning_name for w in current.warnings] == (
            [TAB_INDENTATION.name] if reset else []
        )
    finally:
        session.close()


def test_rechecked_library_warnings_are_governed(tmp_path: Path) -> None:
    from agnette.agl.warning_policy import WarningPolicy

    deps = tmp_path / "deps"
    deps.mkdir()
    old = deps / "old.agl"
    old.write_text("def value() -> int = 42\n")
    (tmp_path / "lib.agl").write_text(
        "import deps/* as dep\ndef run() -> unit =\n  exec $ echo %{dep::value()}\n"
    )
    session = ReplSession(
        cwd=tmp_path, warning_policy=WarningPolicy({"unquoted-exec-hole": "deny"})
    )
    assert session.open() == ()
    try:
        assert session.eval_entry("import lib").ok
        old.unlink()
        (deps / "new.agl").write_text('def value() -> text = "hello"\n')
        assert not session.eval_entry("lib::run").ok
        assert not session.eval_entry("lib::run").ok
    finally:
        session.close()


def test_an_import_replaces_its_module_alone_in_an_earlier_wildcard(tmp_path: Path) -> None:
    (tmp_path / "deps" / "outer").mkdir(parents=True)
    (tmp_path / "deps" / "outer.agl").write_text("def f() -> int = 1\n")
    (tmp_path / "deps" / "outer" / "inner.agl").write_text("def g() -> int = 2\n")
    session = repl_session(cwd=tmp_path)

    assert eval_ok(session, "import deps/*\nouter::f() + inner::g()").value == IntValue(3)
    eval_ok(session, "import deps/outer/inner as renamed")

    assert eval_ok(session, "outer::f() + renamed::g()").value == IntValue(3)
    assert not session.eval_entry("inner::g()").ok
