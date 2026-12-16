"""Assertions shared by dry-run tests."""

from __future__ import annotations


def unplanned_lines(stdout: str) -> list[str]:
    """Return the *stdout* lines a dry run did not mark as planned."""

    return [line for line in stdout.splitlines() if not line.startswith("dry-run:")]
