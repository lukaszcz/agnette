"""Walking a directory of AgL tests, where nested packages keep their own files."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from agnette.core import fs


def in_nested_package(path: Path, tree: Path) -> bool:
    """Return whether a directory between *tree* and *path* has its own ``package.toml``."""
    return any(
        directory != tree and directory.is_relative_to(tree) and is_package(directory)
        for directory in path.parents
    )


def iter_module_files(tree: Path, below: Path | None = None) -> Iterator[Path]:
    """Yield the ``.agl`` files under *below* (default: *tree*), skipping nested packages.

    A nested package is a directory beneath *tree* with its own ``package.toml``;
    *tree* itself may have one. Files come in a deterministic order, symbolic-link
    directories are not entered, and a missing directory yields nothing.
    """
    start = tree if below is None else below
    if start != tree and (is_package(start) or in_nested_package(start, tree)):
        return
    for directory, subdirectories, names in start.walk():
        subdirectories[:] = sorted(
            name for name in subdirectories if not is_package(directory / name)
        )
        for name in sorted(names):
            path = directory / name
            if path.suffix == ".agl" and fs.is_file(path):
                yield path


def is_package(directory: Path) -> bool:
    """Return whether *directory* has its own ``package.toml``."""
    return fs.is_file(directory / "package.toml")
