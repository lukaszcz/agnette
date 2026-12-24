"""Compiling the files of a test run and running the selected tests, one process each.

A host resolves the targets (:mod:`~agnette.agl.testing.selection`), compiles their files
(:func:`compile_tests`), then runs the selected tests (:func:`run_tests`). Each test is a
forked child of this process, which therefore stays single-threaded and loads no companion.

A test's files live in a directory of its own: ``work/`` (its working directory) and
``tmp/`` (its ``TMPDIR``), and outside both, its captured output and the logs of its
:class:`~agnette.agl.runtime.test_context.TestContext`.
"""

from __future__ import annotations

import io
import os
import signal
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import Enum
from functools import partial
from pathlib import Path

from agnette.agl.diagnostics import Diagnostic, format_diagnostic
from agnette.agl.pipeline import (
    DiscoveredSuite,
    ParsedEntry,
    PipelineDriver,
    PreparedProgram,
    RunResult,
)
from agnette.agl.runtime.effect_policy import Refusal, read_refusals
from agnette.agl.runtime.engine_config import engine_default_settings
from agnette.agl.runtime.fork_participants import StdioFlushParticipant
from agnette.agl.runtime.process_records import Delivered, Ended, Failed, Outcome
from agnette.agl.runtime.processes import TERMINATION_GRACE, Disposition, ProcessHost
from agnette.agl.runtime.test_context import TestContext
from agnette.agl.testing.selection import (
    SelectedTest,
    Selection,
    Target,
    select_tests,
    target_files,
)
from agnette.core.cleanup import preserve_primary_error
from agnette.core.heap import resume_collection
from agnette.core.process import terminating_signals_exit
from agnette.core.signals import held_signals

__all__ = [
    "Compilation",
    "Failure",
    "FileFailure",
    "LoadFile",
    "LoadedFile",
    "Reported",
    "RunSettings",
    "Status",
    "TimedOut",
    "Verdict",
    "compile_tests",
    "run_tests",
]


# Files of a test's directory beside ``work/`` and ``tmp/``.
_OUTPUT = "output"
_BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class LoadedFile:
    """A test file loaded for compilation: the driver that runs it and its prepared program."""

    driver: PipelineDriver
    prepared: PreparedProgram


# Loads one file from its canonical path and parsed source, with that file's own module roots; or
# returns why it cannot, as if it did not compile (diagnostics already reported may be left out).
type LoadFile = Callable[[Path, ParsedEntry], LoadedFile | Sequence[Diagnostic]]


@dataclass(frozen=True, slots=True)
class FileFailure:
    """A file that did not compile."""

    file: Path
    diagnostics: tuple[Diagnostic, ...]


@dataclass(frozen=True, slots=True)
class _CompiledFile:
    driver: PipelineDriver
    suite: DiscoveredSuite


@dataclass(frozen=True, slots=True)
class Compilation:
    """The compiled files of a run and what the targets select in them."""

    files: dict[Path, _CompiledFile]
    selection: Selection
    failures: tuple[FileFailure, ...]
    warnings: tuple[Diagnostic, ...]


def compile_tests(targets: Sequence[Target], load: LoadFile) -> Compilation:
    """Compile each file of *targets* once, and select among the tests of those that did."""
    files: dict[Path, _CompiledFile] = {}
    failures: list[FileFailure] = []
    warnings: list[Diagnostic] = []
    for file, source in target_files(targets).items():
        if isinstance(source, Diagnostic):
            failures.append(FileFailure(file, (source,)))
            continue
        loaded = load(file, source)
        if not isinstance(loaded, LoadedFile):
            failures.append(FileFailure(file, tuple(loaded)))
            continue
        suite = loaded.driver.discover_tests(loaded.prepared)
        warnings.extend(suite.warnings)
        if suite.diagnostics:
            failures.append(FileFailure(file, suite.diagnostics))
        else:
            files[file] = _CompiledFile(loaded.driver, suite)
    selection = select_tests(targets, {file: found.suite.tests for file, found in files.items()})
    return Compilation(files, selection, tuple(failures), tuple(warnings))


@dataclass(frozen=True, slots=True)
class RunSettings:
    """How tests are run.

    ``jobs`` tests run at a time. Each has ``timeout`` seconds from its fork, and ``grace``
    seconds to end between SIGTERM and SIGKILL. Verdicts of passing tests keep their output
    only with ``show_output``.
    """

    jobs: int
    timeout: float
    fail_fast: bool = False
    grace: float = TERMINATION_GRACE
    show_output: bool = False


