"""Append-only logs of length-framed records, shared by forked processes."""

from __future__ import annotations

import fcntl
from pathlib import Path
from typing import BinaryIO

__all__ = ["append_record", "read_records"]

# Bytes of the big-endian length that precedes each record.
_LENGTH_SIZE = 8


def append_record(path: Path, record: bytes) -> int:
    """Append *record* to the log at *path*, creating it, and return the record's index.

    The log is opened anew for every record: a lock on a descriptor inherited through a
    fork would not exclude the other process.
    """
    with path.open("a+b") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        index = len(_read(log))
        log.write(len(record).to_bytes(_LENGTH_SIZE) + record)
    return index


def read_records(path: Path) -> list[bytes]:
    """Return the records of the log at *path* in order; a missing log has none."""
    try:
        with path.open("rb") as log:
            return _read(log)
    except FileNotFoundError:
        return []


def _read(log: BinaryIO) -> list[bytes]:
    records: list[bytes] = []
    while header := log.read(_LENGTH_SIZE):
        records.append(log.read(int.from_bytes(header)))
    return records
