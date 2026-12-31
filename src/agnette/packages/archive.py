"""Deterministic, portable package archive creation and verification."""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import zipfile
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import IO, TYPE_CHECKING, TypeVar, cast

from agnette.core.path import is_portable_relative_path
from agnette.packages.distribution import (
    MANIFEST_NAME,
    DistributionError,
    distribution_files,
    normalized_manifest,
    source_paths,
)
from agnette.packages.errors import error_detail
from agnette.packages.manifest import (
    ManifestError,
    PackageManifest,
    distribution_manifest,
    load_manifest_text,
)
from agnette.packages.record import (
    RECORD_NAME,
    RecordEntry,
    RecordError,
    content_hash,
    parse_record,
    record_path_key,
    serialize_record,
)

if TYPE_CHECKING:
    from agnette.packages.model import PackageInfo

_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_FILE_MODE = 0o100644
_UTF8_FLAG = 0x800
_ZIP64_LOCATOR_SIGNATURE = b"PK\x06\x07"
_CENTRAL_DIRECTORY_SIGNATURE = b"PK\x01\x02"
_CENTRAL_DIRECTORY_HEADER_SIZE = 46
_HASH_CHUNK_SIZE = 1024 * 1024
_DIR_FD_PUBLICATION_OPERATIONS = (os.open, os.rename, os.unlink, os.link)

# These limits apply before decompression and while reading, so untrusted archives
# cannot make metadata inspection or verification consume unbounded resources.
MAX_ARCHIVE_ENTRIES = 10_000
MAX_ARCHIVE_CENTRAL_DIRECTORY_SIZE = 16 * 1024 * 1024
MAX_ARCHIVE_PATH_COMPONENTS = 256
MAX_ARCHIVE_ENTRY_SIZE = 64 * 1024 * 1024
MAX_ARCHIVE_TOTAL_SIZE = 512 * 1024 * 1024

_WRITE_FAILURES = (
    OSError,
    RuntimeError,
    NotImplementedError,
    ValueError,
    zipfile.LargeZipFile,
    zlib.error,
)

_MIB = 1024 * 1024
T = TypeVar("T")


def _too_many_entries() -> str:
    return f"package archive exceeds the {MAX_ARCHIVE_ENTRIES}-entry limit"


def _entry_too_large(name: object) -> str:
    limit = MAX_ARCHIVE_ENTRY_SIZE // _MIB
    return f"package archive entry {name} exceeds the {limit} MiB size limit"


def _total_too_large() -> str:
    return f"package archive exceeds the {MAX_ARCHIVE_TOTAL_SIZE // _MIB} MiB total size limit"


class ArchiveError(ValueError):
    """Raised when a package archive cannot be safely created or verified."""


def _foreign_archive(difference: str) -> ArchiveError:
    """Reject an archive for a *difference* from what ``agm pkg create`` writes."""
    return ArchiveError(f"{difference}; archives must be written by `agm pkg create`")


def _damaged_archive(fault: str) -> ArchiveError:
    return ArchiveError(f"package archive is damaged: {fault}")


@dataclass(frozen=True, slots=True)
class ArchiveMetadata:
    """Package identity and canonical content hash read from an archive."""

    manifest: PackageManifest
    package_hash: str


@dataclass(frozen=True, slots=True)
class _DirectoryIdentity:
    """Stable device/inode identity of an open directory."""

    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class _SourceRoot:
    """An opened source-root capability retained through publication."""

    fd: int


def write_archive(package_root: Path, destination: Path) -> ArchiveMetadata:
    """Write a deterministic ``.agmpkg`` archive from a quiescent *package_root*.

    The writer never intentionally modifies a source tree that remains unchanged.
    Source links to regular files are copied as regular archive entries. It
    rejects destination aliases and rolls back a publication when it can verify
    that its opened output parent entered the source tree. Concurrent source or
    namespace mutation is unsupported: POSIX has no atomic operation to prove
    that an already-open output parent remains outside a concurrently renameable
    source tree. Detected races raise :class:`ArchiveError`.
    """

    root = _package_root(package_root)
    if not _directory_publication_supported():
        raise ArchiveError(
            "cannot create a package archive on this platform, which lacks "
            "directory-relative file operations"
        )
    source_root = _capture_source_root(root)
    try:
        _validate_destination(root, destination)
        manifest, prefix, contents = _archive_distribution(root)
        metadata = _metadata(manifest, contents)
        _write_archive_in_open_parent(source_root, destination, prefix, contents)
        return metadata
    finally:
        os.close(source_root.fd)


