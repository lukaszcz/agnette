"""Case-label discovery isolates untrusted reports."""

import json
import os
import pickle
import shutil
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO
from unittest.mock import patch

import pytest

from agnette.agl.diagnostics import Diagnostic, RelatedDiagnostic
from agnette.agl.testing import isolation
from agnette.agl.testing.isolation import show_isolated
from tests.agl.isolated_runner import run_callable


def test_label_report_does_not_execute_pickle(tmp_path: Path) -> None:
    run_callable(_label_report_does_not_execute_pickle, tmp_path)


def _label_report_does_not_execute_pickle(tmp_path: Path) -> None:
    marker = tmp_path / "executed"

    class Payload:
        def __reduce__(self) -> tuple[object, tuple[str, ...]]:
            return os.system, (f"touch {marker}",)

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        def show(index: int) -> str:
            Path("shown-0").write_bytes(pickle.dumps(Payload()))
            os._exit(0)

        yield [], show

    texts, diagnostics = show_isolated(open_show, 1, 1)
    assert texts == (None,)
    assert not diagnostics
    assert not marker.exists()


@pytest.mark.parametrize("report", ["{}\n", '[{"message": 2}]\n', "[]\n42\n", '[]\n"partial"'])
def test_invalid_label_report_is_ignored(tmp_path: Path, report: str) -> None:
    run_callable(_invalid_label_report_is_ignored, tmp_path, {"report": report})


def _invalid_label_report_is_ignored(tmp_path: Path, report: str) -> None:
    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        def show(index: int) -> str:
            Path("shown-0").write_text(report)
            os._exit(0)

        yield [], show

    texts, diagnostics = show_isolated(open_show, 1, 1)
    assert texts == (None,)
    assert not diagnostics


def test_each_label_gets_its_own_timeout(tmp_path: Path) -> None:
    run_callable(_each_label_gets_its_own_timeout, tmp_path)


def _each_label_gets_its_own_timeout(tmp_path: Path) -> None:
    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        def show(index: int) -> str:
            while not (tmp_path / f"release-{index}").exists():
                time.sleep(0.01)
            return str(index)

        yield [], show

    (tmp_path / "release-0").touch()
    clock = [time.monotonic()]
    read_records = isolation._read_records
    released = 0

    def read_and_advance(
        records: BinaryIO, limit: int
    ) -> tuple[tuple[Diagnostic, ...] | None, list[str]]:
        nonlocal released
        diagnostics, shown = read_records(records, limit)
        if len(shown) > released and len(shown) < 4:
            released = len(shown)
            clock[0] += 0.75
            (tmp_path / f"release-{released}").touch()
        return diagnostics, shown

    with (
        patch.object(isolation, "time", SimpleNamespace(monotonic=lambda: clock[0])),
        patch.object(isolation, "_read_records", read_and_advance),
    ):
        texts, diagnostics = show_isolated(open_show, 4, 1.0)
    assert texts == ("0", "1", "2", "3")
    assert not diagnostics


def test_removing_label_working_directory_does_not_remove_report(tmp_path: Path) -> None:
    run_callable(_removing_label_working_directory, tmp_path)


def _removing_label_working_directory(tmp_path: Path) -> None:
    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        def show(index: int) -> str:
            shutil.rmtree(Path.cwd())
            return "label"

        yield [], show

    texts, diagnostics = show_isolated(open_show, 1, 1)
    assert texts == ("label",)
    assert not diagnostics


def test_scratch_report_name_and_deleted_directory_do_not_break_later_labels(
    tmp_path: Path,
) -> None:
    run_callable(_scratch_report_name_and_deleted_directory, tmp_path)


def _scratch_report_name_and_deleted_directory(tmp_path: Path) -> None:
    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        def show(index: int) -> str:
            if index == 0:
                Path("shown-0").write_text('[]\n"wrong"\n')
                return "first"
            if index == 1:
                shutil.rmtree(Path.cwd())
                os._exit(0)
            return "last"

        yield [], show

    texts, diagnostics = show_isolated(open_show, 3, 1)
    assert texts == ("first", None, "last")
    assert not diagnostics


def test_label_progress_renews_expired_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = 0.0

    class Host:
        def __init__(self, *, grace: float) -> None:
            self.report = Path()
            self.calls = 0

        def register(self, participant: object) -> None:
            pass

        def fork(self, child: object, args: object) -> object:
            from functools import partial

            assert isinstance(child, partial)
            self.report = child.args[-1]
            return SimpleNamespace(id=1)

        def settle_any(self, ids: object, deadline: float) -> object | None:
            nonlocal clock
            self.calls += 1
            clock = 2.0
            self.report.write_text(
                '[]\n"first"\n' if self.calls == 1 else '[]\n"first"\n"second"\n'
            )
            return SimpleNamespace() if self.calls > 1 else None

        def terminate(self, id: int) -> None:
            pass

        def end(self, disposition: object) -> None:
            pass

    monkeypatch.setattr(isolation, "ProcessHost", Host)
    monkeypatch.setattr(isolation.time, "monotonic", lambda: clock)

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        yield [], str

    texts, diagnostics = show_isolated(open_show, 2, 1)
    assert texts == ("first", "second")
    assert not diagnostics


@pytest.mark.parametrize("failed_setup", [False, True])
def test_complete_label_report_does_not_wait_for_child_exit(
    monkeypatch: pytest.MonkeyPatch, failed_setup: bool
) -> None:
    report = json.dumps([asdict(Diagnostic("bad"))]) + "\n" if failed_setup else '[]\n"label"\n'
    clock = 0.0

    class Host:
        def __init__(self, *, grace: float) -> None:
            self.report = Path()

        def register(self, participant: object) -> None:
            pass

        def fork(self, child: object, args: object) -> object:
            from functools import partial

            assert isinstance(child, partial)
            self.report = child.args[-1]
            return SimpleNamespace(id=1)

        def settle_any(self, ids: object, deadline: float) -> None:
            nonlocal clock
            clock = deadline
            self.report.write_text(report)

        def terminate(self, id: int) -> None:
            pass

        def end(self, disposition: object) -> None:
            pass

    monkeypatch.setattr(isolation, "ProcessHost", Host)
    monkeypatch.setattr(isolation.time, "monotonic", lambda: clock)

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        yield [], str

    texts, diagnostics = show_isolated(open_show, 1, 1)
    expected = ((None,), True) if failed_setup else (("label",), False)
    assert (texts, bool(diagnostics)) == expected
    assert clock < 1


def test_label_setup_uses_invocation_directory(tmp_path: Path) -> None:
    run_callable(_label_setup_uses_invocation_directory, tmp_path)


def _label_setup_uses_invocation_directory(tmp_path: Path) -> None:
    os.chdir(tmp_path)
    Path("fixture").write_text("loaded")

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        fixture = Path("fixture").read_text()
        yield [], lambda index: fixture if Path.cwd() != tmp_path else "wrong cwd"

    texts, diagnostics = show_isolated(open_show, 1, 1)
    assert texts == ("loaded",)
    assert not diagnostics


def test_setup_diagnostics_round_trip(tmp_path: Path) -> None:
    run_callable(_setup_diagnostics_round_trip, tmp_path)


def _setup_diagnostics_round_trip(tmp_path: Path) -> None:
    diagnostic = Diagnostic("failed", line=3, related=(RelatedDiagnostic("note", 2),))

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        yield [diagnostic], str

    texts, diagnostics = show_isolated(open_show, 1, 1)
    assert texts == (None,)
    assert diagnostics == (diagnostic,)
