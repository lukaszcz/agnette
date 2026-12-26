"""Case-label discovery isolates untrusted reports."""

import json
import mmap
import os
import pickle
import shutil
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO
from unittest.mock import patch

import pytest

from agnette.agl.diagnostics import Diagnostic, RelatedDiagnostic
from agnette.agl.testing import isolation
from agnette.agl.testing.isolation import show_isolated
from tests._timeouts import DEADLOCK_TIMEOUT
from tests.agl.isolated_runner import run_callable


def test_labels_do_not_share_scratch_files(tmp_path: Path) -> None:
    run_callable(_labels_do_not_share_scratch_files, tmp_path)


def _labels_do_not_share_scratch_files(tmp_path: Path) -> None:
    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        def show(index: int) -> str:
            marker = Path("marker")
            if index == 0:
                marker.touch()
            return str(marker.exists())

        yield [], show

    texts, diagnostics = show_isolated(open_show, 2, DEADLOCK_TIMEOUT)
    assert texts == ("True", "False")
    assert not diagnostics


def test_label_report_does_not_execute_pickle(tmp_path: Path) -> None:
    run_callable(_label_report_does_not_execute_pickle, tmp_path)


def _label_report_does_not_execute_pickle(tmp_path: Path) -> None:
    marker = tmp_path / "executed"

    class Payload:
        def __reduce__(self) -> tuple[object, tuple[str, ...]]:
            return os.system, (f"touch {marker}",)

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        yield [], str

    def write_payload(out: BinaryIO, value: object) -> None:
        out.write(pickle.dumps(Payload()) + b"\n")
        out.flush()
        os._exit(0)

    with patch.object(isolation, "_write_record", write_payload):
        texts, diagnostics = show_isolated(open_show, 1, DEADLOCK_TIMEOUT)
    assert texts == (None,)
    assert not diagnostics
    assert not marker.exists()


@pytest.mark.parametrize(
    "report",
    [
        "{}\n",
        "[0, {}]\n",
        '[0, [{"message": 2}]]\n',
        "[0, []]\n[0, 42]\n",
        '[0, []]\n["0", "text"]\n',
        '[0, []]\n[0, "partial"]',
    ],
)
def test_invalid_label_report_is_ignored(tmp_path: Path, report: str) -> None:
    run_callable(_invalid_label_report_is_ignored, tmp_path, {"report": report})


