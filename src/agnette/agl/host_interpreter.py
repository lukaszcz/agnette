"""Calling a program's own code for the host, outside any run.

:func:`host_interpreter` opens a fresh interpreter over a lowered program: module bindings
have their initial values, each initialised on first read, ``@param`` values their declared
defaults unless seeded, and agent calls and HTTP are blocked while the shell is real. Each call
has its own such state, over one host session. The caller wires the program's extern companions
first.

:class:`HostReading` reads host parameters with their ``Parse`` on such an interpreter,
opening it only when a text needs one. :meth:`HostInterpreter.show` renders values for host
messages and :meth:`HostInterpreter.complete` completes them the same way.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast

from agnette.agl.eval.conversions import AglCastConversion, AglFinalCastConversion
from agnette.agl.eval.ir_interpreter import IrInterpreter
from agnette.agl.ir.static_keys import FunctionParamSlot
from agnette.agl.runtime.arguments import TextReader, Unparsed
from agnette.agl.runtime.effect_policy import PolicySessionHost, blocked_policy
from agnette.agl.runtime.host_session import HostSession
from agnette.agl.runtime.parse_origin import parse_origin_value, reading_directory
from agnette.agl.runtime.slot_reading import Definition, PlanCursor, Slot
from agnette.agl.runtime.transfer import copy_bindings
from agnette.agl.semantics.exceptions import AglRaise, exception_message

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from contextlib import AbstractContextManager
    from contextvars import Token
    from types import TracebackType

    from agnette.agl.ir.builtin_vars import BuiltinVarKey
    from agnette.agl.ir.nodes import IrExpr
    from agnette.agl.ir.parse_plans import ParseNode
    from agnette.agl.ir.program import ExecutableProgram, HostEvidence, HostOperand
    from agnette.agl.ir.static_keys import HostParamKey
    from agnette.agl.runtime.engine_config import EngineSettings
    from agnette.agl.runtime.externs import ExternRegistry
    from agnette.agl.semantics.values import Frame, RecordValue, TraitValue, Value
    from agnette.core.origin import ValueOrigin
    from agnette.sandbox.prepare import SandboxContext

__all__ = ["HostInterpreter", "HostReading", "host_interpreter"]


class _HostDefinition:
    """Follow a plan on the discovery interpreter, replaying its path for each read."""

    def __init__(
        self,
        definition: Definition,
        locate: Callable[[Definition], Definition],
        fresh: Callable[[], AbstractContextManager[PlanCursor | None]],
    ) -> None:
        self._definition = definition
        self._locate = locate
        self._fresh = fresh

    @property
    def node(self) -> ParseNode | None:
        return self._definition.node

    def ref(self, index: int) -> Definition:
        return _HostDefinition(
            self._definition.ref(index), lambda root: self._locate(root).ref(index), self._fresh
        )

    def slot(self) -> Slot:
        return _HostSlot(self._definition.slot(), self._locate, self._fresh)


class _HostSlot:
    def __init__(
        self,
        slot: Slot,
        locate: Callable[[Definition], Definition],
        fresh: Callable[[], AbstractContextManager[PlanCursor | None]],
    ) -> None:
        self._slot = slot
        self._locate = locate
        self._fresh = fresh

    def reads_strings(self) -> bool:
        return self._slot.reads_strings()

    def read(
        self,
        text: str,
        derived_text: str | None = None,
        *,
        derive: bool = True,
        wrap_cursor: Callable[[PlanCursor | None], PlanCursor | None] | None = None,
    ) -> object:
        def locate(root: Definition) -> Definition:
            structure = self._locate(root).slot().structure()
            assert structure is not None
            return structure.definition

        with self._fresh() as cursor:
            assert cursor is not None
            return (
                self._locate(cursor.definition)
                .slot()
                .read(
                    text,
                    derived_text,
                    derive=derive,
                    wrap_cursor=lambda child: _host_cursor(child, locate, self._fresh),
                )
            )

    def structure(self) -> PlanCursor | None:
        cursor = self._slot.structure()
        if cursor is None:
            return None

        def locate(root: Definition) -> Definition:
            structure = self._locate(root).slot().structure()
            assert structure is not None
            return structure.definition

        return PlanCursor(_HostDefinition(cursor.definition, locate, self._fresh), cursor.node)


def _host_cursor(
    cursor: PlanCursor | None,
    locate: Callable[[Definition], Definition],
    fresh: Callable[[], AbstractContextManager[PlanCursor | None]],
) -> PlanCursor | None:
    if cursor is None:
        return None
    return PlanCursor(_HostDefinition(cursor.definition, locate, fresh), cursor.node)


class HostInterpreter:
    """The host's calls into a program; open one with :func:`host_interpreter`.

    The first call runs on *first*, every later one on an interpreter of its own from
    *build*.
    """

    def __init__(
        self,
        first: IrInterpreter,
        build: "Callable[[], IrInterpreter]",
        describe: "Callable[[str], None]",
        program: "ExecutableProgram",
    ) -> None:
        self._unused: IrInterpreter | None = first
        self._build = build
        self._describe = describe
        self._program = program

    def read(
        self,
        parse: "HostOperand",
        text: str,
        origin: "ValueOrigin",
        use: str,
        derived_text: str | None = None,
        derive: bool = True,
    ) -> "Value":
        """Read *text*, written at *origin*, as *parse*'s trait value does while *use*.

        Its derived reading takes *derived_text* if given, and applies only if *derive*.
        Raises ``ValueError`` with the reason: :class:`~agnette.agl.runtime.arguments.Unparsed`
        if no reading accepts the text, a plain one for a refused effect or configured path.
        """

        @contextmanager
        def fresh() -> Iterator[PlanCursor | None]:
            with self._reading(parse, origin, use) as (interpreter, evidence, written):
                yield interpreter.reading_cursor(evidence, written)

        with self._reading(parse, origin, use) as (interpreter, evidence, written):
            return interpreter.run_parse(
                evidence,
                text,
                written,
                derived_source=derived_text,
                derive=derive,
                wrap_cursor=lambda cursor: _host_cursor(cursor, lambda root: root, fresh),
            )

    @contextmanager
    def planned(
        self, parse: "HostOperand", origin: "ValueOrigin", use: str
    ) -> "Iterator[PlanCursor | None]":
        """Yield the cursor that strings of data written at *origin* are read by while *use*.

        ``None`` where *parse*'s trait value has no parse plan. Raises as :meth:`read` does.
        """

        @contextmanager
        def fresh() -> Iterator[PlanCursor | None]:
            with self._reading(parse, origin, use) as (interpreter, evidence, written):
                yield interpreter.reading_cursor(evidence, written)

        with fresh() as cursor:
            yield _host_cursor(cursor, lambda root: root, fresh)

    @contextmanager
    def _reading(
        self, parse: "HostOperand", origin: "ValueOrigin", use: str
    ) -> "Iterator[tuple[IrInterpreter, TraitValue, Value]]":
        """Yield an unused interpreter, *parse*'s trait value on it, and *origin* as AgL's."""
        self._describe(use)
        try:
            with self._calling(parse) as (interpreter, evidence):
                yield (
                    interpreter,
                    evidence,
                    parse_origin_value(
                        origin.kind, origin.config_dir, nominals=self._program.builtin_nominals
                    ),
                )
        except AglFinalCastConversion as exc:
            raise ValueError(exc.message) from exc
        except AglCastConversion as exc:
            raise Unparsed(exc.message) from exc
        except AglRaise as raised:
            raise ValueError(exception_message(raised.exc)) from raised

    def show(
        self, value: "Value", evidence: "IrExpr", field: str | None, *, type_label: str
    ) -> str:
        """The text of *value*, or of its field *field*, for a host message.

        *evidence* is the ``Show`` of *value*; see :meth:`IrInterpreter.show_for_host`.
        """
        interpreter = self._take()
        if field is None:
            return interpreter.show_for_host(value, evidence, type_label=type_label)
        return interpreter.show_field_for_host(
            cast("RecordValue", value), field, evidence, type_label=type_label
        )

    def complete(self, complete: "HostOperand", prefix: str) -> list[str]:
        """Return the candidates for *prefix* of *complete*'s trait value."""
        with self._calling(complete) as (interpreter, evidence):
            return interpreter.run_completions(evidence, prefix)

    @contextmanager
    def _calling(self, operand: "HostOperand") -> "Iterator[tuple[IrInterpreter, TraitValue]]":
        """Yield the interpreter of one call and the value of *operand* on it, evaluating."""
        interpreter = self._take()
        with interpreter.evaluating(own=False):
            yield interpreter, cast("TraitValue", interpreter.evaluate_constant(operand.expr))

    def _take(self) -> IrInterpreter:
        """The interpreter of the next call."""
        interpreter, self._unused = self._unused or self._build(), None
        return interpreter


