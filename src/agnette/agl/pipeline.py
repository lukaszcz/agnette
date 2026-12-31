"""PipelineDriver — top-of-stack orchestrator for the AgL execution pipeline.

Drives the full ``parse → scope → typecheck → matchcompile → lower/link → IR eval`` pipeline:
registers agents, validates host-supplied program arguments, materializes
output contracts, and executes the program (or stops after static checking for
``agm check``). Structured outputs use the JSON codec with
lenient-by-default recovery.

``agnette.agl.runtime`` is the eval-free services layer (agents, codecs, arguments,
types).  This module is the top-of-stack host façade that depends on both
``runtime`` services and ``agnette.agl.eval``.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, TypedDict, TypeVar, cast

from agnette.agl.compiled_entry import (
    Companion,
    CompiledEntry,
    LinkedProgram,
    ProgramInventory,
    select_program_inventory,
)
from agnette.agl.diagnostics import (
    AglError,
    Diagnostic,
    diagnostic_from_span,
)
from agnette.agl.eval.ir_interpreter import (
    HostConfigurationError,
    IrInterpreter,
    lazy_interpreter,
)
from agnette.agl.ir.nodes import IrShowEvidence, UseDefault
from agnette.agl.ir.static_keys import FunctionParamKey
from agnette.agl.program_host import (
    ArgumentPreflight,
    ArgumentPreflightFailure,
    HostUnavailableError,
    ProgramHost,
    RunOptions,
    RunResult,
    evaluate_host_constant,
    host_failure_diagnostic,
    wire_companions,
)
from agnette.agl.recursion import frontend_recursion_boundary
from agnette.agl.runtime.agents import AgentFn
from agnette.agl.runtime.engine_config import EngineSettings
from agnette.agl.runtime.host_session import HostSession
from agnette.agl.runtime.types import (
    HostParamInfo,
    ProgramDeclInfo,
    ProgramParamInfo,
)
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.testing.discovery import DiscoveredTest
from agnette.agl.testing.labels import case_labels, labelling_field
from agnette.agl.warning_policy import WarningOutcome, WarningPolicy, apply_program_policy
from agnette.core.parse import DEFAULT_TEST_TIMEOUT
from agnette.util.graph import reachable_from

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from pathlib import Path

    from agnette.agent.spec_defaults import AgentSpecResolver
    from agnette.agl.attributes import ProgramOptionSpec
    from agnette.agl.ir.builtin_vars import BuiltinVarKey
    from agnette.agl.ir.ids import SymbolId
    from agnette.agl.ir.nodes import IrExpr
    from agnette.agl.ir.program import (
        ExecutableProgram,
        IrTest,
    )
    from agnette.agl.ir.static_keys import HostParamKey, StaticBindingKey
    from agnette.agl.matchcompile import MatchCompiledProgram
    from agnette.agl.matchcompile.stage import MatchCompilationResult
    from agnette.agl.modules.ids import ModuleId
    from agnette.agl.modules.loader import ModuleGraph
    from agnette.agl.modules.roots import RootSet
    from agnette.agl.runtime.engine_config import AgentSandboxResolver
    from agnette.agl.runtime.externs import ExternRegistry
    from agnette.agl.runtime.host_settings import HostSettingsPolicy
    from agnette.agl.runtime.sessions import SessionHost
    from agnette.agl.runtime.test_context import TestContext
    from agnette.agl.runtime.test_sessions import RealAgents
    from agnette.agl.scope.program import ResolvedModule, ResolvedProgram
    from agnette.agl.semantics.types import Type
    from agnette.agl.semantics.values import ArrayValue, Value
    from agnette.agl.syntax.advisories import SpacedQualifier
    from agnette.agl.syntax.nodes import Expr, FuncDef, Program
    from agnette.agl.syntax.spans import SourceSpan
    from agnette.agl.typecheck.env import CheckedModule
    from agnette.agl.typecheck.program import CheckedProgram
    from agnette.core.origin import HostValue
    from agnette.packages.model import PackageInfo
    from agnette.sandbox.prepare import SandboxContext

_ResultT = TypeVar("_ResultT")


class ArtifactProvenanceError(Exception):
    """A cached compiler artifact does not belong to the prepared source it is
    handed back with.

    The artifact seam is internal — a caller passes back an artifact this
    pipeline produced for a specific prepared source — so a mismatch is a
    host-wiring bug with no user-facing remedy, not a diagnostic about the
    program. Only optional self-validation re-verifies artifact provenance.
    """


@dataclass(frozen=True, slots=True)
class _ExecutableProvenance:
    """Pipeline-owned cache metadata kept out of the typeless execution IR.

    ``executable`` is never read: it keeps the executable alive so its
    ``id()``, which keys this cache, cannot be recycled by a later object.
    """

    executable: "ExecutableProgram"
    prepared: "PreparedProgram"
    selected_program: ProgramDeclInfo | None


@dataclass(frozen=True, slots=True)
class ProgramDiscovery(ProgramInventory):
    """Result of ``PipelineDriver.discover_programs``: the inventory and the static products."""

    checked: "CheckedProgram | None" = None
    compiled: "MatchCompiledProgram | None" = None


@dataclass(frozen=True, slots=True)
class DiscoveredSuite:
    """Result of ``PipelineDriver.discover_tests``: an entry module's compiled tests.

    ``tests`` lists them in source order; on failure it is empty and
    ``diagnostics`` says why. The other fields are what ``run_test`` runs.
    """

    prepared: "PreparedProgram"
    tests: tuple[DiscoveredTest, ...]
    diagnostics: tuple[Diagnostic, ...]
    warnings: tuple[Diagnostic, ...]
    linked: LinkedProgram | None = None


@dataclass(frozen=True, slots=True)
class ParsedEntry:
    """Result of :meth:`PipelineDriver.parse_entry`.

    The entry source parsed once, ahead of module-graph loading and scope
    resolution. Lets a caller transform the entry AST before
    :meth:`PipelineDriver.prepare_parsed_entry` loads imports and resolves the
    whole program.

    ``program``
        The parsed entry AST, or ``None`` when parsing failed (in which case
        ``diagnostics`` holds the error).
    ``next_id``
        The first node id not yet consumed by this parse — the seed for
        module-graph loading.
    ``spaced_qualifiers``
        Lexical advisories collected while parsing the entry, threaded into
        module-graph loading.
    ``diagnostics``
        A parse failure, or empty on success.
    ``warnings``
        TAB advisories collected while parsing the entry.
    """

    source: str
    entry_path: "Path | None"
    program: "Program | None"
    next_id: int
    spaced_qualifiers: "tuple[SpacedQualifier, ...]"
    diagnostics: tuple[Diagnostic, ...]
    warnings: tuple[Diagnostic, ...]


@dataclass(frozen=True, slots=True)
class PreparedProgram:
    """Result of the load + scope phase of an AgL multi-module program.

    Produced by :meth:`PipelineDriver.prepare_program` and consumed by
    :meth:`PipelineDriver.run_prepared`.

    ``resolved``
        The fully loaded and scope-resolved module graph, or ``None`` when
        loading or scope resolution failed (in which case ``diagnostics``
        holds the error and ``run_prepared`` short-circuits).
    ``diagnostics``
        Error-severity load/scope diagnostics; empty on success.
    ``warnings``
        Non-fatal lex (TAB) and scope warnings; present even on failure.
    ``resolved_before_failure``
        The modules scope finished before it failed (empty unless ``resolved``
        is ``None`` because scope raised): the modules whose ``@allow`` regions
        are known. Read through :attr:`resolutions`.
    ``companion_paths``
        Each loaded module's Python companion path (``None`` when the module
        declares no extern), keyed by module id. Empty when loading failed.
        Consumed by ``run_prepared`` to import and resolve every
        declared extern before evaluation.
    """

    roots: "RootSet"
    resolved: "ResolvedProgram | None"
    diagnostics: tuple[Diagnostic, ...]
    warnings: tuple[Diagnostic, ...]
    companion_paths: "dict[ModuleId, Path | None]" = field(default_factory=dict)
    resolved_before_failure: "dict[ModuleId, ResolvedModule]" = field(default_factory=dict)

    @property
    def resolutions(self) -> "Iterable[ResolvedModule]":
        """Every module scope resolved, whether or not the program as a whole did."""
        modules = self.resolved_before_failure if self.resolved is None else self.resolved.modules
        return modules.values()


class PipelineDriver(ProgramHost):
    """Host API for the AgL interpreter.

    Adds the static passes to the services of :class:`ProgramHost`, whose parameters it takes.

    Further constructor parameters
    ------------------------------
    warning_policy : WarningPolicy or None
        The static-warning levels (``None``: the catalog defaults). Applied per
        invocation after type checking: a denied warning is a static error, so
        nothing is lowered or run.
    real_agents : RealAgents or None
        What a test run by :meth:`run_test` reaches once it allows real agents
        (``None``: no real agents, so its sessions stay fake).
    """

    def __init__(
        self,
        *,
        default_strict_json: bool = False,
        agent_dispatcher: AgentFn | None = None,
        session_host: "SessionHost | None" = None,
        shell_exec_timeout: float | None = None,
        default_call_depth_limit: int | None = None,
        extern_registry: "ExternRegistry | None" = None,
        get_sandbox_context: "Callable[[], SandboxContext] | None",
        resolve_agent_spec: "AgentSpecResolver | None",
        resolve_agent_sandbox: "AgentSandboxResolver | None" = None,
        warning_policy: WarningPolicy | None = None,
        real_agents: "RealAgents | None" = None,
    ) -> None:
        super().__init__(
            default_strict_json=default_strict_json,
            agent_dispatcher=agent_dispatcher,
            session_host=session_host,
            shell_exec_timeout=shell_exec_timeout,
            default_call_depth_limit=default_call_depth_limit,
            extern_registry=extern_registry,
            get_sandbox_context=get_sandbox_context,
            resolve_agent_spec=resolve_agent_spec,
            resolve_agent_sandbox=resolve_agent_sandbox,
        )
        self._real_agents = real_agents
        self._warning_policy = warning_policy if warning_policy is not None else WarningPolicy()
        # Only preflight exposes lowered executables for later resumption. Keep
        # their source provenance here rather than in typeless IR.
        self._executable_provenance: dict[int, _ExecutableProvenance] = {}

    def _cached_executable_program(
        self,
        executable: "ExecutableProgram",
        resolved: "ResolvedProgram",
    ) -> ProgramDeclInfo | None:
        """Return the program a preflight *executable* was lowered for.

        ``None`` for an executable lowered for no program, as a test suite's is.
        """
        if self_validation_enabled() and (
            id(executable) not in self._executable_provenance
            or self._executable_provenance[id(executable)].prepared.resolved is not resolved
        ):
            raise ArtifactProvenanceError(
                "Cached executable was not issued by this pipeline for the prepared source."
            )
        return self._executable_provenance[id(executable)].selected_program

    @staticmethod
    def parse_entry(
        entry_source: str,
        *,
        entry_path: "Path | None" = None,
        inline_code: bool = False,
    ) -> ParsedEntry:
        """Parse *entry_source* once, ahead of module-graph loading.

        The first half of :meth:`prepare_program`, split out before module
        loading so a host can transform an entry AST before scope resolution.
        Collects TAB and spaced-qualifier advisories.  Non-raising: an
        ``AglSyntaxError`` is captured into :attr:`ParsedEntry.diagnostics`
        with ``program`` left ``None``.
        *inline_code* applies the ``agm exec -c`` synthetic-entry wrap.
        """
        from agnette.agl.diagnostics import AglSyntaxError
        from agnette.agl.lexer import tab_warning_collector
        from agnette.agl.modules.loader import EntryParseSyntaxError, parse_entry_module

        with tab_warning_collector() as tab_sink:
            try:
                with frontend_recursion_boundary():
                    parsed_module = parse_entry_module(
                        entry_source, entry_path=entry_path, inline_code=inline_code
                    )
            except AglSyntaxError as exc:
                spaced_qualifiers = (
                    exc.spaced_qualifiers if isinstance(exc, EntryParseSyntaxError) else ()
                )
                return ParsedEntry(
                    source=entry_source,
                    entry_path=entry_path,
                    program=None,
                    next_id=0,
                    spaced_qualifiers=spaced_qualifiers,
                    diagnostics=(exc.to_diagnostic(),),
                    warnings=tuple(tab_sink),
                )
            except AglError as exc:
                return ParsedEntry(
                    source=entry_source,
                    entry_path=entry_path,
                    program=None,
                    next_id=0,
                    spaced_qualifiers=(),
                    diagnostics=(exc.to_diagnostic(),),
                    warnings=tuple(tab_sink),
                )
        program = parsed_module.program
        next_id = parsed_module.next_id

        return ParsedEntry(
            source=entry_source,
            entry_path=entry_path,
            program=program,
            next_id=next_id,
            spaced_qualifiers=parsed_module.spaced_qualifiers,
            diagnostics=(),
            warnings=tuple(tab_sink),
        )

    @staticmethod
    def prepare_parsed_entry(
        parsed: ParsedEntry,
        *,
        roots: "RootSet | None" = None,
        package_roots: "Iterable[PackageInfo]" = (),
        default_stdlib: bool = True,
    ) -> PreparedProgram:
        """Load imports and resolve scope for an already-parsed entry.

        The second half of :meth:`prepare_program`, taking
        :meth:`parse_entry`'s result: drives
        ``load imports → resolve_program``.

        Non-raising in the same way as :meth:`prepare_program`: every load or
        scope failure is captured into :attr:`PreparedProgram.diagnostics`
        rather than raised, with ``resolved`` left ``None``.
        """
        from agnette.agl.lexer import tab_warning_collector
        from agnette.agl.modules.loader import build_repl_graph
        from agnette.agl.scope.program import resolve_program
        from agnette.util.text import normalize_newlines

        entry_source = parsed.source
        entry_path = parsed.entry_path

        if roots is None:
            from pathlib import Path

            from agnette.agl.modules.roots import RootSet, assemble_roots
            from agnette.config.module_roots import (
                ModuleRootsConfig,
                StdlibResolutionError,
                resolve_lib_root,
                select_stdlib_root,
            )

            cwd = Path.cwd()
            entry_directory = entry_path.resolve().parent if entry_path is not None else cwd
            try:
                stdlib = select_stdlib_root(home=Path.home(), anchor=entry_directory)
            except StdlibResolutionError as exc:
                return PreparedProgram(
                    RootSet(roots=frozenset()),
                    None,
                    (Diagnostic(message=str(exc)),),
                    parsed.warnings,
                )
            roots = assemble_roots(
                invocation_root=entry_directory,
                stdlib_root=stdlib.root,
                stdlib_installed=stdlib.installed,
                lib_root=resolve_lib_root(
                    ModuleRootsConfig(lib_root=None, extra=()), home=Path.home()
                ),
                configured=(),
                cli=(),
                cwd=cwd,
                package_roots=package_roots,
            )

        if parsed.program is None:
            return PreparedProgram(roots, None, parsed.diagnostics, parsed.warnings)

        resolutions: dict[ModuleId, ResolvedModule] = {}
        with tab_warning_collector() as tab_sink:
            try:
                with frontend_recursion_boundary():
                    graph, next_id, _ = build_repl_graph(
                        parsed.program,
                        parsed.next_id,
                        path=entry_path,
                        cached={},
                        roots=roots,
                        default_stdlib=default_stdlib,
                        spaced_qualifiers=parsed.spaced_qualifiers,
                        source_text=normalize_newlines(entry_source),
                    )
                    resolved = resolve_program(graph, resolutions=resolutions)
            except AglError as exc:
                return PreparedProgram(
                    roots,
                    None,
                    (exc.to_diagnostic(),),
                    (*parsed.warnings, *tab_sink),
                    resolved_before_failure=resolutions,
                )
        warnings: tuple[Diagnostic, ...] = (*parsed.warnings, *tab_sink)

        companion_paths = {mid: lm.companion_path for mid, lm in graph.modules.items()}
        return PreparedProgram(
            roots,
            resolved,
            (),
            warnings,
            companion_paths,
        )

    @staticmethod
    def prepare_program(
        entry_source: str,
        *,
        entry_path: "Path | None" = None,
        roots: "RootSet | None" = None,
        package_roots: "Iterable[PackageInfo]" = (),
        default_stdlib: bool = True,
    ) -> PreparedProgram:
        """Load and resolve the program rooted at *entry_source* once.

        Drives ``parse → load imports → resolve_program`` for the entry module
        and every reachable module — a thin wrapper over :meth:`parse_entry`
        followed by :meth:`prepare_parsed_entry`, kept for callers that have
        no use for the split (most of them).

        Non-raising: any load (``ModuleNotFound``, ``AmbiguousModule``,
        ``ModulePrefixNotFound``, ``ImportEntryError``), parse
        (``AglSyntaxError``), or scope (``AglScopeError``) failure is
        captured into :attr:`PreparedProgram.diagnostics` rather than raised,
        with ``resolved`` left ``None``.  TAB advisories are captured
        as warnings via the lex-pass context manager.
        """
        parsed = PipelineDriver.parse_entry(entry_source, entry_path=entry_path)
        return PipelineDriver.prepare_parsed_entry(
            parsed,
            roots=roots,
            package_roots=package_roots,
            default_stdlib=default_stdlib,
        )

    def run(
        self,
        source: str,
        *,
        check_only: bool = False,
        echo_agent_output: bool = False,
        trace_file: "Path | None" = None,
        entry_path: "Path | None" = None,
        roots: "RootSet | None" = None,
        package_roots: "Iterable[PackageInfo]" = (),
        default_stdlib: bool = True,
        builtin_var_seeds: "Mapping[BuiltinVarKey, Value] | None" = None,
        process_environment: "Mapping[str, str] | None" = None,
    ) -> RunResult:
        """Compile and run a program with the standard module roots by default.

        ``builtin_var_seeds`` supplies typed host values by their complete
        ``(ModuleId, scope_path, name)`` identity. It is independent of the
        engine-only ``builtin_host_settings`` accepted by :meth:`run_prepared`.
        """
        return self.run_prepared(
            self.prepare_program(
                source,
                entry_path=entry_path,
                roots=roots,
                package_roots=package_roots,
                default_stdlib=default_stdlib,
            ),
            check_only=check_only,
            echo_agent_output=echo_agent_output,
            trace_file=trace_file,
            builtin_var_seeds=builtin_var_seeds,
            process_environment=process_environment,
            select_default_program=True,
        )

    def _discover_static(self, prepared: PreparedProgram) -> ProgramDiscovery:
        """Run typecheck + match compilation.

        The static-pipeline steps :meth:`discover_programs` needs before
        building its own program-declaration products: typecheck and match
        compilation.

        Returns a :class:`ProgramDiscovery` whose ``programs`` is always
        empty — :meth:`discover_programs` fills it in on success.

        On success both :attr:`~ProgramDiscovery.checked` and
        :attr:`~ProgramDiscovery.compiled` are non-``None``. On failure
        ``compiled`` is always ``None``; ``checked`` is non-``None`` only for
        a match-compile failure (the checked program is still meaningful),
        and ``None`` for every earlier failure.
        """
        if prepared.resolved is None:
            outcome = self._govern_warnings(prepared, None)
            return ProgramDiscovery(
                programs=(),
                checked=None,
                compiled=None,
                diagnostics=(*prepared.diagnostics, *outcome.denied),
                warnings=outcome.reported,
            )

        checked, tc_diagnostics = _run_typecheck_program(prepared.resolved)
        outcome = self._govern_warnings(prepared, checked)
        all_warnings = outcome.reported

        if checked is None or outcome.denied:
            return ProgramDiscovery(
                programs=(),
                checked=None,
                compiled=None,
                diagnostics=(*tc_diagnostics, *outcome.denied),
                warnings=all_warnings,
            )

        compiled, match_diagnostics = _run_matchcompile_program(checked, prepared.resolved)
        if compiled is None:
            return ProgramDiscovery(
                programs=(),
                checked=checked,
                compiled=None,
                diagnostics=match_diagnostics,
                warnings=all_warnings,
            )

        return ProgramDiscovery(
            programs=(), checked=checked, compiled=compiled, diagnostics=(), warnings=all_warnings
        )

    def discover_programs(self, prepared: PreparedProgram) -> ProgramDiscovery:
        """Discover every ``program def`` declaration with its typed parameter signature.

        The successful artifact is returned for later lowering by
        :meth:`run_prepared`. Reports each
        program's own value-parameter signature (``ProgramDeclInfo.parameters``),
        ready for :meth:`preflight_arguments`/:meth:`run_prepared` with
        ``arguments``.
        """
        static = self._discover_static(prepared)
        checked = static.checked
        if static.compiled is None or checked is None:
            return static
        # A checked program implies a resolved one.
        resolved = cast("ResolvedProgram", prepared.resolved)
        return replace(
            static,
            programs=_program_decl_infos(checked, resolved.graph),
            host_params=declared_param_infos(checked, resolved.graph),
        )

    def compile_entry(self, prepared: PreparedProgram) -> CompiledEntry:
        """Compile *prepared* for every program its entry module declares."""
        static = self.discover_programs(prepared)
        linked: LinkedProgram | None = None
        failure: tuple[Diagnostic, ...] = ()
        if static.compiled is not None:
            result, executable, checked = self._lower_and_record(
                prepared, None, compiled=static.compiled
            )
            if executable is None or checked is None:
                failure = tuple(result.diagnostics)
            else:
                linked = link_program(prepared, checked, executable)
        return CompiledEntry(
            programs=static.programs,
            diagnostics=static.diagnostics,
            warnings=static.warnings,
            host_params=static.host_params,
            linked=linked,
            lowering_failure=failure,
        )

    def discover_tests(
        self,
        prepared: PreparedProgram,
        *,
        label_timeout: float = DEFAULT_TEST_TIMEOUT,
        label_test: Callable[[tuple[str, ...]], bool] | None = None,
    ) -> DiscoveredSuite:
        """Compile *prepared* and list the tests its entry module declares.

        The suite keeps what :meth:`run_test` runs, so no test compiles anything.
        A ``show`` naming a case runs in a forked process, which needs this one to be
        single-threaded, for at most *label_timeout* seconds. If *label_test* is given,
        only tests whose paths it accepts have their custom case labels rendered.
        """

        static = self._discover_static(prepared)
        if static.compiled is None:
            return DiscoveredSuite(prepared, (), static.diagnostics, static.warnings)
        result, executable, _checked = self._lower_and_record(
            prepared, None, compiled=static.compiled
        )
        if executable is None:
            return DiscoveredSuite(prepared, (), tuple(result.diagnostics), tuple(result.warnings))
        checked = static.compiled.checked
        linked = link_program(prepared, checked, executable)

        @contextmanager
        def open_show(
            cases: "Sequence[_ShownCase]",
            module_ids: "set[ModuleId]",
        ) -> "Iterator[tuple[list[Diagnostic], Callable[[int], str]]]":
            """Show *cases*, with the companions of *module_ids* loaded and agents and HTTP
            refused.
            """
            try:
                with self._open_host_interpreter(
                    linked,
                    use="naming a test case",
                    builtin_host_settings={},
                    process_environment=None,
                    module_ids=module_ids,
                ):

                    def show(index: int) -> str:
                        evidence, value, label, field = cases[index]
                        with self._open_host_interpreter(
                            linked,
                            use="naming a test case",
                            builtin_host_settings={},
                            process_environment=None,
                            module_ids=module_ids,
                        ) as host:
                            return host.show(value, evidence, field, type_label=label)

                    yield [], show
            except HostUnavailableError as unavailable:
                # Nothing is shown where there are diagnostics.
                yield unavailable.diagnostics, str

        tests, diagnostics = _declared_tests(
            checked, executable, open_show, label_timeout, label_test
        )
        return DiscoveredSuite(
            prepared,
            () if diagnostics else tests,
            diagnostics,
            tuple(result.warnings),
            linked,
        )

    def run_test(
        self,
        suite: DiscoveredSuite,
        test: DiscoveredTest,
        *,
        case: int | None = None,
        context: "TestContext",
        process_environment: "Mapping[str, str] | None" = None,
        before_execution: "Callable[[], None] | None" = None,
    ) -> RunResult:
        """Run *test* of *suite* once, on module state of its own.

        *suite* must be one this driver discovered, and *case* is the index of
        the case to run, given exactly when the test has cases. ``@param``
        bindings and engine settings have their declared defaults, and no agent
        is resolved; a sandboxed ``exec`` uses the driver's sandbox context.
        While the test allows real agents, this driver's ``real_agents`` resolves
        and sandboxes their calls. *context* decides the test's effects. ``exec`` and companions see
        *process_environment*, which is empty when ``None``. *before_execution*
        is called once the companions are loaded, before the modules are
        initialized.

        The result is ``ok`` for a passing test, carries ``error`` for an
        exception that escaped it, and ``diagnostics`` when it could not be run.
        ``SystemExit`` from the test propagates.
        """
        from agnette.agl.ir.program import ValueDescriptors
        from agnette.agl.runtime.arguments import diagnose_process_environment
        from agnette.agl.runtime.trace import TraceStore

        linked = cast(LinkedProgram, suite.linked)
        executable = linked.executable
        self._cached_executable_program(
            executable, cast("ResolvedProgram", suite.prepared.resolved)
        )
        host_env = self.host_environment()
        # Writes nothing, but locates call sites.
        trace = TraceStore(path=None, sources=executable.sources)

        def failure(diagnostics: list[Diagnostic]) -> RunResult:
            return RunResult(
                ok=False, diagnostics=diagnostics, error=None, warnings=list(suite.warnings)
            )

        unwired = wire_companions(
            linked.companions,
            registry=host_env.extern_registry,
            roots=linked.roots,
            descriptors=ValueDescriptors.from_program(executable),
            module_ids=executable.modules.keys(),
        )
        if unwired:
            return failure(unwired)
        environment_diagnostic = diagnose_process_environment(process_environment)
        if environment_diagnostic is not None:
            return failure([environment_diagnostic])

        def evaluate() -> dict[str, Value]:
            """Run the test on a host session of its own."""
            from agnette.agl.runtime.test_sessions import TestSessionHost

            declared = executable.tests[test.node_id]
            values = _case_values(declared, lazy_interpreter(executable))
            if before_execution is not None:
                before_execution()
            sessions = TestSessionHost(
                context,
                self._real_agents,
                linked.engine_decoders,
            )
            host = HostSession(sessions, fallback_debug=lambda: False, policy=context)
            interpreter = IrInterpreter(
                executable,
                host=host,
                get_sandbox_context=host_env.get_sandbox_context,
                resolve_agent_spec=sessions.resolve_agent_spec,
                resolve_agent_sandbox=sessions.resolve_agent_sandbox,
                trace=trace,
                extern_registry=host_env.extern_registry,
                process_environment=process_environment,
            )
            # Served beyond the run, so ending the host still follows the test's settings.
            with host.serving(interpreter), host.owned():
                return interpreter.run(
                    entry=declared.function_id,
                    arguments=() if values is None else (values[cast(int, case)],),
                )

        return self._evaluation_result(executable, evaluate, trace=trace, warnings=suite.warnings)

    def run_prepared(
        self,
        prepared: PreparedProgram,
        *,
        check_only: bool = False,
        echo_agent_output: bool = False,
        trace_file: "Path | None" = None,
        invoked_command: str | None = None,
        program_function: str | None = None,
        program_span: "SourceSpan | None" = None,
        compiled: "MatchCompiledProgram | None" = None,
        executable: "ExecutableProgram | None" = None,
        host_settings_policy: "HostSettingsPolicy | None" = None,
        builtin_host_settings: "Mapping[str, Value] | None" = None,
        builtin_var_seeds: "Mapping[BuiltinVarKey, Value] | None" = None,
        param_seeds: "Mapping[StaticBindingKey, Value] | None" = None,
        function_param_seeds: "Mapping[FunctionParamKey, Value] | None" = None,
        process_environment: "Mapping[str, str] | None" = None,
        program_symbol: "SymbolId | None" = None,
        select_default_program: bool = False,
        arguments: "tuple[Value | UseDefault, ...] | None" = None,
    ) -> RunResult:
        """Execute an already loaded and scoped program without reloading.

        Resumes the pipeline at type checking: ``check_program`` → match
        compilation → ``lower_program`` → ``IrInterpreter``.

        When *prepared* carries a load/scope failure (``resolved is
        None``), its diagnostics are surfaced unchanged and nothing executes.

        ``compiled``
            When the caller has already typechecked and match-compiled the program
            (for example via :meth:`discover_programs`), pass the result
            here to skip those static passes. ``None`` runs them here.

        ``program_symbol``
            A selected linked ``program def`` symbol to invoke after module
            initializers have run, within the interpreter's managed execution
            boundary. ``None`` invokes no declared entry after initialization.

        ``invoked_command``
            CLI command spelling to include in ``run_start`` when supplied by
            a host.

        ``program_function`` and ``program_span``
            Selected ``program def`` declaration name and source span for the
            ``run_start`` record.

        ``arguments``
            *program_symbol*'s own bound value-parameter argument list, in
            declaration order (:meth:`preflight_arguments`) — this method
            does not validate a supplied *arguments* against the program's
            signature; preflight it first. ``None`` (the default) derives one
            from *program_symbol*'s own signature instead: every parameter
            defers to its own default, and a required parameter with none is
            a clean pre-execution diagnostic. ``()`` explicitly means zero
            arguments, correct only for a parameterless program — passing it
            for a program with parameters is a caller contract violation.

        ``executable``
            When this driver has already lowered this exact program (via
            :meth:`preflight_arguments`), pass the executable here to run it as-is:
            lowering is skipped, so a program is lowered only once however many
            times a host resumes it. An executable from another source or driver
            is rejected. ``None`` lowers here, before the check-only stop or
            evaluation.
        """
        result, _executable, _checked = self._run_program(
            prepared,
            RunOptions(
                check_only=check_only,
                echo_agent_output=echo_agent_output,
                trace_file=trace_file,
                invoked_command=invoked_command,
                program_function=program_function,
                program_span=program_span,
                host_settings_policy=host_settings_policy,
                builtin_host_settings=builtin_host_settings,
                builtin_var_seeds=builtin_var_seeds,
                param_seeds=param_seeds,
                function_param_seeds=function_param_seeds,
                process_environment=process_environment,
                program_symbol=program_symbol,
                select_default_program=select_default_program,
                arguments=arguments,
            ),
            compiled=compiled,
            executable=executable,
        )
        return result

    def check_prepared(
        self, prepared: PreparedProgram, *, compiled: "MatchCompiledProgram | None" = None
    ) -> RunResult:
        """Run the full static pipeline over *prepared*, with no execution.

        *compiled* is the match-compiled program of a prior :meth:`discover_programs`.

        An intent-revealing façade over ``run_prepared(..., check_only=True)``:
        drives typecheck, match compilation, and lowering, reporting every
        static failure lowering catches (an invalid ``resource``/``resource-dir``
        path), with no execution.
        """
        return self.run_prepared(prepared, check_only=True, compiled=compiled)

    @staticmethod
    def typecheck_resolved(resolved: "ResolvedProgram") -> "CheckedProgram | None":
        """Type-check *resolved*, or return ``None`` when type checking failed."""
        return _run_typecheck_program(resolved)[0]

    def _lower_and_record(
        self,
        prepared: PreparedProgram,
        program: ProgramDeclInfo | None,
        *,
        compiled: "MatchCompiledProgram | None" = None,
    ) -> "tuple[RunResult, ExecutableProgram | None, CheckedProgram | None]":
        """Lower *prepared* under ``check_only`` and record the executable's provenance.

        The tail of :meth:`preflight_arguments` and :meth:`discover_tests`: lowers
        the program, selecting *program*'s module if one is given, without executing
        it, then registers the lowered executable's cache provenance so a later
        ``run_prepared(executable=...)`` or ``run_test`` call can validate and reuse
        it instead of lowering a second time.
        """
        result, executable, checked = self._run_program(
            prepared,
            RunOptions(check_only=True),
            compiled=compiled,
            selected_program=program,
        )
        if executable is not None:
            self._executable_provenance[id(executable)] = _ExecutableProvenance(
                executable=executable,
                prepared=prepared,
                selected_program=program,
            )
        return result, executable, checked

    def preflight_arguments(
        self,
        prepared: PreparedProgram,
        program: ProgramDeclInfo,
        *,
        positional: "tuple[HostValue, ...]" = (),
        compiled: "MatchCompiledProgram | None" = None,
        param_values: "Mapping[HostParamKey, HostValue] | None" = None,
        param_values_lower: "Mapping[HostParamKey, HostValue] | None" = None,
        param_values_inherited: "Mapping[HostParamKey, HostValue] | None" = None,
        supplied: "frozenset[HostParamKey]" = frozenset(),
        engine_seeds: "Callable[[EngineSettings], Mapping[str, Value]] | None" = None,
        process_environment: "Mapping[str, str] | None" = None,
    ) -> "ArgumentPreflight | ArgumentPreflightFailure":
        """Validate program arguments and host parameter values before execution.

        Runs the static pipeline exactly as :meth:`run_prepared` does under
        ``check_only``, then binds and decodes the values against the lowered program
        (:meth:`~agnette.agl.program_host.ProgramHost.preflight_linked`, which documents
        them). Hand the lowered executable and the bound arguments back to
        :meth:`run_prepared` (``executable=``, ``arguments=``) to execute it
        without lowering it a second time.
        """
        result, executable, checked = self._lower_and_record(prepared, program, compiled=compiled)
        if executable is None or checked is None:
            return ArgumentPreflightFailure(result=result)
        return self.preflight_linked(
            link_program(prepared, checked, executable),
            program,
            positional=positional,
            param_values=param_values,
            param_values_lower=param_values_lower,
            param_values_inherited=param_values_inherited,
            supplied=supplied,
            engine_seeds=engine_seeds,
            process_environment=process_environment,
            warnings=result.warnings,
        )

    def _run_program(
        self,
        prepared: PreparedProgram,
        options: RunOptions,
        *,
        compiled: "MatchCompiledProgram | None" = None,
        executable: "ExecutableProgram | None" = None,
        selected_program: ProgramDeclInfo | None = None,
    ) -> "tuple[RunResult, ExecutableProgram | None, CheckedProgram | None]":
        """Back program execution and parameter preflight with one pipeline body.

        Returns the run result together with the lowered program it ran (the one
        supplied as *executable*, or the one lowered here) and its checked program, or
        ``None`` for both when a pass before lowering failed.
        """
        if prepared.resolved is None:
            outcome = self._govern_warnings(prepared, None)
            return (
                RunResult(
                    ok=False,
                    diagnostics=[*prepared.diagnostics, *outcome.denied],
                    error=None,
                    warnings=list(outcome.reported),
                ),
                None,
                None,
            )
        resolved = prepared.resolved

        host_env = self.host_environment()
        if executable is not None:
            selected_program = self._cached_executable_program(executable, resolved)
        if compiled is not None:
            if self_validation_enabled():
                _check_program_artifact_provenance(resolved, compiled.checked)

        # Reuse a supplied match-compiled program rather than repeating its
        # typecheck and match-compilation passes.
        tc_diagnostics: tuple[Diagnostic, ...] = ()
        checked: CheckedProgram | None
        if compiled is not None:
            checked = compiled.checked
        else:
            checked, tc_diagnostics = _run_typecheck_program(resolved)
        outcome = self._govern_warnings(prepared, checked)
        warnings = list(outcome.reported)
        if checked is None or outcome.denied:
            return (
                RunResult(
                    ok=False,
                    diagnostics=[*tc_diagnostics, *outcome.denied],
                    error=None,
                    warnings=warnings,
                ),
                None,
                None,
            )

        if compiled is None:
            compiled, match_diagnostics = _run_matchcompile_program(checked, resolved)
            if compiled is None:
                return (
                    RunResult(
                        ok=False,
                        diagnostics=list(match_diagnostics),
                        error=None,
                        warnings=warnings,
                    ),
                    None,
                    None,
                )

        # An already lowered program is not lowered again: the program is lowered
        # exactly once per host invocation, however many times the host resumes
        # the pipeline.
        if executable is None:
            executable, lowering_diagnostics = _run_lower_program(compiled, resolved)
            if executable is None:
                return (
                    RunResult(
                        ok=False,
                        diagnostics=list(lowering_diagnostics),
                        error=None,
                        warnings=list(warnings),
                    ),
                    None,
                    None,
                )

        if selected_program is not None:
            executable = select_program_inventory(
                executable, resolved.graph.adjacency, selected_program
            )

        if not options.check_only:
            # Extern (Python FFI) companions: import and resolve every declared
            # extern up front — fail-fast, before evaluation,
            # and after every static pass (so a static error elsewhere is reported
            # instead, with no companion import side effect). The check-only stop
            # happens before this host-side import step to preserve its
            # no-side-effects contract.
            linked = link_program(prepared, checked, executable)
            return self.run_linked(linked, options, warnings=warnings), executable, checked

        return (
            self._execute_ir(executable, options, host_env=host_env, warnings=warnings),
            executable,
            checked,
        )

    def _govern_warnings(
        self, prepared: PreparedProgram, checked: "CheckedProgram | None"
    ) -> WarningOutcome:
        """Apply this driver's warning policy to the raw warnings of *prepared* and *checked*.

        The raw warnings are lexer and scope ones plus the checker's, which the caches
        keep unfiltered; the policy runs on every invocation, whichever pass failed,
        with the regions of every module scope resolved. Callers append the denied
        errors after the errors of the failing pass. The one call site of the policy
        in this driver; the dependency cap reads the invocation's ``prepared.roots``.
        """
        raw = (*prepared.warnings, *(() if checked is None else checked.warnings))
        return apply_program_policy(
            raw,
            prepared.resolutions,
            self._warning_policy,
            scope_complete=prepared.resolved is not None,
            roots=prepared.roots,
        )

    @property
    def warning_policy(self) -> WarningPolicy:
        return self._warning_policy


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _case_values(test: "IrTest", get_interp: "Callable[[], IrInterpreter]") -> "list[Value] | None":
    """Evaluate the cases of *test*, or return ``None`` without ``@cases``.

    Raises :class:`HostConfigurationError` if they cannot be evaluated.
    """
    if test.cases is None:
        return None
    return cast("ArrayValue", evaluate_host_constant(get_interp(), test.cases)).elements


# A case an instance shows: its ``Show`` evidence, its value, and its type's name.
# The evidence, value and type label of a case to show, and the field to show of a record
# whose evidence is derived.
type _ShownCase = "tuple[IrExpr, Value, str, str | None]"

# What preparing to show the cases gives, as :data:`~agnette.agl.testing.isolation.OpenShow` does.
type _OpenedShow = "AbstractContextManager[tuple[list[Diagnostic], Callable[[int], str]]]"


def _declared_tests(
    checked: "CheckedProgram",
    executable: "ExecutableProgram",
    open_show: "Callable[[Sequence[_ShownCase], set[ModuleId]], _OpenedShow]",
    label_timeout: float,
    label_test: Callable[[tuple[str, ...]], bool] | None,
) -> tuple[tuple[DiscoveredTest, ...], tuple[Diagnostic, ...]]:
    """Return the entry module's tests, in source order, and the diagnostics of their cases.

    A diagnostic reports each ``@cases`` that is empty or cannot be evaluated, and each
    companion that the ``show`` naming a case needs and cannot be loaded. Such a case is
    labelled by *open_show* in forked processes, ``<Type>`` where that fails.
    """
    from agnette.agl.ir.program import ValueDescriptors
    from agnette.agl.syntax.nodes import scope_names
    from agnette.agl.testing.isolation import show_isolated

    entry = checked.modules[checked.entry_id].resolved
    descriptors = ValueDescriptors.from_program(executable)
    get_interp = lazy_interpreter(executable)
    declared: "list[tuple[FuncDef, IrTest, list[Value] | None]]" = []
    diagnostics: list[Diagnostic] = []
    for item in entry.test_functions():
        test = executable.tests[item.node_id]
        try:
            values = _case_values(test, get_interp)
        except HostConfigurationError as exc:
            diagnostics.append(host_failure_diagnostic(exc, executable.sources))
            continue
        if values is not None and not values:
            expression = cast("Expr", entry.attributes.tests[item.node_id])
            diagnostics.append(
                diagnostic_from_span(
                    f"Test '{item.name}' has no cases: the array of its '@cases' is empty.",
                    expression.span,
                )
            )
        declared.append((item, test, values))

    # What an exception shows by depends on its type at run time.
    shows = executable.exception_shows
    exceptions = frozenset() if shows is None else shows.uses

    # Isolate tables from each other so skipping one cannot change another's labels.
    shown: "list[list[str | None] | None]" = []
    for item, test, values in declared:
        evidence = test.case_show
        path = (*scope_names(item.scope_path), item.name)
        if evidence is None or values is None or (label_test is not None and not label_test(path)):
            shown.append(None)
            continue
        texts: "list[str | None]" = [None] * len(values)
        shown.append(texts)
        [label] = executable.functions[test.function_id].param_labels
        cases: "list[_ShownCase]" = []
        slots: list[int] = []
        for index, value in enumerate(values):
            field = None
            if isinstance(evidence, IrShowEvidence):
                field = labelling_field(value)
                if field is None:
                    continue
            cases.append((evidence, value, label, field))
            slots.append(index)
        if cases:
            found, unwired = show_isolated(
                partial(
                    open_show, cases, _extern_modules(checked, {*test.case_instances, *exceptions})
                ),
                len(cases),
                label_timeout,
            )
            if unwired:
                return (), (*diagnostics, *unwired)
            for text, index in zip(found, slots, strict=True):
                texts[index] = f"<{label}>" if text is None else text

    tests = tuple(
        DiscoveredTest(
            path=(*scope_names(item.scope_path), item.name),
            node_id=item.node_id,
            span=item.span,
            doc=entry.attributes.docs.get(item.node_id),
            case_labels=None if values is None else case_labels(values, descriptors, texts),
        )
        for (item, test, values), texts in zip(declared, shown, strict=True)
    )
    return tests, tuple(diagnostics)


def _extern_modules(checked: "CheckedProgram", instances: Iterable[int]) -> "set[ModuleId]":
    """The modules of the externs reachable from the *instances* declared at those nodes."""
    from agnette.agl.syntax.nodes import scope_names
    from agnette.agl.typecheck.reachability import reachable_from

    table = checked.modules[checked.entry_id].type_env.type_table
    roots = [
        instance.declaration_key
        for node_id in instances
        if (instance := table.instance_declared_at(node_id)) is not None
    ]
    reached = reachable_from(checked, *roots).functions
    return {
        mid
        for mid, funcdef, _ in _extern_declarations(checked)
        if (mid, scope_names(funcdef.scope_path), funcdef.name) in reached
    }


def _program_decl_infos(
    checked: "CheckedProgram",
    graph: "ModuleGraph",
) -> tuple[ProgramDeclInfo, ...]:
    """Return every ``program def`` declaration's info, in stable sorted order.

    Pairs each ``program def`` the shared
    :func:`~agnette.agl.typecheck.program.program_funcdefs` walk yields with its
    own typed value-parameter signature. Used by
    :meth:`PipelineDriver.discover_programs`.
    """
    from agnette.agl.syntax.nodes import scope_names
    from agnette.agl.typecheck.program import program_funcdefs
    from agnette.agl.typecheck.reachability import reachable_from

    program_infos: list[ProgramDeclInfo] = []
    for module_id, checked_module, item in program_funcdefs(checked.modules):
        scope_path = scope_names(item.scope_path)
        program_infos.append(
            ProgramDeclInfo(
                module=module_id,
                scope_path=scope_path,
                name=item.name,
                node_id=item.node_id,
                span=item.span,
                parameters=_program_param_infos(checked, module_id, item),
                is_entry=module_id == checked.entry_id,
                doc=checked_module.resolved.attributes.docs.get(item.node_id),
                reachable=reachable_from(checked, (module_id, scope_path, item.name)),
                # Memoized on the graph, so sibling program defs of one module
                # share the one walk that closed over it.
                closure=graph.source_reachable_modules(module_id),
                owner=graph.owner_of(module_id),
            )
        )
    program_infos.sort(
        key=lambda info: (
            not info.is_entry,
            info.module.path_str(),
            info.declaration_path,
        )
    )
    return tuple(program_infos)


class _HostParamPresentation(TypedDict):
    """The checked-type presentation fields every :class:`HostParamInfo` factory takes."""

    candidates: tuple[str, ...]
    owner: "Path | None"


class _ModulePresenter:
    """Presents the host parameters of one checked module (candidates, owner)."""

    __slots__ = ("_module", "_owner", "_type_table")

    def __init__(
        self,
        checked: "CheckedProgram",
        graph: "ModuleGraph",
        module_id: "ModuleId",
    ) -> None:
        self._module = checked.modules[module_id]
        self._type_table = self._module.type_env.type_table
        self._owner = graph.owner_of(module_id)

    def completing(self, node_id: int, info: HostParamInfo) -> HostParamInfo:
        """Return *info*, of the parameter at *node_id*, marked if it is completed by code."""
        if not _completes_by_code(self._module, node_id):
            return info
        return replace(info, completion_key=info.key)

    def __call__(self, type_: "Type") -> _HostParamPresentation:
        """Return the presentation of a parameter checked as *type_*."""
        from agnette.agl.semantics.completion import derived_candidates

        return _HostParamPresentation(
            candidates=derived_candidates(type_, self._type_table),
            owner=self._owner,
        )


def _per_module_param_infos(
    checked: "CheckedProgram",
    graph: "ModuleGraph",
    collect: "Callable[[ModuleId, CheckedModule, _ModulePresenter], Iterable[HostParamInfo]]",
) -> dict["ModuleId", tuple[HostParamInfo, ...]]:
    """Return each checked module's host parameters, as *collect* yields them in source order."""
    return {
        module_id: tuple(
            collect(module_id, checked_module, _ModulePresenter(checked, graph, module_id))
        )
        for module_id, checked_module in checked.modules.items()
    }


