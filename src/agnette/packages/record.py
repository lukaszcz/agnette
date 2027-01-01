"""Creation and verification of installed-package ``RECORD`` files."""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from agnette.core import fs
from agnette.core.path import display_path, is_portable_relative_path
from agnette.packages.errors import error_detail
from agnette.packages.layout import RECORD_NAME

_DIGEST_PREFIX = "sha256="
_DIGEST_FORM = f"{_DIGEST_PREFIX}DIGEST (64 lowercase hexadecimal digits)"
_LINE_BREAKS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
_HEX_DIGITS = frozenset("0123456789abcdef")


def is_sha256_hex(value: str) -> bool:
    """Return whether *value* is a bare lowercase SHA-256 hexadecimal digest.

    Callers that accept a ``sha256``-style prefix or uppercase spelling
    normalize first; this is the digest shape itself.
    """

    return len(value) == 64 and all(character in _HEX_DIGITS for character in value)


class RecordError(ValueError):
    """Raised when a package ``RECORD`` is malformed or does not verify."""


@dataclass(frozen=True, slots=True)
class RecordEntry:
    """One relative package file path and its SHA-256 digest."""

    path: str
    digest: str


def write_record(root: Path) -> Path:
    """Write a deterministic SHA-256 manifest for every file below *root*.

    ``RECORD`` itself is omitted because hashing it would be self-referential.
    """

    record_path = root / RECORD_NAME
    entries = record_entries(root)
    content = serialize_record(entries)
    fs.write_text(record_path, content)
    return record_path


def record_entries(root: Path) -> tuple[RecordEntry, ...]:
    """Return the canonical record entries for a package tree without writing it."""

    return tuple(
        RecordEntry(_record_path(path.relative_to(root).as_posix()), file_digest(path))
        for path in _package_files(root)
    )


def read_record(root: Path) -> tuple[RecordEntry, ...]:
    _package_tree(root)
    return _read_record_entries(root / RECORD_NAME)


def _read_record_entries(record_path: Path) -> tuple[RecordEntry, ...]:
    try:
        content = fs.read_text(record_path)
    except (OSError, UnicodeDecodeError) as exc:
        raise RecordError(
            f"cannot read package record {record_path}: {error_detail(exc, at=record_path)}"
        ) from exc
    return parse_record(content)


def serialize_record(entries: tuple[RecordEntry, ...]) -> str:
    """Serialize record entries in the canonical installed-package format."""

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    for entry in entries:
        row: list[str] = [entry.path, f"{_DIGEST_PREFIX}{entry.digest}"]
        writer.writerow(row)
    return buffer.getvalue()


def content_hash(entries: tuple[RecordEntry, ...]) -> str:
    """Return the stable content identity represented by canonical record entries."""

    return hashlib.sha256(serialize_record(entries).encode()).hexdigest()


def parse_record(content: str) -> tuple[RecordEntry, ...]:
    """Parse and validate package ``RECORD`` content without reading a tree."""

    try:
        rows = list(csv.reader(io.StringIO(content), strict=True))
    except csv.Error as exc:
        raise RecordError(f"package record has a malformed entry: {exc}") from exc
    entries: list[RecordEntry] = []
    seen: set[str] = set()
    for number, row in enumerate(rows, 1):
        if len(row) != 2:
            raise RecordError(
                f"package record entry {number} must be PATH,{_DIGEST_FORM}, got {','.join(row)!r}"
            )
        path = _record_path(row[0])
        if path in seen:
            raise RecordError(f"package record repeats path {path!r}")
        seen.add(path)
        entries.append(RecordEntry(path, _record_digest(path, row[1])))
    return tuple(entries)


def verify_record(root: Path) -> tuple[RecordEntry, ...]:
    """Verify that *root* exactly matches its ``RECORD`` contents."""

    record_path = root / RECORD_NAME
    paths = _package_tree(root)
    entries = _read_record_entries(record_path)
    expected = {entry.path: entry.digest for entry in entries}
    actual = {
        path.relative_to(root).as_posix(): path
        for path in paths
        if path.is_file() and path != record_path
    }
    changed = {
        path
        for path in expected.keys() & actual.keys()
        if not hmac.compare_digest(expected[path], file_digest(actual[path]))
    }
    differences = [
        f"{label}: {', '.join(sorted(paths))}"
        for label, paths in (
            ("missing", expected.keys() - actual.keys()),
            ("unrecorded", actual.keys() - expected.keys()),
            ("changed", changed),
        )
        if paths
    ]
    if differences:
        raise RecordError(f"package files in {root} do not match RECORD ({'; '.join(differences)})")
    return entries


