"""Runs a program that is already compiled.

:class:`ProgramHost` reads a linked program's host parameters, wires its Python companions
and evaluates it. It takes the compiler's output as data
(:class:`~agnette.agl.compiled_entry.LinkedProgram`) and imports no compiler pass;
:class:`~agnette.agl.pipeline.PipelineDriver` adds those on top of it.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from agnette.agl.compiled_entry import Companion, LinkedProgram
from agnette.agl.diagnostics import Diagnostic, format_diagnostic_location
from agnette.agl.eval.ir_interpreter import (
    HostConfigurationError,
    IrInterpreter,
    lazy_interpreter,
    resolver_over_interpreter,
)
from agnette.agl.ir.nodes import UseDefault
from agnette.agl.runtime.agents import AgentFn
from agnette.agl.runtime.convert import json_excerpt
from agnette.agl.runtime.engine_config import EngineSettings
from agnette.agl.runtime.types import HostEnvironment, ProgramDeclInfo
from agnette.agl.semantics.exceptions import NOTHING_SHOWN, ShownException
from agnette.core.cleanup import notes_of
from agnette.util.text import bounded, quoted_excerpt

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from pathlib import Path

    from agnette.agent.spec_defaults import AgentSpecResolver
    from agnette.agl.host_interpreter import HostInterpreter
    from agnette.agl.ir.builtin_vars import BuiltinVarKey
    from agnette.agl.ir.contracts import ExceptionFieldEncode, ParamDecoder
    from agnette.agl.ir.ids import Location, NominalId, SourceId, SymbolId
    from agnette.agl.ir.nodes import IrExpr
    from agnette.agl.ir.program import (
        ExecutableProgram,
        NominalDescriptor,
        SourceFile,
        ValueDescriptors,
    )
    from agnette.agl.ir.static_keys import FunctionParamKey, HostParamKey, StaticBindingKey
    from agnette.agl.modules.ids import ModuleId
    from agnette.agl.modules.roots import RootSet
    from agnette.agl.runtime.engine_config import AgentSandboxResolver
    from agnette.agl.runtime.externs import ExternRegistry
    from agnette.agl.runtime.host_settings import HostSettingsPolicy
    from agnette.agl.runtime.param_resolution import HostReaders
    from agnette.agl.runtime.sessions import SessionHost
    from agnette.agl.runtime.trace import TraceStore
    from agnette.agl.semantics.exceptions import AglRaise
    from agnette.agl.semantics.values import ExceptionValue, Value
    from agnette.agl.syntax.spans import SourceSpan
    from agnette.core.origin import HostValue
    from agnette.packages.model import OwnedTree, PackageInfo
    from agnette.sandbox.prepare import SandboxContext


@dataclass(frozen=True, slots=True)
class ArgumentPreflight:
    """Successful result of :meth:`ProgramHost.preflight_linked`.

    ``result``
        A successful result carrying the warnings of the compilation.
    ``executable``
        The lowered program *arguments* were checked against.
    ``arguments``
        The bound, decoded arguments, ready for
        :attr:`RunOptions.arguments` — one entry per declared parameter, in declaration
        order.
    ``param_seeds``
        The decoded module-parameter values, ready for :class:`RunOptions`.
        Already folds in any ``@config`` entry targeting a ``@param``
        binding, at its rank between the declaration-route and ``@inherit``
        tiers (:meth:`ProgramHost.preflight_linked`).
    ``function_param_seeds``
        The decoded ``@param`` ``def``-parameter values, ready for :class:`RunOptions`:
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
    """Failed result of :meth:`ProgramHost.preflight_linked`; ``result`` holds the diagnostics.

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
    """The execution knobs of one run of a linked program.

    :meth:`~agnette.agl.pipeline.PipelineDriver.run_prepared` names and documents them.
    They carry only what reaches execution: what the static passes consume stops there, and
    ``host_env``/``warnings`` are not the caller's to set.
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


