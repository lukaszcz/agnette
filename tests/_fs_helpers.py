"""Filesystem fixtures shared by tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def make_undecodable_file(directory: Path, name: bytes) -> None:
    """Create an empty file named *name*, skipping the test where that name is refused."""
    try:
        (directory / os.fsdecode(name)).write_bytes(b"")
    except (OSError, UnicodeError):
        pytest.skip("the file system refuses names that are not UTF-8")
