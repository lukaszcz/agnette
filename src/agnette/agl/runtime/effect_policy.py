"""Which effects AgL code may perform: blocked, real, or faked by an AgL handler.

Handlers are installed by the companion of ``std/test``. Their parameter and result types are
never ones that ``std/test`` or ``std/test-http`` declares, so the host needs no knowledge of
those modules.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from decimal import Decimal
from enum import Enum, StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, TypedDict, cast

from agnette.agent.session import protocol
from agnette.agent.session.command_rules import command_session_rules
from agnette.agent.session.protocol import PortableSet, SessionOperation
from agnette.agent.spec import AgentCommand, PermissionMode
from agnette.agl.runtime.agents import agent_value
from agnette.agl.runtime.externs import active_call_location, companion_exception
from agnette.agl.runtime.request import AgentResponse
from agnette.agl.runtime.sessions import (
    AgentDispatcherSessionHost,
    SessionSnapshot,
    SessionStats,
    effect_location,
    from_backend_error,
)
from agnette.agl.semantics.exceptions import AglRaise, make_builtin_exception
from agnette.agl.semantics.values import BoolValue, FunctionValue, IntValue, TextValue, Value
from agnette.core.record_log import append_record, read_records

if TYPE_CHECKING:
    from agnette.agent.spec import AgentSpec
    from agnette.agl.ir.builtin_nominals import BuiltinNominals
    from agnette.agl.ir.ids import Location, SourceId
    from agnette.agl.ir.program import SourceFile
    from agnette.agl.modules.ids import ModuleId
    from agnette.agl.runtime.request import AgentRequest
    from agnette.sandbox.request import SandboxLimits

__all__ = [
    "BlockedPolicy",
    "EffectKind",
    "EffectPolicy",
    "EffectState",
    "PolicySessionHost",
    "Refusal",
    "RefusalSite",
    "blocked_policy",
    "companion_handler",
    "read_refusals",
    "require_real_in_companion",
]


class EffectKind(StrEnum):
    """A kind of effect a policy controls."""

    AGENT = "agent"
    SHELL = "shell"
    HTTP = "http"


class EffectState(Enum):
    """What happens to an effect of one kind that no handler fakes."""

    BLOCKED = "blocked"
    REAL = "real"


class RefusalSite(TypedDict):
    """Where a refused effect was performed."""

    source: str  # the display name of its source file
    line: int
    column: int  # 1-based


class Refusal(TypedDict):
    """One refused effect, as logged."""

    kind: str  # an ``EffectKind``
    message: str
    location: RefusalSite | None


def read_refusals(blocked_log: Path) -> tuple[Refusal, ...]:
    """The effects an :class:`EffectPolicy` logging to *blocked_log* refused, in order."""
    return tuple(cast("Refusal", json.loads(record)) for record in read_records(blocked_log))


class EffectPolicy:
    """Effect states, and the refusal of blocked effects.

    An effect is blocked, real, or faked by the handler installed for its kind. The
    interpreter running under the policy binds itself before any effect.

    *states* are those no handler or permission has changed, *blocked* the refusal message
    of each blocked kind, and *unanswered* that of each kind refused where no handler can
    answer.
    Refusals are also appended to *log*, if given.
    """

    _nominals: BuiltinNominals
    _sources: Mapping[SourceId, SourceFile]
    _user_site: Callable[[Location | None], tuple[Location | None, ModuleId | None]]
    _invoke: Callable[[FunctionValue, tuple[Value, ...], Location | None], Value]

    def __init__(
        self,
        states: Mapping[EffectKind, EffectState],
        *,
        blocked: Mapping[EffectKind, str],
        unanswered: Mapping[EffectKind, str],
        log: Path | None = None,
    ) -> None:
        self._initial = states
        self._states: dict[EffectKind, EffectState | FunctionValue] = dict(states)
        self._suspended: frozenset[EffectKind] = frozenset()
        self._blocked = blocked
        self._unanswered = unanswered
        self._log = log

    def bind(
        self,
        *,
        nominals: BuiltinNominals,
        sources: Mapping[SourceId, SourceFile],
        user_site: Callable[[Location | None], tuple[Location | None, ModuleId | None]],
        invoke: Callable[[FunctionValue, tuple[Value, ...], Location | None], Value],
    ) -> None:
        """Take the running program's exception identities, sources, call sites and calls."""
        self._nominals = nominals
        self._sources = sources
        self._user_site = user_site
        self._invoke = invoke

    @property
    def nominals(self) -> BuiltinNominals:
        """The running program's builtin type identities; valid once bound."""
        return self._nominals

    def allows(self, kind: EffectKind) -> bool:
        """Whether effects of *kind* are real now."""
        return self._state(kind) is EffectState.REAL

    def handler(self, kind: EffectKind, location: Location | None = None) -> FunctionValue | None:
        """Return the handler faking the effect of *kind* being performed, ``None`` if it is real.

        A blocked effect is refused (:meth:`refuse`, which *location* is for).
        """
        state = self._state(kind)
        if state is EffectState.BLOCKED:
            self.refuse(kind, self._blocked[kind], location)
        return None if isinstance(state, EffectState) else state

    def require_real(self, kind: EffectKind) -> None:
        """Refuse an effect of *kind* unless it is real, for a performer no handler can fake."""
        if not self.allows(kind):
            self.refuse_unanswered(kind)

    def call_handler(
        self, handler: FunctionValue, args: tuple[Value, ...], location: Location | None = None
    ) -> Value:
        """Call *handler* for an effect, within :meth:`handling`.

        *location* is where the effect is performed; by default, the active extern call.
        """
        with self.handling():
            return self._invoke(handler, args, location)

    def handling(self) -> contextlib.AbstractContextManager[None]:
        """Suspend every fake and permission while a handler runs."""
        return self.suspended(*EffectKind)

    @contextmanager
    def suspended(self, *kinds: EffectKind) -> Iterator[None]:
        """Treat effects of *kinds* as if no handler or permission had ever applied to them.

        What is installed meanwhile takes effect afterwards.
        """
        previous = self._suspended
        self._suspended = previous.union(kinds)
        try:
            yield
        finally:
            self._suspended = previous

    def _state(self, kind: EffectKind) -> EffectState | FunctionValue:
        return self._initial[kind] if kind in self._suspended else self._states[kind]

    def refuse(self, kind: EffectKind, message: str, location: Location | None = None) -> NoReturn:
        """Refuse an effect of *kind*: log it, if there is a log, and raise ``BlockedEffectError``.

        *location* is where the effect is performed; by default, the active extern call.
        """
        if self._log is not None:
            self._record(self._log, kind, message, location)
        raise AglRaise(
            make_builtin_exception("BlockedEffectError", message, nominals=self._nominals)
        )

    def refuse_unanswered(self, kind: EffectKind, location: Location | None = None) -> NoReturn:
        """:meth:`refuse` an effect of *kind* that is not real and that no handler answers."""
        self.refuse(kind, self._unanswered[kind], location)

    def _record(self, log: Path, kind: EffectKind, message: str, location: Location | None) -> None:
        site, _ = self._user_site(location or active_call_location())
        place: RefusalSite | None = (
            None
            if site is None
            else {
                "source": self._sources[site.source_id].display_name,
                "line": site.start_line,
                "column": site.start_col,
            }
        )
        record: Refusal = {"kind": kind, "message": message, "location": place}
        append_record(log, json.dumps(record).encode())


