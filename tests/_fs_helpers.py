"""Filesystem fixtures shared by tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest


def make_undecodable_file(directory: Path, name: bytes) -> None:
    """Create an empty file named *name*, skipping the test where that name is refused."""
    try:
        (directory / os.fsdecode(name)).write_bytes(b"")
    except (OSError, UnicodeError):
        pytest.skip("the file system refuses names that are not UTF-8")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """The records of the JSONL file *path*, in order."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
