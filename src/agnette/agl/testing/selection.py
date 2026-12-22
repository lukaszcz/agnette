"""Command-line targets: the files they name, and the tests and cases they select.

A host resolves the targets, compiles their files (:func:`target_files`), then selects
among the tests discovered in those that compiled (:func:`select_tests`).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agnette.agl.attributes import TEST_ATTRIBUTE
from agnette.agl.diagnostics import AglError
from agnette.agl.modules.loader import parse_entry_module
from agnette.agl.recursion import frontend_recursion_boundary
from agnette.agl.syntax.nodes import Attribute
from agnette.agl.syntax.visitor import walk
from agnette.agl.testing.discovery import DiscoveredTest
from agnette.core import fs
from agnette.packages.layout import TEST_TREE_DIRNAME
from agnette.packages.walk import is_package, iter_module_files

__all__ = [
    "SelectedTest",
    "Selection",
    "Target",
    "TargetError",
    "resolve_targets",
    "select_tests",
    "target_files",
]

_MODULE_SUFFIX = ".agl"
_PATH_MARKER = f"{_MODULE_SUFFIX}::"


class TargetError(Exception):
    """A command-line target that names no tests to look for."""


@dataclass(frozen=True, slots=True)
class Target:
    """One resolved target: the canonical files it names and what it selects in them."""

    text: str
    files: tuple[Path, ...]
    path: tuple[str, ...] = ()  # empty selects every test
    label: str | None = None


@dataclass(frozen=True, slots=True)
class SelectedTest:
    """One run: a test of *file*, and for a test with cases the index of the case."""

    file: Path
    test: DiscoveredTest
    case: int | None


@dataclass(frozen=True, slots=True)
class Selection:
    """The runs, in order, and the texts of the targets that matched nothing."""

    tests: tuple[SelectedTest, ...]
    unmatched: tuple[str, ...]


def resolve_targets(
    texts: Sequence[str], *, cwd: Path, package_root: Path | None
) -> tuple[Target, ...]:
    """Resolve the command-line targets *texts* to the files they name.

    Without any, the tests of the package at *package_root* (the one containing *cwd*)
    are the target, its text the root's path. A directory names files under it in path
    order, a package directory those under its ``tests/``, skipping nested packages.

    A file, named or found, is kept if it carries ``@test`` anywhere, validly placed or
    not, or if it cannot be read or parsed (too deeply nested included), so that compiling
    it says why. Symbolic links count as the files they lead to.

    Raises ``TargetError`` for no target outside a package, a malformed target, a target
    that is neither a directory nor an ``.agl`` file, and a named file that is not kept.
    """
    if texts:
        return tuple(_resolve(text, cwd) for text in texts)
    if package_root is None:
        raise TargetError("no target given, and the current directory is not in a package")
    return (Target(str(package_root), _search(package_root.resolve())),)


def target_files(targets: Sequence[Target]) -> tuple[Path, ...]:
    """The files of *targets*, each once, in the order of their first target."""
    files: dict[Path, None] = dict.fromkeys(file for target in targets for file in target.files)
    return tuple(files)


def select_tests(
    targets: Sequence[Target], discovered: Mapping[Path, Sequence[DiscoveredTest]]
) -> Selection:
    """Select what *targets* ask for among the *discovered* tests of their files.

    Runs come in target order, then file order, then as discovered; one selected again
    keeps its first position. A file absent from *discovered* (it did not compile)
    contributes nothing, and no target naming it is reported as matching nothing.
    """
    runs: dict[tuple[Path, tuple[str, ...], int | None], SelectedTest] = {}
    unmatched: list[str] = []
    for target in targets:
        matched = False
        for file in target.files:
            for test in discovered.get(file, ()):
                for case in _matching_cases(target, test):
                    matched = True
                    runs.setdefault((file, test.path, case), SelectedTest(file, test, case))
        if not matched and all(file in discovered for file in target.files):
            unmatched.append(target.text)
    return Selection(tuple(runs.values()), tuple(unmatched))


def _matching_cases(target: Target, test: DiscoveredTest) -> Iterator[int | None]:
    """The case indexes (``None`` for a test without cases) of *test* that *target* selects."""
    if test.path[: len(target.path)] != target.path:
        return
    if target.label is None:
        yield from (None,) if test.case_labels is None else range(len(test.case_labels))
    elif test.path == target.path and test.case_labels is not None:
        yield from (i for i, label in enumerate(test.case_labels) if label == target.label)


def _resolve(text: str, cwd: Path) -> Target:
    """Parse ``PATH``, ``FILE.agl::SCOPE::NAME`` or ``FILE.agl::SCOPE::NAME[LABEL]``."""
    file_text, marker, selector = text.partition(_PATH_MARKER)
    path: tuple[str, ...] = ()
    label: str | None = None
    if marker:
        file_text += _MODULE_SUFFIX
        name, bracket, rest = selector.partition("[")
        if bracket:
            if not rest.endswith("]"):
                raise TargetError(f"'{text}': a case label ends with ']'")
            label = rest[:-1]
        path = tuple(name.split("::"))
        if not all(path):
            raise TargetError(f"'{text}': expected a test or scope name after '::'")
    if not file_text:
        raise TargetError("a target cannot be empty")
    location = (cwd / file_text).resolve()
    if fs.is_dir(location) and not marker:
        return Target(text, _search(location))
    if location.suffix != _MODULE_SUFFIX or not fs.is_file(location):
        expected = "an .agl file" if marker else "a directory or an .agl file"
        raise TargetError(f"'{text}': not {expected}")
    if not _may_hold_tests(location):
        raise TargetError(f"'{text}': the file declares no test")
    return Target(text, (location,), path, label)


def _search(directory: Path) -> tuple[Path, ...]:
    """The canonical test files under *directory*, or under its ``tests/`` if it is a package."""
    if is_package(directory):
        directory /= TEST_TREE_DIRNAME
    found = (file.resolve() for file in sorted(iter_module_files(directory)))
    return tuple(file for file in found if file.suffix == _MODULE_SUFFIX and _may_hold_tests(file))


def _may_hold_tests(file: Path) -> bool:
    """Whether compiling *file* is needed to find its tests or to report what is wrong with it.

    So it is when the file cannot be read or parsed, or anything in it carries ``@test``,
    misplaced or not. *file* is canonical and parsed as an entry, which its compilation
    then reuses.
    """
    marked: list[Attribute] = []

    def collect(node: object) -> None:
        if isinstance(node, Attribute) and node.name == TEST_ATTRIBUTE:
            marked.append(node)

    try:
        source = fs.read_text(file)
        with frontend_recursion_boundary():
            walk(parse_entry_module(source, entry_path=file).program, collect)
    except (OSError, UnicodeDecodeError, AglError):
        return True
    return bool(marked)