class PolicySessionHost(AgentDispatcherSessionHost):
    """Sessions held in memory, whose agent is the handler faking agents under *policy*.

    A prompt or chat goes to the handler installed when it is sent; without one it is
    refused. Lifecycle operations only check the handle.
    """

    def __init__(self, policy: EffectPolicy) -> None:
        super().__init__(None)
        self._policy = policy
        self._carried: frozenset[str] = frozenset()

    def open(
        self,
        agent: AgentSpec,
        transport: str,
        *,
        name: str = "",
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: SandboxLimits | None = None,
        env: dict[str, str],
    ) -> str:
        continues = self._continues(agent, name=name, single_use=False)
        return self._hold(
            SessionSnapshot(agent, transport, permission_mode, sandbox, env, continues)
        )

    def default(
        self,
        agent: AgentSpec,
        transport: str,
        *,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: SandboxLimits | None = None,
        env: dict[str, str],
    ) -> str:
        if self._default_handle is None:
            self._default_handle = self.open(
                agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
            )
        return self._default_handle

    def open_ephemeral(
        self,
        agent: AgentSpec,
        transport: str,
        *,
        single_prompt: bool = False,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: SandboxLimits | None = None,
        env: dict[str, str],
    ) -> str:
        continues = self._continues(agent, single_use=True, single_prompt=single_prompt)
        return self._hold(
            SessionSnapshot(agent, transport, permission_mode, sandbox, env, continues)
        )

    def output_schema(self, handle: str, agent: AgentSpec, schema: str) -> str | None:
        """Return ``None``: the format instructions stay in the prompt."""
        return None

    def ask_request(self, handle: str, request: AgentRequest) -> AgentResponse:
        snapshot = self._snapshot_for(handle, SessionOperation.ASK)
        reply = self._answer(
            snapshot.agent,
            request.prompt,
            session=handle,
            attempt=request.attempt,
            interactive=False,
        )
        return AgentResponse(content=reply)

    def chat(self, handle: str, prompt: str) -> None:
        snapshot = self._snapshot_for(handle, SessionOperation.CHAT)
        self._answer(
            snapshot.agent,
            prompt,
            session=handle,
            attempt=0,
            interactive=True,
        )

    def agent_chat(self, request: AgentRequest) -> AgentResponse:
        """Send a chat outside any session to the handler; its reply is ignored."""
        self._answer(request.agent, request.prompt, session="", attempt=0, interactive=True)
        return AgentResponse(content="")

    def compact(self, handle: str, instructions: str = "") -> None:
        self._snapshot_for(handle, SessionOperation.COMPACT)

    def reset(self, handle: str) -> None:
        self._snapshot_for(handle, "reset")

    def fork(self, handle: str) -> str:
        return self._hold(self._snapshot_for(handle, SessionOperation.FORK))

    def set_name(self, handle: str, name: str) -> None:
        self._snapshot_for(handle, SessionOperation.SET_NAME)

    def stats(self, handle: str) -> SessionStats:
        self._snapshot_for(handle, SessionOperation.STATS)
        return SessionStats(
            input_tokens=0, output_tokens=0, cost=Decimal(0), context_percent=Decimal(0)
        )

    def close(self, handle: str) -> None:
        self._require_owned(handle, "close")
        if handle not in self._closed:
            self._snapshot_for(handle, "close")
            self._closed.add(handle)

    def portable(self, handles: Sequence[str]) -> PortableSet:
        for handle in handles:
            self._snapshot_for(handle, SessionOperation.FORK)
        # A fake conversation is this host's memory, which the fork copies.
        self._carried = frozenset(handles)
        return PortableSet()

    def enter_forked_child(self, portables: PortableSet) -> None:
        self._inherited = set(self._sessions) - self._carried
        if self._default_handle not in self._carried:
            self._default_handle = None

    def _continues(
        self,
        agent: AgentSpec,
        *,
        name: str = "",
        single_use: bool,
        single_prompt: bool = False,
    ) -> bool:
        """Return whether a session of *agent* continues its conversation, as a real one.

        Raises ``SessionHostError`` where the real host would refuse to open it.
        """
        if not isinstance(agent, AgentCommand):
            return not single_prompt
        try:
            rules = command_session_rules(agent, name=name, single_use=single_use)
        except protocol.SessionHostError as error:
            raise from_backend_error(error) from error
        return rules.continues_conversation

    def _hold(self, snapshot: SessionSnapshot) -> str:
        """Open a session described by *snapshot*; return its handle."""
        handle = self._new_handle()
        self._sessions[handle] = snapshot
        return handle

    def _answer(
        self,
        agent: AgentSpec,
        prompt: str,
        *,
        session: str,
        attempt: int,
        interactive: bool,
    ) -> str:
        """Return the handler's reply to the *prompt* being sent; refuse without one."""
        policy = self._policy
        location = effect_location()
        handler = policy.handler(EffectKind.AGENT, location)
        if handler is None:
            policy.refuse_unanswered(EffectKind.AGENT, location)
        args = (
            agent_value(agent, policy.nominals),
            TextValue(prompt),
            TextValue(session),
            IntValue(attempt),
            BoolValue(interactive),
        )
        reply = policy.call_handler(handler, args, location)
        return cast(TextValue, reply).value


