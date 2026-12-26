"""REPL library caches follow the current program's builtin types."""

from pathlib import Path

import pytest

from agnette.agl.modules.ids import ModuleId
from agnette.agl.repl import ReplSession
from agnette.agl.typecheck import program as typecheck_program

_OVERRIDE = """scope Custom
  builtin record ShellResult
    stdout: text
    exit-code: int
    stderr: text
end Custom"""


@pytest.mark.parametrize("combined", [False, True], ids=["later-entry", "same-entry"])
def test_library_inference_tracks_builtin_changes_and_reset(tmp_path: Path, combined: bool) -> None:
    (tmp_path / "lib.agl").write_text('def greet() = shell("printf hello")\n')
    session = ReplSession(cwd=tmp_path)
    assert session.open() == ()
    if not combined:
        assert session.eval_entry("import lib").ok
    result = session.eval_entry(("import lib\n" if combined else "") + _OVERRIDE)
    assert result.ok, result.diagnostics
    result = session.eval_entry("let value: Custom::ShellResult = lib::greet()", check_only=True)
    assert result.ok, result.diagnostics
    session.reset()
    assert session.open() == ()
    assert session.eval_entry("import lib").ok
    assert session.eval_entry("let value: ShellResult = lib::greet()", check_only=True).ok


def test_ordinary_entries_reuse_checked_standard_library(monkeypatch: pytest.MonkeyPatch) -> None:
    session = ReplSession()
    assert session.open() == ()
    checked: list[ModuleId] = []
    original = typecheck_program._check_module_bodies

    def record(*args: object, module_id: ModuleId, **kwargs: object) -> object:
        checked.append(module_id)
        return original(*args, module_id=module_id, **kwargs)

    monkeypatch.setattr(typecheck_program, "_check_module_bodies", record)
    assert session.eval_entry("1 + 1").ok
    assert session.eval_entry("2 + 2").ok
    assert all(module.is_entry for module in checked)