def archive_source_manifest(package_root: Path) -> PackageManifest:
    """Return the manifest an archive of *package_root* would carry.

    The distribution view of the source manifest, with the commands the
    package's own programs register already merged in. This reads the manifest
    and the module tree's declarations and validates neither, so a caller that
    needs the identity before it validates does not pay for a validation it is
    about to run anyway.
    """
    root = _package_root(package_root)
    _source, manifest, _prefix = _source_distribution_manifest(root)
    return manifest


def validate_archive_source(
    package_root: Path, *, dependency_packages: Iterable[PackageInfo] = ()
) -> PackageManifest:
    """Validate the portable archive view of a package without writing it.

    The source tree is validated once, and the files selected for an archive are
    then checked against that same resolution, using resolved dependency modules
    for resource re-exports — so ignored or otherwise excluded resources cannot
    pass source-tree validation and then disappear from the distribution, and no
    module is resolved a second time to find that out.
    """

    root = _package_root(package_root)
    source_manifest, manifest, prefix = _source_distribution_manifest(root)
    _archive_path(prefix + MANIFEST_NAME)
    contents = _archive_contents(root, manifest)
    _validate_content_paths(prefix, contents)
    # Imported lazily so agnette.packages.archive stays importable without the AgL
    # parser for manifest/metadata reads that never resolve a module tree;
    # validating an archive's discipline needs it here.
    from agnette.packages.discipline import (
        DisciplineError,
        validate_distribution_view,
        validate_package,
    )
    from agnette.packages.model import PackageInfo

    try:
        resolution = validate_package(
            PackageInfo(root, source_manifest), dependency_packages=dependency_packages
        )
        validate_distribution_view(resolution, manifest, distribution_paths=contents)
    except DisciplineError as exc:
        raise ArchiveError(str(exc)) from exc
    return manifest


def _directory_publication_supported() -> bool:
    """Whether the platform can address files relative to an open directory."""

    return (
        os.name == "posix"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and all(
            operation in cast(set[object], os.supports_dir_fd)
            for operation in _DIR_FD_PUBLICATION_OPERATIONS
        )
    )


def _write_archive_in_open_parent(
    source_root: _SourceRoot,
    destination: Path,
    prefix: str,
    contents: dict[str, bytes],
) -> None:
    """Publish through an opened parent and undo a detected containment race."""

    parent_fd: int | None = None
    temporary: str | None = None
    replaced: str | None = None
    try:
        parent_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        _reject_open_parent_within_root(source_root, parent_fd, destination)
        temporary, temporary_fd = _create_temporary(destination.name, parent_fd)
        with os.fdopen(temporary_fd, "w+b") as file:
            _write_zip(file, prefix, contents)
        # POSIX cannot combine this ancestry check with rename.  Preserve the
        # destination by a bound-directory hard link so a relocation in that
        # seam can be rolled back without addressing the source by pathname.
        replaced = _preserve_destination(destination.name, parent_fd)
        _reject_open_parent_within_root(source_root, parent_fd, destination)
        os.rename(
            temporary,
            destination.name,
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
        )
        temporary = None
        try:
            _reject_open_parent_within_root(source_root, parent_fd, destination)
        except ArchiveError as error:
            _rollback_published_archive(destination.name, replaced, parent_fd, error)
            replaced = None
            raise
        _remove_temporary_at(replaced, parent_fd, RuntimeError())
        replaced = None
    except ArchiveError:
        _remove_temporary_at(temporary, parent_fd, RuntimeError())
        _remove_temporary_at(replaced, parent_fd, RuntimeError())
        raise
    except BaseException as exc:
        _remove_temporary_at(temporary, parent_fd, exc)
        _remove_temporary_at(replaced, parent_fd, exc)
        if isinstance(exc, _WRITE_FAILURES):
            raise ArchiveError(
                f"cannot write package archive {destination}: {error_detail(exc)}"
            ) from exc
        raise
    finally:
        _close_parent(parent_fd)


