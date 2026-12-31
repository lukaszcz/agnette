"""Protocol and data exchanged by host-managed agent session backends."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Protocol, TypeAlias

from agnette.agent.spec import AgentSpec, PermissionMode, SessionTransport
from agnette.agent.transport import AgentCallInfo, AgentOutputCallback, AgentTransportError
from agnette.sandbox.prepare import SandboxContext
from agnette.sandbox.request import SandboxLimits


class SessionOperation(StrEnum):
    """Session operations, as named in lifecycle errors."""

    ASK = "ask"
    CHAT = "chat"
    COMPACT = "compact"
    FORK = "fork"
    SET_NAME = "set-name"
    STATS = "stats"


@dataclass(frozen=True, slots=True)
class SessionOpenRequest:
    """The host-owned metadata supplied while opening a backend session.

    ``single_prompt`` states that this session serves exactly one prompt, so a
    backend need not establish a conversation it will never continue. Handle
    lifetime is owned separately by the session service. ``ephemeral`` marks a
    session that lives for one ask's retry loop, so a backend that cannot
    continue a conversation may serve each prompt as an independent invocation
    instead of rejecting the open. ``permission_mode``/
    ``sandbox``/``env`` fix the sandboxing and environment every process this
    session spawns runs under, for the session's whole lifetime; the
    ``permission_mode``/``sandbox`` defaults keep a caller that does not
    decode either unaffected. ``env`` is required: every session resolves an
    environment at open (the ambient one by default), so no backend ever
    falls back to the host process environment silently. An empty dict is an
    explicit empty environment, not "unspecified".
    """

    agent: AgentSpec
    transport: SessionTransport
    name: str = ""
    single_prompt: bool = False
    ephemeral: bool = False
    permission_mode: PermissionMode = PermissionMode.NONE
    sandbox: SandboxLimits | None = None
    env: dict[str, str] = field(repr=False, kw_only=True)


@dataclass(frozen=True, slots=True)
class SessionAskRequest:
    """A rendered prompt to send within an existing backend session.

    Carries no sandboxing of its own: a session's ``permission_mode``/
    ``sandbox`` are fixed once, at open (see ``SessionOpenRequest``), for its
    whole lifetime -- there is no per-ask override. ``output_schema`` is the
    adapted native response envelope, selected separately for each ask.
    """

    prompt: str
    output_schema: str | None = None
    output_callback: AgentOutputCallback | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class SessionAskResponse:
    """The backend response to one session prompt and its call details."""

    content: str
    metadata: dict[str, object] = field(default_factory=dict)
    call_info: AgentCallInfo | None = None


@dataclass(frozen=True, slots=True)
class SessionStats:
    """Usage information reported by a session backend."""

    input_tokens: int
    output_tokens: int
    cost: Decimal
    context_percent: Decimal


class SessionHostError(Exception):
    """A lifecycle or capability failure raised by the host session service."""

    def __init__(self, message: str, operation: str) -> None:
        self.message = message
        self.operation = operation
        super().__init__(message)


SessionAgentFailureCause: TypeAlias = Literal["invalid_agent", "spawn_failure", "sandbox_failure"]


class SessionAgentError(SessionHostError):
    """An agent that is invalid or cannot start, met while starting its session process.

    *cause* is what a call that opened the session only for itself reports.
    """

    def __init__(self, message: str, operation: str, cause: SessionAgentFailureCause) -> None:
        super().__init__(message, operation)
        self.cause = cause


class UnsupportedOperationError(SessionHostError):
    """A session operation the backend does not implement natively."""


class SessionAskError(AgentTransportError):
    """A backend-neutral transport failure from one session ``ask`` call.

    Unlike :class:`SessionHostError`, this retains process diagnostics for the
    host effect boundary that maps a failed agent request to its user-facing
    error model.
    """


@dataclass(frozen=True, slots=True)
class SessionOperations:
    """The optional operations a backend implements natively; ``None`` is unsupported.

    ``chat`` hands the terminal to the agent's UI on this conversation, sending a prompt first,
    and returns when the UI exits; it raises :class:`SessionAskError` like ``ask``.
    """

    chat: Callable[[str], None] | None = None
    compact: Callable[[str], None] | None = None
    fork: Callable[[], SessionBackend] | None = None
    set_name: Callable[[str], None] | None = None
    stats: Callable[[], SessionStats] | None = None


#: How an unsupported-operation error names sessions whose agent and transport it was not told.
UNNAMED_SESSIONS = "Sessions of this backend"


def unsupported_operation(
    operation: SessionOperation, sessions: str = UNNAMED_SESSIONS
) -> UnsupportedOperationError:
    """The error for an *operation* that *sessions* (a plural phrase) do not implement natively."""
    return UnsupportedOperationError(f"{sessions} do not support {operation}", operation)


class PortableSession(Protocol):
    """A process-independent snapshot of one conversation, fixed when it was taken.

    A snapshot holds no live resource (no process, descriptor or sandbox), so dropping it
    releases it and it crosses an ``os.fork`` by memory inheritance.
    """

    def materialize(self) -> SessionBackend:
        """Open a backend that continues the snapshotted conversation, independently of its source.

        Called at most once, in the process that uses the conversation.
        """


@dataclass(frozen=True, slots=True)
class PortableBackend:
    """A snapshot that already is a data-only backend, which materializes as itself."""

    backend: SessionBackend

    def materialize(self) -> SessionBackend:
        return self.backend


@dataclass(frozen=True, slots=True)
class PortableSet:
    """The snapshots a fork carries into its child, by session handle.

    ``default`` is the handle of the default session when it is among them.
    """

    sessions: Mapping[str, PortableSession] = field(default_factory=dict)
    default: str | None = None


class SessionBackend(Protocol):
    """One open native session implementation selected for an agent transport."""

    continues_conversation: bool
    """Whether a later prompt continues the earlier ones; fixed by ``open``."""

    @property
    def operations(self) -> SessionOperations:
        """The optional operations this session supports."""

    def ask(self, request: SessionAskRequest) -> SessionAskResponse:
        """Send a prompt and return the backend response."""

    def reset(self) -> None:
        """Discard conversation history while retaining this backend object."""

    def portable(self) -> PortableSession:
        """Snapshot the conversation as it is now, leaving this backend usable.

        Raises :class:`SessionHostError` when the backend cannot fork.
        """

    def close(self) -> None:
        """Release the backend's resources."""

    def release_inherited(self) -> None:
        """Drop this process's descriptor copies of a resource that another process owns.

        Called in a forked child. Never signals, waits for, or closes the underlying
        resource. The owning service never uses the backend again.
        """


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendSettings:
    """Settings fixed once, at ``open``, for a backend's whole lifetime.

    Every process a session spawns -- its first prompt and every later native
    call (fork's replacement, compaction, ...) -- reuses the same settings;
    there is no per-call override.
    """

    get_sandbox_context: Callable[[], SandboxContext]
    env: dict[str, str]
    idle_timeout: float | None = None
    permission_mode: PermissionMode = PermissionMode.NONE
    sandbox: SandboxLimits | None = None


class SandboxFixture:
    """Holds the :class:`BackendSettings` shared by every session backend family (CLI, RPC)."""

    def __init__(self, settings: BackendSettings) -> None:
        self._settings = settings
