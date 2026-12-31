"""The text report: what it says of each verdict, listing and summary."""

from __future__ import annotations

import io
import shlex
from pathlib import Path

import pytest

from agnette.agl.diagnostics import Diagnostic
from agnette.agl.runtime.effect_policy import EffectKind, Refusal, RefusalSite
from agnette.agl.runtime.process_records import Ended, Failed
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.testing.discovery import DiscoveredTest
from agnette.agl.testing.report import ProgressReport, TextReport, run_name
from agnette.agl.testing.runner import (
    Compilation,
    Failure,
    FileFailure,
    Reported,
    Status,
    TimedOut,
    Verdict,
)
from agnette.agl.testing.selection import SelectedTest, Selection, Unmatched, resolve_targets


@pytest.fixture(autouse=True)
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    monkeypatch.chdir(root)
    return root


def _run(
    file: Path,
    *path: str,
    doc: str | None = None,
    labels: tuple[str, ...] | None = None,
    case: int | None = None,
) -> SelectedTest:
    span = SourceSpan(
        start_line=1, start_col=1, end_line=1, end_col=1, start_offset=0, end_offset=0
    )
    return SelectedTest(file, DiscoveredTest(path or ("works",), 0, span, doc, labels), case)


def _report(verdict: Verdict) -> str:
    out = io.StringIO()
    TextReport(out, io.StringIO()).verdict(verdict)
    return out.getvalue()


def test_a_name_is_a_target_selecting_the_run(project: Path) -> None:
    file = project / "tests" / "time.agl"
    file.parent.mkdir()
    file.write_text("@test\ndef works() -> unit = ()\n")
    run = _run(file, "scope", "parses", labels=("a b", "it's [1]"), case=1)

    [argument] = shlex.split(run_name(run))

    assert argument == "tests/time.agl::scope::parses[it's [1]]"
    [target] = resolve_targets([argument], cwd=project, package_root=None)
    assert (list(target.files), target.path) == ([file], ("scope", "parses"))
    assert target.label == "it's [1]"


def test_a_file_outside_the_current_directory_is_named_in_full(project: Path) -> None:
    file = project.parent / "other.agl"

    assert run_name(_run(file)) == f"{file}::works"


def test_the_list_names_every_run_in_order(project: Path) -> None:
    out = io.StringIO()
    file = project / "a.agl"

    TextReport(out, io.StringIO()).listing([_run(file, "second"), _run(file, "first")])

    assert out.getvalue().splitlines() == ["a.agl::second", "a.agl::first"]


def test_a_passing_test_is_one_line_with_its_duration(project: Path) -> None:
    run = _run(project / "a.agl", doc="Documented.")

    [line] = _report(Verdict(run, Status.PASSED, 1.234)).splitlines()

    assert "a.agl::works" in line
    assert "1.23" in line
    shown = _report(Verdict(run, Status.PASSED, 1.234, output="printed\n"))
    assert "printed" in shown
    assert "Documented." not in shown


def test_a_failure_shows_its_doc_report_and_output(project: Path) -> None:
    source = project / "a.agl"
    failure = Reported("AgL exception: AssertionError: not so at a.agl:7:3")
    verdict = Verdict(
        _run(source, doc="Checks the sum."), Status.FAILED, 0.5, failure, output="one\ntwo\n"
    )

    text = _report(verdict)

    assert "Checks the sum." in text
    assert "not so at a.agl:7:3" in text
    assert "one" in text and "two" in text


def test_a_file_that_would_read_as_an_option_is_named_as_a_path(project: Path) -> None:
    assert run_name(_run(project / "-x.agl")) == "./-x.agl::works"


@pytest.mark.parametrize(
    ("failure", "present"),
    [
        (TimedOut(0.5), ["0.5"]),
        (Ended(3, None), ["3"]),
        (Ended(None, 9), ["9"]),
        (Failed("MemoryError: exhausted"), ["MemoryError: exhausted"]),
        (Reported("first problem\nsecond problem"), ["first problem", "second problem"]),
    ],
)
def test_each_kind_of_failure_is_described(
    project: Path, failure: Failure, present: list[str]
) -> None:
    text = _report(Verdict(_run(project / "a.agl"), Status.FAILED, 2.0, failure))

    head, *details = text.splitlines()
    assert all(part in "\n".join(details) for part in present)


def test_refused_effects_are_listed_with_their_locations(project: Path) -> None:
    blocked = (
        Refusal(
            kind=EffectKind.AGENT,
            message="no agents",
            location=RefusalSite(source=str(project / "helper.agl"), line=4, column=9),
        ),
        Refusal(
            kind=EffectKind.SHELL,
            message="no commands",
            location=RefusalSite(source=str(project / "a.agl"), line=2, column=3),
        ),
        Refusal(kind=EffectKind.HTTP, message="no requests", location=None),
    )

    text = _report(Verdict(_run(project / "a.agl"), Status.FAILED, 0.1, blocked=blocked))

    assert "no agents" in text and "helper.agl:4:9" in text and str(project) not in text
    assert "no commands" in text and "a.agl:2:3" in text
    assert "no requests" in text


