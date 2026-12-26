"""Extern companion loading, callable resolution, and invocation.

This eval-free runtime module owns the extern registry. It imports a
companion module once, resolves declared callables, and invokes each through
the value-directed conversion functions in :mod:`agnette.agl.runtime.boundary`.
Container views remain usable after a call returns and continue to reflect
their underlying AgL containers.
"""

from __future__ import annotations

import contextvars
import dataclasses
import decimal
import functools
import importlib.machinery
import importlib.util
import marshal
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from types import CodeType, MappingProxyType, ModuleType
from typing import TYPE_CHECKING, NamedTuple, Protocol, cast

from agnette.agl.artifact_storage import artifact_entry, read_payload, write_payload
from agnette.agl.diagnostics import AglError, Diagnostic, format_diagnostic_location
from agnette.agl.ir.builtin_nominals import BuiltinNominals
from agnette.agl.ir.contracts import ExceptionFieldEncode, TypeDescriptor
from agnette.agl.ir.ids import FunctionId, NominalId
from agnette.agl.ir.program import FunctionDescriptor, NominalDescriptor, ValueDescriptors
from agnette.agl.ir.type_terms import NominalShape
from agnette.agl.modules.ids import ModuleId
from agnette.agl.runtime.boundary import (
    AglArrayView,
    AglDictView,
    AglException,
    AglJson,
    BoundaryTypeError,
    BoundaryViolation,
    active_contract_encoder,
    active_descriptors,
    active_function_encoder,
    current_descriptors,
    decode_boundary_value,
    encode_boundary_value,
    store_dict_entry,
    synthesize_nominal_classes,
)
from agnette.agl.runtime.processes import ProcessHost, ProcessHostError
from agnette.agl.runtime.return_check import ExpectedReturn, ReturnMismatch, check_return
from agnette.agl.runtime.sessions import SessionHostError, session_error_value
from agnette.agl.runtime.transfer import ImageTransfer, TransferError
from agnette.agl.runtime.type_contracts import TypeContract, build_type_contract
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.cycles import AglCyclicValue, cyclic_value_raise
from agnette.agl.semantics.exceptions import AglRaise, make_builtin_exception
from agnette.agl.semantics.values import (
    ArrayValue,
    DescriptorValue,
    DictValue,
    ExceptionValue,
    FunctionValue,
    TextValue,
    Value,
)
from agnette.agl.type_derivation import derive_type_tree
from agnette.core import fs
from agnette.core.cleanup import cleanup_on_failure, run_cleanup_steps
from agnette.util.scoping import ScopedVar
from agnette.util.text import counted
from agnette.util.unicode import visible_text

if TYPE_CHECKING:
    from agnette.agl.ir.ids import Location
    from agnette.agl.runtime.effect_policy import EffectPolicy
    from agnette.agl.runtime.trace import TraceStore

# These companion module attributes are APIs, never synthesized nominal aliases.
_COMPANION_API_NAMES = frozenset(
    {
        "AglException",
        "ProcessHostError",
        "TransferError",
        "TypeContract",
        "array",
        "dict",
        "json",
        "nominals",
        "option",
        "option_none",
        "option_some",
        "runtime",
        "transfer",
    }
)


@dataclasses.dataclass(frozen=True, slots=True)
class _StateEntry:
    """One companion state value with its closer, debug retention, and fork hook."""

    value: object
    close: Callable[[object], None] | None
    keep_in_debug: bool
    fork: Callable[[object], object] | None


def _close_entries(entries: Iterable[_StateEntry], *, debug: bool = False) -> None:
    """Close *entries* in reverse order, skipping closer-less and debug-kept ones."""
    run_cleanup_steps(
        [
            functools.partial(entry.close, entry.value)
            for entry in reversed(list(entries))
            if entry.close is not None and not (debug and entry.keep_in_debug)
        ]
    )


class ForkedEntries:
    """The child's state entries made by the fork hooks, owned by the parent until consumed.

    :meth:`ExternRuntimeState.enter_forked_child` hands them to the child;
    :meth:`abort` closes them in the parent when the fork does not happen.
    After a parent's successful fork it simply drops them unclosed.
    """

    __slots__ = ("_entries",)

    def __init__(self, entries: dict[str, _StateEntry]) -> None:
        self._entries = entries

    def _take(self) -> dict[str, _StateEntry]:
        """Release the entries to a new owner; later :meth:`abort` calls close nothing."""
        entries, self._entries = self._entries, {}
        return entries

    def abort(self) -> None:
        """Close the entries that no child took."""
        _close_entries(self._take().values())


