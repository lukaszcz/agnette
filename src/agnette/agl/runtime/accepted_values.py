"""Host values a schema has accepted, remembered across processes.

Checking a value against its schema imports ``jsonschema``, which costs more
than the rest of a short run, and configured settings are checked on every run.
A value accepted once under the same schema, Agnette code, and validator is
accepted again without it; a rejected value is never remembered.
"""

from __future__ import annotations

from pathlib import Path

from agnette.agl.artifact_storage import artifact_entry, read_payload, write_payload


def _entry(json_schema: str, value: object) -> tuple[Path, bytes]:
    # ``repr`` tells JSON-shaped data apart by type as well as content.
    return artifact_entry(repr((json_schema, value)).encode(), "accepted")


def was_accepted(json_schema: str, value: object) -> bool:
    """Whether *json_schema* has accepted *value* before."""
    return read_payload(*_entry(json_schema, value)) is not None


def record_accepted(json_schema: str, value: object) -> None:
    """Remember that *json_schema* accepts *value*; unavailable storage is harmless."""
    entry, identity = _entry(json_schema, value)
    write_payload(entry, identity, b"")
