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
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, TypedDict, TypeVar, cast

from agnette.agl.diagnostics import (
    AglError,
    Diagnostic,
    diagnostic_from_span,
    format_diagnostic_location,
)
from agnette.agl.eval.ir_interpreter import (
    HostConfigurationError,
    IrInterpreter,
    lazy_interpreter,
    resolver_over_interpreter,
)
from agnette.agl.ir.nodes import IrShowEvidence, UseDefault
from agnette.agl.ir.static_keys import FunctionParamKey
from agnette.agl.recursion import frontend_recursion_boundary
from agnette.agl.runtime.agents import AgentFn
from agnette.agl.runtime.convert import json_excerpt
from agnette.agl.runtime.engine_config import EngineSettings, engine_setting_params
from agnette.agl.runtime.host_session import HostSession
from agnette.agl.runtime.types import (
    HostEnvironment,
    HostParamInfo,
    ProgramDeclInfo,
    ProgramParamInfo,
)
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.exceptions import NOTHING_SHOWN, ShownException
from agnette.agl.testing.discovery import DiscoveredTest
from agnette.agl.testing.labels import case_labels, labelling_field
from agnette.agl.warning_policy import WarningOutcome, WarningPolicy, apply_program_policy
from agnette.core.cleanup import notes_of
from agnette.core.parse import DEFAULT_TEST_TIMEOUT
from agnette.util.graph import reachable_from, reachable_nodes
from agnette.util.text import bounded, quoted_excerpt

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from pathlib import Path

    from agnette.agent.spec_defaults import AgentSpecResolver
    from agnette.agl.attributes import ProgramOptionSpec
    from agnette.agl.host_interpreter import HostInterpreter
    from agnette.agl.ir.builtin_vars import BuiltinVarKey
    from agnette.agl.ir.contracts import ExceptionFieldEncode, ParamDecoder
    from agnette.agl.ir.ids import Location, NominalId, SourceId, SymbolId
    from agnette.agl.ir.nodes import IrExpr
    from agnette.agl.ir.program import (
        ExecutableProgram,
        IrTest,
        NominalDescriptor,
        SourceFile,
        ValueDescriptors,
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
    from agnette.agl.runtime.param_resolution import HostReaders
    from agnette.agl.runtime.sessions import SessionHost
    from agnette.agl.runtime.test_context import TestContext
    from agnette.agl.runtime.test_sessions import RealAgents
    from agnette.agl.runtime.trace import TraceStore
    from agnette.agl.scope.program import ResolvedModule, ResolvedProgram
    from agnette.agl.semantics.exceptions import AglRaise
    from agnette.agl.semantics.types import Type
    from agnette.agl.semantics.values import ArrayValue, ExceptionValue, Value
    from agnette.agl.syntax.advisories import SpacedQualifier
    from agnette.agl.syntax.nodes import Expr, FuncDef, Program
    from agnette.agl.syntax.spans import SourceSpan
    from agnette.agl.typecheck.env import CheckedModule
    from agnette.agl.typecheck.program import CheckedProgram
    from agnette.core.origin import HostValue
    from agnette.packages.model import OwnedTree, PackageInfo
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
class ProgramDiscovery:
    """Result of ``PipelineDriver.discover_programs``.

    Reports every ``program def`` declaration with its own typed
    value-parameter signature (``ProgramDeclInfo.parameters``), plus each
    checked module's static parameter inventory. :meth:`params_for` projects
    that inventory through one program's static reachability without another
    static pass.
    """

    programs: tuple[ProgramDeclInfo, ...]
    checked: "CheckedProgram | None"
    compiled: "MatchCompiledProgram | None"
    diagnostics: tuple[Diagnostic, ...]
    warnings: tuple[Diagnostic, ...]
    # Per checked module: its module parameters, then its functions' parameters.
    host_params: Mapping["ModuleId", tuple[HostParamInfo, ...]] = field(default_factory=dict)

    def params_for(self, program: ProgramDeclInfo) -> tuple[HostParamInfo, ...]:
        """Return the host parameters of *program*.

        Its reached module and function parameters (closure modules first), then
        the engine settings. *program*'s own parameters are program arguments.
        """
        return (*self._params(program, include_closure=False), *engine_setting_params())

    def declared_params_for(self, program: ProgramDeclInfo) -> tuple[HostParamInfo, ...]:
        """Return the module and function parameters *program*'s closure declares or reaches.

        A superset of :meth:`params_for` for declaration-route diagnostics, which
        accept a key whether or not the program references the parameter.
        """
        return self._params(program, include_closure=True)

    def all_params(self) -> tuple[HostParamInfo, ...]:
        """Return every checked module's module and function parameters."""
        return tuple(param for params in self.host_params.values() for param in params)

    def declared_programs_for(self, program: ProgramDeclInfo) -> tuple[ProgramDeclInfo, ...]:
        """Return the other programs declared by *program*'s closure modules."""
        closure = frozenset(program.closure)
        return tuple(
            other for other in self.programs if other is not program and other.module in closure
        )

    def _params(
        self, program: ProgramDeclInfo, *, include_closure: bool
    ) -> tuple[HostParamInfo, ...]:
        """Select inventory entries the program reaches, or also every closure module declares.

        Closure modules come first, in order, then the others; a module's
        parameters precede its functions'.
        *program*'s own function parameters are skipped.
        """
        closure = frozenset(program.closure)
        own = program.declaration_key
        reachable = program.reachable
        selected: list[HostParamInfo] = []
        for module_id in (*program.closure, *(m for m in self.host_params if m not in closure)):
            declared = include_closure and module_id in closure
            for param in self.host_params.get(module_id, ()):
                function = (
                    param.key.declaration_key if isinstance(param.key, FunctionParamKey) else None
                )
                if function == own:
                    continue
                if function is None:
                    reached = param.key in reachable.params
                else:
                    reached = function in reachable.functions
                if declared or reached:
                    selected.append(param)
        return tuple(selected)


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
    compiled: "MatchCompiledProgram | None" = None
    executable: "ExecutableProgram | None" = None


@dataclass(frozen=True, slots=True)
class ArgumentPreflight:
    """Successful result of ``PipelineDriver.preflight_arguments``.

    ``result``
        The check-only run result of the static pipeline.
    ``executable``
        The lowered program *arguments* were checked against. Hand it back to
        ``PipelineDriver.run_prepared`` as ``executable`` (with this same
        ``arguments``) to execute it without lowering it a second time.
    ``arguments``
        The bound, decoded arguments, ready for ``run_prepared``'s own
        ``arguments`` — one entry per declared parameter, in declaration
        order.
    ``param_seeds``
        The decoded module-parameter values, ready for ``run_prepared``.
        Already folds in any ``@config`` entry targeting a ``@param``
        binding, at its rank between the declaration-route and ``@inherit``
        tiers (:meth:`PipelineDriver.preflight_arguments`).
    ``function_param_seeds``
        The decoded ``@param`` ``def``-parameter values, ready for ``run_prepared``:
        every other function's parameters a host supplied or ``@config`` set, and
        *program*'s own bound ``@param`` arguments, whose value so reaches every call
        that omits them.
    ``engine``
        The engine settings every source supplied, merged by rank: each setting's
        decoded winning value and winning :class:`ParamTier`. A setting no source
        sets is absent. The host derives the settings that depend on several keys
        (``trace``) from it.
    ``engine_decoders``
        The engine-setting decoders the settings were decoded through, for the host's own
        values of those types.
    """

    result: "RunResult"
    executable: "ExecutableProgram"
    arguments: "tuple[Value | UseDefault, ...]"
    param_seeds: "Mapping[StaticBindingKey, Value]"
    function_param_seeds: "Mapping[FunctionParamKey, Value]"
    engine: EngineSettings
    engine_decoders: "Mapping[str, ParamDecoder]"


@dataclass(frozen=True, slots=True)
class ArgumentPreflightFailure:
    """Failed result of ``PipelineDriver.preflight_arguments``; ``result`` holds the diagnostics.

    ``usage_diagnostics`` are the failures of values the command line or environment
    supplied and the positional-binding, duplicate and missing-argument diagnostics (an
    unknown argument, or a positional-only one given by name, only when supplied),
    separate from the static and configured-value diagnostics so CLI hosts can present
    them as usage errors.
    """

    result: "RunResult"
    usage_diagnostics: "tuple[Diagnostic, ...]" = ()


@dataclass(frozen=True, slots=True)
class RunOptions:
    """The execution knobs of one ``run_prepared`` call.

    Threaded unchanged from :meth:`PipelineDriver.run_prepared`, which names
    and documents them, through :meth:`PipelineDriver._run_program` down to
    :meth:`PipelineDriver._execute_ir`. It deliberately carries only what
    reaches execution, and is not to be completed with the rest of
    ``run_prepared``'s keywords: the cached ``compiled``/
    ``executable`` artifacts and ``selected_program`` are consumed by the
    static passes and stop there, and ``host_env``/``warnings`` are assembled
    mid-pipeline rather than supplied by the caller.
    """

    check_only: bool = False
    echo_agent_output: bool = False
    trace_file: "Path | None" = None
    invoked_command: str | None = None
    program_function: str | None = None
    program_span: "SourceSpan | None" = None
    host_settings_policy: "HostSettingsPolicy | None" = None
    builtin_host_settings: "Mapping[str, Value] | None" = None
    builtin_var_seeds: "Mapping[BuiltinVarKey, Value] | None" = None
    param_seeds: "Mapping[StaticBindingKey, Value] | None" = None
    function_param_seeds: "Mapping[FunctionParamKey, Value] | None" = None
    process_environment: "Mapping[str, str] | None" = None
    program_symbol: "SymbolId | None" = None
    select_default_program: bool = False
    arguments: "tuple[Value | UseDefault, ...] | None" = None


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


@dataclass(frozen=True, slots=True)
class RunError:
    """Structured representation of an uncaught AgL exception.

    ``type_name`` is the exception's declared type name (e.g. ``"AgentParseError"``).
    ``fields`` is a mapping from field names to JSON-shaped Python values.
    ``source`` is the raise site's source file display name (e.g. a canonical
    module path, or ``"<repl>"``/``"<command>"``) when the span is known;
    ``None`` in the same rare case as ``line``.
    ``line`` is the 1-based source line of the raise site when known; ``None``
    only for the raw Python-recursion-limit backstop that can escape module
    initialization before any call site is recorded (see
    ``IrInterpreter.run``'s outer ``except RecursionError``) -- every other
    raise, including one with no span of its own, is attributed to the
    innermost node it unwound through.
    ``col`` is the 1-based source column of the raise site; ``None`` in that
    same case.
    ``shown`` is the text the exception's own ``Show`` instance gives, which the message
    reports in place of the type, fields and message. ``shown_fields`` replaces the fields
    that run a custom ``show``.
    ``notes`` are cleanup-failure notes attached to the raise (e.g. a companion
    state closer failing while this exception was already propagating).
    ``standard`` marks a standard-library exception, whose message words its fields.
    ``termination`` is a termination signal that arrived while the report was made.
    """

    type_name: str
    fields: dict[str, object]
    source: str | None = None
    line: int | None = None
    col: int | None = None
    notes: tuple[str, ...] = ()
    standard: bool = False
    shown: str | None = None
    shown_fields: Mapping[str, str] = field(default_factory=dict)
    termination: BaseException | None = None

    def end_if_terminated(self) -> None:
        """Raise ``termination``, if any; for a host that has delivered the report."""
        if self.termination is not None:
            raise self.termination

    @property
    def traced_message(self) -> str:
        """The message the trace records: the exception's own ``show``, if it has one."""
        return str(self.fields.get("message", "")) if self.shown is None else self.shown

    def to_message(self) -> str:
        """Render the ``AgL exception: Type[(fields)][: message][: at loc]`` report, then notes.

        Fields other than ``message`` are shown on one line unless the exception is
        standard and has a message. The location, when known, is rendered the same
        ``path:line:col`` way static diagnostics are (:func:`format_diagnostic_location`)
        when its source file is known, falling back to the bare ``at line N[, col C]``
        form otherwise; with no message it follows the type, unseparated.
        """
        message = self.fields.get("message")
        if not isinstance(message, str) or self.shown is not None:
            message = ""
        head = f"AgL exception: {self.type_name if self.shown is None else self.shown}"
        if self.shown is None and not (self.standard and message):
            excerpts = [
                f"{name} = {self._excerpt(name, value)}"
                for name, value in self.fields.items()
                if name != "message"
            ]
            if excerpts:
                head += f"({', '.join(excerpts)})"
        if message:
            head += f": {message}"
        if self.line is not None:
            if self.source is not None:
                location = format_diagnostic_location(
                    Diagnostic(
                        message="", line=self.line, column=self.col, source_label=self.source
                    )
                )
            elif self.col is not None:
                location = f"line {self.line}, col {self.col}"
            else:
                location = f"line {self.line}"
            head += f"{':' if message else ''} at {location}"
        return "\n".join([head, *self.notes])

    def _excerpt(self, name: str, value: object) -> str:
        """Render the field *name* on one bounded line."""
        shown = self.shown_fields.get(name)
        return _field_excerpt(value) if shown is None else bounded(shown)


def _field_excerpt(value: object) -> str:
    """Render one JSON-shaped exception field on one bounded line."""
    return quoted_excerpt(value) if isinstance(value, str) else json_excerpt(value)


@dataclass(slots=True)
class RunResult:
    """Result of a ``PipelineDriver.run`` call.

    ``ok``
        ``True`` iff there are no error-severity ``diagnostics`` **and** no
        uncaught AgL exception.  Reported ``warnings`` never affect ``ok``; a
        warning the policy denies is an error in ``diagnostics`` instead.
    ``diagnostics``
        Pre-execution FAILURES only: error-severity items from
        lex/parse/scope/typecheck/matchcompile/program-argument-validation.  Each entry has a
        ``.message`` (str) and an optional 1-based ``.line`` (``None``
        for a diagnostic no source declares).  Reported warnings are a
        SEPARATE channel (``warnings``); only a warning the policy denies appears
        here, as an error with its ``warning_name`` kept, after the errors of the
        failing pass.  On a successful run this list is empty.
    ``warnings``
        Advisory warning-severity diagnostics (e.g. an unused binding) that the
        warning policy reports, on every path that reaches the policy.  Allowed
        and ``@allow``-ed warnings are filtered out, denied ones move to
        ``diagnostics``, and the warnings of a module whose ``@allow`` regions are
        unknown (scope never resolved it) are withheld.  Same ``Diagnostic`` type
        as ``diagnostics`` but with ``.severity == "warning"``.  Reported to the
        user but never cause the run to fail (never affect ``ok``).
    ``error``
        The uncaught AgL exception, or ``None``.  Set only when the program
        *started* executing but ended with an unhandled exception (exit code 2
        per the CLI contract).  ``None`` for pre-execution failures and for
        successful runs.
    ``bindings``
        Entry-module public bindings after a successful run (name → Value); a
        scoped binding or agent appears under its full path spelling
        (``A::x``). An explicitly selected synthetic inline ``main`` also
        contributes its direct bindings; an explicit file entry does not.
        Empty for failed runs.
    """

    ok: bool
    diagnostics: list[Diagnostic]
    error: RunError | None
    warnings: list[Diagnostic] = field(default_factory=list)
    bindings: dict[str, Value] = field(default_factory=dict)


class PipelineDriver:
    """Host API for the AgL interpreter.

    Constructor parameters
    ----------------------
    default_strict_json : bool
        When ``True`` the JSON codec defaults to strict parsing (only a bare
        JSON value with surrounding whitespace is accepted).  The default
        ``False`` enables lenient JSON recovery.
    agent_dispatcher : callable or None
        The callable used to dispatch a typed ``Agent`` value for ``ask``.
    shell_exec_timeout : float or None
        Initial idle timeout (in seconds) for the ``std/config::timeout``
        binding used by omitted ``exec`` timeout arguments. ``None`` means no
        timeout; an explicit call argument takes precedence.
    default_call_depth_limit : int or None
        Maximum call depth for recursive functions.  Exceeding
        this limit raises a ``RecursionError`` in the AgL program.  ``None``
        applies the canonical default (``IrInterpreter.DEFAULT_MAX_CALL_DEPTH``).
        Resolved by the caller as ``--max-call-depth`` > ``[exec] max-call-depth``.
    extern_registry : ExternRegistry or None
        Optional shared Python FFI registry. Hosts that run several drivers
        across one program invocation pass the same registry to each so
        companion module imports and Python module globals are shared. Each
        run still creates an interpreter with its own companion runtime state.
    get_sandbox_context : callable or None
        Lazily builds the `SandboxContext` a sandboxed ``exec`` call needs
        (see `agnette.sandbox.prepare.lazy_sandbox_context`). Required, so a host
        with no sandbox capability passes ``None`` deliberately rather than
        forgetting it; ``None`` makes a sandboxed ``exec`` raise ``ExecError``.
    resolve_agent_spec : callable or None
        Applies host agent defaults to every decoded ``Agent`` spec before
        dispatch (see `agnette.agent.spec_defaults.configured_defaults_resolver`).
        Required, like ``get_sandbox_context``; ``None`` dispatches specs as
        decoded.
    resolve_agent_sandbox : callable or None
        The configured ``[agent]`` sandbox mode of a call omitting ``sandbox``, while
        ``std/config::sandbox`` holds its host seed (see
        `agnette.agl.runtime.engine_config.agent_sandbox_resolver`); ``None``: none.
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
        self._real_agents = real_agents
        self._default_strict_json = default_strict_json
        self._agent_dispatcher = agent_dispatcher
        self._session_host = session_host
        self._shell_exec_timeout = shell_exec_timeout
        self._get_sandbox_context = get_sandbox_context
        self._resolve_agent_spec = resolve_agent_spec
        self._resolve_agent_sandbox = resolve_agent_sandbox
        self._warning_policy = warning_policy if warning_policy is not None else WarningPolicy()
        self._default_call_depth_limit = (
            default_call_depth_limit
            if default_call_depth_limit is not None
            else IrInterpreter.DEFAULT_MAX_CALL_DEPTH
        )
        self._extern_registry = extern_registry
        # Cached assembled environment, so the REPL's per-entry ``host_environment()``
        # calls reuse one bundle.  Reconfiguring the execution services invalidates it.
        self._host_env_cache: HostEnvironment | None = None
        # Only preflight exposes lowered executables for later resumption. Keep
        # their source provenance here rather than in typeless IR.
        self._executable_provenance: dict[int, _ExecutableProvenance] = {}

    def configure_execution_services(
        self,
        *,
        default_strict_json: bool,
        agent_dispatcher: AgentFn | None,
        session_host: "SessionHost | None",
        shell_exec_timeout: float | None,
        get_sandbox_context: "Callable[[], SandboxContext] | None",
        resolve_agent_spec: "AgentSpecResolver | None",
        resolve_agent_sandbox: "AgentSandboxResolver | None" = None,
    ) -> None:
        """Replace this driver's execution-time services before ``run_prepared``.

        A host that derives strict-json/timeout/session settings from a
        value only known after :meth:`preflight_arguments` (a ``@config``
        engine value merged with its other tiers) constructs the real
        services once that value is known and calls this to wire them into
        the same driver instance :meth:`preflight_arguments` already ran
        on — the instance :meth:`run_prepared` must reuse to resume a
        preflighted executable (see :class:`ArgumentPreflight`). Safe any
        time before execution: of these, :meth:`discover_programs` reads none
        and :meth:`preflight_arguments` only ``get_sandbox_context``, so give it
        one at construction. Invalidates the cached host
        environment so the new dispatcher/session host take effect.
        ``get_sandbox_context`` is required (``None`` is a deliberate "no
        sandbox capability"), so a sandboxed ``exec`` raises ``ExecError``
        instead of crashing when a host forgets to wire one. Likewise
        ``resolve_agent_spec`` is required; ``None`` applies no agent defaults.
        """
        self._default_strict_json = default_strict_json
        self._agent_dispatcher = agent_dispatcher
        self._session_host = session_host
        self._shell_exec_timeout = shell_exec_timeout
        self._get_sandbox_context = get_sandbox_context
        self._resolve_agent_spec = resolve_agent_spec
        self._resolve_agent_sandbox = resolve_agent_sandbox
        self._host_env_cache = None

    def host_environment(self) -> HostEnvironment:
        """Assemble the shared host environment from this runtime's services.

        Returns the value dispatcher, sessions and extern registry. The bundle
        is assembled once and cached until the execution services are replaced.
        """
        if self._host_env_cache is not None:
            return self._host_env_cache
        from agnette.agl.runtime.externs import ExternRegistry

        if self._extern_registry is None:
            # Kept when services are reconfigured, so each companion is imported once.
            self._extern_registry = ExternRegistry()
        self._host_env_cache = HostEnvironment(
            agent_dispatcher=self._agent_dispatcher,
            session_host=self._session_host,
            extern_registry=self._extern_registry,
            get_sandbox_context=self._get_sandbox_context,
            resolve_agent_spec=self._resolve_agent_spec,
            resolve_agent_sandbox=self._resolve_agent_sandbox,
        )
        return self._host_env_cache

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

    def _execute_ir(
        self,
        executable: "ExecutableProgram",
        options: RunOptions,
        *,
        host_env: HostEnvironment,
        warnings: list[Diagnostic],
    ) -> RunResult:
        """Run a freshly lowered ``executable`` through the shared pipeline tail.

        Materializes output contracts, honours the ``check_only`` stop
        (no execution), then builds and runs the :class:`IrInterpreter`,
        mapping an uncaught ``AglRaise`` to a failing ``RunResult``. All
        return paths carry *warnings*.

        ``options.arguments`` is ``options.program_symbol``'s own bound
        value-parameter argument list, in declaration order. When the caller
        has already validated it against the same executable
        (:meth:`preflight_arguments`), a length or requiredness mismatch here
        is a caller contract violation, not a condition this method re-checks.
        ``None`` means no argument source was ever consulted: every parameter
        is derived to its own default, and a required parameter with none
        becomes the same pre-execution diagnostic
        :func:`~agnette.agl.runtime.arguments.complete_program_arguments` reports for
        an explicit miss — never an interpreter arity crash.
        """
        check_only = options.check_only
        program_symbol = options.program_symbol
        arguments = options.arguments

        if options.select_default_program and program_symbol is None:
            entry_programs = tuple(
                symbol
                for symbol, function_id in executable.program_functions.items()
                if executable.functions[function_id].module_id == executable.entry_module
            )
            if len(entry_programs) > 1:
                return RunResult(
                    ok=False,
                    diagnostics=[Diagnostic(message="multiple programs declared; select one")],
                    error=None,
                    warnings=list(warnings),
                    bindings={},
                )
            if len(entry_programs) == 1:
                program_symbol = entry_programs[0]

        # ----------------------------------------------------------------
        # Program entry arguments. ``None`` means the caller consulted no
        # argument source (:meth:`preflight_arguments` was never run for this
        # invocation): derive one from the selected program's own signature,
        # deferring every parameter to its own default. A parameter without
        # one is a pre-execution failure here, before any evaluation, rather
        # than an interpreter call short of arguments.
        # ----------------------------------------------------------------
        if program_symbol is not None and arguments is None:
            from agnette.agl.runtime.arguments import default_program_arguments

            arguments, missing_diagnostics = default_program_arguments(
                executable.program_signatures[program_symbol]
            )
            if missing_diagnostics:
                return RunResult(
                    ok=False,
                    diagnostics=list(missing_diagnostics),
                    error=None,
                    warnings=list(warnings),
                    bindings={},
                )
        elif arguments is None:
            arguments = ()

        # ----------------------------------------------------------------
        # Process environment intake: the same pre-execution failure channel
        # as the argument binding above. A name or value that is not valid
        # Unicode never reaches ``std/env::environ`` or an interpolation
        # hole; it is reported here, against the first offending variable.
        # ----------------------------------------------------------------
        from agnette.agl.runtime.arguments import diagnose_process_environment

        environment_diagnostic = diagnose_process_environment(options.process_environment)
        if environment_diagnostic is not None:
            return RunResult(
                ok=False,
                diagnostics=[environment_diagnostic],
                error=None,
                warnings=list(warnings),
                bindings={},
            )

        # ----------------------------------------------------------------
        # [check_only] stop: the full static pipeline, program-argument
        # validation, and lowering have all succeeded.  Stop
        # before executing any statement — no program output, no evaluation
        # side effects, no extern companion imports, and no trace is written.
        # ----------------------------------------------------------------
        if check_only:
            return RunResult(
                ok=True,
                diagnostics=[],
                error=None,
                warnings=list(warnings),
                bindings={},
            )

        # ----------------------------------------------------------------
        # Build and run the interpreter
        # ----------------------------------------------------------------
        from agnette.agl.runtime.trace import TraceStore

        # Create the trace store for this run.  When trace_file is None the
        # store is a no-op and no file is touched.
        trace = TraceStore(path=options.trace_file, sources=executable.sources)
        if options.trace_file is not None:
            from agnette.core.fs import mkdir

            try:
                mkdir(options.trace_file.parent)
            except OSError as exc:
                trace.disable(exc)
        if options.host_settings_policy is not None:
            from agnette.agl.runtime.host_settings import HostSettingsReconfigurer

            reconfigurer: HostSettingsReconfigurer | None = HostSettingsReconfigurer(
                trace=trace, policy=options.host_settings_policy
            )
        else:
            reconfigurer = None

        # ``builtin_host_settings`` supplies engine-key-only seeds;
        # ``builtin_var_seeds`` supplies module-qualified seeds for every
        # host-backed standard-library binding.
        interpreter_builtin_settings: dict[str | BuiltinVarKey, Value] = {}
        if options.builtin_host_settings is not None:
            interpreter_builtin_settings.update(options.builtin_host_settings)
        if options.builtin_var_seeds is not None:
            # The structured API wins for a ``std/config`` key supplied by
            # both routes: it is the more specific host declaration.
            for key, value in options.builtin_var_seeds.items():
                interpreter_builtin_settings[key] = value

        if trace.path is not None:
            from agnette.agl.ir.builtin_vars import builtin_var_key
            from agnette.agl.ir.program import ValueDescriptors
            from agnette.agl.ir.static_keys import host_param_label
            from agnette.agl.modules.ids import STD_CONFIG_ID
            from agnette.agl.runtime.serialize import value_to_trace_json_obj

            descriptors = ValueDescriptors.from_program(executable)
            signature = (
                executable.program_signatures.get(program_symbol, ())
                if program_symbol is not None
                else ()
            )
            traced_arguments = {
                param.name: value_to_trace_json_obj(value, descriptors, executable.builtin_nominals)
                for param, value in zip(signature, arguments)
                if not isinstance(value, UseDefault)
            }
            entry_function = (
                executable.program_functions.get(program_symbol)
                if program_symbol is not None
                else None
            )
            # The entry's own `@param` arguments are listed under `arguments`.
            own_arguments = {
                key
                for key, (function_id, _) in executable.function_param_bindings.items()
                if function_id == entry_function
            }
            seeded: list[tuple[HostParamKey, Value]] = [
                *(options.param_seeds or {}).items(),
                *(
                    (key, value)
                    for key, value in (options.function_param_seeds or {}).items()
                    if key not in own_arguments
                ),
            ]
            traced_parameters = {
                host_param_label(key): value_to_trace_json_obj(
                    value, descriptors, executable.builtin_nominals
                )
                for key, value in seeded
            }
            normalized_settings = {
                (builtin_var_key(STD_CONFIG_ID, (), key) if isinstance(key, str) else key): value
                for key, value in interpreter_builtin_settings.items()
            }
            traced_config = {
                host_param_label(key): value_to_trace_json_obj(
                    value, descriptors, executable.builtin_nominals
                )
                for key, value in normalized_settings.items()
            }
        else:
            traced_arguments = None
            traced_parameters = None
            traced_config = None

        trace.run_start(
            command=options.invoked_command,
            function=options.program_function,
            arguments=traced_arguments,
            parameters=traced_parameters,
            config=traced_config,
            span=options.program_span,
        )

        def evaluate() -> dict[str, Value]:
            interp = IrInterpreter(
                executable,
                agent_dispatcher=host_env.agent_dispatcher,
                session_host=host_env.session_host,
                get_sandbox_context=host_env.get_sandbox_context,
                resolve_agent_spec=host_env.resolve_agent_spec,
                resolve_agent_sandbox=host_env.resolve_agent_sandbox,
                strict_json=self._default_strict_json,
                echo_agent_output=options.echo_agent_output,
                shell_exec_timeout=self._shell_exec_timeout,
                trace=trace,
                max_call_depth=self._default_call_depth_limit,
                extern_registry=host_env.extern_registry,
                host_reconfigurer=reconfigurer,
                builtin_host_settings=interpreter_builtin_settings,
                param_seeds=options.param_seeds,
                function_param_seeds=options.function_param_seeds,
                process_environment=options.process_environment,
            )
            return interp.run(
                entry=None
                if program_symbol is None
                else executable.program_functions[program_symbol],
                arguments=arguments,
            )

        return self._evaluation_result(executable, evaluate, trace=trace, warnings=warnings)

    @staticmethod
    def _evaluation_result(
        executable: "ExecutableProgram",
        evaluate: "Callable[[], dict[str, Value]]",
        *,
        trace: "TraceStore",
        warnings: Iterable[Diagnostic],
    ) -> RunResult:
        """Run *evaluate*, which evaluates *executable* and returns its bindings.

        An exception that escapes it, or a host-configuration failure, is the
        failing result; *trace* records how the run ended. ``SystemExit`` propagates.
        """
        from agnette.agl.semantics.exceptions import AglRaise

        try:
            entry_bindings = evaluate()
        except AglRaise as exc:
            # Uncaught AgL exception (exit code 2 per the CLI contract).
            # ONLY the AgL exception carrier is caught here: an unexpected Python
            # exception is an interpreter bug and must propagate (crash loudly)
            # rather than masquerade as a user-facing pre-execution diagnostic.
            error = raised_to_run_error(exc, executable)
            # Record the uncaught exception in the trace.
            trace.exception(
                type_name=error.type_name,
                message=error.traced_message,
                span=exc.span,
            )
            trace.run_end(ok=False)
            return RunResult(
                ok=False,
                diagnostics=[],
                error=error,
                warnings=list(warnings),
                bindings={},
            )
        except SystemExit as exc:
            trace.run_end(ok=exc.code is None or exc.code == 0)
            raise
        except HostConfigurationError as exc:
            # An invalid startup host value, or an unseeded non-engine binding
            # read during evaluation, is a host-configuration failure (exit 1
            # per the CLI contract), not an uncaught AgL exception. Report it
            # as an ordinary language diagnostic rather than ``result.error``.
            trace.run_end(ok=False)
            return RunResult(
                ok=False,
                diagnostics=[host_failure_diagnostic(exc, executable.sources)],
                error=None,
                warnings=list(warnings),
                bindings={},
            )

        trace.run_end(ok=True)

        return RunResult(
            ok=True,
            diagnostics=[],
            error=None,
            warnings=list(warnings),
            bindings=entry_bindings,
        )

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
                    prepared,
                    checked,
                    executable,
                    use="naming a test case",
                    builtin_host_settings={},
                    process_environment=None,
                    module_ids=module_ids,
                ):

                    def show(index: int) -> str:
                        evidence, value, label, field = cases[index]
                        with self._open_host_interpreter(
                            prepared,
                            checked,
                            executable,
                            use="naming a test case",
                            builtin_host_settings={},
                            process_environment=None,
                            module_ids=module_ids,
                        ) as host:
                            return host.show(value, evidence, field, type_label=label)

                    yield [], show
            except _HostUnavailableError as unavailable:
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
            static.compiled,
            executable,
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
        from agnette.agl.standard_decoders import StandardEngineDecoders

        prepared = suite.prepared
        resolved = cast("ResolvedProgram", prepared.resolved)
        executable = cast("ExecutableProgram", suite.executable)
        self._cached_executable_program(executable, resolved)
        host_env = self.host_environment()
        # Writes nothing, but locates call sites.
        trace = TraceStore(path=None, sources=executable.sources)

        def failure(diagnostics: list[Diagnostic]) -> RunResult:
            return RunResult(
                ok=False, diagnostics=diagnostics, error=None, warnings=list(suite.warnings)
            )

        unwired = self._wire_externs_or_fail(
            checked=cast("MatchCompiledProgram", suite.compiled).checked,
            host_env=host_env,
            prepared=prepared,
            module_ids=set(executable.modules),
            descriptors=ValueDescriptors.from_program(executable),
            on_failure=failure,
        )
        if unwired is not None:
            return unwired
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
                StandardEngineDecoders(resolved.modules, prepared.roots),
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

    def _wire_externs_or_fail(
        self,
        *,
        checked: "CheckedProgram",
        host_env: HostEnvironment,
        prepared: PreparedProgram,
        module_ids: "set[ModuleId]",
        descriptors: "ValueDescriptors",
        on_failure: "Callable[[list[Diagnostic]], _ResultT]",
    ) -> "_ResultT | None":
        """Import and resolve every extern companion, or build a failure result.

        Returns ``None`` when wiring succeeds, otherwise ``on_failure`` applied
        to the collected import/resolution diagnostics, so the caller decides
        which result dataclass carries them.
        """
        extern_diagnostics = _wire_extern_registry(
            checked=checked,
            registry=host_env.extern_registry,
            companion_paths=prepared.companion_paths,
            roots=prepared.roots,
            module_ids=module_ids,
            descriptors=descriptors,
        )
        if extern_diagnostics:
            return on_failure(extern_diagnostics)
        return None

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

    def lower_selected(
        self,
        prepared: PreparedProgram,
        program: ProgramDeclInfo,
        *,
        compiled: "MatchCompiledProgram",
    ) -> "ExecutableProgram | None":
        """Lower *compiled* for host calls into *program*; ``None`` if it cannot be lowered."""
        return self._lower_and_record(prepared, program, compiled=compiled)[1]

    def complete_value(
        self,
        prepared: PreparedProgram,
        checked: "CheckedProgram",
        executable: "ExecutableProgram",
        key: "HostParamKey",
        prefix: str,
        *,
        process_environment: "Mapping[str, str]",
    ) -> list[str]:
        """Run the ``completions`` of *key*'s ``Complete`` for *prefix*, on *executable* in
        this process.

        It imports the companions of the modules those instances can reach through imports,
        so a host that must not run program code calls it in a process of its own. Raises if
        they cannot be wired or the completion fails.
        """
        from agnette.agl.lower.program import completion_instances

        complete = executable.host_evidence[key].complete
        assert complete is not None and prepared.resolved is not None
        adjacency = prepared.resolved.graph.adjacency
        reachable = reachable_from(completion_instances(checked, key), adjacency.__getitem__)
        with self._open_host_interpreter(
            prepared,
            checked,
            executable,
            use="completing a value",
            builtin_host_settings={},
            process_environment=process_environment,
            module_ids=set(reachable),
        ) as host:
            return host.complete(complete, prefix)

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
        ``check_only``, then binds and decodes the *positional* arguments and the
        values the tiers carry against the lowered program's signature for *program*. Hand
        the lowered executable and the bound arguments back to
        :meth:`run_prepared` (``executable=``, ``arguments=``) to execute it
        without lowering it a second time.

        Values are keyed by :data:`~agnette.agl.ir.static_keys.HostParamKey`, whatever
        their kind (module, function and engine-setting parameters; the program's own
        arguments), and ranked by tier, lowest first, by one rule
        (:func:`~agnette.agl.runtime.param_resolution.resolve_program_params`):
        *param_values_lower* (the declaration route, a package-owned program's
        manifest ``[config]`` values already folded in above it), then the
        program's own ``@config`` entries, then *param_values_inherited* (raw
        ``@inherit`` values), then *param_values*
        (supplied and program-route values), then *positional*. A value a higher tier
        overrides is never decoded. The ``@config`` values are already typed ``Value``s
        (evaluated by :meth:`_evaluate_program_config`) and need no decoding. The winners
        split on output: engine settings into :attr:`ArgumentPreflight.engine`, the
        program's own arguments into the bound arguments, and the rest into the
        module and function seeds; a ``@param`` argument of *program* is also a
        function seed, so its value reaches every other call that omits it. *supplied*
        names the keys the command line or environment supplied: a failure of a value
        among them (or a missing argument) is a usage diagnostic, any other failure is
        a configuration one. An invalid engine setting value has no source location; its
        diagnostic names what set it.

        An ``Option``/``Optional`` parameter's raw value arrives as the host projects it
        (:mod:`agnette.host_params.projection`): the value's own text or data boxed in
        :class:`~agnette.agl.runtime.arguments.OptionSome`, or a ``None``/``Default``
        envelope. Anything else is refused, unless a ``Parse`` of the whole optional reads it.

        A supplied text of a parameter whose type reaches a custom ``Parse`` is read by
        running that code, on a host-call interpreter (:mod:`agnette.agl.host_interpreter`)
        that sees the engine settings (*engine_seeds* of the decoded ones, by default the
        decoded ones alone) and *process_environment*.
        """
        from agnette.agl.runtime.param_resolution import RejectedReading, resolve_program_params
        from agnette.agl.standard_decoders import StandardEngineDecoders

        result, executable, checked = self._lower_and_record(prepared, program, compiled=compiled)
        if executable is None or not result.ok:
            return ArgumentPreflightFailure(result=result)

        assert prepared.resolved is not None
        engine_decoders = StandardEngineDecoders(prepared.resolved.modules, prepared.roots)
        get_interp = lazy_interpreter(executable)
        reading: "AbstractContextManager[HostReaders | None]" = nullcontext()
        if executable.host_evidence:
            from agnette.agl.host_interpreter import HostReading

            def open_reading(engine: EngineSettings) -> "AbstractContextManager[HostInterpreter]":
                return self._open_host_interpreter(
                    prepared,
                    cast("CheckedProgram", checked),
                    executable,
                    use="reading a parameter",
                    builtin_host_settings=(
                        engine.values if engine_seeds is None else engine_seeds(engine)
                    ),
                    process_environment=process_environment,
                )

            reading = HostReading(executable.host_evidence, open_reading)
        try:
            config = self._evaluate_program_config(executable, program, get_interp)
            with reading as readers:
                resolution = resolve_program_params(
                    executable,
                    program,
                    positional=positional,
                    lower=param_values_lower or {},
                    config=config,
                    inherited=param_values_inherited or {},
                    upper=param_values or {},
                    supplied=supplied,
                    default_resolver=resolver_over_interpreter(get_interp),
                    engine_decoders=engine_decoders,
                    readers=readers,
                )
                if resolution.diagnostics:
                    raise RejectedReading
        except _HostUnavailableError as exc:
            return ArgumentPreflightFailure(
                result=replace(result, ok=False, diagnostics=list(exc.diagnostics))
            )
        except HostConfigurationError as exc:
            return ArgumentPreflightFailure(
                result=RunResult(
                    ok=False,
                    diagnostics=[host_failure_diagnostic(exc, executable.sources)],
                    error=None,
                    warnings=result.warnings,
                )
            )
        except RejectedReading:
            return ArgumentPreflightFailure(
                result=RunResult(
                    ok=False,
                    diagnostics=list(resolution.diagnostics),
                    error=None,
                    warnings=result.warnings,
                ),
                usage_diagnostics=resolution.usage_diagnostics,
            )
        return ArgumentPreflight(
            result=result,
            executable=executable,
            arguments=resolution.arguments,
            param_seeds=resolution.param_seeds,
            function_param_seeds=resolution.function_param_seeds,
            engine=resolution.engine,
            engine_decoders=engine_decoders,
        )

    @contextmanager
    def _open_host_interpreter(
        self,
        prepared: PreparedProgram,
        checked: "CheckedProgram",
        executable: "ExecutableProgram",
        *,
        use: str,
        builtin_host_settings: "Mapping[str, Value]",
        process_environment: "Mapping[str, str] | None",
        module_ids: "set[ModuleId] | None" = None,
    ) -> "Iterator[HostInterpreter]":
        """Wire *executable*'s companions, or those of *module_ids* alone, and open a
        host-call interpreter over it.

        Raises ``_HostUnavailableError`` if the program could not be run.
        """
        from agnette.agl.host_interpreter import host_interpreter
        from agnette.agl.ir.program import ValueDescriptors
        from agnette.agl.runtime.arguments import diagnose_process_environment

        host_env = self.host_environment()
        unwired = self._wire_externs_or_fail(
            checked=checked,
            host_env=host_env,
            prepared=prepared,
            module_ids=set(executable.modules) if module_ids is None else module_ids,
            descriptors=ValueDescriptors.from_program(executable),
            on_failure=_HostUnavailableError,
        )
        if unwired is not None:
            raise unwired
        environment_diagnostic = diagnose_process_environment(process_environment)
        if environment_diagnostic is not None:
            raise _HostUnavailableError([environment_diagnostic])
        with host_interpreter(
            executable,
            use=use,
            extern_registry=host_env.extern_registry,
            get_sandbox_context=host_env.get_sandbox_context,
            builtin_host_settings=builtin_host_settings,
            process_environment=process_environment,
            max_call_depth=self._default_call_depth_limit,
        ) as interpreter:
            yield interpreter

    @staticmethod
    def _evaluate_program_config(
        executable: "ExecutableProgram",
        program: ProgramDeclInfo,
        get_interp: "Callable[[], IrInterpreter]",
    ) -> "Mapping[HostParamKey, Value]":
        """Evaluate *program*'s own ``@config`` entries, if it carries any.

        *get_interp* lazily builds (or returns the already-built) throwaway
        interpreter that evaluates each checked constant value expression
        without running the normal module initializer walk. Empty when
        *program* declares no ``@config``, so an unconfigured program never
        pays this construction cost; *get_interp* is shared with the field-
        default resolver built alongside it in :meth:`preflight_arguments`, so
        at most one throwaway interpreter is ever built per preflight.
        """
        program_symbol = executable.program_symbols[program.node_id]
        entries = executable.program_configs.get(program_symbol, ())
        if not entries:
            return {}
        interp = get_interp()
        return {key: _evaluate_host_constant(interp, value) for key, value in entries}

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
            executable = _select_program_inventory(executable, resolved.graph, selected_program)

        if not options.check_only:
            # Extern (Python FFI) companions: import and resolve every declared
            # extern up front — fail-fast, before evaluation,
            # and after every static pass (so a static error elsewhere is reported
            # instead, with no companion import side effect). The check-only stop
            # happens before this host-side import step to preserve its
            # no-side-effects contract.
            from agnette.agl.ir.program import ValueDescriptors

            run_failure = self._wire_externs_or_fail(
                checked=checked,
                host_env=host_env,
                prepared=prepared,
                module_ids=set(executable.modules),
                descriptors=ValueDescriptors.from_program(executable),
                on_failure=lambda extern_diagnostics: RunResult(
                    ok=False,
                    diagnostics=extern_diagnostics,
                    error=None,
                    warnings=warnings,
                ),
            )
            if run_failure is not None:
                return run_failure, None, None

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
    def default_call_depth_limit(self) -> int:
        return self._default_call_depth_limit

    @property
    def warning_policy(self) -> WarningPolicy:
        return self._warning_policy

    def reset_extern_registry(self) -> None:
        """Replace the cached extern registry with a fresh, empty one.

        Called by ``ReplSession.reset()`` so a session's extern state is
        discarded like every other session-scoped binding: after a reset, a
        library module's companion resolves and imports again as though the
        session were new. The rest of the assembled host environment is left
        untouched — only the extern registry is replaced. It is a no-op before
        the environment has ever been assembled.
        """
        if self._host_env_cache is not None:
            from dataclasses import replace

            from agnette.agl.runtime.externs import ExternRegistry

            self._extern_registry = ExternRegistry()
            self._host_env_cache = replace(
                self._host_env_cache, extern_registry=self._extern_registry
            )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _HostUnavailableError(Exception):
    """The program cannot run code for the host; ``diagnostics`` say why."""

    def __init__(self, diagnostics: list[Diagnostic]) -> None:
        super().__init__(diagnostics)
        self.diagnostics = diagnostics


def _evaluate_host_constant(interp: "IrInterpreter", expr: "IrExpr") -> "Value":
    """Evaluate the constant *expr* for the host, before anything runs.

    Raises :class:`HostConfigurationError`, located at *expr*, if evaluating it raises.
    """
    from agnette.agl.semantics.exceptions import AglRaise

    try:
        return interp.evaluate_constant(expr)
    except AglRaise as exc:
        failure = HostConfigurationError(str(exc))
        failure.span = expr.location
        raise failure from exc


def _case_values(test: "IrTest", get_interp: "Callable[[], IrInterpreter]") -> "list[Value] | None":
    """Evaluate the cases of *test*, or return ``None`` without ``@cases``.

    Raises :class:`HostConfigurationError` if they cannot be evaluated.
    """
    if test.cases is None:
        return None
    return cast("ArrayValue", _evaluate_host_constant(get_interp(), test.cases)).elements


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


def _select_program_inventory(
    executable: "ExecutableProgram",
    graph: "ModuleGraph",
    program: ProgramDeclInfo,
) -> "ExecutableProgram":
    """Restrict an executable to *program*'s runtime-reachable modules and reachable params.

    ``program_configs`` is left whole: it is already keyed by each program
    def's own linked symbol, so ``_evaluate_program_config`` selects the
    right entry (or none) by symbol without narrowing the table, and a
    forced re-lower of an already-selected executable would otherwise make
    a sibling program def's entry look newly narrowed away rather than
    simply absent.
    """
    runtime_reachable = frozenset(reachable_nodes(program.module, graph.adjacency.__getitem__))
    params = program.reachable.params
    function_bindings = {
        key: slot
        for key, slot in executable.function_param_bindings.items()
        if key.declaration_key in program.reachable.functions
    }
    keys = params | function_bindings.keys()
    return replace(
        executable,
        entry_module=program.module,
        modules={
            mid: module for mid, module in executable.modules.items() if mid in runtime_reachable
        },
        param_bindings={
            key: symbol for key, symbol in executable.param_bindings.items() if key in params
        },
        function_param_bindings=function_bindings,
        param_decoders={
            key: decoder for key, decoder in executable.param_decoders.items() if key in keys
        },
        param_spans={key: span for key, span in executable.param_spans.items() if key in keys},
    )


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


def _extern_declaration_sort_key(
    declaration: "tuple[ModuleId, FuncDef, str]",
) -> "tuple[tuple[str, ...], str]":
    """Sort key for deterministic ``(module_id, name)`` diagnostic ordering."""
    return (declaration[0].segments, declaration[2])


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
    declarations.sort(key=_extern_declaration_sort_key)
    return declarations


def _wire_extern_registry(
    *,
    checked: "CheckedProgram",
    registry: "ExternRegistry",
    companion_paths: "Mapping[ModuleId, Path | None]",
    roots: "RootSet",
    descriptors: "ValueDescriptors",
    module_ids: "set[ModuleId] | None" = None,
) -> list[Diagnostic]:
    """Import every companion and resolve every declared extern, up front.

    Returns diagnostics, collected before any evaluation: one per mounted
    package in *roots* and requirement table (``[python]``, and
    ``[test.python]`` for companions of its test modules) that does not hold
    when such a companion is about to be imported (it is then not imported; one
    already imported at its current version stays usable), and one per companion
    that fails to import or resolve. Returns ``[]`` immediately when the program
    declares no extern. Mutates *registry* in place, so a ``PipelineDriver``
    that reuses the same ``HostEnvironment`` across multiple runs (e.g. the
    REPL) imports each companion only once.
    """
    from agnette.agl.runtime.externs import ExternImportError, ExternResolutionError

    # A companion path is recorded (non-``None``) exactly for extern-declaring
    # modules, so this cheap check short-circuits the common no-extern program
    # before the full declared-function walk in ``_extern_declarations``.
    included_modules = set(companion_paths) if module_ids is None else module_ids
    if not any(companion_paths.get(mid) is not None for mid in included_modules):
        return []
    declarations = _extern_declarations(checked, module_ids)
    registry.set_nominals(
        dict(descriptors.nominals),
        functions=descriptors.functions,
        exception_field_encodes=descriptors.exception_field_encodes,
    )

    diagnostics: list[Diagnostic] = []
    loaded_modules: set["ModuleId"] = set()
    failed_modules: set["ModuleId"] = set()
    # Verdicts live for this wiring only and are never cached in the artifact cache:
    # installed distributions can change between runs.
    requirement_verdicts: dict[tuple[Path, bool], bool] = {}
    overlays: dict[Path, Path | None] = {}
    for mid, funcdef, name in declarations:
        generation = checked.modules[mid].resolved.program.node_id
        if mid in failed_modules:
            # This module's companion already failed to import; every extern
            # it declares was already reported by that one diagnostic.
            continue
        if mid not in loaded_modules:
            # The loader records a companion path for every extern-declaring module.
            companion_path = cast("Path", companion_paths[mid])
            owned = roots.owned_tree(companion_path)
            overlay = None if owned is None else _package_overlay(owned[1], overlays)
            if (
                owned is not None
                and not registry.holds_current(companion_path)
                and not _companion_requirements_hold(
                    owned, overlay, requirement_verdicts, diagnostics
                )
            ):
                failed_modules.add(mid)
                continue
            _expose_overlay(overlay)
            try:
                registry.load_companion(mid, companion_path, generation)
            except ExternImportError as exc:
                diagnostics.append(exc.to_diagnostic())
                failed_modules.add(mid)
                continue
            loaded_modules.add(mid)
        try:
            registry.resolve(mid, name, generation)
        except ExternResolutionError as exc:
            diagnostics.append(exc.to_diagnostic())
    return diagnostics


def _package_overlay(package: "PackageInfo", overlays: dict[Path, "Path | None"]) -> "Path | None":
    """Return *package*'s overlay generation, looked up once per root into *overlays*."""
    if package.root not in overlays:
        from agnette.packages.python_deps import overlay_for

        overlays[package.root] = overlay_for(package)
    return overlays[package.root]


def _expose_overlay(overlay: "Path | None") -> None:
    """Put *overlay*, if any, ahead of AgM's libraries unless it is stale."""
    from agnette.packages.python_deps import overlay_is_stale, prepend_overlay_to_path

    if overlay is not None and not overlay_is_stale(overlay):
        prepend_overlay_to_path(overlay)


def _companion_requirements_hold(
    owned: "OwnedTree",
    overlay: "Path | None",
    verdicts: dict[tuple[Path, bool], bool],
    diagnostics: list[Diagnostic],
) -> bool:
    """Whether the Python requirements of a companion in the package tree *owned* hold.

    Those are the package's requirements and, in its test tree, its test requirements,
    under *overlay*. Each table is evaluated once, its verdict recorded in *verdicts*,
    appending one diagnostic to *diagnostics* when some requirement does not hold.
    """
    from agnette.packages.python_deps import module_python_requirements, python_requirement_failure

    tree, package = owned
    held = True
    for test, specs in module_python_requirements(package, test_module=tree.tests):
        key = (package.root, test)
        if key not in verdicts:
            failure = python_requirement_failure(package, specs, test=test, overlay=overlay)
            verdicts[key] = failure is None
            if failure is not None:
                diagnostics.append(Diagnostic(message=failure))
        held = held and verdicts[key]
    return held


def host_failure_diagnostic(
    exc: HostConfigurationError, sources: "Mapping[SourceId, SourceFile]"
) -> Diagnostic:
    """Report *exc* where it was raised, or without a location when it has none."""
    location = exc.span
    if location is None:
        return Diagnostic(message=str(exc))
    return Diagnostic(
        message=str(exc),
        line=location.start_line,
        column=location.start_col,
        source_label=_location_source_name(location, sources),
    )


def _location_source_name(
    location: "Location", sources: "Mapping[SourceId, SourceFile] | None"
) -> str | None:
    """The display name of *location*'s source, or ``None`` when *sources* lacks it."""
    source = sources.get(location.source_id) if sources is not None else None
    return source.display_name if source is not None else None


def raised_to_run_error(exc: "AglRaise", executable: "ExecutableProgram") -> RunError:
    """Convert a raised exception using its executable's reporting metadata."""
    return exception_value_to_run_error(
        exc.exc,
        nominals=executable.nominals,
        span=exc.span,
        sources=executable.sources,
        exception_field_encodes=executable.exception_field_encodes,
        notes=notes_of(exc),
        shown=exc.shown,
        encoded=exc.report_fields,
    )


def exception_value_to_run_error(
    exc: "ExceptionValue",
    *,
    nominals: "Mapping[NominalId, NominalDescriptor]",
    span: "Location | None" = None,
    sources: "Mapping[SourceId, SourceFile] | None" = None,
    exception_field_encodes: "Mapping[NominalId, tuple[ExceptionFieldEncode, ...]]",
    notes: tuple[str, ...] = (),
    shown: ShownException = NOTHING_SHOWN,
    encoded: "dict[str, object] | None" = None,
) -> RunError:
    """Convert an ``ExceptionValue`` to a ``RunError`` for ``RunResult``.

    Fields are encoded by ``runtime.serialize.report_exception_fields`` from
    *exception_field_encodes*, selected by *exc*'s own nominal like ``e as
    json``. Unlike the cast, a field with no JSON representation or a cyclic
    one degrades to a marker rather than raising, since this reports an error
    already in flight and must never mask it.

    ``nominals`` resolves *exc*'s display spelling for ``RunError.type_name``
    from the running program's own descriptor table.

    *span* is the optional raise-site ``Location`` threaded from ``AglRaise``;
    when present, ``RunError.line`` and ``RunError.col`` are populated from it
    so the CLI can include the source location in its exit-2 error output.

    *sources* resolves the span's ``source_id`` to its display name for
    ``RunError.source``. ``None``, or a span with no matching entry, leaves
    ``RunError.source`` unset -- reporting falls back to the bare line/column
    form.

    *notes* carries the caught ``AglRaise``'s ``__notes__`` (e.g. a companion
    state closer that failed while this exception was already propagating)
    straight onto ``RunError.notes``. *shown* is what the evaluator rendered by custom
    ``Show`` instances, and *encoded* the fields it encoded, if it did.
    """
    from agnette.agl.runtime.serialize import report_exception_fields

    fields = encoded
    if fields is None:
        fields = report_exception_fields(exc, exception_field_encodes, nominals)
    line: int | None = None
    col: int | None = None
    source: str | None = None
    if span is not None:
        line = span.start_line
        col = span.start_col
        source = _location_source_name(span, sources)
    descriptor = nominals[exc.nominal]
    return RunError(
        type_name=descriptor.display_name,
        fields=fields,
        source=source,
        line=line,
        col=col,
        notes=notes,
        standard=descriptor.module_id.owns_standard_builtins,
        shown=shown.text,
        shown_fields={
            encode.json_name: shown.fields[encode.field_name]
            for encode in exception_field_encodes[exc.nominal]
            if encode.field_name in shown.fields
        },
        termination=shown.termination,
    )