class ExternRuntimeState:
    """Mutable companion state belonging to one host session.

    The host session creates and closes it, across entries in the REPL. State is per process:
    a forked child keeps only the entries its fork hooks made, and the entries it
    inherited stay inert (see :meth:`enter_forked_child`).
    """

    __slots__ = ("_entries", "_inherited")

    def __init__(self) -> None:
        self._entries: dict[str, _StateEntry] = {}
        # Entries of ancestor processes: referenced until exit, never closed or returned.
        self._inherited: list[dict[str, _StateEntry]] = []

    def get_or_create[T](
        self,
        key: str,
        factory: Callable[[], T],
        close: Callable[[T], None] | None = None,
        *,
        keep_in_debug: bool = False,
        fork: Callable[[T], T] | None = None,
    ) -> T:
        """Return this state's value for *key*, creating it (with its closer) once when absent.

        *close*, when given, is recorded beside the value on this creating
        call and later invoked with that same value by :meth:`close_all`,
        except under ``debug`` when *keep_in_debug* is set. *fork*, when
        given, makes the value a forked child starts with
        (see :meth:`prepare_fork`).
        """
        if key not in self._entries:
            self._entries[key] = _StateEntry(
                factory(),
                cast("Callable[[object], None] | None", close),
                keep_in_debug,
                cast("Callable[[object], object] | None", fork),
            )
        return cast("T", self._entries[key].value)

    def close_all(self, *, debug: bool = False) -> None:
        """Close every registered value once, in reverse creation order, then clear the bag.

        Each closer receives the value it was registered for. A second call
        is a no-op. A value registered with no closer, or with
        ``keep_in_debug`` while *debug* is set, is simply dropped.
        Entries inherited from a parent process are not touched.
        """
        entries = list(self._entries.values())
        self._entries.clear()
        _close_entries(entries, debug=debug)

    def prepare_fork(self) -> ForkedEntries:
        """Run every fork hook in the parent, producing the child's entries.

        Each carries its source's closer, debug retention, and hook. A hook
        failure closes the values already produced and propagates. No existing
        entry is changed.
        """
        produced: dict[str, _StateEntry] = {}
        with cleanup_on_failure(
            lambda: _close_entries(produced.values()), label="fork hook rollback"
        ):
            # A snapshot: a hook may create state.
            for key, entry in list(self._entries.items()):
                if entry.fork is not None:
                    produced[key] = dataclasses.replace(entry, value=entry.fork(entry.value))
        return ForkedEntries(produced)

    def enter_forked_child(self, forked: ForkedEntries) -> None:
        """Become the forked child's state: current entries turn inert, *forked*'s are installed.

        Inherited entries are never closed or returned, so a key created in
        the child calls its factory afresh unless a hook made its entry.
        """
        self._inherited.append(self._entries)
        self._entries = forked._take()


@dataclasses.dataclass(frozen=True, slots=True)
class ActiveCall:
    """One extern call's active companion state, process host, trace destination, module, and site.

    Bundled into a single context variable so :meth:`ExternRegistry.invoke`
    activates one object for the call rather than several, and ``runtime.state``,
    ``runtime.processes`` and ``runtime.trace`` all read it.

    *location* is this call's own site (plain data, not yet resolved).
    *resolve_span* maps it to the attributed (span, owning module) a trace
    record uses -- the interpreter's ``_user_site``, bound once per
    interpreter and reused across every call, so activating a call never
    allocates a closure. Called only when a companion actually reads the
    span (a trace record is written). *effect_policy* restricts the call's effects.
    *shown_exception* is the interpreter's account of an exception by its own ``Show``.
    """

    state: ExternRuntimeState
    processes: ProcessHost
    trace_store: "TraceStore"
    module_id: ModuleId
    location: "Location | None"
    resolve_span: "Callable[[Location | None], tuple[Location | None, ModuleId | None]]"
    effect_policy: "EffectPolicy | None" = None
    shown_exception: "Callable[[ExceptionValue], str | None] | None" = None


class _CompanionRuntime:
    """Route companion state and tracing to the interpreter active in this call context."""

    __slots__ = ("_active_call", "_detached_state")

    def __init__(self) -> None:
        self._active_call: contextvars.ContextVar[ActiveCall | None] = contextvars.ContextVar(
            "agl_extern_active_call", default=None
        )
        # Direct companion use outside evaluation remains useful to host tests
        # and tools, but evaluation always supplies its interpreter-owned state.
        self._detached_state = ExternRuntimeState()

    def activate(self, call: ActiveCall | None) -> AbstractContextManager[None]:
        """Make *call* visible to a companion for the dynamic call extent."""
        if call is None:
            # Absent evaluator state must not shadow an enclosing activation.
            return nullcontext()
        return ScopedVar(self._active_call, call)

    def state[T](
        self,
        key: str,
        factory: Callable[[], T],
        close: Callable[[T], None] | None = None,
        *,
        keep_in_debug: bool = False,
        fork: Callable[[T], T] | None = None,
    ) -> T:
        """Get companion-local state scoped to the active interpreter's host session.

        *close*, given on the call that creates the value, runs once when the
        host session ends (or, for a detached call, when
        :func:`close_detached_state` is called) -- unless *keep_in_debug* is
        set and the session ends with ``std/config::debug`` on.

        State is per process. A forked child starts empty except for the
        values *fork* made in the parent just before the fork
        (``fork(value) -> child_value``, closed by the same *close*);
        without *fork*, the child creates its own value on first use.
        """
        active = self._active_call.get()
        state = active.state if active is not None else self._detached_state
        return state.get_or_create(key, factory, close, keep_in_debug=keep_in_debug, fork=fork)

    @property
    def processes(self) -> ProcessHost:
        """The active interpreter's process host.

        Raises :class:`ProcessHostError` outside an extern call: there is no host to fork from.
        """
        active = self._active_call.get()
        if active is None:
            raise ProcessHostError("runtime.processes is available only during an extern call")
        return active.processes

    @property
    def effect_policy(self) -> "EffectPolicy | None":
        """The policy restricting effects; ``None`` if none does, or outside an extern call."""
        active = self._active_call.get()
        return None if active is None else active.effect_policy

    def shown_exception(self, exception: "ExceptionValue") -> str | None:
        """The text of *exception* by its own ``Show`` instance.

        ``None`` if it has none, or outside an extern call. A ``show`` that fails gives
        ``<Type>``.
        """
        active = self._active_call.get()
        if active is None or active.shown_exception is None:
            return None
        return active.shown_exception(exception)

    def tracing(self) -> bool:
        """Whether :meth:`trace` would record: an active call whose store is writing.

        Lets a companion skip building a payload that tracing, off by
        default, would discard.
        """
        active = self._active_call.get()
        return active is not None and active.trace_store.path is not None

    def trace(self, kind: str, payload: dict[str, object]) -> None:
        """Emit a companion trace record tagged with the active call's origin and span.

        A silent no-op outside an active extern call (detached companion use),
        and when tracing is off. The origin (the extern's declaring module's
        display path) is computed only once the store is confirmed to be
        writing, and so is the attributed span and its owning module
        (``site``) -- resolving either walks the active call-site stack.
        """
        active = self._active_call.get()
        if active is not None and active.trace_store.path is not None:
            span, site = active.resolve_span(active.location)
            active.trace_store.companion_record(
                active.module_id.display(),
                kind,
                payload,
                span,
                site.display() if site is not None else None,
            )

    def active_location(self) -> "Location | None":
        """The raw call site of the extern call active in this context, if any.

        Read by ``IrInterpreter._invoke_crossed_function`` for a companion
        callback: it has no AgL call site of its own, so it inherits the
        outer call's site, left unresolved so it stays paired with its module.
        """
        active = self._active_call.get()
        return None if active is None else active.location

    def call_site(self) -> str | None:
        """The active call's attributed site as ``path:line:col``, placed as trace records are.

        ``None`` outside an extern call, or when no site is known.
        """
        active = self._active_call.get()
        if active is None:
            return None
        file, line, col = active.trace_store.locate(active.resolve_span(active.location)[0])
        site = Diagnostic(message="", line=line, column=col, source_label=file)
        return format_diagnostic_location(site) or None


