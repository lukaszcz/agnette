"""Forked processes confined to a directory of their own: the runner's tests and case labels."""

from __future__ import annotations

import json
import os
import signal
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict, cast

from agnette.agl.diagnostics import Diagnostic, RelatedDiagnostic
from agnette.agl.runtime.fork_participants import StdioFlushParticipant
from agnette.agl.runtime.processes import Disposition, ProcessHost
from agnette.core.cleanup import preserve_primary_error
from agnette.core.process import killing_descendants, terminating_signals_exit
from agnette.core.signals import held_signals
from agnette.core.std_streams import redirect_output

__all__ = ["OpenShow", "isolate_process", "show_isolated", "temporary_tree"]


class _NoteFields(TypedDict):
    message: str
    line: int
    column: int | None
    end_line: int | None
    end_column: int | None
    source_label: str | None


class _DiagnosticFields(TypedDict):
    message: str
    line: int | None
    column: int | None
    end_line: int | None
    end_column: int | None
    severity: Literal["error", "warning"]
    source_label: str | None
    related: tuple[RelatedDiagnostic, ...]
    warning_name: str | None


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
    redirect_output(output)
    # Python caches the temporary directory, so set its cache along with ``TMPDIR``.
    tempfile.tempdir = str(tmp)
    os.environ["TMPDIR"] = tempfile.tempdir
    os.environ["PWD"] = str(cwd)
    os.environ.pop("OLDPWD", None)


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

    One process shows the values in order, each within *timeout* seconds of the one before by
    that process's own account, so a delay in reading them does not count. If it ends or runs
    out of time, the current value gets ``None`` and a new process takes the values left.
    ``None`` also stands for every value left when setting up does not finish. The process
    must be single-threaded.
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
                scratch = tree / f"work-{len(texts)}"
                scratch.mkdir()
                report.touch()
                with report.open("rb") as records:
                    child = partial(_supervise_show, open_show, len(texts), count, scratch, report)
                    info = host.fork(child, ())
                    reader = _RecordReader(count - len(texts), timeout)
                    while True:
                        now = time.monotonic()
                        settled = host.settle_any([info.id], min(reader.deadline, now + 0.02))
                        now = time.monotonic()
                        reader.read(records)
                        if settled is not None or now >= reader.deadline:
                            break
                    # Read before terminating: what a terminated process still shows is no result.
                    host.terminate(info.id)
                if reader.diagnostics is None:
                    break
                diagnostics = reader.diagnostics
                if diagnostics:
                    break
                texts.extend(reader.shown)
                if len(texts) < count:
                    texts.append(None)
    texts.extend([None] * (count - len(texts)))
    return tuple(texts), diagnostics


def _supervise_show(open_show: OpenShow, start: int, count: int, tree: Path, report: Path) -> bytes:
    """Adopt and clean the showing process's descendants without touching the caller's children."""
    with terminating_signals_exit(), killing_descendants():
        pid = os.fork()
        if pid == 0:
            try:
                _show_from(open_show, start, count, tree, report)
            finally:
                os._exit(0)
        os.waitpid(pid, 0)
    return b""


def _show_from(open_show: OpenShow, start: int, count: int, tree: Path, report: Path) -> bytes:
    """In the forked process, write to *report* the set-up diagnostics, then each text."""
    isolate_process(tree.parent / "output", tmp=tree, cwd=Path.cwd())
    with report.open("wb") as out, open_show() as (diagnostics, show):
        os.chdir(tree)
        os.environ["PWD"] = str(tree)
        _write_record(out, [cast("dict[str, object]", asdict(d)) for d in diagnostics])
        if not diagnostics:
            for index in range(start, count):
                scratch = tree.parent / f"label-{index}"
                scratch.mkdir(exist_ok=True)
                tempfile.tempdir = str(scratch)
                os.environ["TMPDIR"] = str(scratch)
                os.chdir(scratch)
                os.environ["PWD"] = str(scratch)
                _write_record(out, show(index))
    return b""


def _write_record(out: BinaryIO, value: object) -> None:
    """Append *value* and the time it was ready."""
    record = [time.monotonic(), value]
    out.write(json.dumps(record, ensure_ascii=True).encode("ascii") + b"\n")
    out.flush()


def _diagnostic(value: object) -> Diagnostic:
    if not isinstance(value, dict):
        raise ValueError
    fields = cast("dict[str, object]", value)
    if set(fields) != {
        "message",
        "line",
        "column",
        "end_line",
        "end_column",
        "severity",
        "source_label",
        "related",
        "warning_name",
    }:
        raise ValueError
    if not isinstance(fields["message"], str) or fields["severity"] not in ("error", "warning"):
        raise ValueError
    for name in ("line", "column", "end_line", "end_column"):
        if fields[name] is not None and type(fields[name]) is not int:
            raise ValueError
    for name in ("source_label", "warning_name"):
        if fields[name] is not None and not isinstance(fields[name], str):
            raise ValueError
    related = fields["related"]
    if not isinstance(related, list):
        raise ValueError
    notes = []
    for item in cast("list[object]", related):
        if not isinstance(item, dict):
            raise ValueError
        note = cast("dict[str, object]", item)
        if set(note) != {
            "message",
            "line",
            "column",
            "end_line",
            "end_column",
            "source_label",
        }:
            raise ValueError
        if not isinstance(note["message"], str) or type(note["line"]) is not int:
            raise ValueError
        if any(
            note[n] is not None and type(note[n]) is not int
            for n in ("column", "end_line", "end_column")
        ):
            raise ValueError
        if note["source_label"] is not None and not isinstance(note["source_label"], str):
            raise ValueError
        notes.append(RelatedDiagnostic(**cast(_NoteFields, note)))
    fields["related"] = tuple(notes)
    return Diagnostic(**cast(_DiagnosticFields, fields))


class _RecordReader:
    """Consume complete records once, retaining a partial line between polls.

    The first record must be ready within *timeout* seconds from now, and each other one
    within as many of the one before; nothing is read from one that is late.
    """

    def __init__(self, limit: int, timeout: float) -> None:
        self.limit = limit
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        self.diagnostics: tuple[Diagnostic, ...] | None = None
        self.shown: list[str] = []
        self.partial = bytearray()
        self.invalid = False

    def read(self, report: BinaryIO) -> None:
        while not self.invalid and len(self.shown) < self.limit:
            chunk = report.readline()
            self.partial.extend(chunk)
            if not chunk.endswith(b"\n"):
                break
            line = bytes(self.partial)
            self.partial.clear()
            try:
                ready, value = cast("list[object]", json.loads(line))
                # Not a number is never in time.
                if not isinstance(ready, (int, float)) or not ready <= self.deadline:
                    self.invalid = True
                    break
                self.deadline = ready + self.timeout
                if self.diagnostics is None:
                    if not isinstance(value, list):
                        self.invalid = True
                    else:
                        self.diagnostics = tuple(_diagnostic(item) for item in value)
                elif isinstance(value, str):
                    self.shown.append(value)
                else:
                    self.invalid = True
            except (TypeError, ValueError, UnicodeDecodeError, RecursionError):
                self.invalid = True