def _close_parent(parent_fd: int | None) -> None:
    if parent_fd is not None:
        os.close(parent_fd)


def _preserve_destination(destination_name: str, parent_fd: int) -> str | None:
    """Hard-link an existing destination to a private sibling for possible rollback."""

    preserved = f".{destination_name}.{secrets.token_hex(16)}.bak"
    try:
        os.link(
            destination_name,
            preserved,
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
            follow_symlinks=False,
        )
    except FileNotFoundError:
        return None
    return preserved


def _rollback_published_archive(
    destination_name: str, replaced: str | None, parent_fd: int, error: ArchiveError
) -> None:
    """Undo a publication through the same parent capability that performed it."""

    try:
        if replaced is None:
            os.unlink(destination_name, dir_fd=parent_fd)
        else:
            os.rename(
                replaced,
                destination_name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
    except OSError as exc:
        error.add_note(f"cannot roll back package archive publication: {error_detail(exc)}")


def _reject_open_parent_within_root(
    source_root: _SourceRoot, parent_fd: int, destination: Path
) -> None:
    """Reject a publication capability inside the retained source-root capability."""

    try:
        source_identity = _directory_identity(os.fstat(source_root.fd))
        current_fd = os.dup(parent_fd)
        try:
            while True:
                current_identity = _directory_identity(os.fstat(current_fd))
                if current_identity == source_identity:
                    raise _destination_inside_root(destination)
                ancestor_fd = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=current_fd)
                ancestor_identity = _directory_identity(os.fstat(ancestor_fd))
                if ancestor_identity == current_identity:
                    os.close(ancestor_fd)
                    return
                os.close(current_fd)
                current_fd = ancestor_fd
        finally:
            os.close(current_fd)
    except ArchiveError:
        raise
    except OSError as exc:
        raise _uninspectable_destination(destination, exc) from exc


def _destination_inside_root(destination: Path) -> ArchiveError:
    return ArchiveError(
        f"package archive destination {destination} is inside the package root; "
        "write the archive outside it with -o"
    )


def _uninspectable_destination(destination: Path, exc: OSError) -> ArchiveError:
    return ArchiveError(
        f"cannot inspect package archive destination {destination}: "
        f"{error_detail(exc, at=destination)}"
    )


def _record_difference(recorded: tuple[RecordEntry, ...], actual: tuple[RecordEntry, ...]) -> str:
    """Name the archive paths whose presence or digest *recorded* and *actual* disagree on."""

    listed = {entry.path: entry.digest for entry in recorded}
    present = {entry.path: entry.digest for entry in actual}
    return ", ".join(
        sorted(
            path for path in listed.keys() | present.keys() if listed.get(path) != present.get(path)
        )
    )


def _create_temporary(destination_name: str, parent_fd: int) -> tuple[str, int]:
    """Create a private temporary archive file relative to *parent_fd*."""

    temporary = f".{destination_name}.{secrets.token_hex(16)}.tmp"
    return temporary, os.open(
        temporary,
        os.O_RDWR | os.O_CREAT | os.O_EXCL,
        0o600,
        dir_fd=parent_fd,
    )


