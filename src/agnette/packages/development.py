"""Discovery of package roots from a development directory.

A development tree is live source, so its manifest's command table is
incomplete until the commands its own programs register are merged in
(:mod:`agnette.packages.source_commands`). Discovery loads manifests with
``commands_complete=False`` for that reason (:meth:`PackageInfo.live_source`);
it mounts module roots and resolves dependencies, and never reads the command
table. ``agm exec`` completes the selected program's owning package's table, and
the other mounted packages' only to resolve ``@inherit`` (``commands/exec_program.py``).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import semver

from agnette.core.path import display_path
from agnette.packages.manifest import DependencySpec
from agnette.packages.model import PackageInfo
from agnette.packages.store import StoreLayers
from agnette.packages.walk import is_package


def containing_development_package(stores: StoreLayers, anchor: Path) -> PackageInfo | None:
    """Return the nearest development package at or above *anchor*.

    ``None`` when no ancestor carries a manifest, or when the nearest one is
    an immutable tree of either store — a store entry is owned by active package
    selection rather than by development discovery.
    """

    package_root = _containing_package_root(anchor)
    if package_root is None:
        return None
    canonical_root = package_root.resolve()
    package = PackageInfo.live_source(canonical_root, accepted=True)
    manifest = package.manifest
    if stores.is_package_root(canonical_root, manifest.name, manifest.version):
        return None
    return package


def discover_development_packages(stores: StoreLayers, anchor: Path) -> tuple[PackageInfo, ...]:
    """Return the containing development package and its path dependency closure.

    A development package is selected only by an ancestor ``package.toml`` of
    the host's source directory. Its mounted dependencies are the manifests at
    explicitly declared relative ``[dependencies]`` ``path`` sources, plus the
    containing package's own ``[test.dependencies]`` ones when *anchor* is one of
    its test modules. This deliberately does not scan loose module roots. Each
    path source must match its dependency key and minimum version. An immutable
    store entry is left to active package selection rather than being
    reclassified as development source.
    """

    seed = containing_development_package(stores, anchor)
    if seed is None:
        return ()
    packages: dict[Path, PackageInfo] = {}
    roots_by_name: dict[str, Path] = {}

    def add(package: PackageInfo, declared: Mapping[str, DependencySpec]) -> None:
        canonical_root = package.root
        manifest = package.manifest
        if stores.is_package_root(canonical_root, manifest.name, manifest.version):
            return
        if canonical_root in packages:
            return
        previous_root = roots_by_name.setdefault(manifest.name, canonical_root)
        if previous_root != canonical_root:
            raise ValueError(
                f"path dependencies resolve package {manifest.name!r} from both "
                f"{display_path(previous_root)} and {display_path(canonical_root)}"
            )
        packages[canonical_root] = package
        for dependency_name, dependency in declared.items():
            if dependency.path is None:
                continue
            dependency_root = canonical_root / dependency.path
            if dependency_root.is_symlink():
                raise ValueError(
                    f"dependency {dependency_name!r} of package {manifest.name!r} cannot use "
                    f"symbolic-link path {display_path(dependency_root)}; "
                    "use the directory it points to"
                )
            dependency_root = dependency_root.resolve()
            if is_package(dependency_root):
                found = _declared_dependency(
                    dependency_root, dependency_name, dependency.version, owner=manifest.name
                )
                add(found, found.manifest.dependencies)

    # A directory anchor names no module, even one inside the test tree.
    add(seed, seed.manifest.dependencies if anchor.is_dir() else seed.visible_dependencies(anchor))
    return tuple(packages.values())


def _declared_dependency(
    root: Path, name: str, minimum: semver.Version, *, owner: str
) -> PackageInfo:
    """Load the package at *owner*'s declared path source, checking identity and floor."""

    package = PackageInfo.live_source(root, accepted=True)
    manifest = package.manifest
    declared = f"dependency {name!r} of package {owner!r}"
    if manifest.name != name:
        raise ValueError(
            f"{declared} has path {display_path(root)}, which holds package {manifest.name!r}"
        )
    if manifest.version < minimum:
        raise ValueError(
            f"{declared} requires at least {minimum}, but its path {display_path(root)} "
            f"holds version {manifest.version}"
        )
    return package


def _containing_package_root(anchor: Path) -> Path | None:
    """Find the nearest directory at or above *anchor* with a manifest."""

    directory = anchor.resolve()
    if not directory.is_dir():
        directory = directory.parent
    while True:
        if is_package(directory):
            return directory
        if directory == directory.parent:
            return None
        directory = directory.parent
