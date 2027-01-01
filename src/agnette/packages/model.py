"""Package identity and canonical module-file ownership."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import semver

from agnette.agl.modules.ids import ModuleId
from agnette.config.context import content_stamp, context_cached
from agnette.core import fs
from agnette.core.env import resolve_env
from agnette.core.path import lies_in
from agnette.core.toml import TomlDict, load_config_toml, toml_dict
from agnette.packages.layout import MODULE_TREE_DIRNAME, TEST_TREE_DIRNAME, StoreScope
from agnette.packages.manifest import (
    DependencySpec,
    PackageManifest,
    load_manifest_with_bytes,
)
from agnette.version import AGM_VERSION

if TYPE_CHECKING:
    from agnette.packages.store import PackageStore

PackageIdentity = tuple[str, str]

STD_PACKAGE_NAME = "std"
"""The name of AgM's managed, lockstep standard-library package."""


def canonical_package_identity(name: str, version: semver.Version) -> PackageIdentity:
    """Return an exact canonical identity, including semantic-version build metadata."""

    return name, str(version)


def is_std_package_name(name: str) -> bool:
    """Return whether *name* names AgM's managed, lockstep standard-library package."""

    return name == STD_PACKAGE_NAME


def std_compatibility_upper_bound(requirement: DependencySpec) -> semver.Version:
    """Return the exclusive AgM compatibility bound for a ``std`` requirement.

    Pre-1.0 releases are compatible within one minor line; stable releases
    are compatible within one major line.
    """

    version = requirement.version
    if version.major == 0:
        return semver.Version(0, version.minor + 1, 0)
    return semver.Version(version.major + 1, 0, 0)


def unmet_std_requirement(requirement: DependencySpec) -> str | None:
    """Describe an incompatible ``std`` dependency, or return ``None``.

    ``std`` is shipped by AgM rather than resolved like an ordinary package.
    Its version is a minimum within one compatible AgM release line. Callers
    prefix the returned clause with their own subject and raise their own
    error type.
    """

    running = semver.Version.parse(AGM_VERSION)
    upper_bound = std_compatibility_upper_bound(requirement)
    if requirement.version <= running < upper_bound:
        return None
    return (
        f"requires AgM >= {requirement.version}, < {upper_bound} via std, "
        f"but running AgM is {AGM_VERSION}"
    )


@dataclass(frozen=True, slots=True)
class ModuleTree:
    """A directory of a mounted package's modules.

    A file at ``<root>/<path>.agl`` has the module id
    ``<mount name>/<segments>/<path>``.
    """

    root: Path
    segments: tuple[str, ...] = ()

    @property
    def tests(self) -> bool:
        """Whether this tree holds test modules.

        A wildcard over such a tree leaves out directories holding their own package.
        """
        return self.segments == (TEST_TREE_DIRNAME,)

    def within(self, segments: tuple[str, ...]) -> tuple[str, ...] | None:
        """Return the part of *segments*, relative to the mount name, that lies in this tree.

        ``None`` when *segments* does not start with :attr:`segments`.
        """
        depth = len(self.segments)
        return segments[depth:] if segments[:depth] == self.segments else None

    def file_for(self, segments: tuple[str, ...]) -> Path | None:
        """Return the file this tree gives *segments*, relative to the mount name.

        ``None`` when they name no module of this tree; the file need not exist.
        """
        rest = self.within(segments)
        return self.root / ("/".join(rest) + ".agl") if rest else None