_COMPANION_RUNTIME = _CompanionRuntime()


def active_call_location() -> "Location | None":
    return _COMPANION_RUNTIME.active_location()


def active_call_site() -> str | None:
    return _COMPANION_RUNTIME.call_site()


def close_detached_state() -> None:
    """Close the fallback state bag used by a companion called outside evaluation.

    For tests and tools only: evaluation always closes its own
    interpreter-owned state at the run boundary instead.
    """
    _COMPANION_RUNTIME._detached_state.close_all()


class ExternImportError(AglError):
    """A companion module raised while its top-level code was executed.

    Raised by :meth:`ExternRegistry.load_companion`; the pipeline converts it
    into a load-time diagnostic naming the AgL module.
    """

    def __init__(self, module_id: ModuleId, message: str) -> None:
        super().__init__(f"module {module_id.display()!r}: {message}")


class ExternResolutionError(AglError):
    """A companion has no callable attribute matching a declared extern name.

    Raised by :meth:`ExternRegistry.resolve`; the pipeline converts it into a
    load-time diagnostic naming the AgL module and the extern function.
    """

    def __init__(self, module_id: ModuleId, name: str, companion: str) -> None:
        super().__init__(
            f"module {module_id.display()!r} extern {name!r}: companion {companion} has no "
            "callable attribute of that name"
        )


def _optimize_level() -> int:
    """Return the interpreter's ``-O`` level; compiled bytecode differs per level."""
    return sys.flags.optimize


class _CompanionBytecodeLoader(importlib.machinery.SourceFileLoader):
    """A source-authoritative loader caching bytecode outside ``__pycache__``.

    CPython's source loader caches compiled bytecode in a ``__pycache__``
    directory next to the module it imports.  A companion is imported from
    wherever its AgL module lives, including an installed package's immutable
    store tree, which AgM must never write into: unrecorded files there are
    not part of the package and would strand its removal.  This loader instead
    reads and writes the AgL artifact cache, keyed by compiler digest,
    canonical path, optimization level, and the file identity stamp the
    registry already validated before choosing to import, so a stamp-changing
    edit never serves bytecode compiled from the earlier version. An entry is
    written only once that stamp is settled (:func:`agnette.core.fs.is_settled`).
    """

    def __init__(self, fullname: str, path: str, stamp: fs.IdentityStamp) -> None:
        super().__init__(fullname, path)
        self._stamp = stamp

    def get_code(self, fullname: str) -> CodeType:
        """Return *fullname*'s code from the bytecode cache, else compile and cache it."""
        path = Path(self.path)
        key = repr((os.fsencode(path), _optimize_level())).encode()
        entry, identity = artifact_entry(key, "pyc", validator=repr(self._stamp).encode())
        payload = read_payload(entry, identity)
        if payload is not None:
            try:
                cached = cast(object, marshal.loads(payload))
            except (ValueError, EOFError, TypeError):
                cached = None
            if isinstance(cached, CodeType):
                # The registry stamped the companion before constructing this
                # loader. Revalidate immediately before serving its cached
                # code: the file could have changed or vanished while the
                # cache payload was being read.
                try:
                    if fs.identity_stamp(path) == self._stamp:
                        return cached
                except OSError:
                    pass

        source_path = self.get_filename(fullname)
        observed_ns = time.time_ns()
        code = self.source_to_code(self.get_data(source_path), source_path)
        # Publish only if the file still has the registry's stamp and that stamp
        # predates the read by the settle window (git's racy-entry rule); a
        # vanished file just skips the write.
        try:
            current_stamp = fs.identity_stamp(path)
        except OSError:
            return code
        if current_stamp == self._stamp and fs.is_settled(current_stamp[0], observed_ns):
            write_payload(entry, identity, marshal.dumps(code))
        return code


# ---------------------------------------------------------------------------
# ExternRegistry
# ---------------------------------------------------------------------------