class ProgramHost:
    """Services a host runs compiled programs with.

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
    ) -> None:
        self._default_strict_json = default_strict_json
        self._agent_dispatcher = agent_dispatcher
        self._session_host = session_host
        self._shell_exec_timeout = shell_exec_timeout
        self._get_sandbox_context = get_sandbox_context
        self._resolve_agent_spec = resolve_agent_spec
        self._resolve_agent_sandbox = resolve_agent_sandbox
        self._default_call_depth_limit = (
            default_call_depth_limit
            if default_call_depth_limit is not None
            else IrInterpreter.DEFAULT_MAX_CALL_DEPTH
        )
        self._extern_registry = extern_registry
        # Cached assembled environment, so the REPL's per-entry ``host_environment()``
        # calls reuse one bundle.  Reconfiguring the execution services invalidates it.
        self._host_env_cache: HostEnvironment | None = None

    def preflight_linked(
        self,
        linked: LinkedProgram,
        program: ProgramDeclInfo,
        *,
        positional: "tuple[HostValue, ...]" = (),
        param_values: "Mapping[HostParamKey, HostValue] | None" = None,
        param_values_lower: "Mapping[HostParamKey, HostValue] | None" = None,
        param_values_inherited: "Mapping[HostParamKey, HostValue] | None" = None,
        supplied: "frozenset[HostParamKey]" = frozenset(),
        engine_seeds: "Callable[[EngineSettings], Mapping[str, Value]] | None" = None,
        process_environment: "Mapping[str, str] | None" = None,
        warnings: "Iterable[Diagnostic]" = (),
    ) -> "ArgumentPreflight | ArgumentPreflightFailure":
        """Validate program arguments and host parameter values before execution.

        Binds and decodes the *positional* arguments and the values the tiers carry
        against the signature of *program*, for which *linked* was selected
        (:meth:`LinkedProgram.select`). Hand the bound arguments to :meth:`run_linked`.
        Every result carries *warnings*.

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

        result = RunResult(ok=True, diagnostics=[], error=None, warnings=list(warnings))
        executable = linked.executable
        get_interp = lazy_interpreter(executable)
        reading: "AbstractContextManager[HostReaders | None]" = nullcontext()
        if executable.host_evidence:
            from agnette.agl.host_interpreter import HostReading

            def open_reading(engine: EngineSettings) -> "AbstractContextManager[HostInterpreter]":
                return self._open_host_interpreter(
                    linked,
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
                    engine_decoders=linked.engine_decoders,
                    readers=readers,
                )
                if resolution.diagnostics:
                    raise RejectedReading
        except HostUnavailableError as exc:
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
            engine_decoders=linked.engine_decoders,
        )

    def run_linked(
        self,
        linked: LinkedProgram,
        options: "RunOptions",
        *,
        warnings: Iterable[Diagnostic] = (),
    ) -> RunResult:
        """Load the companions *linked* needs, then evaluate it as *options* say.

        A companion that cannot be loaded fails the run before anything is evaluated. The
        result carries *warnings*.
        """
        from agnette.agl.ir.program import ValueDescriptors

        host_env = self.host_environment()
        warnings = list(warnings)
        unwired = wire_companions(
            linked.companions,
            registry=host_env.extern_registry,
            roots=linked.roots,
            descriptors=ValueDescriptors.from_program(linked.executable),
            module_ids=linked.executable.modules.keys(),
        )
        if unwired:
            return RunResult(ok=False, diagnostics=unwired, error=None, warnings=warnings)
        return self._execute_ir(linked.executable, options, host_env=host_env, warnings=warnings)

    def complete_value(
        self,
        linked: LinkedProgram,
        key: "HostParamKey",
        prefix: str,
        *,
        process_environment: "Mapping[str, str]",
    ) -> list[str]:
        """Run the ``completions`` of *key*'s ``Complete`` for *prefix*, on *linked* in
        this process.

        It imports the companions of the modules those instances can reach through imports,
        so a host that must not run program code calls it in a process of its own. Raises if
        they cannot be wired or the completion fails.
        """
        complete = linked.executable.host_evidence[key].complete
        assert complete is not None
        with self._open_host_interpreter(
            linked,
            use="completing a value",
            builtin_host_settings={},
            process_environment=process_environment,
            module_ids=linked.completion_modules[key],
        ) as host:
            return host.complete(complete, prefix)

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
        """Replace the execution-time services before running a program.

        A host that derives strict-json/timeout/session settings from a
        value only known after preflight (a ``@config`` engine value merged with
        its other tiers) constructs the real services once that value is known
        and calls this to wire them in. Safe any time before execution: of these,
        preflight reads only ``get_sandbox_context``, so give it one at
        construction. Invalidates the cached host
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
        (:meth:`preflight_linked`), a length or requiredness mismatch here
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
        # argument source (:meth:`preflight_linked` was never run for this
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

    @contextmanager
    def _open_host_interpreter(
        self,
        linked: LinkedProgram,
        *,
        use: str,
        builtin_host_settings: "Mapping[str, Value]",
        process_environment: "Mapping[str, str] | None",
        module_ids: "Collection[ModuleId] | None" = None,
    ) -> "Iterator[HostInterpreter]":
        """Wire *linked*'s companions, or those of *module_ids* alone, and open a
        host-call interpreter over it.

        Raises ``HostUnavailableError`` if the program could not be run.
        """
        from agnette.agl.host_interpreter import host_interpreter
        from agnette.agl.ir.program import ValueDescriptors
        from agnette.agl.runtime.arguments import diagnose_process_environment

        executable = linked.executable
        host_env = self.host_environment()
        unwired = wire_companions(
            linked.companions,
            registry=host_env.extern_registry,
            roots=linked.roots,
            descriptors=ValueDescriptors.from_program(executable),
            module_ids=executable.modules.keys() if module_ids is None else module_ids,
        )
        if unwired:
            raise HostUnavailableError(unwired)
        environment_diagnostic = diagnose_process_environment(process_environment)
        if environment_diagnostic is not None:
            raise HostUnavailableError([environment_diagnostic])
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
        default resolver built alongside it in :meth:`preflight_linked`, so
        at most one throwaway interpreter is ever built per preflight.
        """
        program_symbol = executable.program_symbols[program.node_id]
        entries = executable.program_configs.get(program_symbol, ())
        if not entries:
            return {}
        interp = get_interp()
        return {key: evaluate_host_constant(interp, value) for key, value in entries}

    @property
    def default_call_depth_limit(self) -> int:
        return self._default_call_depth_limit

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


