"""Framed, locked record logs."""

from __future__ import annotations

import fcntl
import os
import resource
import signal
import threading
from pathlib import Path

from agnette.core.record_log import append_record, count_records, read_records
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


def _forgo_core_dump() -> None:
    """Keep the kernel from dumping core, which it pipes to a handler even at a limit of 0."""
    _, hard = resource.getrlimit(resource.RLIMIT_CORE)
    limit = 0 if hard == 0 else 1
    resource.setrlimit(resource.RLIMIT_CORE, (limit, limit))


def _append_until_killed(log: Path, *, whole: int, kept: int) -> list[object]:
    log.touch()
    for number in range(whole):
        append_record(log, str(number).encode())
    end = log.stat().st_size
    pid = os.fork()
    if pid == 0:
        # The kernel cuts a write off at the limit and kills the process at the next one.
        signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
        _forgo_core_dump()
        resource.setrlimit(resource.RLIMIT_FSIZE, (end + kept, end + kept))
        append_record(log, b"cut off" * 100)
        os._exit(0)
    status = os.waitpid(pid, 0)[1]
    left = [record.decode() for record in read_records(log)]
    index = append_record(log, b"next")
    after = [record.decode() for record in read_records(log)]
    return [os.waitstatus_to_exitcode(status), left, index, after, count_records(log)]


_CUT_OFF = [(whole, kept) for whole in (0, 2) for kept in (1, 8, 20, 300)]


def _append_until_killed_each(workdir: Path) -> list[list[object]]:
    return [
        _append_until_killed(workdir / f"log-{whole}-{kept}", whole=whole, kept=kept)
        for whole, kept in _CUT_OFF
    ]


def test_a_record_cut_off_by_a_killed_writer_is_dropped(tmp_path: Path) -> None:
    results = run_callable(_append_until_killed_each, tmp_path).value

    expected = {}
    for whole, kept in _CUT_OFF:
        records = [str(number) for number in range(whole)]
        after = [*records, "next"]
        expected[whole, kept] = [-signal.SIGXFSZ, records, whole, after, whole + 1]
    assert dict(zip(_CUT_OFF, results, strict=True)) == expected


def test_a_reader_waits_for_the_writer_holding_the_log(tmp_path: Path) -> None:
    log, written = tmp_path / "log", tmp_path / "written"
    append_record(log, b"first")
    for record in (b"first", b"second"):
        append_record(written, record)
    content = written.read_bytes()
    seen: list[list[bytes]] = []
    reader = threading.Thread(target=lambda: seen.append(read_records(log)))

    with log.open("r+b", buffering=0) as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        writer.write(content[:-3])
        reader.start()
        # A reader the lock excludes is alive however long this waits.
        reader.join(0.1)
        waiting = reader.is_alive()
        writer.write(content[-3:])
    reader.join()

    assert waiting
    assert seen == [[b"first", b"second"]]


def test_records_are_counted(tmp_path: Path) -> None:
    log = tmp_path / "log"

    counts = [count_records(log)]
    for _ in range(3):
        append_record(log, b"record")
        counts.append(count_records(log))

    assert counts == [0, 1, 2, 3]


def _bytes_read() -> int:
    """How many bytes this process has read so far."""
    fields = dict(line.split(": ") for line in Path("/proc/self/io").read_text().splitlines())
    return int(fields["rchar"])


def _read_by_short_operations(workdir: Path) -> list[int]:
    log = workdir / "log"
    for _ in range(200):
        append_record(log, b"x" * 10_000)
    start = _bytes_read()
    append_record(log, b"last")
    appended = _bytes_read()
    count_records(log)
    return [appended - start, _bytes_read() - appended]


def test_appending_and_counting_do_not_go_through_the_earlier_records(tmp_path: Path) -> None:
    read = run_callable(_read_by_short_operations, tmp_path).value

    # Visiting each of the 200 records, even its length alone, reads far more through a buffer.
    assert max(read) < 20_000
