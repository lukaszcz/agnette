"""Module-system errors for the AgL module loader.

All error classes subclass :class:`~agnette.agl.diagnostics.AglError` and carry a
``SourceSpan`` where the trigger is an import declaration — enabling the
diagnostics machinery to report the originating file and source location.
"""

from __future__ import annotations

from pathlib import Path

from agnette.agl.diagnostics import AglError
from agnette.agl.modules.ids import ModuleId
from agnette.agl.syntax.spans import SourceSpan
from agnette.core.path import display_path


def _paths(paths: tuple[Path, ...]) -> str:
    """Spell *paths* as a diagnostic lists them."""
    return ", ".join(display_path(path) for path in paths)


def _not_found_reason(module_id: ModuleId, tried: tuple[Path, ...]) -> str:
    """Why *module_id* names no file: the files *tried*, else what alone is reachable."""
    if tried:
        return f"no file at {_paths(tried)}"
    package, *rest = module_id.segments
    if rest:
        return f"no available package is named '{package}'"
    return f"only package modules are reachable here, as 'PACKAGE/{package}'"


class ModuleNotFound(AglError):
    """A module id could not be found in any searched root.

    ``module_id`` is the id that was not found.  ``searched_roots`` lists the
    loose roots searched, followed by the module trees mounted for the id's
    leading segment, each group sorted for deterministic diagnostics; ``tried``
    is the file looked for under each of them, in the same order.
    ``span`` is the :class:`~agnette.agl.syntax.spans.SourceSpan` of the
    ``import`` declaration that triggered the lookup, when available.
    """

    def __init__(
        self,
        module_id: ModuleId,
        searched_roots: tuple[Path, ...],
        tried: tuple[Path, ...],
        *,
        span: SourceSpan | None = None,
    ) -> None:
        super().__init__(
            f"Module '{module_id.display()}' not found: {_not_found_reason(module_id, tried)}.",
            span=span,
        )
        self.module_id = module_id
        self.searched_roots = searched_roots
        self.tried = tried


class AmbiguousModule(AglError):
    """A module id resolves to ≥2 distinct canonical files.

    ``candidates`` is a sorted tuple of canonical :class:`~pathlib.Path`
    objects, one per distinct file the id resolved to.  ``span`` is the
    originating import declaration span, when available.
    """

    def __init__(
        self,
        module_id: ModuleId,
        candidates: tuple[Path, ...],
        *,
        span: SourceSpan | None = None,
    ) -> None:
        super().__init__(
            f"Module '{module_id.display()}' is ambiguous: it resolves to {_paths(candidates)}.",
            span=span,
        )
        self.candidates = candidates


class ModulePrefixNotFound(AglError):
    """A wildcard import prefix (``foo/*``) matched no module.

    ``span`` is the originating import declaration span, when available.
    """

    def __init__(
        self,
        prefix: tuple[str, ...],
        *,
        span: SourceSpan | None = None,
    ) -> None:
        slash_prefix = "/".join(prefix)
        super().__init__(f"Wildcard import '{slash_prefix}/*' matches no module.", span=span)


class ModuleReadError(AglError):
    """A module file could not be read as UTF-8 text; *reason* says why, as a fragment."""

    def __init__(self, module_id: ModuleId, path: Path, reason: str) -> None:
        super().__init__(
            f"Cannot read module '{module_id.display()}' at {display_path(path)}: {reason}."
        )


class MissingExternCompanion(AglError):
    """A module declaring at least one ``extern def`` has no companion ``.py`` file.

    The missing companion is the module's own file with its suffix replaced by
    ``.py``.  ``span`` is the span of the first ``extern def`` declaration in
    the module, when available.
    """

    def __init__(
        self,
        module_id: ModuleId,
        companion_path: Path,
        *,
        span: SourceSpan,
    ) -> None:
        msg = (
            f"Module '{module_id.display()}' declares an extern function but its "
            f"companion file {display_path(companion_path)} does not exist."
        )
        super().__init__(msg, span=span)


class PackageImportVisibilityError(AglError):
    """A package module imports a package it did not declare.

    ``importer`` and ``target`` identify the mounted packages on either side
    of the rejected edge. ``target`` is the required key in the importer's
    manifest ``[dependencies]`` table; for an importer that is a test module
    (``test_importer``), ``[test.dependencies]`` serves too.
    """

    def __init__(
        self,
        importer: str,
        target: str,
        *,
        test_importer: bool,
        span: SourceSpan | None,
    ) -> None:
        tables = "[dependencies] or [test.dependencies]" if test_importer else "[dependencies]"
        super().__init__(
            f"Package '{importer}' imports package '{target}' without a "
            f"{tables} entry for '{target}' in its manifest.",
            span=span,
        )
        self.importer = importer
        self.target = target


class ImportOfTestModuleError(AglError):
    """A package module imports a test module it may not see.

    Only the test modules of its own package may. ``owner`` names that package
    and ``target`` the test module.
    """

    def __init__(self, owner: str, target: ModuleId, *, span: SourceSpan | None) -> None:
        super().__init__(
            f"Cannot import test module '{target.path_str()}': only test modules of package "
            f"'{owner}' may import it.",
            span=span,
        )
        self.owner = owner
        self.target = target


class ImportEntryError(AglError):
    """An import declaration resolves to the entry file's canonical identity.

    Importing the entry program is rejected: the entry is a non-importable
    program root.  ``span`` is the originating import declaration span, when
    available.
    """

    def __init__(
        self,
        module_id: ModuleId,
        entry_path: Path,
        *,
        span: SourceSpan | None,
    ) -> None:
        super().__init__(
            f"Cannot import '{module_id.display()}': "
            f"it resolves to the entry file {display_path(entry_path)}.",
            span=span,
        )
