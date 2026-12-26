"""Host-effect handler collaborator for the AgL IR evaluator.

``EffectHandlers`` implements agent dispatch (``ask``, ``ask-request``) and
shell execution (``exec``, with output parsing/retry, and ``shell``).  It is driven by
``IrInterpreter`` via the narrow ``EffectCtx`` Protocol and must NOT import
``ir_interpreter`` (no cycle).
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, ContextManager, Literal, NoReturn, Protocol, assert_never, cast

from agnette.agent.spec import AgentSpec, PermissionMode, SessionTransport
from agnette.agent.transport import AgentOutputCallback, AgentOutputType, transport_failure_text
from agnette.agent.values import agent_spec_shape
from agnette.agl.ir.builtin_nominals import (
    NO_BUILTIN_DECLARATIONS,
    resolve_standard_member_name,
    standard_member_name,
)
from agnette.agl.ir.contracts import (
    ContractRequest,
    JsonContractRequest,
    TextContractRequest,
    TypeDescriptor,
    UnitContractRequest,
)
from agnette.agl.ir.ids import Location
from agnette.agl.ir.nodes import (
    IrAsk,
    IrAskRequest,
    IrExec,
    IrExpr,
    IrSessionAsk,
    IrSessionDefault,
    IrSessionOp,
    IrSessionOpen,
    IrSessionOpKind,
    IrShell,
)
from agnette.agl.ir.program import ExecutableProgram, ExternFunctionBody, ValueDescriptors
from agnette.agl.ir.type_terms import UnknownTerm, substitute_params
from agnette.agl.modules.ids import ModuleId
from agnette.agl.runtime.agents import (
    agent_member_name,
    decode_agent_value,
    run_agent_chat,
)
from agnette.agl.runtime.agents import agent_value as encode_agent_value
from agnette.agl.runtime.codec import OutputSource, ParseResult, violations_summary
from agnette.agl.runtime.effect_policy import EffectKind, EffectPolicy
from agnette.agl.runtime.engine_config import restamp_engine_setting, timeout_seconds
from agnette.agl.runtime.externs import (
    ActiveCall,
    ExternRegistry,
    active_call_location,
    companion_exception,
)
from agnette.agl.runtime.host_session import HostSession
from agnette.agl.runtime.option import none_value, option_text, optional_value, some_value
from agnette.agl.runtime.render import render_value
from agnette.agl.runtime.request import (
    AgentCallHostError,
    AgentCancelled,
    AgentRequest,
    AgentResponse,
    compose_agent_prompt,
    compose_initial_agent_prompt,
    compose_session_corrective_follow_up,
)
from agnette.agl.runtime.request import (
    ValidationError as ReqValidationError,
)
from agnette.agl.runtime.return_check import ExpectedReturn
from agnette.agl.runtime.sandbox_values import (
    AgentSandboxMode,
    agent_sandbox_value,
    decode_agent_sandbox,
    decode_exec_sandbox,
    permission_mode_and_limits,
    sandbox_mode_from_permission,
)
from agnette.agl.runtime.serialize import value_to_trace_json_obj
from agnette.agl.runtime.sessions import (
    AgentChatHost,
    NativeOutputSessionHost,
    SessionAgentError,
    SessionAskError,
    SessionHostError,
    SessionRequestHost,
    default_session_transport,
    performing_effect,
    session_error_value,
    with_ephemeral_session,
)
from agnette.agl.runtime.trace import TraceStore
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.cycles import AglCyclicValue, cyclic_value_raise
from agnette.agl.semantics.exceptions import AglRaise
from agnette.agl.semantics.exceptions import make_builtin_exception as _make_exc_value
from agnette.agl.semantics.values import (
    UNIT_VALUE,
    BoolValue,
    DecimalValue,
    DescriptorValue,
    DictValue,
    ExceptionValue,
    FunctionValue,
    IntValue,
    IrClosureValue,
    JsonValue,
    RecordValue,
    TextValue,
    Value,
)
from agnette.core.process import CapturedOutput, ProcessCaptureResult, TerminationInterrupt
from agnette.sandbox.backend import SANDBOX_PREPARATION_ERRORS
from agnette.sandbox.profile import profile_name_for_shell
from agnette.sandbox.request import (
    PreparedSandboxCommand,
    SandboxLimits,
    SandboxSpec,
)
from agnette.util.text import counted, quoted_excerpt, quoted_tail, sentence_case

if TYPE_CHECKING:
    from agnette.agent.spec_defaults import AgentSpecResolver
    from agnette.agl.runtime.engine_config import AgentSandboxResolver
    from agnette.sandbox.prepare import SandboxContext

# ---------------------------------------------------------------------------
# Narrow context Protocol
# ---------------------------------------------------------------------------


class EffectCtx(Protocol):
    """The minimal IrInterpreter surface the effect handlers need."""

    _program: ExecutableProgram
    _descriptors: ValueDescriptors
    _trace: TraceStore
    _echo_agent_output: bool
    _host: HostSession
    _get_sandbox_context: "Callable[[], SandboxContext] | None"
    _resolve_agent_spec: "AgentSpecResolver | None"
    _resolve_agent_sandbox: "AgentSandboxResolver | None"
    _strict_json: bool
    _extern_registry: ExternRegistry

    def _user_site(self, location: Location | None) -> tuple[Location | None, ModuleId | None]: ...

    def _user_location(self, location: Location) -> Location: ...

    def _eval(self, expr: IrExpr) -> Value: ...

    def _load_builtin_setting(self, key: str) -> Value: ...

    def _make_extern_callable_proxy(self, function: FunctionValue) -> object: ...

    def _shown_by_own(self, exc: ExceptionValue) -> str | None: ...

    def _extern_call_window(self) -> ContextManager[None]: ...

    def _parse_host_output(
        self,
        raw: str,
        contract: TextContractRequest | JsonContractRequest,
        *,
        effective_strict: bool,
        source: OutputSource,
    ) -> ParseResult: ...


def _tail_note(prefix: str, text: str) -> str:
    """*prefix* and the quoted end of *text*, or nothing when *text* is blank."""
    tail = quoted_tail(text)
    return f"{prefix}{tail}" if tail else ""


def _exec_failure_message(message: str, note: str, stderr: str) -> str:
    """*message*, then *note* on undecodable output, then the end of *stderr*."""
    return (message if not note else f"{message}; {note}") + _tail_note("; stderr: ", stderr)


def _undecodable_message(cmd: str, note: str) -> str:
    """The ``ExecError`` message for output of *cmd* that is not text; *note* locates it."""
    return f"Output of shell command {quoted_excerpt(cmd)} cannot be read: {note}"


def _decode_exec_streams(stdout: CapturedOutput, stderr: CapturedOutput) -> tuple[str, str, str]:
    """Decode both streams as-is; return them and a decode note.

    An undecodable stream's text is ``""`` -- an escaped rendering would be
    text the process never printed -- and the note, empty when both decode,
    names each failing stream and its first invalid byte.
    """
    stdout_text, stdout_note = stdout.text_or_note("stdout")
    stderr_text, stderr_note = stderr.text_or_note("stderr")
    notes = [note for note in (stdout_note, stderr_note) if note is not None]
    return stdout_text, stderr_text, "; ".join(notes)


@dataclass(frozen=True, slots=True)
class _ShellOperands:
    """A shell call's evaluated operands, before their call-time checks."""

    command: str
    env: dict[str, str]
    cwd: str | None
    timeout: RecordValue
    sandbox: RecordValue