@dataclass(frozen=True, slots=True)
class Reported:
    """A failure the test process reported: an uncaught exception, or set-up diagnostics."""

    text: str


@dataclass(frozen=True, slots=True)
class TimedOut:
    """A test ended for running longer than ``seconds``."""

    seconds: float


# Why a test failed: what it reported, its timeout, or how its process ended instead.
type Failure = Reported | TimedOut | Ended | Failed


class Status(Enum):
    """What became of a selected test."""

    PASSED = "passed"
    FAILED = "failed"
    NOT_RUN = "not run"


@dataclass(frozen=True, slots=True)
class Verdict:
    """One selected test's result.

    A failed test has a ``failure``, refused effects in ``blocked``, or both. ``output`` is
    what the test's processes wrote to standard output and error, if kept
    (:class:`RunSettings`). ``duration`` runs from the fork to the reaping of the test's
    process, which a runner held up meanwhile (by ``emit``, a stopped process) does late.
    """

    run: SelectedTest
    status: Status
    duration: float = 0.0
    failure: Failure | None = None
    blocked: tuple[Refusal, ...] = ()
    output: str = ""


def run_tests(
    compilation: Compilation, settings: RunSettings, emit: Callable[[Verdict], None]
) -> tuple[Verdict, ...]:
    """Run the selected tests of *compilation* and return their verdicts, in selection order.

    Tests start in that order. *emit* receives each verdict in it too, as soon as all before
    it are known. With ``fail_fast``, after the first failure (a file that did not compile
    included) nothing more starts, running tests are terminated, and the unfinished are
    ``NOT_RUN``.

    The process must be single-threaded. SIGTERM and SIGHUP raise ``SystemExit`` meanwhile.
    Before returning, the call terminates the tests' process groups and removes their files;
    processes that left their group (``setsid``, detaching) can outlive it, and what they
    keep writing to may stay behind.
    """
    # Done once here, not in each child: freezing the heap there would copy all of it.
    engine_default_settings()
    resume_collection()
    with terminating_signals_exit(), _temporary_tree() as tree:
        host = ProcessHost(grace=settings.grace)
        host.register(StdioFlushParticipant())
        with preserve_primary_error(
            partial(host.end, Disposition.TERMINATE), label="test process cleanup"
        ):
            return _Schedule(compilation, settings, emit, host, tree).run()


@contextmanager
def _temporary_tree() -> Iterator[Path]:
    """A new directory, removed on exit as far as it can be; no signal parts either step."""
    with held_signals() as unheld:
        tree = tempfile.TemporaryDirectory(prefix="agm-test-", ignore_cleanup_errors=True)
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, unheld)
            yield Path(tree.name).resolve()
        finally:
            with held_signals():
                tree.cleanup()


@dataclass(frozen=True, slots=True)
class _Running:
    index: int
    directory: Path
    started: float


