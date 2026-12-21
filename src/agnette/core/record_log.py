"""Append-only logs of length-framed records, shared by forked processes.

A record a killed writer left incomplete is not part of its log.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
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
        index = end = 0
        for start, length in _complete_records(log):
            index += 1
            end = start + length
        log.truncate(end)
        log.write(len(record).to_bytes(_LENGTH_SIZE) + record)
    return index


def read_records(path: Path) -> list[bytes]:
    """Return the records of the log at *path* in order; a missing log has none."""
    records: list[bytes] = []
    try:
        with path.open("rb") as log:
            fcntl.flock(log, fcntl.LOCK_SH)
            for start, length in _complete_records(log):
                log.seek(start)
                records.append(log.read(length))
    except FileNotFoundError:
        pass
    return records


def _complete_records(log: BinaryIO) -> Iterator[tuple[int, int]]:
    """Yield the offset and length of every complete record's payload, reading headers only."""
    size = os.fstat(log.fileno()).st_size
    end = 0
    while end + _LENGTH_SIZE <= size:
        log.seek(end)
        length = int.from_bytes(log.read(_LENGTH_SIZE))
        start = end + _LENGTH_SIZE
        end = start + length
        if end > size:
            return
        yield start, length