@dataclass(frozen=True, slots=True)
class _ShellInvocation:
    """One command to run, as ``exec`` and ``shell`` spawn or fake it."""

    command: str
    env: dict[str, str]
    cwd: Path | None
    timeout: float | None
    timeout_value: RecordValue
    sandbox: RecordValue
    spec: SandboxSpec | None
    location: Location


@dataclass(frozen=True, slots=True)
class _OutputOperands:
    """An ask/exec call's evaluated output operands, before any call-time check."""

    descriptor: TypeDescriptor
    format_name: str
    strict_json: bool | None
    retries: int


@dataclass(frozen=True, slots=True)
class _CallOutput:
    """An ask/exec call's evaluated output settings.

    ``contract`` is the output contract the call's descriptor and ``format``
    select, and ``strict_json`` the call's strict-JSON override (``None`` keeps
    the evaluator-level default; always ``None`` for a non-JSON codec).
    """

    contract: ContractRequest
    strict_json: bool | None


def _agent_call_host_error(error: SessionAskError) -> AgentCallHostError:
    """The agent-call failure that a session transport failure reports."""
    return AgentCallHostError(
        cause=error.cause,
        exit_code=error.exit_code,
        stderr_tail=error.stderr_tail,
        elapsed=error.elapsed,
        call_info=error.call_info,
        detail=error.detail,
    )


def _contract_json_schema(contract: ContractRequest) -> str | None:
    """Return *contract*'s derivation-order JSON Schema string, or ``None`` for text."""
    if isinstance(contract, JsonContractRequest):
        return contract.json_schema
    return None


# ---------------------------------------------------------------------------
# Collaborator class
# ---------------------------------------------------------------------------