class CallableProxyError(RuntimeError):
    """An AgL callback was invoked outside its active interpreter window."""


class ExternCallWindow:
    """Track one interpreter's active extern calls and their owning thread.

    An interpreter owns this guard rather than its shared
    :class:`ExternRegistry`: multiple interpreters can safely use one
    registry, but a callback belongs to the interpreter that encoded it.
    """

    __slots__ = ("_depth", "_lock", "_thread")

    def __init__(self) -> None:
        self._depth = 0
        self._lock = threading.Lock()
        self._thread: int | None = None

    @contextmanager
    def active(self) -> Iterator[None]:
        """Open a nestable callback window on this interpreter's thread."""
        thread_id = threading.get_ident()
        with self._lock:
            if self._thread is None:
                self._thread = thread_id
            elif self._thread != thread_id:
                raise CallableProxyError(
                    "an interpreter extern call is already active on another thread"
                )
            self._depth += 1
        try:
            yield
        finally:
            with self._lock:
                self._depth -= 1
                if self._depth == 0:
                    self._thread = None

    def require_active(self) -> None:
        """Require this interpreter's active extern call on its owning thread."""
        with self._lock:
            if self._depth != 0 and self._thread == threading.get_ident():
                return
        raise CallableProxyError(
            "AgL callbacks may run only on the owning interpreter thread during an extern call"
        )


class _FunctionInvoker(Protocol):
    """The evaluator-owned execution hook for one crossed AgL function value."""

    def __call__(self, args: tuple[Value, ...]) -> Value: ...


def companion_exception(raised: AglRaise) -> AglException:
    """The exception an AgL raise is to the companion frames it unwinds through."""
    return AglException(raised.exc, span=raised.span)


class AglCallableProxy:
    """A Python callable backed by an AgL function value during an extern call.

    The evaluator supplies execution while this runtime-side adapter owns
    Python argument/result conversion and the invocation-window guard.
    """

    __slots__ = ("_arity", "_function", "_require_active_window", "_invoke")

    def __init__(
        self,
        *,
        arity: int,
        function: FunctionValue,
        require_active_window: Callable[[], None],
        invoke: _FunctionInvoker,
    ) -> None:
        self._arity = arity
        self._function = function
        self._require_active_window = require_active_window
        self._invoke = invoke

    def __call__(self, *args: object) -> object:
        self._require_active_window()
        if len(args) != self._arity:
            raise TypeError(
                f"AgL callback expected {counted(self._arity, 'positional argument')}, "
                f"got {len(args)}"
            )
        try:
            values = tuple(decode_boundary_value(arg) for arg in args)
        except BoundaryViolation as exc:
            raise BoundaryTypeError(str(exc)) from exc
        try:
            return encode_boundary_value(self._invoke(values), current_descriptors())
        except AglRaise as exc:
            raise companion_exception(exc) from exc


class ExternCallable(Protocol):
    """A resolved companion callable: positional arguments in, one value out.

    A structural protocol rather than ``Callable[..., object]``: the latter's
    ellipsis argument spec is an implicit ``Any`` under strict typing, so a
    resolved callable threaded through :meth:`ExternRegistry.invoke` would
    trip Any-detection at every call site that merely holds or passes it
    (not just where it is invoked).  A plain ``*args`` signature is exactly
    the shape ``invoke`` needs — positional encoded arguments, one result —
    without that pitfall.
    """

    def __call__(self, *args: object) -> object: ...


_NO_FUNCTIONS: Mapping[FunctionId, FunctionDescriptor] = MappingProxyType({})
_NO_EXCEPTION_FIELD_ENCODES: Mapping[NominalId, tuple[ExceptionFieldEncode, ...]] = (
    MappingProxyType({})
)


def _comparable_shape(descriptor: NominalDescriptor) -> tuple[object, tuple[bool, ...]]:
    """*descriptor*'s shape with its lowered field defaults projected onto presence only.

    A builtin nominal's identity recurs across every REPL entry's freshly
    linked program, each with its own linker-allocated ``SourceId``
    numbering (``ir.ids.SourceId`` is unique within one
    ``ExecutableProgram``, not across them). A field default's lowered
    ``IrExpr`` is rebuilt from the same declaration on every relink,
    identical but for that renumbering. The expressions cannot otherwise
    differ for one identity -- a redeclaration mints a new one -- so only
    *which* fields carry a default takes part in the comparison, not the
    expressions themselves. ``field_defaults=()`` alone would not do: the
    replaced descriptor's own ``__post_init__`` renormalizes an empty tuple
    back to all-``None`` (mirroring ``TypeDef.field_has_default``), so the
    presence pattern must be captured separately, before that happens.

    A trait's slots take no part: the hidden ones follow from the function bodies its
    default bodies call, which an edited dependency changes under one identity, and a
    companion reads none of them.
    """
    if descriptor.is_trait:
        descriptor = dataclasses.replace(
            descriptor, fields=(), field_json_names=(), field_defaults=()
        )
    return (
        dataclasses.replace(descriptor, field_defaults=()),
        tuple(default is not None for default in descriptor.field_defaults),
    )


class _Companion(NamedTuple):
    """One import of a companion file."""

    path: Path
    stamp: fs.IdentityStamp
    module: ModuleType
    nominals: dict[tuple[str, ...], NominalId]  # those the import could name