class _Schedule:
    """The tests of one :func:`run_tests` call over its process host."""

    def __init__(
        self,
        compilation: Compilation,
        settings: RunSettings,
        emit: Callable[[Verdict], None],
        host: ProcessHost,
        tree: Path,
    ) -> None:
        self._files = compilation.files
        self._runs = compilation.selection.tests
        self._settings = settings
        self._emit = emit
        self._host = host
        self._tree = tree
        # Taken now: a test may remove it, and the ones after it start all the same.
        self._origin = Path.cwd()
        self._verdicts: dict[int, Verdict] = {}
        self._emitted = 0
        # The tests holding a job: within their deadline, and past it but still ending.
        self._running: dict[str, _Running] = {}
        self._overrun: dict[str, _Running] = {}
        self._started = 0
        self._stopped = settings.fail_fast and bool(compilation.failures)

    def run(self) -> tuple[Verdict, ...]:
        while True:
            if self._stopped:
                self._host.start_termination(*self._running)
                self._running.clear()
            else:
                while self._has_free_job() and self._started < len(self._runs):
                    self._start()
            if not (self._running or self._overrun):
                break
            self._await()
        for index, run in enumerate(self._runs):
            if index not in self._verdicts:
                self._record(index, Verdict(run, Status.NOT_RUN))
        return tuple(self._verdicts[index] for index in range(len(self._runs)))

    def _has_free_job(self) -> bool:
        return len(self._running) + len(self._overrun) < self._settings.jobs

    def _start(self) -> None:
        index = self._started
        self._started += 1
        run = self._runs[index]
        directory = self._tree / str(index)
        for name in ("", "work", "tmp"):
            (directory / name).mkdir(exist_ok=True)
        (directory / _OUTPUT).touch()
        info = self._host.fork(
            partial(
                _run_in_child,
                self._files[run.file],
                run,
                directory,
                self._origin,
            ),
            (),
        )
        self._running[info.id] = _Running(index, directory, time.monotonic())

    def _await(self) -> None:
        """Wait until a test ends or overruns; record the ended, start ending the overrun."""
        timeout = self._settings.timeout
        pending = [*self._running, *self._overrun]
        deadlines = (running.started + timeout for running in self._running.values())
        self._host.settle_any(pending, min(deadlines, default=None))
        now = time.monotonic()
        while pending and (index := self._host.settle_any(pending, now)) is not None:
            self._finish(pending.pop(index))
        for id, running in list(self._running.items()):
            if running.started + timeout <= now:
                self._host.start_termination(id)
                self._overrun[id] = self._running.pop(id)
                self._note_failure()

    def _finish(self, id: str) -> None:
        """Record the test whose process *id* has finished."""
        overrun = self._overrun.pop(id, None)
        running = overrun or self._running.pop(id)
        duration = self._host.reaped_at(id) - running.started
        outcome = None if overrun else self._host.outcome(id)
        # Whatever the test left in its process group goes with it.
        self._host.start_termination(id)
        verdict = self._verdict(running, outcome, duration)
        self._record(running.index, verdict)
        if verdict.status is Status.FAILED:
            self._note_failure()

    def _note_failure(self) -> None:
        """Take account of a test known to have failed."""
        if self._settings.fail_fast:
            self._stopped = True

    def _verdict(self, running: _Running, outcome: Outcome | None, duration: float) -> Verdict:
        """The verdict of a test that ended with *outcome*, ``None`` if it overran."""
        failure: Failure | None
        if outcome is None:
            failure = TimedOut(self._settings.timeout)
        elif not isinstance(outcome, Delivered):
            failure = outcome
        elif outcome.payload:
            failure = Reported(outcome.payload.decode())
        else:
            failure = None
        blocked = read_refusals(running.directory / _BLOCKED)
        status = Status.PASSED if failure is None and not blocked else Status.FAILED
        output = ""
        if status is Status.FAILED or self._settings.show_output:
            output = (running.directory / _OUTPUT).read_bytes().decode(errors="replace")
        return Verdict(self._runs[running.index], status, duration, failure, blocked, output)

    def _record(self, index: int, verdict: Verdict) -> None:
        self._verdicts[index] = verdict
        while self._emitted in self._verdicts:
            self._emit(self._verdicts[self._emitted])
            self._emitted += 1


def _run_in_child(
    compiled: _CompiledFile, run: SelectedTest, directory: Path, origin: Path
) -> bytes:
    """Run *run* in the forked process it has to itself; return its failure's report, or nothing."""
    _redirect_output(directory / _OUTPUT)
    # Python caches the temporary directory, so set its cache along with ``TMPDIR``.
    tempfile.tempdir = str(directory / "tmp")
    os.environ["TMPDIR"] = tempfile.tempdir
    os.environ["PWD"] = str(directory / "work")
    os.environ.pop("OLDPWD", None)
    try:
        result = compiled.driver.run_test(
            compiled.suite,
            run.test,
            case=run.case,
            context=TestContext(directory / _BLOCKED),
            process_environment=dict(os.environ),
            before_execution=partial(os.chdir, directory / "work"),
        )
        if result.error is None and not result.diagnostics:
            return b""
        # The report names files as seen from the invocation directory, if it is still there.
        with suppress(OSError):
            os.chdir(origin)
        return _failure_report(result).encode(errors="replace")
    except Exception:
        traceback.print_exc()
        raise


def _failure_report(result: RunResult) -> str:
    """What the failed *result* says went wrong."""
    if result.error is not None:
        return result.error.to_message()
    return "\n".join(format_diagnostic(diagnostic) for diagnostic in result.diagnostics)


def _redirect_output(path: Path) -> None:
    """Send descriptors 1 and 2, and Python's streams over them, to the end of *path*."""
    sink = os.open(path, os.O_WRONLY | os.O_APPEND)
    os.dup2(sink, 1)
    os.dup2(sink, 2)
    os.close(sink)
    sys.stdout = _write_through(1, "strict")
    sys.stderr = _write_through(2, "backslashreplace")


def _write_through(fd: int, errors: str) -> io.TextIOWrapper:
    """A text stream that holds nothing back: it keeps order with subprocesses, and survives."""
    raw = io.FileIO(fd, "w", closefd=False)
    return io.TextIOWrapper(raw, encoding="utf-8", errors=errors, write_through=True)
