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

from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import cast

import semver

from agnette.packages.activation import PackageActivationError, load_activation_index
from agnette.packages.development import containing_development_package
from agnette.packages.distribution import distribution_entries
from agnette.packages.manifest import ManifestError, load_manifest
from agnette.packages.model import (
    STD_PACKAGE_NAME,
    canonical_package_identity,
    is_std_package_name,
    owning_package,
)
from agnette.packages.record import RecordError, content_hash, read_record
from agnette.packages.store import PackageStore, StoreLayers
from agnette.stdlib_locator import shipped_stdlib_root
from agnette.version import AGM_VERSION


class StdlibResolutionError(RuntimeError):
    """Raised when the selected managed standard library cannot be used."""


class StdlibVersionMismatchError(StdlibResolutionError):
    """Raised when the active store ``std`` version differs from AgM's version."""

    def __init__(self, installed_version: str, running_version: str) -> None:
        super().__init__(
            f"Active std package version {installed_version} does not match running AgM version "
            f"{running_version}. Re-run `just install` to install the matching std package."
        )


@dataclass(frozen=True, slots=True)
class StdlibSelection:
    """A selected standard-library root and its origin.

    ``installed`` is true for the store ``std`` package and the shipped tree,
    false for live source (a development checkout or a host override).
    """

    root: Path
    installed: bool


def _hash_distribution(root: Path) -> str:
    return content_hash(distribution_entries(root, load_manifest(root / "package.toml")))


# Content identity of the shipped distribution at a root, hashed once per process.
_shipped_content_hash = cast(Callable[[Path], str], lru_cache(maxsize=None)(_hash_distribution))


def _matches_shipped(store_stdlib: Path, shipped: Path) -> bool:
    """Whether the installed tree's ``RECORD`` carries the shipped content identity.

    Reads one small file; a missing or malformed ``RECORD`` counts as a mismatch.
    """
    try:
        return content_hash(read_record(store_stdlib)) == _shipped_content_hash(shipped)
    except RecordError:
        return False


def select_std_package(store: PackageStore, *, anchor: Path | None = None) -> StdlibSelection:
    """Select the AgL standard library, with its origin.

    A development ``std`` checkout whose module tree contains *anchor* wins
    outright, so working inside the standard library resolves it from the tree
    being edited rather than from a possibly stale installed copy. Otherwise an
    active immutable store ``std`` package wins, but only when its version
    exactly matches the running AgM binary and whose content identity equals the
    shipped tree's: a same-version but stale copy is bypassed, never served.
    Without an active store package,
    AgM uses the stdlib bundled in an installed wheel or the repository
    ``packages/stdlib/`` tree in a source checkout. ``std`` is global-only, so only
    the global *store* is consulted.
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
                        f"active std package at {store_stdlib} does not match its activation"
                    )
            except ManifestError as exc:
                raise StdlibResolutionError(
                    f"cannot read active std package manifest at {store_stdlib}: {exc}"
                ) from exc
            shipped = _shipped_selection()
            if _matches_shipped(store_stdlib, shipped.root):
                return StdlibSelection(store_stdlib, installed=True)
            return shipped

    return _shipped_selection()


def _shipped_selection() -> StdlibSelection:
    shipped = shipped_stdlib_root()
    if not shipped.is_dir():
        raise StdlibResolutionError(f"shipped standard library is missing at {shipped}")
    return StdlibSelection(shipped, installed=True)


def _anchoring_std_checkout(anchor: Path, store: PackageStore) -> Path | None:
    """Return the development ``std`` checkout whose modules contain *anchor*.

    *anchor* is a file being compiled or a working directory. It selects a
    checkout only from inside that checkout's own module tree, so an unrelated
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
