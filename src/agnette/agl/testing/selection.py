"""Command-line targets: the files they name, and the tests and cases they select.

A host resolves the targets, which parses the files, compiles these (:func:`target_files`), then
selects among the tests discovered in those that compiled (:func:`select_tests`).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agnette.agl.attributes import TEST_ATTRIBUTE
from agnette.agl.diagnostics import AglError, Diagnostic
from agnette.agl.pipeline import ParsedEntry, PipelineDriver
from agnette.agl.recursion import frontend_recursion_boundary
from agnette.agl.syntax.nodes import Attribute, Program
from agnette.agl.syntax.visitor import walk
from agnette.agl.testing.discovery import DiscoveredTest
from agnette.core import fs
from agnette.core.path import display_path
from agnette.packages.layout import TEST_TREE_DIRNAME
from agnette.packages.walk import is_package, iter_module_files
from agnette.util.text import name_clause

__all__ = [
    "SelectedTest",
    "Selection",
    "Target",
    "TargetError",
    "TestSource",
    "Unmatched",
    "resolve_targets",
    "select_tests",
    "target_files",
]

_MODULE_SUFFIX = ".agl"
_PATH_MARKER = f"{_MODULE_SUFFIX}::"


# A test file parsed as an entry, or why it cannot be read.
type TestSource = ParsedEntry | Diagnostic


class TargetError(Exception):
    """A command-line target that names no tests to look for."""


@dataclass(frozen=True, slots=True)
class Target:
    """One resolved target: the files it names, by canonical path, and what it selects in them."""

    text: str
    files: Mapping[Path, TestSource]
    path: tuple[str, ...] = ()  # empty selects every test
    label: str | None = None


@dataclass(frozen=True, slots=True)
class SelectedTest:
    """One run: a test of *file*, and for a test with cases the index of the case."""

    file: Path
    test: DiscoveredTest
    case: int | None


@dataclass(frozen=True, slots=True)
class Unmatched:
    """A target that matched nothing: its text, and what it could have named."""

    text: str
    hint: str


@dataclass(frozen=True, slots=True)
class Selection:
    """The runs, in order, and the targets that matched nothing."""

    tests: tuple[SelectedTest, ...]
    unmatched: tuple[Unmatched, ...]


def resolve_targets(
    texts: Sequence[str], *, cwd: Path, package_root: Path | None
) -> tuple[Target, ...]:
    """Resolve the command-line targets *texts* to the files they name.

    Without any, the tests of the package at *package_root* (the one containing *cwd*)
    are the target, its text the root's path. A directory names files under it in path
    order, a package directory those under its ``tests/``, skipping nested packages.

    A file, named or found, is kept if it carries ``@test`` anywhere, validly placed or
    not, or if it cannot be read or parsed (too deeply nested included), so that compiling
    it says why. It is read and parsed once, however many targets name it. Symbolic links count
    as the files they lead to.

    Raises ``TargetError`` for no target outside a package, a malformed target, a target
    that is neither a directory nor an ``.agl`` file, and a named file that is not kept.
    """
    sources = _Sources()
    if texts:
        return tuple(_resolve(text, cwd, sources) for text in texts)
    if package_root is None:
        raise TargetError(
            "no target given, and the current directory is not in a package; "
            "name a test file or a directory"
        )
    return (Target(str(package_root), _search(package_root.resolve(), sources)),)


def target_files(targets: Sequence[Target]) -> dict[Path, TestSource]:
    """The files of *targets*, each once, in the order of their first target."""
    return {file: source for target in targets for file, source in target.files.items()}


def select_tests(
    targets: Sequence[Target], discovered: Mapping[Path, Sequence[DiscoveredTest]]
) -> Selection:
    """Select what *targets* ask for among the *discovered* tests of their files.

    Runs come in target order, then file order, then as discovered; one selected again
    keeps its first position. A file absent from *discovered* (it did not compile)
    contributes nothing, and no target naming it is reported as matching nothing.
    """
    runs: dict[tuple[Path, tuple[str, ...], int | None], SelectedTest] = {}
    unmatched: list[Unmatched] = []
    for target in targets:
        matched = False
        for file in target.files:
            for test in discovered.get(file, ()):
                for case in _matching_cases(target, test):
                    matched = True
                    runs.setdefault((file, test.path, case), SelectedTest(file, test, case))
        if not matched and all(file in discovered for file in target.files):
            tests = [test for file in target.files for test in discovered[file]]
            unmatched.append(Unmatched(target.text, _unmatched_hint(target, tests)))
    return Selection(tuple(runs.values()), tuple(unmatched))


def _unmatched_hint(target: Target, tests: Sequence[DiscoveredTest]) -> str:
    """Say what the unmatched *target* could name among the *tests* of its files."""
    if not target.path:
        return "no '@test' function is there; a package's tests are in its 'tests' directory"
    if target.label is not None:
        labels = [
            label for test in tests if test.path == target.path for label in test.case_labels or ()
        ]
        if labels:
            return name_clause(target.label, labels, "its cases")
    return name_clause("::".join(target.path), ["::".join(t.path) for t in tests], "tests there")


def matches_path(target: Target, path: tuple[str, ...]) -> bool:
    """Whether *target* can select a test at *path*, before evaluating case labels."""
    return path[: len(target.path)] == target.path and (target.label is None or path == target.path)


def _matching_cases(target: Target, test: DiscoveredTest) -> Iterator[int | None]:
    """The case indexes (``None`` for a test without cases) of *test* that *target* selects."""
    if not matches_path(target, test.path):
        return
    if target.label is None:
        yield from (None,) if test.case_labels is None else range(len(test.case_labels))
    elif test.path == target.path and test.case_labels is not None:
        yield from (i for i, label in enumerate(test.case_labels) if label == target.label)


def _resolve(text: str, cwd: Path, sources: _Sources) -> Target:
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
        return Target(text, _search(location, sources))
    if not location.exists():
        raise TargetError(f"'{text}': no such file or directory")
    if location.suffix != _MODULE_SUFFIX or not fs.is_file(location):
        expected = "an .agl file" if marker else "a directory or an .agl file"
        if fs.exists(location):
            raise TargetError(f"'{text}': not {expected}")
        raise TargetError(f"'{text}': {display_path(location)} does not exist; expected {expected}")
    files = sources.test_files([location])
    if not files:
        raise TargetError(f"'{text}': the file has no '@test' function")
    return Target(text, files, path, label)


def _search(directory: Path, sources: _Sources) -> dict[Path, TestSource]:
    """The canonical test files under *directory*, or under its ``tests/`` if it is a package."""
    if is_package(directory):
        directory /= TEST_TREE_DIRNAME
    found = (file.resolve() for file in sorted(iter_module_files(directory)))
    return sources.test_files(file for file in found if file.suffix == _MODULE_SUFFIX)


class _Sources:
    """The files looked at for one resolution, each read and parsed once."""

    def __init__(self) -> None:
        # ``None`` for a file without tests.
        self._seen: dict[Path, TestSource | None] = {}

    def test_files(self, files: Iterable[Path]) -> dict[Path, TestSource]:
        """Those of the canonical *files* to compile: to find tests, or to report what is wrong."""
        found: dict[Path, TestSource] = {}
        for file in files:
            if file not in self._seen:
                self._seen[file] = _test_source(file)
            if (source := self._seen[file]) is not None:
                found[file] = source
        return found


def _test_source(file: Path) -> TestSource | None:
    """The canonical *file*, or ``None`` if it parses and carries no ``@test``, even misplaced."""
    try:
        text = fs.read_text(file)
    except UnicodeDecodeError:
        return Diagnostic("Cannot read the file: it is not valid UTF-8 text.")
    except OSError as exc:
        return Diagnostic(f"Cannot read the file: {fs.os_error_reason(exc)}.")
    parsed = PipelineDriver.parse_entry(text, entry_path=file)
    return parsed if parsed.program is None or _carries_test(parsed.program) else None


def _carries_test(program: Program) -> bool:
    """Whether a ``@test`` is anywhere in *program*, or it is too deeply nested to tell."""
    marked: list[Attribute] = []

    def collect(node: object) -> None:
        if isinstance(node, Attribute) and node.name == TEST_ATTRIBUTE:
            marked.append(node)

    try:
        with frontend_recursion_boundary():
            walk(program, collect)
    except AglError:
        return True
    return bool(marked)
