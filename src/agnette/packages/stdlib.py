"""Anchor-aware selection of the AgL standard-library package root.

The choice between a development ``std`` checkout containing the anchored
path, the active managed store package, and AgM's shipped tree is
package-domain work — development discovery, activation lookup, canonical
identity, store paths, and manifest loading — so it lives here rather than in
the configuration layer. ``agnette.config.module_roots`` handles only the
``AGM_STDLIB`` environment override and delegates everything else to
:func:`select_std_package`.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path

import semver

from agnette import stdlib_locator
from agnette.core import dry_run, fs
from agnette.packages.activation import PackageActivationError, load_activation_index
from agnette.packages.development import containing_development_package
from agnette.packages.errors import error_detail
from agnette.packages.layout import RECORD_NAME
from agnette.packages.manifest import ManifestError, load_manifest
from agnette.packages.model import (
    STD_PACKAGE_NAME,
    canonical_package_identity,
    is_std_package_name,
    owning_package,
)
from agnette.packages.store import PackageStore, StoreLayers
from agnette.version import AGM_VERSION


class StdlibResolutionError(RuntimeError):
    """Raised when the selected managed standard library cannot be used."""


class StdlibVersionMismatchError(StdlibResolutionError):
    """Raised when the active store ``std`` version differs from AgM's version."""

    def __init__(self, installed_version: str, running_version: str) -> None:
        super().__init__(
            f"active std package version {installed_version} does not match the running AgM "
            f"version {running_version}; re-run `just install` to install the matching std package"
        )


@dataclass(frozen=True, slots=True)
class StdlibSelection:
    """A selected standard-library root and its origin.

    ``installed`` is true for the store ``std`` package and the shipped tree,
    false for live source (a development checkout or a host override).
    """

    root: Path
    installed: bool


# ``(size, mtime_ns, ctime_ns, inode)``. ``ctime`` cannot be set from user space, so
# unlike size and mtime alone it also catches an edit under a restored mtime, a
# ``cp -p`` replacement and a permission change; the inode, a replaced file.
Stamp = tuple[int, int, int, int]
# A tree's files as ``(relative path, own stamp, target stamp)``; see :func:`_tree_signature`.
TreeSignature = tuple[tuple[str, Stamp, Stamp], ...]

# File digests of the shipped distribution per root, with the tree signature they were
# computed under; a long-lived process re-hashes only after the shipped tree changes.
_shipped_digests: dict[Path, tuple[TreeSignature, dict[str, str]]] = {}


def _stamp(status: os.stat_result) -> Stamp:
    return (status.st_size, status.st_mtime_ns, status.st_ctime_ns, status.st_ino)


def _directory_stamp(status: os.stat_result) -> Stamp:
    """A directory's identity: only its inode, as its size and times change with ``__pycache__``."""
    return (0, 0, 0, status.st_ino)


def _tree_signature(root: Path) -> TreeSignature:
    """Sorted ``(relative path, stamp, target stamp)`` of the tree's entries.

    Keep entries outside the distribution: command discovery scans the source
    module tree without distribution exclusions. Skip only regular Python
    bytecode files directly in ``__pycache__`` directories.

    A symlink carries its own stamp and its target's because distributions copy
    target content (a dangling or looping link repeats its own stamp). Directory
    paths end in ``/`` and carry only the inode, which detects replacements
    without tracking directory times. Raises :class:`OSError` for an unreadable tree.
    """
    files: list[tuple[str, Stamp, Stamp]] = []
    # Each directory with the prefix of its entries' relative paths. A plain run walks the
    # installed and the shipped tree, so paths are joined as text.
    pending = [(str(root), "")]
    root_stamp = _directory_stamp(root.stat())
    files.append(("/", root_stamp, root_stamp))
    while pending:
        parent, prefix = pending.pop()
        in_python_cache = f"/{prefix}".endswith("/__pycache__/")
        with os.scandir(parent) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append((entry.path, f"{prefix}{entry.name}/"))
                    directory = _directory_stamp(entry.stat(follow_symlinks=False))
                    files.append((f"{prefix}{entry.name}/", directory, directory))
                    continue
                own = entry.stat(follow_symlinks=False)
                if in_python_cache and entry.name.endswith(".pyc") and stat.S_ISREG(own.st_mode):
                    continue
                target = own
                if entry.is_symlink():
                    try:
                        target = entry.stat()
                    except OSError:
                        pass
                files.append((f"{prefix}{entry.name}", _stamp(own), _stamp(target)))
    return tuple(sorted(files))


def _shipped_tree_signature(root: Path) -> TreeSignature:
    try:
        return _tree_signature(root)
    except OSError as exc:
        raise StdlibResolutionError(
            f"cannot read the shipped standard library: {error_detail(exc)}"
        ) from exc


