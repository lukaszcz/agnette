"""Incremental case-label report processing."""

import json
from io import BytesIO

import pytest

from agnette.agl.testing import isolation


def test_show_reads_each_complete_record_once(monkeypatch: pytest.MonkeyPatch) -> None:
    loads = json.loads
    parsed: list[bytes] = []

    def counting_loads(value: bytes) -> object:
        parsed.append(value)
        return loads(value)

    monkeypatch.setattr(isolation.json, "loads", counting_loads)
    report = BytesIO(b'[]\n"fir')
    reader = isolation._RecordReader(2)
    reader.read(report)
    reader.read(report)
    assert (reader.diagnostics, reader.shown) == ((), [])
    position = report.tell()
    report.seek(0, 2)
    report.write(b'st"\n"second"\n')
    report.seek(position)
    reader.read(report)
    reader.read(report)
    assert (reader.diagnostics, reader.shown) == ((), ["first", "second"])
    assert parsed == [b"[]\n", b'"first"\n', b'"second"\n']


def test_show_rejects_malformed_suffix_across_polls() -> None:
    report = BytesIO(b'[]\n"good"\n42\n')
    reader = isolation._RecordReader(2)
    reader.read(report)
    position = report.tell()
    report.seek(0, 2)
    report.write(b'"must not be accepted"\n')
    report.seek(position)
    reader.read(report)
    assert (reader.diagnostics, reader.shown) == ((), ["good"])
