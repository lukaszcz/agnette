"""IR evaluator for the AgL typeless execution IR.

``IrInterpreter`` executes an ``ExecutableProgram`` using the per-invocation
frame / let-by-value / var-by-cell model.

It imports the IR, the semantic value model, the eval-free runtime services and shared
leaves, and no frontend package (``agnette.agl.syntax``, ``agnette.agl.scope``,
``agnette.agl.typecheck``).
"""

from __future__ import annotations

import decimal
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, ContextManager, NamedTuple, TypeVar, assert_never, cast
from weakref import proxy

from agnette.agl.eval.arith import (
    add,
    contains,
    div,
    logical_not,
    mul,
    negate,
    order,
    sub,
    value_eq,
)
from agnette.agl.eval.conversions import (
    AglCastConversion,
    AglFinalCastConversion,
    decode_wire,
    narrow_decimal,
    read_derived,
    run_convert,
    run_decode,
    run_encode,
    widen_int,
)
from agnette.agl.eval.effects import EffectHandlers
from agnette.agl.eval.indexing import AglIndexOutOfRange, AglMissingKey, index_get, index_set
from agnette.agl.eval.showing import ShowRenderer, root_position
from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS
from agnette.agl.ir.builtin_vars import BuiltinVarKey, builtin_var_key, is_engine_builtin_var_key
from agnette.agl.ir.cast_plans import CastAction, CastPlan, cast_plan, is_decodable
from agnette.agl.ir.contracts import (
    ConversionFailureMode,
    DecodeSource,
    JsonContractRequest,
    TextContractRequest,
    TypeDescriptor,
)
from agnette.agl.ir.ids import FunctionId, Location, NominalId, SymbolId
from agnette.agl.ir.nodes import (
    IrAnd,
    IrArith,
    IrAsk,
    IrAskRequest,
    IrAssign,
    IrBind,
    IrBlock,
    IrBreak,
    IrBuiltinLoad,
    IrBuiltinStore,
    IrCase,
    IrCatchHandler,
    IrCoerce,
    IrCompare,
    IrCompletions,
    IrComposeDescriptor,
    IrConstBool,
    IrConstDecimal,
    IrConstInt,
    IrConstJsonNull,
    IrConstText,
    IrConstUnit,
    IrContains,
    IrContinue,
    IrConvert,
    IrCopyValue,
    IrDecode,
    IrDerivedEvidence,
    IrDirectCall,
    IrExec,
    IrExpr,
    IrField,
    IrFieldSet,
    IrFunctionParam,
    IrGenericCast,
    IrIf,
    IrIndex,
    IrIndexSet,
    IrIndirectCall,
    IrIterHasNext,
    IrIterInit,
    IrIterNext,
    IrLiteralCaseKey,
    IrLiteralKind,
    IrLoad,
    IrLoop,
    IrMakeArray,
    IrMakeClosure,
    IrMakeConstructor,
    IrMakeDict,
    IrMakeException,
    IrMakeJsonArray,
    IrMakeJsonObject,
    IrMakeRecord,
    IrNeg,
    IrNominalCaseKey,
    IrNominalCast,
    IrNominalIs,
    IrNot,
    IrOr,
    IrParse,
    IrParseComponent,
    IrParseDefinition,
    IrParseReading,
    IrParseScope,
    IrParseValue,
    IrPrint,
    IrRaise,
    IrRenderTemplate,
    IrRenderValue,
    IrResource,
    IrReturn,
    IrSequence,
    IrSessionAsk,
    IrSessionDefault,
    IrSessionOp,
    IrSessionOpen,
    IrShell,
    IrShowEvidence,
    IrTemplateText,
    IrTemplateValue,
    IrTry,
    IrTypeDescriptor,
    IrTypeTerm,
    IrUpdateRecord,
    UseDefault,
)
from agnette.agl.ir.operations import (
    ArithOp,
    CmpOp,
    Coercion,
    CopyKind,
    IntToDecimal,
    ToJson,
)
from agnette.agl.ir.parse_plans import ParseNode
from agnette.agl.ir.program import (
    ExecutableProgram,
    ExternFunctionBody,
    FunctionDescriptor,
    IrFunctionBody,
    NominalDescriptor,
    ValueDescriptors,
    nominal_conforms,
)
from agnette.agl.ir.static_keys import FunctionParamKey, FunctionParamSlot, StaticBindingKey
from agnette.agl.ir.type_terms import (
    NominalWorld,
    ScalarKind,
    ScalarTerm,
    render_term,
    substitute_params,
)
from agnette.agl.modules.ids import STD_CONFIG_ID, STD_ENV_ID, ModuleId
from agnette.agl.runtime.agents import AgentFn
from agnette.agl.runtime.codec import OutputSource, ParseResult, parse_contract_output
from agnette.agl.runtime.convert import DefaultResolver
from agnette.agl.runtime.descriptors import (
    DescriptorComposer,
    EncodePlans,
    NoWireFormError,
    TermDescriptors,
)
from agnette.agl.runtime.engine_config import (
    EngineRangeError,
    engine_default_settings,
    restamp_engine_setting,
    timeout_seconds,
    timeout_value,
    validate_engine_value,
)
from agnette.agl.runtime.externs import (
    AglCallableProxy,
    ExternCallWindow,
    ExternRegistry,
    active_call_location,
)
from agnette.agl.runtime.host_session import HostSession
from agnette.agl.runtime.messages import invalid_value_message
from agnette.agl.runtime.option import none_value, option_text, some_value
from agnette.agl.runtime.processes import ProcessInfo
from agnette.agl.runtime.render import render_key_value_syntax, render_value
from agnette.agl.runtime.serialize import (
    AglNonDataValue,
    dumps_exact,
    encode_scalar,
    report_exception_fields,
)
from agnette.agl.runtime.sessions import AgentDispatcherSessionHost
from agnette.agl.runtime.slot_reading import PlanCursor, ReadValue, RefusedText, SlotEncoder
from agnette.agl.runtime.trace import TraceStore, noop_trace
from agnette.agl.semantics.arithmetic import (
    AglArithmeticSignal,
    arithmetic_signal_raise,
    int_to_decimal,
    signal_kind_for,
)
from agnette.agl.semantics.copying import deep_copy_value, shallow_copy_value
from agnette.agl.semantics.cycles import AglCyclicValue, cyclic_value_raise
from agnette.agl.semantics.exceptions import (
    NOTHING_SHOWN,
    AglRaise,
    ShownException,
    exception_message,
)
from agnette.agl.semantics.exceptions import make_builtin_exception as _make_exc_value
from agnette.agl.semantics.values import (
    DERIVED_CANDIDATES_SLOT,
    DERIVED_PAYLOAD_SLOT,
    UNIT_VALUE,
    ArrayValue,
    BoolValue,
    Cell,
    ConstructorValue,
    DecimalValue,
    DescriptorValue,
    DictValue,
    ExceptionValue,
    Frame,
    FunctionValue,
    IntValue,
    IrClosureValue,
    IteratorValue,
    JsonValue,
    ParseScopeValue,
    RecordValue,
    Slot,
    TextValue,
    TraitValue,
    TypeTermValue,
    Value,
)
from agnette.config.engine_keys import (
    HOST_CONSUMED_ENGINE_KEYS,
    RUNTIME_LIVE_ENGINE_KEYS,
    TRACE_ENGINE_KEYS,
    trace_write_implies_enabled,
)
from agnette.core.heap import resume_collection
from agnette.core.process import TERMINATIONS
from agnette.util.decimal import AGL_DECIMAL_CONTEXT, integral_to_int
from agnette.util.recursion import raised_recursion_limit
from agnette.util.text import bounded, matching_candidates

if TYPE_CHECKING:
    from agnette.agent.spec_defaults import AgentSpecResolver
    from agnette.agl.runtime.engine_config import AgentSandboxResolver
    from agnette.agl.runtime.host_settings import HostSettingsReconfigurer
    from agnette.agl.runtime.sessions import SessionHost
    from agnette.sandbox.prepare import SandboxContext

__all__ = [
    "HostConfigurationError",
    "MissingBuiltinVarSeedError",
    "IrInterpreter",
    "default_field_resolver",
    "lazy_interpreter",
    "resolver_over_interpreter",
]


_ArgT = TypeVar("_ArgT")
_Read = TypeVar("_Read")


def _debug_setting(settings: Mapping[str, Value]) -> bool:
    return cast(BoolValue, settings["debug"]).value


def _conversion_label(source_label: str, target_label: str) -> str:
    """Name a conversion in a cast failure message: ``'text' to 'int'``."""
    return f"'{source_label}' to '{target_label}'"


class HostConfigurationError(Exception):
    """A host-backed value cannot be materialized as a valid AgL binding.

    The evaluator raises this for a malformed startup ``agent``; a read of a
    non-engine ``builtin var`` with neither a host seed nor a declared default
    raises the :class:`MissingBuiltinVarSeedError` subclass. Pipeline hosts
    translate it to an ordinary language diagnostic rather than leaking a Python
    implementation exception. ``span`` is the read it failed at, when it has one.
    """

    span: Location | None = None


class _PendingInitializerDuringReport(Exception):
    """An exception report cannot initialize a later REPL declaration."""


class MissingBuiltinVarSeedError(HostConfigurationError):
    """A non-engine host-backed binding was read without a value source."""

    def __init__(self, key: BuiltinVarKey) -> None:
        module_id, scope_path, name = key
        scoped_name = "::".join((*scope_path, name))
        super().__init__(
            f"builtin var '{module_id.path_str()}::{scoped_name}' has no value: "
            "the host did not seed it and its declaration has no default"
        )


# Memos for :func:`_literal_key_value`, keyed by the frozen, hashable case key:
# one for an int subject, one for every other subject.
_LITERAL_KEY_VALUES: dict[IrLiteralCaseKey, Value] = {}
_INT_SUBJECT_LITERAL_KEY_VALUES: dict[IrLiteralCaseKey, Value] = {}


def _literal_key_value(key: IrLiteralCaseKey, *, int_subject: bool) -> Value:
    """Materialize the runtime value represented by one typeless scalar key.

    An integral numeric key tested against an int subject materializes as an
    ``IntValue``, so dispatch compares two ints rather than a mixed pair.
    Memoized on *key*: a literal case arm always materializes the same immutable
    ``Value``, so the hot case-dispatch path reuses one instance instead of
    reallocating per arm per evaluation.
    """
    memo = _INT_SUBJECT_LITERAL_KEY_VALUES if int_subject else _LITERAL_KEY_VALUES
    cached = memo.get(key)
    if cached is not None:
        return cached
    value = _make_literal_key_value(key, int_subject=int_subject)
    memo[key] = value
    return value


def _make_literal_key_value(key: IrLiteralCaseKey, *, int_subject: bool) -> Value:
    """Build the runtime value for one typeless scalar key (uncached)."""
    if key.kind is IrLiteralKind.NUMERIC:
        number = cast(decimal.Decimal, key.scalar_value)
        if int_subject and number == number.to_integral_value():
            return IntValue(integral_to_int(number))
        return DecimalValue(number)
    if key.kind is IrLiteralKind.BOOL:
        return BoolValue(cast(bool, key.scalar_value))
    if key.kind is IrLiteralKind.TEXT:
        return TextValue(cast(str, key.scalar_value))
    return JsonValue(None)


# The tree-walking evaluator descends through several Python stack frames per AgL
# call, so Python's own recursion limit — not the AgL call-depth guard — is what
# a deep recursion hits first at the default ceiling.  Before running, ``run()``
# raises Python's limit so the AgL guard (``max_call_depth``) trips first and its
# ``RecursionError`` stays catchable.  This budget is a generous upper bound on
# the Python frames one AgL call spans; ``_MAX_PYTHON_RECURSION_LIMIT`` caps how
# high the limit is pushed, beyond which a genuine Python ``RecursionError`` is
# converted to a catchable AgL ``RecursionError`` instead of escaping as a crash.
_PYTHON_FRAMES_PER_AGL_CALL = 80
_BASE_RECURSION_HEADROOM = 4000
_MAX_PYTHON_RECURSION_LIMIT = 1_000_000


# Host terminations: ``std/os::exit`` and SIGTERM/SIGHUP (``SystemExit``), and Ctrl-C
# (``KeyboardInterrupt``, including an interrupted agent call's ``AgentCancelled``).
# A ``finally`` body runs on them, and they take precedence over any raise it makes.
_HOST_TERMINATIONS = (KeyboardInterrupt, SystemExit)

#: Keys a missing-key message lists at most, and the characters it quotes of each.
_LISTED_KEYS = 12
_LISTED_KEY_LENGTH = 60

_TEXT_TERM = ScalarTerm(ScalarKind.TEXT)


class CastFacts(NamedTuple):
    """The labels and source rendering a failed cast reports."""

    source_label: str
    target_label: str
    raw: str


#: The field of a ``Parse`` trait value naming what it reads (``IrParseValue``); no member
#: of the trait can have the name.
_PARSE_TARGET_SLOT = "$target"
#: The field present in a ``Parse`` trait value that reads no nested string.
_PARSE_NO_STRINGS_SLOT = "$no-strings"


def _unchanged(value: Value) -> Value:
    return value


@dataclass(frozen=True, slots=True, eq=False)
class _ParseDefinition:
    """One parse definition as a plan cursor follows it, in *scope* if it has captures."""

    interpreter: IrInterpreter
    symbol: SymbolId
    scope: ParseScopeValue | None
    origin: Value | None
    location: Location | None

    @property
    def node(self) -> ParseNode | None:
        return self.interpreter._program.parse_definitions[self.symbol].node

    def ref(self, index: int) -> _ParseDefinition:
        refs = self.interpreter._program.parse_definitions[self.symbol].refs
        return replace(self, symbol=refs[index])

    def slot(self) -> _ParseSlotReader:
        return _ParseSlotReader(self)


