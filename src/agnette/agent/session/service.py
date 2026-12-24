"""Host-owned session table and lifecycle service."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, NoReturn, TypeVar
from uuid import uuid4

if TYPE_CHECKING:
    from agnette.agent.spec import AgentSpec
    from agnette.agent.spec_defaults import AgentConfig
    from agnette.agl.runtime.request import AgentRequest, AgentResponse
    from agnette.agl.runtime.sessions import SessionSnapshot
    from agnette.agl.runtime.sessions import SessionStats as AglSessionStats
    from agnette.sandbox.prepare import SandboxContext
    from agnette.sandbox.request import SandboxLimits

from agnette.agent.session.protocol import (
    UNNAMED_SESSIONS,
    BackendSettings,
    PortableSession,
    PortableSet,
    SessionAskError,
    SessionAskRequest,
    SessionAskResponse,
    SessionBackend,
    SessionHostError,
    SessionOpenRequest,
    SessionOperation,
    SessionOperations,
    SessionStats,
    UnsupportedOperationError,
    unsupported_operation,
)
from agnette.agent.session.protocol import (
    SessionAgentError as AgentSessionAgentError,
)
from agnette.agent.spec import PermissionMode, SessionTransport
from agnette.agent.transport import AgentOutputCallback, transport_failure_text
from agnette.core.cleanup import preserve_primary_error
from agnette.core.process import deferred_interrupts

_T = TypeVar("_T")

#: Open one backend session for a request.
SessionBackendFactory = Callable[[SessionOpenRequest], SessionBackend]

#: Seconds to wait before each resend of an ask the agent's server rejected as overloaded.
OVERLOAD_RETRY_DELAYS: tuple[float, ...] = (5.0, 10.0, 20.0, 40.0, 60.0)


@dataclass(frozen=True, slots=True)
class _HostSession:
    """The AgL-facing identity this host retains for one opaque handle."""

    agent: "AgentSpec"
    transport: str
    ephemeral: bool = False
    permission_mode: PermissionMode = PermissionMode.NONE
    sandbox: "SandboxLimits | None" = None
    env: dict[str, str] = field(kw_only=True, repr=False)
    continues_conversation: bool = field(kw_only=True)


class AglSessionHost:
    """Adapt the AgM session service to the firewall-safe AgL host protocol."""

    def __init__(self, service: SessionService) -> None:
        self._service = service
        self._sessions: dict[str, _HostSession] = {}

    def open(
        self,
        agent: "AgentSpec",
        transport: str,
        *,
        name: str = "",
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: "SandboxLimits | None" = None,
        env: dict[str, str],
    ) -> str:
        handle = self._open(
            agent,
            transport,
            name=name,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env,
        )
        self._register(
            handle, agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
        )
        return handle

    def _register(
        self,
        handle: str,
        agent: "AgentSpec",
        transport: str,
        *,
        ephemeral: bool = False,
        permission_mode: PermissionMode,
        sandbox: "SandboxLimits | None",
        env: dict[str, str],
    ) -> None:
        """Retain the AgL-facing identity of the freshly opened *handle*."""
        self._sessions[handle] = _HostSession(
            agent,
            transport,
            ephemeral=ephemeral,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env,
            continues_conversation=self._service.continues_conversation(handle),
        )

    def open_ephemeral(
        self,
        agent: "AgentSpec",
        transport: str,
        *,
        single_prompt: bool = False,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: "SandboxLimits | None" = None,
        env: dict[str, str],
    ) -> str:
        """Open one short-lived session for an AgL ask lifecycle."""
        handle = self._open(
            agent,
            transport,
            ephemeral=True,
            single_prompt=single_prompt,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env,
        )
        self._register(
            handle,
            agent,
            transport,
            ephemeral=True,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env,
        )
        return handle

    def with_ephemeral(
        self,
        agent: "AgentSpec",
        transport: str,
        action: Callable[[str], _T],
        *,
        single_prompt: bool = False,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: "SandboxLimits | None" = None,
        env: dict[str, str],
    ) -> _T:
        """Run *action* in one ephemeral session and release it afterward."""

        def register(handle: str) -> _T:
            self._register(
                handle,
                agent,
                transport,
                ephemeral=True,
                permission_mode=permission_mode,
                sandbox=sandbox,
                env=env,
            )
            return action(handle)

        return self._call_host(
            lambda: self._service.with_ephemeral(
                agent,
                SessionTransport(transport),
                register,
                on_closed=self._retire_ephemeral,
                single_prompt=single_prompt,
                permission_mode=permission_mode,
                sandbox=sandbox,
                env=env,
            )
        )

    def _open(
        self,
        agent: "AgentSpec",
        transport: str,
        *,
        name: str = "",
        ephemeral: bool = False,
        single_prompt: bool = False,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: "SandboxLimits | None" = None,
        env: dict[str, str],
    ) -> str:
        return self._call_host(
            lambda: self._service.open(
                agent,
                SessionTransport(transport),
                name=name,
                ephemeral=ephemeral,
                single_prompt=single_prompt,
                permission_mode=permission_mode,
                sandbox=sandbox,
                env=env,
            )
        )

    def default(
        self,
        agent: "AgentSpec",
        transport: str,
        *,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: "SandboxLimits | None" = None,
        env: dict[str, str],
    ) -> str:
        handle = self._call_host(
            lambda: self._service.default(
                agent,
                SessionTransport(transport),
                permission_mode=permission_mode,
                sandbox=sandbox,
                env=env,
            )
        )
        if handle not in self._sessions:
            self._register(
                handle, agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
            )
        return handle

    def ask(self, handle: str, prompt: str) -> str:
        return self._ask(handle, prompt).content

    def output_schema(self, agent: "AgentSpec", schema: str) -> str | None:
        """Select the native schema supported by this agent."""
        from agnette.agent.output_schema import native_output_schema

        return native_output_schema(agent, schema)

    def ask_request(self, handle: str, request: "AgentRequest") -> "AgentResponse":
        """Preserve a session response's metadata across the AgL firewall.

        *request*'s ``permission_mode``/``sandbox``/``transport`` mirror the
        session's fixed-at-open settings for tracing, but never reach the
        backend here: a session's sandboxing and transport are fixed once, at
        ``open`` (or, for the ephemeral session a one-shot ``ask``/``Agent::ask``
        opens, when it is opened). The output schema is per ask.
        """
        from agnette.agl.runtime.request import AgentResponse

        response = self._ask(
            handle, request.prompt, request.output_callback, request.native_output_schema
        )
        return AgentResponse(
            content=response.content,
            metadata=dict(response.metadata),
            call_info=response.call_info,
        )

    def _ask(
        self,
        handle: str,
        prompt: str,
        output_callback: "AgentOutputCallback | None" = None,
        output_schema: str | None = None,
    ) -> SessionAskResponse:
        try:
            return self._service.ask(
                handle,
                SessionAskRequest(
                    prompt, output_schema=output_schema, output_callback=output_callback
                ),
            )
        except SessionAskError as error:
            self._raise_ask_error(error)
        except SessionHostError as error:
            self._raise_host_error(error)

    def chat(self, handle: str, prompt: str) -> None:
        try:
            self._service.chat(handle, prompt)
        except SessionAskError as error:
            self._raise_ask_error(error)
        except SessionHostError as error:
            self._raise_host_error(error)

    def compact(self, handle: str, instructions: str = "") -> None:
        self._call_host(lambda: self._service.compact(handle, instructions))

    def reset(self, handle: str) -> None:
        self._call_host(lambda: self._service.reset(handle))

    def fork(self, handle: str) -> str:
        forked = self._call_host(lambda: self._service.fork(handle))
        self._sessions[forked] = replace(self._sessions[handle], ephemeral=False)
        return forked

    def set_name(self, handle: str, name: str) -> None:
        self._call_host(lambda: self._service.set_name(handle, name))

    def stats(self, handle: str) -> "AglSessionStats":
        from agnette.agl.runtime.sessions import SessionStats as AglSessionStats

        stats = self._call_host(lambda: self._service.stats(handle))
        return AglSessionStats(
            input_tokens=stats.input_tokens,
            output_tokens=stats.output_tokens,
            cost=stats.cost,
            context_percent=stats.context_percent,
        )

    def snapshot(self, handle: str) -> "SessionSnapshot":
        from agnette.agl.runtime.sessions import SessionSnapshot

        session = self._session_for(handle, "snapshot")
        return SessionSnapshot(
            agent=session.agent,
            transport=session.transport,
            permission_mode=session.permission_mode,
            sandbox=session.sandbox,
            env=session.env,
            continues_conversation=session.continues_conversation,
        )

    def close(self, handle: str) -> None:
        self._call_host(lambda: self._service.close(handle))
        self._retire_ephemeral(handle)

    def reset_all(self) -> None:
        try:
            self._service.reset_all()
        finally:
            self._forget_released()

    def close_all(self) -> None:
        try:
            self._service.close_all()
        finally:
            self._forget_released()

    def _forget_released(self) -> None:
        """Drop the identities of handles the service no longer retains."""
        for handle in tuple(self._sessions):
            if not self._service.is_known(handle):
                del self._sessions[handle]

    def _retire_ephemeral(self, handle: str) -> None:
        session = self._sessions.get(handle)
        if session is not None and session.ephemeral:
            del self._sessions[handle]

    def portable(self, handles: Sequence[str]) -> PortableSet:
        return self._call_host(lambda: self._service.portable(handles))

    def enter_forked_child(self, portables: PortableSet) -> None:
        self._service.enter_forked_child(portables)

    def _session_for(self, handle: str, operation: str) -> _HostSession:
        from agnette.agl.runtime.sessions import SessionHostError as AglSessionHostError

        try:
            return self._sessions[handle]
        except KeyError:
            raise AglSessionHostError(_unknown_handle(handle), operation) from None

    @staticmethod
    def _raise_host_error(error: SessionHostError) -> NoReturn:
        from agnette.agl.runtime.sessions import SessionHostError as AglSessionHostError

        raise AglSessionHostError(error.message, error.operation) from error

    @staticmethod
    def _raise_ask_error(error: SessionAskError) -> NoReturn:
        from agnette.agl.runtime.sessions import SessionAskError as AglSessionAskError

        raise AglSessionAskError(
            cause=error.cause,
            exit_code=error.exit_code,
            stderr_tail=error.stderr_tail,
            elapsed=error.elapsed,
            call_info=error.call_info,
            detail=error.detail,
        ) from error

    @staticmethod
    def _call_host(action: Callable[[], _T]) -> _T:
        try:
            return action()
        except AgentSessionAgentError as error:
            from agnette.agl.runtime.sessions import SessionAgentError

            raise SessionAgentError(error.message, error.operation) from error
        except SessionHostError as error:
            AglSessionHost._raise_host_error(error)


def create_agl_session_host(
    *,
    idle_timeout: float | None,
    get_sandbox_context: "Callable[[], SandboxContext]",
    agent_config: "AgentConfig | None" = None,
) -> AglSessionHost:
    """Create the production AgL session host with transport-aware backends.

    *get_sandbox_context* is the `SandboxContext` builder every session
    backend needs to prepare a sandboxed process (see
    `sandbox.prepare.lazy_sandbox_context`); the host passes in one shared
    callable so this host, `value_driven_agent_factory`, and the execution
    services all resolve sandbox configuration from the same context.
    *agent_config* supplies the settings that shape a CLI agent's environment.
    """
    from agnette.agent.session.cli_adapters import open_cli_session
    from agnette.agent.session.rpc import PiRpcSessionBackend
    from agnette.agent.spec import AgentPi

    def backend_for(request: SessionOpenRequest) -> SessionBackend:
        if request.transport is SessionTransport.CLI:
            return open_cli_session(
                request,
                idle_timeout=idle_timeout,
                get_sandbox_context=get_sandbox_context,
                agent_config=agent_config,
            )
        if not isinstance(request.agent, AgentPi):
            raise SessionHostError(
                f"RPC transport is only supported by AgentPi, got {type(request.agent).__name__}",
                "open",
            )
        return PiRpcSessionBackend.open(
            request.agent,
            BackendSettings(
                get_sandbox_context=get_sandbox_context,
                env=request.env,
                idle_timeout=idle_timeout,
                permission_mode=request.permission_mode,
                sandbox=request.sandbox,
            ),
            name=request.name,
        )

    return AglSessionHost(SessionService(backend_for))


@dataclass(frozen=True, slots=True)
class _Unmaterialized:
    """A snapshot whose backend is opened on first use."""

    portable: PortableSession


@dataclass(slots=True)
class _SessionEntry:
    """The host state associated with one opaque session handle."""

    source: SessionBackend | _Unmaterialized
    ephemeral: bool
    kind: str
    """The sessions this is one of, as unsupported-operation errors name them."""
    closed: bool = False
    inherited: bool = False
    """Opened by another process; this one holds no live resources for it."""

    def live_backend(self) -> SessionBackend:
        """The live backend, materializing a snapshot on first use.

        A failed materialization leaves the snapshot in place for the next use to retry.
        """
        if isinstance(self.source, _Unmaterialized):
            self.source = self.source.portable.materialize()
        return self.source

    def close_backend(self) -> None:
        """Close the backend; a snapshot never materialized holds nothing to close."""
        if not isinstance(self.source, _Unmaterialized):
            self.source.close()

    def release_backend(self) -> None:
        """Drop an inherited backend's descriptor copies, if one was ever materialized."""
        if not isinstance(self.source, _Unmaterialized):
            self.source.release_inherited()


