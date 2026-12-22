"""The agent sessions of a test, which never reach a backend."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING, TypeVar, cast

from agnette.agent.session import protocol
from agnette.agent.session.command_rules import command_session_rules
from agnette.agent.session.protocol import PortableSet, SessionOperation
from agnette.agent.spec import AgentCommand, PermissionMode
from agnette.agl.runtime.agents import agent_value
from agnette.agl.runtime.request import AgentResponse
from agnette.agl.runtime.sessions import (
    AgentDispatcherSessionHost,
    SessionStats,
    effect_location,
    from_backend_error,
    scoped_ephemeral_session,
)
from agnette.agl.runtime.test_context import EffectKind
from agnette.agl.semantics.exceptions import AglRaise
from agnette.agl.semantics.values import BoolValue, ExceptionValue, IntValue, TextValue

if TYPE_CHECKING:
    from agnette.agent.spec import AgentSpec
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
        continues = self._continues(agent, name=name, single_use=False)
        handle = super().open_ephemeral(
            agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
        )
        return self._conversing(handle, continues)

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
        handle = super().open_ephemeral(
            agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
        )
        return self._conversing(handle, continues)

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
            continues = self._continues(agent, single_use=False)
            handle = super().default(
                agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
            )
            self._conversing(handle, continues)
        return cast(str, self._default_handle)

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

    def _conversing(self, handle: str, continues: bool) -> str:
        """Record whether *handle*'s later prompts continue the earlier ones; return it."""
        self._sessions[handle] = replace(self._sessions[handle], continues_conversation=continues)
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
        tests = self._tests
        location = effect_location()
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
        reply = tests.call_handler(handler, args, location)
        return cast(TextValue, reply).value