def _module_param_infos(
    checked: "CheckedProgram",
    graph: "ModuleGraph",
) -> dict["ModuleId", tuple[HostParamInfo, ...]]:
    """Return each checked module's marked static bindings in source order.

    *graph* supplies each parameter's module owner.
    """
    from agnette.agl.syntax.nodes import static_binding_name

    def collect(
        module_id: "ModuleId", checked_module: "CheckedModule", present: "_ModulePresenter"
    ) -> Iterator[HostParamInfo]:
        for binding in checked_module.resolved.param_bindings():
            binding_type = checked_module.type_env.binding_type_of(binding.node_id)
            info = HostParamInfo.module_param(
                module_id,
                binding.scope_path,
                static_binding_name(binding.item),
                binding_type,
                binding.cli,
                inherit=binding.inherit,
                **present(binding_type),
            )
            yield present.completing(binding.node_id, info)

    return _per_module_param_infos(checked, graph, collect)


def _function_param_infos(
    checked: "CheckedProgram",
    graph: "ModuleGraph",
) -> dict["ModuleId", tuple[HostParamInfo, ...]]:
    """Return each checked module's ``@param`` ``def`` parameters in source order."""

    def collect(
        module_id: "ModuleId", checked_module: "CheckedModule", present: "_ModulePresenter"
    ) -> Iterator[HostParamInfo]:
        for binding in checked_module.resolved.function_param_bindings():
            signature = checked_module.type_env.function_signature_of(binding.function.node_id)
            param_type = signature.params[binding.index].type
            info = HostParamInfo.function_param(
                module_id,
                binding.scope_path,
                binding.function.name,
                binding.param.name,
                param_type,
                binding.cli,
                inherit=binding.inherit,
                **present(param_type),
            )
            yield present.completing(binding.param.node_id, info)

    return _per_module_param_infos(checked, graph, collect)


