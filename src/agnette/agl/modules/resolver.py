"""Module-id to file-path resolution for the AgL module system.

This module provides these public functions:

- :func:`resolve_module` — resolve a single :class:`~agnette.agl.modules.ids.ModuleId`
  to its unique canonical :class:`~pathlib.Path`.
- :func:`expand_wildcard` — expand a wildcard prefix (``foo/*``) into every
  matching :class:`~agnette.agl.modules.ids.ModuleId` and its canonical path.
- :func:`entry_module_id` — the identity of an entry file.

The first two enforce **global-uniqueness**: an id that resolves to ≥2 distinct
canonical files is an :class:`~agnette.agl.modules.errors.AmbiguousModule` error;
there is no first-root-wins shadowing.  Results are deterministic regardless of
the iteration order of the unordered :class:`~agnette.agl.modules.roots.RootSet`.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from agnette.agl.diagnostics import close_name_hint
from agnette.agl.modules.errors import AmbiguousModule, ModuleNotFound, ModulePrefixNotFound
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.modules.roots import RootSet
from agnette.agl.syntax.spans import SourceSpan
from agnette.core import fs
from agnette.packages.model import ModuleTree
from agnette.packages.walk import in_nested_package


def resolve_module(
    module_id: ModuleId,
    roots: RootSet,
    *,
    span: SourceSpan | None = None,
) -> Path:
    """Resolve *module_id* to its unique canonical file path.

    Searches every loose root in *roots* for ``<root>/<module_id.relpath()>``
    and every module tree mounted for the id's leading segment that holds the
    remaining segments, canonicalizes each hit, and deduplicates by
    canonical identity (so the same file reached via symlinked roots or through
    both a loose root and a mount counts once).

    Parameters
    ----------
    module_id:
        The module id to resolve.
    roots:
        The set of search roots.
    span:
        Optional source span of the triggering import declaration, attached to
        any error raised.

    Returns
    -------
    Path
        The unique canonical absolute path of the module file.

    Raises
    ------
    ModuleNotFound
        When no searched directory contains a file for *module_id*.
    AmbiguousModule
        When the id resolves to ≥2 distinct canonical files.
    """
    # Map canonical path → (one of the) directory that produced it.
    # Using a dict keyed on canonical Path deduplicates symlinked copies.
    canonical_hits: dict[Path, Path] = {}

    search_roots = roots.sorted_roots()
    searched: list[Path] = list(search_roots)
    tried: list[Path] = []
    rel = module_id.relpath().replace("/", os.sep)
    for root in search_roots:
        candidate = root / rel
        tried.append(candidate)
        if fs.is_file(candidate):
            canonical_hits[candidate.resolve()] = root

    for tree in roots.module_trees(module_id.segments[0]):
        file = tree.file_for(module_id.segments[1:])
        if file is None:
            continue
        searched.append(tree.root)
        tried.append(file)
        if fs.is_file(file):
            canonical_hits[file.resolve()] = tree.root

    if not canonical_hits:
        error = ModuleNotFound(module_id, tuple(searched), tuple(tried), span=span)
        error.advise = partial(_similar_module, module_id, roots, tried)
        raise error

    if len(canonical_hits) > 1:
        candidates = tuple(sorted(canonical_hits.keys()))
        raise AmbiguousModule(module_id, candidates, span=span)

    (canon,) = canonical_hits
    return canon


def _similar_module(module_id: ModuleId, roots: RootSet, tried: Sequence[Path]) -> str:
    """The advice for *module_id*, found at none of *tried*: a module spelled like it.

    A standard-library module of its whole path, else one beside where it was looked for.
    """
    standard = ModuleId(("std", *module_id.segments))
    try:
        resolve_module(standard, roots)
    except (AmbiguousModule, ModuleNotFound):
        beside = {
            "/".join((*module_id.segments[:-1], file.stem))
            for path in tried
            for file in path.parent.glob("*.agl")
        }
        return close_name_hint(module_id.path_str(), beside)
    return close_name_hint(standard.path_str(), (standard.path_str(),))


def expand_wildcard(
    prefix: tuple[str, ...],
    roots: RootSet,
    *,
    span: SourceSpan | None = None,
) -> dict[ModuleId, Path]:
    """Expand a wildcard prefix to all matching module ids and their canonical paths.

    Across every loose root, globs ``<root>/<prefix>.agl`` (the prefix module
    itself, if it exists) and ``<root>/<prefix>/**/*.agl`` (the full subtree).
    Across every module tree mounted for the prefix's leading segment whose own
    segments the prefix includes, globs the same two patterns for the remaining
    segments — or, when nothing remains, the whole tree, since a package has no
    module of its own name. A tree skipping nested packages yields no file of
    theirs.

    Each discovered file is mapped to its slash-path :class:`~agnette.agl.modules.ids.ModuleId`
    via the inverse of ``ModuleId.relpath()``.  Global uniqueness is enforced: if
    the same id is found twice as distinct canonical files, an
    :class:`~agnette.agl.modules.errors.AmbiguousModule` error is raised.  The
    same canonical file reached via different roots (symlinks/duplicates) is
    counted once.

    Parameters
    ----------
    prefix:
        The wildcard prefix as a tuple of segments, e.g. ``("foo", "bar")``
        for ``import foo/bar/*``.
    roots:
        The set of search roots.
    span:
        Optional source span of the triggering import declaration, attached to
        any error raised.

    Returns
    -------
    dict[ModuleId, Path]
        Mapping of every matched :class:`~agnette.agl.modules.ids.ModuleId` to its
        canonical file path, **ordered by ModuleId** (lexicographic on
        ``segments``) for deterministic output.

    Raises
    ------
    ModulePrefixNotFound
        When no module matches the wildcard prefix.
    AmbiguousModule
        When any matched module id resolves to ≥2 distinct canonical files.
    """
    # Accumulated results: module_id → set of distinct canonical paths found.
    # Using a set of canonicals handles dedup of symlinked/duplicate roots.
    hits: dict[ModuleId, set[Path]] = {}

    def _record_file(file_path: Path, tree: ModuleTree, mount: tuple[str, ...]) -> None:
        """Record *file_path* if it is a module file of *tree*, computing its ModuleId.

        Its name must end with ``.agl``. *mount* is the mount's own segment,
        empty for a loose root.
        """
        if not fs.is_file(file_path) or (tree.tests and in_nested_package(file_path, tree.root)):
            return
        canon = file_path.resolve()
        parts = file_path.relative_to(tree.root).parts
        # parts is non-empty (file_path is inside the tree) and its last element
        # ends with ".agl" (guaranteed by the glob pattern used to find it).
        mid = ModuleId(segments=(*mount, *tree.segments, *parts[:-1], parts[-1][:-4]))
        hits.setdefault(mid, set()).add(canon)

    def _collect(tree: ModuleTree, segments: tuple[str, ...], mount: tuple[str, ...]) -> None:
        """Glob the prefix module *segments* and its subtree in *tree*."""
        relative = tree.within(segments)
        if relative is None:
            return
        # Pattern 1: <root>/<relative>.agl — the prefix module itself
        prefix_file = tree.file_for(segments)
        if prefix_file is not None:
            _record_file(prefix_file, tree, mount)
        # Pattern 2: <root>/<relative>/**/*.agl — the full subtree
        subtree_root = tree.root.joinpath(*relative)
        if fs.is_dir(subtree_root):
            for file_path in fs.rglob(subtree_root, "*.agl"):
                _record_file(file_path, tree, mount)

    for root in roots.sorted_roots():
        _collect(ModuleTree(root), prefix, ())

    for tree in roots.module_trees(prefix[0]):
        _collect(tree, prefix[1:], prefix[:1])

    if not hits:
        raise ModulePrefixNotFound(prefix, span=span)

    # Enforce global uniqueness: any id with ≥2 distinct canonical files is ambiguous.
    for mid, canons in hits.items():
        if len(canons) > 1:
            candidates = tuple(sorted(canons))
            raise AmbiguousModule(mid, candidates, span=span)

    # Build the result dict ordered by ModuleId (lexicographic on segments).
    pairs: list[tuple[ModuleId, Path]] = [(mid, next(iter(canons))) for mid, canons in hits.items()]

    def _sort_key(pair: tuple[ModuleId, Path]) -> tuple[str, ...]:
        return pair[0].segments

    pairs.sort(key=_sort_key)
    return dict(pairs)


