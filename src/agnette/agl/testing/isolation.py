"""Forked processes confined to a directory of their own: the runner's tests and case labels."""

from __future__ import annotations

import io
import os
import pickle
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import BinaryIO, cast

from agnette.agl.diagnostics import Diagnostic
from agnette.agl.runtime.fork_participants import StdioFlushParticipant
from agnette.agl.runtime.processes import Disposition, ProcessHost
from agnette.core.cleanup import preserve_primary_error
from agnette.core.process import terminating_signals_exit
from agnette.core.signals import held_signals

__all__ = ["OpenShow", "isolate_process", "show_isolated", "temporary_tree"]

# How long a process showing case labels has to end after SIGTERM.
_LABEL_GRACE = 1.0

# Prepares to show: the diagnostics preventing it, and the text of the value at an index.
type OpenShow = Callable[
    [], AbstractContextManager[tuple[Sequence[Diagnostic], Callable[[int], str]]]
]


def isolate_process(output: Path, *, tmp: Path, cwd: Path) -> None:
    """Confine this forked process: its output to the end of *output*, temporaries to *tmp*.

    The environment names *cwd* as the working directory; changing to it is the caller's.
    """
    sink = os.open(output, os.O_WRONLY | os.O_APPEND)
    os.dup2(sink, 1)
    os.dup2(sink, 2)
    os.close(sink)
    sys.stdout = _write_through(1, "strict")
    sys.stderr = _write_through(2, "backslashreplace")
    # Python caches the temporary directory, so set its cache along with ``TMPDIR``.
    tempfile.tempdir = str(tmp)
    os.environ["TMPDIR"] = tempfile.tempdir
    os.environ["PWD"] = str(cwd)
    os.environ.pop("OLDPWD", None)


def _write_through(fd: int, errors: str) -> io.TextIOWrapper:
    """A text stream that holds nothing back: it keeps order with subprocesses, and survives."""
    raw = io.FileIO(fd, "w", closefd=False)
    return io.TextIOWrapper(raw, encoding="utf-8", errors=errors, write_through=True)


@contextmanager
def temporary_tree() -> Iterator[Path]:
    """A new directory, removed on exit as far as it can be; no signal parts either step."""
    with held_signals() as unheld:
        tree = tempfile.TemporaryDirectory(prefix="agm-test-", ignore_cleanup_errors=True)
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, unheld)
            yield Path(tree.name).resolve()
        finally:
            with held_signals():
                tree.cleanup()


def show_isolated(
    open_show: OpenShow, count: int, timeout: float
) -> tuple[tuple[str | None, ...], tuple[Diagnostic, ...]]:
    """Show *count* values in forked processes: their texts, and the set-up diagnostics.

    One process shows the values in order within *timeout* seconds. A value at which it
    ends or runs out of time having shown nothing gets ``None``; a new process takes
    the values left, so each has *timeout* to itself before being given up. ``None``
    also stands for every value left when setting up does not finish. The process must be
    single-threaded.
    """
    texts: list[str | None] = []
    diagnostics: tuple[Diagnostic, ...] = ()
    with terminating_signals_exit(), temporary_tree() as tree:
        host = ProcessHost(grace=_LABEL_GRACE)
        host.register(StdioFlushParticipant())
        with preserve_primary_error(
            partial(host.end, Disposition.TERMINATE), label="case label process cleanup"
        ):
            (tree / "output").touch()
            while len(texts) < count:
                report = tree / f"shown-{len(texts)}"
                report.touch()
                child = partial(_show_from, open_show, len(texts), count, tree, report)
                info = host.fork(child, ())
                host.settle_any([info.id], time.monotonic() + timeout)
                # Read before terminating: what a terminated process still shows is no result.
                records = _read_records(report)
                host.terminate(info.id)
                if not records:
                    break
                diagnostics = cast("tuple[Diagnostic, ...]", records[0])
                if diagnostics:
                    break
                texts.extend(cast("list[str]", records[1:]) or [None])
    texts.extend([None] * (count - len(texts)))
    return tuple(texts), diagnostics


def _show_from(open_show: OpenShow, start: int, count: int, tree: Path, report: Path) -> bytes:
    """In the forked process, write to *report* the set-up diagnostics, then each text."""
    isolate_process(tree / "output", tmp=tree, cwd=tree)
    os.chdir(tree)
    with report.open("wb") as out, open_show() as (diagnostics, show):
        _write_record(out, tuple(diagnostics))
        if not diagnostics:
            for index in range(start, count):
                _write_record(out, show(index))
    return b""


def _write_record(out: BinaryIO, value: object) -> None:
    pickle.dump(value, out)
    out.flush()


def _read_records(report: Path) -> list[object]:
    """The complete records written to *report* so far."""
    stream = io.BytesIO(report.read_bytes())
    records: list[object] = []
    with suppress(EOFError, pickle.UnpicklingError):
        while True:
            records.append(cast(object, pickle.load(stream)))
    return records