@dataclass(frozen=True, slots=True, eq=False)
class _ParseSlotReader:
    """Reads one slot of a parse plan by its ``Parse`` value (see ``runtime.slot_reading``).

    The value and the slot's descriptor are built only once needed: a descriptor holds all
    the types it reaches, so building one for every slot passed is quadratic in them.
    """

    definition: _ParseDefinition

    def reads_strings(self) -> bool:
        interpreter, at = self.definition.interpreter, self.definition
        value = interpreter._program.parse_definitions[at.symbol].value
        if isinstance(value, IrParseValue):
            return value.reads_strings
        # A given's value says so itself.
        given = interpreter._parse_component(at.symbol, at.scope)
        return _PARSE_NO_STRINGS_SLOT not in given.fields

    def read(
        self,
        text: str,
        derived_text: str | None = None,
        *,
        derive: bool = True,
        wrap_cursor: Callable[[PlanCursor | None], PlanCursor | None] | None = None,
    ) -> object:
        interpreter, at = self.definition.interpreter, self.definition
        value = interpreter._parse_component(at.symbol, at.scope)
        descriptor = self._target(value).descriptor
        if derived_text is None and descriptor.term == ScalarTerm(ScalarKind.JSON):
            derived_text = dumps_exact(text, indent=None)

        def encode(value: Value) -> ReadValue:
            return ReadValue(value, interpreter.encode_slot(value, descriptor))

        try:
            return interpreter.read_parse(
                value, text, at.origin, at.location, encode, derived_text, derive, wrap_cursor
            )
        except AglFinalCastConversion:
            raise
        except AglCastConversion as refused:
            # Then the text itself, as the JSON string it is.
            return RefusedText(text, refused.message)

    def structure(self) -> PlanCursor | None:
        interpreter, at = self.definition.interpreter, self.definition
        if isinstance(interpreter._program.parse_definitions[at.symbol].value, IrParseValue):
            # A value built here reads by this very definition.
            return PlanCursor.at(at, at.node)
        value = interpreter._parse_component(at.symbol, at.scope)
        return interpreter._plan_cursor(self._target(value), at.origin, at.location)

    def _target(self, value: TraitValue) -> DescriptorValue:
        """What *value* reads; the slot's type where it has no derived reading of its own."""
        target = value.fields[_PARSE_TARGET_SLOT]
        if isinstance(target, DescriptorValue):
            return target
        at = self.definition
        descriptor = at.interpreter._program.parse_definitions[at.symbol].descriptor
        assert descriptor is not None
        described = (
            at.interpreter._eval(descriptor)
            if at.scope is None
            else at.interpreter._eval_expr_in_frame(descriptor, at.scope.frame)
        )
        return cast(DescriptorValue, described)


# ---------------------------------------------------------------------------
# Internal loop-control signals (not AglRaise — bypass IrTry catch handlers)
# ---------------------------------------------------------------------------


class _BreakSignal(Exception):
    """Raised by ``IrBreak`` evaluation; caught only by the enclosing ``IrLoop``.

    Propagates through ``IrTry`` bodies unchanged because those catch only
    ``AglRaise``.  This ensures a ``break`` inside a ``try`` block exits the
    loop, not the ``try``.
    """


class _ContinueSignal(Exception):
    """Raised by ``IrContinue`` evaluation; caught only by the enclosing ``IrLoop``.

    Propagates through ``IrTry`` bodies unchanged.
    """


class _ReturnSignal(Exception):
    """Raised by ``IrReturn`` evaluation; caught at the function-call boundary."""

    def __init__(self, value: Value) -> None:
        super().__init__()
        self.value = value


# ---------------------------------------------------------------------------
# Coercion helper — module-level for test access
# ---------------------------------------------------------------------------


def _apply_coercion(value: Value, coercion: Coercion) -> Value:
    """Apply a resolved ``Coercion`` to *value* and return the result.

    Switches on the closed ``Coercion`` union — no runtime type
    sniffing of *value*; the coercion op is pre-resolved by the lowerer.
    Every coercion is a scalar leaf conversion; neither arm rebuilds a
    structure. In particular ``ToJson`` is only ever compiled for a scalar
    source (see ``lower.coercions.compile_coercion``) — a container literal
    typed ``json`` lowers to ``IrMakeJsonArray``/``IrMakeJsonObject`` instead,
    so ``value`` here is never already a ``JsonValue``, an ``ArrayValue``, or
    a ``DictValue``.
    """
    match coercion:
        case IntToDecimal(operation=operation):
            return DecimalValue(int_to_decimal(cast(IntValue, value).value, operation))

        case ToJson():
            return JsonValue(encode_scalar(value))

        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


# ---------------------------------------------------------------------------
# IrInterpreter
# ---------------------------------------------------------------------------


