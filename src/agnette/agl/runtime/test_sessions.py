"""The agent sessions of a test, which never reach a backend."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING, TypeVar, cast

from agnette.agent.session.protocol import PortableSet, SessionOperation
from agnette.agent.spec import PermissionMode
from agnette.agl.runtime.agents import agent_value
from agnette.agl.runtime.boundary import AglException
from agnette.agl.runtime.externs import active_call_location
from agnette.agl.runtime.request import AgentResponse
from agnette.agl.runtime.sessions import (
    AgentDispatcherSessionHost,
    SessionStats,
    effect_location,
    scoped_ephemeral_session,
)
from agnette.agl.runtime.test_context import EffectKind
from agnette.agl.semantics.exceptions import AglRaise
from agnette.agl.semantics.values import BoolValue, ExceptionValue, IntValue, TextValue

if TYPE_CHECKING:
    from agnette.agent.spec import AgentSpec
    from agnette.agl.ir.ids import Location
    from agnette.agl.runtime.request import AgentRequest
    from agnette.agl.runtime.test_context import TestContext
    from agnette.sandbox.request import SandboxLimits

__all__ = ["TestSessionHost"]

_T = TypeVar("_T")


class TestSessionHost(AgentDispatcherSessionHost):
    """Sessions held in memory, whose agent is the handler the test has installed.

    Every session is fake from its opening on. A prompt or chat goes to the handler
    installed when it is sent; without one it is refused. Lifecycle operations only
    check the handle.
    """

    def __init__(self, tests: TestContext) -> None:
        super().__init__(None)
        self._tests = tests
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
        del name
        return self.open_ephemeral(
            agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
        )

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
        handle = super().open_ephemeral(
            agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
        )
        return self._conversing(handle, not single_prompt)

    def default(
        self,
        agent: AgentSpec,
        transport: str,
        *,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: SandboxLimits | None = None,
        env: dict[str, str],
    ) -> str:
        handle = super().default(
            agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
        )
        return self._conversing(handle, True)

    def with_ephemeral(
        self,
        agent: AgentSpec,
        transport: str,
        action: Callable[[str], _T],
        *,
        single_prompt: bool = False,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: SandboxLimits | None = None,
        env: dict[str, str],
    ) -> _T:
        return scoped_ephemeral_session(
            self,
            agent,
            transport,
            action,
            single_prompt=single_prompt,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env,
        )

    def output_schema(self, agent: AgentSpec, schema: str) -> str | None:
        """Return ``None``: the format instructions stay in the prompt."""
        return None

    def ask_request(self, handle: str, request: AgentRequest) -> AgentResponse:
        snapshot = self._snapshot_for(handle, SessionOperation.ASK)
        reply = self._answer(
            snapshot.agent,
            request.prompt,
            effect_location(),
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
            effect_location(),
            session=handle,
            attempt=0,
            interactive=True,
        )

    def agent_chat(self, request: AgentRequest) -> AgentResponse:
        """Send a chat outside any session to the handler; its reply is ignored."""
        # Called from a companion, which carries an AgL exception as ``AglException``.
        try:
            self._answer(
                request.agent,
                request.prompt,
                active_call_location(),
                session="",
                attempt=0,
                interactive=True,
            )
        except AglRaise as raised:
            raise AglException(raised.exc, span=raised.span) from raised
        return AgentResponse(content="")

    def compact(self, handle: str, instructions: str = "") -> None:
        self._snapshot_for(handle, SessionOperation.COMPACT)

    def reset(self, handle: str) -> None:
        self._snapshot_for(handle, "reset")

    def fork(self, handle: str) -> str:
        snapshot = self._snapshot_for(handle, SessionOperation.FORK)
        fork = self._new_handle()
        self._sessions[fork] = snapshot
        return fork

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

    def _conversing(self, handle: str, continues: bool) -> str:
        """Record whether *handle*'s later prompts continue the earlier ones; return it."""
        self._sessions[handle] = replace(self._sessions[handle], continues_conversation=continues)
        return handle

    def _answer(
        self,
        agent: AgentSpec,
        prompt: str,
        location: Location | None,
        *,
        session: str,
        attempt: int,
        interactive: bool,
    ) -> str:
        """Return the handler's reply to *prompt*, sent at *location*; refuse without one."""
        tests = self._tests
        handler = tests.handler(EffectKind.AGENT)
        if handler is None:
            raise AglRaise(cast(ExceptionValue, tests.refusal(EffectKind.AGENT, location)))
        args = (
            agent_value(agent, tests.nominals),
            TextValue(prompt),
            TextValue(session),
            IntValue(attempt),
            BoolValue(interactive),
        )
        reply = tests.call_handler(handler, args, cast("Location", location))
        return cast(TextValue, reply).value
