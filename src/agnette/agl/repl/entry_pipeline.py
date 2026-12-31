"""Multi-module REPL program pipeline collaborator.

Implements the build_repl_graph → resolve_program → check_program → match
compilation → incremental link/exec pipeline for REPL entries that contain
import declarations or have cached library modules from prior entries. Driven
by ``ReplSession``, whose state it borrows. Must NOT import ``session`` at run
time (no cycle) -- the session type is available under ``TYPE_CHECKING`` only.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, cast
from weakref import proxy

from agnette.agl.diagnostics import AglError, Diagnostic, diagnostic_from_span
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.repl.entry import ENTRY_INTERRUPTED, EntryResult

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from pathlib import Path

    from agnette.agl.eval.ir_interpreter import IrInterpreter
    from agnette.agl.host_interpreter import HostInterpreter
    from agnette.agl.ir.builtin_vars import BuiltinVarKey
    from agnette.agl.ir.program import ExecutableProgram
    from agnette.agl.ir.static_keys import FunctionParamSlot, HostParamKey, StaticBindingKey
    from agnette.agl.matchcompile import MatchCompiledProgram
    from agnette.agl.matchcompile.stage import MatchCompilationResult
    from agnette.agl.modules.loader import LoadedModule, ModuleGraph
    from agnette.agl.modules.roots import RootSet
    from agnette.agl.pipeline import RunError
    from agnette.agl.repl.session import ReplSession
    from agnette.agl.runtime.engine_config import EngineSettings
    from agnette.agl.runtime.host_settings import HostSettingsReconfigurer
    from agnette.agl.runtime.param_resolution import HostReaders
    from agnette.agl.runtime.trace import TraceStore
    from agnette.agl.runtime.types import HostEnvironment
    from agnette.agl.scope.program import ResolvedModule, ResolvedProgram
    from agnette.agl.scope.symbols import ScopePath
    from agnette.agl.semantics.type_table import TypeDef, TypeTable
    from agnette.agl.semantics.values import Value
    from agnette.agl.syntax.advisories import SpacedQualifier
    from agnette.agl.syntax.nodes import ImportDecl, Item, Program, ScopeRegion
    from agnette.agl.syntax.spans import SourceSpan
    from agnette.agl.typecheck.env import CheckedModule
    from agnette.agl.typecheck.program import CheckedProgram
    from agnette.core.origin import HostValue


@dataclass(frozen=True, slots=True)
class LoadedCheckedProgram:
    """Result of :meth:`EntryPipeline.load_and_check_program`."""

    resolved_program: "ResolvedProgram"
    checked_program: "CheckedProgram"
    new_modules: "dict[ModuleId, LoadedModule]"
    rechecked_modules: "frozenset[ModuleId]"
    module_adjacency: "dict[ModuleId, tuple[ModuleId, ...]]"
    new_next_id: int
    entry_imports: "tuple[ImportDecl, ...]"
    entry_uses: "tuple[ImportDecl | ScopeRegion, ...]"
    raw_param_values: "dict[HostParamKey, HostValue]"
    retired_member_scopes: "frozenset[ScopePath]"


def unused_module_doc_warnings(program: Program) -> list[Diagnostic]:
    """Warn of the module-level ``@!doc`` of a REPL entry or loaded source *program*.

    A session has no module to document; a region's own ``@!doc`` is unaffected.
    """
    from agnette.agl.attributes import DOC_ATTRIBUTE
    from agnette.agl.diagnostics import warning_diagnostic
    from agnette.agl.warnings import UNUSED_MODULE_DOC

    return [
        warning_diagnostic(
            UNUSED_MODULE_DOC,
            f"The module-level '{attribute.spelling}' documents nothing: a REPL session is "
            "no module. Document a 'scope' region with its own '@!doc' instead.",
            attribute.span,
        )
        for attribute in program.attributes
        if attribute.name == DOC_ATTRIBUTE
    ]


def _hashability_downgrade(previous: TypeTable, current: TypeTable) -> TypeDef | None:
    """Find a retained concrete Hashable proof invalidated by a new subtype.

    Retained code was compiled against that proof, so it must stay valid.
    """
    from agnette.agl.builtin_traits import BuiltinTrait
    from agnette.agl.semantics.type_table import no_builtin_given, satisfies
    from agnette.agl.semantics.types import expanded_spelling

    if not any(
        typedef.kind == "exception" and typedef.decl_node_id not in previous.defs
        for typedef in current.entries()
    ):
        return None
    for proof in sorted(previous.hashable_proofs, key=expanded_spelling):
        typedef = previous.defs[proof.decl_id]
        if not satisfies(proof, BuiltinTrait.HASHABLE, current, no_builtin_given):
            return typedef
    return None


def _extending_declaration_span(
    previous: TypeTable, current: TypeTable, base: TypeDef, entry: Program
) -> SourceSpan | None:
    """Locate the new exception of *entry* that extends *base*, directly or not."""
    from agnette.agl.syntax.nodes import static_type_items

    def extends_base(typedef: TypeDef) -> bool:
        while typedef.base is not None:
            if typedef.base == base.decl_node_id:
                return True
            typedef = current.typedef_of(typedef.base)
        return False

    new = {
        typedef.decl_node_id
        for typedef in current.entries()
        if typedef.kind == "exception"
        and typedef.decl_node_id not in previous.defs
        and extends_base(typedef)
    }
    return next(
        (item.span for item in static_type_items(entry.body.items) if item.node_id in new), None
    )


# ---------------------------------------------------------------------------
# Collaborator class
# ---------------------------------------------------------------------------


class EntryPipeline:
    """Program pipeline collaborator for ``ReplSession``.

    Instantiated once per ``ReplSession`` (``self._entry_pipeline``).  Holds
    no state of its own — all session state is borrowed from the session.
    """

    def __init__(self, ctx: ReplSession) -> None:
        self._ctx = cast("ReplSession", proxy(ctx))

    def load_and_check_program(
        self,
        *,
        pipeline_program: Program,
        next_start_id: int,
        source_text: str,
        spaced_qualifiers: tuple[SpacedQualifier, ...] = (),
        resolutions: "dict[ModuleId, ResolvedModule] | None" = None,
    ) -> LoadedCheckedProgram:
        """Build the module graph, resolve, and type-check.

        Shared by :meth:`eval_entry` (which continues on to match
        compilation, lowering, and evaluation) and ``ReplSession.open``
        (which stops here and promotes only the loaded library modules,
        before the session accepts its first entry): builds on the session's
        retained import/use preamble and cached library modules before
        resolving and type-checking the result.

        *source_text* is the text *pipeline_program* was parsed from, which scope reads
        to place ``@allow`` regions;
        *resolutions* receives each module scope resolves, so a caller keeps them when
        a later module or pass fails.

        Raises an ``AglError`` on any source, module-loading, root, or
        configuration failure — callers adapt it to their own failure-reporting
        shape.
        """
        from agnette.agl.recursion import frontend_recursion_boundary

        with frontend_recursion_boundary():
            graph, new_next_id, new_modules, entry_imports, entry_uses = self._build_graph(
                pipeline_program,
                next_start_id,
                source_text=source_text,
                spaced_qualifiers=spaced_qualifiers,
                refresh_libraries=True,
            )
            resolved_program = self._resolve_program(graph, resolutions)
            checked_program = self.check_resolved_program(resolved_program)
        current = self._current_artifacts(self._ctx._retained_checked_modules, graph)
        rechecked = {
            module_id: module
            for module_id, module in graph.modules.items()
            if module_id != graph.entry_id
            and (module_id in new_modules or module_id not in current)
        }
        raw_param_values = self._resolve_new_module_params(checked_program, graph, rechecked)
        return LoadedCheckedProgram(
            resolved_program=resolved_program,
            checked_program=checked_program,
            new_modules=new_modules,
            rechecked_modules=frozenset(rechecked),
            module_adjacency=graph.adjacency,
            new_next_id=new_next_id,
            entry_imports=entry_imports,
            entry_uses=entry_uses,
            raw_param_values=raw_param_values,
            retired_member_scopes=resolved_program.retired_member_scopes,
        )

    def _resolve_new_module_params(
        self,
        checked_program: "CheckedProgram",
        graph: "ModuleGraph",
        new_modules: Mapping[ModuleId, "LoadedModule"],
    ) -> dict["HostParamKey", "HostValue"]:
        """Ask the host once for the module and function parameters of newly loaded modules.

        A session has no selected program to reach them from: any later entry may
        reference any loaded module's parameters, so declaration, not
        reachability, decides. The already loaded modules' parameters go along, as
        the host checks the new ones against them.
        """
        resolver = self._ctx._param_seed_resolver
        if resolver is None:
            return {}
        from agnette.agl.pipeline import declared_param_infos

        module_params = declared_param_infos(checked_program, graph)
        new = tuple(param for module_id in new_modules for param in module_params[module_id])
        if not new:
            return {}
        loaded = tuple(
            param
            for module_id, params in module_params.items()
            if module_id not in new_modules
            for param in params
        )
        return dict(resolver(new, loaded))

    def eval_entry(
        self,
        *,
        text: str,
        orig_program: Program,
        pipeline_program: Program,
        host_env: HostEnvironment,
        tab_warnings: list[Diagnostic],
        next_start_id: int,
        check_only: bool,
        spaced_qualifiers: tuple[SpacedQualifier, ...] = (),
    ) -> EntryResult:
        """Program pipeline for REPL entries that have imports or cached lib modules.

        Builds the module graph from the already-parsed *pipeline_program*, runs
        the full scope/typecheck/match-compilation passes with the session
        context, then lowers and evaluates.
        """
        from agnette.agl.lexer import tab_warning_collector

        # Checking and its diagnostics spell superseded declarations apart; lowering and
        # evaluation, which follow, never do.
        with self._ctx.spelling_superseded_apart():
            resolutions: dict[ModuleId, ResolvedModule] = {}
            # Newly loaded modules are lexed here, so their TAB advisories are collected here.
            with tab_warning_collector() as load_tab_sink:
                try:
                    loaded = self.load_and_check_program(
                        pipeline_program=pipeline_program,
                        next_start_id=next_start_id,
                        spaced_qualifiers=spaced_qualifiers,
                        source_text=text,
                        resolutions=resolutions,
                    )
                except AglError as exc:
                    return self._ctx._fail_static_governed(
                        exc,
                        [*tab_warnings, *load_tab_sink],
                        resolutions.values(),
                        scope_failed=ENTRY_ID not in resolutions,
                    )

            resolved_program = loaded.resolved_program
            checked_program = loaded.checked_program
            new_modules = loaded.new_modules
            module_adjacency = loaded.module_adjacency
            new_next_id = loaded.new_next_id
            entry_imports = loaded.entry_imports
            entry_uses = loaded.entry_uses
            raw_param_values = loaded.raw_param_values
            retired_member_scopes = loaded.retired_member_scopes
            entry_cm = checked_program.modules[checked_program.entry_id]

            # Reused library warnings were already governed; rechecked modules may
            # produce different warnings even when their own source did not change.
            checker_warnings = [
                warning
                for module_id, module in checked_program.modules.items()
                if module_id == checked_program.entry_id or module_id in loaded.rechecked_modules
                for warning in module.warnings
            ]
            outcome = self._ctx._govern_warnings(
                [
                    *tab_warnings,
                    *load_tab_sink,
                    *unused_module_doc_warnings(orig_program),
                    *checker_warnings,
                ],
                resolved_program.modules.values(),
                scope_complete=True,
            )
            warnings: list[Diagnostic] = list(outcome.reported)
            if outcome.denied:
                return self._ctx._fail(list(outcome.denied), warnings)

            downgrade = _hashability_downgrade(
                self._ctx._type_env.type_table, entry_cm.type_env.type_table
            )
            if downgrade is not None:
                message = (
                    f"This entry would make previously Hashable type '{downgrade.name}' "
                    "non-Hashable."
                )
                span = _extending_declaration_span(
                    self._ctx._type_env.type_table,
                    entry_cm.type_env.type_table,
                    downgrade,
                    resolved_program.modules[ENTRY_ID].source,
                )
                return self._ctx._fail([diagnostic_from_span(message, span)], warnings)

            from agnette.agl.matchcompile import (
                diagnostics_from_match_issues,
                match_issue_error,
            )

            match_result = self.compile_matches(checked_program, resolved_program.graph)
            if match_result.compiled is None:
                # Match compilation reports structured issues, not a raised
                # ``AglError``; the first (already deterministically ordered)
                # issue's own real static error stands in for the entry's
                # failure, while every issue is still reported as a diagnostic.
                match_diagnostics = list(
                    diagnostics_from_match_issues(match_result.issues, resolved_program.speller)
                )
                return self._ctx._fail(
                    match_diagnostics,
                    warnings,
                    failure=match_issue_error(match_result.issues[0], resolved_program.speller),
                )
            compiled = match_result.compiled
            # Retained for the next entry: its library modules are the same checked
            # objects, so their compiled sites carry over on identity alone.
            self._ctx._last_match_compilation = compiled

            checked = self._checked_program_from_module(entry_cm)
            if check_only:
                return self._ctx._build_check_only_result(orig_program, checked, warnings)

        return self._evaluate_ir_program(
            text=text,
            orig_program=orig_program,
            checked=checked,
            resolved_program=resolved_program,
            checked_program=checked_program,
            compiled=compiled,
            host_env=host_env,
            warnings=warnings,
            new_next_id=new_next_id,
            new_modules=new_modules,
            module_adjacency=module_adjacency,
            entry_imports=entry_imports,
            entry_uses=entry_uses,
            raw_param_values=raw_param_values,
            retired_member_scopes=retired_member_scopes,
        )

    def resolve_and_check_program(
        self,
        program: Program,
        next_start_id: int,
        *,
        source_text: str,
        spaced_qualifiers: tuple[SpacedQualifier, ...] = (),
    ) -> tuple[ResolvedProgram, CheckedProgram]:
        """Prepare, build the module graph, resolve, and typecheck *program*.

        Shared by REPL call sites that only need a checked program — no match
        compilation, lowering, or evaluation — such as ``type_of`` and the
        bare-type-entry fallback. Returns the resolution beside the checked
        program, which spells a match issue's constructors. Raises the underlying
        ``AglSyntaxError``/module-loading errors/``AglScopeError``/``AglTypeError``
        on failure.
        """
        resolved_program = self.resolve_program(
            program,
            next_start_id,
            source_text=source_text,
            spaced_qualifiers=spaced_qualifiers,
            refresh_libraries=True,
        )
        return resolved_program, self.check_resolved_program(resolved_program)

    def check_resolved_program(self, resolved_program: ResolvedProgram) -> CheckedProgram:
        """Typecheck a *resolved_program* against the session's retained state."""
        from agnette.agl.typecheck.program import check_program

        return check_program(
            resolved_program,
            entry_seed_env=self._ctx._type_env,
            cached_checked_modules=self._current_artifacts(
                self._ctx._retained_checked_modules, resolved_program.graph
            ),
            session_builtin_declarations=self._ctx._session_builtin_declarations,
        )

    def resolve_program(
        self,
        program: Program,
        next_start_id: int,
        *,
        source_text: str,
        spaced_qualifiers: tuple[SpacedQualifier, ...] = (),
        refresh_libraries: bool = False,
    ) -> ResolvedProgram:
        """Resolve a probe without evaluation; use fresh library identities if checking follows.

        Scope-only ``:info`` looks up descriptions in the retained type environment.
        """
        graph, _, _, _, _ = self._build_graph(
            program,
            next_start_id,
            source_text=source_text,
            spaced_qualifiers=spaced_qualifiers,
            refresh_libraries=refresh_libraries,
        )
        return self._resolve_program(graph)

    def _build_graph(
        self,
        program: Program,
        next_start_id: int,
        *,
        source_text: str,
        spaced_qualifiers: tuple[SpacedQualifier, ...],
        refresh_libraries: bool,
    ) -> tuple[
        ModuleGraph,
        int,
        dict[ModuleId, LoadedModule],
        tuple[ImportDecl, ...],
        tuple[ImportDecl | ScopeRegion, ...],
    ]:
        """Load an entry and give invalidated libraries fresh declaration identities."""
        from agnette.agl.modules.loader import build_repl_graph, refresh_loaded_module
        from agnette.util.text import normalize_newlines

        roots = self._ctx._ensure_roots()
        entry_program, next_start_id, entry_imports, entry_uses = self._prepare_entry_program(
            program, next_start_id, roots
        )
        graph, next_start_id, new_modules = build_repl_graph(
            entry_program,
            next_start_id,
            path=None,
            cached=self._ctx._loaded_lib_modules,
            roots=roots,
            default_stdlib=self._ctx._default_stdlib,
            spaced_qualifiers=spaced_qualifiers,
            source_text=normalize_newlines(source_text),
        )
        if refresh_libraries:
            current = self._current_artifacts(self._ctx._retained_checked_modules, graph)
            refreshed = {}
            for mid, module in graph.modules.items():
                if mid in self._ctx._retained_checked_modules and mid not in current:
                    refreshed[mid], next_start_id = refresh_loaded_module(module, next_start_id)
            if refreshed:
                graph = replace(graph, modules=graph.modules | refreshed)
                new_modules.update(refreshed)
        return graph, next_start_id, new_modules, entry_imports, entry_uses

    def _retain_module_artifacts(
        self,
        resolved_program: "ResolvedProgram",
        checked_program: "CheckedProgram",
        module_ids: "frozenset[ModuleId] | None" = None,
    ) -> None:
        """Retain every non-entry module of this compilation for later entries.

        Each is kept with its module's dependency closure, which decides whether
        a later entry may reuse it (see :meth:`_current_artifacts`).
        """
        from agnette.agl.artifact_cache import dependency_sources, retained_module_sources

        sources = dependency_sources(resolved_program.graph)
        checked_from = retained_module_sources(resolved_program.graph)
        for module_id, checked in checked_program.modules.items():
            if module_id == checked_program.entry_id or (
                module_ids is not None and module_id not in module_ids
            ):
                continue
            self._ctx._retained_resolved_modules[module_id] = resolved_program.modules[module_id]
            if self._ctx._retained_checked_modules.get(module_id) is not checked:
                self._ctx._checked_from[module_id] = checked_from[module_id]
            self._ctx._retained_checked_modules[module_id] = checked
            self._ctx._retained_closures[module_id] = sources[module_id]

    def compile_matches(
        self, checked_program: "CheckedProgram", graph: "ModuleGraph"
    ) -> "MatchCompilationResult":
        """Compile the matches of *checked_program*, reusing the session's and shared sites.

        A module retained since before *graph* changed the built-in types it could name
        keeps its checking, so its sites are not those of its sources in *graph*.
        """
        from agnette.agl.artifact_cache import retained_module_sources
        from agnette.agl.pipeline import compile_retained_matches

        retained = self._ctx._retained_checked_modules
        detached = frozenset(
            module_id
            for module_id, sources in retained_module_sources(graph).items()
            if checked_program.modules[module_id] is retained.get(module_id)
            and sources.version != self._ctx._checked_from[module_id].version
        )
        return compile_retained_matches(
            checked_program, graph, self._ctx._last_match_compilation, detached
        )

    def _current_artifacts[A](
        self, artifacts: Mapping[ModuleId, A], graph: "ModuleGraph"
    ) -> dict[ModuleId, A]:
        """Select the retained *artifacts* that are still valid for *graph*.

        Artifacts remain valid while dependency identities and wildcard expansions match.
        """
        from agnette.agl.artifact_cache import dependency_sources

        sources = dependency_sources(graph)
        retained = self._ctx._retained_closures
        return {
            module_id: artifact
            for module_id, artifact in artifacts.items()
            if module_id in sources and sources[module_id].version == retained[module_id].version
        }

    def _resolve_program(
        self,
        graph: "ModuleGraph",
        resolutions: "dict[ModuleId, ResolvedModule] | None" = None,
    ) -> "ResolvedProgram":
        """Resolve one entry against the session's retained resolved scope state.

        *resolutions* receives each module as it resolves (see ``resolve_program``).
        """
        from agnette.agl.scope.program import resolve_program

        return resolve_program(
            graph,
            entry_repl_session_scope=self._ctx._session_scope,
            entry_repl_session_scope_nodes=self._ctx._session_scope_nodes,
            entry_repl_session_type_paths=self._ctx._session_type_paths,
            entry_repl_session_fixities=self._ctx._accumulated_infix,
            cached_modules=self._current_artifacts(self._ctx._retained_resolved_modules, graph),
            resolutions=resolutions,
        )

    @staticmethod
    def _checked_program_from_module(entry: CheckedModule) -> CheckedModule:
        """Adapt entry-module checker output for REPL static-state promotion."""
        from agnette.agl.typecheck.env import CheckedModule

        return CheckedModule(
            resolved=entry.resolved,
            node_types=entry.node_types,
            evidence=entry.evidence,
            warnings=entry.warnings,
            type_env=entry.type_env,
            function_signatures=entry.function_signatures,
            cast_specs=entry.cast_specs,
            argument_bindings=entry.argument_bindings,
            pattern_classifications=entry.pattern_classifications,
            partial_calls=entry.partial_calls,
            slot_resolution=entry.slot_resolution,
            slot_constructor_refs=entry.slot_constructor_refs,
            selected_constructor_refs=entry.selected_constructor_refs,
            pattern_binding_refs=entry.pattern_binding_refs,
            pattern_constructor_refs=entry.pattern_constructor_refs,
            pattern_constructor_owners=entry.pattern_constructor_owners,
            method_selections=entry.method_selections,
            declaration_references=entry.declaration_references,
            binding_references=entry.binding_references,
            field_default_references=entry.field_default_references,
        )

    def _prepare_entry_program(
        self,
        program: Program,
        next_start_id: int,
        roots: RootSet,
    ) -> tuple[Program, int, tuple[ImportDecl, ...], tuple[ImportDecl | ScopeRegion, ...]]:
        """Expand current wildcards, then inject retained imports and uses.

        REPL replacement is finer grained than batch import merging: each
        wildcard expands to exact target modules before retained declarations
        are compared. A new entry replaces only the modules it names, while
        declarations for one module in that entry still union normally.

        Retention keeps each entry's declarations as written, so a retained
        wildcard is re-expanded here against the current roots and picks up
        modules added since. Root imports and region-scoped imports at the
        same region path each keep their own chronological replacement
        decision -- see ``_retained_preamble``.

        The final item order is [retained root imports, this entry's own root
        import/export decls, retained uses/regions, this entry's remaining
        items]. This entry's own root header decls are hoisted ahead of the
        retained uses/regions -- rather than left in their original,
        already-header-legal position within the entry -- because a retained
        region item would otherwise land before them, and the header rule
        ("import and export declarations must appear before any other
        declarations in a module or scope region") applies to the whole
        concatenated root sequence the pipeline resolves, not just to what
        the entry wrote. A root import/export is module-wide and
        order-independent among headers, so hoisting it is semantics-preserving.
        """
        from agnette.agl.syntax.nodes import ImportDecl

        entry_imports = tuple(item for item in program.body.items if isinstance(item, ImportDecl))
        entry_uses = self._retained_scoped_import_items(program.body.items)
        expanded, next_start_id, expanded_imports = self._expand_entry_wildcards(
            program, next_start_id, roots
        )
        # The expanded root imports feed the preamble's newest-generation
        # decision, so this entry's wildcards are globbed once, not again.
        import_preamble, use_preamble, next_start_id = self._retained_preamble(
            expanded_imports, entry_uses, roots, next_start_id
        )
        entry_headers, entry_rest = self._partition_entry_root_headers(expanded.body.items)
        preamble: list[Item] = [*import_preamble, *entry_headers, *use_preamble]
        rest_program = (
            expanded if not entry_headers else self._replace_body_items(expanded, entry_rest)
        )
        return (
            self._prepend_items(rest_program, preamble),
            next_start_id,
            entry_imports,
            entry_uses,
        )

    @staticmethod
    def _partition_entry_root_headers(items: tuple[Item, ...]) -> tuple[list[Item], list[Item]]:
        """Split *items* into this entry's own root header decls and everything else.

        A root ``import``/``export`` (empty ``scope_path``) is the entry's
        own header contribution, distinct from the *retained* root imports
        already folded into ``import_preamble`` -- this partition finds the
        current entry's, so ``_prepare_entry_program`` can hoist them ahead
        of retained uses/regions.
        """
        from agnette.agl.syntax.nodes import ExportDecl, ImportDecl

        headers: list[Item] = []
        rest: list[Item] = []
        for item in items:
            if isinstance(item, (ImportDecl, ExportDecl)) and not item.scope_path:
                headers.append(item)
            else:
                rest.append(item)
        return headers, rest

    @staticmethod
    def _expand_entry_wildcards(
        program: Program,
        next_start_id: int,
        roots: RootSet,
    ) -> tuple[Program, int, tuple[ImportDecl, ...]]:
        """Expand wildcard imports into distinct exact-module declarations."""
        from agnette.agl.syntax.nodes import ImportDecl

        items: list[Item] = []
        imports: list[ImportDecl] = []
        expanded_wildcard = False
        for item in program.body.items:
            if not isinstance(item, ImportDecl):
                items.append(item)
                continue
            expanded_wildcard = expanded_wildcard or item.wildcard
            expanded, next_start_id = EntryPipeline._expand_decls((item,), roots, next_start_id)
            items.extend(expanded)
            imports.extend(expanded)

        if not expanded_wildcard:
            return program, next_start_id, tuple(imports)
        return (
            EntryPipeline._replace_body_items(program, items),
            next_start_id,
            tuple(imports),
        )

    @staticmethod
    def _prepend_items(program: Program, preamble: list[Item]) -> Program:
        """Prepend retained header items to *program*'s body."""
        if not preamble:
            return program
        return EntryPipeline._replace_body_items(program, [*preamble, *program.body.items])

    @staticmethod
    def _replace_body_items(program: Program, items: list[Item]) -> Program:
        """Rebuild *program* with its body's item sequence replaced by *items*.

        Preserves the ``Program``/``Block`` node ids and spans exactly;
        callers that reorder or filter a program's root items -- rather than
        merely prepending, which is ``_prepend_items`` -- share this rebuild.
        """
        return replace(program, body=replace(program.body, items=tuple(items)))

    def _evaluate_ir_program(
        self,
        *,
        text: str,
        orig_program: Program,
        checked: CheckedModule,
        resolved_program: ResolvedProgram,
        checked_program: CheckedProgram,
        compiled: MatchCompiledProgram,
        host_env: HostEnvironment,
        warnings: list[Diagnostic],
        new_next_id: int,
        new_modules: dict[ModuleId, LoadedModule],
        module_adjacency: dict[ModuleId, tuple[ModuleId, ...]],
        entry_imports: tuple[ImportDecl, ...],
        entry_uses: tuple[ImportDecl | ScopeRegion, ...],
        raw_param_values: Mapping["HostParamKey", "HostValue"],
        retired_member_scopes: "frozenset[ScopePath]",
    ) -> EntryResult:
        """Lower and execute one program entry in the persistent IR image."""
        from agnette.agl.artifact_cache import dependency_sources
        from agnette.agl.eval.ir_interpreter import (
            HostConfigurationError,
            default_field_resolver,
        )
        from agnette.agl.ir.program import ValueDescriptors
        from agnette.agl.lower import lower_repl_program
        from agnette.agl.pipeline import (
            _wire_extern_registry,
            host_failure_diagnostic,
            raised_to_run_error,
        )
        from agnette.agl.recursion import frontend_recursion_boundary
        from agnette.agl.runtime.request import AgentCancelled
        from agnette.agl.runtime.trace import TraceStore
        from agnette.agl.semantics.exceptions import AglRaise
        from agnette.agl.syntax.resources import ResourceError
        from agnette.agl.typecheck.program import top_level_type_labeller

        # Companion paths for every module the checked program can reach: prior
        # entries' cached library modules plus this entry's newly linked ones.
        # ``_wire_extern_registry`` imports/resolves only what is not already
        # cached on ``host_env.extern_registry`` (mutated in place), so a
        # companion imports exactly once per session even across entries.
        companion_paths: dict[ModuleId, Path | None] = {
            mid: lm.companion_path for mid, lm in self._ctx._loaded_lib_modules.items()
        }
        companion_paths.update({mid: lm.companion_path for mid, lm in new_modules.items()})
        # Lowering allocates into the persistent image, so every way this entry
        # can fail from here on rolls back against this snapshot: an entry
        # rejected before anything is promoted discards its whole link delta
        # via ``restore_state``. A partially run entry keeps its delta, caching
        # and marking only dependency-complete library modules. ``link.nominals``
        # itself needs no separate rollback handling -- it is rebuilt wholesale
        # from the shared type table on every lowering pass -- but that rebuild
        # reads per-field defaults back from ``link.field_defaults``, which IS
        # part of this entry's delta and must roll back with it like every
        # other ``_LinkState`` field (``snapshot_state``/``restore_state``
        # cover every field of the dataclass for exactly this reason).
        link_snapshot = self._ctx._link_image.snapshot_state()
        sources = dependency_sources(resolved_program.graph)
        try:
            with frontend_recursion_boundary():
                lowered = lower_repl_program(
                    compiled,
                    image=self._ctx._link_image,
                    source_text=text,
                    label_type=top_level_type_labeller(resolved_program, checked_program),
                    sources=sources,
                )
        except AglError as exc:
            self._ctx._link_image.restore_state(link_snapshot)
            return self._ctx._fail_static(exc, warnings)
        except ResourceError as exc:
            # A plain lowering-time ``ValueError``, not a static ``AglError``:
            # no ``failure`` to report.
            self._ctx._link_image.restore_state(link_snapshot)
            diagnostic = diagnostic_from_span(str(exc), exc.span)
            return self._ctx._fail([diagnostic], warnings)
        except KeyboardInterrupt:
            self._ctx._link_image.restore_state(link_snapshot)
            raise
        from agnette.agl.ir.static_keys import (
            FunctionParamSlot,
            host_param_module,
            split_host_param_values,
        )
        from agnette.agl.runtime.arguments import (
            ParamTier,
            diagnose_process_environment,
        )
        from agnette.agl.runtime.engine_config import EngineSettings
        from agnette.agl.runtime.param_resolution import (
            RejectedReading,
            read_host_param,
            resolve_host_params,
        )

        # The session's environment snapshot is a host input like the seeds
        # below, and fails the entry the same way rather than surfacing at
        # whichever ``std/env`` read or interpolation hole first encodes it.
        environment_diagnostic = diagnose_process_environment(self._ctx._process_environment)
        if environment_diagnostic is not None:
            self._ctx._link_image.restore_state(link_snapshot)
            return self._ctx._fail([environment_diagnostic], warnings)

        def reject(diagnostics: list[Diagnostic]) -> EntryResult:
            """Fail the entry before anything runs or is promoted.

            The node-id range must not be reused: ``_wire_extern_registry`` registers this
            entry's nominals with the extern registry before it imports any companion, and
            that registration is never rolled back (the registry's nominal class cache is
            insert-only), so a later entry's redeclaration would collide with an identity
            registered under an abandoned shape.
            """
            self._ctx._link_image.restore_state(link_snapshot)
            self._ctx._advance_node_ids(new_next_id)
            return self._ctx._fail(diagnostics, warnings)

        def raised(error: RunError) -> EntryResult:
            """Fail the entry with *error*, promoting nothing."""
            self._ctx._link_image.restore_state(link_snapshot)
            self._ctx._advance_node_ids(new_next_id)
            kind, name = self._ctx._classify(checked.resolved.program)
            return EntryResult(
                kind=kind,
                name=name,
                value=None,
                value_type=None,
                diagnostics=[],
                warnings=warnings,
                error=error,
                ok=False,
            )

        # Companions come first: reading a seed with its type's own ``Parse`` may call them.
        try:
            extern_diagnostics = _wire_extern_registry(
                checked=checked_program,
                registry=host_env.extern_registry,
                companion_paths=companion_paths,
                roots=self._ctx._ensure_roots(),
                descriptors=ValueDescriptors.from_program(lowered.program),
            )
        except KeyboardInterrupt:
            return reject([Diagnostic(message=ENTRY_INTERRUPTED)])
        if extern_diagnostics:
            return reject(extern_diagnostics)
        pending_raw_param_values = {
            key: value
            for key, value in self._ctx._pending_param_raw_values.items()
            if host_param_module(key) in lowered.program.modules
        }
        pending_raw_param_values.update(raw_param_values)
        default_resolver = default_field_resolver(lowered.program)
        reading: "AbstractContextManager[HostReaders | None]" = nullcontext()
        if lowered.program.host_evidence:
            from agnette.agl.host_interpreter import HostReading

            reading = HostReading(
                lowered.program.host_evidence,
                partial(self._open_host_interpreter, lowered.program, host_env),
            )
        try:
            with reading as readers:
                decoded_params = resolve_host_params(
                    {ParamTier.DECLARED: pending_raw_param_values},
                    lambda key, _tier, raw: read_host_param(
                        lowered.program,
                        key,
                        raw,
                        default_resolver=default_resolver,
                        readers=readers,
                        engine=EngineSettings({}, {}),
                    ),
                )
                if decoded_params.diagnostics:
                    raise RejectedReading
        except RejectedReading:
            return reject(list(decoded_params.diagnostics))
        except HostConfigurationError as exc:
            return reject([host_failure_diagnostic(exc, lowered.program.sources)])
        except AglRaise as exc:
            # A declared setting default the host rejects, met while opening the reading.
            return raised(raised_to_run_error(exc, lowered.program))
        except KeyboardInterrupt:
            return reject([Diagnostic(message=ENTRY_INTERRUPTED)])
        decoded_binding_seeds, decoded_function_seeds = split_host_param_values(
            {key: value for key, (_tier, value) in decoded_params.values.items()}
        )
        function_slots = {
            key: FunctionParamSlot(*lowered.program.function_param_bindings[key])
            for key in decoded_function_seeds
        }
        # A module linked anew takes only what the host now gives its bindings.
        param_seeds = {
            key: seed
            for key, seed in self._ctx._param_seed_values.items()
            if host_param_module(key) not in new_modules
        } | decoded_binding_seeds
        trace = TraceStore(
            path=self._ctx._trace_path,
            sources=lowered.program.sources,
            place=self._ctx.user_place,
        )
        trace.run_start(command="repl", span=orig_program.span)
        if self._ctx._host_settings_policy is not None:
            from agnette.agl.runtime.host_settings import HostSettingsReconfigurer

            reconfigurer: HostSettingsReconfigurer | None = HostSettingsReconfigurer(
                trace=trace,
                policy=self._ctx._host_settings_policy,
            )
        else:
            reconfigurer = None
        try:
            interp = self.interpreter(
                lowered.program,
                host_env,
                trace=trace,
                host_reconfigurer=reconfigurer,
                param_seeds=param_seeds,
                function_param_seeds=self._ctx._function_seed_values
                | {slot: decoded_function_seeds[key] for key, slot in function_slots.items()},
            )
            self._ctx._evaluated_program = lowered.program
            self._ctx._evaluated_implied = checked_program.implied_constraints
        except AglRaise as exc:
            error = raised_to_run_error(exc, lowered.program)
            trace.exception(type_name=error.type_name, message=error.traced_message, span=exc.span)
            trace.run_end(ok=False)
            # A rejected declared setting default likewise promotes nothing, so
            # the same discard applies -- but this entry is reported as a run
            # that raised, so it consumes its node-id range like every other
            # entry that reached the interpreter.
            return raised(error)
        except HostConfigurationError as exc:
            # The materialized ``agent`` value cannot be dispatched: a
            # pre-execution host-configuration rejection rather than an
            # uncaught AgL exception, so it is reported as an ordinary
            # diagnostic -- like any other per-entry error, this never exits
            # the REPL process.
            trace.run_end(ok=False)
            self._ctx._link_image.restore_state(link_snapshot)
            self._ctx._advance_node_ids(new_next_id)
            kind, name = self._ctx._classify(checked.resolved.program)
            return EntryResult(
                kind=kind,
                name=name,
                value=None,
                value_type=None,
                diagnostics=[host_failure_diagnostic(exc, lowered.program.sources)],
                warnings=warnings,
                error=None,
                ok=False,
            )
        from agnette.agl.modules.ids import STD_CONFIG_ID

        self._ctx._record_declared_engine_defaults(
            frozenset(
                name
                for module_id, scope_path, name in cast(
                    "Mapping[BuiltinVarKey, object]", lowered.program.builtin_setting_defaults
                )
                if module_id == STD_CONFIG_ID and not scope_path
            ),
            interp,
        )

        def retain_library_state(module_ids: frozenset[ModuleId]) -> None:
            """Cache one coherent set of initialized library modules."""
            self._ctx._loaded_lib_modules.update(
                (module_id, new_modules[module_id])
                for module_id in module_ids
                if module_id in new_modules
            )
            self._ctx._link_image.mark_linked(module_ids, sources)
            self._retain_module_artifacts(resolved_program, checked_program, module_ids)
            self._ctx._param_seed_values = {
                key: seed
                for key, seed in self._ctx._param_seed_values.items()
                if host_param_module(key) not in module_ids
            } | {
                key: seed
                for key, seed in param_seeds.items()
                if host_param_module(key) in module_ids
            }
            self._ctx._function_seed_values |= {
                slot: decoded_function_seeds[key]
                for key, slot in function_slots.items()
                if key.module in module_ids
            }
            self._ctx._pending_param_raw_values = {
                key: raw
                for key, raw in self._ctx._pending_param_raw_values.items()
                if host_param_module(key) not in module_ids
            }

        def completed_library_module_ids() -> frozenset[ModuleId]:
            """Return fully initialized library modules retained by this entry.

            This includes modules checked by ``open()``: they are source-cached
            before their first entry initializes them, so a partial failure
            must mark their completed allocation as linked just like a newly
            loaded module. A module is retained only when its own initializers
            all ran AND every dependency it needs is retained too. An interrupt
            can abort a run between modules, so a module later in initialization
            order can complete while an earlier one it does not depend on does
            not; and a module import cycle makes the loader's initialization
            order arbitrary within the cycle, so a completed module can still
            depend on a later, unretained one. The dependency fixpoint below
            prunes those out.
            """
            candidates: set[ModuleId] = set()
            for module_id, module in lowered.program.modules.items():
                if module_id == lowered.program.entry_module:
                    continue
                completed_indices = interp.module_completed_initializer_indices.get(
                    module_id, set()
                )
                if completed_indices == set(range(len(module.initializers))):
                    candidates.add(module_id)

            available = set(candidates)
            while incomplete := {
                module_id
                for module_id in candidates
                if any(
                    dependency != lowered.program.entry_module and dependency not in available
                    for dependency in module_adjacency.get(module_id, ())
                )
            }:
                candidates.difference_update(incomplete)
                available.difference_update(incomplete)
            return frozenset(candidates)

        def promote(
            *,
            partial: bool,
            promoted_declaration_ids: frozenset[int],
            promoted_scope_region_paths: frozenset[tuple[str, ...]],
            promoted_use_declaration_ids: frozenset[int],
            unpromoted_library_modules: Iterable[CheckedModule] = (),
        ) -> tuple[str, ...]:
            return self._ctx._promote_ir_state(
                text=text,
                program=checked.resolved.program,
                checked=checked,
                next_start_id=new_next_id,
                partial=partial,
                promoted_declaration_ids=promoted_declaration_ids,
                promoted_scope_region_paths=promoted_scope_region_paths,
                promoted_use_declaration_ids=promoted_use_declaration_ids,
                retired_scopes=retired_member_scopes,
                entry_module_id=checked_program.entry_id,
                unpromoted_library_modules=unpromoted_library_modules,
            )

        def partial_failure(
            *, diagnostics: list[Diagnostic], error: "RunError | None"
        ) -> EntryResult:
            """Keep what this entry completed, drop what it did not, and report.

            The promotion plan applies the declaration-dependency fixpoint
            over the entry's completed IR initializers. Unlike a rejected
            entry, this one keeps a partial link delta rather than being
            restored wholesale, and needs no nominal rollback of its own: the
            link image's nominal state, including any ``builtin`` declaration's
            host-mint override, is rebuilt from the shared type table on every
            lowering. Library modules whose initializers did complete are
            retained, provided their dependencies completed too.
            """
            trace.run_end(ok=False)
            self._persist_interpreter_settings(interp, trace)
            completed_module_ids = completed_library_module_ids()
            promoted = lowered.promotion_plan.completed_declaration_ids(
                interp.module_completed_initializer_indices.get(
                    lowered.program.entry_module, set()
                ),
                completed_module_ids,
            )
            installed = promote(
                partial=True,
                promoted_declaration_ids=promoted,
                unpromoted_library_modules=(
                    module
                    for module_id, module in checked_program.modules.items()
                    if module_id != checked_program.entry_id
                    and module_id not in completed_module_ids
                ),
                promoted_scope_region_paths=lowered.promotion_plan.completed_scope_region_paths(
                    interp.module_completed_initializer_indices.get(
                        lowered.program.entry_module, set()
                    )
                ),
                promoted_use_declaration_ids=lowered.promotion_plan.completed_use_declaration_ids(
                    interp.module_completed_initializer_indices.get(
                        lowered.program.entry_module, set()
                    )
                ),
            )
            retain_library_state(completed_module_ids)
            kind, name = self._ctx._classify(checked.resolved.program)
            return EntryResult(
                kind=kind,
                name=name,
                value=None,
                value_type=None,
                diagnostics=diagnostics,
                warnings=warnings,
                error=error,
                ok=False,
                installed=installed,
            )

        try:
            # An interrupt or an uncaught raise terminates the processes this entry forked.
            with self._ctx._host.processes.scope():
                interp.run(report_initialized_only=True)
        except SystemExit as exc:
            trace.run_end(ok=exc.code is None or exc.code == 0)
            raise
        except AglRaise as exc:
            error = raised_to_run_error(exc, lowered.program)
            trace.exception(type_name=error.type_name, message=error.traced_message, span=exc.span)
            return partial_failure(diagnostics=[], error=error)
        except HostConfigurationError as exc:
            # A host-backed library value may be read after earlier entry work
            # completed. Preserve that completed state while reporting the
            # missing/invalid host value as an ordinary language diagnostic.
            return partial_failure(
                diagnostics=[host_failure_diagnostic(exc, lowered.program.sources)], error=None
            )
        except KeyboardInterrupt as exc:
            cancellation_message = (
                "Agent call cancelled — entry aborted."
                if isinstance(exc, AgentCancelled)
                else ENTRY_INTERRUPTED
            )
            return partial_failure(
                diagnostics=[Diagnostic(message=cancellation_message)], error=None
            )
        completed_entry_indices = range(
            len(lowered.program.modules[lowered.program.entry_module].initializers)
        )
        promote(
            partial=False,
            promoted_declaration_ids=lowered.promotion_plan.completed_declaration_ids(
                completed_entry_indices,
                checked_program.modules.keys(),
            ),
            promoted_scope_region_paths=lowered.promotion_plan.completed_scope_region_paths(
                completed_entry_indices
            ),
            promoted_use_declaration_ids=lowered.promotion_plan.completed_use_declaration_ids(
                completed_entry_indices
            ),
        )
        retain_library_state(
            frozenset(
                module_id
                for module_id in checked_program.modules
                if module_id != checked_program.entry_id
            )
        )
        self._retain_import_context(entry_imports, entry_uses)
        marker = lowered.trailing_expression
        initializer_values = interp.module_initializer_values.get(lowered.program.entry_module)
        captured = (
            initializer_values[marker]
            if marker is not None and initializer_values is not None
            else None
        )
        kind, name = self._ctx._classify(checked.resolved.program)
        value, value_type = self._ctx._echo_data_ir(orig_program, checked, captured)
        with self._ctx.spelling_superseded_apart():
            value_type_display = None if value_type is None else repr(value_type)
        quote_strings = self._ctx._quote_strings_for_entry(orig_program)
        from agnette.agl.repl.render import should_echo

        # Commit entry writes before echo, which may need a fresh interpreter.
        self._persist_interpreter_settings(interp, trace)
        echo, echo_unit = self._ctx._entry_echo
        shown = None
        if (
            value is not None
            and value_type is not None
            and should_echo(kind, value_type, echo=echo, echo_unit=echo_unit)
        ):
            shown = self._ctx.shown_value(
                value,
                value_type,
                type_table=checked.type_env.type_table,
                implied=checked_program.implied_constraints,
                quote_strings=quote_strings,
                interp=interp,
                entry_trace=trace,
            )
        trace.run_end(ok=True)
        return EntryResult(
            kind=kind,
            name=name,
            value=value,
            value_type=value_type,
            value_type_display=value_type_display,
            diagnostics=[],
            warnings=warnings,
            error=None,
            ok=True,
            quote_strings=quote_strings,
            shown=shown,
            type_table=checked.type_env.type_table,
            descriptors=ValueDescriptors.from_program(lowered.program),
        )

    def _retained_preamble(
        self,
        entry_imports: tuple[ImportDecl, ...],
        entry_uses: tuple[ImportDecl | ScopeRegion, ...],
        roots: RootSet,
        next_start_id: int,
    ) -> tuple[list[ImportDecl], list[ImportDecl | ScopeRegion], int]:
        """Expand retained entries and keep the newest import generation per module.

        Retained wildcards are re-expanded against the current roots, so a
        module added since the wildcard was written is imported now. A root
        import and a region-scoped import at some region path each own an
        independent chronological generation per module: every declaration
        for a module, at a given region path, in the newest entry that names
        it there is retained, while older declarations for that same module
        at that same region path are removed. An import at one region path
        never replaces a declaration at a different one -- in particular a
        region-scoped import never replaces a root import, or vice versa.
        Resolved ``use`` contributions are retained by session scope nodes,
        so this preamble contains imports only.
        """
        generations: list[tuple[list[ImportDecl], tuple[ImportDecl | ScopeRegion, ...]]] = []
        latest_generation: dict[tuple[tuple[str, ...], tuple[str, ...]], int] = {}
        for retained_root_decls, scoped_items in zip(
            self._ctx._accumulated_imports,
            self._ctx._accumulated_scoped_imports,
            strict=True,
        ):
            expanded_root_decls, next_start_id = self._expand_decls(
                retained_root_decls, roots, next_start_id
            )
            expanded_scoped, next_start_id = self._expand_retained_scoped_imports(
                scoped_items, roots, next_start_id
            )
            index = len(generations)
            generations.append((expanded_root_decls, expanded_scoped))
            generation_imports = (
                *expanded_root_decls,
                *self._scoped_import_decls(expanded_scoped),
            )
            for decl in generation_imports:
                latest_generation[self._generation_key(decl)] = index

        # *entry_imports* arrives already expanded; only the scoped ones still
        # need their module identities resolved. Wildcard expansion has one
        # definition: the node ids minted here are discarded with the
        # rebuilt declarations, since only each declaration's region path
        # and module identity are wanted.
        current_decls, _ = self._expand_decls(
            (*entry_imports, *self._scoped_import_decls(entry_uses)), roots, 0
        )
        current_index = len(generations)
        for decl in current_decls:
            latest_generation[self._generation_key(decl)] = current_index

        retained_root: list[ImportDecl] = []
        retained_scoped: list[ImportDecl | ScopeRegion] = []
        for index, (root_decls, scoped_items) in enumerate(generations):
            retained_root.extend(
                decl
                for decl in root_decls
                if latest_generation[self._generation_key(decl)] == index
            )
            retained_scoped.extend(
                self._filter_retained_scoped_decls(scoped_items, index, latest_generation)
            )
        return retained_root, retained_scoped, next_start_id

    @staticmethod
    def _generation_key(decl: ImportDecl) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return *decl*'s replacement-generation key: its region path and module identity.

        A root import (empty ``scope_path``) and a region-scoped import at
        some region path each own an independent chronological replacement
        decision per module -- keying only on module identity would let an
        import at one region path replace an unrelated declaration at
        another region path, or at the root.
        """
        from agnette.agl.syntax.nodes import scope_names

        return (scope_names(decl.scope_path), tuple(decl.module_path))

    @staticmethod
    def _expand_decls(
        decls: tuple[ImportDecl, ...],
        roots: RootSet,
        next_start_id: int,
    ) -> tuple[list[ImportDecl], int]:
        """Expand every wildcard in *decls* into exact-module declarations."""
        from dataclasses import replace

        from agnette.agl.modules.resolver import expand_wildcard

        expanded: list[ImportDecl] = []
        for decl in decls:
            if not decl.wildcard:
                expanded.append(decl)
                continue
            for module in expand_wildcard(tuple(decl.module_path), roots, span=decl.span):
                expanded.append(
                    replace(
                        decl,
                        module_path=module.segments,
                        wildcard=False,
                        node_id=next_start_id,
                    )
                )
                next_start_id += 1
        return expanded, next_start_id

    @staticmethod
    def _retained_scoped_import_items(
        items: tuple[Item, ...],
    ) -> tuple[ImportDecl | ScopeRegion, ...]:
        """Extract region-scoped imports, retaining their enclosing regions.

        A region-scoped ``import``'s bare contribution is only meaningful
        nested exactly where it was written -- unlike a root ``import``,
        already retained by the flat, module-wide accumulation channel -- so
        only a scoped one (``item.scope_path`` non-empty, which holds
        precisely when it is a region's own item) is captured here. A retained
        region drops its inner attributes: they apply to the entry that wrote them.
        """
        from dataclasses import replace

        from agnette.agl.syntax.nodes import ImportDecl, ScopeRegion

        retained: list[ImportDecl | ScopeRegion] = []
        for item in items:
            if isinstance(item, ImportDecl) and item.scope_path:
                retained.append(item)
            elif isinstance(item, ScopeRegion):
                nested = EntryPipeline._retained_scoped_import_items(item.items)
                if nested:
                    retained.append(replace(item, items=nested, attributes=()))
        return tuple(retained)

    @staticmethod
    def _scoped_import_decls(
        items: tuple[ImportDecl | ScopeRegion, ...],
    ) -> tuple[ImportDecl, ...]:
        """Flatten the region-scoped imports retained inside *items*."""
        from agnette.agl.syntax.nodes import ImportDecl, static_items

        return tuple(
            item
            for item in static_items(cast("tuple[Item, ...]", items))
            if isinstance(item, ImportDecl)
        )

    @staticmethod
    def _rewrite_scoped_items(
        items: tuple[ImportDecl | ScopeRegion, ...],
        *,
        rewrite_import: Callable[[ImportDecl], Iterable[ImportDecl]],
    ) -> tuple[ImportDecl | ScopeRegion, ...]:
        """Rebuild retained scoped imports, dropping empty region wrappers."""
        from dataclasses import replace

        from agnette.agl.syntax.nodes import ImportDecl

        rewritten: list[ImportDecl | ScopeRegion] = []
        for item in items:
            if isinstance(item, ImportDecl):
                rewritten.extend(rewrite_import(item))
            else:
                nested = EntryPipeline._rewrite_scoped_items(
                    cast("tuple[ImportDecl | ScopeRegion, ...]", item.items),
                    rewrite_import=rewrite_import,
                )
                if nested:
                    rewritten.append(replace(item, items=nested, attributes=()))
        return tuple(rewritten)

    @staticmethod
    def _expand_retained_scoped_imports(
        items: tuple[ImportDecl | ScopeRegion, ...],
        roots: RootSet,
        next_start_id: int,
    ) -> tuple[tuple[ImportDecl | ScopeRegion, ...], int]:
        """Expand scoped wildcard imports while preserving their region wrappers."""
        node_id = next_start_id

        def expand(decl: ImportDecl) -> tuple[ImportDecl, ...]:
            nonlocal node_id
            expanded, node_id = EntryPipeline._expand_decls((decl,), roots, node_id)
            return tuple(expanded)

        return EntryPipeline._rewrite_scoped_items(items, rewrite_import=expand), node_id

    @staticmethod
    def _filter_retained_scoped_decls(
        items: tuple[ImportDecl | ScopeRegion, ...],
        generation: int,
        latest_generation: Mapping[tuple[tuple[str, ...], tuple[str, ...]], int],
    ) -> tuple[ImportDecl | ScopeRegion, ...]:
        """Keep the newest retained import at each scoped module path."""

        def keep_newest_import(decl: ImportDecl) -> tuple[ImportDecl, ...]:
            key = EntryPipeline._generation_key(decl)
            return (decl,) if latest_generation[key] == generation else ()

        return EntryPipeline._rewrite_scoped_items(items, rewrite_import=keep_newest_import)

    def _retain_import_context(
        self,
        entry_imports: tuple[ImportDecl, ...],
        entry_uses: tuple[ImportDecl | ScopeRegion, ...],
    ) -> None:
        """Retain one successful entry's aligned root/scoped import generation.

        An entry that declares neither contributes no generation: an empty one
        can never own a module's newest generation nor retain anything, so
        recording it would only lengthen every later entry's replay.
        """
        if not entry_imports and not entry_uses:
            return
        self._ctx._accumulated_imports.append(entry_imports)
        self._ctx._accumulated_scoped_imports.append(entry_uses)

    def _open_host_interpreter(
        self,
        program: "ExecutableProgram",
        host_env: HostEnvironment,
        _engine: "EngineSettings",
    ) -> "AbstractContextManager[HostInterpreter]":
        """Open a host-call interpreter over *program* that sees the session as it is.

        It works on copies of the session's bindings and settings, so nothing it changes
        reaches them.
        The session's live settings stand in for decoded engine settings.
        """
        from agnette.agl.host_interpreter import host_interpreter

        return host_interpreter(
            program,
            use="reading a parameter",
            extern_registry=host_env.extern_registry,
            get_sandbox_context=host_env.get_sandbox_context,
            builtin_host_settings=self.builtin_host_settings(),
            process_environment=self._ctx._process_environment,
            max_call_depth=self._ctx._default_call_depth_limit,
            base_frame=self._ctx._ir_base_frame,
            function_param_seeds=self._ctx._function_seed_values,
        )

    def builtin_host_settings(self) -> dict[str | BuiltinVarKey, Value]:
        """Combine persistent engine and standard-library binding state."""
        settings: dict[str | BuiltinVarKey, Value] = {}
        for engine_key, value in self._ctx._current.items():
            settings[engine_key] = value
        for builtin_key, value in self._ctx._builtin_var_values.items():
            settings[builtin_key] = value
        return settings

    def interpreter(
        self,
        program: "ExecutableProgram",
        host_env: "HostEnvironment",
        *,
        trace: "TraceStore | None" = None,
        host_reconfigurer: "HostSettingsReconfigurer | None" = None,
        param_seeds: "Mapping[StaticBindingKey, Value] | None" = None,
        function_param_seeds: "Mapping[FunctionParamSlot, Value] | None" = None,
    ) -> "IrInterpreter":
        """An interpreter over *program*, the session's values and its real host."""
        from agnette.agl.eval.ir_interpreter import IrInterpreter

        # The current-value register already carries every key that is meaningful
        # yet (a host seed, or a declared default learned by an earlier entry): a
        # key genuinely absent here is exactly one this interpreter should learn
        # its own ``std/config`` declared default for, rather than have imposed on it.
        return IrInterpreter(
            program,
            get_sandbox_context=host_env.get_sandbox_context,
            resolve_agent_spec=host_env.resolve_agent_spec,
            resolve_agent_sandbox=self._ctx._resolve_agent_sandbox,
            strict_json=self._ctx._default_strict_json,
            max_call_depth=self._ctx._default_call_depth_limit,
            trace=trace,
            echo_agent_output=self._ctx._echo_agent_output,
            base_frame=self._ctx._ir_base_frame,
            extern_registry=host_env.extern_registry,
            host_reconfigurer=host_reconfigurer,
            builtin_host_settings=self.builtin_host_settings(),
            param_seeds=param_seeds,
            function_param_seeds=function_param_seeds,
            process_environment=self._ctx._process_environment,
            host=self._ctx._host,
        )

    def _persist_interpreter_settings(self, interp: "IrInterpreter", trace: "TraceStore") -> None:
        """Persist completed setting writes and the live trace destination."""
        self._ctx._update_engine_settings(interp)
        # A store disabled by a failed write nulls its own path for the rest of
        # the entry; that is a transient I/O condition, not a destination the
        # session should adopt.  Keeping the session path lets the next entry
        # retry at the original destination.  A store that settled into no-trace
        # mode deliberately (``std/config::trace := false``) does persist ``None``.
        if not trace.disabled:
            self._ctx._trace_path = trace.path