def declared_param_infos(
    checked: "CheckedProgram", graph: "ModuleGraph"
) -> dict["ModuleId", tuple[HostParamInfo, ...]]:
    """Return each checked module's module then function parameters, with no reachability filter."""
    modules = _module_param_infos(checked, graph)
    functions = _function_param_infos(checked, graph)
    return {module_id: (*params, *functions[module_id]) for module_id, params in modules.items()}


def _program_param_infos(
    checked: "CheckedProgram",
    module_id: "ModuleId",
    funcdef: "FuncDef",
) -> tuple[ProgramParamInfo, ...]:
    """Return *funcdef*'s checked parameter signature as host-facing info.

    Pairs each AST ``Param`` (for its declaration span and the
    option presentation scope recognized for it) with the checker's
    ``ParamSpec`` (for its zone, type, and default) positionally — the two
    describe the same parameter list, in the same declaration order.
    """
    from agnette.agl.ir.static_keys import FunctionParamKey
    from agnette.agl.semantics.completion import derived_candidates
    from agnette.agl.syntax.nodes import scope_names

    checked_module = checked.modules[module_id]
    type_table = checked_module.type_env.type_table
    signature = checked_module.type_env.function_signature_of(funcdef.node_id)
    return tuple(
        ProgramParamInfo(
            name=param_spec.name,
            kind=param_spec.kind,
            type=param_spec.type,
            has_default=param_spec.has_default,
            span=ast_param.span,
            cli=_typed_option_spec(
                checked_module.resolved.attributes.program_options[ast_param.node_id],
                param_spec.type,
            ),
            candidates=derived_candidates(param_spec.type, type_table),
            inherit=checked_module.resolved.attributes.inherits.get(ast_param.node_id, ()),
            completion_key=(
                FunctionParamKey(
                    module_id, scope_names(funcdef.scope_path), funcdef.name, param_spec.name
                )
                if _completes_by_code(checked_module, ast_param.node_id)
                else None
            ),
        )
        for ast_param, param_spec in zip(funcdef.params, signature.params, strict=True)
    )


