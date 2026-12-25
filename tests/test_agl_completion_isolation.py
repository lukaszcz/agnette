"""Completion must not take ownership of its caller's children."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agnette.agl import completion
from tests.agl.isolated_runner import run_callable


@pytest.mark.parametrize("times_out", [False, True])
def test_completion_leaves_caller_children_alone(tmp_path: Path, times_out: bool) -> None:
    run_callable(_completion_leaves_caller_children_alone, tmp_path, {"times_out": times_out})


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
