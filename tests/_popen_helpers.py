"""``subprocess.Popen`` replacements that expose or time what a started child's owner does."""

from __future__ import annotations

import io
import os
import signal
import subprocess
from collections.abc import Callable
from typing import IO, Any, Literal

import pytest

from tests._timeouts import DEADLOCK_TIMEOUT


class _InterruptingPipe(io.FileIO):
    """The parent's end of a pipe, whose first ``close`` sends this process a SIGINT first."""

    def __init__(self, pipe: IO[bytes]) -> None:
        super().__init__(os.dup(pipe.fileno()), "wb" if pipe.writable() else "rb")
        pipe.close()
        self._interrupted = False

    def close(self) -> None:
        if not self._interrupted:
            self._interrupted = True
            signal.raise_signal(signal.SIGINT)
        super().close()


def record_popen(
    monkeypatch: pytest.MonkeyPatch, *, interrupt_close_of: Literal["stdin", "stderr"] | None = None
) -> list[subprocess.Popen[bytes]]:
    """Record every child started from now on, in the returned list.

    The first close of each one's *interrupt_close_of* pipe is interrupted by a SIGINT.
    """
    started: list[subprocess.Popen[bytes]] = []

    class RecordedPopen(subprocess.Popen[bytes]):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            if interrupt_close_of == "stdin":
                assert self.stdin is not None
                self.stdin = _InterruptingPipe(self.stdin)
            elif interrupt_close_of == "stderr":
                assert self.stderr is not None
                self.stderr = _InterruptingPipe(self.stderr)
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", RecordedPopen)
    return started


def reap_once(monkeypatch: pytest.MonkeyPatch, exiting: Callable[[], bool]) -> None:
    """Let no check of a child started from now on miss its exit: once *exiting*, wait for it."""

    class ReapedPopen(subprocess.Popen[bytes]):
        def poll(self) -> int | None:
            return self.wait(timeout=DEADLOCK_TIMEOUT) if exiting() else super().poll()

    monkeypatch.setattr(subprocess, "Popen", ReapedPopen)
