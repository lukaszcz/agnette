"""Filesystem fault injection for package-store tests."""

from __future__ import annotations

from pathlib import Path

import pytest


def fail_atomic_writes(
    monkeypatch: pytest.MonkeyPatch, *targets: Path, error: BaseException | None = None
) -> list[Path]:
    """Fail every atomic file write onto one of *targets* at its final rename.

    Returns the targets whose writes failed, in order.
    """
    original_replace = Path.replace
    failed: list[Path] = []

    def replace(source: Path, target: Path) -> Path:
        if Path(target) in targets and source.name.endswith(".tmp"):
            failed.append(Path(target))
            raise error if error is not None else OSError("write failed")
        return original_replace(source, target)

    monkeypatch.setattr(Path, "replace", replace)
    return failed