@contextmanager
def host_interpreter(
    program: "ExecutableProgram",
    *,
    use: str,
    extern_registry: "ExternRegistry",
    get_sandbox_context: "Callable[[], SandboxContext] | None",
    builtin_host_settings: "Mapping[str, Value] | Mapping[str | BuiltinVarKey, Value]",
    process_environment: "Mapping[str, str] | None",
    max_call_depth: int,
    base_frame: "Frame | None" = None,
    function_param_seeds: "Mapping[FunctionParamSlot, Value] | None" = None,
) -> "Iterator[HostInterpreter]":
    """Yield an interpreter over *program* for the host's calls made while *use*.

    It sees the engine settings *builtin_host_settings* and *process_environment*, and the
    module bindings *base_frame* already holds, and *function_param_seeds*, each reading a
    copy of them. Its host session, processes and companion state included, ends on leaving.
    """
    policy = blocked_policy(use)
    settings: dict[str | BuiltinVarKey, Value] = {}
    settings.update(builtin_host_settings)
    host = HostSession(PolicySessionHost(policy), fallback_debug=lambda: False, policy=policy)

    def build() -> IrInterpreter:
        # One copy of both, so a value they share stays shared.
        inputs: dict[str | BuiltinVarKey | FunctionParamSlot, Value] = {
            key: value for key, value in settings.items()
        }
        if function_param_seeds is not None:
            for key, value in function_param_seeds.items():
                inputs[key] = value
        frame, copied = copy_bindings({} if base_frame is None else base_frame, inputs)
        values = {
            key: value for key, value in copied.items() if not isinstance(key, FunctionParamSlot)
        }
        seeds = {key: value for key, value in copied.items() if isinstance(key, FunctionParamSlot)}
        return IrInterpreter(
            program,
            host=host,
            get_sandbox_context=get_sandbox_context,
            extern_registry=extern_registry,
            builtin_host_settings=values,
            process_environment=process_environment,
            max_call_depth=max_call_depth,
            base_frame=None if base_frame is None else frame,
            function_param_seeds=seeds,
        )

    first = build()
    # Served beyond the calls, so ending the host still follows the program's settings.
    with host.serving(first), host.owned():
        yield HostInterpreter(first, build, policy.describe, program)


