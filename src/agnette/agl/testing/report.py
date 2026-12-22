"""The text report of a test run."""

from __future__ import annotations

import shlex
from collections import Counter
from collections.abc import Sequence
from typing import TextIO

from agnette.agl.diagnostics import format_diagnostic
from agnette.agl.pipeline import RunError
from agnette.agl.testing.runner import (
    Compilation,
    Failure,
    SetupFailure,
    Status,
    TimedOut,
    Verdict,
)
from agnette.agl.testing.selection import SelectedTest
from agnette.core.path import display_path
from agnette.util.text import counted

__all__ = ["TextReport", "run_name"]

_LABELS = {Status.PASSED: "PASS", Status.FAILED: "FAIL", Status.NOT_RUN: "NOT RUN"}
_INDENT = "    "


def run_name(run: SelectedTest) -> str:
    """The name of *run*, quoted for the shell: a target selecting it from this directory."""
    name = f"{display_path(run.file)}::{'::'.join(run.test.path)}"
    if run.case is not None:
        labels = run.test.case_labels
        assert labels is not None
        name += f"[{labels[run.case]}]"
    return shlex.quote(name)


def _indented(text: str, prefix: str = _INDENT) -> list[str]:
    return [f"{prefix}{line}" for line in text.removesuffix("\n").split("\n")]


def _failure_text(failure: Failure) -> str:
    if isinstance(failure, RunError):
        return failure.to_message()
    if isinstance(failure, SetupFailure):
        return "\n".join(failure.diagnostics)
    if isinstance(failure, TimedOut):
        return f"timed out after {failure.seconds:g}s"
    return f"the test process {failure.describe()}"


class TextReport:
    """Writes a run's report to *out*, and what is not part of it to *err*.

    With *show_output*, passing tests show their output too; failing ones always do.
    """

    def __init__(self, out: TextIO, err: TextIO, *, show_output: bool = False) -> None:
        self._out = out
        self._err = err
        self._show_output = show_output

    def compilation(self, compilation: Compilation) -> None:
        """Report warnings, targets that matched nothing, and files that did not compile."""
        for warning in compilation.warnings:
            self._write(self._err, [format_diagnostic(warning)])
        for target in compilation.selection.unmatched:
            self._write(self._err, [f"error: nothing matches '{target}'"])
        for failure in compilation.failures:
            lines = [f"FAIL {shlex.quote(display_path(failure.file))}: did not compile"]
            for diagnostic in failure.diagnostics:
                text = format_diagnostic(diagnostic, source_name=str(failure.file))
                lines.extend(_indented(text))
            self._write(self._out, lines)

    def listing(self, tests: Sequence[SelectedTest]) -> None:
        """List *tests* by name."""
        self._write(self._out, [run_name(run) for run in tests])

    def verdict(self, verdict: Verdict) -> None:
        """Report one test: a line, and for a failure its details."""
        line = f"{_LABELS[verdict.status]} {run_name(verdict.run)}"
        if verdict.status is not Status.NOT_RUN:
            line += f" ({verdict.duration:.2f}s)"
        lines = [line]
        if verdict.status is Status.FAILED:
            if (doc := verdict.run.test.doc) is not None:
                lines.extend(_indented(doc))
            if verdict.failure is not None:
                lines.extend(_indented(_failure_text(verdict.failure)))
            for refusal in verdict.blocked:
                text = f"blocked effect: {refusal.message}"
                if (site := refusal.location) is not None:
                    text += f" (at {site.module}:{site.line}:{site.column})"
                lines.extend(_indented(text))
        shown = verdict.status is Status.FAILED or self._show_output
        if shown and verdict.output:
            lines.append(f"{_INDENT}output:")
            lines.extend(_indented(verdict.output, f"{_INDENT}| "))
        self._write(self._out, lines)

    def summary(self, compilation: Compilation, verdicts: Sequence[Verdict]) -> None:
        """Report how many tests passed, failed and did not run, and files did not compile."""
        counts = Counter(verdict.status for verdict in verdicts)
        parts = [f"{counts[status]} {status.value}" for status in Status]
        if compilation.failures:
            parts.append(f"{counted(len(compilation.failures), 'file')} did not compile")
        self._write(self._out, [", ".join(parts)])

    def _write(self, stream: TextIO, lines: Sequence[str]) -> None:
        for line in lines:
            print(line, file=stream)
        stream.flush()