class ExternRegistry:
    """Imports extern companions, resolves their callables, and invokes them.

    Two-step resolution mirrors the way the pipeline discovers externs by
    module: :meth:`load_companion` imports a module's companion once per
    version of the file (cached per canonical path, so re-importing an
    unchanged file — even for a different module id sharing it — is a no-op,
    while an edited one is imported again, as is one for a module linked anew
    with new types); :meth:`resolve` then looks
    up one already-loaded companion's callable by name, caching each
    successful lookup so repeated invocations of the
    same extern skip the attribute lookup.  Each linking of a module, its
    *generation*, is bound to a companion of its own.  If one is later remapped to
    a different companion module, its cached callables are
    discarded.  :meth:`invoke` is the single chokepoint that turns every runtime
    failure crossing the boundary into a catchable ``ExternError``, mirroring
    the agent value dispatcher.
    """

    def __init__(self) -> None:
        self._by_path: dict[Path, _Companion] = {}
        self._by_module: dict[tuple[ModuleId, int], _Companion] = {}
        self._resolved: dict[tuple[ModuleId, int], dict[str, ExternCallable]] = {}
        self._nominal_classes: dict[NominalId, type[object]] = {}
        self._nominal_by_id: dict[NominalId, NominalDescriptor] = {}
        self._function_by_id: dict[FunctionId, FunctionDescriptor] = {}
        self._exception_field_encodes: dict[NominalId, tuple[ExceptionFieldEncode, ...]] = {}
        # Keyed by descriptor value (hash cached on the descriptor), so the cache is bounded by
        # the distinct types a session sees: a composed descriptor is a fresh object per run
        # but equal to its twins.
        self._type_contracts: dict[TypeDescriptor, TypeContract] = {}
        # One token per registry, i.e. per host session: a forked child shares it.
        self._transfer = ImageTransfer()

    def set_nominals(
        self,
        descriptors: dict[NominalId, NominalDescriptor],
        *,
        functions: Mapping[FunctionId, FunctionDescriptor] = _NO_FUNCTIONS,
        exception_field_encodes: Mapping[
            NominalId, tuple[ExceptionFieldEncode, ...]
        ] = _NO_EXCEPTION_FIELD_ENCODES,
    ) -> None:
        """Materialize this program's companion-visible nominal classes, insert-only.

        A nominal identity's layout is fixed at its declaration, so a class
        is synthesized for an identity at most once -- the first call that
        carries it. A companion reference captured before a later
        redeclaration -- a module global, a closure, a default argument --
        therefore stays valid, still denoting the declaration it was
        captured from, rather than following the redeclaration.

        The per-identity descriptor snapshot is refreshed on every call
        regardless, because ``NominalDescriptor.bears_name_path`` -- whether
        this identity is the one its name path currently resolves to -- can
        flip from one call to the next as a later declaration supersedes it;
        :meth:`_agl_module` consults that snapshot to decide which identity a
        companion's bare/dotted nominal lookup resolves to at import time.

        *functions* and *exception_field_encodes* accumulate alongside
        *descriptors* into the same program descriptor view
        :meth:`_program_descriptors` publishes for a companion import (see
        :meth:`load_companion`), so a view a companion builds at import time
        renders correctly. Omitted by direct-registry callers that never need
        that view -- companion import without it still succeeds, just with no
        nominal/function spellings recorded yet.
        """
        if self_validation_enabled():
            for nominal, descriptor in descriptors.items():
                previous = self._nominal_by_id.get(nominal)
                if previous is not None and _comparable_shape(previous) != _comparable_shape(
                    descriptor
                ):
                    raise AssertionError(
                        f"nominal {nominal!r} re-registered with a different shape: "
                        f"{previous!r} -> {descriptor!r}"
                    )

        new_ids = descriptors.keys() - self._nominal_classes.keys()
        if new_ids:
            classes = synthesize_nominal_classes(
                (descriptors[nominal] for nominal in new_ids), self._nominal_classes
            )
            self._nominal_classes.update(classes)
        self._nominal_by_id.update(descriptors)
        self._function_by_id.update(functions)
        self._exception_field_encodes.update(exception_field_encodes)

    def _program_descriptors(self) -> ValueDescriptors:
        """The program descriptor view accumulated by :meth:`set_nominals`.

        Published for a companion import's extent by :meth:`load_companion`,
        mirroring how :meth:`invoke` publishes the same kind of view for a
        call's extent -- so a view a companion builds at either site keeps a
        real, non-empty descriptor slot rather than the detached one in
        :mod:`agnette.agl.runtime.boundary`.
        """
        return ValueDescriptors(
            nominals=self._nominal_by_id,
            functions=self._function_by_id,
            exception_field_encodes=self._exception_field_encodes,
        )

    def _nameable_nominals(self) -> dict[tuple[str, ...], NominalId]:
        """The nominals a companion import can name now, by identity path.

        Only identities that currently bear their own name path
        (``NominalDescriptor.bears_name_path``) are exposed: a superseded
        declaration and a declaration from an unpromoted REPL entry share
        their name path with the declaration that now owns it, so including
        them would make ``leaves`` collide on that path and would leave a
        stale identity reachable by a fresh companion import. Which identity
        wins is therefore decided by the type table's name index (threaded
        through ``bears_name_path``), never by insertion order.

        The host's reserved fallback identities are left out as well: they
        belong to no module, so there is no ``nominals.<path>`` a companion
        could address them by. A companion that needs one of those built-ins
        addresses a real declaration instead, which the module it belongs to
        imports.
        """
        return {
            _nominal_identity_path(descriptor): nominal
            for nominal in self._nominal_classes
            if (descriptor := self._nominal_by_id[nominal]).bears_name_path
            and not descriptor.module_id.is_reserved
        }

    def _agl_module(self, nameable: Mapping[tuple[str, ...], NominalId]) -> ModuleType:
        """Build the temporary ``agl`` module exposed while importing a companion.

        *nameable* is :meth:`_nameable_nominals`.
        """
        module = ModuleType("agl")
        setattr(module, "array", _array)
        setattr(module, "dict", _dict)
        setattr(module, "json", AglJson)
        setattr(module, "AglException", AglException)
        setattr(module, "TypeContract", TypeContract)
        setattr(module, "TransferError", TransferError)
        setattr(module, "ProcessHostError", ProcessHostError)
        setattr(module, "transfer", self._transfer)
        setattr(module, "runtime", _COMPANION_RUNTIME)
        nominals = ModuleType("agl.nominals")
        setattr(module, "nominals", nominals)
        leaves = {path: self._nominal_classes[nominal] for path, nominal in nameable.items()}
        option_cls = leaves.get(("std", "option", "Option"))
        if option_cls is not None:
            setattr(module, "option_none", functools.partial(_option_none, option_cls))
            setattr(module, "option_some", functools.partial(_option_some, option_cls))
            setattr(module, "option", functools.partial(_option, option_cls))
        _build_nominal_namespace(nominals, leaves)
        names: dict[str, list[type[object]]] = {}
        for cls in leaves.values():
            names.setdefault(cls.__name__, []).append(cls)
        for name, classes in names.items():
            if len(classes) == 1 and name not in _COMPANION_API_NAMES:
                setattr(module, name, classes[0])
        return module

    def holds_current(self, companion_path: Path) -> bool:
        """Whether *companion_path* was imported at its current version."""
        canonical = companion_path.resolve()
        cached = self._by_path.get(canonical)
        if cached is None:
            return False
        try:
            return cached.stamp == fs.identity_stamp(canonical)
        except OSError:
            return False

    def load_companion(
        self, module_id: ModuleId, companion_path: Path, generation: int = 0
    ) -> ModuleType:
        """Import *companion_path* for *generation* of *module_id*, executing it once per version.

        Registered in ``sys.modules`` under a synthetic name for the duration
        of the import only (no ``sys.path`` manipulation — the companion may
        still import installed packages absolutely).  A companion already
        imported for a different module id under the same canonical path is
        reused without re-running its top-level code, which is what keeps a
        shared companion's top level from running twice.

        That reuse is conditional on the file's identity stamp, so an edited
        companion is imported again rather than serving the code a long-lived
        process happened to read first.  The fresh import produces a new module
        object, and :meth:`_bind_module` drops the callables resolved from the
        old one; a value already handed out keeps denoting the version it was
        taken from, as a superseded declaration does.

        A generation keeps its companion while the file is unchanged. A new one
        reuses an import only if every nominal that import could name is still
        the one bearing its name: the companion may have captured any of them.

        Runs the companion's top-level code under :meth:`_program_descriptors`,
        so a view or record it builds at module level -- e.g. ``agl.array``
        over synthesized nominal instances -- renders correctly by ``repr``
        after the import returns, the same guarantee an extern call gets from
        :meth:`invoke`.
        """
        canonical = companion_path.resolve()
        try:
            stamp = fs.identity_stamp(canonical)
        except OSError as exc:
            # The companion was recorded when the loader saw it and may since
            # have been removed or made unreadable; that reads as a failure to
            # import it, which callers already turn into a diagnostic.
            raise self._import_error(module_id, canonical, exc) from exc
        key = (module_id, generation)
        bound = self._by_module.get(key)
        if bound is not None and (bound.path, bound.stamp) == (canonical, stamp):
            return bound.module
        nameable = self._nameable_nominals()
        cached = self._by_path.get(canonical)
        if (
            cached is not None
            and cached.stamp == stamp
            and cached.nominals.items() <= nameable.items()
        ):
            return self._bind_companion(key, cached)

        synthetic_name = (
            f"agm_agl_extern_companion__{module_id.synthetic_name_component()}"
            f"__{len(self._by_path)}"
        )
        loader = _CompanionBytecodeLoader(synthetic_name, str(canonical), stamp)
        # A supplied source-file loader always yields a spec with that loader set.
        spec = cast(
            importlib.machinery.ModuleSpec,
            importlib.util.spec_from_file_location(synthetic_name, canonical, loader=loader),
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[synthetic_name] = module
        previous_agl = sys.modules.get("agl")
        sys.modules["agl"] = self._agl_module(nameable)
        try:
            with active_descriptors(self._program_descriptors()):
                loader.exec_module(module)
        except Exception as exc:
            raise self._import_error(module_id, canonical, exc) from exc
        finally:
            sys.modules.pop(synthetic_name, None)
            if previous_agl is None:
                sys.modules.pop("agl", None)
            else:
                sys.modules["agl"] = previous_agl

        imported = _Companion(canonical, stamp, module, nameable)
        self._by_path[canonical] = imported
        return self._bind_companion(key, imported)

    @staticmethod
    def _import_error(module_id: ModuleId, canonical: Path, cause: Exception) -> ExternImportError:
        reason = _python_error_text(cause, visible_text(str(cause)))
        return ExternImportError(module_id, f"companion {canonical} failed to import: {reason}")

    def _bind_companion(self, key: tuple[ModuleId, int], companion: _Companion) -> ModuleType:
        """Bind a module generation to *companion*, dropping its resolved callables."""
        self._by_module[key] = companion
        self._resolved[key] = {}
        return companion.module

    def loaded_companion(self, module_id: ModuleId) -> ModuleType | None:
        """The companion of the latest generation of *module_id*, if any is loaded."""
        return next(
            (
                bound.module
                for (mid, _), bound in reversed(self._by_module.items())
                if mid == module_id
            ),
            None,
        )

    def resolve(self, module_id: ModuleId, name: str, generation: int = 0) -> ExternCallable:
        """Return the callable named *name* of the companion of *generation* of *module_id*.

        :meth:`load_companion` must have been called for that generation first.
        Resolution happens once per generation and name — the effects
        layer calls this on every extern invocation, so a successful lookup
        is cached and returned on subsequent calls without re-consulting the
        companion module.  Failures are load-time (surfaced once, before any
        invocation reaches ``resolve`` again) and are never cached.

        :raises ExternResolutionError: when the companion has no attribute
            named *name*, or that attribute is not callable.
        """
        # load_companion is always called for the generation before resolve.
        key = (module_id, generation)
        resolved = self._resolved[key]
        cached = resolved.get(name)
        if cached is not None:
            return cached

        module = self._by_module[key].module
        value: object = cast(object, getattr(module, name, None))
        if not callable(value):
            # A companion is always loaded from a file.
            raise ExternResolutionError(module_id, name, str(module.__file__))
        resolved[name] = value
        return value

    def invoke(
        self,
        function_name: str,
        fn: ExternCallable,
        args: Sequence[Value],
        *,
        nominals: BuiltinNominals,
        descriptors: ValueDescriptors,
        returns: ExpectedReturn | None,
        shapes: Mapping[NominalId, NominalShape],
        function_encoder: Callable[[FunctionValue], object] | None = None,
        active_call: ActiveCall | None = None,
        accepts_descriptors: bool = False,
    ) -> Value:
        """Cross the boundary for one extern call: encode, call, and decode.

        Encodes *args* by their runtime value class, calls *fn*, and decodes
        its result by Python type. The companion is trusted to return the declared
        type; only a self-validating run passes *returns* (that type) to check it.
        A return value with no boundary representation, a checked
        return value of the wrong type, and an ordinary exception raised by *fn*,
        all become catchable ``ExternError`` values; ``python_type`` is empty
        for an unsupported representation and otherwise names the Python
        exception class. A companion repr'ing a cyclic view -- while *fn*
        runs, or while this builds an ``ExternError`` message from an
        exception *fn* raised -- raises ``AglCyclicValue``, which becomes
        ``CyclicValueError`` instead. A :class:`SessionHostError` escaping
        *fn* becomes the catchable ``SessionError`` that the evaluator raises
        for the same host failure. Retained views remain live after the call,
        except for reads of a function-valued field or element, which need the
        encoder this call publishes.

        *nominals* resolves the ``ExternError``/``CyclicValueError``/
        ``SessionError`` nominal.
        *descriptors* resolves the nominal/function spellings this call's
        arguments render with -- an unknown-nominal message, or a view's own
        ``repr`` -- and is published for the call's extent so a companion's
        own ``agl.array``/``agl.dict``/nominal construction picks it up too;
        every view or record view this call mints keeps it in its own slot,
        so it keeps rendering correctly after the call returns. Both are
        required: a caller that invokes without a real program (e.g. a direct
        unit test) passes the shipped standard library's own identities and
        an empty descriptor view explicitly, rather than a default silently
        standing in for the wrong program.
        *active_call* bundles the evaluator-owned companion state, trace
        store, module id, and call-site span, activated together for this
        call so ``runtime.state``/``runtime.trace`` inside *fn* reach them;
        absent direct callers use detached host state and a no-op trace
        instead.
        *function_encoder* turns an AgL function value (a closure or a
        constructor) into a callable proxy and is published for the call's
        extent, so every function value a companion reaches
        -- through an argument, a retained view, or a nested container --
        encodes through the interpreter it is running under. Like
        *active_call*, it is scoped to this call's context: a thread the
        companion spawns sees it only if it runs in a copy of that context.
        *shapes* is the program's ``nominal_shapes``, from which a descriptor's
        ``TypeTree`` is derived.
        *accepts_descriptors* lets the leading evidence descriptors of an
        extern call cross as their cached :class:`TypeContract`,
        likewise scoped; ``False`` (any other call) shadows an enclosing call's resolver.
        """
        with (
            active_function_encoder(function_encoder),
            active_descriptors(descriptors),
            active_contract_encoder(
                (lambda value: self._type_contract(value, shapes)) if accepts_descriptors else None
            ),
        ):
            encoded_args = [encode_boundary_value(arg, descriptors) for arg in args]
            try:
                with (
                    _COMPANION_RUNTIME.activate(active_call),
                    decimal.localcontext(),
                ):
                    result = fn(*encoded_args)
            except AglException as exc:
                raise AglRaise(exc.value, span=exc.span) from exc
            except SessionHostError as exc:
                raise AglRaise(session_error_value(exc, nominals)) from exc
            except AglCyclicValue as exc:
                raise cyclic_value_raise(nominals=nominals) from exc
            except Exception as exc:
                try:
                    detail = visible_text(str(exc))
                except AglCyclicValue as cyclic_exc:
                    raise cyclic_value_raise(nominals=nominals) from cyclic_exc
                raise _extern_error(
                    function_name,
                    f"Extern '{function_name}' raised {_python_error_text(exc, detail)}",
                    python_type=type(exc).__name__,
                    nominals=nominals,
                ) from exc

            try:
                value = decode_boundary_value(result)
                if returns is not None:
                    check_return(value, returns)
                return value
            except ReturnMismatch as exc:
                raise _extern_error(
                    function_name,
                    f"Extern '{function_name}' returned a value of the wrong type: {exc}",
                    python_type="",
                    nominals=nominals,
                ) from exc
            except BoundaryViolation as exc:
                raise _extern_error(
                    function_name,
                    f"Extern '{function_name}' returned a value that cannot reach AgL: {exc}",
                    python_type="",
                    nominals=nominals,
                ) from exc
            except Exception as exc:
                raise _extern_error(
                    function_name,
                    f"Extern '{function_name}' return value validation failed: {exc}",
                    python_type=type(exc).__name__,
                    nominals=nominals,
                ) from exc

    def _type_contract(
        self, value: DescriptorValue, shapes: Mapping[NominalId, NominalShape]
    ) -> TypeContract:
        """Return *value*'s ``TypeContract``, built once per descriptor alongside the classes.

        The tree derives from the descriptor's ``term`` and *shapes*. The memo key (the
        descriptor, whose term is closed) determines the tree: ``NominalId``s are
        program-global, so equal terms have equal shapes in every program, REPL
        redefinitions included (they mint new ids).
        """
        descriptor = value.descriptor
        contract = self._type_contracts.get(descriptor)
        if contract is None:
            contract = build_type_contract(
                derive_type_tree(descriptor.term, shapes),
                descriptor.label,
                self._nominal_classes,
            )
            self._type_contracts[descriptor] = contract
        return contract


def _nominal_identity_path(descriptor: NominalDescriptor) -> tuple[str, ...]:
    """Return a nominal's namespace path, rooted by module then scope.

    A module with no path identity of its own roots at ``entry`` instead.

    Only identities that belong to a real module reach here; the reserved
    sentinel has no path and is filtered out by :meth:`Externs._agl_module`.
    """
    if descriptor.module_id.is_entry:
        return ("entry", *descriptor.scope_path, descriptor.declared_name)
    return (
        *descriptor.module_id.segments,
        *descriptor.scope_path,
        descriptor.declared_name,
    )


def _build_nominal_namespace(root: ModuleType, leaves: dict[tuple[str, ...], type[object]]) -> None:
    """Expose every nominal under its identity path in one order-independent pass.

    A path segment that is itself a nominal's own identity path becomes that
    nominal's class rather than a plain namespace module, so a scope and a
    nominal may legally share a name: the class serves as both the leaf
    value and, for anything nested under it, the namespace container.
    """
    containers: dict[tuple[str, ...], object] = {(): root}

    def container_for(path: tuple[str, ...]) -> object:
        cached = containers.get(path)
        if cached is not None:
            return cached
        leaf = leaves.get(path)
        node: object = leaf if leaf is not None else ModuleType(f"{root.__name__}.{'.'.join(path)}")
        setattr(container_for(path[:-1]), path[-1], node)
        containers[path] = node
        return node

    for path in leaves:
        container_for(path)


def _python_error_text(exc: Exception, detail: str) -> str:
    """The class of the Python *exc*, then its message *detail* when it has one."""
    name = type(exc).__name__
    return f"{name}: {detail}" if detail else name


def _extern_error(
    function_name: str,
    message: str,
    *,
    python_type: str,
    nominals: BuiltinNominals,
) -> AglRaise:
    """Build the ``AglRaise(ExternError)`` carrier shared by every invoke failure."""
    return AglRaise(
        make_builtin_exception(
            "ExternError",
            message,
            nominals=nominals,
            fields={
                "function": TextValue(function_name),
                "python-type": TextValue(python_type),
            },
        )
    )


def _array(values: Sequence[object]) -> AglArrayView:
    """Construct the companion representation of a new AgL array.

    Bound as ``agl.array`` for the duration of a companion import (see
    ``ExternRegistry._agl_module``); a companion calls this with no
    descriptors of its own, so the new view's slot takes the active extern
    call's descriptors (or the empty detached view outside any call).
    """
    return AglArrayView(
        ArrayValue([decode_boundary_value(value) for value in values]), current_descriptors()
    )


def _dict(values: Mapping[object, object] | Iterable[tuple[object, object]]) -> AglDictView:
    """Construct the companion representation of a new AgL dict.

    Bound as ``agl.dict``; takes a mapping or an iterable of ``(key, value)``
    pairs. Keys are any key :func:`decode_dict_key` accepts, and each pair is
    stored by AgL equality, so a later pair replaces an equal earlier key
    (see :func:`_array` for where the view's descriptors come from).
    """
    entries = DictValue()
    pairs = values.items() if isinstance(values, Mapping) else values
    for key, value in pairs:
        store_dict_entry(entries, key, value)
    return AglDictView(entries, current_descriptors())


def _option_none(option_cls: type) -> object:
    """Build ``Option::None`` in the standard-library ``Option`` class.

    Bound as ``agl.option_none`` (see ``ExternRegistry._agl_module``): the one
    shared home for a pattern every stdlib companion otherwise repeats locally.
    """
    return cast(object, getattr(option_cls, "None")())


def _option_some(option_cls: type, value: object) -> object:
    """Build ``Option::Some(value)`` in the standard-library ``Option`` class.

    Bound as ``agl.option_some``; see :func:`_option_none`.
    """
    return cast(object, getattr(option_cls, "Some")(value=value))


def _option(option_cls: type, value: object, present: bool) -> object:
    """Build ``Option::Some(value)`` when *present*, else ``Option::None``.

    Bound as ``agl.option``, for a companion that has already computed both
    the value and whether it exists. *value* is evaluated by the caller, so a
    site whose value is only well-defined when present uses a conditional
    over :func:`_option_some`/:func:`_option_none` instead.
    """
    return _option_some(option_cls, value) if present else _option_none(option_cls)