def _shipped_file_digests(root: Path, signature: TreeSignature, observed_ns: int) -> dict[str, str]:
    """Relative path to digest of the shipped distribution's files and its source manifest.

    Digests are those ``RECORD`` records; the source ``package.toml`` is listed
    too, though the installed tree's own manifest is rendered from it. *signature*
    is *root*'s tree signature, taken before hashing, and keys the per-process memo.
    """
    from agnette.packages.distribution import MANIFEST_NAME, DistributionError, distribution_files
    from agnette.packages.record import RecordError, file_digest

    cached = _shipped_digests.get(root)
    if cached is not None and cached[0] == signature:
        return cached[1]
    try:
        digests = {relative: file_digest(path) for relative, path in distribution_files(root)}
        digests[MANIFEST_NAME] = file_digest(root / MANIFEST_NAME)
    except (DistributionError, RecordError) as exc:
        raise StdlibResolutionError(f"cannot hash the shipped standard library: {exc}") from exc
    newest_ns = max(
        max(stamp[1], stamp[2]) for _, own, target in signature for stamp in (own, target)
    )
    if fs.is_settled(newest_ns, observed_ns):
        _shipped_digests[root] = (signature, digests)
    return digests


def _signature_text(
    store: PackageStore,
    version: semver.Version,
    shipped: Path,
    tree: TreeSignature,
    installed_tree: TreeSignature,
) -> tuple[str, int]:
    """The shipped-signature sidecar content for a store ``std``, and its newest timestamp.

    It ties the shipped root's path and *tree* signature to the stamps of the
    store tree and the source-manifest digest sidecar. Raises :class:`OSError` or
    :class:`ValueError` if ``RECORD`` or the digest sidecar cannot be stat-ed or is not regular.
    """
    record_path = store.canonical_package_path(STD_PACKAGE_NAME, version) / RECORD_NAME
    manifest_path = store.source_manifest_digest_path(STD_PACKAGE_NAME, version)
    record = _stamp(fs.regular_file_stat(record_path))
    manifest = _stamp(fs.regular_file_stat(manifest_path))
    payload: dict[str, object] = {
        "version": 5,
        "root": str(shipped.resolve()),
        "shipped": tree,
        "installed": installed_tree,
        "record": record,
        "source_manifest": manifest,
    }
    stamps = [
        record,
        manifest,
        *(
            stamp
            for signature in (tree, installed_tree)
            for _, own, target in signature
            for stamp in (own, target)
        ),
    ]
    newest_ns = max(max(stamp[1], stamp[2]) for stamp in stamps)
    return json.dumps(payload), newest_ns


def _matches_shipped(store: PackageStore, version: semver.Version, shipped: Path) -> bool:
    """Whether the store's ``std`` copy was installed from exactly the shipped source.

    Fast path: both tree signatures and the source-manifest sidecar's stamp
    equal those recorded by an earlier passing full check for this shipped root,
    so no hashing or parsing happens. The installed tree's parent stamp detects
    publication by rename, even when a rollback restores the original tree.

    Otherwise the full check: the ``RECORD`` must list the shipped
    distribution's files with the same digests and nothing else besides the
    rendered manifest, installed files must match their recorded digests, and
    both the source manifest digest and rendered manifest must match the shipped
    source. An unusable signature skips the fast path. An unusable ``RECORD`` or
    digest sidecar, or a failed command scan, counts as a mismatch. The shipped files
    are hashed at most once per settled tree change; failure raises :class:`StdlibResolutionError`.
    A passing full check records the signature, best-effort, only when every
    stamp is settled (:func:`agnette.core.fs.is_settled`), so an edit made within
    timestamp granularity of a stamp can never be vouched for.
    """
    observed_ns = time.time_ns()
    tree = _shipped_tree_signature(shipped)
    signature_path: Path | None = None
    try:
        package_path = store.canonical_package_path(STD_PACKAGE_NAME, version)
        parent = package_path.parent
        parent_stamp = _stamp(parent.stat())
        installed_tree = _tree_signature(package_path)
        current, newest_ns = _signature_text(store, version, shipped, tree, installed_tree)
        try:
            signature_path = store.shipped_signature_path(STD_PACKAGE_NAME, version)
            fs.regular_file_stat(signature_path)
            if fs.read_text(signature_path) == current:
                return _stamp(parent.stat()) == parent_stamp
        except (OSError, ValueError):
            pass
        from agnette.packages.record import RecordError, file_digest, parse_record

        entries = parse_record(fs.read_text(package_path / RECORD_NAME))
        recorded = fs.read_text(store.source_manifest_digest_path(STD_PACKAGE_NAME, version))
    except (OSError, ValueError):
        return False
    # The full check's machinery loads the AgL front end: only it pays for that.
    from agnette.packages.discipline import DisciplineError
    from agnette.packages.distribution import MANIFEST_NAME, normalized_manifest
    from agnette.packages.manifest import distribution_manifest
    from agnette.packages.model import PackageInfo
    from agnette.packages.source_commands import package_with_source_commands

    expected = _shipped_file_digests(shipped, tree, observed_ns)
    installed = {entry.path: entry.digest for entry in entries if entry.path != MANIFEST_NAME}
    installed[MANIFEST_NAME] = recorded
    if installed != expected:
        return False
    try:
        source = package_with_source_commands(PackageInfo.live_source(shipped))
        rendered = normalized_manifest(distribution_manifest(source.manifest))
    except DisciplineError:
        # Command discovery can hit unfinished modules excluded from the distribution.
        return False
    except ManifestError as exc:
        raise StdlibResolutionError(
            f"cannot render the shipped standard library manifest: {exc}"
        ) from exc
    if next((entry.digest for entry in entries if entry.path == MANIFEST_NAME), None) != (
        hashlib.sha256(rendered).hexdigest()
    ):
        return False
    paths = {path for path, _, _ in installed_tree if not path.endswith("/")}
    if paths != {entry.path for entry in entries} | {RECORD_NAME}:
        return False
    try:
        for entry in entries:
            path = package_path / entry.path
            if not stat.S_ISREG(path.lstat().st_mode) or file_digest(path) != entry.digest:
                return False
        if _stamp(parent.stat()) != parent_stamp:
            return False
    except (OSError, RecordError):
        return False
    newest_ns = max(newest_ns, parent_stamp[1], parent_stamp[2])
    if (
        signature_path is not None
        and fs.is_settled(newest_ns, observed_ns)
        and not dry_run.enabled()
    ):
        try:
            fs.write_text_atomic(signature_path, current)
        except OSError:
            pass
    return True


