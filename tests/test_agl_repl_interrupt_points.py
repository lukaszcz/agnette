"""Ctrl-C at many points of a REPL import leaves its libraries importable and consistent."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Iterator
from pathlib import Path
from types import CodeType, SimpleNamespace

import pytest

from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import BoolValue, IntValue
from tests._agl_helpers import eval_ok, repl_session, repl_session_with_root
from tests._repl_helpers import loop_output

_CONSTANTS = 200
_TOOL = 4


@contextlib.contextmanager
def _ctrl_c(
    monkeypatch: pytest.MonkeyPatch, after: int | None, *, started: bool = False
) -> Iterator[list[int]]:
    """Raise Ctrl-C once *after* lines have run since a companion called ``interrupts.start``.

    Yields the lines run up to ``interrupts.stop``. With *started*, count from the start of
    the block to its end.
    """
    lines = [0]
    monitoring = sys.monitoring

    def stop() -> None:
        monitoring.set_events(_TOOL, monitoring.events.NO_EVENTS)

    def count(_code: CodeType, _line: int) -> None:
        lines[0] += 1
        if lines[0] == after:
            stop()
            raise KeyboardInterrupt

    def start() -> None:
        monitoring.set_events(_TOOL, monitoring.events.LINE)

    monkeypatch.setitem(sys.modules, "interrupts", SimpleNamespace(start=start, stop=stop))
    monitoring.use_tool_id(_TOOL, "ctrl-c")
    monitoring.register_callback(_TOOL, monitoring.events.LINE, count)
    if started:
        start()
    try:
        yield lines
    finally:
        stop()
        monitoring.free_tool_id(_TOOL)


def _library(root: Path) -> None:
    """Two libraries importing each other, the second with many constants."""
    root.mkdir()
    (root / "first.agl").write_text(
        "import second\nextern def stop() -> unit\nlet one = 1\n"
        "def make() -> second::Item = second::Item(1)\n"
    )
    (root / "first.py").write_text(
        "import interrupts\n\ndef stop():\n    interrupts.stop()\n\ninterrupts.start()\n"
    )
    constants = "".join(f"let c{n} = Item({n})\n" for n in range(_CONSTANTS))
    (root / "second.agl").write_text(f"import first\nrecord Item\n  value: int\n{constants}")


_IMPORT = "import first\nimport second\nfirst::stop()"


@pytest.mark.own_thread
def test_an_import_interrupted_anywhere_can_be_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first import also fills caches, so the second tells how long the later ones are.
    for whole in ("first", "second"):
        _library(tmp_path / whole)
        with _ctrl_c(monkeypatch, None) as lines:
            eval_ok(repl_session_with_root(tmp_path / whole, default_stdlib=False), _IMPORT)
    assert lines[0] > _CONSTANTS

    for tenth in range(1, 10):
        root = tmp_path / f"at-{tenth}"
        _library(root)
        session = repl_session_with_root(root, default_stdlib=False)
        with _ctrl_c(monkeypatch, lines[0] * tenth // 10):
            assert not session.eval_entry(_IMPORT).ok

        with _ctrl_c(monkeypatch, None):
            eval_ok(session, _IMPORT)
        assert eval_ok(session, "first::make() == second::c1").value == BoolValue(True)
        last = f"first::one + second::c{_CONSTANTS - 1}.value"
        assert eval_ok(session, last).value == IntValue(_CONSTANTS)


@pytest.mark.own_thread
def test_an_entry_interrupted_while_it_compiles_does_nothing_and_can_be_repeated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = "count := count + 1\nrecord R\n  b: int\nlet new = R(2)\ndef get() -> int = new.b"

    def opened() -> ReplSession:
        session = repl_session(default_stdlib=False)
        eval_ok(session, "record R\n  a: int\nlet old = R(1)\nvar count = 0")
        return session

    for session in (opened(), opened()):
        with _ctrl_c(monkeypatch, None, started=True) as lines:
            eval_ok(session, entry)

    for tenth in range(1, 9):
        session = opened()
        with _ctrl_c(monkeypatch, lines[0] * tenth // 10, started=True):
            interrupted = session.eval_entry(entry)
        assert not interrupted.ok and interrupted.diagnostics
        assert loop_output(session, "count", "R(3).a", "new")[:2] == ["0", "3"]

        assert loop_output(session, entry, "get() + old.a + count") == ["get declared", "4"]


def test_ctrl_c_while_a_companion_is_imported_only_aborts_its_entry(
    tmp_path: Path,
) -> None:
    """The interrupted entry declares nothing, and a loaded file stops at it."""
    interrupted = tmp_path / "interrupted"
    (tmp_path / "slow.agl").write_text("extern def one() -> int\n")
    (tmp_path / "slow.py").write_text(
        f"import pathlib\nmarker = pathlib.Path({str(interrupted)!r})\n"
        "if not marker.exists():\n    marker.touch()\n    raise KeyboardInterrupt\n\n"
        "def one():\n    return 1\n"
    )
    source = tmp_path / "load.agl"
    source.write_text("var kept = 5\nimport slow\nlet skipped = 6\n")
    session = repl_session_with_root(tmp_path, default_stdlib=False)

    output = loop_output(
        session, f":load {source}", "kept := kept + 1", "kept", "skipped", "slow::one()"
    )

    assert interrupted.exists()
    assert output[0].startswith("kept : int = 5\n")
    assert output[1] == "6"
    assert "skipped" in output[2]
    assert len(output) == 4
    assert loop_output(session, "import slow", "slow::one() + kept") == ["7"]
