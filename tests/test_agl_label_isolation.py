"""Case-label discovery isolates untrusted reports."""

import os
import pickle
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest

from agnette.agl.diagnostics import Diagnostic, RelatedDiagnostic
from agnette.agl.testing.isolation import show_isolated


def test_label_report_does_not_execute_pickle(tmp_path: Path) -> None:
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


@pytest.mark.parametrize("report", [b"{}\n", b'[{"message": 2}]\n', b"[]\n42\n", b'[]\n"partial"'])
def test_invalid_label_report_is_ignored(report: bytes) -> None:
    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        def show(index: int) -> str:
            Path("shown-0").write_bytes(report)
            os._exit(0)

        yield [], show

    texts, diagnostics = show_isolated(open_show, 1, 1)
    assert texts == (None,)
    assert not diagnostics


def test_setup_diagnostics_round_trip() -> None:
    diagnostic = Diagnostic("failed", line=3, related=(RelatedDiagnostic("note", 2),))

    @contextmanager
    def open_show() -> Iterator[tuple[Sequence[Diagnostic], Callable[[int], str]]]:
        yield [diagnostic], str

    texts, diagnostics = show_isolated(open_show, 1, 1)
    assert texts == (None,)
    assert diagnostics == (diagnostic,)