def select_std_package(store: PackageStore, *, anchor: Path | None = None) -> StdlibSelection:
    """Select the AgL standard library, with its origin.

    A development ``std`` checkout whose module tree contains *anchor* wins
    outright, so working inside the standard library resolves it from the tree
    being edited rather than from a possibly stale installed copy. Otherwise an
    active immutable store ``std`` package wins, but only when its version
    exactly matches the running AgM binary and it was installed from exactly
    the shipped files and manifest; a missing tree or failed integrity check
    falls back to the shipped tree. Invalid activation or installed manifest,
    a non-directory tree, and a version mismatch raise a resolution error.
    Without an active store package, AgM uses the stdlib bundled in an installed
    wheel or the repository ``packages/stdlib/`` tree in a source checkout.
    ``std`` is global-only, so only the global *store* is consulted.
    """
    if anchor is not None:
        checkout = _anchoring_std_checkout(anchor, store)
        if checkout is not None:
            return StdlibSelection(checkout, installed=False)
    try:
        active = load_activation_index(store).packages.get(STD_PACKAGE_NAME)
    except PackageActivationError as exc:
        raise StdlibResolutionError(f"cannot resolve active std package: {exc}") from exc
    if active is not None:
        if active.editable is not None:
            raise StdlibResolutionError("the managed std package cannot be editable")
        installed_version = str(active.version)
        if canonical_package_identity(
            STD_PACKAGE_NAME, active.version
        ) != canonical_package_identity(STD_PACKAGE_NAME, semver.Version.parse(AGM_VERSION)):
            raise StdlibVersionMismatchError(installed_version, AGM_VERSION)
        try:
            store_stdlib = store.canonical_package_path(STD_PACKAGE_NAME, active.version)
        except ValueError as exc:
            raise StdlibResolutionError(f"cannot resolve active std package: {exc}") from exc
        if store_stdlib.exists():
            if not store_stdlib.is_dir():
                raise StdlibResolutionError(
                    f"active std package at {store_stdlib} is not a directory"
                )
            try:
                manifest = load_manifest(store_stdlib / "package.toml")
                if canonical_package_identity(
                    manifest.name, manifest.version
                ) != canonical_package_identity(STD_PACKAGE_NAME, active.version):
                    raise StdlibResolutionError(
                        f"active std package at {store_stdlib} declares {manifest.name!r} version "
                        f"{manifest.version}, not the activated std {active.version}"
                    )
            except ManifestError as exc:
                raise StdlibResolutionError(f"cannot load the active std package: {exc}") from exc
            shipped = _shipped_selection()
            if _matches_shipped(store, active.version, shipped.root):
                return StdlibSelection(store_stdlib, installed=True)
            return shipped

    return _shipped_selection()


def _shipped_selection() -> StdlibSelection:
    shipped = stdlib_locator.shipped_stdlib_root()
    if not shipped.is_dir():
        raise StdlibResolutionError(f"shipped standard library is missing at {shipped}")
    return StdlibSelection(shipped, installed=True)


def _anchoring_std_checkout(anchor: Path, store: PackageStore) -> Path | None:
    """Return the development ``std`` checkout whose modules contain *anchor*.

    *anchor* is a file being compiled or a working directory. It selects a
    checkout only from inside that checkout's own module or test tree, so an unrelated
    package that happens to be named ``std`` stays inert for the files beside
    it: a standard-library module resolves the library it belongs to, and
    nothing else does.

    Only the global store is excluded from discovery: ``std`` is global-only,
    so no project store tree is ever ``std``.

    An unusable manifest or store layout leaves the anchor unclassified: the
    fault is reported where packages are discovered, so stdlib selection
    simply falls through to the store and shipped trees.
    """

    try:
        package = containing_development_package(StoreLayers(store), anchor)
    except ValueError:
        return None
    if package is None or not is_std_package_name(package.manifest.name):
        return None
    if owning_package(anchor, (package,)) is None:
        return None
    return package.root
