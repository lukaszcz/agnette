"""The text reports of a test run."""

from __future__ import annotations

import shlex
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from agnette.agl.diagnostics import format_diagnostic
from agnette.agl.testing.runner import (
    Compilation,
    Failure,
    Reported,
    Status,
    TimedOut,
    Verdict,
)
from agnette.agl.testing.selection import SelectedTest
from agnette.core.path import display_path
from agnette.util.text import counted

__all__ = ["ProgressReport", "TextReport", "run_name"]

_LABELS = {Status.PASSED: "PASS", Status.FAILED: "FAIL", Status.NOT_RUN: "NOT RUN"}
_MARKS = {Status.PASSED: ".", Status.FAILED: "F", Status.NOT_RUN: "-"}
_MARKS_PER_LINE = 80
_INDENT = "    "


def run_name(run: SelectedTest) -> str:
    """The name of *run*, quoted for the shell: a target selecting it from this directory."""
    file = display_path(run.file)
    if file.startswith("-"):
        file = f"./{file}"  # not an option
    name = f"{file}::{'::'.join(run.test.path)}"
    if run.case is not None:
        labels = run.test.case_labels
        assert labels is not None
        name += f"[{labels[run.case]}]"
    return shlex.quote(name)


def _indented(text: str, prefix: str = _INDENT) -> list[str]:
    return [f"{prefix}{line}" for line in text.removesuffix("\n").split("\n")]


def _failure_text(failure: Failure) -> str:
    if isinstance(failure, Reported):
        return failure.text
    if isinstance(failure, TimedOut):
        return f"timed out after {failure.seconds:g}s"
    return f"the test process {failure.describe()}"


class TextReport:
    """Writes a run's report to *out*, and what is not part of it to *err*.

    Characters a stream cannot encode are written as backslash escapes.
    """

    def __init__(self, out: TextIO, err: TextIO) -> None:
        self._out = out
        self._err = err

    def compilation(self, compilation: Compilation) -> None:
        """Report warnings, targets that matched nothing, and files that did not compile.

        A warning or error that several files share is written once.
        """
        warnings = {format_diagnostic(warning): None for warning in compilation.warnings}
        self._write(self._err, list(warnings))
        for target in compilation.selection.unmatched:
            self._write(self._err, [f"error: nothing matches '{target.text}'; {target.hint}"])
        reported: dict[str, str] = {}  # error -> the file it is written under
        for failure in compilation.failures:
            name = shlex.quote(display_path(failure.file))
            lines = [f"FAIL {name}: did not compile"]
            elsewhere: dict[str, None] = {}
            for diagnostic in failure.diagnostics:
                text = format_diagnostic(diagnostic, source_name=str(failure.file))
                if (first := reported.setdefault(text, name)) == name:
                    lines.extend(_indented(text))
                else:
                    elsewhere[first] = None
            lines.extend(f"{_INDENT}errors reported for {first}" for first in elsewhere)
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
                text = f"blocked effect: {refusal['message']}"
                if (site := refusal["location"]) is not None:
                    source = display_path(Path(site["source"]))
                    text += f" (at {source}:{site['line']}:{site['column']})"
                lines.extend(_indented(text))
        if verdict.output:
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
        encoding = stream.encoding or "utf-8"
        for line in lines:
            print(line.encode(encoding, "backslashreplace").decode(encoding), file=stream)
        stream.flush()


class ProgressReport(TextReport):
    """A report with one character per test, naming only failed tests and those with kept output.

    Their details follow the characters, before the summary.
    """

    def __init__(self, out: TextIO, err: TextIO) -> None:
        super().__init__(out, err)
        self._marks = 0

    def verdict(self, verdict: Verdict) -> None:
        """Report one test: its character."""
        if self._marks and self._marks % _MARKS_PER_LINE == 0:
            self._out.write("\n")
        self._out.write(_MARKS[verdict.status])
        self._out.flush()
        self._marks += 1

    def summary(self, compilation: Compilation, verdicts: Sequence[Verdict]) -> None:
        """Report the failures and kept output among *verdicts*, then the counts."""
        if self._marks:
            self._out.write("\n")
        for verdict in verdicts:
            if verdict.status is Status.FAILED or verdict.output:
                super().verdict(verdict)
        super().summary(compilation, verdicts)