class IrInterpreter:
    """Evaluates an ``ExecutableProgram`` using the frame/cell model.

    Every module's initializers run in one shared root frame (``frames[0]``, the REPL
    base frame when given); function calls and closures push call frames, loop
    iterations none.

    ``run()`` executes initializers in link order, resolving forward binding reads
    on demand, and returns the entry module's public non-function bindings. A
    synthetic inline ``main`` also contributes its direct public bindings.

    A supplied *host* shares services across runs and stays with its owner.
    Otherwise this interpreter builds and closes its own host session.
    """

    DEFAULT_MAX_CALL_DEPTH: int = 256

    def __init__(
        self,
        program: ExecutableProgram,
        *,
        trace: TraceStore | None = None,
        max_call_depth: int = DEFAULT_MAX_CALL_DEPTH,
        agent_dispatcher: AgentFn | None = None,
        session_host: "SessionHost | None" = None,
        get_sandbox_context: "Callable[[], SandboxContext] | None" = None,
        resolve_agent_spec: "AgentSpecResolver | None" = None,
        resolve_agent_sandbox: "AgentSandboxResolver | None" = None,
        strict_json: bool = False,
        echo_agent_output: bool = False,
        shell_exec_timeout: float | None = None,
        base_frame: Frame | None = None,
        extern_registry: ExternRegistry | None = None,
        host_reconfigurer: "HostSettingsReconfigurer | None" = None,
        builtin_host_settings: Mapping[str | BuiltinVarKey, Value] | None = None,
        param_seeds: Mapping[StaticBindingKey, Value] | None = None,
        function_param_seeds: Mapping[FunctionParamKey, Value]
        | Mapping[FunctionParamSlot, Value]
        | None = None,
        process_environment: Mapping[str, str] | None = None,
        host: HostSession | None = None,
    ) -> None:
        self._handled: list[AglRaise] = []
        self._program = program
        self._trait_nominals = frozenset(
            nominal for nominal, descriptor in program.nominals.items() if descriptor.is_trait
        )
        self._standard_library_sources = frozenset(
            source_id for source_id, source in program.sources.items() if source.is_standard_library
        )
        self._descriptors = ValueDescriptors.from_program(program)
        self._nominal_world = NominalWorld(program.nominal_shapes, program.nominal_facts)
        # Memos of type terms and generic casts.
        self._descriptor_terms: dict[TypeDescriptor, TypeTermValue] = {}
        self._type_terms: dict[tuple[object, ...], TypeTermValue] = {}
        self._cast_plans: dict[tuple[TypeTermValue, TypeTermValue], CastPlan] = {}
        self._encode_plans = EncodePlans(program.nominal_shapes)
        self._term_descriptors = TermDescriptors(program.nominal_shapes)
        self._slot_encoder = SlotEncoder(program.nominal_shapes)
        # The built values of the program's parse definitions, by definition identity.
        self._parse_values: dict[int, tuple[IrParseDefinition, TraitValue]] = {}
        self._derived_evidence: dict[NominalId, TraitValue] = {}
        self._descriptor_composer = DescriptorComposer(
            program.descriptor_templates, program.nominal_shapes
        )
        self._frames: list[Frame] = [base_frame if base_frame is not None else {}]
        self._forbid_pending_initializers = False
        self.module_initializer_values: dict[ModuleId, list[Value]] = {}
        self.module_completed_initializer_indices: dict[ModuleId, set[int]] = {}
        self._initializer_indices = {
            id(initializer): index
            for module in program.modules.values()
            for index, initializer in enumerate(module.initializers)
        }
        self._pending_bindings = {
            initializer.symbol: (module.module_id, initializer)
            for module in program.modules.values()
            for initializer in module.initializers
            if isinstance(initializer, IrBind)
        }
        self._active_initializers: set[int] = set()
        self._successful_initializers: set[int] = set()
        self._initializer_failures: dict[int, tuple[AglRaise, Location | None]] = {}
        self._synthetic_main_frame: Frame | None = None
        self._call_depth: int = 0
        self._current_module: ModuleId = program.entry_module
        self._call_sites: list[tuple[ModuleId, Location | None, bool]] = []
        self._trace: TraceStore = trace if trace is not None else noop_trace()
        self._echo_agent_output = echo_agent_output
        self._max_call_depth: int = max_call_depth
        assert host is None or session_host is None
        self._owns_host = host is None
        self._builtin_host_settings: dict[str, Value] = {}
        self._host = (
            host
            if host is not None
            else HostSession(
                session_host
                if session_host is not None
                else AgentDispatcherSessionHost(agent_dispatcher),
                fallback_debug=partial(_debug_setting, self._builtin_host_settings),
            )
        )
        self._get_sandbox_context = get_sandbox_context
        if self._host.policy is not None:
            self._host.policy.bind(
                nominals=program.builtin_nominals,
                sources=program.sources,
                user_site=self._user_site,
                invoke=self._invoke_crossed_function,
            )
        self._resolve_agent_spec = resolve_agent_spec
        # Dropped by a source ``sandbox`` write, which outranks it from then on.
        self._resolve_agent_sandbox = resolve_agent_sandbox
        # Once the free-ask default session exists, its environment is fixed for
        # this process: skip evaluating and decoding ``environ`` on every later
        # free ask, only doing so while creating it. A forked child reopens the
        # default session, so it evaluates ``environ`` once more.
        self._default_session_opened = False
        self._default_session_pid = os.getpid()
        # Bootstrap the setting fields so declared defaults can be evaluated by
        # the ordinary, typeless evaluator. Constant defaults cannot read a
        # setting or invoke a host operation, so this temporary state is never
        # observable by their evaluation.
        self._strict_json = False
        self._timeout_setting = none_value(nominals=self._program.builtin_nominals)
        self._builtin_vars: dict[BuiltinVarKey, Value] = {}
        self._seeded_symbols: dict[SymbolId, Value] = {
            symbol: value
            for key, value in (param_seeds or {}).items()
            if (symbol := self._program.param_bindings.get(key)) is not None
        }
        self._seeded_defaults: dict[tuple[FunctionId, int], Value] = {
            slot: value
            for key, value in (function_param_seeds or {}).items()
            if (
                slot := key
                if isinstance(key, FunctionParamSlot)
                else self._program.function_param_bindings.get(key)
            )
            is not None
        }
        self._host_reconfigurer = host_reconfigurer
        self._install_function_closures()
        # The evaluator owns no default of its own: a register falls back to the ``builtin var``
        # declaration's initializer and then to the host runtime's value.
        defaults: dict[BuiltinVarKey, Value] = {
            builtin_var_key(STD_CONFIG_ID, (), key): value
            for key, value in engine_default_settings().items()
        }
        defaults.update(
            {
                self._builtin_var_key(key): self.evaluate_constant(value)
                for key, value in self._program.builtin_setting_defaults.items()
            }
        )
        seed: dict[BuiltinVarKey, Value] = {
            (builtin_var_key(STD_CONFIG_ID, (), key) if isinstance(key, str) else key): value
            for key, value in (builtin_host_settings or {}).items()
        }
        if process_environment is not None:
            environ_seed = self._process_environ_seed(process_environment)
            if environ_seed is not None:
                seed.setdefault(environ_seed[0], environ_seed[1])

        # Runtime-live settings use an explicit host seed when present.  Their
        # driver arguments are fallbacks: an absent false/None
        # must not suppress a declaration default.  Bootstrap through the same
        # effect path as a source write so host-invalid declared values become
        # normal AgL runtime errors.
        strict_key = builtin_var_key(STD_CONFIG_ID, (), "strict-json")
        strict_setting = seed.get(strict_key)
        if strict_setting is None:
            strict_default = cast(BoolValue, defaults[strict_key])
            strict_setting = BoolValue(strict_json or strict_default.value)
        self._apply_config_effect("strict-json", strict_setting)

        timeout_key = builtin_var_key(STD_CONFIG_ID, (), "timeout")
        timeout_setting = seed.get(timeout_key)
        if timeout_setting is None:
            timeout_setting = (
                timeout_value(shell_exec_timeout, nominals=self._program.builtin_nominals)
                if shell_exec_timeout is not None
                else defaults[timeout_key]
            )
        timeout_setting = cast(
            RecordValue,
            restamp_engine_setting(
                "timeout",
                timeout_setting,
                from_table=NO_BUILTIN_DECLARATIONS,
                to_table=self._program.builtin_nominals,
            ),
        )
        self._timeout_setting = timeout_setting
        self._apply_config_effect("timeout", timeout_setting)

        # Host-consumed registers use the host seed when one is provided and
        # otherwise the ``builtin var`` declaration's default. A key with
        # neither gets no register at all rather than a fabricated value;
        # a well-typed program never reads one that has no register (see
        # ``_load_builtin_setting``).
        effective = {**defaults, **seed}
        self._builtin_host_settings.update(
            {
                key: effective[builtin_var_key(STD_CONFIG_ID, (), key)]
                for key in HOST_CONSUMED_ENGINE_KEYS
                if builtin_var_key(STD_CONFIG_ID, (), key) in effective
            }
        )
        self._builtin_vars = {
            key: value for key, value in effective.items() if not is_engine_builtin_var_key(key)
        }
        agent_setting = self._builtin_host_settings.get("agent")
        if isinstance(agent_setting, RecordValue):
            agent_setting = cast(
                RecordValue,
                restamp_engine_setting(
                    "agent",
                    agent_setting,
                    from_table=NO_BUILTIN_DECLARATIONS,
                    to_table=self._program.builtin_nominals,
                ),
            )
            self._builtin_host_settings["agent"] = agent_setting
            self._check_agent_setting_dispatchable(agent_setting)
        # ``trace-file`` always has a declared default (unlike ``agent``),
        # so it is always present here.
        trace_file = cast(RecordValue, self._builtin_host_settings["trace-file"])
        self._builtin_host_settings["trace-file"] = restamp_engine_setting(
            "trace-file",
            trace_file,
            from_table=NO_BUILTIN_DECLARATIONS,
            to_table=self._program.builtin_nominals,
        )
        if self._host_reconfigurer is not None:
            self._reconfigure_host_service(self._host_reconfigurer)
        sandbox_setting = self._builtin_host_settings.get("sandbox")
        if isinstance(sandbox_setting, RecordValue):
            self._builtin_host_settings["sandbox"] = restamp_engine_setting(
                "sandbox",
                sandbox_setting,
                from_table=NO_BUILTIN_DECLARATIONS,
                to_table=self._program.builtin_nominals,
            )
        self._extern_registry: ExternRegistry = (
            extern_registry if extern_registry is not None else ExternRegistry()
        )
        self._extern_call_window_guard = ExternCallWindow()
        # Only this interpreter owns the helper; it must not own its caller back.
        self._effects = EffectHandlers(cast(IrInterpreter, proxy(self)))

    def _parse_host_output(
        self,
        raw: str,
        contract: TextContractRequest | JsonContractRequest,
        *,
        effective_strict: bool,
        source: OutputSource,
    ) -> ParseResult:
        """Parse *raw*, the output of *source*, per the non-unit contract request *contract*."""
        return parse_contract_output(
            raw,
            contract,
            effective_strict=effective_strict,
            source=source,
            default_resolver=self.default_for_field,
        )

    def report_unconsumed(self, info: ProcessInfo, problem: str) -> None:
        """Trace a forked child's failure that nobody consumed (a process host's reporter)."""
        self._trace.process_unconsumed(child_pid=info.pid, problem=problem)

    @property
    def _frame(self) -> Frame:
        return self._frames[-1]

    def _visible_slot(self, sym: SymbolId) -> Slot | None:
        """The slot of *sym* in the innermost frame holding it, ``None`` if none does.

        Kept out of ``_eval``: a closure over ``sym`` there would make every call
        allocate a cell for it.
        """
        for frame in reversed(self._frames):
            if sym in frame:
                return frame[sym]
        return None

    # ------------------------------------------------------------------
    # Post-run engine-setting accessors
    # ------------------------------------------------------------------

    @property
    def strict_json(self) -> bool:
        """Current strict-JSON setting (may have been updated by a ``builtin var`` write)."""
        return self._strict_json

    @property
    def timeout_setting(self) -> RecordValue:
        """Current ``Option[duration]`` timeout value, in reserved fallback identity.

        A host that persists this past the run that produced it (the REPL)
        needs it recognizable once this run's own compiled program is gone --
        see :func:`~agnette.agl.runtime.engine_config.restamp_engine_setting`.
        """
        return cast(
            RecordValue,
            restamp_engine_setting(
                "timeout",
                self._timeout_setting,
                from_table=self._program.builtin_nominals,
                to_table=NO_BUILTIN_DECLARATIONS,
            ),
        )

    @property
    def debug(self) -> bool:
        """Current ``debug`` setting (may have been updated by a ``builtin var`` write)."""
        return _debug_setting(self._builtin_host_settings)

    @property
    def resolve_agent_sandbox(self) -> "AgentSandboxResolver | None":
        """The configured ``[agent]`` sandbox resolver, until a source ``sandbox`` write."""
        return self._resolve_agent_sandbox

    @property
    def builtin_vars(self) -> dict[BuiltinVarKey, Value]:
        """Current non-engine host-backed bindings for incremental hosts."""
        return dict(self._builtin_vars)

    @property
    def builtin_host_settings(self) -> dict[str, Value]:
        """Current host-consumed register values, in reserved fallback identity.

        A snapshot of the registers backing the host-consumed ``builtin var``
        engine settings, reflecting any writes made during the run.  A key
        with neither a host seed nor a declared default is absent.  Hosts that
        persist settings across runs (the REPL) read this back after a run to
        seed the next one; an enum-backed value (``Option``/``Agent``/``AgentSandbox``) is
        already restamped onto the reserved fallback identity, so such a host
        needs no program-specific nominal table of its own -- see
        :func:`~agnette.agl.runtime.engine_config.restamp_engine_setting`.
        """
        return {
            key: restamp_engine_setting(
                key,
                value,
                from_table=self._program.builtin_nominals,
                to_table=NO_BUILTIN_DECLARATIONS,
            )
            for key, value in self._builtin_host_settings.items()
        }

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _index_failure(self, err: AglIndexOutOfRange | AglMissingKey) -> AglRaise:
        """Convert an index/key sentinel into an ``AglRaise`` with the appropriate fields.

        Centralises the identical sentinel-wrapping sites (the ``IrIndex`` and
        ``IrIndexSet`` handlers) so the exception message and field shapes are
        defined exactly once.
        """
        match err:
            case AglIndexOutOfRange():
                return AglRaise(
                    _make_exc_value(
                        "IndexError",
                        str(err),
                        nominals=self._program.builtin_nominals,
                        fields={
                            "index": IntValue(err.index),
                            "length": IntValue(err.length),
                        },
                    ),
                )
            case AglMissingKey():
                rendered_key = render_key_value_syntax(err.key, self._descriptors)
                return AglRaise(
                    _make_exc_value(
                        "KeyError",
                        f"Dict key {rendered_key} is missing{self._listed_keys(err.container)}",
                        nominals=self._program.builtin_nominals,
                        fields={"key": TextValue(rendered_key)},
                    ),
                )
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _listed_keys(self, container: DictValue) -> str:
        """The clause naming the keys a small dict has, empty for a large one."""
        if len(container) > _LISTED_KEYS:
            return ""
        keys = ", ".join(
            bounded(render_key_value_syntax(key, self._descriptors), limit=_LISTED_KEY_LENGTH)
            for key, _value in container.items()
        )
        return f"; the dict has {keys}" if keys else "; the dict is empty"

    def _duplicate_key_failure(self, key: Value) -> AglRaise:
        """Build the ``AglRaise`` for a dict literal key computed twice at runtime."""
        rendered_key = render_key_value_syntax(key, self._descriptors)
        return AglRaise(
            _make_exc_value(
                "DuplicateKeyError",
                f"Duplicate dict key {rendered_key}",
                nominals=self._program.builtin_nominals,
                fields={"key": TextValue(rendered_key)},
            ),
        )

    def _cyclic_failure(self) -> AglRaise:
        """Convert a detected reference cycle into an ``AglRaise(CyclicValueError)``.

        Mirrors ``_index_failure``: centralizes the sentinel-to-exception
        conversion so every ``render``/``as json``/coercion site that can
        reach a cyclic value raises identical exception fields.
        """
        return cyclic_value_raise(nominals=self._program.builtin_nominals)

    def _arithmetic_failure(self, exc: AglArithmeticSignal) -> AglRaise:
        """Convert a trapped ``decimal`` signal into an ``AglRaise(ArithmeticError)``.

        Mirrors ``_cyclic_failure``: centralizes the sentinel-to-exception
        conversion so every arithmetic, negation, and conversion site that can
        hit a decimal overflow or invalid operation raises identical
        exception fields.
        """
        return arithmetic_signal_raise(exc, nominals=self._program.builtin_nominals)

    def run_completions(self, complete: TraitValue, prefix: str) -> list[str]:
        """Return the candidates the ``Complete`` value *complete* offers for *prefix*."""
        found = cast(ArrayValue, self._completions(complete, TextValue(prefix), None))
        return [cast(TextValue, candidate).value for candidate in found.elements]

    def _completions(
        self, complete: TraitValue, prefix: TextValue, location: Location | None
    ) -> Value:
        """Return ``completions(prefix)`` of the ``Complete`` value *complete*."""
        member = complete.fields.get("completions")
        if member is not None:
            return self._invoke_crossed_function(cast(FunctionValue, member), (prefix,), location)
        from agnette.agl.semantics.completion import optional_candidates

        candidates = cast(ArrayValue, complete.fields[DERIVED_CANDIDATES_SLOT])
        own = tuple(cast(TextValue, candidate).value for candidate in candidates.elements)
        payload = cast("TraitValue | None", complete.fields.get(DERIVED_PAYLOAD_SLOT))
        if payload is None:
            offered = matching_candidates(own, prefix.value)
        else:
            value: list[str] | None = None
            if DERIVED_PAYLOAD_SLOT not in payload.fields:
                found = cast(ArrayValue, self._completions(payload, prefix, location))
                value = [cast(TextValue, candidate).value for candidate in found.elements]
            offered = optional_candidates(value, own, prefix.value)
        return ArrayValue([TextValue(candidate) for candidate in offered])

    def _render(
        self,
        value: Value,
        evidence: IrExpr | None,
        location: Location | None,
        *,
        pretty: bool = False,
        quote_strings: bool = False,
    ) -> str:
        """Render a value by *evidence*; a cycle raises ``AglCyclicValue``."""
        selected = None if evidence is None else cast(TraitValue, self._eval(evidence))
        return self._render_selected(value, selected, location, pretty, quote_strings)

    def _render_selected(
        self,
        value: Value,
        evidence: TraitValue | None,
        location: Location | None,
        pretty: bool,
        quote_strings: bool,
    ) -> str:
        if evidence is None and self._program.exception_shows is None:
            return render_value(
                value, self._descriptors, pretty=pretty, quote_strings=quote_strings
            )
        return self._show_renderer().render(
            value, evidence, location, pretty=pretty, quote_strings=quote_strings
        )

    def _show_renderer(self) -> ShowRenderer:
        """A renderer of this program's values.

        Built per use: a stored one would tie the interpreter into a reference cycle.
        """
        return ShowRenderer(
            self._descriptors,
            self._program.exception_shows,
            load=self._load_instance,
            evaluate=self._eval,
            invoke=self._invoke_crossed_function,
        )

    def _load_instance(self, symbol: SymbolId) -> Value:
        """Read the binding of an instance, a module binding."""
        root = self._frames[0]
        if symbol not in root:
            self._initialize_pending_binding(symbol)
        return cast(Value, root[symbol])

    def show_for_host(
        self,
        value: Value,
        evidence: IrExpr | None,
        *,
        type_label: str,
        pretty: bool = False,
        quote_strings: bool = False,
    ) -> str:
        """Render *value* by *evidence* for a host message, outside a run.

        ``<type_label>`` stands for a value whose ``show`` fails. A cycle in the
        derived structure raises ``AglCyclicValue``.
        """
        return self._shown_outside_run(
            type_label,
            lambda: self._render(value, evidence, None, pretty=pretty, quote_strings=quote_strings),
        )

    def show_field_for_host(
        self, record: RecordValue, name: str, evidence: IrExpr, *, type_label: str
    ) -> str:
        """As :meth:`show_for_host`, of field *name* of *record* shown by the derived
        *evidence*.
        """

        def render() -> str:
            renderer = self._show_renderer()
            shown = renderer.field_evidence(cast(TraitValue, self._eval(evidence)), record, name)
            return renderer.render(record.fields[name], shown, None)

        return self._shown_outside_run(type_label, render)

    def _shown_outside_run(self, type_label: str, render: Callable[[], str]) -> str:
        with self.evaluating(own=False):
            text, _ = self._or_opaque(type_label, render)
        return text

    def _or_opaque(self, type_label: str, render: Callable[[], str]) -> tuple[str, bool]:
        """The text *render* gives, else ``<type_label>``, never the raw value.

        A ``show`` that raises, exits or is interrupted fails; also says whether an
        interrupt ended it. A termination signal propagates.
        """
        try:
            return render(), False
        except TERMINATIONS:
            raise
        except (
            AglRaise,
            RecursionError,
            HostConfigurationError,
            SystemExit,
            _PendingInitializerDuringReport,
        ):
            return f"<{type_label}>", False
        except KeyboardInterrupt:
            return f"<{type_label}>", True

    def _shown_by_own(self, exc: ExceptionValue) -> str | None:
        """The text of *exc* by its own ``Show`` instance, ``None`` if it has none."""
        shows = self._program.exception_shows
        if shows is None or (own := shows.own.get(exc.nominal)) is None:
            return None
        label = self._program.nominals[exc.nominal].display_name
        text, _ = self._or_opaque(label, partial(self._render, exc, own, None))
        return text

    def _shown_exception(self, exc: ExceptionValue) -> ShownException:
        """What custom ``Show`` instances make of the uncaught *exc*.

        After an interrupt or a termination signal no further ``show`` runs: what is
        left is named by its type.
        """
        shows = self._program.exception_shows
        if shows is None:
            return NOTHING_SHOWN
        try:
            if (text := self._shown_by_own(exc)) is not None:
                return ShownException(text=text)
        except TERMINATIONS as signalled:
            label = self._program.nominals[exc.nominal].display_name
            return ShownException(text=f"<{label}>", termination=signalled)
        fields: dict[str, str] = {}
        interrupted = False
        termination: BaseException | None = None
        for name, value in exc.fields.items():
            label = shows.labels[exc.nominal][name]
            if interrupted:
                fields[name] = f"<{label}>"
                continue
            renderer = self._show_renderer()

            def render_field() -> str:
                try:
                    return renderer.render_field(exc.nominal, name, value)
                except (AglRaise, _PendingInitializerDuringReport):
                    renderer.ran = True
                    raise

            try:
                text, interrupted = self._or_opaque(label, render_field)
            except AglCyclicValue:
                continue
            except TERMINATIONS as signalled:
                text, interrupted, termination = f"<{label}>", True, signalled
            if renderer.ran:
                fields[name] = text
        return ShownException(fields=fields, termination=termination)

    def _render_or_raise(
        self,
        value: Value,
        evidence: IrExpr | None,
        location: Location,
        *,
        pretty: bool = False,
        quote_strings: bool = False,
    ) -> str:
        """Render a value, converting the rendering-cycle sentinel."""
        try:
            return self._render(
                value, evidence, location, pretty=pretty, quote_strings=quote_strings
            )
        except AglCyclicValue:
            raise self._cyclic_failure()

    def _eval_conversion(self, node: IrConvert | IrDecode) -> Value:
        """Evaluate a cast to a statically known kind of target, or a derived ``parse``."""
        if isinstance(node, IrConvert):
            source_value = self._eval(node.value)
            target_label = node.target_label
            convert = partial(
                run_convert,
                node,
                source_value,
                self._descriptors,
                default_resolver=self.default_for_field,
                render=partial(
                    self._render_cast,
                    evidence=node.evidence,
                    location=node.location,
                    failure_mode=node.failure_mode,
                ),
            )
        else:
            source_value, evaluated = self._eval_operands(
                node.failure_mode, node.value, node.descriptor
            )
            target = cast(DescriptorValue, evaluated).descriptor
            target_label = target.label
            convert = partial(
                run_decode,
                node,
                source_value,
                target,
                default_resolver=self.default_for_field,
            )

        def convert_data() -> Value:
            try:
                return convert()
            except AglNonDataValue as exc:
                # `as json` on a runtime exception subtype whose own
                # field has no JSON form fails like any other cast.
                raise AglCastConversion(str(exc)) from exc

        def facts() -> CastFacts:
            raw = self._cast_raw(source_value, node.source_label, node.evidence, node.location)
            return CastFacts(node.source_label, target_label, raw)

        return self._run_cast(node.failure_mode, convert_data, facts)

    def _render_cast(
        self,
        value: Value,
        evidence: IrExpr | None,
        location: Location | None,
        failure_mode: ConversionFailureMode,
    ) -> str:
        """Treat a failing Show as a failed optional cast, except refused effects."""
        try:
            return self._render(value, evidence, location)
        except AglRaise as raised:
            blocked = self._program.builtin_nominals.resolve("BlockedEffectError")
            if failure_mode is not ConversionFailureMode.RETURN_OPTION or nominal_conforms(
                self._program.nominals, raised.exc.nominal, (blocked,)
            ):
                raise
            raise AglCastConversion(exception_message(raised.exc)) from raised

    def _run_cast(
        self,
        failure_mode: ConversionFailureMode,
        convert: Callable[[], Value],
        facts: Callable[[], CastFacts],
    ) -> Value:
        """Run *convert*, mapping its failures per *failure_mode*.

        *facts* describes the cast, and is asked only when a failure is raised.
        """
        try:
            converted = convert()
        except AglCastConversion as exc:
            return self._on_cast_failure(failure_mode, exc.message, facts)
        except AglCyclicValue:
            # A conversion test reports a cycle as failure; ordinary
            # `as` still reports the catchable CyclicValueError.
            if failure_mode is ConversionFailureMode.RETURN_OPTION:
                return self._option_none()
            raise self._cyclic_failure()
        except AglArithmeticSignal as exc:
            # `as decimal` on an int too large for the pinned
            # context (``WIDEN_INT_TO_DECIMAL``) mirrors the cycle
            # case: a conversion test reports failure, ordinary `as`
            # raises the catchable ArithmeticError.
            if failure_mode is ConversionFailureMode.RETURN_OPTION:
                return self._option_none()
            raise self._arithmetic_failure(exc)
        if failure_mode is ConversionFailureMode.RETURN_OPTION:
            return self._option_some(converted)
        return converted

    def _eval_type_term(self, node: IrTypeTerm) -> TypeTermValue:
        """Evaluate a type term, composed once per node and leaves."""
        leaves = [self._eval_term(arg) for arg in node.args]
        key = (id(node), *leaves)
        value = self._type_terms.get(key)
        if value is None:
            value = self._type_terms[key] = TypeTermValue(
                substitute_params(node.term, tuple(leaf.term for leaf in leaves)),
                substitute_params(node.display, tuple(leaf.display for leaf in leaves)),
            )
        return value

    def _eval_term(self, operand: IrExpr) -> TypeTermValue:
        """Evaluate a type-term operand, which may be a descriptor, containing its term."""
        value = self._eval(operand)
        if isinstance(value, DescriptorValue):
            return self._descriptor_term(value.descriptor)
        return cast(TypeTermValue, value)

    def _descriptor_term(self, descriptor: TypeDescriptor) -> TypeTermValue:
        """Return the term value *descriptor* contains."""
        value = self._descriptor_terms.get(descriptor)
        if value is None:
            value = self._descriptor_terms[descriptor] = TypeTermValue(
                descriptor.term, descriptor.display
            )
            self._term_descriptors.add(descriptor)
        return value

    def _eval_generic_cast(self, node: IrGenericCast) -> Value:
        """Evaluate a cast planned by the actual source and target terms."""
        value = self._eval(node.value)
        source = self._eval_term(node.source)
        target = self._eval_term(node.target)
        plan = self._cast_plans.get((source, target))
        if plan is None:
            plan = self._cast_plans[source, target] = cast_plan(
                source.term, target.term, self._nominal_world
            )
        shapes = self._program.nominal_shapes

        def facts() -> CastFacts:
            return CastFacts(
                render_term(source.display, shapes),
                render_term(target.display, shapes),
                self._failed_raw(node, source, value),
            )

        def decode_json() -> Value:
            if not is_decodable(target.term, self._nominal_world):
                raise AglCastConversion("there is no such cast")
            return decode_wire(
                DecodeSource.JSON,
                value,
                self._term_descriptors.of(target.term, target.display),
                default_resolver=self.default_for_field,
            )

        def parse_text() -> Value:
            # A ``parse`` of its own reads any type; the derived reading only a ``Decodable``
            # one, and only where the plan reads ``text`` at all.
            derived = plan.action is CastAction.PARSE and is_decodable(
                target.term, self._nominal_world
            )
            if node.parse is not None:
                evidence = cast(TraitValue, self._eval(node.parse))
                if derived or "parse" in evidence.fields:
                    text = cast(TextValue, value).value
                    return self.run_parse(evidence, text, None, node.location)
            raise AglCastConversion("there is no such cast")

        def convert() -> Value:
            if source.term == _TEXT_TERM and plan.action in (CastAction.PARSE, CastAction.NONE):
                return parse_text()
            match plan.action:
                case CastAction.KEEP:
                    return value
                case CastAction.WIDEN:
                    return widen_int(value)
                case CastAction.NARROW:
                    return narrow_decimal(value, default_resolver=self.default_for_field)
                case CastAction.SHOW:
                    # ``text`` and its aliases are kept above, so their ``Show`` never runs.
                    return TextValue(
                        self._render_cast(value, node.show, node.location, node.failure_mode)
                    )
                case CastAction.DECODE:
                    return decode_json()
                case CastAction.ENCODE:
                    encode = self._encode_plans.of(source.term)
                    return run_encode(encode, value, self._descriptors)
                case CastAction.CHECK:
                    nominal = cast("RecordValue | ExceptionValue", value).nominal
                    if self._conforms(value, plan.nominals):
                        return value
                    found = self._program.nominals[nominal].display_name
                    raise AglCastConversion(f"the value is a '{found}'")
                case CastAction.NONE | CastAction.PARSE:  # ``PARSE`` reads ``text``, above.
                    raise AglCastConversion("there is no such cast")
                case _ as unreachable:  # pragma: no cover
                    assert_never(unreachable)

        return self._run_cast(node.failure_mode, convert, facts)

    def _failed_raw(self, node: IrGenericCast, source: TypeTermValue, value: Value) -> str:
        """The ``raw`` of a failed generic cast: a ``text`` source's text, else its rendering."""
        if source.term == _TEXT_TERM:
            return cast(TextValue, value).value
        label = render_term(source.display, self._program.nominal_shapes)
        return self._cast_raw(value, label, node.show, node.location)

    def _conforms(self, value: Value, nominals: tuple[NominalId, ...]) -> bool:
        """Whether *value*, a record or exception, is one of *nominals* or descends from one."""
        nominal = cast("RecordValue | ExceptionValue", value).nominal
        return nominal in nominals or (
            isinstance(value, ExceptionValue)
            and nominal_conforms(self._program.nominals, value.nominal, nominals)
        )

    def _parse_target_label(self, evidence: TraitValue) -> str:
        """Return the label of the type ``Parse`` *evidence* reads."""
        target = evidence.fields[_PARSE_TARGET_SLOT]
        if isinstance(target, DescriptorValue):
            return target.descriptor.label
        return cast(TextValue, target).value

    def _parse_component(self, symbol: SymbolId, scope: ParseScopeValue | None) -> TraitValue:
        """Return the ``Parse`` value of the parse definition *symbol*, built on first use: a
        definition of *scope* if it has captures.
        """
        definition = self._program.parse_definitions[symbol]
        assert definition.value is not None
        if definition.captures is None:
            # Keyed by the definition: a rolled-back REPL entry's symbols are reused.
            if (known := self._parse_values.get(id(definition))) is None:
                value = cast(TraitValue, self._eval(definition.value))
                known = self._parse_values[id(definition)] = definition, value
            return known[1]
        assert scope is not None
        if (built := scope.frame.get(symbol)) is None:
            built = scope.frame[symbol] = self._eval_expr_in_frame(definition.value, scope.frame)
        return cast(TraitValue, built)

    def run_parse(
        self,
        evidence: TraitValue,
        source: str,
        origin: Value | None = None,
        location: Location | None = None,
        derived_source: str | None = None,
        derive: bool = True,
        wrap_cursor: Callable[[PlanCursor | None], PlanCursor | None] | None = None,
    ) -> Value:
        """Read *source*, written where *origin* says, with the ``Parse`` value *evidence*.

        The one way ``parse`` is called, casts included. The value's own ``parse`` runs first.
        Where it raises, or the value has none, the derived reading of its ``Decodable`` type
        applies, to *derived_source* if given, unless not *derive*. Effect refusals propagate
        instead. *origin* is a ``ParseOrigin``, ``None`` for ``Program``.

        Raises ``AglCastConversion`` when no reading succeeds, an ``AglFinalCastConversion`` for a
        configured path that cannot be anchored, which has no derived reading.
        """
        return self.read_parse(
            evidence, source, origin, location, _unchanged, derived_source, derive, wrap_cursor
        )

    def read_parse(
        self,
        evidence: TraitValue,
        source: str,
        origin: Value | None,
        location: Location | None,
        finish: Callable[[Value], _Read],
        derived_source: str | None = None,
        derive: bool = True,
        wrap_cursor: Callable[[PlanCursor | None], PlanCursor | None] | None = None,
    ) -> _Read:
        """:meth:`run_parse`, giving what *finish* makes of the value read.

        A value *finish* raises ``AglCyclicValue`` on is a failed reading of the value's own
        ``parse``.
        """
        target = evidence.fields[_PARSE_TARGET_SLOT]
        planned = target if isinstance(target, DescriptorValue) else None
        nominals = self._program.builtin_nominals
        program_origin = nominals.resolve_member("ParseOrigin", "Program")
        reasons: list[str] = []
        parse = evidence.fields.get("parse")
        if parse is not None:
            try:
                return finish(
                    self._invoke_crossed_function(
                        cast(FunctionValue, parse),
                        (
                            TextValue(source),
                            origin or RecordValue(nominal=program_origin, fields={}),
                        ),
                        location,
                    )
                )
            except AglCyclicValue:
                reasons.append("its 'parse' returned a cyclic value")
            except AglRaise as raised:
                nominal = raised.exc.nominal
                if nominal_conforms(
                    self._program.nominals, nominal, (nominals.resolve("BlockedEffectError"),)
                ):
                    raise
                reason = exception_message(raised.exc)
                if (
                    isinstance(parse, IrClosureValue)
                    and self._program.functions[parse.function_id].module_id.segments
                    == ("std", "path")
                    and self._program.functions[parse.function_id].result_label == "path"
                    and isinstance(origin, RecordValue)
                    and origin.nominal == nominals.resolve_member("ParseOrigin", "Config")
                ):
                    # A derived text fallback would silently select a different file from cwd.
                    raise AglFinalCastConversion(reason) from raised
                reasons.append(
                    reason if reason.strip() else self._program.nominals[nominal].display_name
                )
        if planned is not None and derive:
            cursor = self._plan_cursor(planned, origin, location)
            if wrap_cursor is not None:
                cursor = wrap_cursor(cursor)
            try:
                return finish(
                    read_derived(
                        source if derived_source is None else derived_source,
                        planned.descriptor,
                        host=origin is not None
                        and cast(RecordValue, origin).nominal != program_origin,
                        default_resolver=self.default_for_field,
                        cursor=cursor,
                    )
                )
            except AglFinalCastConversion:
                raise
            except AglCastConversion as exc:
                if not reasons:
                    reasons.append(exc.message)
                elif not isinstance(planned.descriptor.term, ScalarTerm):
                    # A scalar's reading adds nothing to why its ``parse`` refused the text.
                    reasons.append(f"read as data: {exc.message}")
        if parse is None and planned is None:
            reasons.append("the type has no Parse instance and no JSON form")
        raise AglCastConversion("; ".join(reasons))

    def encode_slot(self, value: Value, descriptor: TypeDescriptor) -> object:
        """The JSON-native form of *value*, read at a slot of type *descriptor*."""
        return self._slot_encoder.encode(value, descriptor, self._descriptors)

    def reading_cursor(self, evidence: TraitValue, origin: Value) -> PlanCursor | None:
        """The cursor over the parse plan of what *evidence* reads, for data at *origin*."""
        target = cast(DescriptorValue, evidence.fields[_PARSE_TARGET_SLOT])
        return self._plan_cursor(target, origin, None)

    def _plan_cursor(
        self, target: DescriptorValue, origin: Value | None, location: Location | None
    ) -> PlanCursor | None:
        """The cursor over the parse plan of *target*, reading text written at *origin*."""
        if target.definition is None:
            return None
        root = _ParseDefinition(self, target.definition, target.scope, origin, location)
        return PlanCursor.at(root, root.node)

    def _eval_operands(
        self, failure_mode: ConversionFailureMode, value: IrExpr, evidence: IrExpr
    ) -> tuple[Value, Value]:
        """Evaluate a conversion's operand and evidence, returned in that order.

        A ``parse`` evaluates the evidence, which leads its arguments, first; a cast its operand.
        """
        if failure_mode is ConversionFailureMode.RAISE_VALUE_PARSE_ERROR:
            evaluated = self._eval(evidence)
            return self._eval(value), evaluated
        operand = self._eval(value)
        return operand, self._eval(evidence)

    def _eval_parse(self, node: IrParse) -> Value:
        value, operand = self._eval_operands(node.failure_mode, node.value, node.evidence)
        evidence = cast(TraitValue, operand)
        source = cast(TextValue, value).value
        origin = None if node.origin is None else self._eval(node.origin)

        def facts() -> CastFacts:
            label = self._parse_target_label(evidence)
            return CastFacts(node.source_label, label, source)

        return self._run_cast(
            node.failure_mode,
            partial(
                self.run_parse,
                evidence,
                source,
                origin,
                node.location,
            ),
            facts,
        )

    def _on_cast_failure(
        self, failure_mode: ConversionFailureMode, reason: str, facts: Callable[[], CastFacts]
    ) -> Value:
        """Handle a fallible-cast failure per the conversion failure mode."""
        match failure_mode:
            case ConversionFailureMode.RAISE_CAST_ERROR:
                raise self._cast_conversion_raise("CastError", reason, facts())
            case ConversionFailureMode.RAISE_VALUE_PARSE_ERROR:
                raise self._cast_conversion_raise("ValueParseError", reason, facts())
            case ConversionFailureMode.RETURN_OPTION:
                return self._option_none()
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _option_some(self, value: Value) -> Value:
        """Build the ``Option::Some`` an ``as?`` conversion evaluates to."""
        return some_value(value, nominals=self._program.builtin_nominals, declared=True)

    def _option_none(self) -> Value:
        """Build the ``Option::None`` a failed ``as?`` conversion evaluates to."""
        return none_value(nominals=self._program.builtin_nominals, declared=True)

    def _cast_conversion_raise(
        self, exception_name: str, reason: str, facts: CastFacts
    ) -> AglRaise:
        """Build the ``AglRaise`` for a failed cast-like conversion, by exception name.

        Shared by ``RAISE_CAST_ERROR`` (``CastError``) and
        ``RAISE_VALUE_PARSE_ERROR`` (``ValueParseError``): both exceptions carry
        the identical ``source-type``/``target-type``/``raw`` field shape, and a
        message naming the conversion before *reason*.
        """
        conversion = (
            f"cast {_conversion_label(facts.source_label, facts.target_label)}"
            if exception_name == "CastError"
            else f"parse '{facts.source_label}' as '{facts.target_label}'"
        )
        return AglRaise(
            _make_exc_value(
                exception_name,
                f"Cannot {conversion}: {reason}",
                nominals=self._program.builtin_nominals,
                fields={
                    "source-type": TextValue(facts.source_label),
                    "target-type": TextValue(facts.target_label),
                    "raw": TextValue(facts.raw),
                },
            ),
        )

    def _cast_raw(
        self, value: Value, source_label: str, evidence: IrExpr | None, location: Location
    ) -> str:
        """Render a failed cast's source without letting the rendering mask CastError."""
        try:
            return self._render(value, evidence, location)
        except AglCyclicValue:
            return "<cyclic value>"
        except TERMINATIONS:
            raise
        except (AglRaise, SystemExit):
            return f"<{source_label}>"

    def _get_closure_for(self, fn_id: FunctionId) -> IrClosureValue:
        """Look up a direct-call closure in its lexical evaluation frame."""
        desc = self._program.functions[fn_id]
        slot = self._visible_slot(desc.function_symbol)
        val = slot.value if isinstance(slot, Cell) else slot
        return cast(IrClosureValue, val)

    def _enter_call(
        self, module_id: ModuleId, location: Location | None, *, dispatcher: bool = False
    ) -> ModuleId:
        """Push *location* as this call's site and switch to *module_id*.

        Pairs with :meth:`_exit_call`, which callers invoke with this
        method's return value in a ``finally`` block — plain push/switch, no
        generator overhead, entered around a callee's default-argument
        resolution and body evaluation alike, so a default expression sees
        the same ``_current_module``/``_call_sites`` state its callee's body
        would (:meth:`_user_site`). *location* is this call's own
        site (in the caller's module, or ``None`` for a companion callback
        with no AgL call site of its own). A call made from a transparent frame
        has no site of its own: it stands for the call that entered it.
        *dispatcher* marks the callee as transparent.
        """
        site = None if self._in_dispatcher() else location
        self._call_sites.append((self._current_module, site, dispatcher))
        previous_module = self._current_module
        self._current_module = module_id
        return previous_module

    def _in_dispatcher(self) -> bool:
        """Whether the innermost active call is a transparent dispatcher."""
        return bool(self._call_sites) and self._call_sites[-1][2]

    def _exit_call(self, previous_module: ModuleId) -> None:
        """Undo the matching :meth:`_enter_call`: restore its module, pop its call site."""
        self._current_module = previous_module
        self._call_sites.pop()

    def _bind_and_invoke(
        self,
        desc: "FunctionDescriptor",
        body: IrExpr,
        closure_val: IrClosureValue,
        bound_values: list[Value],
        *,
        retain_frame: bool = False,
    ) -> Value:
        """Invoke *body* in a frame of *closure_val*'s captures plus bound parameters.

        Callers have already resolved arguments and entered *desc*'s call context
        (:meth:`_enter_call`). *retain_frame* keeps the frame as the synthetic ``main``
        frame.

        Function parameters are immutable in AgL (they can never be the target of an
        assignment), so they are bound by value — never boxed in a Cell.
        """
        call_frame: Frame = dict(closure_val.captures)
        for param, val in zip(desc.params, bound_values, strict=True):
            call_frame[param.symbol] = val

        self._frames.append(call_frame)
        counted = not desc.is_dispatcher
        self._call_depth += counted
        try:
            try:
                result = self._eval(body)
            except _ReturnSignal as signal:
                result = signal.value
        finally:
            self._call_depth -= counted
            if retain_frame:
                self._synthetic_main_frame = call_frame
            self._frames.pop()

        return result

    def _install_function_closures(self) -> None:
        """Pre-install every module's zero-capture function closures.

        Runs before bootstrap and preflight constants can call instance functions,
        and before any ordinary initializer can call an imported function.
        """
        for module in self._program.modules.values():
            for node in module.initializers:
                match node:
                    case IrBind(
                        symbol=sym,
                        value=IrMakeClosure(function_id=fn_id, captures=()) as closure_node,
                    ):
                        if self._program.functions[fn_id].function_symbol != sym:
                            continue
                        value = self._eval(closure_node)
                        self._frames[0][sym] = value
                        self.module_completed_initializer_indices.setdefault(
                            module.module_id, set()
                        ).add(self._initializer_indices[id(node)])
                    case _:
                        continue

    def _recursion_error(self, message: str | None = None) -> AglRaise:
        """Build the catchable AgL ``RecursionError`` for an exceeded call depth.

        Shared by the ``max_call_depth`` guard and the backstop that converts a
        Python ``RecursionError`` (raised when Python's own limit is hit before
        the guard) into the same catchable AgL exception.
        """
        return AglRaise(
            _make_exc_value(
                "RecursionError",
                message
                or "Evaluation is nested too deeply for the interpreter, "
                f"before the maximum call depth ({self._max_call_depth})",
                nominals=self._program.builtin_nominals,
                fields={
                    "limit": IntValue(self._max_call_depth),
                },
            )
        )

    def _matching_handler(
        self, pending: AglRaise, handlers: tuple[IrCatchHandler, ...]
    ) -> IrCatchHandler | None:
        """The first of *handlers* that catches *pending*, or ``None``."""
        nominal = pending.exc.nominal
        for handler in handlers:
            if (
                handler.nominal is None
                or handler.nominal == nominal
                or nominal_conforms(self._program.nominals, nominal, (handler.nominal,))
            ):
                return handler
        return None

    def _check_call_depth(self, desc: "FunctionDescriptor") -> None:
        """Raise ``RecursionError`` if entering *desc* would exceed the call depth.

        A dispatcher is not an activation: ``max_call_depth`` counts user functions.
        """
        if not desc.is_dispatcher and self._call_depth >= self._max_call_depth:
            raise self._recursion_error(
                f"Maximum call depth ({self._max_call_depth}) exceeded; check the recursion, "
                "or raise the limit with --max-call-depth or [exec] max-call-depth"
            )

    def _eval_expr_in_frame(self, expr: IrExpr, frame: Frame) -> Value:
        """Evaluate *expr* with *frame* pushed as the active frame."""
        self._frames.append(frame)
        try:
            return self._eval(expr)
        finally:
            self._frames.pop()

    def _eval_default_in_frame(self, param: "IrFunctionParam", frame: Frame) -> Value:
        """Evaluate an omitted argument's default expression in *frame*."""
        assert param.default is not None, "arg omitted but param has no default (lowerer bug)"
        return self._eval_expr_in_frame(param.default, frame)

    def _eval_constructor_default(
        self, descriptor: "NominalDescriptor", field_index: int, location: Location | None
    ) -> Value:
        """Evaluate an omitted constructor field's default expression.

        A field default is constant and captures nothing, so it evaluates in an empty frame.
        It runs in the declaring module's call context, entered like any other callee's
        (:meth:`_enter_call`), so trace spans attribute it correctly.
        """
        default = descriptor.field_defaults[field_index]
        assert default is not None, "omitted constructor field has no default (lowerer bug)"
        previous_module = self._enter_call(descriptor.module_id, location)
        try:
            return self._eval_expr_in_frame(default, {})
        finally:
            self._exit_call(previous_module)

    def default_for_field(self, nominal: NominalId, field_index: int) -> Value:
        """Evaluate one constructor field's default via its declaring nominal's own descriptor.

        The decode-time default-fill seam: ``runtime.convert.decode_value``'s
        ``default_resolver`` calls this to fill a record/enum-variant field a
        JSON or value-syntax decode source omitted, through the same per-field
        default evaluation an omitted constructor slot uses
        (:meth:`_eval_constructor_default`) against this program's real,
        fully-linked ``NominalDescriptor`` table.
        """
        return self._eval_constructor_default(self._program.nominals[nominal], field_index, None)

    def _eval_constructor_fields(
        self,
        nominal: NominalId,
        fields: "tuple[tuple[str, IrExpr | UseDefault], ...]",
        location: Location | None,
    ) -> dict[str, Value]:
        """Evaluate one record/exception construction's field slots.

        Shared by ``IrMakeRecord`` and ``IrMakeException``: a supplied slot
        evaluates in the current frame, an omitted (``UseDefault``) one
        through :meth:`_eval_constructor_default` against the constructed
        nominal's own descriptor. The descriptor is looked up only when a
        slot actually needs it, so a construction with every field supplied
        never requires its nominal to be registered in ``program.nominals``
        (some hand-built/reserved constructions are not).
        """
        return {
            fname: (
                self._eval_constructor_default(
                    self._program.nominals[nominal], fexpr.param_index, location
                )
                if isinstance(fexpr, UseDefault)
                else self._eval(fexpr)
            )
            for fname, fexpr in fields
        }

    def _extern_call_window(self) -> ContextManager[None]:
        """Open this interpreter's callback window for one extern invocation."""
        return self._extern_call_window_guard.active()

    def _make_extern_callable_proxy(self, function: FunctionValue) -> AglCallableProxy:
        """Wrap one AgL function value for a companion's synchronous callback."""

        def invoke(args: tuple[Value, ...]) -> Value:
            return self._invoke_crossed_function(function, args)

        return AglCallableProxy(
            arity=len(
                self._program.nominals[function.nominal].fields
                if isinstance(function, ConstructorValue)
                else self._program.functions[function.function_id].params
            ),
            function=function,
            require_active_window=self._extern_call_window_guard.require_active,
            invoke=invoke,
        )

    def _make_record(
        self, nominal: NominalId, fields: dict[str, Value]
    ) -> RecordValue | TraitValue:
        """Build the value of record descriptor *nominal*: a trait value for a trait's."""
        if nominal in self._trait_nominals:
            return TraitValue(nominal=nominal, fields=fields)
        return RecordValue(nominal=nominal, fields=fields)

    def _construct(
        self, constructor: ConstructorValue, values: Sequence[Value]
    ) -> RecordValue | TraitValue:
        """Build *constructor*'s record from its field values, in declaration order."""
        fields = self._program.nominals[constructor.nominal].fields
        return self._make_record(constructor.nominal, dict(zip(fields, values, strict=True)))

    def _invoke_crossed_function(
        self,
        function: FunctionValue,
        args: tuple[Value, ...],
        location: Location | None = None,
    ) -> Value:
        """Re-enter this interpreter to execute an AgL function value for the host.

        A constructor builds its record. A closure called this way has no AgL call
        site of its own -- it is not invoked through an ``IrCall`` node -- so it is
        entered at *location*, by default the enclosing active extern call's raw
        location (the outer call that handed the companion this closure, ``None``
        outside any active call). That location belongs to the module current during
        the call, so :meth:`_user_site` resolves it like any other call site.
        """
        if isinstance(function, ConstructorValue):
            return self._construct(function, args)
        desc = self._program.functions[function.function_id]
        site = location or active_call_location()
        match desc.impl:
            case ExternFunctionBody() as extern:
                return self._effects.eval_extern_call(desc.module_id, extern, args, location=site)
            case IrFunctionBody(body=body):
                self._check_call_depth(desc)
                previous_module = self._enter_call(
                    desc.module_id, site, dispatcher=desc.is_dispatcher
                )
                try:
                    return self._bind_and_invoke(desc, body, function, list(args))
                finally:
                    self._exit_call(previous_module)
            case other:  # pragma: no cover
                assert_never(other)

    def _in_standard_library(self, location: Location) -> bool:
        """Whether *location* lies in a ``std`` module (transparent for reported locations)."""
        return location.source_id in self._standard_library_sources

    def _user_site(self, location: Location | None) -> tuple[Location | None, ModuleId | None]:
        """Return the (innermost non-``std`` frame's location, its module) for *location*.

        Every user-facing location the evaluator reports -- an error's primary
        location, a trace record's span -- is the innermost frame that is not
        standard-library code: *location* itself (in the current module) when
        it is user code, else the nearest enclosing call site outside ``std``
        (other modules and packages are user code). A dispatcher is never that
        frame: its code and calls stand for the call that entered it. When the
        whole active chain is standard-library code,
        *location* is returned unchanged. The module is ``None`` exactly when
        the span is ``None``.
        """
        if (
            location is not None
            and not self._in_standard_library(location)
            and not self._in_dispatcher()
        ):
            return location, self._current_module
        unchanged = (location, self._current_module if location is not None else None)
        return next(
            (
                (site, owner_module)
                for owner_module, site, _ in reversed(self._call_sites)
                if site is not None and not self._in_standard_library(site)
            ),
            unchanged,
        )

    def _user_location(self, location: Location) -> Location:
        """Return the location a record or error for code at *location* is reported at."""
        resolved = self._user_site(location)[0]
        assert resolved is not None
        return resolved

    def _resolve_call_arguments(
        self,
        desc: "FunctionDescriptor",
        arguments: "tuple[object, ...]",
        eval_arg: "Callable[[_ArgT], Value]",
        frame: Frame,
        location: Location | None,
    ) -> list[Value]:
        """Bind in parameter order; defaults see captures and earlier bound parameters.

        Supplied arguments evaluate in the caller's unchanged frame and context;
        defaults run in the callee's call context. A host-seeded default is a fresh
        copy of its seed instead, looked up by value-parameter index (the declared
        parameter's position, after any leading evidence). Non-default operands have the
        type accepted by *eval_arg*, guaranteed by each caller's signature.
        """
        bound_values: list[Value] = []
        evidence = desc.impl.evidence_count
        for index, (param, arg) in enumerate(zip(desc.params, arguments, strict=True)):
            if isinstance(arg, UseDefault):
                seed = self._seeded_defaults.get((desc.function_id, index - evidence))
                if seed is not None:
                    val = deep_copy_value(seed)
                else:
                    previous_module = self._enter_call(desc.module_id, location)
                    try:
                        val = self._eval_default_in_frame(param, frame)
                    finally:
                        self._exit_call(previous_module)
            else:
                val = eval_arg(cast(_ArgT, arg))
            frame[param.symbol] = val
            bound_values.append(val)
        return bound_values

    def _resolve_defaults_and_invoke(
        self,
        desc: "FunctionDescriptor",
        body: IrExpr,
        closure_val: IrClosureValue,
        arguments: "tuple[object, ...]",
        eval_arg: "Callable[[_ArgT], Value]",
        *,
        location: Location | None,
        retain_frame: bool,
    ) -> Value:
        """Resolve arguments for a direct, indirect, or program-entry call, then invoke."""
        bound_values = self._resolve_call_arguments(
            desc, arguments, eval_arg, dict(closure_val.captures), location
        )
        previous_module = self._enter_call(desc.module_id, location, dispatcher=desc.is_dispatcher)
        try:
            return self._bind_and_invoke(
                desc, body, closure_val, bound_values, retain_frame=retain_frame
            )
        finally:
            self._exit_call(previous_module)

    def _execute_direct_call(
        self,
        fn_id: FunctionId,
        arguments: "tuple[IrExpr | UseDefault, ...]",
        location: Location | None,
    ) -> Value:
        """Execute a direct call to a named user function or an extern.

        An extern ``function_id`` skips the AgL body entirely and crosses
        into the companion Python module via the effects layer, mirroring
        the host-op dispatch pattern (no call-depth accounting — there is no
        AgL frame to recurse into).  Otherwise: depth check → single
        positional pass over *arguments*, evaluating each plain one in the
        caller frame and each ``UseDefault`` one against the callee's
        captures and earlier parameters (:meth:`_resolve_defaults_and_invoke`).
        """
        desc = self._program.functions[fn_id]
        match desc.impl:
            case ExternFunctionBody() as extern:
                extern_bound_values = self._resolve_call_arguments(
                    desc, arguments, self._eval, {}, location
                )
                return self._effects.eval_extern_call(
                    desc.module_id, extern, extern_bound_values, location=location
                )
            case IrFunctionBody(body=body):
                self._check_call_depth(desc)
                closure_val = self._get_closure_for(fn_id)
                return self._resolve_defaults_and_invoke(
                    desc,
                    body,
                    closure_val,
                    arguments,
                    self._eval,
                    location=location,
                    retain_frame=False,
                )
            case other:  # pragma: no cover
                assert_never(other)

    def _execute_indirect_call(
        self,
        callee_expr: IrExpr,
        arguments: "tuple[IrExpr, ...]",
        location: Location,
    ) -> Value:
        """Execute an indirect (value) call.

        User-function closure evaluation order:
        1. Evaluate the callee in the current frame.
        2. Depth-limit check (AFTER callee eval, BEFORE arg binding).
        3. Evaluate each positional arg in the caller frame, NO coercion.
        4. ``_bind_and_invoke``.

        A function value carries no defaults, so every argument is supplied.
        """
        callee_val = self._eval(callee_expr)
        if isinstance(callee_val, ConstructorValue):
            return self._construct(callee_val, [self._eval(argument) for argument in arguments])
        callee_val = cast(IrClosureValue, callee_val)

        desc = self._program.functions[callee_val.function_id]
        match desc.impl:
            case ExternFunctionBody() as extern:
                extern_bound_values = self._resolve_call_arguments(
                    desc, arguments, self._eval, {}, location
                )
                return self._effects.eval_extern_call(
                    desc.module_id, extern, extern_bound_values, location=location
                )
            case IrFunctionBody(body=body):
                self._check_call_depth(desc)
                return self._resolve_defaults_and_invoke(
                    desc,
                    body,
                    callee_val,
                    arguments,
                    self._eval,
                    location=location,
                    retain_frame=False,
                )
            case other:  # pragma: no cover
                assert_never(other)

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def _entry(self, function_id: FunctionId) -> "tuple[FunctionDescriptor, IrFunctionBody]":
        """Look up an entry function's descriptor and body."""
        descriptor = self._program.functions[function_id]
        return descriptor, cast(IrFunctionBody, descriptor.impl)

    def _invoke_entry(
        self, function_id: FunctionId, arguments: "tuple[Value | UseDefault, ...]"
    ) -> Value:
        """Invoke an entry function with pre-evaluated arguments.

        Reuses :meth:`_resolve_defaults_and_invoke`, the same tail an ordinary
        direct call uses, so the entry point binds exactly like a call to the
        same function descriptor. A depth-limit error (no span of its own) is
        attributed to the entry body's own location here; a body error
        already carries its innermost failing node's span from :meth:`_eval`.
        The pushed call site uses the entry body's own location -- there is
        no real caller expression -- so a default or an extern call reached
        only through this entry still has a concrete site to report if the
        whole chain proves to be standard-library code (:meth:`_user_site`).
        """
        desc, impl = self._entry(function_id)
        location = impl.body.location
        try:
            self._check_call_depth(desc)
            closure_val = self._get_closure_for(function_id)
            return self._resolve_defaults_and_invoke(
                desc,
                impl.body,
                closure_val,
                arguments,
                lambda value: value,
                location=location,
                retain_frame=desc.is_synthetic_main,
            )
        except AglRaise as exc:
            if exc.span is None:
                exc.span = location
            raise

    def evaluate_constant(self, expr: IrExpr) -> Value:
        """Evaluate a checked constant expression: no binding, setting, or host effect.

        Shared by ``builtin var`` default bootstrap, ``@config`` preflight and
        ``@cases`` evaluation, which all consume only checker-proven-constant IR.
        """
        return self._eval(expr)

    @contextmanager
    def evaluating(self, *, own: bool) -> Iterator[None]:
        """Set up what evaluating AgL code needs, serving the host session.

        With *own*, the session is also ended on leaving. Python's recursion limit is
        raised so the AgL ``max_call_depth`` guard is reached before Python's own limit; a
        Python ``RecursionError`` that still escapes (its limit is capped) is converted to
        a catchable AgL ``RecursionError`` rather than crashing the host. All evaluation
        runs under the pinned AgL decimal context.
        """
        resume_collection()
        needed = _BASE_RECURSION_HEADROOM + self._max_call_depth * _PYTHON_FRAMES_PER_AGL_CALL
        target = min(needed, _MAX_PYTHON_RECURSION_LIMIT)
        try:
            with raised_recursion_limit(target), self._host.serving(self):
                with (
                    self._host.owned() if own else nullcontext(),
                    decimal.localcontext(AGL_DECIMAL_CONTEXT),
                ):
                    yield
        except RecursionError:
            raise self._recursion_error() from None

    def run(
        self,
        *,
        entry: FunctionId | None = None,
        arguments: "tuple[Value | UseDefault, ...]" = (),
        report_initialized_only: bool = False,
    ) -> dict[str, Value]:
        """Execute all modules in order and return the entry module's public bindings.

        Iterates over all modules in insertion order (library modules first,
        entry last), executing each module's initializers. When
        *entry* is provided, invokes that function (a selected ``program def``
        or a test) with *arguments* — its own pre-evaluated parameter values,
        positionally matching its signature, with ``UseDefault`` in place of an
        omitted defaulted parameter — before leaving the same managed execution
        boundary. With *report_initialized_only*, exception reporting does not initialize
        pending bindings. Arguments are bound after every module initializer has run,
        so a defaulted parameter's default may read module bindings. All
        evaluation runs under the pinned AgL decimal context.

        An owned host session ends processes, agent sessions, then companion state,
        honoring the final debug setting. A supplied host stays with its owner.
        """
        with self.evaluating(own=self._owns_host):
            try:
                self._run_program(entry, arguments)
            except AglRaise as error:
                # Before the services a ``show`` may use close.
                self._forbid_pending_initializers = report_initialized_only
                try:
                    error.shown = self._shown_exception(error.exc)
                finally:
                    self._forbid_pending_initializers = False
                # Encoded here, under the raised recursion limit.
                encodes = self._program.exception_field_encodes
                # A program built without declarations has nothing to report.
                if error.exc.nominal in encodes:
                    error.report_fields = report_exception_fields(
                        error.exc, encodes, self._program.nominals
                    )
                raise
        return self._collect_results()

    def _run_program(
        self, entry: FunctionId | None, arguments: "tuple[Value | UseDefault, ...]"
    ) -> None:
        """Initialize the modules, then invoke *entry*, if any."""
        for mod in self._program.modules.values():
            # Restored, not left at the last module visited: module order is a
            # lowering detail, not a call chain, so this is a plain save/restore
            # rather than `_enter_call` (no call site to record).
            previous_module = self._current_module
            self._current_module = mod.module_id
            try:
                for node in mod.initializers:
                    if id(node) not in self._successful_initializers:
                        self._eval_and_record_initializer(mod.module_id, node)
            finally:
                self._current_module = previous_module
        if entry is not None:
            try:
                self._invoke_entry(entry, arguments)
            except RecursionError:
                error = self._recursion_error()
                error.span = self._entry(entry)[1].body.location
                raise error from None

    def _eval_and_record_initializer(self, module_id: ModuleId, node: IrExpr) -> None:
        """Record success, or remember a language failure without rerunning effects."""
        node_id = id(node)
        if (failure := self._initializer_failures.get(node_id)) is not None:
            # A previous reader may have reattributed the span while unwinding.
            error, span = failure
            error.span = span
            raise error.with_traceback(None)
        self._active_initializers.add(node_id)
        try:
            value = self._eval_initializer(node)
        except AglRaise as error:
            self._initializer_failures[node_id] = (error, error.span)
            raise
        finally:
            self._active_initializers.remove(node_id)
        if isinstance(node, IrBind):
            self._pending_bindings.pop(node.symbol, None)
        self.module_initializer_values.setdefault(module_id, []).append(value)
        self.module_completed_initializer_indices.setdefault(module_id, set()).add(
            self._initializer_indices[node_id]
        )
        self._successful_initializers.add(node_id)

    def _initialize_pending_binding(self, sym: SymbolId) -> None:
        """Run a module binding's initializer on first access before its turn.

        A symbol in no frame is always a module binding not yet initialized.
        """
        module_id, initializer = self._pending_bindings[sym]
        if self._forbid_pending_initializers:
            raise _PendingInitializerDuringReport
        if id(initializer) in self._active_initializers:
            name = self._program.symbols[sym].public_name or "<internal>"
            raise AglRaise(
                _make_exc_value(
                    "CyclicValueError",
                    f"The initializer of '{name}' depends on its own value",
                    nominals=self._program.builtin_nominals,
                )
            )
        previous_module, previous_frames = self._current_module, self._frames
        self._current_module, self._frames = module_id, [self._frames[0]]
        try:
            self._eval_and_record_initializer(module_id, initializer)
        finally:
            self._current_module = previous_module
            self._frames = previous_frames

    def _eval_initializer(self, node: IrExpr) -> Value:
        match node:
            case IrBind(symbol=sym) if sym in self._seeded_symbols:
                value = self._seeded_symbols[sym]
                if self._program.symbols[sym].mutable:
                    self._frame[sym] = Cell(value)
                else:
                    self._frame[sym] = value
                return value
            case IrBind(symbol=sym, value=IrMakeClosure(function_id=fn_id)):
                if self._program.functions[fn_id].function_symbol == sym:
                    # A root FuncDef's closure always has empty captures (a
                    # module binding is never captured, see lowerer
                    # `_compute_captures_for`), so `_install_function_closures`
                    # has already installed this exact symbol into frame 0.
                    return cast(Value, self._frames[0][sym])
            case _:
                pass
        return self._eval(node)

    # ------------------------------------------------------------------
    # Expression evaluator (closed IrExpr dispatch)
    # ------------------------------------------------------------------

    def _eval_session_effect(
        self, node: IrSessionOpen | IrSessionDefault | IrSessionAsk | IrSessionOp
    ) -> Value:
        if isinstance(node, IrSessionOpen):
            return self._effects.eval_ir_session_open(node)
        if isinstance(node, IrSessionDefault):
            pid = os.getpid()
            if pid != self._default_session_pid:
                self._default_session_opened = False
                self._default_session_pid = pid
            environ_setting = None if self._default_session_opened else self._eval(node.env)
            result = self._effects.eval_ir_session_default(
                self._load_builtin_setting("agent"), environ_setting
            )
            self._default_session_opened = True
            return result
        if isinstance(node, IrSessionAsk):
            return self._effects.eval_ir_session_ask(node)
        return self._effects.eval_ir_session_op(node)

    def _eval(self, node: IrExpr) -> Value:
        """Evaluate *node* in the current frame and return its value.

        The sole span-attribution point: an ``AglRaise`` that reaches
        here without a span already (a raise site with no closer location of
        its own, e.g. index/key/duplicate-key/cast/arithmetic failures) is
        stamped with *node*'s own location as it unwinds through this frame.
        Recursive evaluation means the innermost failing (sub-)expression's
        ``_eval`` call is always the first to see the exception, so it is
        stamped there -- never with an enclosing statement's or the whole
        function body's location -- and a deeper, already-attributed span is
        never overwritten, except that a span inside the standard library gives
        way to the first enclosing user-code node it unwinds through, so an
        error is reported at the innermost user-code frame. The dispatch and
        the attribution share one frame (no separate dispatch helper) so this
        hot recursive path costs no extra Python stack frame per AgL step.
        """
        try:
            match node:
                case IrConstInt(value=v):
                    return IntValue(v)

                case IrConstDecimal(value=v):
                    return DecimalValue(v)

                case IrConstBool(value=v):
                    return BoolValue(v)

                case IrConstText(value=v):
                    return TextValue(v)

                case IrResource(path=path):
                    return TextValue(path)

                case IrConstUnit():
                    return UNIT_VALUE

                case IrConstJsonNull():
                    return JsonValue(None)

                case IrMakeArray(items=items):
                    return ArrayValue([self._eval(item) for item in items])

                case IrMakeDict(entries=entries):
                    dict_value = DictValue()
                    for key_expr, val_expr in entries:
                        key_val = self._eval(key_expr)
                        val_val = self._eval(val_expr)
                        if not dict_value.insert(key_val, val_val):
                            raise self._duplicate_key_failure(key_val)
                    return dict_value

                # `IrMakeJsonArray`/`IrMakeJsonObject`: every item/value here is already
                # scalar or `JsonValue` (never a raw array/dict): the checker requires an
                # explicit `as json` cast to embed a container in a json literal, and that
                # cast's own `IrConvert` handling is what detects a cyclic source. So
                # The scalar encode plan in both arms below is a leaf conversion, never a
                # walk that could re-enter a container — no cycle guard needed in either.
                case IrMakeJsonArray(items=json_items):
                    return JsonValue([encode_scalar(self._eval(item)) for item in json_items])

                case IrMakeJsonObject(entries=json_entries):
                    json_result: dict[str, object] = {}
                    for key_expr, val_expr in json_entries:
                        key_val = cast(TextValue, self._eval(key_expr))
                        if key_val.value in json_result:
                            raise self._duplicate_key_failure(key_val)
                        json_result[key_val.value] = encode_scalar(self._eval(val_expr))
                    return JsonValue(json_result)

                case IrLoad(symbol=sym):
                    slot = self._visible_slot(sym)
                    if slot is None:
                        self._initialize_pending_binding(sym)
                        slot = cast(Slot, self._visible_slot(sym))
                    if isinstance(slot, Cell):
                        return slot.value
                    return slot

                case IrBind(symbol=sym, value=val_expr):
                    value = self._eval(val_expr)
                    if self._program.symbols[sym].mutable:
                        self._frame[sym] = Cell(value)
                    else:
                        self._frame[sym] = value
                    return value

                case IrAssign(symbol=sym, value=val_expr):
                    var_slot = self._frame.get(sym)
                    if var_slot is None and self._frames[0] is not self._frame:
                        # Module vars live in the base frame and are intentionally
                        # not closure captures.
                        var_slot = self._frames[0].get(sym)
                    if var_slot is None:
                        self._initialize_pending_binding(sym)
                        var_slot = self._frames[0][sym]
                    # A simple var-cell store.  An assignment statement yields unit;
                    # the mutation is the side effect.
                    cast(Cell, var_slot).value = self._eval(val_expr)
                    return UNIT_VALUE

                case IrFieldSet(value=value_expr, field=field, new=new_expr):
                    # Plain left-to-right evaluation order: receiver, then
                    # replacement, then store.
                    value = cast(RecordValue, self._eval(value_expr))
                    value.fields[field] = self._eval(new_expr)
                    return UNIT_VALUE

                # Plain left-to-right evaluation order: container, then index,
                # then the right-hand side, then the checked in-place store.
                case IrIndexSet(
                    container=container_expr, kind=kind, index=idx_expr, value=val_expr
                ):
                    container = self._eval(container_expr)
                    index_val = self._eval(idx_expr)
                    new_value = self._eval(val_expr)
                    try:
                        index_set(kind, container, index_val, new_value)
                    except (AglIndexOutOfRange, AglMissingKey) as e:
                        raise self._index_failure(e)
                    return UNIT_VALUE

                case IrCoerce(value=val_expr, operation=op):
                    value = self._eval(val_expr)
                    try:
                        return _apply_coercion(value, op)
                    except AglArithmeticSignal as exc:
                        raise self._arithmetic_failure(exc)

                case IrSequence(items=items) | IrBlock(items=items):
                    last: Value = UNIT_VALUE
                    for item in items:
                        last = self._eval(item)
                    return last

                case IrArith(op=arith_op, kind=kind, lhs=lhs_expr, rhs=rhs_expr):
                    lhs_val = self._eval(lhs_expr)
                    rhs_val = self._eval(rhs_expr)
                    try:
                        match arith_op:
                            case ArithOp.ADD:
                                return add(kind, lhs_val, rhs_val)
                            case ArithOp.SUB:
                                return sub(kind, lhs_val, rhs_val)
                            case ArithOp.MUL:
                                return mul(kind, lhs_val, rhs_val)
                            case ArithOp.DIV:
                                return div(cast(DecimalValue, lhs_val), cast(DecimalValue, rhs_val))
                            case _ as unreachable:  # pragma: no cover
                                assert_never(unreachable)
                    except decimal.DecimalException as exc:
                        raise self._arithmetic_failure(
                            AglArithmeticSignal(arith_op.value, signal_kind_for(exc))
                        )

                case IrCompare(op=cmp_op, lhs=lhs_expr, rhs=rhs_expr):
                    lhs_val = self._eval(lhs_expr)
                    rhs_val = self._eval(rhs_expr)
                    match cmp_op:
                        case CmpOp.EQ:
                            return BoolValue(value_eq(lhs_val, rhs_val))
                        case CmpOp.NEQ:
                            return BoolValue(not value_eq(lhs_val, rhs_val))
                        case CmpOp.LT | CmpOp.LE | CmpOp.GT | CmpOp.GE:
                            return BoolValue(order(cmp_op, lhs_val, rhs_val))
                        case _ as _unreachable_cmp:  # pragma: no cover
                            assert_never(_unreachable_cmp)

                case IrContains(kind=kind, item=item_expr, container=container_expr):
                    item_val = self._eval(item_expr)
                    container_val = self._eval(container_expr)
                    return BoolValue(contains(kind, item_val, container_val))

                case IrAnd(lhs=lhs_expr, rhs=rhs_expr):
                    lhs_val = cast(BoolValue, self._eval(lhs_expr))
                    if not lhs_val.value:
                        return BoolValue(False)
                    rhs_val = cast(BoolValue, self._eval(rhs_expr))
                    return BoolValue(rhs_val.value)

                case IrOr(lhs=lhs_expr, rhs=rhs_expr):
                    lhs_val = cast(BoolValue, self._eval(lhs_expr))
                    if lhs_val.value:
                        return BoolValue(True)
                    rhs_val = cast(BoolValue, self._eval(rhs_expr))
                    return BoolValue(rhs_val.value)

                case IrNot(value=val_expr):
                    return logical_not(cast(BoolValue, self._eval(val_expr)))

                case IrNeg(kind=kind, value=val_expr):
                    # `negate` negates a decimal exactly (`copy_negate`), so
                    # this can never raise.
                    return negate(kind, self._eval(val_expr))

                case IrField(value=val_expr, field=field_name):
                    value = self._eval(val_expr)
                    return cast("RecordValue | TraitValue | ExceptionValue", value).fields[
                        field_name
                    ]

                case IrUpdateRecord(value=val_expr, updates=updates):
                    target = cast("RecordValue | ExceptionValue", self._eval(val_expr))
                    updated_fields: dict[str, Value] = dict(target.fields)
                    for fname, fexpr in updates:
                        updated_fields[fname] = self._eval(fexpr)
                    if isinstance(target, RecordValue):
                        return RecordValue(nominal=target.nominal, fields=updated_fields)
                    return ExceptionValue(nominal=target.nominal, fields=updated_fields)

                case IrIndex(kind=kind, value=val_expr, index=idx_expr):
                    container = self._eval(val_expr)
                    index_val = self._eval(idx_expr)
                    try:
                        return index_get(kind, container, index_val)
                    except (AglIndexOutOfRange, AglMissingKey) as e:
                        raise self._index_failure(e)

                case IrRenderTemplate(segments=segs):
                    # The lexer has already applied the shared ``%{...}`` surface
                    # rules, so splicing here is plain concatenation.
                    parts: list[str] = []
                    for seg in segs:
                        match seg:
                            case IrTemplateText(text=text):
                                parts.append(text)
                            case IrTemplateValue(value=value_expr, evidence=evidence_expr):
                                parts.append(
                                    self._render_or_raise(
                                        self._eval(value_expr), evidence_expr, node.location
                                    )
                                )
                            case _ as unreachable_seg:  # pragma: no cover
                                assert_never(unreachable_seg)
                    return TextValue("".join(parts))

                case IrMakeRecord(location=location, nominal=nominal, fields=fields):
                    record_fields = self._eval_constructor_fields(nominal, fields, location)
                    return self._make_record(nominal, record_fields)

                case IrMakeException(location=location, nominal=nominal, fields=fields):
                    exc_fields = self._eval_constructor_fields(nominal, fields, location)
                    return ExceptionValue(nominal=nominal, fields=exc_fields)

                case IrMakeConstructor(nominal=nominal):
                    return ConstructorValue(nominal=nominal)

                case IrNominalCast(
                    nominals=nominals,
                    value=val_expr,
                    test_only=test_only,
                    source_label=source_label,
                    target_label=target_label,
                    evidence=evidence_expr,
                ):
                    value = cast("RecordValue | ExceptionValue", self._eval(val_expr))
                    if self._conforms(value, nominals):
                        return self._option_some(value) if test_only else value
                    if test_only:
                        return self._option_none()
                    found = self._program.nominals[value.nominal].display_name
                    raise AglRaise(
                        _make_exc_value(
                            "CastError",
                            f"Cannot cast {_conversion_label(source_label, target_label)}: "
                            f"the value is a '{found}'",
                            nominals=self._program.builtin_nominals,
                            fields={
                                "source-type": TextValue(source_label),
                                "target-type": TextValue(target_label),
                                "raw": TextValue(
                                    self._cast_raw(
                                        value, source_label, evidence_expr, node.location
                                    )
                                ),
                            },
                        )
                    )

                case IrNominalIs(nominal=nominal, value=val_expr, negated=negated):
                    value = cast("RecordValue | ExceptionValue", self._eval(val_expr))
                    matched = value.nominal == nominal or (
                        isinstance(value, ExceptionValue)
                        and nominal_conforms(self._program.nominals, value.nominal, (nominal,))
                    )
                    return BoolValue(matched != negated)

                case IrConvert() | IrDecode():
                    return self._eval_conversion(node)

                case IrIf(branches=branches, has_else=has_else):
                    for branch in branches:
                        if branch.cond is None:
                            branch_val = self._eval(branch.body)
                            return branch_val if has_else else UNIT_VALUE
                        cond_val = cast(BoolValue, self._eval(branch.cond))
                        if cond_val.value:
                            branch_val = self._eval(branch.body)
                            return branch_val if has_else else UNIT_VALUE
                    return UNIT_VALUE

                case IrRaise(exc=exc_expr):
                    if exc_expr is None:
                        raise self._handled[-1]
                    exc_val = cast(ExceptionValue, self._eval(exc_expr))
                    raise AglRaise(exc_val, span=node.location)

                case IrReturn(value=value_expr):
                    raise _ReturnSignal(self._eval(value_expr))

                case IrTry(body=body_expr, handlers=handlers, finalizer=finalizer):
                    # Nested inline (not in a helper) so a `try` costs no Python frame.
                    try:
                        try:
                            value = self._eval(body_expr)
                            pending = None
                        except RecursionError:
                            # Python's limit was hit before the AgL guard (its limit is
                            # capped); surface it as the same catchable AgL exception so
                            # a `catch RecursionError` handler still fires.
                            pending = self._recursion_error()
                        except AglRaise as exc:
                            pending = exc
                        if pending is not None:
                            handler = self._matching_handler(pending, handlers)
                            if handler is None:
                                raise pending
                            if handler.symbol is not None:
                                self._frame[handler.symbol] = pending.exc
                            self._handled.append(pending)
                            try:
                                value = self._eval(handler.body)
                            finally:
                                self._handled.pop()
                    except (AglRaise, RecursionError, _ReturnSignal, _BreakSignal, _ContinueSignal):
                        if finalizer is not None:
                            self._eval(finalizer)
                        raise
                    except _HOST_TERMINATIONS:
                        if finalizer is not None:
                            # A raise from the finalizer is discarded: the termination wins.
                            with suppress(AglRaise, RecursionError):
                                self._eval(finalizer)
                        raise
                    if finalizer is not None:
                        self._eval(finalizer)
                    return value

                case IrCase(subject=subject_expr, arms=arms, default=default):
                    subject_val = self._eval(subject_expr)
                    # The subject's identity is invariant across the arm scan, so it
                    # is read once here rather than per arm.
                    subject_nominal = (
                        subject_val.nominal
                        if isinstance(subject_val, (RecordValue, ExceptionValue))
                        else None
                    )
                    int_subject = isinstance(subject_val, IntValue)
                    for arm in arms:
                        key = arm.key
                        if isinstance(key, IrNominalCaseKey):
                            selected = subject_nominal == key.nominal
                        else:
                            selected = value_eq(
                                subject_val, _literal_key_value(key, int_subject=int_subject)
                            )
                        if not selected:
                            continue
                        if arm.field_bindings:
                            subject_val = cast("RecordValue | ExceptionValue", subject_val)
                            for field_name, symbol in arm.field_bindings:
                                self._frame[symbol] = subject_val.fields[field_name]
                        return self._eval(arm.body)
                    # Exhaustiveness is proven statically (match compilation): an
                    # arm always matches, or `default` is present.
                    return self._eval(cast(IrExpr, default))

                case IrLoop(body=body_expr):
                    # Unconditional repeat — all loop logic (bound checks, until
                    # guards, for/while clauses) is desugared into the body by the
                    # lowerer.  The only exits are IrBreak (leave the loop)
                    # and IrContinue (next iteration).  Both signals propagate through
                    # IrTry bodies (which catch only AglRaise) to reach this handler.
                    while True:
                        try:
                            self._eval(body_expr)
                        except _BreakSignal:
                            return UNIT_VALUE
                        except _ContinueSignal:
                            continue

                case IrBreak():
                    raise _BreakSignal()

                case IrContinue():
                    raise _ContinueSignal()

                case IrIterInit(collection=collection_expr):
                    coll = self._eval(collection_expr)
                    if isinstance(coll, ArrayValue):
                        # Keep the live element list so mutations ahead of the
                        # cursor remain visible. IteratorValue captures its entry
                        # length so structural growth cannot extend the loop.
                        return IteratorValue(elements=coll.elements)
                    if isinstance(coll, DictValue):
                        # The key set is fixed for the collection's lifetime, so a
                        # one-time tuple of keys is sound even though the values
                        # behind those keys may still be mutated.
                        return IteratorValue(elements=tuple(coll.keys()))
                    coll = cast(TextValue, coll)
                    return IteratorValue(elements=coll.value)

                case IrIterHasNext(iterator=iter_expr):
                    it = cast(IteratorValue, self._eval(iter_expr))
                    return BoolValue(it.pos < it.entry_length and it.pos < len(it.elements))

                case IrIterNext(iterator=iter_expr):
                    it = cast(IteratorValue, self._eval(iter_expr))
                    elem = it.elements[it.pos]
                    it.pos += 1
                    return TextValue(elem) if isinstance(elem, str) else elem

                case IrMakeClosure(function_id=fn_id, captures=captures):
                    cap_slots: list[tuple[SymbolId, Value | Cell]] = []
                    for cap in captures:
                        slot = self._frame[cap.symbol]
                        if cap.by_cell:
                            cap_slots.append((cap.symbol, cast(Cell, slot)))
                        else:
                            val = slot.value if isinstance(slot, Cell) else slot
                            cap_slots.append((cap.symbol, val))
                    return IrClosureValue(function_id=fn_id, captures=tuple(cap_slots))

                case IrDirectCall() | IrIndirectCall():
                    # Both call kinds share this arm, which also avoids an extra
                    # Python stack frame per call -- the recursive hot path (see
                    # DEFAULT_MAX_CALL_DEPTH) cannot spare it. An AglRaise from
                    # deeper in the callee already carries its own span by the
                    # time it unwinds this far; :meth:`_eval` attributes any that
                    # still doesn't to this call node.
                    if isinstance(node, IrDirectCall):
                        return self._execute_direct_call(
                            node.function_id, node.arguments, node.location
                        )
                    return self._execute_indirect_call(node.callee, node.arguments, node.location)

                case IrTypeTerm():
                    return self._eval_type_term(node)

                case IrGenericCast():
                    return self._eval_generic_cast(node)

                case IrTypeDescriptor(descriptor_id=descriptor_id):
                    return DescriptorValue(self._program.type_descriptors[descriptor_id])

                case IrComposeDescriptor(
                    template_id=template_id, args=arg_exprs, labelled=labelled
                ):
                    arguments = [self._eval_term(arg) for arg in arg_exprs]
                    try:
                        return DescriptorValue(
                            self._descriptor_composer.compose(template_id, arguments)
                        )
                    except NoWireFormError as error:
                        if labelled:
                            return TextValue(
                                self._descriptor_composer.label(template_id, arguments)
                            )
                        raise AglRaise(
                            _make_exc_value(
                                "TypeError", str(error), nominals=self._program.builtin_nominals
                            )
                        ) from None

                case IrPrint(value=val_expr, evidence=evidence_expr):
                    rendered = self._render_or_raise(
                        self._eval(val_expr), evidence_expr, node.location
                    )
                    print(rendered)
                    self._trace.print_stmt(
                        rendered=rendered, span=self._user_location(node.location)
                    )
                    return UNIT_VALUE

                case IrRenderValue(
                    value=val_expr,
                    pretty=pretty_expr,
                    quote_strings=quote_strings_expr,
                    evidence=evidence_expr,
                ):
                    evidence = (
                        None
                        if evidence_expr is None
                        else cast(TraitValue, self._eval(evidence_expr))
                    )
                    pretty = (
                        cast(BoolValue, self._eval(pretty_expr)).value
                        if pretty_expr is not None
                        else True
                    )
                    quote_strings = (
                        cast(BoolValue, self._eval(quote_strings_expr)).value
                        if quote_strings_expr is not None
                        else True
                    )
                    value = self._eval(val_expr)
                    try:
                        rendered = self._render_selected(
                            value, evidence, node.location, pretty, quote_strings
                        )
                    except AglCyclicValue:
                        raise self._cyclic_failure()
                    return TextValue(rendered)

                case IrCompletions(evidence=evidence_expr, prefix=prefix_expr):
                    complete = cast(TraitValue, self._eval(evidence_expr))
                    return self._completions(
                        complete, cast(TextValue, self._eval(prefix_expr)), node.location
                    )

                case IrDerivedEvidence(
                    nominal=nominal, candidates=candidates, payload=payload_expr
                ):
                    if candidates is not None:
                        slots: dict[str, Value] = {
                            DERIVED_CANDIDATES_SLOT: ArrayValue([TextValue(c) for c in candidates])
                        }
                        if payload_expr is not None:
                            slots[DERIVED_PAYLOAD_SLOT] = self._eval(payload_expr)
                        return TraitValue(nominal, slots)
                    derived = self._derived_evidence.get(nominal)
                    if derived is None:
                        derived = self._derived_evidence[nominal] = TraitValue(nominal=nominal)
                    return derived

                case IrShowEvidence(nominal=nominal, plan=plan, instances=instances, givens=givens):
                    # A list, not a generator: a closure over ``self`` here would make every
                    # ``_eval`` call allocate a cell for it.
                    values = tuple([self._eval(value) for value in (*instances, *givens)])
                    return TraitValue(
                        nominal=nominal, position=root_position(nominal, plan, values)
                    )

                case IrParseValue(value=val_expr, target=target_expr, reads_strings=strings):
                    reads = self._eval(target_expr)
                    completed = cast(TraitValue, self._eval(val_expr))
                    slots = {**completed.fields, _PARSE_TARGET_SLOT: reads}
                    if not strings:
                        slots[_PARSE_NO_STRINGS_SLOT] = UNIT_VALUE
                    return TraitValue(nominal=completed.nominal, fields=slots)

                case IrParseComponent(definition=definition, scope=scope_expr):
                    scope = None if scope_expr is None else self._eval(scope_expr)
                    return self._parse_component(definition, cast("ParseScopeValue | None", scope))

                case IrParseReading(
                    descriptor=descriptor_expr, definition=definition, scope=scope_expr
                ):
                    scope = None if scope_expr is None else self._eval(scope_expr)
                    described = self._eval(descriptor_expr)
                    if not isinstance(described, DescriptorValue):
                        return described  # A type with no derived reading names itself.
                    return DescriptorValue(
                        described.descriptor,
                        definition,
                        cast("ParseScopeValue | None", scope),
                    )

                case IrParseScope(symbol=symbol, captures=captures):
                    frame: Frame = {
                        read: self._eval(IrLoad(location=node.location, symbol=read))
                        for read in captures
                    }
                    built_scope = frame[symbol] = ParseScopeValue(frame)
                    return built_scope

                case IrParse():
                    return self._eval_parse(node)

                case IrCopyValue(kind=kind, value=val_expr):
                    value = self._eval(val_expr)
                    if kind is CopyKind.DEEP:
                        return deep_copy_value(value)
                    return shallow_copy_value(value)

                case IrAsk():
                    return self._effects.eval_ir_ask(node)

                case IrSessionOpen() | IrSessionDefault() | IrSessionAsk() | IrSessionOp():
                    return self._eval_session_effect(node)

                case IrAskRequest():
                    return self._effects.eval_ir_ask_request(node)

                case IrExec():
                    return self._effects.eval_ir_exec(node)

                case IrShell():
                    return self._effects.eval_ir_shell(node)

                case IrBuiltinLoad(key=key):
                    try:
                        return self._load_builtin_setting(key)
                    except MissingBuiltinVarSeedError as exc:
                        exc.span = self._user_location(node.location)
                        raise

                case IrBuiltinStore(key=key, value=value_expr):
                    stored = self._eval(value_expr)
                    self._store_builtin_setting(key, stored)
                    return UNIT_VALUE

                case _ as unreachable:  # pragma: no cover
                    assert_never(unreachable)
        except AglRaise as exc:
            if not self._in_dispatcher() and (
                exc.span is None
                or (
                    self._in_standard_library(exc.span)
                    and not self._in_standard_library(node.location)
                )
            ):
                exc.span = node.location
            raise

    def _check_agent_setting_dispatchable(self, value: RecordValue) -> None:
        """Eagerly validate a materialized ``agent`` value's command shape.

        Only the ``AgentCommand`` variant needs this: its command text is
        host-supplied and must shell-split, exactly like a configured runner
        command.  The other ``Agent`` variants build their argv from typed
        fields with no parsing step, so decoding and building argv for them
        here is cheap and can never fail — reusing
        :func:`~agnette.agl.runtime.agents.decode_agent_value` keeps this in sync
        with the variant shapes dispatch itself relies on, rather than
        duplicating them. Host decoding rejects such a value first, naming its
        origin (``engine_config.decode_engine_raw``); this covers any other seed.
        """
        from agnette.agl.runtime.agents import decode_agent_value

        try:
            decode_agent_value(value, self._program.builtin_nominals).argv()
        except ValueError as exc:
            rendered = render_value(value, self._descriptors)
            raise HostConfigurationError(
                invalid_value_message("setting 'agent'", None, f"{exc} ({rendered})")
            ) from exc

    # ------------------------------------------------------------------
    # Builtin-var register access
    # ------------------------------------------------------------------

    def _process_environ_seed(
        self, process_environment: Mapping[str, str]
    ) -> tuple[BuiltinVarKey, RecordValue] | None:
        """Build ``std/env::environ`` from an immutable host environment snapshot."""
        descriptor = next(
            (
                descriptor
                for descriptor in self._program.nominals.values()
                if descriptor.module_id == STD_ENV_ID and descriptor.declared_name == "Environ"
            ),
            None,
        )
        if descriptor is None:
            return None
        return (
            builtin_var_key(STD_ENV_ID, (), "environ"),
            RecordValue(
                nominal=descriptor.nominal,
                fields={
                    "vars": DictValue(
                        {name: TextValue(value) for name, value in process_environment.items()}
                    )
                },
            ),
        )

    @staticmethod
    def _builtin_var_key(key: BuiltinVarKey | str) -> BuiltinVarKey:
        """Normalize engine string keys to their ``std/config`` owner."""
        return builtin_var_key(STD_CONFIG_ID, (), key) if isinstance(key, str) else key

    def _load_builtin_setting(self, key: BuiltinVarKey | str) -> Value:
        """Return the current value of the host-backed binding *key*.

        The runtime-live keys read the live interpreter fields; the
        host-consumed keys read their register in ``_builtin_host_settings``,
        always present there by the time a well-typed program reads it.
        """
        key = self._builtin_var_key(key)
        _, _, name = key
        if not is_engine_builtin_var_key(key):
            try:
                return self._builtin_vars[key]
            except KeyError as exc:
                raise MissingBuiltinVarSeedError(key) from exc
        if name == "strict-json":
            return BoolValue(self._strict_json)
        if name == "timeout":
            return self._timeout_setting
        return self._builtin_host_settings[name]

    def _store_builtin_setting(self, key: BuiltinVarKey | str, value: Value) -> None:
        """Store *value* into the host-backed binding *key*.

        The runtime-live keys route through ``_apply_config_effect`` so the
        live effect (strict-json mode, shell timeout) takes hold from
        the write onward; the host-consumed keys update their register.
        Writes to the ``trace``/``trace-file`` register pair additionally
        reconfigure the live trace service when a host reconfigurer is present;
        ``agent`` remains a register-only value. A value outside the
        key's range raises the catchable ``RangeError``, an otherwise invalid one
        (blank path, bad duration) ``TypeError``; either leaves it unchanged.
        """
        key = self._builtin_var_key(key)
        _, _, name = key
        if not is_engine_builtin_var_key(key):
            self._builtin_vars[key] = value
            return
        try:
            validate_engine_value(name, value, nominals=self._program.builtin_nominals)
        except ValueError as exc:
            raise self._engine_setting_raise(name, exc) from exc
        if name in RUNTIME_LIVE_ENGINE_KEYS:
            self._apply_config_effect(name, value)
            if name == "timeout":
                self._timeout_setting = cast(RecordValue, value)
            return

        previous = dict(self._builtin_host_settings)
        self._builtin_host_settings[name] = value
        if name == "sandbox":
            self._resolve_agent_sandbox = None
        if trace_write_implies_enabled(
            name,
            isinstance(value, RecordValue)
            and option_text(value, nominals=self._program.builtin_nominals) is not None,
        ):
            self._builtin_host_settings["trace"] = BoolValue(True)
        if self._host_reconfigurer is None or name not in TRACE_ENGINE_KEYS:
            return
        try:
            self._reconfigure_host_service(self._host_reconfigurer)
        except Exception:
            # Host callbacks retain this live register; writes only replace seeded keys.
            self._builtin_host_settings.update(previous)
            raise

    def _reconfigure_host_service(self, reconfigurer: "HostSettingsReconfigurer") -> None:
        """Reflect a host-consumed register write into the live host service.

        ``trace``/``trace-file`` recompute the trace destination from the
        current register pair (either write repoints the same trace store).
        """
        trace = cast(BoolValue, self._builtin_host_settings["trace"])
        trace_file_reg = cast(RecordValue, self._builtin_host_settings["trace-file"])
        reconfigurer.reconfigure_trace(
            enabled=trace.value,
            trace_file=option_text(trace_file_reg, nominals=self._program.builtin_nominals),
        )

    # ------------------------------------------------------------------
    # Engine-setting effect
    # ------------------------------------------------------------------

    def _engine_setting_raise(self, name: str, exc: ValueError) -> AglRaise:
        """Map engine setting *name*'s validation failure to its catchable AgL exception."""
        return AglRaise(
            _make_exc_value(
                "RangeError" if isinstance(exc, EngineRangeError) else "TypeError",
                invalid_value_message(f"setting '{name}'", None, exc),
                nominals=self._program.builtin_nominals,
            )
        )

    def _apply_config_effect(self, public_name: str, config_value: Value) -> None:
        """Apply the live engine-setting effect for a runtime-live engine key.

        ``strict-json`` updates live interpreter state; a ``timeout`` is only
        checked to be a duration, as ``exec`` reads the register itself.
        """
        if public_name == "strict-json":
            self._strict_json = cast(BoolValue, config_value).value
        else:
            try:
                timeout_seconds(config_value, nominals=self._program.builtin_nominals)
            except ValueError as exc:
                raise self._engine_setting_raise(public_name, exc) from exc

    # ------------------------------------------------------------------
    # Result collection
    # ------------------------------------------------------------------

    def _collect_results(self) -> dict[str, Value]:
        """Return file constants and, for wrapped input, final main locals.

        A file run exposes entry-module bindings other than function closures.
        Wrapped input additionally exposes the synthesized ``main`` frame
        retained at return time.
        """
        entry_id: ModuleId = self._program.entry_module
        function_symbols = {
            function.function_symbol for function in self._program.functions.values()
        }
        results: dict[str, Value] = {}

        def collect(frame: Frame, *, module_only: bool) -> None:
            for sym_id, desc in self._program.symbols.items():
                if (
                    desc.public_name is None
                    or sym_id in function_symbols
                    or (module_only and desc.owner != entry_id)
                ):
                    continue
                slot = frame.get(sym_id)
                if slot is not None:
                    results[desc.public_name] = slot.value if isinstance(slot, Cell) else slot

        collect(self._frames[0], module_only=True)
        if self._synthetic_main_frame is not None:
            collect(self._synthetic_main_frame, module_only=False)
        return results