class BlockedPolicy(EffectPolicy):
    """Agents and HTTP are refused, the shell is real.

    ``use`` completes the refusal message, as in ``reading a command-line argument``.
    """

    def __init__(self, use: str) -> None:
        self._messages: dict[EffectKind, str] = {}
        super().__init__(
            {
                EffectKind.AGENT: EffectState.BLOCKED,
                EffectKind.SHELL: EffectState.REAL,
                EffectKind.HTTP: EffectState.BLOCKED,
            },
            blocked=self._messages,
            unanswered=self._messages,
        )
        self.describe(use)

    def describe(self, use: str) -> None:
        """Word the refusals from now on as happening while *use*."""
        self._messages[EffectKind.AGENT] = f"An agent call is blocked while {use}"
        self._messages[EffectKind.HTTP] = f"An HTTP request is blocked while {use}"


def blocked_policy(use: str) -> BlockedPolicy:
    """Return a :class:`BlockedPolicy` for AgL code run while *use*."""
    return BlockedPolicy(use)


@contextmanager
def _in_companion() -> Iterator[None]:
    """Make a refusal a companion exception."""
    try:
        yield
    except AglRaise as exc:
        raise companion_exception(exc) from exc


def companion_handler(policy: EffectPolicy, kind: EffectKind) -> FunctionValue | None:
    """:meth:`EffectPolicy.handler` for a companion."""
    with _in_companion():
        return policy.handler(kind)


def require_real_in_companion(policy: EffectPolicy | None, kind: EffectKind) -> None:
    """:meth:`EffectPolicy.require_real` for a companion; without a policy, all is real."""
    if policy is not None:
        with _in_companion():
            policy.require_real(kind)
