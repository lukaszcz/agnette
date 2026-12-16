"""Shared wording of runtime error messages."""

from __future__ import annotations

__all__ = ["invalid_value_message"]


def invalid_value_message(subject: str, origin: str | None, reason: object) -> str:
    """Word a rejected host or setting value of *subject*, naming its *origin* when known."""
    source = "" if origin is None else f" from {origin}"
    return f"Invalid value for {subject}{source}: {reason}"
