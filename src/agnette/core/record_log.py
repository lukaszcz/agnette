"""Append-only logs of length-framed records, shared by forked processes.

A header holds the number of records and the size of their frames, which follow it.
Appending writes it last, so a record a killed writer left incomplete is not part of its log.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path

from agnette.core.fs import write_all

__all__ = ["append_record", "count_records", "read_records"]

# Bytes of each big-endian number: the two of the header, and the length opening each frame.
_NUMBER_SIZE = 8
_HEADER_SIZE = 2 * _NUMBER_SIZE


def append_record(path: Path, record: bytes) -> int:
    """Append *record* to the log at *path*, creating it, and return the record's index.

    The log is opened anew for every record: a lock on a descriptor inherited through a
    fork would not exclude the other process.
    """
    log = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    try:
        fcntl.flock(log, fcntl.LOCK_EX)
        count, size = _read_header(log)
        os.lseek(log, _HEADER_SIZE + size, os.SEEK_SET)
        write_all(log, len(record).to_bytes(_NUMBER_SIZE), record)
        header = (count + 1, size + _NUMBER_SIZE + len(record))
        os.pwrite(log, b"".join(number.to_bytes(_NUMBER_SIZE) for number in header), 0)
    finally:
        os.close(log)
    return count


def read_records(path: Path) -> list[bytes]:
    """Return the records of the log at *path* in order; a missing log has none."""
    try:
        with path.open("rb") as log:
            fcntl.flock(log, fcntl.LOCK_SH)
            count, _ = _read_header(log.fileno())
            log.seek(_HEADER_SIZE)
            return [log.read(int.from_bytes(log.read(_NUMBER_SIZE))) for _ in range(count)]
    except FileNotFoundError:
        return []


def count_records(path: Path) -> int:
    """Return the number of records of the log at *path*; a missing log has none."""
    try:
        with path.open("rb") as log:
            fcntl.flock(log, fcntl.LOCK_SH)
            return _read_header(log.fileno())[0]
    except FileNotFoundError:
        return 0


def _read_header(log: int) -> tuple[int, int]:
    """Return the number of records of *log* and the size of their frames, 0 if never written."""
    header = os.pread(log, _HEADER_SIZE, 0)
    return int.from_bytes(header[:_NUMBER_SIZE]), int.from_bytes(header[_NUMBER_SIZE:])
