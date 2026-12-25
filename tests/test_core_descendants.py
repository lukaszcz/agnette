"""Killing what a block of work left running."""

from __future__ import annotations

import ctypes
import os
import subprocess

import pytest

from agnette.core import process
from agnette.core.process import killing_descendants

_SLEEPER = ["sleep", "60"]


def test_every_child_is_killed() -> None:
    before = subprocess.Popen(_SLEEPER)
    with killing_descendants():
        inside = subprocess.Popen(_SLEEPER, start_new_session=True)

    # Killed and reaped: the processes are gone.
    for child in (before, inside):
        with pytest.raises(ProcessLookupError):
            os.kill(child.pid, 0)
        child.wait()


def test_the_adopting_of_orphans_is_left_as_it_was() -> None:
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


def test_giving_up_on_a_process_that_cannot_be_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(pid: int, signal_number: int) -> None:
        raise PermissionError(pid)

    monkeypatch.setattr(process, "_DESCENDANT_KILL_WAIT", 0.05)
    with monkeypatch.context() as patched:
        with killing_descendants():
            survivor = subprocess.Popen(_SLEEPER)
            patched.setattr(os, "kill", refuse)

    assert survivor.poll() is None
    survivor.kill()
    survivor.wait()
