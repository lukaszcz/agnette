"""A REPL session never reuses a library module whose dependencies have changed."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.agl.modules.ids import ModuleId
from agnette.agl.repl import ReplSession
from agnette.agl.repl import session as repl_session
from agnette.agl.semantics.values import IntValue
from agnette.agl.typecheck import program as typecheck_program


@pytest.fixture(autouse=True)
def fresh_library_image() -> None:
    """Sessions here build their own library image, not one outliving an earlier test's caches."""
    repl_session._bootstrap_cache.clear()


_CHAIN = {
    "lib2": "import lib\ndef g() -> int = lib::f()\n",
    "lib3": "import lib2\ndef h() -> int = lib2::g()\n",
}

# Each case: the module using ``lib``, then versions of ``lib`` with what ``g()`` returns.
_CHANGES = {
    "body": (
        _CHAIN["lib2"],
        [("def f() -> int = 1\n", 1), ("def f() -> int = 1 + 1\n", 2)],
    ),
    "signature": (
        "import lib\ndef g() -> int = lib::f(1)\n",
        [
            ("def f(n: int) -> int = n\n", 1),
            ("def f(n: int, m: int = 5) -> int = n + m\n", 6),
        ],
    ),
    "type": (
        "import lib\ndef g() -> int = lib::make().value\n",
        [
            (
                "record R\n  value: int\ndef make() -> R = R(value = 1)\n",
                1,
            ),
            (
                "record R\n  other: text\n  value: int\n"
                'def make() -> R = R(other = "", value = 2)\n',
                2,
            ),
        ],
    ),
    "instance": (
        "import lib::*\ndef g() -> int = Size::size(Box())\n",
        [
            (
                "trait Size[A]\n  def size(self) -> int\nrecord Box\n"
                f"instance Size[Box]\n  def size(self) -> int = {n}\n",
                n,
            )
            for n in (1, 2)
        ],
    ),
}


def _open_session(root: Path) -> ReplSession:
    session = ReplSession(cwd=root)
    assert session.open() == ()
    return session


def _write(root: Path, **modules: str) -> None:
    for name, source in modules.items():
        (root / f"{name}.agl").write_text(source)


def _call(session: ReplSession, module: str, function: str) -> int:
    result = session.eval_entry(f"import {module}::*\n{function}()")
    assert result.ok, result.diagnostics
    assert isinstance(result.value, IntValue)
    return result.value.value


def _checked_modules(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the name of every module whose bodies are checked from here on."""
    checked: list[str] = []
    original = typecheck_program._check_module_bodies

    def recording(*args: object, module_id: ModuleId, **kwargs: object) -> object:
        checked.append(module_id.segments[0])
        return original(*args, module_id=module_id, **kwargs)

    monkeypatch.setattr(typecheck_program, "_check_module_bodies", recording)
    return checked


@pytest.mark.parametrize("change", _CHANGES)
def test_a_reset_session_sees_a_changed_dependency(tmp_path: Path, change: str) -> None:
    user, versions = _CHANGES[change]
    session = _open_session(tmp_path)
    for source, expected in (*versions, versions[0]):
        _write(tmp_path, lib=source, lib2=user)
        session.reset()

        assert _call(session, "lib2", "g") == expected


def test_reloading_keeps_repl_and_library_error_locations_distinct(tmp_path: Path) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", **_CHAIN)
    session = _open_session(tmp_path)
    assert _call(session, "lib2", "g") == 1
    _write(tmp_path, lib="def f() -> int = 1 + 1\n")
    session.reset()
    assert _call(session, "lib2", "g") == 2
    _write(
        tmp_path,
        lib='exception Boom\ndef f() -> int = raise Boom(message = "failed")\n',
    )
    session.reset()

    result = session.eval_entry("import lib2::*\ng()")

    assert result.error is not None
    assert result.error.source == str(tmp_path / "lib.agl")


def test_a_reset_session_sees_a_change_behind_a_chain_of_imports(tmp_path: Path) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", **_CHAIN)
    session = _open_session(tmp_path)
    assert _call(session, "lib3", "h") == 1
    _write(tmp_path, lib="def f() -> int = 2\n")
    session.reset()

    assert _call(session, "lib3", "h") == 2


def test_a_reset_session_sees_a_change_in_an_import_cycle(tmp_path: Path) -> None:
    a = "import b\ndef one() -> int = %s\ndef both() -> int = one() + b::two()\n"
    _write(
        tmp_path,
        a=a % 1,
        b="import a\ndef two() -> int = 10\ndef back() -> int = a::one()\n",
        c="import a\ndef g() -> int = a::both()\n",
    )
    session = _open_session(tmp_path)
    assert _call(session, "c", "g") == 11
    _write(tmp_path, a=a % 2)
    session.reset()

    assert _call(session, "c", "g") == 12


def test_a_reset_session_rejects_a_dependency_that_no_longer_fits(tmp_path: Path) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", **_CHAIN)
    session = _open_session(tmp_path)
    assert _call(session, "lib3", "h") == 1
    _write(tmp_path, lib='def f() -> text = ""\n')
    session.reset()

    assert not session.eval_entry("import lib3").ok


def test_a_reset_session_notices_a_deleted_and_restored_dependency(tmp_path: Path) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", **_CHAIN)
    session = _open_session(tmp_path)
    assert _call(session, "lib3", "h") == 1
    (tmp_path / "lib.agl").unlink()
    session.reset()
    assert not session.eval_entry("import lib3").ok
    _write(tmp_path, lib="def f() -> int = 1\n")
    session.reset()

    assert _call(session, "lib3", "h") == 1


def _load(session: ReplSession, root: Path) -> None:
    (root / "script.agl").write_text("import lib3::*\nh()\n")
    results = session.load_file(root / "script.agl")
    assert all(result.ok for result in results), results
    assert results[-1].value == IntValue(2)


@pytest.mark.parametrize(
    "use",
    [lambda session, root: None, _load],
    ids=["import", "load"],
)
def test_a_change_before_a_module_is_first_run_is_seen_without_reset(
    tmp_path: Path, use: Callable[[ReplSession, Path], None]
) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", **_CHAIN)
    session = _open_session(tmp_path)
    # Checked but never run, so the session does not keep the modules loaded.
    assert session.eval_entry("import lib3", check_only=True).ok
    _write(tmp_path, lib="def f() -> int = 2\n")

    use(session, tmp_path)

    assert _call(session, "lib3", "h") == 2


@pytest.mark.parametrize("reset", [False, True], ids=["same_session", "after_reset"])
def test_unchanged_dependencies_are_not_checked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reset: bool
) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", other="def o() -> int = 3\n", **_CHAIN)
    session = _open_session(tmp_path)
    assert _call(session, "lib3", "h") == 1
    assert _call(session, "other", "o") == 3
    if reset:
        session.reset()
    checked = _checked_modules(monkeypatch)

    assert _call(session, "lib3", "h") == 1
    assert _call(session, "other", "o") == 3
    assert not {"lib", "lib2", "lib3", "other"} & set(checked)


def test_only_the_dependents_of_a_changed_module_are_checked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", other="def o() -> int = 3\n", **_CHAIN)
    session = _open_session(tmp_path)
    assert _call(session, "lib3", "h") == 1
    assert _call(session, "other", "o") == 3
    _write(tmp_path, lib="def f() -> int = 2\n")
    session.reset()
    checked = _checked_modules(monkeypatch)

    assert _call(session, "other", "o") == 3
    assert _call(session, "lib3", "h") == 2
    assert {"lib", "lib2", "lib3"} <= set(checked)
    assert "other" not in checked