def _completes_by_code(module: "CheckedModule", node_id: int) -> bool:
    """Whether completing the host parameter at *node_id* of *module* runs program code."""
    terms = module.host_evidence.get(node_id)
    return terms is not None and terms.complete is not None


def _typed_option_spec(spec: "ProgramOptionSpec", type_: "Type") -> "ProgramOptionSpec":
    """Return *spec* with its positional CLI default settled against the checked type.

    Scope recognition marks every unzoned required parameter. One whose type
    has a negative polarity stays flag-addressed: a positional slot cannot
    spell ``--no-x``.
    """
    from agnette.agl.semantics.types import is_negatable_host_type

    if spec.cli_positional and is_negatable_host_type(type_):
        return replace(spec, cli_positional=False)
    return spec


def _check_program_artifact_provenance(
    resolved: "ResolvedProgram",
    checked: "CheckedProgram",
) -> None:
    """Assert a cached artifact wraps the exact prepared resolutions.

    Source identity is the provenance contract: structurally equal resolutions
    prepared in separate passes are not interchangeable compiler inputs. The
    check anchors on the resolution object itself, which typecheck leaves
    unchanged — it records final pattern-slot meanings in checker-owned maps —
    so a compiled artifact must wrap the very object that was prepared, not
    merely one sharing its parsed program. Match-compiled programs are checked
    through their ``checked``, which carries the resolutions the compiler
    consumed. Call sites guard this check with :func:`self_validation_enabled`:
    the production path should not pay for an invariant it cannot violate.
    """
    same_provenance = (
        resolved.entry_id == checked.entry_id
        and resolved.modules.keys() == checked.modules.keys()
        and all(
            checked.modules[module_id].resolved is module.resolved
            for module_id, module in resolved.modules.items()
        )
    )
    if not same_provenance:
        raise ArtifactProvenanceError(
            "Cached match-compilation artifact does not belong to the prepared source."
        )


