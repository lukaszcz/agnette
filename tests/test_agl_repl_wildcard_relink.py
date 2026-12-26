"""REPL library linking follows changes in wildcard dependencies."""

from pathlib import Path

from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import IntValue, TextValue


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
