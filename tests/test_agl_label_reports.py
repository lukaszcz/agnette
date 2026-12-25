"""Validation of case-label process reports."""

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from agnette.agl.diagnostics import Diagnostic, RelatedDiagnostic
from agnette.agl.testing.isolation import _read_records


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
def test_invalid_diagnostic_report_is_discarded(tmp_path: Path, field: str, value: object) -> None:
    record = asdict(Diagnostic("failure"))
    record[field] = value
    report = tmp_path / "report"
    report.write_text(json.dumps([record]) + '\n"untrusted"\n')
    assert _read_records(report, 1) == (None, [])


@pytest.mark.parametrize(
    "payload", [b"[null]\n", b'[{"message": "missing fields"}]\n', b"{ }\n", b"[[[[\n"]
)
def test_invalid_setup_records_are_discarded(tmp_path: Path, payload: bytes) -> None:
    report = tmp_path / "report"
    report.write_bytes(payload)
    assert _read_records(report, 1) == (None, [])


def test_report_retains_only_complete_valid_prefix(tmp_path: Path) -> None:
    report = tmp_path / "report"
    report.write_bytes(b'[]\n"first"\n42\n"later"\n')
    assert _read_records(report, 3) == ((), ["first"])
    report.write_bytes(b'[]\n"first"\n"partial"')
    assert _read_records(report, 3) == ((), ["first"])
    report.write_bytes(b'[]\n"first"\n\xff\n')
    assert _read_records(report, 3) == ((), ["first"])
    report.write_bytes(b'[]\n"first"\n"second"\n')
    assert _read_records(report, 1) == ((), ["first"])


def test_report_round_trips_full_diagnostic(tmp_path: Path) -> None:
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
    report = tmp_path / "report"
    report.write_text(json.dumps([asdict(diagnostic)]) + "\n")
    assert _read_records(report, 1) == ((diagnostic,), [])
