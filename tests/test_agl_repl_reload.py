"""A REPL session never reuses a library module whose dependencies have changed."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import ArrayValue, IntValue
from tests._agl_helpers import eval_ok, repl_session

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
    "layout": (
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


def _write(root: Path, **modules: str) -> None:
    for name, source in modules.items():
        (root / f"{name}.agl").write_text(source)


def _call(session: ReplSession, module: str, function: str) -> int:
    result = session.eval_entry(f"import {module}::*\n{function}()")
    assert result.ok, result.diagnostics
    assert isinstance(result.value, IntValue)
    return result.value.value


def test_a_reset_session_sees_a_changed_dependency(tmp_path: Path) -> None:
    session = repl_session(cwd=tmp_path, default_stdlib=False)
    for step in (0, 1, 0):
        for change, (user, versions) in _CHANGES.items():
            _write(
                tmp_path,
                **{
                    f"lib-{change}": versions[step][0],
                    f"use-{change}": user.replace("lib", f"lib-{change}"),
                },
            )
        session.reset()

        imports = "".join(f"import use-{change}\n" for change in _CHANGES)
        calls = ", ".join(f"use-{change}::g()" for change in _CHANGES)
        returned = eval_ok(session, f"{imports}[{calls}]").value
        expected = [IntValue(versions[step][1]) for _, versions in _CHANGES.values()]
        assert returned == ArrayValue(expected)


def test_reloading_keeps_repl_and_library_error_locations_distinct(tmp_path: Path) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", **_CHAIN)
    session = repl_session(cwd=tmp_path)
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
    session = repl_session(cwd=tmp_path, default_stdlib=False)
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
    session = repl_session(cwd=tmp_path, default_stdlib=False)
    assert _call(session, "c", "g") == 11
    _write(tmp_path, a=a % 2)
    session.reset()

    assert _call(session, "c", "g") == 12


def test_a_reset_session_rejects_a_dependency_that_no_longer_fits(tmp_path: Path) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", **_CHAIN)
    session = repl_session(cwd=tmp_path, default_stdlib=False)
    assert _call(session, "lib3", "h") == 1
    _write(tmp_path, lib='def f() -> text = ""\n')
    session.reset()

    assert not session.eval_entry("import lib3").ok


def test_a_reset_session_notices_a_deleted_and_restored_dependency(tmp_path: Path) -> None:
    _write(tmp_path, lib="def f() -> int = 1\n", **_CHAIN)
    session = repl_session(cwd=tmp_path, default_stdlib=False)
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
    session = repl_session(cwd=tmp_path, default_stdlib=False)
    # Checked but never run, so the session does not keep the modules loaded.
    assert session.eval_entry("import lib3", check_only=True).ok
    _write(tmp_path, lib="def f() -> int = 2\n")

    use(session, tmp_path)

    assert _call(session, "lib3", "h") == 2