class HostUnavailableError(Exception):
    """The program cannot run code for the host; ``diagnostics`` say why."""

    def __init__(self, diagnostics: list[Diagnostic]) -> None:
        super().__init__(diagnostics)
        self.diagnostics = diagnostics


def evaluate_host_constant(interp: "IrInterpreter", expr: "IrExpr") -> "Value":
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


def wire_companions(
    companions: Iterable[Companion],
    *,
    registry: "ExternRegistry",
    roots: "RootSet",
    descriptors: "ValueDescriptors",
    module_ids: "Collection[ModuleId] | None" = None,
) -> list[Diagnostic]:
    """Import *companions*, or those of *module_ids* alone, and resolve their externs, up front.

    Returns diagnostics, collected before any evaluation: one per mounted
    package in *roots* and requirement table (``[python]``, and
    ``[test.python]`` for companions of its test modules) that does not hold
    when such a companion is about to be imported (it is then not imported; one
    already imported at its current version stays usable), and one per companion
    that fails to import or resolve. Returns ``[]`` immediately when there is no
    companion. Mutates *registry* in place, so a ``ProgramHost``
    that reuses the same ``HostEnvironment`` across multiple runs (e.g. the
    REPL) imports each companion only once.
    """
    from agnette.agl.runtime.externs import ExternImportError, ExternResolutionError

    companions = [
        companion
        for companion in companions
        if module_ids is None or companion.module_id in module_ids
    ]
    if not companions:
        return []
    registry.set_nominals(
        dict(descriptors.nominals),
        functions=descriptors.functions,
        exception_field_encodes=descriptors.exception_field_encodes,
    )

    diagnostics: list[Diagnostic] = []
    # Verdicts live for this wiring only and are never cached in the artifact cache:
    # installed distributions can change between runs.
    requirement_verdicts: dict[tuple[Path, bool], bool] = {}
    overlays: dict[Path, Path | None] = {}
    for companion in companions:
        mid, path, generation = companion.module_id, companion.path, companion.generation
        owned = roots.owned_tree(path)
        overlay = None if owned is None else _package_overlay(owned[1], overlays)
        if (
            owned is not None
            and not registry.holds_current(path)
            and not _companion_requirements_hold(owned, overlay, requirement_verdicts, diagnostics)
        ):
            continue
        _expose_overlay(overlay)
        try:
            registry.load_companion(mid, path, generation)
        except ExternImportError as exc:
            diagnostics.append(exc.to_diagnostic())
            continue
        for name in companion.externs:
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