class HostReading:
    """The readers of a preflight's parameters; a context manager that ends their host.

    Calling it returns the reading of one parameter's text, ``None`` for a parameter without
    ``Parse`` evidence. The host, given by *open* for the decoded engine settings, is opened
    separately for each text or data reading.
    """

    def __init__(
        self,
        evidence: "Mapping[HostParamKey, HostEvidence]",
        open: "Callable[[EngineSettings], AbstractContextManager[HostInterpreter]]",
    ) -> None:
        self._evidence = evidence
        self._open = open
        self._directory_token: Token[Path | None]

    def __enter__(self) -> Self:
        self._directory_token = reading_directory.set(Path.cwd())
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        reading_directory.reset(self._directory_token)

    def __call__(
        self, key: "HostParamKey", subject: str, origin: "ValueOrigin", engine: "EngineSettings"
    ) -> TextReader | None:
        """Return the reading of the text *origin* supplies for *key*, named *subject*."""
        evidence = self._evidence.get(key)
        if evidence is None or evidence.parse is None:
            return None
        parse = evidence.parse
        payload_parse = evidence.payload_parse

        use = f"reading {subject}"

        def read(operand: HostOperand, text: str, derived_text: str | None, derive: bool) -> Value:
            with self._open(engine) as interpreter:
                return interpreter.read(operand, text, origin, use, derived_text, derive)

        @contextmanager
        def planned() -> Iterator[PlanCursor | None]:
            with (
                self._open(engine) as interpreter,
                interpreter.planned(parse, origin, use) as cursor,
            ):
                yield cursor

        return TextReader(
            read=lambda text, derived_text, derive: read(parse, text, derived_text, derive),
            planned=planned,
            wraps=parse.wraps,
            read_payload=(
                lambda text, derived_text, derive: read(payload_parse, text, derived_text, derive)
            )
            if payload_parse is not None
            else None,
        )