def _run_typecheck_program(
    resolved: "ResolvedProgram",
) -> "tuple[CheckedProgram | None, tuple[Diagnostic, ...]]":
    """Run the program typecheck pass without raising."""
    from agnette.agl.typecheck.program import check_program

    try:
        with frontend_recursion_boundary():
            checked = check_program(resolved)
    except AglError as exc:
        return None, (exc.to_diagnostic(),)
    return checked, ()


def compile_retained_matches(
    checked: CheckedProgram,
    graph: ModuleGraph,
    previous: MatchCompiledProgram | None = None,
    detached: "Collection[ModuleId]" = (),
) -> MatchCompilationResult:
    """Share library match sites across hosts, keeping entries and failures fresh.

    Sites of *previous*, an earlier compilation, serve the checked modules it
    holds. Retained sites are exchanged only if *checked*'s built-in names follow
    its sources, which alone identify them, and never for the *detached* modules:
    those *checked* holds as other sources than *graph*'s had them checked.
    """
    from agnette.agl.artifact_cache import (
        retain_match_sites,
        retained_match_sites,
        retained_module_sources,
    )
    from agnette.agl.matchcompile import cached_module_sites, compile_program_matches

    retainable = retained_module_sources(graph)
    if detached:
        retainable = {mid: found for mid, found in retainable.items() if mid not in detached}
    shared = checked.builtins_follow_sources
    cached = retained_match_sites(retainable, checked.modules) if shared else {}
    for module_id, sites in cached_module_sites(previous).items():
        if sites.owner is checked.modules.get(module_id):
            cached[module_id] = sites
    result = compile_program_matches(checked, cached)
    if result.compiled is not None and shared:
        retain_match_sites(retainable, cached_module_sites(result.compiled))
    return result