def _package_files(root: Path) -> tuple[Path, ...]:
    """Return sorted package files, excluding the root ``RECORD`` itself."""

    record_path = root / RECORD_NAME
    return tuple(path for path in _package_tree(root) if path.is_file() and path != record_path)


def record_path_key(entry: RecordEntry) -> str:
    """Return the canonical ordering key for one record entry."""

    return entry.path


def validate_record_paths(paths: Iterable[str]) -> None:
    """Reject paths that cannot appear in a package ``RECORD``."""

    for path in paths:
        _record_path(path)


def posix_relative_path(root: Path) -> Callable[[Path], str]:
    """Return the portable ordering key for paths below *root*."""

    def key(path: Path) -> str:
        return path.relative_to(root).as_posix()

    return key


def walk_package_tree(
    root: Path,
    *,
    accept: Callable[[Path, int], None],
    on_directory_error: Callable[[Path, OSError], Exception],
    on_entry_error: Callable[[Path, OSError], Exception],
) -> tuple[Path, ...]:
    """Recursively enumerate every descendant of *root*, sorted by portable path.

    Every child is ``lstat``-ed and passed to *accept* along with its raw mode;
    *accept* raises the caller's own error for anything it rejects. Accepted
    directories are recursed into. Directory-listing and ``lstat`` failures are
    translated to exceptions through *on_directory_error* and *on_entry_error*.
    """

    paths: list[Path] = []

    def visit(directory: Path) -> None:
        try:
            children = list(directory.iterdir())
        except OSError as exc:
            raise on_directory_error(directory, exc) from exc
        for child in children:
            try:
                mode = child.lstat().st_mode
            except OSError as exc:
                raise on_entry_error(child, exc) from exc
            accept(child, mode)
            paths.append(child)
            if stat.S_ISDIR(mode):
                visit(child)

    visit(root)
    return tuple(sorted(paths, key=posix_relative_path(root)))


def _package_tree(root: Path) -> tuple[Path, ...]:
    """Validate and return every descendant of *root*, sorted by portable path.

    Rejects a symlinked root, symlink descendants, special filesystem nodes,
    and paths containing a line break, in a single traversal of the tree.
    """

    def wrap(_path: Path, exc: OSError) -> RecordError:
        return RecordError(
            f"cannot inspect package tree {display_path(root)}: {error_detail(exc, at=root)}"
        )

    def accept(child: Path, mode: int) -> None:
        if stat.S_ISLNK(mode):
            raise RecordError(f"package contains a symbolic link: {child}")
        if not stat.S_ISREG(mode) and not stat.S_ISDIR(mode):
            raise RecordError(f"package contains a special file (not a file or directory): {child}")
        if any(character in _LINE_BREAKS for character in child.relative_to(root).as_posix()):
            raise RecordError(f"package path contains a line break: {str(child)!r}")

    try:
        is_root_symlink = root.is_symlink()
    except OSError as exc:
        raise wrap(root, exc) from exc
    if is_root_symlink:
        raise RecordError(f"package root {root} is a symbolic link")
    return walk_package_tree(root, accept=accept, on_directory_error=wrap, on_entry_error=wrap)


def file_digest(path: Path) -> str:
    """Return the lowercase SHA-256 hexadecimal digest of *path*."""

    try:
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()
    except OSError as exc:
        raise RecordError(f"cannot read package file {path}: {error_detail(exc, at=path)}") from exc


def _record_path(value: str) -> str:
    """Validate and normalize one serialized relative POSIX path."""

    if (
        not is_portable_relative_path(value)
        or any(character in _LINE_BREAKS for character in value)
        or value == RECORD_NAME
    ):
        raise RecordError(
            f"package file path {value!r} cannot be recorded: it must be a relative path of "
            "'/'-separated names, with no backslash, drive prefix, line break, '.' or '..', "
            f"and not {RECORD_NAME} itself"
        )
    return value


def _record_digest(path: str, value: str) -> str:
    """Validate and return the serialized SHA-256 digest of *path*."""

    digest = value.removeprefix(_DIGEST_PREFIX)
    if not value.startswith(_DIGEST_PREFIX) or not is_sha256_hex(digest):
        raise RecordError(f"package record gives {path!r} the digest {value!r}, not {_DIGEST_FORM}")
    return digest
