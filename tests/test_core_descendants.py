"""Killing what a block of work left running."""

from __future__ import annotations

import ctypes
import errno
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agnette.core import process
from agnette.core.process import killing_descendants
from tests._timeouts import OUTLIVES_DEADLOCK
from tests.agl.isolated_runner import run_callable

_SLEEPER = ["sleep", "60"]


def test_every_child_is_killed(tmp_path: Path) -> None:
    # The cleanup must not reach pytest's own children, including its zygote.
    unrelated = subprocess.Popen(_SLEEPER)
    try:
        run_callable(_every_child_is_killed, tmp_path)
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait()


def _every_child_is_killed(tmp_path: Path) -> None:
    def start(*, new_session: bool = False) -> subprocess.Popen[str]:
        child = subprocess.Popen(
            [sys.executable, "-u", "-c", "import signal; print('ready'); signal.pause()"],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=new_session,
        )
        assert child.stdout is not None
        assert child.stdout.readline() == "ready\n"
        child.stdout.close()
        return child

    statuses: dict[int, int] = {}
    waitpid = os.waitpid

    def record_wait(pid: int, options: int) -> tuple[int, int]:
        waited, status = waitpid(pid, options)
        if waited:
            statuses[waited] = status
        return waited, status

    before = start()
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(os, "waitpid", record_wait)
        with killing_descendants():
            inside = start(new_session=True)

    for child in (before, inside):
        assert os.waitstatus_to_exitcode(statuses[child.pid]) == -signal.SIGKILL
        with pytest.raises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
        child.wait()


def test_a_slow_first_scan_does_not_skip_descendant_cleanup(tmp_path: Path) -> None:
    run_callable(_a_slow_first_scan_does_not_skip_descendant_cleanup, tmp_path)


def _a_slow_first_scan_does_not_skip_descendant_cleanup(tmp_path: Path) -> None:
    now = 0.0
    scan = process._own_children

    def find_children() -> list[int]:
        nonlocal now
        now = 10.0
        return scan()

    with subprocess.Popen(["sleep", str(OUTLIVES_DEADLOCK)]) as child:
        try:
            with pytest.MonkeyPatch.context() as patched:
                patched.setattr(
                    process, "time", SimpleNamespace(monotonic=lambda: now, sleep=time.sleep)
                )
                patched.setattr(process, "_own_children", find_children)
                with killing_descendants():
                    pass

            with pytest.raises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)
        finally:
            if child.poll() is None:
                child.kill()


def test_the_adopting_of_orphans_is_left_as_it_was(tmp_path: Path) -> None:
    run_callable(_the_adopting_of_orphans_is_left_as_it_was, tmp_path)


def _the_adopting_of_orphans_is_left_as_it_was(tmp_path: Path) -> None:
    with killing_descendants():
        with killing_descendants():
            pass
        adopting = _adopts_orphans()

    assert adopting
    assert not _adopts_orphans()


def _adopts_orphans() -> bool:
    flag = ctypes.c_int()
    ctypes.CDLL(None).prctl(37, ctypes.byref(flag), 0, 0, 0)  # PR_GET_CHILD_SUBREAPER
    return bool(flag.value)


@pytest.mark.parametrize("failed_option", [36, 37])
def test_subreaper_failure_is_reported(monkeypatch: pytest.MonkeyPatch, failed_option: int) -> None:
    class Libc:
        def prctl(self, option: int, *args: object) -> int:
            if option == failed_option:
                ctypes.set_errno(errno.EPERM)
                return -1
            return 0

    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: Libc())
    with pytest.raises(OSError) as error, killing_descendants():
        pytest.fail("must not run without confirmed subreaper configuration")
    assert error.value.errno == errno.EPERM


def test_giving_up_on_a_process_that_cannot_be_killed(tmp_path: Path) -> None:
    run_callable(_giving_up_on_a_process_that_cannot_be_killed, tmp_path)


def _giving_up_on_a_process_that_cannot_be_killed(tmp_path: Path) -> None:
    def refuse(pid: int, signal_number: int) -> None:
        raise PermissionError(pid)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(process, "_DESCENDANT_KILL_WAIT", 0.05)
        with killing_descendants():
            survivor = subprocess.Popen(_SLEEPER)
            patched.setattr(os, "kill", refuse)

    try:
        assert survivor.poll() is None
    finally:
        survivor.kill()
        survivor.wait()