def _run_matchcompile_program(
    checked: "CheckedProgram",
    resolved: "ResolvedProgram",
) -> "tuple[MatchCompiledProgram | None, tuple[Diagnostic, ...]]":
    """Run program-level match compilation without raising.

    Sites retained for a module's sources, by this process or an earlier one, are
    reused (:func:`compile_retained_matches`).
    """
    from agnette.agl.matchcompile import diagnostics_from_match_issues

    result = compile_retained_matches(checked, resolved.graph)
    if result.compiled is None:
        return None, diagnostics_from_match_issues(result.issues, resolved.speller)
    return result.compiled, ()


def _run_lower_program(
    compiled: "MatchCompiledProgram",
    resolved: "ResolvedProgram",
) -> "tuple[ExecutableProgram | None, tuple[Diagnostic, ...]]":
    """Lower and link a match-compiled program without raising."""
    from agnette.agl.lower import lower_program
    from agnette.agl.syntax.resources import ResourceError
    from agnette.agl.typecheck.program import top_level_type_labeller

    try:
        with frontend_recursion_boundary():
            executable = lower_program(
                compiled, label_type=top_level_type_labeller(resolved, compiled.checked)
            )
    except (AglError, ResourceError) as exc:
        return None, (diagnostic_from_span(str(exc), exc.span),)
    return executable, ()


