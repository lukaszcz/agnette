"""Validation of case-label process reports."""

import json
from dataclasses import asdict
from io import BytesIO

import pytest

from agnette.agl.diagnostics import Diagnostic, RelatedDiagnostic
from agnette.agl.testing.isolation import _RecordReader


def _read_records(report: BytesIO, limit: int) -> tuple[tuple[Diagnostic, ...] | None, list[str]]:
    reader = _RecordReader(limit, 1.0)
    reader.read(report)
    return reader.diagnostics, reader.shown


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("message", 1),
        ("severity", "notice"),
        ("line", True),
        ("column", "1"),
        ("end_line", []),
        ("end_column", False),
        ("source_label", 1),
        ("warning_name", []),
        ("related", {}),
        ("related", [None]),
        ("related", [{"message": "note"}]),
        (
            "related",
            [
                {
                    "message": 1,
                    "line": 1,
                    "column": None,
                    "end_line": None,
                    "end_column": None,
                    "source_label": None,
                }
            ],
        ),
        (
            "related",
            [
                {
                    "message": "note",
                    "line": True,
                    "column": None,
                    "end_line": None,
                    "end_column": None,
                    "source_label": None,
                }
            ],
        ),
        (
            "related",
            [
                {
                    "message": "note",
                    "line": 1,
                    "column": False,
                    "end_line": None,
                    "end_column": None,
                    "source_label": None,
                }
            ],
        ),
        (
            "related",
            [
                {
                    "message": "note",
                    "line": 1,
                    "column": None,
                    "end_line": None,
                    "end_column": None,
                    "source_label": 1,
                }
            ],
        ),
    ],
)
def test_invalid_diagnostic_report_is_discarded(field: str, value: object) -> None:
    record = asdict(Diagnostic("failure"))
    record[field] = value
    report = (json.dumps([0, [record]]) + '\n[0, "untrusted"]\n').encode()
    assert _read_records(BytesIO(report), 1) == (None, [])


@pytest.mark.parametrize(
    "payload",
    [b"[0, [null]]\n", b'[0, [{"message": "missing fields"}]]\n', b"[0, { }]\n", b"[[[[\n"],
)
def test_invalid_setup_records_are_discarded(payload: bytes) -> None:
    assert _read_records(BytesIO(payload), 1) == (None, [])


def test_report_retains_only_complete_valid_prefix() -> None:
    assert _read_records(BytesIO(b'[0, []]\n[0, "first"]\n[0, 42]\n[0, "later"]\n'), 3) == (
        (),
        ["first"],
    )
    assert _read_records(BytesIO(b'[0, []]\n[0, "first"]\n[0, "partial"]'), 3) == ((), ["first"])
    assert _read_records(BytesIO(b'[0, []]\n[0, "first"]\n\xff\n'), 3) == ((), ["first"])
    assert _read_records(BytesIO(b'[0, []]\n[0, "first"]\n[0, "second"]\n'), 1) == ((), ["first"])


def test_report_round_trips_full_diagnostic() -> None:
    diagnostic = Diagnostic(
        "warning",
        line=1,
        column=2,
        end_line=3,
        end_column=4,
        severity="warning",
        source_label="file",
        warning_name="name",
        related=(
            RelatedDiagnostic("note", 5, column=6, end_line=7, end_column=8, source_label="other"),
        ),
    )
    report = (json.dumps([0, [asdict(diagnostic)]]) + "\n").encode()
    assert _read_records(BytesIO(report), 1) == ((diagnostic,), [])