def _invalid_label_report_is_ignored(tmp_path: Path, report: str) -> None:
    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        yield [], str

    def write_payload(out: BinaryIO, value: object) -> None:
        out.write(report.encode())
        out.flush()
        os._exit(0)

    with patch.object(isolation, "_write_record", write_payload):
        texts, diagnostics = show_isolated(open_show, 1, DEADLOCK_TIMEOUT)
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
    # Shared with the process making the labels.
    clock = memoryview(mmap.mmap(-1, 8)).cast("d")
    clock[0] = time.monotonic()
    read_records = isolation._RecordReader.read
    released = 0

    def read_and_advance(reader: isolation._RecordReader, records: BinaryIO) -> None:
        nonlocal released
        read_records(reader, records)
        if len(reader.shown) > released and len(reader.shown) < 4:
            released = len(reader.shown)
            clock[0] += 0.75
            (tmp_path / f"release-{released}").touch()

    with (
        patch.object(isolation, "time", SimpleNamespace(monotonic=lambda: clock[0])),
        patch.object(isolation._RecordReader, "read", read_and_advance),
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

    texts, diagnostics = show_isolated(open_show, 1, DEADLOCK_TIMEOUT)
    assert texts == ("label",)
    assert not diagnostics


def test_successful_label_can_remove_working_directory(tmp_path: Path) -> None:
    run_callable(_successful_label_can_remove_working_directory, tmp_path)


def _successful_label_can_remove_working_directory(tmp_path: Path) -> None:
    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        def show(index: int) -> str:
            if index == 0:
                shutil.rmtree(Path.cwd())
                return "first"
            return Path.cwd().name

        yield [], show

    texts, diagnostics = show_isolated(open_show, 2, DEADLOCK_TIMEOUT)
    assert texts == ("first", "label-1")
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

    texts, diagnostics = show_isolated(open_show, 3, DEADLOCK_TIMEOUT)
    assert texts == ("first", None, "last")
    assert not diagnostics


@pytest.mark.parametrize(
    ("made", "expected"),
    [
        pytest.param((0.5, 1.4), ("first", "second"), id="in-time"),
        pytest.param((0.5, 1.6), ("first", None), id="late-second"),
        pytest.param((1.1, 1.2), (None, None), id="late-first"),
        pytest.param((float("nan"), 0.5), (None, None), id="no-time"),
    ],
)
def test_when_a_label_is_made_decides_not_when_it_is_read(
    monkeypatch: pytest.MonkeyPatch,
    made: tuple[float, float],
    expected: tuple[str | None, str | None],
) -> None:
    clock = 0.0

    class Host:
        def __init__(self, *, grace: float) -> None:
            self.reported = False

        def register(self, participant: object) -> None:
            pass

        def fork(self, child: partial[bytes], args: object) -> object:
            if not self.reported:
                self.reported = True
                first, second = made
                records = [[0.0, []], [first, "first"], [second, "second"]]
                child.args[-1].write_text("".join(json.dumps(r) + "\n" for r in records))
            return SimpleNamespace(id=1)

        def settle_any(self, ids: object, deadline: float) -> None:
            nonlocal clock
            clock += 10.0

        def terminate(self, id: int) -> None:
            pass

        def end(self, disposition: object) -> None:
            pass

    monkeypatch.setattr(isolation, "ProcessHost", Host)
    monkeypatch.setattr(isolation, "time", SimpleNamespace(monotonic=lambda: clock))

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        yield [], str

    texts, diagnostics = show_isolated(open_show, 2, 1.0)
    assert texts == expected
    assert not diagnostics


@pytest.mark.parametrize("failed_setup", [False, True])
def test_label_setup_cleanup_finishes(tmp_path: Path, failed_setup: bool) -> None:
    run_callable(_label_setup_cleanup_finishes, tmp_path, {"failed_setup": failed_setup})


def _label_setup_cleanup_finishes(tmp_path: Path, failed_setup: bool) -> None:
    release = tmp_path / "release"
    cleaned = tmp_path / "cleaned"

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        try:
            yield [Diagnostic("bad")] if failed_setup else [], lambda index: "label"
        finally:
            while not release.exists():
                time.sleep(0.01)
            cleaned.touch()

    read_records = isolation._RecordReader.read

    def release_cleanup(reader: isolation._RecordReader, records: BinaryIO) -> None:
        read_records(reader, records)
        if reader.diagnostics and failed_setup or reader.shown:
            release.touch()

    with patch.object(isolation._RecordReader, "read", release_cleanup):
        texts, diagnostics = show_isolated(open_show, 1, DEADLOCK_TIMEOUT)
    assert (texts, bool(diagnostics)) == (((None,), True) if failed_setup else (("label",), False))
    assert cleaned.exists()


def test_label_setup_uses_invocation_directory(tmp_path: Path) -> None:
    run_callable(_label_setup_uses_invocation_directory, tmp_path)


def _label_setup_uses_invocation_directory(tmp_path: Path) -> None:
    os.chdir(tmp_path)
    Path("fixture").write_text("loaded")

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        fixture = Path("fixture").read_text()
        yield [], lambda index: fixture if Path.cwd() != tmp_path else "wrong cwd"

    texts, diagnostics = show_isolated(open_show, 1, DEADLOCK_TIMEOUT)
    assert texts == ("loaded",)
    assert not diagnostics


def test_setup_diagnostics_round_trip(tmp_path: Path) -> None:
    run_callable(_setup_diagnostics_round_trip, tmp_path)


def _setup_diagnostics_round_trip(tmp_path: Path) -> None:
    diagnostic = Diagnostic("failed", line=3, related=(RelatedDiagnostic("note", 2),))

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        yield [diagnostic], str

    texts, diagnostics = show_isolated(open_show, 1, DEADLOCK_TIMEOUT)
    assert texts == (None,)
    assert diagnostics == (diagnostic,)
