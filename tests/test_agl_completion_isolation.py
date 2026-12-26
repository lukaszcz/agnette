"""Completion must not take ownership of its caller's children."""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path

import pytest
from typer._completion_classes import ZshComplete
from typer.main import get_command

from agnette.agl import completion
from agnette.agm.cli import app
from tests._completion_helpers import _Captured, _count_the_limit_from, lay_out
from tests._timeouts import DEADLOCK_TIMEOUT, OUTLIVES_DEADLOCK
from tests.agl.isolated_runner import run_callable

_PROGRAM = """\
record Branch
  name: text

extern def names(prefix: text) -> array[text]

instance Complete[Branch]
  def completions(prefix) = names(prefix)

program def main(@arg-named branch: Branch = Branch("x")) -> unit = ()
"""

_COMPANION = f"""\
import os
import pathlib
import time

from agl import array


def names(prefix):
    if prefix == "slow":
        pathlib.Path("ready").write_text("ready\\n")
        time.sleep({OUTLIVES_DEADLOCK})
    if prefix.isdigit():
        os.kill(os.getppid(), int(prefix))
        time.sleep({OUTLIVES_DEADLOCK})
    return array(["candidate"])
"""


def test_capture_does_not_signal_recorded_unrelated_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "old.pid").write_text(str(os.getpid()))
    signals: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(sig))
    with _Captured(tmp_path):
        pass
    assert signal.SIGKILL not in signals


def _complete(workdir: Path, prefix: str) -> list[object]:
    """Complete *prefix* as a shell asks for it; return the candidates, or how it ends instead."""
    os.environ.update(lay_out(workdir, {"prog.agl": _PROGRAM, "prog.py": _COMPANION}, {}))
    os.chdir(workdir)
    completion.TIME_LIMIT = DEADLOCK_TIMEOUT
    shell = ZshComplete(get_command(app), {}, "agm", "_AGM_COMPLETE")
    try:
        offered = shell.get_completions(["exec", "prog.agl", "--branch"], prefix)
    except SystemExit as ended:
        return [ended.code]
    except KeyboardInterrupt:
        return ["interrupted"]
    return [item.value for item in offered]


@pytest.mark.parametrize(
    ("sig", "result"),
    [
        (signal.SIGINT, ["interrupted"]),
        (signal.SIGTERM, [128 + signal.SIGTERM]),
        (signal.SIGHUP, [128 + signal.SIGHUP]),
        # What dies of it was only a part of the completion, which then offers nothing.
        (signal.SIGKILL, []),
    ],
)
def test_a_signal_to_the_parent_of_a_completer_ends_the_completion(
    tmp_path: Path, sig: signal.Signals, result: list[object]
) -> None:
    ended = run_callable(_complete, tmp_path, {"prefix": str(int(sig))})

    assert (ended.value, ended.stdout) == (result, "")


def _complete_beside_children(workdir: Path, prefix: str) -> dict[str, object]:
    """Complete *prefix* in a process that has children: one running, one ended but not reaped."""
    if prefix == "slow":
        _count_the_limit_from(workdir / "ready", DEADLOCK_TIMEOUT)
    running = subprocess.Popen(["sleep", str(OUTLIVES_DEADLOCK)])
    exited = subprocess.Popen(["sh", "-c", "exit 42"])
    try:
        # Observe exit without reaping: its status still belongs to the caller.
        os.waitid(os.P_PID, exited.pid, os.WEXITED | os.WNOWAIT)
        return {
            "offered": _complete(workdir, prefix),
            "running": running.poll() is None,
            "exited": exited.wait(),
        }
    finally:
        running.kill()
        running.wait()
        exited.wait()


@pytest.mark.parametrize(("prefix", "offered"), [("", ["candidate"]), ("slow", [])])
def test_completion_leaves_the_callers_children_alone(
    tmp_path: Path, prefix: str, offered: list[str]
) -> None:
    ended = run_callable(_complete_beside_children, tmp_path, {"prefix": prefix})

    assert ended.value == {"offered": offered, "running": True, "exited": 42}