def compilation_diagnostics(resolved: "ResolvedProgram") -> "tuple[Diagnostic, ...]":
    """Type-check, match-compile and lower *resolved*, returning the failing stage's diagnostics."""
    checked, diagnostics = _run_typecheck_program(resolved)
    if checked is None:
        return diagnostics
    compiled, diagnostics = _run_matchcompile_program(checked, resolved)
    if compiled is None:
        return diagnostics
    return _run_lower_program(compiled, resolved)[1]


def _extern_declarations(
    checked: "CheckedProgram",
    module_ids: "set[ModuleId] | None" = None,
) -> "list[tuple[ModuleId, FuncDef, str]]":
    """Return every declared extern with its module and its companion name.

    An extern resolves in its declaring module's companion under the name
    scope recorded for it — its ``@extern-name`` argument, or its declared
    member name. Scope rejects two externs of one module claiming the same
    companion name, so this list stays one-to-one with companion callables.
    """
    from agnette.agl.syntax.nodes import FuncDef, ScopeRegion

    def collect(items: tuple[object, ...]) -> list[FuncDef]:
        declarations: list[FuncDef] = []
        for item in items:
            if isinstance(item, ScopeRegion):
                declarations.extend(collect(item.items))
            elif isinstance(item, FuncDef) and item.is_extern:
                declarations.append(item)
        return declarations

    declarations = [
        (mid, funcdef, mod.resolved.attributes.extern_names[funcdef.node_id])
        for mid, mod in checked.modules.items()
        if module_ids is None or mid in module_ids
        for funcdef in collect(mod.resolved.program.body.items)
    ]
    return declarations