def entry_module_id(canonical_entry_path: Path | None, roots: RootSet) -> ModuleId:
    """Return the identity the graph's entry module is keyed by.

    A mounted package declares its module trees, so a file inside one is that
    package's module however it was reached: it keeps its declared id,
    and the rest of the package may import it back.  Every other entry — inline
    ``-c`` source, a REPL splice, a file under a loose root — has no module
    identity and takes :data:`~agnette.agl.modules.ids.ENTRY_ID`.

    An identity is only worth having when it is the one everything else would
    reach the file by, so the derived id is kept only if resolving it against
    the same roots leads back to this very file.  Where it cannot — the id is
    unspellable, resolves nowhere, resolves to several files, or resolves to a
    different one — the file simply has no identity, exactly like a loose one.
    """
    if canonical_entry_path is None:
        return ENTRY_ID
    derived = roots.package_module_id_for(canonical_entry_path)
    if derived is None or not _resolves_back_to(derived, canonical_entry_path, roots):
        return ENTRY_ID
    return derived


def _resolves_back_to(module_id: ModuleId, path: Path, roots: RootSet) -> bool:
    """Return whether *module_id* is spellable and *roots* resolve it to *path*."""
    try:
        ModuleId.from_path(module_id.path_str())
    except ValueError:
        return False
    try:
        return resolve_module(module_id, roots) == path
    except (AmbiguousModule, ModuleNotFound):
        return False