def lazy_interpreter(executable: ExecutableProgram) -> Callable[[], "IrInterpreter"]:
    """Return a callable that lazily builds, once, an ``IrInterpreter`` over *executable*.

    Shared by every pre-execution throwaway-interpreter site: two callers
    holding the SAME returned callable build at most one interpreter between
    them (see :func:`resolver_over_interpreter` and
    ``PipelineDriver._evaluate_program_config``, which share one over one
    preflight).
    """
    interp: IrInterpreter | None = None

    def get() -> IrInterpreter:
        nonlocal interp
        if interp is None:
            interp = IrInterpreter(executable)
        return interp

    return get


def resolver_over_interpreter(get_interp: Callable[[], "IrInterpreter"]) -> DefaultResolver:
    """Build a field-default resolver that calls *get_interp* only on first actual use.

    The throwaway ``IrInterpreter`` *get_interp* builds carries no
    engine-setting seeds, no ``@param`` seeds, no process environment, the
    default call depth, and a no-op trace — safe only because a field
    default is a constant expression that cannot observe any of those.
    Widening what a field default may contain must revisit this resolver,
    since it would silently diverge from a real run's interpreter otherwise.
    """

    def resolve(nominal: NominalId, field_index: int) -> Value:
        return get_interp().default_for_field(nominal, field_index)

    return resolve


def default_field_resolver(executable: ExecutableProgram) -> DefaultResolver:
    """Build a field-default resolver over *executable*'s real, fully-linked nominal table.

    Shared by every pre-execution binding site (program arguments, module
    parameters) that must fill an omitted defaulted field before this run's
    own ``IrInterpreter`` exists. A throwaway interpreter is constructed only
    on first actual use (most binds touch no defaulted field at all) — the
    same throwaway-interpreter-over-a-real-program pattern
    ``PipelineDriver._evaluate_program_config`` uses for ``@config`` constant
    expressions, applied here to per-field constructor defaults instead. A
    caller that also needs that same throwaway interpreter for another
    purpose within the same preflight should build its own
    :func:`lazy_interpreter` and pass it to :func:`resolver_over_interpreter`
    instead, so only one interpreter is ever built between them.
    """
    return resolver_over_interpreter(lazy_interpreter(executable))
