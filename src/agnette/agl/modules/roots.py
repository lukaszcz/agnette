"""Root-set types and assembly for the AgL module system."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from agnette.agl.modules.ids import ModuleId
from agnette.core.path import expand_home
from agnette.packages.layout import MODULE_TREE_DIRNAME
from agnette.packages.model import (
    STD_PACKAGE_NAME,
    ModuleTree,
    OwnedTree,
    PackageInfo,
    find_owner,
    owned_trees,
)


@dataclass(frozen=True, slots=True)
class RootSet:
    """The module-search surface of one invocation: loose roots plus mounts.

    A *loose* root in :attr:`roots` resolves any id as ``<root>/<id>.agl``.  A
    *mount* binds one top-level id segment to module trees
    (:class:`~agnette.packages.model.ModuleTree`), so ``<name>/<rest>`` resolves
    inside them and nothing else under the mounted package's root is a module
    unless the same directory is also supplied as a loose root.  Each package in
    :attr:`packages` mounts its declared name with its module and test trees, and
    each standard-library root in :attr:`stdlib_roots` mounts ``std`` with its
    module tree only; a library root that is also mounted as a package
    contributes that tree once.  :attr:`invocation_root` is the loose root
    the invocation started from (an entry file's directory, or the cwd for
    inline code); ``None`` when it is absent or the entry is a package's file.

    All paths stored here are absolute and canonical (``Path.resolve()``
    applied).  The set is unordered by design — an AgL module id must resolve
    to *at most one* file across every loose root and mount (ambiguity is an
    error).  Use :meth:`sorted_roots` for deterministic output in diagnostics
    and :meth:`module_trees` for the mounts a resolution consults.

    A module's *origin* is installed or local. A file in a tree of an
    installed package (:attr:`PackageInfo.installed`) is installed, as is a file
    of a standard-library root when :attr:`stdlib_installed` (the store or
    shipped tree); everything else — development checkouts, a host override,
    loose roots — is local. The innermost owning package decides.

    The mount and ownership tables are derived once here in ``__post_init__``,
    and each path's owner is looked up once, since a module id is resolved
    against the same :class:`RootSet` many times (once per import edge, and
    once per matched file during wildcard expansion).
    """

    roots: frozenset[Path]
    packages: tuple[PackageInfo, ...] = ()
    stdlib_roots: frozenset[Path] = frozenset()
    stdlib_installed: bool = False
    invocation_root: Path | None = None
    _sorted_roots: tuple[Path, ...] = field(init=False, repr=False, compare=False)
    _module_trees: dict[str, tuple[ModuleTree, ...]] = field(init=False, repr=False, compare=False)
    _owned_trees: tuple[OwnedTree, ...] = field(init=False, repr=False, compare=False)
    _owners: dict[Path, OwnedTree | None] = field(
        init=False, repr=False, compare=False, default_factory=dict
    )

    def __post_init__(self) -> None:
        trees: dict[str, set[ModuleTree]] = {}
        for package in self.packages:
            trees.setdefault(package.manifest.name, set()).update(package.module_trees)
        for stdlib_root in self.stdlib_roots:
            trees.setdefault(STD_PACKAGE_NAME, set()).add(
                ModuleTree((stdlib_root / MODULE_TREE_DIRNAME).resolve())
            )
        sorted_roots: tuple[Path, ...] = tuple(sorted(self.roots))
        module_trees: dict[str, tuple[ModuleTree, ...]] = {
            name: tuple(sorted(found, key=_tree_root)) for name, found in trees.items()
        }
        object.__setattr__(self, "_sorted_roots", sorted_roots)
        object.__setattr__(self, "_module_trees", module_trees)
        object.__setattr__(self, "_owned_trees", owned_trees(self.packages))

    def owned_tree(self, path: Path) -> OwnedTree | None:
        """Return the mounted package tree holding *path*, with its package, if any."""
        if path not in self._owners:
            self._owners[path] = find_owner(path, self._owned_trees)
        return self._owners[path]

    def owning_package(self, path: Path) -> PackageInfo | None:
        """Return the mounted package whose tree holds *path*, if any."""
        owned = self.owned_tree(path)
        return None if owned is None else owned[1]

    def sorted_roots(self) -> tuple[Path, ...]:
        """Return the loose roots sorted lexicographically for deterministic diagnostics."""
        return self._sorted_roots

    def module_trees(self, name: str) -> tuple[ModuleTree, ...]:
        """Return the module trees mounted for a top-level id segment.

        Sorted by directory and deduplicated, so a library root mounted both as
        the standard library and as its own ``std`` package is searched once.
        """
        return self._module_trees.get(name, ())

    def package_module_id_for(self, path: Path) -> ModuleId | None:
        """Return the module id a mounted package gives *path*, if one owns it.

        A package declares its module trees, so a file inside one has a
        module identity independent of how it was reached: the loader keys a
        directly executed or checked package file by this id rather than by the
        anonymous entry sentinel, and the command layer routes its
        configuration under the same path.  ``None`` for a file no mounted
        package owns — a loose root is where the user happened to invoke the
        tool, not a declaration that its files are modules.
        """
        package = self.owning_package(path)
        if package is None:
            return None
        return ModuleId(segments=package.module_id_segments(path))

    def owner_of(self, module_id: ModuleId, path: Path | None) -> Path | None:
        """Return the owner of the module *module_id* loaded from the canonical *path*.

        The owner is the root or mount the module resolved through: the tree of
        the package mounting its id (the standard library's tree for
        ``std``), else the loose root holding it.  An entry has no resolvable
        id: it belongs to the package owning its file, else to the invocation
        root (the cwd for an inline entry); likewise ``None`` when nothing does.
        """
        if module_id.is_entry:
            owned = None if path is None else self.owned_tree(path)
            return self.invocation_root if owned is None else owned[0].root
        segments = module_id.segments
        if len(segments) > 1:
            for tree in self.module_trees(segments[0]):
                file = tree.file_for(segments[1:])
                if file is not None and file.resolve() == path:
                    return tree.root
        relative = module_id.relpath().replace("/", os.sep)
        return next(
            (root for root in self._sorted_roots if (root / relative).resolve() == path), None
        )

    def resource_root(self, path: Path) -> Path:
        """Return the directory that anchors the resource calls of the module file *path*."""
        package = self.owning_package(path)
        if package is not None:
            return package.root
        return next(
            (root for root in self.stdlib_roots if path.resolve().is_relative_to(root)),
            path.parent,
        )

    def is_installed(self, path: Path) -> bool:
        """Return whether the module file *path* is part of an installed dependency.

        The origin the dependency warning cap keys on
        (:mod:`agnette.agl.warning_policy`).
        """
        package = self.owning_package(path)
        if package is not None:
            return package.installed
        return self.stdlib_installed and self.is_standard_library_path(path)

    def is_standard_library_path(self, path: Path) -> bool:
        """Return whether *path* belongs to a host-selected standard-library root."""
        canonical_path = path.resolve()
        return any(canonical_path.is_relative_to(stdlib_root) for stdlib_root in self.stdlib_roots)


def _tree_root(tree: ModuleTree) -> Path:
    return tree.root


def _canonicalize(path: Path) -> Path:
    """Expand user (~), make absolute, and resolve symlinks/relative components."""
    expanded = Path(expand_home(str(path)))
    return expanded.resolve()


def root_path(raw: str, base: Path) -> Path:
    """Return the configured or ``-I`` root *raw*, user-expanded and anchored at *base*."""
    path = Path(expand_home(raw))
    return path if path.is_absolute() else base / path


def assemble_roots(
    *,
    invocation_root: Path | None,
    stdlib_root: Path,
    lib_root: Path | None,
    configured: Iterable[tuple[str, Path]],
    cli: Iterable[str],
    cwd: Path,
    package_roots: Iterable[PackageInfo] = (),
    stdlib_installed: bool = False,
) -> RootSet:
    """Assemble a :class:`RootSet` from all root sources.

    Parameters
    ----------
    invocation_root:
        The cwd (for ``exec -c``) or a loose entry file's directory. ``None``
        keeps a package-owned entry's directory from becoming a loose root.
    stdlib_root:
        The selected standard-library package root (normally the active
        ``<AgM home>/packages/std/<AgM version>`` tree); dropped if it does
        not exist.  It mounts ``std`` rather than becoming a loose root, so
        only its module tree is importable.
    lib_root:
        The global library root (e.g. ``~/.agm/lib``), or ``None`` if not
        configured.  Applied as-is; caller supplies the default if desired.
    configured:
        ``(raw_path, origin_dir)`` pairs from AgM config, already interpolated
        by :func:`agnette.config.module_roots.load_module_roots`.  Relative
        *raw_path* values are resolved against *origin_dir* (the directory of
        the config file that declared them).
    cli:
        Raw path strings from the ``-I``/``--module-path`` CLI flag.  Relative
        paths are resolved against *cwd*.
    cwd:
        Current working directory; used to resolve relative CLI paths.
    package_roots:
        Packages to mount, regardless of whether their roots come from a
        development directory or a package store.  A mount exposes only the
        package's module and test trees; the root itself becomes a loose root only when
        some other source supplies the same path.  A ``std`` package belongs
        here only when *stdlib_root* already selected that very tree, so the
        standard library keeps exactly one mount while still owning the files
        under it.
    stdlib_installed:
        Whether *stdlib_root* is an installed tree (the store or shipped
        library) rather than live source; see :meth:`RootSet.is_installed`.

    Loose roots are user-expanded, made absolute, and canonicalized before
    de-duplication.  Roots that are no directory and packages that do not exist
    are dropped silently (hosts report a missing configured or CLI root; resolution
    errors are reported later by the resolver, which lists the searched set).
    """
    canonical_roots: set[Path] = set()

    def _add(path: Path) -> None:
        canonical_path = _canonicalize(path)
        if canonical_path.is_dir():
            canonical_roots.add(canonical_path)

    # 1. Invocation root
    canonical_invocation_root: Path | None = None
    if invocation_root is not None:
        _add(invocation_root)
        canonical_invocation_root = _canonicalize(invocation_root)
        if not canonical_invocation_root.exists():
            canonical_invocation_root = None

    # 2. Global library root
    if lib_root is not None:
        _add(lib_root)

    # 3. Configured roots — relative paths resolve against their origin dir
    for raw, origin_dir in configured:
        _add(root_path(raw, origin_dir))

    # 4. CLI roots — relative paths resolve against cwd
    for raw in cli:
        _add(root_path(raw, cwd))

    # 5. Standard-library root. Keep its distinct identity so package
    # visibility can admit host-provided modules without admitting loose roots.
    stdlib_roots: set[Path] = set()
    canonical_stdlib_root = _canonicalize(stdlib_root)
    if canonical_stdlib_root.exists():
        stdlib_roots.add(canonical_stdlib_root)

    # 6. Package mounts. Keep the package metadata only when its root exists,
    # so ownership policy and resolver see the same selection.
    mounted_packages = tuple(
        package for package in package_roots if _canonicalize(package.root).exists()
    )

    return RootSet(
        roots=frozenset(canonical_roots),
        packages=mounted_packages,
        stdlib_roots=frozenset(stdlib_roots),
        stdlib_installed=stdlib_installed,
        invocation_root=canonical_invocation_root,
    )
