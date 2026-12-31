"""Compiled entries kept across processes.

:func:`store` keeps a successful compilation of an entry file with a record of everything
the compiler read: the source of each loaded module, what every import resolved to, what the
module roots say of each module, its companions and its resources. :func:`load` serves it
only if the current roots and files give that same record, so a changed, added or removed
file that a compilation would notice always leads to one. Neither loads a compiler pass.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING

from agnette.agl import artifact_serialization
from agnette.agl.compiled_entry import CompiledEntry
from agnette.agl.diagnostics import AglError
from agnette.agl.modules.ids import STD_CONFIG_ID, ModuleId
from agnette.agl.modules.resolver import entry_module_id, expand_wildcard, resolve_module
from agnette.agl.syntax.resource_targets import resolve_resource
from agnette.agl.warnings import WARNING_CATALOG
from agnette.core import fs
from agnette.util.text import normalize_newlines

if TYPE_CHECKING:
    from agnette.agl.ir.program import ResolvedResource
    from agnette.agl.modules.loader import ModuleGraph
    from agnette.agl.modules.roots import RootSet
    from agnette.agl.warning_policy import WarningPolicy

__all__ = ["EntryKey", "load", "store"]

_KIND = "entry"
# The modules whose classes an entry holds, which the reader does not import itself.
_DATA_LAYERS = (
    "agnette.agl.attributes",
    "agnette.agl.ir.program",
    "agnette.agl.runtime.types",
)


@dataclass(frozen=True, slots=True)
class EntryKey:
    """What selects one compilation of the entry file at the canonical *path*.

    Its module *roots* are not part of the storage key, except for the standard library's:
    a stored compilation holds under any roots that resolve everything it loaded alike.
    """

    path: Path
    roots: "RootSet"
    default_stdlib: bool
    warning_policy: "WarningPolicy"

    def encoded(self) -> bytes:
        """Return the storage key."""
        return repr(
            (
                str(self.path),
                self.default_stdlib,
                sorted(map(str, self.roots.stdlib_roots)),
                [(name, self.warning_policy.level(name)) for name in sorted(WARNING_CATALOG)],
            )
        ).encode()


@dataclass(frozen=True, slots=True)
class _Standing:
    """What the module roots tell the compiler about one loaded module file."""

    owner: Path | None
    tree: tuple[Path, bool] | None
    package: tuple[Path, str, tuple[str, ...]] | None
    installed: bool
    standard: bool
    resource_root: Path


@dataclass(frozen=True, slots=True)
class _Module:
    """One loaded module: its file, the digest of its source and its standing."""

    module_id: ModuleId
    path: Path
    digest: bytes
    standing: _Standing


@dataclass(frozen=True, slots=True)
class _Import:
    """One imported or exported module path and the files it resolved to."""

    segments: tuple[str, ...]
    wildcard: bool
    targets: dict[ModuleId, Path]


@dataclass(frozen=True, slots=True)
class _Stored:
    """A compiled entry with the record of what its compilation read."""

    entry: CompiledEntry
    entry_id: ModuleId
    modules: tuple[_Module, ...]
    imports: tuple[_Import, ...]
    companions: tuple[Path, ...]
    resources: "tuple[ResolvedResource, ...]"


def store(key: EntryKey, entry: CompiledEntry, graph: "ModuleGraph") -> None:
    """Keep *entry*, compiled from *graph*, unless its compilation failed.

    An entry that does not load ``std/config`` is not kept: decoding its engine settings may
    still compile that module.
    """
    linked = entry.linked
    if linked is None or STD_CONFIG_ID not in graph.modules:
        return
    modules = tuple(
        _Module(
            module_id,
            module.path,
            _digest(module.source_text),
            _standing(module_id, module.path, key.roots),
        )
        for module_id, module in graph.modules.items()
        # Only an inline entry has no file.
        if module.path is not None
    )
    stored = _Stored(
        entry=replace(entry, linked=replace(linked, engine_decoders=dict(linked.engine_decoders))),
        entry_id=graph.entry_id,
        modules=modules,
        imports=tuple(
            _Import(segments, wildcard, targets)
            for (segments, wildcard), targets in graph.import_targets.items()
        ),
        companions=tuple(companion.path for companion in linked.companions),
        resources=linked.executable.resources,
    )
    artifact_serialization.save(key.encoded(), _KIND, stored, (key.roots,))


def load(key: EntryKey, source: str) -> CompiledEntry | None:
    """Return the kept compilation of the entry's *source*, or ``None`` if none still holds."""
    for layer in _DATA_LAYERS:
        import_module(layer)
    stored = artifact_serialization.load(key.encoded(), _KIND, (key.roots,))
    if not isinstance(stored, _Stored):
        return None
    try:
        return stored.entry if _holds(stored, key, source) else None
    except (AglError, OSError, ValueError):
        return None


def _holds(stored: _Stored, key: EntryKey, source: str) -> bool:
    """Whether compiling *source* now would read what *stored* records.

    Raises what a failing import, file or resource raises.
    """
    roots = key.roots
    return (
        entry_module_id(key.path, roots) == stored.entry_id
        and all(_resolved(imported, roots) == imported.targets for imported in stored.imports)
        and all(
            module.digest
            == _digest(source if module.module_id == stored.entry_id else fs.read_text(module.path))
            and module.standing == _standing(module.module_id, module.path, roots)
            for module in stored.modules
        )
        and all(fs.is_file(companion) for companion in stored.companions)
        and all(
            resolve_resource(anchor, relative) == target
            for anchor, relative, target in stored.resources
        )
    )


def _resolved(imported: _Import, roots: "RootSet") -> dict[ModuleId, Path]:
    if imported.wildcard:
        return expand_wildcard(imported.segments, roots)
    module_id = ModuleId(segments=imported.segments)
    return {module_id: resolve_module(module_id, roots)}


def _standing(module_id: ModuleId, path: Path, roots: "RootSet") -> _Standing:
    owned = roots.owned_tree(path)
    tree = package = None
    if owned is not None:
        module_tree, info = owned
        tree = (module_tree.root, module_tree.tests)
        dependencies = info.manifest.required_dependencies(module_tree.tests)
        package = (info.root, info.manifest.name, tuple(sorted(dependencies)))
    return _Standing(
        owner=roots.owner_of(module_id, path),
        tree=tree,
        package=package,
        installed=roots.is_installed(path),
        standard=roots.is_standard_library_path(path),
        resource_root=roots.resource_root(path),
    )


def _digest(source: str) -> bytes:
    """Digest *source* as the parser reads it."""
    return hashlib.sha256(normalize_newlines(source).encode()).digest()