def _write_zip(file: IO[bytes], prefix: str, contents: dict[str, bytes]) -> None:
    """Render canonical archive contents to an already-open binary file."""

    with zipfile.ZipFile(file, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(contents):
            archive.writestr(_zip_info(prefix + path), contents[path])


def _remove_temporary_at(
    temporary: str | None, parent_fd: int | None, write_error: BaseException
) -> None:
    """Remove a failed directory-relative temporary without masking its write error."""

    if temporary is None or parent_fd is None:
        return
    try:
        os.unlink(temporary, dir_fd=parent_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        write_error.add_note(
            f"cannot remove temporary package archive {temporary}: {error_detail(exc)}"
        )


def verify_archive(archive_path: Path) -> ArchiveMetadata:
    """Verify an archive's layout, manifest and ``RECORD``, and return its identity metadata."""
    return _read_archive(archive_path, _verify_open_archive)


def verify_archive_discipline(
    archive_path: Path, *, dependency_packages: Iterable[PackageInfo] = ()
) -> ArchiveMetadata:
    """Verify an archive and validate its discipline against dependencies without extraction."""

    def verify_and_validate(archive: zipfile.ZipFile) -> ArchiveMetadata:
        metadata = _verify_open_archive(archive)
        prefix, _, _, infos = _archive_layout(archive.infolist())
        # Import lazily so archive creation and verification remain independent
        # of the AgL parser unless a caller explicitly asks for discipline.
        from agnette.packages.discipline import DisciplineError, validate_archive_package

        try:
            validate_archive_package(
                metadata.manifest,
                archive_paths=(name.removeprefix(prefix) for name in infos),
                read_module=lambda path: _read_entry(archive, infos[prefix + path]).decode(),
                dependency_packages=dependency_packages,
            )
        except DisciplineError as exc:
            raise ArchiveError(str(exc)) from exc
        return metadata

    return _read_archive(archive_path, verify_and_validate)


def extract_archive(
    archive_path: Path, destination: Path | Callable[[ArchiveMetadata], Path]
) -> ArchiveMetadata:
    """Verify then safely extract an archive into an empty private destination.

    A callable destination is selected from the verified metadata before any
    write while the archive remains open. The caller owns publication of the
    extracted directory. Archive paths are validated before any write, and the
    extracted tree retains the archive's canonical ``RECORD`` for the
    installed-tree integrity contract.
    """

    def extract(archive: zipfile.ZipFile) -> ArchiveMetadata:
        metadata = _verify_open_archive(archive)
        extraction_root = destination(metadata) if callable(destination) else destination
        prefix, _, record_name, infos = _archive_layout(archive.infolist())
        for name, info in infos.items():
            if name == record_name:
                continue
            relative = name.removeprefix(prefix)
            target = extraction_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("xb") as output:
                while chunk := source.read(_HASH_CHUNK_SIZE):
                    output.write(chunk)
        record_target = extraction_root / RECORD_NAME
        record_target.write_bytes(_read_entry(archive, infos[record_name]))
        return metadata

    return _read_archive(archive_path, extract)


def _verify_open_archive(archive: zipfile.ZipFile) -> ArchiveMetadata:
    """Verify an opened archive and return its identity metadata."""

    prefix, manifest_name, record_name, infos = _archive_layout(archive.infolist())
    manifest_bytes = _read_entry(archive, infos[manifest_name])
    manifest = _manifest_from_bytes(manifest_bytes)
    _validate_prefix(prefix, manifest)
    entries = _record_from_bytes(_read_entry(archive, infos[record_name]))
    expected_entries = tuple(
        RecordEntry(
            name.removeprefix(prefix),
            hashlib.sha256(manifest_bytes).hexdigest()
            if name == manifest_name
            else _entry_digest(archive, info),
        )
        for name, info in infos.items()
        if name != record_name
    )
    if manifest_bytes != normalized_manifest(manifest):
        raise _foreign_archive(f"{MANIFEST_NAME} in the package archive is not in normalized form")
    if entries != expected_entries:
        raise ArchiveError(
            "archive contents do not match RECORD for: "
            f"{_record_difference(entries, expected_entries)}"
        )
    return ArchiveMetadata(manifest, content_hash(entries))


def _read_archive(archive_path: Path, operation: Callable[[zipfile.ZipFile], T]) -> T:
    """Run an archive read operation while presenting ZIP failures as domain errors.

    Limit checks, ZIP parsing and *operation* share one opened file, so the path
    cannot be swapped for a different file between them.
    """

    try:
        with archive_path.open("rb") as archive_file:
            _validate_central_directory_limits(archive_file)
            with zipfile.ZipFile(archive_file) as archive:
                if archive.comment:
                    raise _foreign_archive("package archive has a ZIP comment")
                return operation(archive)
    except ArchiveError:
        raise
    except (
        OSError,
        EOFError,
        KeyError,
        RuntimeError,
        NotImplementedError,
        ValueError,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
    ) as exc:
        raise ArchiveError(
            f"not a readable package archive: {error_detail(exc, at=archive_path)}"
        ) from exc


def _validate_central_directory_limits(archive: IO[bytes]) -> None:
    """Reject ZIP64, malformed, and oversized directories before :mod:`zipfile` reads them."""

    archive.seek(0, os.SEEK_END)
    file_size = archive.tell()
    tail_size = min(file_size, 65_577)
    archive.seek(-tail_size, os.SEEK_END)
    tail = archive.read(tail_size)
    signature = b"PK\x05\x06"
    search_end = len(tail)
    while (offset := tail.rfind(signature, 0, search_end)) >= 0:
        if offset + 22 <= len(tail):
            entries = int.from_bytes(tail[offset + 10 : offset + 12], "little")
            directory_size = int.from_bytes(tail[offset + 12 : offset + 16], "little")
            comment_size = int.from_bytes(tail[offset + 20 : offset + 22], "little")
            if offset + 22 + comment_size == len(tail):
                if tail[offset - 20 : offset - 16] == _ZIP64_LOCATOR_SIGNATURE:
                    raise ArchiveError("ZIP64 package archives are not supported")
                if entries == 0xFFFF or entries > MAX_ARCHIVE_ENTRIES:
                    raise ArchiveError(_too_many_entries())
                if directory_size > MAX_ARCHIVE_CENTRAL_DIRECTORY_SIZE:
                    raise ArchiveError(
                        "package archive ZIP metadata exceeds the "
                        f"{MAX_ARCHIVE_CENTRAL_DIRECTORY_SIZE // _MIB} MiB limit"
                    )
                directory_start = file_size - tail_size + offset - directory_size
                if directory_start < 0:
                    raise _damaged_archive("its ZIP entry list is longer than the file")
                archive.seek(directory_start)
                remaining = directory_size
                actual_entries = 0
                while remaining:
                    header = archive.read(_CENTRAL_DIRECTORY_HEADER_SIZE)
                    if (
                        len(header) != _CENTRAL_DIRECTORY_HEADER_SIZE
                        or header[:4] != _CENTRAL_DIRECTORY_SIGNATURE
                    ):
                        raise _damaged_archive("its ZIP entry list is not where the file says")
                    variable_size = sum(
                        int.from_bytes(header[start : start + 2], "little")
                        for start in (28, 30, 32)
                    )
                    record_size = _CENTRAL_DIRECTORY_HEADER_SIZE + variable_size
                    if record_size > remaining:
                        raise _damaged_archive("its ZIP entry list is cut short")
                    actual_entries += 1
                    if actual_entries > MAX_ARCHIVE_ENTRIES:
                        raise ArchiveError(_too_many_entries())
                    archive.seek(variable_size, os.SEEK_CUR)
                    remaining -= record_size
                if actual_entries != entries:
                    raise _damaged_archive(
                        f"it lists {actual_entries} ZIP entries, not the {entries} it declares"
                    )
                return
        search_end = offset


def _package_root(path: Path) -> Path:
    if path.is_symlink():
        raise ArchiveError(
            f"package root {path} is a symbolic link; use the directory it points to"
        )
    if not path.is_dir():
        problem = "is not a directory" if path.exists() else "does not exist"
        raise ArchiveError(f"package root {path} {problem}")
    return path.resolve()


def _capture_source_root(root: Path) -> _SourceRoot:
    """Open *root* before collection so later rebinding cannot change its identity."""

    source_fd: int | None = None
    try:
        source_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        os.fstat(source_fd)
        return _SourceRoot(source_fd)
    except OSError as exc:
        if source_fd is not None:
            os.close(source_fd)
        raise ArchiveError(
            f"cannot inspect package root {root}: {error_detail(exc, at=root)}"
        ) from exc


def _directory_identity(result: os.stat_result) -> _DirectoryIdentity:
    """Return the identity represented by an already-open directory stat result."""

    return _DirectoryIdentity(result.st_dev, result.st_ino)


def _as_archive_error(operation: Callable[[], T]) -> T:
    """Present a shared distribution-view failure as an archive failure."""

    try:
        return operation()
    except DistributionError as exc:
        raise ArchiveError(str(exc)) from exc


def _source_paths(root: Path) -> tuple[Path, ...]:
    """Return every source descendant, refusing directories that cannot be read."""

    return _as_archive_error(lambda: source_paths(root))


def _validate_destination(root: Path, destination: Path) -> None:
    """Reject destinations that could overwrite a source-tree file."""

    if destination.resolve().is_relative_to(root):
        raise _destination_inside_root(destination)
    try:
        destination_stat = destination.stat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise _uninspectable_destination(destination, exc) from exc
    destination_identity = (destination_stat.st_dev, destination_stat.st_ino)
    for source in _source_paths(root):
        try:
            source_stat = source.stat()
        except OSError as exc:
            raise ArchiveError(
                f"cannot inspect package source {source}: {error_detail(exc, at=source)}"
            ) from exc
        if (
            stat.S_ISREG(source_stat.st_mode)
            and (
                source_stat.st_dev,
                source_stat.st_ino,
            )
            == destination_identity
        ):
            raise ArchiveError(
                f"package archive destination {destination} is the same file as package "
                f"source {source}"
            )


def _source_distribution_manifest(root: Path) -> tuple[PackageManifest, PackageManifest, str]:
    """Build a source tree's own and distributed manifests and its entry prefix.

    Both manifests' commands already include the package's own source-declared
    registrations, so an archive carries the same complete command table an
    installed store package does.
    """
    # Imported lazily so agnette.packages.archive stays importable without the AgL
    # parser for operations that never read a source tree's manifest; baking in
    # source-declared commands always needs it.
    from agnette.packages.discipline import DisciplineError
    from agnette.packages.model import PackageInfo
    from agnette.packages.source_commands import package_with_source_commands

    try:
        source_manifest = package_with_source_commands(PackageInfo.live_source(root)).manifest
    except (DisciplineError, ManifestError) as exc:
        raise ArchiveError(str(exc)) from exc
    manifest = distribution_manifest(source_manifest)
    return source_manifest, manifest, _entry_prefix(manifest)


def _archive_distribution(root: Path) -> tuple[PackageManifest, str, dict[str, bytes]]:
    """Build the manifest and selected content set for a portable archive."""
    _source, manifest, prefix = _source_distribution_manifest(root)
    _archive_path(prefix + MANIFEST_NAME)
    contents = _archive_contents(root, manifest)
    _validate_content_paths(prefix, contents)
    return manifest, prefix, contents


def _archive_contents(root: Path, manifest: PackageManifest) -> dict[str, bytes]:
    selected: list[tuple[str, Path, int]] = []
    for relative, path in _as_archive_error(lambda: distribution_files(root)):
        _archive_path(relative)
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ArchiveError(
                f"cannot inspect package file {path}: {error_detail(exc, at=path)}"
            ) from exc
        selected.append((relative, path, size))

    manifest_content = normalized_manifest(manifest)
    record_paths = sorted([MANIFEST_NAME, *(relative for relative, _, _ in selected)])
    record_size = len(
        serialize_record(tuple(RecordEntry(path, "0" * 64) for path in record_paths)).encode()
    )
    _validate_size_limits(
        len(selected) + 2,
        [
            *((relative, size) for relative, _, size in selected),
            (MANIFEST_NAME, len(manifest_content)),
            (RECORD_NAME, record_size),
        ],
    )

    contents = {MANIFEST_NAME: manifest_content}
    remaining = MAX_ARCHIVE_TOTAL_SIZE - len(manifest_content) - record_size
    for relative, path, _ in selected:
        limit = min(MAX_ARCHIVE_ENTRY_SIZE, remaining)
        contents[relative] = _read_source_file(
            path, limit, total_limited=limit < MAX_ARCHIVE_ENTRY_SIZE
        )
        remaining -= len(contents[relative])
    entries = _record_entries(contents)
    contents[RECORD_NAME] = serialize_record(entries).encode()
    _reject_casefolding_collisions(contents)
    return contents


def _read_source_file(path: Path, limit: int, *, total_limited: bool) -> bytes:
    """Read one source payload without exceeding archive size limits."""
    content = bytearray()
    try:
        with path.open("rb") as source:
            while chunk := source.read(min(_HASH_CHUNK_SIZE, limit - len(content) + 1)):
                content.extend(chunk)
                if len(content) > limit:
                    if total_limited:
                        raise ArchiveError(_total_too_large())
                    raise ArchiveError(_entry_too_large(path))
    except OSError as exc:
        raise ArchiveError(
            f"cannot read package file {path}: {error_detail(exc, at=path)}"
        ) from exc
    return bytes(content)


def _record_entries(contents: dict[str, bytes]) -> tuple[RecordEntry, ...]:
    return tuple(
        RecordEntry(path, hashlib.sha256(contents[path]).hexdigest()) for path in sorted(contents)
    )


def _metadata(manifest: PackageManifest, contents: dict[str, bytes]) -> ArchiveMetadata:
    entries = _record_from_bytes(contents[RECORD_NAME])
    return ArchiveMetadata(manifest, content_hash(entries))


def _entry_prefix(manifest: PackageManifest) -> str:
    return f"{manifest.name}-{manifest.version}/"


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=_ZIP_TIMESTAMP)
    info.create_system = 3
    info.external_attr = _FILE_MODE << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def _archive_layout(
    infos: list[zipfile.ZipInfo],
) -> tuple[str, str, str, dict[str, zipfile.ZipInfo]]:
    if not infos:
        raise ArchiveError("package archive is empty")
    _validate_size_limits(len(infos), ((info.filename, info.file_size) for info in infos))
    names = [info.filename for info in infos]
    for info in infos:
        if stat.S_ISLNK(info.external_attr >> 16):
            raise _foreign_archive(f"package archive entry {info.filename!r} is a symbolic link")
        if info.is_dir():
            raise _foreign_archive(f"package archive entry {info.filename!r} is a directory")
        _archive_path(info.filename)
        _validate_zip_info(info)
    for previous, name in pairwise(names):
        if name == previous:
            raise _foreign_archive(f"package archive repeats the entry {name!r}")
        if name < previous:
            raise _foreign_archive(
                f"package archive entries are not sorted: {name!r} comes after {previous!r}"
            )
    _reject_casefolding_collisions(names)
    _reject_file_descendant_conflicts(names)
    paths = tuple(PurePosixPath(name) for name in names)
    prefix_part = paths[0].parts[0]
    for path in paths:
        if path.parts[0] != prefix_part or len(path.parts) < 2:
            raise _foreign_archive(
                f"package archive entry {str(path)!r} is not in the one top-level "
                "NAME-VERSION directory that must hold every entry"
            )
    prefix = prefix_part + "/"
    manifest_name = prefix + MANIFEST_NAME
    record_name = prefix + RECORD_NAME
    missing = [name for name in (manifest_name, record_name) if name not in names]
    if missing:
        raise _foreign_archive(f"package archive has no {' and no '.join(missing)}")
    return prefix, manifest_name, record_name, dict(zip(names, infos, strict=True))


def _validate_size_limits(entry_count: int, sizes: Iterable[tuple[str, int]]) -> None:
    """Apply the archive reader's entry and expanded-size limits to ``(name, size)`` pairs."""

    if entry_count > MAX_ARCHIVE_ENTRIES:
        raise ArchiveError(_too_many_entries())
    total_size = 0
    for name, size in sizes:
        if size > MAX_ARCHIVE_ENTRY_SIZE:
            raise ArchiveError(_entry_too_large(name))
        total_size += size
        if total_size > MAX_ARCHIVE_TOTAL_SIZE:
            raise ArchiveError(_total_too_large())


def _validate_zip_info(info: zipfile.ZipInfo) -> None:
    expected_flags = 0 if info.filename.isascii() else _UTF8_FLAG
    if (
        info.date_time != _ZIP_TIMESTAMP
        or info.create_system != 3
        or info.create_version != 20
        or info.extract_version != 20
        or info.external_attr != _FILE_MODE << 16
        or info.internal_attr != 0
        or info.flag_bits != expected_flags
        or info.compress_type != zipfile.ZIP_DEFLATED
        or info.extra
        or info.comment
        or info.volume != 0
        or info.reserved != 0
    ):
        raise _foreign_archive(
            f"package archive entry {info.filename!r} has noncanonical ZIP metadata"
        )


def _archive_path(value: str) -> PurePosixPath:
    if not is_portable_relative_path(value):
        raise ArchiveError(
            f"package file path {value!r} is not a portable relative path "
            "('/'-separated names, with no backslash, colon, '.' or '..')"
        )
    path = PurePosixPath(value)
    if len(path.parts) > MAX_ARCHIVE_PATH_COMPONENTS:
        raise ArchiveError(
            f"package archive entry exceeds the {MAX_ARCHIVE_PATH_COMPONENTS}-component "
            f"path depth limit: {value!r}"
        )
    _validate_portable_components(path.parts, value)
    return path


def _validate_portable_components(parts: tuple[str, ...], value: str) -> None:
    for component in parts:
        stem = component.split(".", maxsplit=1)[0].casefold()
        if (
            len(component) > 255
            or component.endswith((".", " "))
            or any(ord(character) < 32 or character in '<>:"|?*' for character in component)
            or stem in {"con", "prn", "aux", "nul"}
            or (len(stem) == 4 and stem[:3] in {"com", "lpt"} and stem[3] in "123456789¹²³")
        ):
            raise ArchiveError(
                f"package file path {value!r} cannot be created on Windows because of the name "
                f"{component!r}; rename it"
            )


def _validate_content_paths(prefix: str, contents: dict[str, bytes]) -> None:
    _validate_size_limits(
        len(contents), ((path, len(content)) for path, content in contents.items())
    )
    for path in contents:
        _archive_path(prefix + path)
    _reject_casefolding_collisions(contents)


def _validate_prefix(prefix: str, manifest: PackageManifest) -> None:
    _archive_path(prefix + MANIFEST_NAME)
    if prefix != _entry_prefix(manifest):
        raise ArchiveError(
            f"package archive entries are under {prefix!r}, but its manifest "
            f"requires {_entry_prefix(manifest)!r}"
        )


def _manifest_from_bytes(content: bytes) -> PackageManifest:
    try:
        return load_manifest_text(content.decode())
    except (ManifestError, UnicodeDecodeError) as exc:
        raise ArchiveError(
            f"invalid {MANIFEST_NAME} in the package archive: {error_detail(exc)}"
        ) from exc


def _record_from_bytes(content: bytes) -> tuple[RecordEntry, ...]:
    try:
        entries = parse_record(content.decode())
    except (RecordError, UnicodeDecodeError) as exc:
        raise ArchiveError(f"invalid RECORD in the package archive: {error_detail(exc)}") from exc
    for entry in entries:
        _archive_path(entry.path)
    _reject_casefolding_collisions(entry.path for entry in entries)
    if entries != tuple(sorted(entries, key=record_path_key)):
        raise _foreign_archive("RECORD entries in the package archive are not sorted")
    if content != serialize_record(entries).encode():
        raise _foreign_archive("RECORD in the package archive is not in canonical form")
    return entries


def _stream_entry(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, sink: Callable[[bytes], None]
) -> None:
    """Feed one archive entry's bytes to *sink* in bounded chunks.

    ``zipfile`` never yields more than the declared size, which
    :func:`_archive_layout` already bounds by :data:`MAX_ARCHIVE_ENTRY_SIZE`;
    a shorter stream than declared is rejected once streaming completes.
    """

    size = 0
    with archive.open(info) as file:
        while chunk := file.read(_HASH_CHUNK_SIZE):
            size += len(chunk)
            sink(chunk)
    if size != info.file_size:
        raise ArchiveError(
            f"package archive entry {info.filename!r} holds {size} bytes, "
            f"not the {info.file_size} its ZIP metadata declares"
        )


def _read_entry(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    content = bytearray()
    _stream_entry(archive, info, content.extend)
    return bytes(content)


def _entry_digest(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    digest = hashlib.sha256()
    _stream_entry(archive, info, digest.update)
    return digest.hexdigest()


def _reject_file_descendant_conflicts(paths: Iterable[str]) -> None:
    """Reject ZIP entries that require one path to be both file and directory."""

    names = set(paths)
    for name in sorted(names):
        for parent in PurePosixPath(name).parents:
            if parent.as_posix() in names:
                raise _foreign_archive(
                    f"package archive entry {parent.as_posix()!r} is a file, "
                    f"but the entry {name!r} is inside it"
                )


def _reject_casefolding_collisions(paths: Iterable[str]) -> None:
    paths_by_folded_name: dict[str, str] = {}
    for path in paths:
        folded = path.casefold()
        existing = paths_by_folded_name.get(folded)
        if existing is not None and existing != path:
            raise ArchiveError(f"package paths collide by case: {existing!r} and {path!r}")
        paths_by_folded_name[folded] = path