def program_companions(
    checked: "CheckedProgram", companion_paths: "Mapping[ModuleId, Path | None]"
) -> tuple[Companion, ...]:
    """Return the companions *checked*'s modules declare externs in, in module order.

    *companion_paths* gives every extern-declaring module's, and ``None`` or nothing for
    the others.
    """
    declaring = {mid for mid, path in companion_paths.items() if path is not None}
    if not declaring:
        return ()
    externs: dict[ModuleId, list[str]] = {}
    for module_id, _, name in _extern_declarations(checked, declaring):
        externs.setdefault(module_id, []).append(name)

    def segments(module_id: ModuleId) -> tuple[str, ...]:
        return module_id.segments

    return tuple(
        Companion(
            mid,
            cast("Path", companion_paths[mid]),
            checked.modules[mid].resolved.program.node_id,
            tuple(sorted(externs[mid])),
        )
        for mid in sorted(externs, key=segments)
    )


def link_program(
    prepared: PreparedProgram, checked: "CheckedProgram", executable: "ExecutableProgram"
) -> LinkedProgram:
    """Return *executable*, lowered from *prepared* and *checked*, with what running it needs."""
    from agnette.agl.lower.program import completion_instances
    from agnette.agl.standard_decoders import StandardEngineDecoders

    resolved = cast("ResolvedProgram", prepared.resolved)
    adjacency = resolved.graph.adjacency
    return LinkedProgram(
        executable=executable,
        adjacency=adjacency,
        companions=program_companions(checked, prepared.companion_paths),
        engine_decoders=StandardEngineDecoders(resolved.modules, prepared.roots),
        completion_modules={
            key: frozenset(
                reachable_from(completion_instances(checked, key), adjacency.__getitem__)
            )
            for key, evidence in executable.host_evidence.items()
            if evidence.complete is not None
        },
        roots=prepared.roots,
    )
