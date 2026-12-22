"""Compiling the files of a test run and running the selected tests, one process each.

A host resolves the targets (:mod:`~agnette.agl.testing.selection`), compiles their files
(:func:`compile_tests`), then runs the selected tests (:func:`run_tests`). Each test is a
forked child of this process, which therefore stays single-threaded and loads no companion.

A test's files live in a directory of its own: ``work/`` (its working directory) and
``tmp/`` (its ``TMPDIR``), and outside both, its captured output and the logs of its
:class:`~agnette.agl.runtime.test_context.TestContext`.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from functools import partial
from pathlib import Path
from typing import TypedDict, cast

from agnette.agl.diagnostics import Diagnostic, format_diagnostic
from agnette.agl.pipeline import (
    DiscoveredSuite,
    PipelineDriver,
    PreparedProgram,
    RunError,
    RunResult,
)
from agnette.agl.runtime.fork_participants import StdioFlushParticipant
from agnette.agl.runtime.process_records import Delivered, Ended, Failed, Outcome
from agnette.agl.runtime.processes import TERMINATION_GRACE, Disposition, ProcessHost
from agnette.agl.runtime.serialize import JsonShaped, dumps_exact
from agnette.agl.runtime.test_context import Refusal, TestContext, read_refusals
from agnette.agl.testing.selection import (
    SelectedTest,
    Selection,
    Target,
    select_tests,
    target_files,
)
from agnette.core import fs
from agnette.core.cleanup import preserve_primary_error
from agnette.core.process import terminating_signals_exit

__all__ = [
    "Compilation",
    "Failure",
    "FileFailure",
    "LoadFile",
    "LoadedFile",
    "RunSettings",
    "SetupFailure",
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


# Loads one file from its canonical path and source, with that file's own module roots; or
# returns why it cannot, as if it did not compile (diagnostics already reported may be left out).
type LoadFile = Callable[[Path, str], LoadedFile | Sequence[Diagnostic]]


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
    for file in target_files(targets):
        try:
            source = fs.read_text(file)
        except (OSError, UnicodeDecodeError) as exc:
            failures.append(FileFailure(file, (Diagnostic(f"cannot read the file: {exc}"),)))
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
    seconds to end between SIGTERM and SIGKILL.
    """

    jobs: int
    timeout: float
    fail_fast: bool = False
    grace: float = TERMINATION_GRACE


@dataclass(frozen=True, slots=True)
class SetupFailure:
    """A test that could not be set up, as its formatted diagnostics."""

    diagnostics: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TimedOut:
    """A test ended for running longer than ``seconds``."""

    seconds: float


# Why a test failed: an uncaught AgL exception, its set-up, its timeout, or
# how its process ended instead of reporting.
type Failure = RunError | SetupFailure | TimedOut | Ended | Failed


class Status(Enum):
    """What became of a selected test."""

    PASSED = "passed"
    FAILED = "failed"
    NOT_RUN = "not run"


@dataclass(frozen=True, slots=True)
class Verdict:
    """One selected test's result.

    A failed test has a ``failure``, refused effects in ``blocked``, or both. ``output`` is
    what the test's processes wrote to standard output and error.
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

    The process must be single-threaded. SIGTERM and SIGHUP raise ``SystemExit`` meanwhile;
    no test process or temporary file outlives the call.
    """
    with (
        terminating_signals_exit(),
        tempfile.TemporaryDirectory(prefix="agm-test-") as tree,
    ):
        host = ProcessHost(grace=settings.grace)
        host.register(StdioFlushParticipant())
        with preserve_primary_error(
            partial(host.end, Disposition.TERMINATE), label="test process cleanup"
        ):
            return _Schedule(compilation, settings, emit, host, Path(tree).resolve()).run()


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
        self._verdicts: dict[int, Verdict] = {}
        self._emitted = 0
        self._running: dict[str, _Running] = {}
        self._started = 0
        self._stopped = settings.fail_fast and bool(compilation.failures)

    def run(self) -> tuple[Verdict, ...]:
        while not self._stopped and (self._running or self._started < len(self._runs)):
            while len(self._running) < self._settings.jobs and self._started < len(self._runs):
                self._start()
            self._await()
        self._host.terminate(*self._running)
        for index, run in enumerate(self._runs):
            if index not in self._verdicts:
                self._record(index, Verdict(run, Status.NOT_RUN))
        return tuple(self._verdicts[index] for index in range(len(self._runs)))

    def _start(self) -> None:
        index = self._started
        self._started += 1
        run = self._runs[index]
        directory = self._tree / str(index)
        for name in ("", "work", "tmp"):
            (directory / name).mkdir(exist_ok=True)
        (directory / _OUTPUT).touch()
        started = time.monotonic()
        info = self._host.fork(
            partial(
                _run_in_child,
                self._files[run.file],
                run,
                directory,
                self._settings.grace / 2,
            ),
            (),
        )
        self._running[info.id] = _Running(index, directory, started)

    def _await(self) -> None:
        """Wait until a test ends or overruns, then record every one that has."""
        timeout = self._settings.timeout
        ids = list(self._running)
        self._host.settle_any(ids, min(r.started + timeout for r in self._running.values()))
        now = time.monotonic()
        finished = [id for id in ids if self._host.settle_any([id], now) is not None]
        overrun = [
            id for id in ids if id not in finished and self._running[id].started + timeout <= now
        ]
        self._host.terminate(*overrun)
        for id in (*finished, *overrun):
            running = self._running.pop(id)
            outcome: Outcome | None = None
            if id in finished:
                outcome = self._host.outcome(id)
                # Whatever the test left in its process group goes with it.
                self._host.terminate(id)
            self._host.detach(id)
            verdict = self._verdict(running, outcome, now - running.started)
            self._record(running.index, verdict)
            if self._settings.fail_fast and verdict.status is Status.FAILED:
                self._stopped = True

    def _verdict(self, running: _Running, outcome: Outcome | None, duration: float) -> Verdict:
        """The verdict of a test that ended with *outcome*, ``None`` if it overran."""
        failure: Failure | None
        if outcome is None:
            failure = TimedOut(self._settings.timeout)
        elif isinstance(outcome, Delivered):
            failure = _decode_result(outcome.payload)
        else:
            failure = outcome
        blocked = read_refusals(running.directory / _BLOCKED)
        return Verdict(
            self._runs[running.index],
            Status.PASSED if failure is None and not blocked else Status.FAILED,
            duration,
            failure,
            blocked,
            (running.directory / _OUTPUT).read_bytes().decode(errors="replace"),
        )

    def _record(self, index: int, verdict: Verdict) -> None:
        self._verdicts[index] = verdict
        while self._emitted in self._verdicts:
            self._emit(self._verdicts[self._emitted])
            self._emitted += 1