def test_a_test_not_run_has_no_duration(project: Path) -> None:
    verdict = Verdict(_run(project / "a.agl", doc="Documented."), Status.NOT_RUN)

    [line] = _report(verdict).splitlines()

    assert "a.agl::works" in line
    assert "0.00" not in line


def test_compilation_problems_are_reported(project: Path) -> None:
    out, err = io.StringIO(), io.StringIO()
    broken = project / "broken.agl"
    compilation = Compilation(
        {},
        Selection((), (Unmatched("nothing.agl::gone", "its cases: 'x'"),)),
        (FileFailure(broken, (Diagnostic("type mismatch", 2, 5),)),),
        (Diagnostic("suspicious", 1, 1, severity="warning"),),
    )

    TextReport(out, err).compilation(compilation)

    assert "broken.agl" in out.getvalue()
    assert "broken.agl:2:5" in out.getvalue() and "type mismatch" in out.getvalue()
    assert "suspicious" in err.getvalue()
    assert "nothing.agl::gone" in err.getvalue()


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
def test_text_the_output_cannot_encode_is_escaped(project: Path, encoding: str) -> None:
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding=encoding)
    run = _run(project / "d\udcff.agl")

    TextReport(out, io.StringIO()).verdict(
        Verdict(run, Status.FAILED, failure=Reported("caf\xe9 \u2192 b"))
    )

    text = raw.getvalue().decode(encoding)
    assert "d\\udcff.agl::works" in text
    assert ("caf\xe9 \u2192 b" if encoding == "utf-8" else "caf\xe9 \\u2192 b") in text


@pytest.mark.parametrize("broken", [0, 2])
def test_the_summary_counts_every_outcome(project: Path, broken: int) -> None:
    out = io.StringIO()
    statuses = [Status.PASSED] * 5 + [Status.FAILED] * 4 + [Status.NOT_RUN] * 3
    failures = tuple(FileFailure(project / f"{n}.agl", ()) for n in range(broken))
    compilation = Compilation({}, Selection((), ()), failures, ())

    TextReport(out, io.StringIO()).summary(
        compilation, [Verdict(_run(project / "a.agl"), status) for status in statuses]
    )

    [summary] = out.getvalue().splitlines()
    assert "5 passed" in summary and "4 failed" in summary and "3 not run" in summary
    assert ("2 files" in summary) == bool(broken)


def _progress(*verdicts: Verdict) -> list[str]:
    """The lines a progress report writes of a run with *verdicts*."""
    out = io.StringIO()
    report = ProgressReport(out, io.StringIO())
    for verdict in verdicts:
        report.verdict(verdict)
    report.summary(Compilation({}, Selection((), ()), (), ()), verdicts)
    return out.getvalue().splitlines()


def test_progress_is_a_character_per_test_and_then_the_failures(project: Path) -> None:
    file = project / "a.agl"

    progress, *details, summary = _progress(
        Verdict(_run(file, "good"), Status.PASSED, 0.1),
        Verdict(_run(file, "bad"), Status.FAILED, 0.1, Reported("not so"), output="printed\n"),
        Verdict(_run(file, "late"), Status.NOT_RUN),
    )

    assert progress == ".F-"
    text = "\n".join(details)
    assert "a.agl::bad" in text and "not so" in text and "printed" in text
    assert "good" not in text and "late" not in text
    assert "1 passed" in summary and "1 failed" in summary and "1 not run" in summary


def test_progress_is_shown_as_the_tests_end(project: Path) -> None:
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="utf-8")

    ProgressReport(out, io.StringIO()).verdict(Verdict(_run(project / "a.agl"), Status.PASSED))

    assert raw.getvalue() == b"."


def test_progress_shows_the_kept_output_of_a_passing_test(project: Path) -> None:
    run = _run(project / "a.agl")

    text = "\n".join(_progress(Verdict(run, Status.PASSED, output="printed\n")))

    assert "a.agl::works" in text and "printed" in text


@pytest.mark.parametrize("count", [0, 1, 80, 81, 200])
def test_progress_wraps(project: Path, count: int) -> None:
    *progress, summary = _progress(*[Verdict(_run(project / "a.agl"), Status.PASSED)] * count)

    assert "".join(progress) == "." * count
    assert all(0 < len(line) <= 80 for line in progress)
    assert f"{count} passed" in summary
