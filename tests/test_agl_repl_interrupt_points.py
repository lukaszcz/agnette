"""Ctrl-C at many points of a REPL import leaves its libraries importable and consistent."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Iterator
from pathlib import Path
from types import CodeType, SimpleNamespace

import pytest

from agnette.agl.semantics.values import BoolValue, IntValue
from tests._agl_helpers import eval_ok, repl_session_with_root

_CONSTANTS = 200
_TOOL = 4


@contextlib.contextmanager
def _ctrl_c(monkeypatch: pytest.MonkeyPatch, after: int | None) -> Iterator[list[int]]:
    """Raise Ctrl-C once *after* lines have run since a companion called ``interrupts.start``.

    Yields the lines run up to ``interrupts.stop``.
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
    try:
        yield lines
    finally:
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
        # The session reports an interrupt of the running entry; the loop, any other.
        with contextlib.suppress(KeyboardInterrupt), _ctrl_c(monkeypatch, lines[0] * tenth // 10):
            assert not session.eval_entry(_IMPORT).ok

        with _ctrl_c(monkeypatch, None):
            eval_ok(session, _IMPORT)
        assert eval_ok(session, "first::make() == second::c1").value == BoolValue(True)
        last = f"first::one + second::c{_CONSTANTS - 1}.value"
        assert eval_ok(session, last).value == IntValue(_CONSTANTS)