def _test_context(directory: Path) -> TestContext:
    """The context of the test whose directory is *directory*."""
    return TestContext(directory / _BLOCKED)


def _run_in_child(
    compiled: _CompiledFile, run: SelectedTest, directory: Path, grace: float
) -> bytes:
    """Run *run* in the forked process it has to itself; return its encoded result."""
    _redirect_output(directory / _OUTPUT)
    # Python caches the temporary directory, so set its cache along with ``TMPDIR``.
    tempfile.tempdir = str(directory / "tmp")
    os.environ["TMPDIR"] = tempfile.tempdir
    result = compiled.driver.run_test(
        compiled.suite,
        run.test,
        case=run.case,
        context=_test_context(directory),
        grace=grace,
        process_environment=dict(os.environ),
        before_execution=partial(os.chdir, directory / "work"),
    )
    return _encode_result(result)


def _redirect_output(path: Path) -> None:
    """Send descriptors 1 and 2, and Python's streams over them, to the end of *path*."""
    sink = os.open(path, os.O_WRONLY | os.O_APPEND)
    os.dup2(sink, 1)
    os.dup2(sink, 2)
    os.close(sink)
    # Line-buffered, so lines stay in order with those subprocesses write.
    sys.stdout = open(1, "w", buffering=1, encoding="utf-8", closefd=False)
    sys.stderr = open(
        2, "w", buffering=1, encoding="utf-8", errors="backslashreplace", closefd=False
    )


class _EncodedError(TypedDict):
    """A :class:`~agnette.agl.pipeline.RunError` as delivered."""

    type_name: str
    fields: dict[str, object]
    source: str | None
    line: int | None
    col: int | None
    notes: list[str]
    standard: bool


class _EncodedResult(TypedDict):
    """A child's result: at most one of the two says why the test failed."""

    error: _EncodedError | None
    diagnostics: list[str]


def _encode_result(result: RunResult) -> bytes:
    """*result*'s failure, if any, as JSON."""
    error = result.error
    encoded: dict[str, JsonShaped] = {
        "error": None
        if error is None
        else {
            "type_name": error.type_name,
            "fields": cast("dict[str, JsonShaped]", error.fields),
            "source": error.source,
            "line": error.line,
            "col": error.col,
            "notes": list(error.notes),
            "standard": error.standard,
        },
        "diagnostics": [format_diagnostic(diagnostic) for diagnostic in result.diagnostics],
    }
    return dumps_exact(encoded, indent=None).encode()


def _decode_result(payload: bytes) -> Failure | None:
    """The failure :func:`_encode_result` encoded, ``None`` for a test that returned."""
    result: _EncodedResult = json.loads(payload, parse_float=Decimal)
    if (error := result["error"]) is not None:
        return RunError(
            type_name=error["type_name"],
            fields=error["fields"],
            source=error["source"],
            line=error["line"],
            col=error["col"],
            notes=tuple(error["notes"]),
            standard=error["standard"],
        )
    return SetupFailure(tuple(result["diagnostics"])) if result["diagnostics"] else None