@dataclass(frozen=True, slots=True)
class PackageInfo:
    """A manifest paired with its canonical package-root directory.

    ``commands_complete`` is false for live source (:meth:`live_source`: a
    development checkout, path or editable dependency), whose manifest is
    loaded without the AST scan that merges a program's own ``@command``
    registrations in — a cost mounting a module root should not always pay.
    A reader of commands completes it on demand
    (:func:`agnette.packages.source_commands.complete_packages`, or
    :func:`~agnette.packages.source_commands.package_with_source_commands_or_declared`
    for one package), which always yields a package with this true.

    ``installed`` is true for an immutable store tree and false for live source
    (a development checkout or an editable selection). It is the package's
    origin, decided where the package is resolved, and is what makes its
    warnings the user's non-concern (:mod:`agnette.agl.warning_policy`).

    ``store`` is the store the package was resolved from; ``None`` for
    a package no store supplied, such as a development checkout.
    """

    root: Path
    manifest: PackageManifest
    commands_complete: bool = True
    installed: bool = False
    store: PackageStore | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", self.root.resolve())

    @property
    def store_scope(self) -> StoreScope | None:
        """The scope of :attr:`store`, ``None`` without one."""

        return None if self.store is None else self.store.scope

    def config(self) -> TomlDict:
        """Load the manifest's ``[config]`` values in effect (:func:`load_config_toml`).

        Parsed once for the same content and environment, since each ``@inherit`` reads them;
        the nested tables are shared and must not be changed.
        """

        path = self.root / "package.toml"
        return toml_dict(
            context_cached(
                ("package-config", path),
                (content_stamp((path,)), frozenset(resolve_env(None).items())),
                lambda: load_config_toml(path),
            ).get("config")
        )

    @classmethod
    def live_source(cls, root: Path, *, accepted: bool = False) -> PackageInfo:
        """Load the live source package at *root*, its command table still incomplete.

        An *accepted* package's manifest loads as
        :func:`~agnette.packages.manifest.load_installed_manifest` describes.
        """
        package, _ = cls.live_source_with_manifest_bytes(root, accepted=accepted)
        return package

    @classmethod
    def live_source_with_manifest_bytes(
        cls, root: Path, *, accepted: bool = False
    ) -> tuple[PackageInfo, bytes]:
        """Load live source and retain the original manifest bytes for hashing."""
        manifest, content = load_manifest_with_bytes(
            root / "package.toml", commands_complete=False, accepted=accepted
        )
        return cls(root, manifest, commands_complete=False), content

    @property
    def module_root(self) -> Path:
        return (self.root / MODULE_TREE_DIRNAME).resolve()

    @property
    def test_root(self) -> Path:
        return (self.root / TEST_TREE_DIRNAME).resolve()

    @property
    def module_trees(self) -> tuple[ModuleTree, ModuleTree]:
        """The module tree, then the test tree."""
        return (
            ModuleTree(self.module_root),
            ModuleTree(self.test_root, (TEST_TREE_DIRNAME,)),
        )

    def tree_of(self, path: Path) -> ModuleTree | None:
        """Return the tree of this package holding *path* (:func:`find_owner`), if any."""

        found = find_owner(path.resolve(), owned_trees((self,)))
        return None if found is None else found[0]

    def is_test_module(self, path: Path) -> bool:
        """Return whether *path* is a test module of this package: a file in its test tree."""

        tree = self.tree_of(path)
        return tree is not None and tree.tests

    def visible_dependencies(self, path: Path) -> Mapping[str, DependencySpec]:
        """Return the declared dependencies the module at *path* may import.

        A test module also sees ``[test.dependencies]``.
        """
        return self.manifest.required_dependencies(self.is_test_module(path))

    def module_path(self, segments: Sequence[str]) -> Path:
        """Return the file this package's trees give a module id.

        A module id names the package in its leading segment and the file
        beneath a tree in the rest, so a bare package name names no module.
        A ``tests/...`` id names the file of whichever tree holds it, and the
        test tree's when neither does. Raises :class:`ValueError` for segments
        this package does not name a module for, and
        :class:`~agnette.agl.modules.errors.AmbiguousModule` when both trees
        hold the id.
        """

        if len(segments) < 2 or segments[0] != self.manifest.name:
            raise ValueError(
                f"{'/'.join(segments)!r} is not a module of package {self.manifest.name!r}"
            )
        relative = tuple(segments[1:])
        candidates = [
            file for tree in self.module_trees if (file := tree.file_for(relative)) is not None
        ]
        held = {path.resolve(): path for path in candidates if fs.is_file(path)}
        if len(held) > 1:
            # Imported here: it loads the AgL syntax tree, which most ``agm`` commands never need.
            from agnette.agl.modules.errors import AmbiguousModule

            raise AmbiguousModule(ModuleId(segments=tuple(segments)), tuple(sorted(held)))
        return next(iter(held.values()), candidates[-1])

    def module_id_segments(self, path: Path) -> tuple[str, ...]:
        """Return the module-id segments this package gives a file in one of its trees.

        The inverse of :meth:`module_path`. Raises :class:`ValueError` for a
        path outside both trees.
        """

        tree = self.tree_of(path)
        if tree is None:
            raise ValueError(f"{path} is not in a tree of package {self.manifest.name!r}")
        relative = path.resolve().relative_to(tree.root).with_suffix("")
        return (self.manifest.name, *tree.segments, *relative.parts)


class VersionSelection(Protocol):
    """The version/editable shape ``select_satisfying`` needs from an active selection.

    A structural protocol lets this module accept ``activation.ActivePackage``
    (and any similar store-domain caller) without importing it, since
    ``activation`` itself imports this module. Read-only properties (rather
    than plain attributes) match a frozen dataclass's read-only fields.
    """

    @property
    def version(self) -> semver.Version: ...

    @property
    def editable(self) -> Path | None: ...


def select_satisfying(
    candidates: Sequence[PackageInfo], active: VersionSelection | None
) -> PackageInfo | None:
    """Return the greatest satisfying candidate, preferring the active build on a tie.

    Versions that compare equal can still differ in build metadata, so an
    exact match for the current selection wins over an equivalent sibling.
    This is the shared highest-satisfying-version choice made by installation, dependency
    validation, and activation-index rebuilding.
    """

    if not candidates:
        return None
    selected = candidates[0]
    for candidate in candidates[1:]:
        if candidate.manifest.version > selected.manifest.version or (
            candidate.manifest.version == selected.manifest.version
            and active is not None
            and active.editable is None
            and str(candidate.manifest.version) == str(active.version)
        ):
            selected = candidate
    return selected


OwnedTree = tuple[ModuleTree, PackageInfo]


def owned_trees(packages: tuple[PackageInfo, ...]) -> tuple[OwnedTree, ...]:
    """Return the trees of *packages* that can own a file, innermost first.

    A test tree inside its package's module tree owns nothing: its files are
    modules of the module tree.
    """

    owned: list[OwnedTree] = []
    for package in packages:
        modules, tests = package.module_trees
        owned.append((modules, package))
        if not tests.root.is_relative_to(modules.root):
            owned.append((tests, package))
    return tuple(sorted(owned, key=_tree_depth, reverse=True))


def find_owner(path: Path, trees: tuple[OwnedTree, ...]) -> OwnedTree | None:
    """Return the first of *trees* (:func:`owned_trees`) containing the canonical *path*."""

    return next((owned for owned in trees if lies_in(path, owned[0].root)), None)


def owning_package(path: Path, packages: tuple[PackageInfo, ...]) -> PackageInfo | None:
    """Return the package whose module or test tree canonically contains *path*.

    The innermost tree wins. Assets and manifests are deliberately not owned by
    this map: ownership is the module-loader policy seam, so only files under a
    tree qualify.
    """

    found = find_owner(path.resolve(), owned_trees(packages))
    return None if found is None else found[1]


def _tree_depth(owned: OwnedTree) -> int:
    """Order nested tree roots before their containing roots."""
    return len(str(owned[0].root))