class EffectHandlers:
    """Effect-handler collaborator for ``IrInterpreter``.

    Instantiated once per ``IrInterpreter`` instance (``self._effects``).
    All agent-dispatch and exec dispatch in the IR op dispatcher is delegated
    here.
    """

    def __init__(self, ctx: EffectCtx) -> None:
        self._ctx = ctx
        self._output_lock = threading.Lock()
        # Derived output contracts, each pinning the descriptor its key's id names.
        self._output_contracts: dict[tuple[int, str], tuple[TypeDescriptor, ContractRequest]] = {}

    def _descriptors(self) -> ValueDescriptors:
        return self._ctx._descriptors

    def _text_of(self, value: Value) -> str:
        """Return the prompt/command text *value* stands for.

        A ``text`` value is used as-is; anything else is rendered. Rendering
        walks structured values, so a cycle surfaces here as the walk's
        sentinel and becomes the catchable ``CyclicValueError``
        every other rendering site raises. Shared by ``ask``, ``ask``-request,
        and ``exec``, which all turn one operand into text this way.
        """
        if isinstance(value, TextValue):
            return value.value
        try:
            return render_value(value, self._descriptors())
        except AglCyclicValue as exc:
            raise cyclic_value_raise(nominals=self._ctx._program.builtin_nominals) from exc

    # ------------------------------------------------------------------
    # Extern (Python FFI) call helper
    # ------------------------------------------------------------------

    def eval_extern_call(
        self,
        module_id: ModuleId,
        extern: ExternFunctionBody,
        args: Sequence[Value],
        *,
        location: "Location | None",
    ) -> Value:
        """Handle a call to an ``extern def``: resolve and invoke.

        The companion callable was already imported at program load
        (``pipeline._wire_extern_registry``); this only looks it up by its
        companion name. ``ExternRegistry.invoke`` is the single chokepoint
        that turns every runtime failure crossing the boundary — a raising
        callable, an argument-conversion failure, or a return-contract
        violation — into ``AglRaise(ExternError)``, mirroring the ``exec``
        model; that failure names the extern as AgL declares it.

        *location* is this call's own site (``None`` for a companion callback
        with no AgL call site of its own). The attributed (span, site) a
        ``runtime.trace`` record uses -- the innermost non-``std`` call site
        (:meth:`IrInterpreter._user_site`) -- is resolved lazily,
        via the interpreter's bound resolver, only when a companion actually
        reads it (a trace record is written), never unconditionally by this call.
        """
        fn = self._ctx._extern_registry.resolve(module_id, extern.companion_name, extern.generation)
        if extern.callables:
            args = list(args)
            for adapted in extern.callables:
                [capture] = adapted.closure.captures
                args[adapted.operand] = IrClosureValue(
                    function_id=adapted.closure.function_id,
                    captures=((capture.symbol, args[adapted.operand]),),
                )
        received = extern.evidence_count - extern.hidden_count
        if extern.hidden_count:
            args = (*args[:received], *args[extern.evidence_count :])
        from agnette.agl.runtime.host_agents import HostAgentServices, active_agent_services

        with (
            self._ctx._extern_call_window(),
            active_agent_services(
                HostAgentServices(
                    self._ctx._program.builtin_nominals,
                    self._ctx._resolve_agent_spec,
                    self.default_agent_sandbox,
                    self._agent_chat,
                )
            ),
        ):
            return self._ctx._extern_registry.invoke(
                extern.name,
                fn,
                args,
                nominals=self._ctx._program.builtin_nominals,
                descriptors=self._descriptors(),
                function_encoder=self._ctx._make_extern_callable_proxy,
                active_call=ActiveCall(
                    state=self._ctx._host.state,
                    processes=self._ctx._host.processes,
                    trace_store=self._ctx._trace,
                    module_id=module_id,
                    location=location,
                    resolve_span=self._ctx._user_site,
                    effect_policy=self._ctx._host.policy,
                    shown_exception=self._ctx._shown_by_own,
                ),
                accepts_descriptors=received > 0,
                returns=self._expected_return(extern, args) if self_validation_enabled() else None,
                shapes=self._ctx._program.nominal_shapes,
            )

    def _agent_chat(self, request: AgentRequest) -> AgentResponse:
        """Run a chat outside any session, on the session host if it takes them.

        A companion makes this call, so what the host raises reaches it as such.
        """
        host = self._ctx._host.sessions
        if isinstance(host, AgentChatHost):
            try:
                with performing_effect(active_call_location()):
                    return host.agent_chat(request)
            except AglRaise as exc:
                raise companion_exception(exc) from exc
        return run_agent_chat(request, get_sandbox_context=self._ctx._get_sandbox_context)

    def _expected_return(self, extern: ExternFunctionBody, args: Sequence[Value]) -> ExpectedReturn:
        """Return *extern*'s declared result type, its leaves resolved by the call's evidence."""
        term, display = extern.result, extern.result_display
        if extern.result_leaves:
            found = tuple(
                None if operand is None else cast(DescriptorValue, args[operand]).descriptor
                for operand in extern.result_leaves
            )
            term = substitute_params(
                term, tuple(UnknownTerm() if d is None else d.term for d in found)
            )
            display = substitute_params(
                display, tuple(UnknownTerm() if d is None else d.display for d in found)
            )
        return ExpectedReturn(
            term, display, self._ctx._program.nominal_shapes, self._ctx._program.nominals
        )

    # ------------------------------------------------------------------
    # Agent call helpers
    # ------------------------------------------------------------------

    def _agent_trace_value(self, agent: RecordValue) -> dict[str, object]:
        """Return the agent variant and payload without re-decoding it."""
        descriptors = self._descriptors()
        return {
            "variant": agent_member_name(agent, self._ctx._program.builtin_nominals),
            "payload": {
                name: value.value
                if isinstance(value, TextValue)
                else render_value(value, descriptors)
                for name, value in agent.fields.items()
            },
        }

    def _sandbox_trace_value(
        self, permission_mode: PermissionMode, limits: SandboxLimits | None
    ) -> object:
        """Return the decoded sandbox pair in the trace shape of its ``AgentSandbox`` value."""
        nominals = self._ctx._program.builtin_nominals
        value = agent_sandbox_value(sandbox_mode_from_permission(permission_mode, limits), nominals)
        return value_to_trace_json_obj(value, self._descriptors(), nominals)

    def _agent_output_callback(
        self, intermediate_output: list[dict[str, str]]
    ) -> "AgentOutputCallback | None":
        """Build a stream sink for echoing or collecting output for the trace."""
        echo = self._ctx._echo_agent_output
        trace = self._ctx._trace.path is not None
        if not echo and not trace:
            return None

        def emit(
            phase: Literal["progress", "final", "stderr"],
            text: str,
            *,
            event_type: AgentOutputType | None = None,
            tool_name: str | None = None,
            tool_call_id: str | None = None,
        ) -> None:
            if not text:
                return
            with self._output_lock:
                if trace and phase != "final":
                    output_type = "stderr" if phase == "stderr" else event_type or "progress"
                    item = {"type": output_type, "text": text}
                    if tool_name is not None:
                        item["tool_name"] = tool_name
                    if tool_call_id is not None:
                        item["tool_call_id"] = tool_call_id
                    intermediate_output.append(item)
                if echo:
                    sys.stderr.write(text)
                    sys.stderr.flush()

        return emit

    def _raise_agent_call_error(self, agent: RecordValue, error: AgentCallHostError) -> NoReturn:
        """Convert a transport failure after it was recorded in the trace."""
        declared = self._ctx._program.builtin_nominals.resolve("AgentCallError")
        agent_label = render_value(agent, self._descriptors())
        raise AglRaise(
            ExceptionValue(
                nominal=declared,
                fields={
                    "message": TextValue(
                        f"Agent '{agent_label}' failed: "
                        + transport_failure_text(
                            error.cause, error.exit_code, error.stderr_tail, error.detail
                        )
                    ),
                    "agent": agent,
                    "cause": TextValue(error.cause),
                    "metadata": JsonValue(
                        {
                            "exit_code": error.exit_code,
                            "stderr_tail": error.stderr_tail,
                            "elapsed": error.elapsed,
                        }
                    ),
                },
            )
        )

    @staticmethod
    def _classify_parse_errors(result: ParseResult) -> tuple[ReqValidationError, ...]:
        """Reduce a failed parse ``result`` to validation errors for the next retry."""
        if result.errors:
            return result.errors
        return (
            ReqValidationError(
                category="invalid_json",
                message=result.error_msg,
                path="$",
                field=None,
            ),
        )

    def _raise_agent_parse_error(
        self,
        *,
        message: str,
        agent: Value,
        last_raw: str | None,
        last_normalized: str | None,
        last_errors: tuple[ReqValidationError, ...],
        max_attempts: int,
        target_type_label: str,
        json_schema: str | None,
    ) -> NoReturn:
        """Raise ``AgentParseError`` once all parse/retry attempts are exhausted."""
        errors_json: list[object] = [e.to_json_obj() for e in last_errors]
        normalized_text = last_normalized if last_normalized is not None else (last_raw or "")
        raise AglRaise(
            _make_exc_value(
                "AgentParseError",
                message,
                nominals=self._ctx._program.builtin_nominals,
                fields={
                    "raw": TextValue(last_raw or ""),
                    "normalized-raw": TextValue(normalized_text),
                    "agent": agent,
                    "attempts": IntValue(max_attempts),
                    "target-type": TextValue(target_type_label),
                    "expected-schema": JsonValue(
                        None if json_schema is None else cast(object, json.loads(json_schema))
                    ),
                    "validation-errors": JsonValue(errors_json),
                    "metadata": JsonValue(None),
                },
            )
        )

    def eval_ir_ask(self, node: IrAsk) -> Value:
        """Handle IrAsk: dispatch an Agent enum value and parse output."""
        agent_val = cast(RecordValue, self._ctx._eval(node.agent))
        prompt_text = self._text_of(self._ctx._eval(node.prompt))
        operands = self._eval_output_operands(node)
        sandbox_value = self._sandbox_operand(node.sandbox, agent_val)
        env_value = self._ctx._eval(node.env)
        output, max_attempts = self._call_output(node, operands)
        permission_mode, sandbox = self._decode_sandbox_setting(sandbox_value)
        env = self._decode_environ(env_value)

        output_contract, json_schema = self._ask_contract(output)
        return self._eval_agent_method_ask(
            agent=agent_val,
            prompt=prompt_text,
            output=output,
            max_attempts=max_attempts,
            node=node,
            output_contract=output_contract,
            json_schema=json_schema,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env,
        )

    def _eval_output_operands(
        self, node: IrAsk | IrSessionAsk | IrAskRequest | IrExec
    ) -> _OutputOperands:
        """Evaluate a call's ``descriptor``, ``format``, ``strict_json`` and retries operands."""
        descriptor = cast(DescriptorValue, self._ctx._eval(node.descriptor)).descriptor
        format_name = cast(TextValue, self._ctx._eval(node.format)).value
        requested = (
            None
            if node.strict_json is None
            else cast(BoolValue, self._ctx._eval(node.strict_json)).value
        )
        retries = cast(IntValue, self._ctx._eval(node.parse_error_retries)).value
        return _OutputOperands(descriptor, format_name, requested, retries)

    def _call_output(
        self, node: IrAsk | IrSessionAsk | IrAskRequest | IrExec, operands: _OutputOperands
    ) -> tuple[_CallOutput, int]:
        """Check a call's evaluated output operands; return its output and attempt budget.

        Every operand of the call is evaluated first, as an ordinary call evaluates its
        arguments before the callee runs. An option conflict or a negative retry count raises
        the catchable ``RangeError``; the attempt budget is ``1 + retries``, or 1 when the
        contract's output can never fail parsing.
        """
        descriptor = operands.descriptor
        format_name = operands.format_name
        requested = operands.strict_json
        nominals = self._ctx._program.builtin_nominals
        conflict = descriptor.option_conflict(format_name, requested)
        if conflict is not None:
            raise AglRaise(_make_exc_value("RangeError", conflict, nominals=nominals))
        cache_key = (id(descriptor), format_name)
        cached = self._output_contracts.get(cache_key)
        if cached is None:
            cached = (
                descriptor,
                descriptor.output_contract(format_name),
            )
            self._output_contracts[cache_key] = cached
        contract = cached[1]
        strict_json = requested if contract.codec_name == "json" else None
        if operands.retries < 0:
            raise AglRaise(
                _make_exc_value(
                    "RangeError",
                    f"Argument 'parse-error-retries' must not be negative, got {operands.retries}",
                    nominals=nominals,
                )
            )
        can_retry = isinstance(contract, JsonContractRequest)
        return _CallOutput(contract, strict_json), (1 + operands.retries if can_retry else 1)

    def _decode_environ(self, value: Value) -> dict[str, str]:
        """Decode an ``Environ`` (or a bare ``dict[text, text]``) into a plain dict.

        Shared by ``exec`` and every agent-call/session env operand, which all
        evaluate the same ``std/env::Environ``-shaped default or override.
        """
        vars_value: Value = (
            value if isinstance(value, DictValue) else cast(RecordValue, value).fields["vars"]
        )
        return {
            name: cast(TextValue, entry).value
            for name, entry in cast(DictValue, vars_value).text_items()
        }

    def _effective_strict(self, output: _CallOutput) -> bool:
        """Return the call's strict-JSON setting: its override, else the evaluator default."""
        return output.strict_json if output.strict_json is not None else self._ctx._strict_json

    def _sandbox_operand(self, sandbox_expr: IrExpr | None, agent: RecordValue) -> Value:
        """Evaluate a call's ``sandbox`` operand; omitted (``None``), *agent*'s default."""
        if sandbox_expr is not None:
            return self._ctx._eval(sandbox_expr)
        return self.default_agent_sandbox(self._decode_agent_spec(agent))

    def default_agent_sandbox(self, spec: AgentSpec) -> Value:
        """Return the ``AgentSandbox`` a call of resolved *spec* omitting ``sandbox`` uses.

        The configured ``[agent]`` mode while the host's resolver applies, else
        ``std/config::sandbox``.
        """
        resolve = self._ctx._resolve_agent_sandbox
        configured = None if resolve is None else resolve(spec)
        if configured is None:
            return self._ctx._load_builtin_setting("sandbox")
        return restamp_engine_setting(
            "sandbox",
            configured,
            from_table=NO_BUILTIN_DECLARATIONS,
            to_table=self._ctx._program.builtin_nominals,
        )

    def _decode_sandbox_setting(
        self, sandbox_val: Value
    ) -> tuple[PermissionMode, SandboxLimits | None]:
        """Decode an already-evaluated ``AgentSandbox`` value, e.g. a builtin setting."""
        return permission_mode_and_limits(self._decode_sandbox_mode(sandbox_val))

    def _decode_sandbox_mode(self, sandbox_val: Value) -> AgentSandboxMode:
        """Decode a checked ``AgentSandbox`` operand or validated builtin setting."""
        return decode_agent_sandbox(
            cast(RecordValue, sandbox_val), self._ctx._program.builtin_nominals
        )

    def _session_error(self, error: SessionHostError) -> NoReturn:
        """Map a host lifecycle failure to the catchable SessionError shape."""
        raise AglRaise(session_error_value(error, self._ctx._program.builtin_nominals)) from error

    def _invalid_agent_error(self, agent: RecordValue, error: SessionAgentError) -> NoReturn:
        """Preserve agent-value failures across the session-opening boundary."""
        self._raise_agent_call_error(
            agent,
            AgentCallHostError(
                cause="invalid_agent",
                exit_code=None,
                stderr_tail=error.message,
                elapsed=0.0,
            ),
        )

    def _ask_contract(
        self, output: _CallOutput
    ) -> tuple[TextContractRequest | JsonContractRequest | None, object | None]:
        """Return the non-unit contract request of an ask and its decoded JSON schema."""
        contract = output.contract
        if isinstance(contract, UnitContractRequest):
            return None, None
        raw_schema = _contract_json_schema(contract)
        json_schema = None if raw_schema is None else cast(object, json.loads(raw_schema))
        return contract, json_schema

    _SESSION_TRANSPORT_MEMBERS = tuple(member.value for member in SessionTransport)

    def _transport_name(self, value: RecordValue) -> str:
        """Return the bare ``SessionTransport`` member name *value* projects onto."""
        return standard_member_name(
            value.nominal,
            "SessionTransport",
            self._SESSION_TRANSPORT_MEMBERS,
            self._ctx._program.builtin_nominals,
        )

    def _session_value(
        self, handle: str, agent: RecordValue, transport: str, sandbox: Value
    ) -> RecordValue:
        nominals = self._ctx._program.builtin_nominals
        declared = nominals.resolve("Session")
        return RecordValue(
            nominal=declared,
            fields={
                "id": TextValue(handle),
                "agent": agent,
                "transport": RecordValue(
                    nominal=nominals.resolve_standard_member("SessionTransport", transport),
                    fields={},
                ),
                "sandbox": sandbox,
            },
        )

    def _session_parts(self, value: Value) -> tuple[str, RecordValue, str, Value]:
        """Extract the statically guaranteed fields from a ``Session`` record."""
        session = cast(RecordValue, value)
        return (
            cast(TextValue, session.fields["id"]).value,
            cast(RecordValue, session.fields["agent"]),
            self._transport_name(cast(RecordValue, session.fields["transport"])),
            session.fields["sandbox"],
        )

    def _decode_agent_spec(self, agent: RecordValue) -> AgentSpec:
        """Decode *agent* into its host specification, once, before any session host sees it."""
        spec = decode_agent_value(agent, self._ctx._program.builtin_nominals)
        resolve = self._ctx._resolve_agent_spec
        return spec if resolve is None else resolve(spec)

    def _resolve_session_transport(self, spec: AgentSpec, transport: Value | None) -> str:
        """Resolve the transport for an already-decoded *spec*.

        Never decodes: the caller decodes the agent value exactly once, and
        hands the resulting spec here whether or not *transport* was selected.
        """
        selected = None if transport is None else cast(RecordValue, transport)
        nominals = self._ctx._program.builtin_nominals
        if (
            selected is None
            or resolve_standard_member_name(selected.nominal, "Option", ("None",), nominals)
            is not None
        ):
            return default_session_transport(spec)
        return self._transport_name(cast(RecordValue, selected.fields["value"]))

    def eval_ir_session_open(self, node: IrSessionOpen) -> Value:
        """Open a host-backed session and mint its opaque AgL record.

        The session's sandboxing and environment are fixed here, at open, to
        ``node.sandbox``/``node.env`` (the call's own operands, or the agent's
        default sandbox and ``environ`` when omitted) -- for its whole lifetime.
        The evaluated sandbox operand is reused verbatim as
        the returned record's own ``sandbox`` field, so it reports exactly
        what the call was opened with; the environment is never exposed on
        the record.
        """
        agent = cast(RecordValue, self._ctx._eval(node.agent))
        transport_value = None if node.transport is None else self._ctx._eval(node.transport)
        name = self._text_of(self._ctx._eval(node.name))
        sandbox_value = self._sandbox_operand(node.sandbox, agent)
        permission_mode, sandbox = self._decode_sandbox_setting(sandbox_value)
        env = self._decode_environ(self._ctx._eval(node.env))
        try:
            spec = self._decode_agent_spec(agent)
            transport = self._resolve_session_transport(spec, transport_value)
            handle = self._ctx._host.sessions.open(
                spec,
                transport,
                name=name,
                permission_mode=permission_mode,
                sandbox=sandbox,
                env=env,
            )
        except SessionHostError as error:
            self._session_error(error)
        return self._session_value(handle, agent, transport, sandbox_value)

    def eval_ir_session_default(self, agent_setting: Value, environ_setting: Value | None) -> Value:
        """Lazily obtain the session whose agent is current at first use.

        Its sandboxing and environment are likewise fixed at this first use,
        to that agent's default sandbox and the ``environ`` setting current then -- never
        per ask. A later call reads the mode fixed at that first open back
        from the host's own snapshot, so the returned record's ``sandbox``
        field stays stable even after a later write to ``sandbox``
        (and the session keeps using the environment fixed then, even after a
        later ``setenv``). *environ_setting* is ``None`` once the caller already
        knows the default session exists: the host ignores ``env`` in that
        case, so its decode is skipped rather than wastefully repeated on
        every free ``ask``.
        """
        agent = cast(RecordValue, agent_setting)
        env = {} if environ_setting is None else self._decode_environ(environ_setting)
        try:
            spec = self._decode_agent_spec(agent)
            permission_mode, sandbox = self._decode_sandbox_setting(
                self.default_agent_sandbox(spec)
            )
            transport = self._resolve_session_transport(spec, None)
            host = self._ctx._host.sessions
            handle = host.default(
                spec, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
            )
            snapshot = host.snapshot(handle)
        except SessionHostError as error:
            self._session_error(error)
        nominals = self._ctx._program.builtin_nominals
        sandbox_value = agent_sandbox_value(
            sandbox_mode_from_permission(snapshot.permission_mode, snapshot.sandbox), nominals
        )
        return self._session_value(
            handle, encode_agent_value(snapshot.agent, nominals), snapshot.transport, sandbox_value
        )

    def _dispatch_session_agent(
        self,
        handle: str,
        request: AgentRequest,
        node: IrAsk | IrSessionAsk,
        *,
        agent_value: RecordValue,
        max_attempts: int,
        target_type: str,
        codec: str,
        strict_json: bool | None,
        json_schema: object | None,
    ) -> str:
        """Trace, dispatch, and map one request sent through a session."""
        if self._ctx._trace.path is not None:
            self._ctx._trace.agent_request(
                agent=self._agent_trace_value(agent_value),
                effective_agent=agent_spec_shape(request.agent),
                attempt=request.attempt,
                max_attempts=max_attempts,
                prompt=request.prompt,
                target_type=target_type,
                codec=codec,
                strict_json=strict_json,
                json_schema=json_schema,
                sandbox=self._sandbox_trace_value(request.permission_mode, request.sandbox),
                transport=request.transport.value,
                span=self._ctx._user_location(node.location),
            )
        metadata: dict[str, object] = {}
        call_info: dict[str, object] | None = None
        try:
            host = self._ctx._host.sessions
            with performing_effect(node.location):
                if isinstance(host, SessionRequestHost):
                    response = host.ask_request(handle, request)
                    raw = response.content
                    metadata = response.metadata
                    call_info = (
                        response.call_info.to_trace() if response.call_info is not None else None
                    )
                else:
                    raw = host.ask(handle, request.prompt)
        except SessionAskError as error:
            call_info = error.call_info.to_trace() if error.call_info is not None else None
            if call_info is None:
                call_info = {"exit_code": error.exit_code, "elapsed": error.elapsed}
            call_info["stderr_tail"] = error.stderr_tail
            self._ctx._trace.agent_response(
                ok=False,
                cause=error.cause,
                intermediate_output=request.intermediate_output,
                call_info=call_info,
                span=self._ctx._user_location(node.location),
            )
            self._raise_agent_call_error(agent_value, _agent_call_host_error(error))
        except SessionHostError as error:
            self._session_error(error)
        except TerminationInterrupt:
            raise
        except KeyboardInterrupt as error:
            self._ctx._trace.agent_response(
                ok=False,
                cancelled=True,
                reason="interrupted",
                intermediate_output=request.intermediate_output,
                span=self._ctx._user_location(node.location),
            )
            raise AgentCancelled(render_value(agent_value, self._descriptors())) from error
        self._ctx._trace.agent_response(
            ok=True,
            content=raw,
            intermediate_output=request.intermediate_output,
            metadata=metadata,
            call_info=call_info,
            span=self._ctx._user_location(node.location),
        )
        return raw

    def _eval_agent_method_ask(
        self,
        *,
        agent: RecordValue,
        prompt: str,
        output: _CallOutput,
        max_attempts: int,
        node: IrAsk,
        output_contract: TextContractRequest | JsonContractRequest | None,
        json_schema: object | None,
        permission_mode: PermissionMode,
        sandbox: SandboxLimits | None,
        env: dict[str, str],
    ) -> Value:
        """Run one ``Agent::ask`` call in a short-lived conversation.

        The handle lives for the complete retry loop, so on a handle that
        continues a conversation a corrective retry is a follow-up rather than
        a fresh one-shot prompt. It is always released once the call completes
        or fails. A target that can never fail parsing opens single-prompt.
        """
        contract = output.contract
        spec = self._decode_agent_spec(agent)
        transport = self._resolve_session_transport(spec, None)

        def ask_in_session(handle: str) -> Value:
            return self._eval_session_ask_attempts(
                handle=handle,
                agent=agent,
                spec=spec,
                prompt=prompt,
                output=output,
                max_attempts=max_attempts,
                node=node,
                output_contract=output_contract,
                dispatch=lambda request: self._dispatch_session_agent(
                    handle,
                    request,
                    node,
                    agent_value=agent,
                    max_attempts=max_attempts,
                    target_type=contract.target_type_label,
                    codec=contract.codec_name,
                    strict_json=output.strict_json,
                    json_schema=json_schema,
                ),
            )

        try:
            return with_ephemeral_session(
                self._ctx._host.sessions,
                spec,
                transport,
                ask_in_session,
                single_prompt=max_attempts == 1,
                permission_mode=permission_mode,
                sandbox=sandbox,
                env=env,
            )
        except SessionAgentError as error:
            self._invalid_agent_error(agent, error)
        except SessionHostError as error:
            self._session_error(error)

    def eval_ir_session_ask(self, node: IrSessionAsk) -> Value:
        """Send a prompt through a session and run its shared retry engine."""
        # An explicit receiver is an operand and evaluates first; the implicit
        # default session is obtained only after the count is validated.
        session = (
            None if isinstance(node.session, IrSessionDefault) else self._ctx._eval(node.session)
        )
        prompt = self._text_of(self._ctx._eval(node.prompt))
        operands = self._eval_output_operands(node)
        output, max_attempts = self._call_output(node, operands)
        handle, agent, _transport, _sandbox = self._session_parts(
            self._ctx._eval(node.session) if session is None else session
        )
        contract = output.contract
        output_contract, json_schema = self._ask_contract(output)
        spec = self._decode_agent_spec(agent)
        return self._eval_session_ask_attempts(
            handle=handle,
            agent=agent,
            spec=spec,
            prompt=prompt,
            output=output,
            max_attempts=max_attempts,
            node=node,
            output_contract=output_contract,
            dispatch=lambda request: self._dispatch_session_agent(
                handle,
                request,
                node,
                agent_value=agent,
                max_attempts=max_attempts,
                target_type=contract.target_type_label,
                codec=contract.codec_name,
                strict_json=output.strict_json,
                json_schema=json_schema,
            ),
        )

    def _compose_session_prompt(self, request: AgentRequest, *, continues: bool) -> str:
        """Compose *request*'s prompt; a short follow-up only on a *continues* conversation."""
        if not continues:
            return compose_agent_prompt(request)
        if request.attempt == 0:
            return compose_initial_agent_prompt(request)
        return compose_session_corrective_follow_up(request)

    def _eval_session_ask_attempts(
        self,
        *,
        handle: str,
        agent: RecordValue,
        spec: AgentSpec,
        prompt: str,
        output: _CallOutput,
        max_attempts: int,
        node: IrAsk | IrSessionAsk,
        output_contract: TextContractRequest | JsonContractRequest | None,
        dispatch: Callable[[AgentRequest], str],
    ) -> Value:
        """Run the session ask retry loop.

        Each request carries the session's fixed-at-open sandboxing,
        transport, and environment: a session has no per-ask override.
        """
        contract = output.contract
        try:
            snapshot = self._ctx._host.sessions.snapshot(handle)
        except SessionHostError as error:
            self._session_error(error)
        effective_strict = self._effective_strict(output)
        last_raw: str | None = None
        last_normalized: str | None = None
        last_errors: tuple[ReqValidationError, ...] = ()

        for attempt in range(max_attempts):
            intermediate_output: list[dict[str, str]] = []
            request = AgentRequest(
                agent=spec,
                prompt=prompt,
                env=snapshot.env,
                attempt=attempt,
                previous_invalid_output=last_raw,
                validation_errors=list(last_errors),
                output_contract=output_contract,
                permission_mode=snapshot.permission_mode,
                sandbox=snapshot.sandbox,
                transport=SessionTransport(snapshot.transport),
                output_callback=self._agent_output_callback(intermediate_output),
                intermediate_output=intermediate_output,
            )
            host = self._ctx._host.sessions
            if isinstance(host, NativeOutputSessionHost) and isinstance(
                output_contract, JsonContractRequest
            ):
                request.native_output_schema = host.output_schema(
                    handle, spec, output_contract.json_schema
                )
            request.prompt = self._compose_session_prompt(
                request, continues=snapshot.continues_conversation
            )
            raw = dispatch(request)
            if request.output_callback is not None:
                request.output_callback("final", raw)
            if isinstance(contract, UnitContractRequest):
                return UNIT_VALUE
            result = self._ctx._parse_host_output(
                raw, contract, effective_strict=effective_strict, source=OutputSource.AGENT
            )
            self._ctx._trace.parse_result(
                ok=result.ok,
                raw=raw,
                normalized_raw=result.normalized_raw or raw,
                error_summary=result.error_msg or violations_summary(result.errors),
                span=self._ctx._user_location(node.location),
            )
            if result.ok and result.value is not None:
                return result.value
            last_raw = raw
            last_normalized = result.normalized_raw
            last_errors = self._classify_parse_errors(result)

        reasons = violations_summary(last_errors)
        self._raise_agent_parse_error(
            message=(
                f"Agent '{render_value(agent, self._descriptors())}' failed to produce a valid "
                f"'{contract.target_type_label}' after {counted(max_attempts, 'attempt')}"
                + (f": {reasons}" if reasons else "")
                + f"; last output: {quoted_excerpt(last_raw or '')}"
            ),
            agent=agent,
            last_raw=last_raw,
            last_normalized=last_normalized,
            last_errors=last_errors,
            max_attempts=max_attempts,
            target_type_label=contract.target_type_label,
            json_schema=_contract_json_schema(contract),
        )

    def eval_ir_session_op(self, node: IrSessionOp) -> Value:
        """Dispatch one lifecycle operation through the session host."""
        handle, agent, transport, sandbox = self._session_parts(self._ctx._eval(node.session))
        argument = self._text_of(self._ctx._eval(node.arg)) if node.arg is not None else ""
        host = self._ctx._host.sessions
        try:
            with performing_effect(node.location):
                match node.op:
                    case IrSessionOpKind.CHAT:
                        self._ctx._trace.session_chat(
                            agent=self._agent_trace_value(agent),
                            prompt=argument,
                            span=self._ctx._user_location(node.location),
                        )
                        host.chat(handle, argument)
                    case IrSessionOpKind.COMPACT:
                        host.compact(handle, argument)
                    case IrSessionOpKind.RESET:
                        host.reset(handle)
                    case IrSessionOpKind.SET_NAME:
                        host.set_name(handle, argument)
                    case IrSessionOpKind.CLOSE:
                        host.close(handle)
                    case IrSessionOpKind.FORK:
                        # Fork inherits the parent's already-embedded sandbox
                        # value verbatim: no decode/re-encode round trip needed.
                        return self._session_value(host.fork(handle), agent, transport, sandbox)
                    case IrSessionOpKind.STATS:
                        stats = host.stats(handle)
                        declared = self._ctx._program.builtin_nominals.resolve("SessionStats")
                        return RecordValue(
                            nominal=declared,
                            fields={
                                "input-tokens": IntValue(stats.input_tokens),
                                "output-tokens": IntValue(stats.output_tokens),
                                "cost": DecimalValue(stats.cost),
                                "context-percent": DecimalValue(stats.context_percent),
                            },
                        )
                    case _ as unreachable:  # pragma: no cover
                        assert_never(unreachable)
            return UNIT_VALUE
        except SessionAskError as error:
            self._raise_agent_call_error(agent, _agent_call_host_error(error))
        except SessionHostError as error:
            self._session_error(error)

    def eval_ir_ask_request(self, node: IrAskRequest) -> Value:
        """Handle ``IrAskRequest``: build AgentRequest record without dispatching."""
        agent_value = cast(RecordValue, self._ctx._eval(node.agent))
        prompt_text = self._text_of(self._ctx._eval(node.prompt))
        operands = self._eval_output_operands(node)
        # The AgL-visible request carries the raw AgentSandbox value verbatim,
        # exactly as it carries the raw agent value: ask-request never
        # dispatches, so nothing decodes it.
        sandbox_value = self._sandbox_operand(node.sandbox, agent_value)
        output, max_attempts = self._call_output(node, operands)

        contract = output.contract
        nominals = self._ctx._program.builtin_nominals
        agent_request = nominals.resolve("AgentRequest")
        json_schema = _contract_json_schema(contract)
        return RecordValue(
            nominal=agent_request,
            fields={
                "agent": agent_value,
                "prompt": TextValue(prompt_text),
                "target-type": some_value(TextValue(contract.target_type_label), nominals=nominals),
                "format-instructions": self._optional_text(contract.format_instructions),
                "json-schema": optional_value(
                    None
                    if json_schema is None
                    else JsonValue(cast(object, json.loads(json_schema))),
                    nominals=nominals,
                ),
                "attempt": IntValue(0),
                "previous-error": none_value(nominals=nominals),
                "metadata": JsonValue(
                    {
                        "codec_name": contract.codec_name,
                        "strict_json": output.strict_json,
                        "max_attempts": max_attempts,
                    }
                ),
                "sandbox": sandbox_value,
            },
        )

    def _optional_text(self, text: str) -> Value:
        """Wrap a contract's optional text field, treating empty as absent."""
        return optional_value(
            TextValue(text) if text else None, nominals=self._ctx._program.builtin_nominals
        )

    # ------------------------------------------------------------------
    # Exec call helper
    # ------------------------------------------------------------------

    def _raise_exec_error(
        self,
        message: str,
        *,
        command: str,
        exit_code: int,
        stdout: str,
        stderr: str,
        timed_out: bool = False,
    ) -> NoReturn:
        """Raise the builtin ``ExecError`` carrying one shell invocation's outcome.

        Every ``exec`` failure — spawn, timeout, non-zero exit, and typed-output
        parse failure — reports through this one shape. The ``stdout`` and
        ``stderr`` fields have trailing newlines stripped.
        """
        raise AglRaise(
            _make_exc_value(
                "ExecError",
                message,
                nominals=self._ctx._program.builtin_nominals,
                fields={
                    "command": TextValue(command),
                    "exit-code": IntValue(exit_code),
                    "stdout": TextValue(stdout.rstrip("\n")),
                    "stderr": TextValue(stderr.rstrip("\n")),
                    "timed-out": BoolValue(timed_out),
                },
            )
        )

    def _raise_exec_parse_error(
        self,
        *,
        command: str,
        target_type_label: str,
        last_raw: str | None,
        last_errors: tuple[ReqValidationError, ...],
    ) -> NoReturn:
        """Raise ``ExecError`` for a typed shell-output parse failure.

        ``AgentParseError`` is reserved for failures produced by an ``Agent``
        value. Shell execution has no agent value to carry, so representing it
        as an agent parse failure would violate that exception's typed shape.
        """
        detail = violations_summary(last_errors)
        subject = f"Output of shell command {quoted_excerpt(command)} failed to parse"
        self._raise_exec_error(
            f"{subject} as '{target_type_label}'"
            + (f": {detail}" if detail else "")
            + f"; output: {quoted_excerpt(last_raw or '')}",
            command=command,
            exit_code=0,
            stdout=last_raw or "",
            stderr=detail,
        )

    def _decode_exec_stdout(self, cmd: str, exit_code: int, stdout: CapturedOutput) -> str:
        """Decode stdout strictly; raise ``ExecError`` immediately on failure.

        Never retried by ``parse-error-retries``: invalid bytes are not a content
        mismatch, and re-running a side-effecting command repeats the same
        deterministic failure.
        """
        text, note = stdout.text_or_note("stdout")
        if note is not None:
            self._raise_exec_error(
                _undecodable_message(cmd, note),
                command=cmd,
                exit_code=exit_code,
                stdout="",
                stderr="",
            )
        return text.rstrip("\n")

    def _raise_nonzero_exit_error(
        self, cmd: str, returncode: int, stdout: CapturedOutput, stderr: CapturedOutput
    ) -> NoReturn:
        """Raise ``ExecError`` for a non-zero exit, decoding both streams for its fields."""
        stdout_text, stderr_text, note = _decode_exec_streams(stdout, stderr)
        message = f"Shell command exited with code {returncode}: {quoted_excerpt(cmd)}"
        self._raise_exec_error(
            _exec_failure_message(message, note, stderr_text),
            command=cmd,
            exit_code=returncode,
            stdout=stdout_text,
            stderr=stderr_text,
        )

    def _raise_sandbox_preparation_error(
        self, message: str, cmd: str, location: Location
    ) -> NoReturn:
        """Raise ``ExecError`` for a sandbox preparation failure, in the spawn-failure shape.

        Records the same ``exit_code=-1``/``duration=0.0`` trace event a spawn
        failure would, before raising.
        """
        prefixed = f"Failed to prepare sandbox: {message}"
        self._ctx._trace.exec_command(
            command=cmd,
            exit_code=-1,
            duration=0.0,
            stdout="",
            stderr=prefixed,
            timed_out=False,
            span=self._ctx._user_location(location),
        )
        self._raise_exec_error(prefixed, command=cmd, exit_code=-1, stdout="", stderr=prefixed)

    def _spawn_exec_shell(self, invocation: _ShellInvocation) -> ProcessCaptureResult:
        """Run *invocation* in a shell process and return what it did.

        Under a sandbox the prepared argv/env/cwd replace the plain ``sh -c``
        invocation, and the prepared command is closed in ``finally``. A
        preparation failure raises ``ExecError`` exactly like a spawn failure —
        exit code -1, no process ever started.
        """
        from agnette.core.process import run_capture_result

        cmd, env, cwd = invocation.command, invocation.env, invocation.cwd
        spec, location = invocation.spec, invocation.location
        argv = ["sh", "-c", cmd]
        run_env = env
        run_cwd = cwd
        interrupt_cleanup_cmd: list[str] | None = None
        prepared: PreparedSandboxCommand | None = None
        if spec is not None:
            get_context = self._ctx._get_sandbox_context
            if get_context is None:
                self._raise_sandbox_preparation_error(
                    "exec sandbox requires a host-provided sandbox context", cmd, location
                )
            context = get_context()
            try:
                prepared = context.prepare(argv, spec, env=env, cwd=cwd)
            except SANDBOX_PREPARATION_ERRORS as exc:
                self._raise_sandbox_preparation_error(str(exc), cmd, location)
            argv = prepared.argv
            run_env = prepared.env
            run_cwd = prepared.cwd
            interrupt_cleanup_cmd = prepared.interrupt_cleanup_cmd

        try:
            return run_capture_result(
                argv,
                idle_timeout=invocation.timeout,
                cwd=run_cwd,
                env=run_env,
                interrupt_cleanup_cmd=interrupt_cleanup_cmd,
            )
        finally:
            if prepared is not None:
                prepared.close()

    def _fake_exec_shell(
        self, policy: EffectPolicy, handler: FunctionValue, invocation: _ShellInvocation
    ) -> ProcessCaptureResult:
        """Return what *handler* answers for *invocation* as the outcome of a process."""
        nominals = self._ctx._program.builtin_nominals
        cwd = invocation.cwd
        args = (
            TextValue(invocation.command),
            optional_value(None if cwd is None else TextValue(str(cwd)), nominals=nominals),
            DictValue({name: TextValue(value) for name, value in invocation.env.items()}),
            invocation.timeout_value,
            invocation.sandbox,
        )
        started = time.monotonic()
        answer = cast(RecordValue, policy.call_handler(handler, args, invocation.location)).fields
        stdout, stderr = (
            CapturedOutput(
                cast(TextValue, answer[name]).value.encode(),
                truncated=False,
            )
            for name in ("stdout", "stderr")
        )
        return ProcessCaptureResult(
            returncode=cast(IntValue, answer["exit-code"]).value,
            stdout=stdout,
            stderr=stderr,
            elapsed=time.monotonic() - started,
            timed_out=False,
            spawn_error=None,
        )

    def _run_exec_shell(
        self, invocation: _ShellInvocation
    ) -> tuple[CapturedOutput, CapturedOutput, int | None]:
        """Run *invocation*, or have the policy's shell fake answer for it; raise
        ``ExecError`` on spawn failure, sandbox preparation failure, or timeout.

        Returns ``(stdout, stderr, returncode)`` — a non-zero exit code is NOT
        raised here, since ``shell`` treats it as data.
        Streams are returned undecoded: each caller decodes exactly the streams
        it turns into an AgL value.
        """
        cmd, location = invocation.command, invocation.location
        policy = self._ctx._host.policy
        handler = None if policy is None else policy.handler(EffectKind.SHELL, location)
        if policy is None or handler is None:
            result = self._spawn_exec_shell(invocation)
        else:
            result = self._fake_exec_shell(policy, handler, invocation)
        if result.spawn_error is not None:
            spawn_error = str(result.spawn_error)
            self._ctx._trace.exec_command(
                command=cmd,
                exit_code=-1,
                duration=result.elapsed,
                stdout=result.stdout.display(),
                stderr=spawn_error,
                timed_out=False,
                span=self._ctx._user_location(location),
            )
            self._raise_exec_error(
                f"Failed to spawn shell command {quoted_excerpt(cmd)}: {spawn_error}",
                command=cmd,
                exit_code=-1,
                stdout="",
                stderr=spawn_error,
            )
        if result.timed_out:
            exit_code = result.returncode if result.returncode is not None else -1
            self._ctx._trace.exec_command(
                command=cmd,
                exit_code=exit_code,
                duration=result.elapsed,
                stdout=result.stdout.display(),
                stderr=result.stderr.display(),
                timed_out=True,
                span=self._ctx._user_location(location),
            )
            stdout_text, stderr_text, note = _decode_exec_streams(result.stdout, result.stderr)
            message = f"Shell command timed out (idle timeout exceeded): {quoted_excerpt(cmd)}"
            self._raise_exec_error(
                _exec_failure_message(message, note, stderr_text),
                command=cmd,
                exit_code=exit_code,
                stdout=stdout_text,
                stderr=stderr_text,
                timed_out=True,
            )
        self._ctx._trace.exec_command(
            command=cmd,
            exit_code=result.returncode if result.returncode is not None else 0,
            duration=result.elapsed,
            stdout=result.stdout.display(),
            stderr=result.stderr.display(),
            timed_out=False,
            span=self._ctx._user_location(location),
        )
        return result.stdout, result.stderr, result.returncode

    def _eval_shell_operands(self, node: IrExec | IrShell) -> _ShellOperands:
        """Evaluate the operands saying what command to run and how."""
        command = self._text_of(self._ctx._eval(node.command))
        env = self._decode_environ(self._ctx._eval(node.env))
        cwd = cast(RecordValue, self._ctx._eval(node.cwd))
        cwd_text = option_text(cwd, nominals=self._ctx._program.builtin_nominals)
        timeout = self._ctx._eval(node.timeout)
        assert isinstance(timeout, RecordValue)
        sandbox = self._ctx._eval(node.sandbox)
        assert isinstance(sandbox, RecordValue)
        return _ShellOperands(command, env, cwd_text, timeout, sandbox)

    def _shell_invocation(self, operands: _ShellOperands, location: Location) -> _ShellInvocation:
        """Check evaluated operands; raise ``TypeError`` for an invalid timeout."""
        nominals = self._ctx._program.builtin_nominals
        try:
            timeout = timeout_seconds(operands.timeout, nominals=nominals)
        except ValueError as exc:
            raise AglRaise(
                _make_exc_value("TypeError", sentence_case(str(exc)), nominals=nominals)
            ) from exc
        limits = decode_exec_sandbox(operands.sandbox, nominals)
        command = operands.command
        return _ShellInvocation(
            command=command,
            env=operands.env,
            cwd=None if operands.cwd is None else Path(operands.cwd),
            timeout=timeout,
            timeout_value=operands.timeout,
            sandbox=operands.sandbox,
            spec=None if limits is None else limits.for_command(profile_name_for_shell(command)),
            location=location,
        )

    def eval_ir_shell(self, node: IrShell) -> Value:
        """Handle IrShell: run a shell command and return its ``ShellResult``."""
        operands = self._eval_shell_operands(node)
        invocation = self._shell_invocation(operands, node.location)
        stdout, stderr, returncode = self._run_exec_shell(invocation)
        exit_code = returncode if returncode is not None else 0
        stdout_text, stderr_text, note = _decode_exec_streams(stdout, stderr)
        if note:
            self._raise_exec_error(
                _undecodable_message(invocation.command, note),
                command=invocation.command,
                exit_code=exit_code,
                stdout=stdout_text,
                stderr=stderr_text,
            )
        return RecordValue(
            nominal=self._ctx._program.builtin_nominals.resolve("ShellResult"),
            fields={
                "stdout": TextValue(stdout_text),
                "exit-code": IntValue(exit_code),
                "stderr": TextValue(stderr_text),
            },
        )

    def eval_ir_exec(self, node: IrExec) -> Value:
        """Handle IrExec: run shell command and parse output."""
        # Evaluate every call operand once. Retried parsing reruns the shell,
        # not the argument expressions, just as an ordinary call would.
        shell_operands = self._eval_shell_operands(node)
        operands = self._eval_output_operands(node)
        # Every operand is evaluated; then the call-time checks.
        invocation = self._shell_invocation(shell_operands, node.location)
        output, max_attempts = self._call_output(node, operands)
        cmd = invocation.command
        contract = output.contract

        # Run shell once (raises on spawn error or timeout).
        stdout, stderr, returncode = self._run_exec_shell(invocation)

        if returncode is not None and returncode != 0:
            self._raise_nonzero_exit_error(cmd, returncode, stdout, stderr)

        # Unit contract: successful output is deliberately discarded.
        if isinstance(contract, UnitContractRequest):
            return UNIT_VALUE

        # Text codec: return stdout directly
        exit_code = returncode if returncode is not None else 0
        captured = self._decode_exec_stdout(cmd, exit_code, stdout)
        if isinstance(contract, TextContractRequest):
            return TextValue(captured)

        # Parse/retry loop for typed exec
        effective_strict = self._effective_strict(output)

        last_raw: str | None = captured
        last_errors: tuple[ReqValidationError, ...] = ()

        for attempt in range(max_attempts):
            if attempt > 0:
                # Re-run shell on retry (raises on spawn error / timeout / non-zero exit).
                # A sandboxed command re-prepares per attempt: a fresh
                # ``PreparedSandboxCommand`` (temp settings, scope name) for
                # each spawn, never reused across attempts.
                stdout2, stderr2, rc2 = self._run_exec_shell(invocation)
                if rc2 is not None and rc2 != 0:
                    self._raise_nonzero_exit_error(cmd, rc2, stdout2, stderr2)
                last_raw = self._decode_exec_stdout(cmd, rc2 if rc2 is not None else 0, stdout2)

            result = self._ctx._parse_host_output(
                last_raw or "",
                contract,
                effective_strict=effective_strict,
                source=OutputSource.COMMAND,
            )
            self._ctx._trace.parse_result(
                ok=result.ok,
                raw=last_raw or "",
                normalized_raw=result.normalized_raw or (last_raw or ""),
                error_summary=result.error_msg or violations_summary(result.errors),
                span=self._ctx._user_location(node.location),
            )

            if result.ok and result.value is not None:
                return result.value

            last_errors = self._classify_parse_errors(result)

        self._raise_exec_parse_error(
            command=cmd,
            target_type_label=contract.target_type_label,
            last_raw=last_raw,
            last_errors=last_errors,
        )
