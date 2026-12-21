"""Framed, locked record logs."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agnette.core.record_log import append_record, read_records
from tests.agl.isolated_runner import run_callable

_WRITERS = 4
_RECORDS = 50


def test_records_are_read_back_whole_in_order_of_appending(tmp_path: Path) -> None:
    log = tmp_path / "log"
    payloads = [b"", b"one\ntwo", bytes(range(256)) * 1000]

    indices = [append_record(log, payload) for payload in payloads]

    assert indices == [0, 1, 2]
    assert read_records(log) == payloads


def test_a_log_nothing_was_appended_to_has_no_records(tmp_path: Path) -> None:
    assert read_records(tmp_path / "absent") == []


def _append_from_forks(workdir: Path) -> list[list[object]]:
    log = workdir / "log"
    pids = []
    for writer in range(_WRITERS):
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                for number in range(_RECORDS):
                    index = append_record(log, f"{writer} {number}".encode() * 500)
                    append_record(workdir / f"indices-{writer}", str(index).encode())
                code = 0
            finally:
                os._exit(code)
        pids.append(pid)
    statuses = [os.waitpid(pid, 0)[1] for pid in pids]
    indices = [
        int(record)
        for writer in range(_WRITERS)
        for record in read_records(workdir / f"indices-{writer}")
    ]
    return [statuses, sorted(indices), [record.decode() for record in read_records(log)]]


def test_concurrent_processes_neither_mix_records_nor_share_indices(tmp_path: Path) -> None:
    statuses, indices, records = run_callable(_append_from_forks, tmp_path).value

    assert statuses == [0] * _WRITERS
    assert indices == list(range(_WRITERS * _RECORDS))
    assert sorted(records) == sorted(
        f"{writer} {number}" * 500 for writer in range(_WRITERS) for number in range(_RECORDS)
    )


@pytest.mark.parametrize(
    "kept", [1, 7, 8, 11], ids=["header-start", "header-end", "no-payload", "payload"]
)
@pytest.mark.parametrize("whole", [[], [b"first", b"second"]], ids=["alone", "after-records"])
def test_a_record_cut_off_by_a_killed_writer_is_dropped(
    kept: int, whole: list[bytes], tmp_path: Path
) -> None:
    log = tmp_path / "log"
    log.touch()
    for record in whole:
        append_record(log, record)
    end = log.stat().st_size
    append_record(log, b"cut off" * 100)
    os.truncate(log, end + kept)

    assert read_records(log) == whole
    assert append_record(log, b"next") == len(whole)
    assert read_records(log) == [*whole, b"next"]


_LARGE = b"x" * 100_000


def _read_beside_a_writer(workdir: Path) -> list[object]:
    log = workdir / "log"
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            for _ in range(_RECORDS):
                append_record(log, _LARGE)
            code = 0
        finally:
            os._exit(code)
    partial = 0
    status = None
    while status is None:
        ended, result = os.waitpid(pid, os.WNOHANG)
        status = result if ended else None
        partial += any(record != _LARGE for record in read_records(log))
    return [status, partial, len(read_records(log))]


def test_a_reader_beside_a_writer_sees_whole_records_only(tmp_path: Path) -> None:
    assert run_callable(_read_beside_a_writer, tmp_path).value == [0, 0, _RECORDS]
