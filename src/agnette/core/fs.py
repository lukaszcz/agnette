"""Filesystem helpers; those used by ``--dry-run`` commands respect dry-run mode."""

from __future__ import annotations

import errno
import os
import shutil
import sys
from collections.abc import Iterable
from pathlib import Path
from stat import S_IMODE, S_ISREG
from uuid import uuid4

from agnette.core import dry_run
from agnette.core.path import display_path
from agnette.util.unicode import visible_text

# (modification time, size, inode) -- see :func:`identity_stamp`.
IdentityStamp = tuple[int, int, int]

# Coarsest common mtime granularity (FAT, some SMB/NFS mounts): a stamp inside
# this window of "now" could still collide with an edit made moments later.
_SETTLE_WINDOW_NS = 2_000_000_000


def fs_error_message(operation: str, path: str, error: Exception | None = None) -> str:
    """The standard ``std/fs::FsError`` message for a failed *operation* on *path*.

    *error*, the host exception behind the failure, supplies the reason.
    """

    if error is None:
        return f"Could not {operation} {path}"
    reason = os_error_reason(error) if isinstance(error, OSError) else str(error)
    return f"Could not {operation} {path}: {reason}"


def exists(path: Path) -> bool:
    return path.exists()


def is_file(path: Path) -> bool:
    return path.is_file()


def is_dir(path: Path) -> bool:
    return path.is_dir()


def read_text(path: Path, *, encoding: str = "utf-8") -> str:
    return path.read_text(encoding=encoding)


def os_error_reason(error: OSError) -> str:
    """The OS's reason for *error* alone, for a message that names the path itself."""

    return error.strerror if error.strerror is not None else str(error)


def os_error_text(error: OSError) -> str:
    """Render *error* as ``reason: path``, without Python's ``[Errno N]`` prefix or quoting."""

    reason = os_error_reason(error)
    filename: object = error.filename
    filename2: object = error.filename2
    paths = [
        visible_text(os.fsdecode(path))
        for path in (filename, filename2)
        if isinstance(path, (str, bytes, os.PathLike))
    ]
    return f"{reason}: {' -> '.join(paths)}" if paths else reason


def read_text_arg_or_none(path: Path) -> str | None:
    """Read text from a user-supplied *path* argument, reporting failure.

    On failure, print an ``error: ...`` line to stderr (using the
    repo's display-path convention) and return ``None`` instead of raising —
    the seam for a command that loops over many inputs and must keep checking
    the rest after one fails. ``read_text_arg`` is the raising wrapper over
    this for callers with a single input to read.
    """

    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        print(
            f"error: cannot read {display_path(path)}: file is not valid UTF-8 text",
            file=sys.stderr,
        )
        return None
    except OSError as exc:
        print(f"error: cannot read {display_path(path)}: {os_error_reason(exc)}", file=sys.stderr)
        return None


def read_text_arg(path: Path) -> str:
    """Read text from a user-supplied *path* argument.

    On failure, print an ``error: ...`` line to stderr (using the
    repo's display-path convention) and raise ``SystemExit(1)``.
    """

    text = read_text_arg_or_none(path)
    if text is None:
        raise SystemExit(1)
    return text


def stat(path: Path) -> os.stat_result:
    return path.stat()


def lstat(path: Path) -> os.stat_result:
    """Return stat information for *path* itself, without following a final symbolic link."""

    return path.lstat()


def regular_file_stat(path: Path) -> os.stat_result:
    """Stat a regular file, rejecting symlinks and other file types."""

    status = path.lstat()
    if not S_ISREG(status.st_mode):
        raise ValueError(f"not a regular file: {path}")
    return status


def identity_stamp(path: Path) -> IdentityStamp:
    """Return a stamp that changes whenever *path*'s contents could have.

    Callers that cache something derived from a file compare this stamp to
    decide whether the cached artifact still describes the file. Size alone
    misses a same-length rewrite and modification time alone misses a file
    swapped in under a preserved timestamp, so the stamp carries both plus the
    inode, which changes when a file is replaced rather than written through.
    """

    info = stat(path)
    return (info.st_mtime_ns, info.st_size, info.st_ino)


def is_settled(timestamp_ns: int, observed_ns: int) -> bool:
    """Return whether *timestamp_ns* predates *observed_ns* by at least the settle window.

    Git's racy-entry rule: a stamp this recent could still collide with an edit
    made within the filesystem's timestamp granularity after it was taken.
    """

    return timestamp_ns <= observed_ns - _SETTLE_WINDOW_NS


def iterdir(path: Path) -> list[Path]:
    return list(path.iterdir())


def rglob(path: Path, pattern: str) -> list[Path]:
    return list(path.rglob(pattern))


def is_empty_dir(path: Path) -> bool:
    return not any(iterdir(path))


def mkdir(path: Path) -> None:
    """Create a directory and any missing parents unless dry-run is enabled.

    Raises :class:`NotADirectoryError` when something else is at *path*.
    """

    if dry_run.enabled():
        dry_run.print_operation("mkdir", display_path(path))
        return
    try:
        path.mkdir(parents=True, exist_ok=True)
    except FileExistsError as error:
        reason = f"{display_path(path)} exists and is not a directory"
        raise NotADirectoryError(errno.ENOTDIR, reason) from error


