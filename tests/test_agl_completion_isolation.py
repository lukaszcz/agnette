"""Completion must not take ownership of its caller's children."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agnette.agl import completion
from agnette.core.process import TerminationExit
from tests._completion_helpers import _Captured
from tests.agl.isolated_runner import run_callable


def test_capture_does_not_signal_recorded_unrelated_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "old.pid").write_text(str(os.getpid()))
    signals: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(sig))
    with _Captured(tmp_path):
        pass
    assert signal.SIGKILL not in signals


@pytest.mark.parametrize("times_out", [False, True])
def test_completion_leaves_caller_children_alone(tmp_path: Path, times_out: bool) -> None:
    run_callable(_completion_leaves_caller_children_alone, tmp_path, {"times_out": times_out})


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGKILL])
def test_completion_supervisor_interruption(tmp_path: Path, sig: signal.Signals) -> None:
    run_callable(_completion_supervisor_interruption, tmp_path, {"sig": sig.value})


def _completion_supervisor_interruption(tmp_path: Path, sig: int) -> None:
    def complete() -> bytes:
        os.kill(os.getppid(), sig)
        time.sleep(0.2)
        return b"[]"

    if sig == signal.SIGINT:
        with pytest.raises(KeyboardInterrupt):
            completion._in_child(complete)
    elif sig in (signal.SIGTERM, signal.SIGHUP):
        with pytest.raises(TerminationExit) as exc:
            completion._in_child(complete)
        assert exc.value.code == 128 + sig
    else:
        assert completion._in_child(complete) == []


def _completion_leaves_caller_children_alone(tmp_path: Path, times_out: bool) -> None:
    completion.TIME_LIMIT = 0.1 if times_out else 10.0

    def complete() -> bytes:
        if times_out:
            time.sleep(30)
        return b'["candidate"]'

    running = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    exited = subprocess.Popen([sys.executable, "-c", "raise SystemExit(42)"])
    try:
        # Observe exit without reaping: its status still belongs to the caller.
        os.waitid(os.P_PID, exited.pid, os.WEXITED | os.WNOWAIT)
        assert completion._in_child(complete) == ([] if times_out else ["candidate"])
        assert running.poll() is None
        assert exited.wait() == 42
    finally:
        running.kill()
        running.wait()
        exited.wait()