class SessionService:
    """Own live session backends behind AgM-generated opaque handle ids."""

    def __init__(
        self,
        backend_factory: SessionBackendFactory,
        *,
        overload_retry_delays: Sequence[float] = OVERLOAD_RETRY_DELAYS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._backend_factory = backend_factory
        self._overload_retry_delays = overload_retry_delays
        self._sleep = sleep
        self._entries: dict[str, _SessionEntry] = {}
        self._default_handle: str | None = None

    def open(
        self,
        agent: "AgentSpec",
        transport: SessionTransport,
        *,
        name: str = "",
        ephemeral: bool = False,
        single_prompt: bool = False,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: "SandboxLimits | None" = None,
        env: dict[str, str],
    ) -> str:
        """Open a backend session and return its host-generated handle id.

        *permission_mode*/*sandbox*/*env* fix the sandboxing and environment
        this session's backend runs every process under, for the session's
        whole lifetime.
        """
        backend = self._backend_factory(
            SessionOpenRequest(
                agent=agent,
                transport=transport,
                name=name,
                single_prompt=single_prompt,
                ephemeral=ephemeral,
                permission_mode=permission_mode,
                sandbox=sandbox,
                env=env,
            )
        )
        handle = str(uuid4())
        kind = f"{type(agent).__name__} sessions on the {transport} transport"
        self._entries[handle] = _SessionEntry(backend, ephemeral, kind)
        return handle

    def default(
        self,
        agent: "AgentSpec",
        transport: SessionTransport,
        *,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: "SandboxLimits | None" = None,
        env: dict[str, str],
    ) -> str:
        """Return the lazily opened default session, snapshotting its first agent."""
        if self._default_handle is None:
            self._default_handle = self.open(
                agent,
                transport,
                permission_mode=permission_mode,
                sandbox=sandbox,
                env=env,
            )
        return self._default_handle

    def ask(self, handle: str, request: SessionAskRequest) -> SessionAskResponse:
        """Send *request*, resending it with backoff while the agent's server is overloaded."""
        for delay in self._overload_retry_delays:
            try:
                return self._entry_for(handle, SessionOperation.ASK).live_backend().ask(request)
            except SessionAskError as error:
                if not error.server_overloaded:
                    raise
                if request.output_callback is not None:
                    request.output_callback(
                        "stderr", f"agent server overloaded; retrying in {delay:g}s\n"
                    )
            self._sleep(delay)
        return self._entry_for(handle, SessionOperation.ASK).live_backend().ask(request)

    def chat(self, handle: str, prompt: str) -> None:
        """Hand the terminal to a live session's agent when its backend supports chatting.

        A transport failure stays a :class:`SessionAskError`, as for ``ask``.
        """
        _entry, chat = self._native(
            handle, SessionOperation.CHAT, lambda operations: operations.chat
        )
        chat(prompt)

    def compact(self, handle: str, instructions: str = "") -> None:
        """Compact a live session when its backend supports compaction."""
        _entry, compact = self._native(
            handle, SessionOperation.COMPACT, lambda operations: operations.compact
        )
        self._run_lifecycle(SessionOperation.COMPACT, lambda: compact(instructions))

    def reset(self, handle: str) -> None:
        """Reset a live session while retaining its handle, agent, and transport."""
        entry = self._entry_for(handle, "reset")
        self._run_lifecycle("reset", entry.live_backend().reset)

    def fork(self, handle: str) -> str:
        """Fork a live session, returning a distinct host handle for the child."""
        entry, fork = self._native(
            handle, SessionOperation.FORK, lambda operations: operations.fork
        )
        forked_backend = self._run_lifecycle(SessionOperation.FORK, fork)
        forked_handle = str(uuid4())
        self._entries[forked_handle] = _SessionEntry(forked_backend, False, entry.kind)
        return forked_handle

    def set_name(self, handle: str, name: str) -> None:
        _entry, set_name = self._native(
            handle, SessionOperation.SET_NAME, lambda operations: operations.set_name
        )
        self._run_lifecycle(SessionOperation.SET_NAME, lambda: set_name(name))

    def stats(self, handle: str) -> SessionStats:
        _entry, stats = self._native(
            handle, SessionOperation.STATS, lambda operations: operations.stats
        )
        return self._run_lifecycle(SessionOperation.STATS, stats)

    def close(self, handle: str) -> None:
        """Close a live session; closing an already closed known handle is a no-op."""
        entry = self._owned_entry(handle, "close")
        if not entry.closed:
            self._close_entry(handle, entry)

    def portable(self, handles: Sequence[str]) -> PortableSet:
        """Snapshot the conversations of live *handles* (once each) for a forked child.

        A snapshot holds no process or descriptor, so an aborted fork has nothing to undo;
        a Pi clone's session file stays on disk, as after ``fork`` plus ``close``. An
        unmaterialized handle is materialized first, so every snapshot is independent.
        Raises :class:`SessionHostError` for an unknown, closed or foreign handle and for a
        backend that cannot fork or whose source fails to materialize.
        """
        sessions: dict[str, PortableSession] = {}
        for handle in handles:
            if handle not in sessions:
                sessions[handle] = self._snapshot(handle)
        default = self._default_handle
        return PortableSet(
            sessions, default if default is not None and default in sessions else None
        )

    def _snapshot(self, handle: str) -> PortableSession:
        """Snapshot from a live backend, so every snapshot is independent of its source.

        A failure to materialize the source first is reported as a failed ``fork``.
        """
        entry = self._entry_for(handle, SessionOperation.FORK)

        def snapshot() -> PortableSession:
            try:
                backend = entry.live_backend()
            except SessionHostError as error:
                raise SessionHostError(error.message, SessionOperation.FORK) from error
            try:
                return backend.portable()
            except UnsupportedOperationError as error:
                raise unsupported_operation(SessionOperation.FORK, entry.kind) from error

        return self._run_lifecycle(SessionOperation.FORK, snapshot)

    def _close_entry(self, handle: str, entry: _SessionEntry) -> None:
        self._run_lifecycle("close", entry.close_backend)
        if entry.ephemeral:
            del self._entries[handle]
        else:
            entry.closed = True

    def enter_forked_child(self, portables: PortableSet) -> None:
        """Make every session opened so far inert, as this process is a forked child.

        As ``SessionHost.enter_forked_child``; each inherited backend also drops its
        descriptor copies (``release_inherited``).
        """
        self._default_handle = portables.default
        entries = [entry for entry in self._entries.values() if not entry.inherited]
        for entry in entries:
            entry.inherited = True
        for entry in entries:
            if not entry.closed:
                entry.release_backend()
        for handle, portable in portables.sessions.items():
            # A snapshot may arrive for a handle this process never held an entry for.
            source = self._entries.get(handle)
            kind = source.kind if source is not None else UNNAMED_SESSIONS
            self._entries[handle] = _SessionEntry(_Unmaterialized(portable), False, kind)

    def continues_conversation(self, handle: str) -> bool:
        """Whether a later prompt to *handle* continues the earlier ones."""
        return (
            self._entry_for(handle, "continues_conversation").live_backend().continues_conversation
        )

    def is_known(self, handle: str) -> bool:
        return handle in self._entries

    def reset_all(self) -> None:
        """Close and forget all sessions so the next default starts fresh.

        Successfully closed and previously closed entries are discarded. Entries
        whose close fails remain available for a later cleanup attempt. The default
        handle is released even when the sweep raises, so the next default session
        always starts a fresh generation.
        """
        try:
            self._close_every_entry("failed to reset one or more agent sessions", discard=True)
        finally:
            self._default_handle = None

    def close_all(self) -> None:
        """Close every live backend, raising grouped failures after all attempts.

        Sessions are marked closed only after their backend closes successfully, so a
        later call can retry failed closes.
        """
        self._close_every_entry("failed to close one or more agent sessions", discard=False)

    def _close_every_entry(self, message: str, *, discard: bool) -> None:
        """Close every open entry, reporting all failures once the sweep finishes.

        Defer termination signals across the whole sweep, not just backend closes.
        A backend-raised interrupt also propagates only after the other close attempts.
        """
        failures: list[Exception] = []
        interrupts: list[BaseException] = []
        with deferred_interrupts():
            for handle, entry in tuple(self._entries.items()):
                if not entry.closed and not entry.inherited:
                    try:
                        self._close_entry(handle, entry)
                    except Exception as error:
                        failures.append(error)
                        continue
                    except BaseException as interrupt:
                        interrupts.append(interrupt)
                        continue
                if discard:
                    self._entries.pop(handle, None)
        if interrupts:
            raise interrupts[0]
        if failures:
            raise ExceptionGroup(message, failures)

    def with_ephemeral(
        self,
        agent: "AgentSpec",
        transport: SessionTransport,
        action: Callable[[str], _T],
        *,
        on_closed: Callable[[str], None] | None = None,
        single_prompt: bool = False,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: "SandboxLimits | None" = None,
        env: dict[str, str],
    ) -> _T:
        """Run *action* in a short-lived session and release it afterward."""
        handle = self.open(
            agent,
            transport,
            ephemeral=True,
            single_prompt=single_prompt,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env,
        )

        def close() -> None:
            self.close(handle)
            if on_closed is not None:
                on_closed(handle)

        with preserve_primary_error(close, label="ephemeral session cleanup"):
            return action(handle)

    @staticmethod
    def _run_lifecycle(operation: str, action: Callable[[], _T]) -> _T:
        """Map backend transport failures to the public lifecycle error model."""
        try:
            return action()
        except SessionAskError as error:
            failure = transport_failure_text(
                error.cause, error.exit_code, error.stderr_tail, error.detail
            )
            raise SessionHostError(f"Session {operation} failed: {failure}", operation) from error

    def _owned_entry(self, handle: str, operation: str) -> _SessionEntry:
        """The entry *handle* names, unless it is unknown or another process's."""
        entry = self._entries.get(handle)
        if entry is None:
            raise SessionHostError(_unknown_handle(handle), operation)
        if entry.inherited:
            raise SessionHostError(
                f"Session handle {handle!r} belongs to another process", operation
            )
        return entry

    def _entry_for(self, handle: str, operation: str) -> _SessionEntry:
        entry = self._owned_entry(handle, operation)
        if entry.closed:
            raise SessionHostError(f"Session handle {handle!r} is closed", operation)
        return entry

    def _native[T](
        self,
        handle: str,
        operation: SessionOperation,
        select: Callable[[SessionOperations], T | None],
    ) -> tuple[_SessionEntry, T]:
        """Return the live entry *handle* names and its native *operation*, or raise unsupported."""
        entry = self._entry_for(handle, operation)
        native = select(entry.live_backend().operations)
        if native is None:
            raise unsupported_operation(operation, entry.kind)
        return entry, native


def _unknown_handle(handle: str) -> str:
    return f"Unknown session handle {handle!r}"