def write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Write text unless dry-run is enabled."""

    if dry_run.enabled():
        dry_run.print_operation("write-file", display_path(path))
        return
    path.write_text(content, encoding=encoding)


def write_text_atomic(path: Path, content: str) -> None:
    """Write text through a temporary sibling that replaces *path* in one step.

    See :func:`write_bytes_atomic` for the atomicity and dry-run contract.
    """

    write_bytes_atomic(path, (content.encode(),))


def write_bytes_atomic(path: Path, chunks: Iterable[bytes]) -> None:
    """Write *chunks* through a temporary sibling that replaces *path* in one step.

    Concurrent readers therefore observe either the previous file or the
    complete new content, never a partially written file. Existing permissions
    are retained, and the temporary file remains private while it is populated.
    A failure while consuming *chunks* leaves *path* untouched and removes the
    temporary file; ``OSError`` propagates unchanged.

    Under dry-run, *chunks* are still drained -- a caller may rely on the
    iteration itself for a side effect such as counting bytes -- but nothing
    is written to disk.
    """

    if dry_run.enabled():
        dry_run.print_operation("write-file", display_path(path))
        for _ in chunks:
            pass
        return
    destination_mode = S_IMODE(path.stat().st_mode) if path.exists() else None
    temporary_path = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        with temporary_path.open("xb") as temporary:
            default_mode = S_IMODE(os.fstat(temporary.fileno()).st_mode)
            os.fchmod(temporary.fileno(), 0o600)
            for chunk in chunks:
                temporary.write(chunk)
        temporary_path.chmod(default_mode if destination_mode is None else destination_mode)
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


def chmod(path: Path, mode: int) -> None:
    """Change file mode unless dry-run is enabled."""

    if dry_run.enabled():
        dry_run.print_operation("chmod", f"{oct(mode)} {display_path(path)}")
        return
    path.chmod(mode)


def append_text(path: Path, content: str) -> None:
    """Append text unless dry-run is enabled.

    *content* goes out in one ``os.write`` unless the kernel writes short, on an ``O_APPEND``
    descriptor opened and closed per call, so concurrent appenders (forked children included)
    do not interleave within a *content* and no buffered data is inherited across ``fork``.
    """

    if dry_run.enabled():
        dry_run.print_operation("append-file", display_path(path))
        return
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
    try:
        write_all(fd, content.encode("utf-8"))
    finally:
        os.close(fd)


def write_all(fd: int, *chunks: bytes) -> None:
    """Write all *chunks*, resuming across short writes; stop on no progress."""
    remaining = [memoryview(chunk) for chunk in chunks if chunk]
    while remaining:
        written = os.writev(fd, remaining)
        if written == 0:
            return
        while remaining and written >= len(remaining[0]):
            written -= len(remaining.pop(0))
        if remaining and written:
            remaining[0] = remaining[0][written:]


def copy_file(source: Path, destination: Path) -> None:
    shutil.copy2(source, destination)


def same_contents(left: Path, right: Path) -> bool:
    """Report whether two files hold the same bytes, reading only on a size match."""

    if left.stat().st_size != right.stat().st_size:
        return False
    return left.read_bytes() == right.read_bytes()


def backup_file(path: Path) -> None:
    """Copy *path* to ``.bak``, preserving distinct backups recursively."""

    backup = path.with_name(f"{path.name}.bak")
    if backup.exists():
        if same_contents(backup, path):
            return
        backup_file(backup)
    copy_file(path, backup)


def move(source: Path, destination: Path) -> None:
    shutil.move(source, destination)


def copy_tree(source: Path, destination: Path) -> None:
    """Copy a tree, preserving source links and refusing linked roots or destinations.

    Descendant symbolic links are copied as links rather than dereferenced. A linked
    source root does not designate a tree, and linked destination paths or ancestors
    could redirect a merge outside its requested destination, so both are rejected.
    """

    if dry_run.enabled():
        dry_run.print_operation("copy-tree", f"{display_path(source)} {display_path(destination)}")
        return
    if source.is_symlink():
        raise ValueError(f"cannot copy symbolic-link tree root {source}")
    destination_path = Path.cwd() / destination
    for path in (*destination_path.parents, destination_path, *destination.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"cannot copy tree into symbolic-link destination path {path}")
    shutil.copytree(
        source,
        destination,
        copy_function=shutil.copy2,
        symlinks=True,
    )


def rmtree(path: Path) -> None:
    """Remove a directory tree unless dry-run is enabled."""

    if dry_run.enabled():
        dry_run.print_operation("remove-tree", display_path(path))
        return
    shutil.rmtree(path)


def rmdir(path: Path) -> None:
    """Remove an empty directory unless dry-run is enabled."""

    if dry_run.enabled():
        dry_run.print_operation("rmdir", display_path(path))
        return
    path.rmdir()


def unlink(path: Path, *, missing_ok: bool = False) -> None:
    """Remove a file unless dry-run is enabled."""

    if dry_run.enabled():
        dry_run.print_operation("unlink", display_path(path))
        return
    path.unlink(missing_ok=missing_ok)
