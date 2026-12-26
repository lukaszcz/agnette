"""Returned static errors retain semantic data, not compilation frames."""

from __future__ import annotations

import tempfile
from pathlib import Path
from weakref import ref

import pytest

from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import IntValue

pytestmark = pytest.mark.usefixtures("no_cyclic_gc")


@pytest.mark.parametrize(
    "text",
    [
        "missing_name",
        'let value: int = "text"',
        "let =",
        "def same[T](x: T) -> T = x\nsame()",
        "(" * 3000 + "1" + ")" * 3000,
    ],
    ids=["scope", "type", "syntax", "binding", "nesting"],
)
def test_static_failure_data_does_not_keep_a_closed_session_alive(text: str) -> None:
    session = ReplSession(default_stdlib=False)
    owner = ref(session)
    session.open()
    result = session.eval_entry(text)
    assert not result.ok
    assert result.failure is not None
    diagnostics = result.failure.diagnostics()
    displayed = tuple(result.diagnostics)
    session.close()
    del session

    assert owner() is None
    assert result.failure.__traceback__ is None
    assert result.failure.diagnostics() == diagnostics
    assert tuple(result.diagnostics) == displayed


def test_successful_result_does_not_keep_a_closed_session_alive() -> None:
    session = ReplSession(default_stdlib=False)
    owner = ref(session)
    session.open()
    result = session.eval_entry("7")
    session.close()
    del session

    assert result.ok and result.value == IntValue(7)
    assert owner() is None


def test_retained_public_session_callback_keeps_its_context_alive() -> None:
    session = ReplSession(default_stdlib=False)
    owner = ref(session)
    session.open()
    callback = session.type_of
    del session

    assert owner() is not None
    assert callback("7") == "int"
    retained = owner()
    assert retained is not None
    retained.close()
    del callback, retained
    assert owner() is None


def test_reset_restores_debug_and_keeps_only_the_temp_paths_made_under_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os_temp = tmp_path / "os-temp"
    os_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(os_temp))
    session = ReplSession()
    owner = ref(session)
    assert session.open() == ()
    try:
        assert session.eval_entry("import std/config\nstd/config::debug := true").ok
        assert session.eval_entry("import std/fs\nfs::temp-file()").ok
        (kept,) = os_temp.iterdir()

        session.reset()
        assert list(os_temp.iterdir()) == [kept]
        assert session.eval_entry("import std/fs\nfs::temp-file()").ok
        assert len(list(os_temp.iterdir())) == 2
    finally:
        session.close()
    del session

    assert list(os_temp.iterdir()) == [kept]
    assert owner() is None


def test_static_failure_does_not_prevent_later_evaluation() -> None:
    session = ReplSession(default_stdlib=False)
    session.open()
    try:
        assert not session.eval_entry("missing_name").ok
        assert session.eval_entry("let value = 7").ok
        assert session.eval_entry("value").value == IntValue(7)
    finally:
        session.close()
