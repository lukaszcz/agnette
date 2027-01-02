"""Cheap surroundings for package tests that inspect neither the library nor the interpreter.

``write_small_stdlib`` lays out a complete ``std`` package of a few modules: validating, installing
or importing it takes milliseconds, where the shipped library takes seconds.

``use_small_stdlib`` makes one such library, shared by the tests of a process, the shipped one;
``use_whole_stdlib`` gives a single test the real one back.

``remember_interpreter_distributions`` reads the distributions of the test runner's interpreter
once per process instead of once per installation.
"""

from __future__ import annotations

import functools
import itertools
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

from agnette import stdlib_locator
from agnette.version import AGM_VERSION
from tests._package_helpers import write_tree

_INTERPRETER_PATH = frozenset(sys.path)
_whole_stdlib_root = stdlib_locator.shipped_stdlib_root
_search = metadata.distributions

_SMALL_STDLIB = {
    "package.toml": f'[package]\nname = "std"\nversion = "{AGM_VERSION}"\n',
    "src/prelude.agl": "export std/package\nexport std/io\nexport std/path\n",
    "src/path.agl": "builtin type path = text\n",
    "src/package.agl": (
        "import std/path::path\n"
        "builtin def resource(@arg-pos path: path) -> path\n"
        "builtin def resource-dir() -> path\n"
    ),
    "src/io.agl": "builtin def print[T](@arg-pos value: T) -> unit\n",
}


def write_small_stdlib(root: Path) -> Path:
    """Write a valid ``std`` package source of the running version at *root*."""
    write_tree(root, _SMALL_STDLIB)
    return root


def use_small_stdlib(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Ship, and compile against, a small standard library that tests must not edit."""
    root = tmp_path_factory.getbasetemp().resolve() / "small-stdlib"
    if not root.exists():
        write_small_stdlib(root)
    _ship(monkeypatch, lambda: root)


def use_whole_stdlib(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo :func:`use_small_stdlib` for a test that needs the real library."""
    _ship(monkeypatch, _whole_stdlib_root)


def _ship(monkeypatch: pytest.MonkeyPatch, locate: Callable[[], Path]) -> None:
    monkeypatch.setenv("AGM_STDLIB", str(locate()))
    monkeypatch.setattr(stdlib_locator, "shipped_stdlib_root", locate)


@dataclass(frozen=True)
class _ReadDistribution:
    """An installed distribution whose metadata is already parsed."""

    metadata: metadata.PackageMetadata


@functools.cache
def _interpreter_distributions(entry: str) -> tuple[_ReadDistribution, ...]:
    return tuple(_ReadDistribution(found.metadata) for found in _search(path=[entry]))


def remember_interpreter_distributions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read each entry of the interpreter's own ``sys.path`` once; search every other entry."""

    def distributions(**query: Any) -> Iterable[object]:
        if set(query) != {"path"}:
            return _search(**query)
        return itertools.chain.from_iterable(
            _interpreter_distributions(entry)
            if entry in _INTERPRETER_PATH
            else _search(path=[entry])
            for entry in query["path"]
        )

    monkeypatch.setattr(metadata, "distributions", distributions)
