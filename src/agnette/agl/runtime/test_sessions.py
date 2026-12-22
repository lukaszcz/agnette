"""The agent sessions of a test: fake, held in memory, or real, held by the host."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import cached_property
from typing import TYPE_CHECKING, Protocol, cast

from agnette.agent.session import protocol
from agnette.agent.session.command_rules import command_session_rules
from agnette.agent.session.protocol import PortableSet, SessionOperation
from agnette.agent.spec import AgentCommand, PermissionMode
from agnette.agl.runtime.agents import agent_value, run_agent_chat
from agnette.agl.runtime.request import AgentResponse
from agnette.agl.runtime.sessions import (
    AgentDispatcherSessionHost,
    NativeOutputSessionHost,
    SessionHost,
    SessionRequestHost,
    SessionStats,
    effect_location,
    from_backend_error,
)
from agnette.agl.runtime.test_context import EffectKind, refuse_in_companion
from agnette.agl.semantics.exceptions import AglRaise
from agnette.agl.semantics.values import BoolValue, IntValue, TextValue
from agnette.core.cleanup import run_cleanup_steps

if TYPE_CHECKING:
    from agnette.agent.spec import AgentSpec
    from agnette.agent.spec_defaults import AgentSpecResolver
    from agnette.agl.ir.contracts import ParamDecoder
    from agnette.agl.runtime.engine_config import AgentSandboxResolver
    from agnette.agl.runtime.request import AgentRequest
    from agnette.agl.runtime.sessions import SessionSnapshot
    from agnette.agl.runtime.test_context import TestContext
    from agnette.agl.semantics.values import Value
    from agnette.sandbox.prepare import SandboxContext
    from agnette.sandbox.request import SandboxLimits

__all__ = ["NativeRequestSessionHost", "RealAgents", "TestSessionHost"]

_UNANSWERED = (
    "An agent call is blocked in a test: no fake answers it, and it cannot reach a real agent"
)


class NativeRequestSessionHost(SessionHost, SessionRequestHost, NativeOutputSessionHost, Protocol):
    """A session host taking whole requests and selecting native output schemas."""


@dataclass(frozen=True, slots=True)
class RealAgents:
    """A host's agent services, each called for only once a test allows real agents.

    ``agent_sandbox_resolver`` takes the decoders of the engine settings; its ``None``
    means no configured agent sandbox applies.
    """

    session_host: Callable[[], NativeRequestSessionHost]
    sandbox_context: Callable[[], SandboxContext]
    agent_spec_resolver: Callable[[], AgentSpecResolver]
    agent_sandbox_resolver: Callable[[Mapping[str, ParamDecoder]], AgentSandboxResolver | None]


class TestSessionHost(SessionHost):
    """A test's sessions, each real or fake from its opening on.

    A session opened while the test allows real agents is the real host's, created for
    the first one; any other is held in memory and answered by the test's fake.
    """

    def __init__(
        self,
        tests: TestContext,
        agents: RealAgents | None,
        decoders: Mapping[str, ParamDecoder],
    ) -> None:
        self._tests = tests
        self._agents = agents
        self._decoders = decoders
        self._fake = _FakeSessionHost(tests)
        self._real_host: NativeRequestSessionHost | None = None
        self._real: set[str] = set()
        self._default: str | None = None
        self._carried: frozenset[str] = frozenset()

    # -- the host's configuration, which applies while real agents are allowed --

    def resolve_agent_spec(self, spec: AgentSpec) -> AgentSpec:
        """Apply the host's agent defaults to *spec*."""
        return spec if self._allowed() is None else self._spec_resolver(spec)

    def resolve_agent_sandbox(self, spec: AgentSpec) -> Value | None:
        """Return the host's configured sandbox of *spec*'s calls, if one applies."""
        if self._allowed() is None or self._sandbox_resolver is None:
            return None
        return self._sandbox_resolver(spec)

    @cached_property
    def _spec_resolver(self) -> AgentSpecResolver:
        return cast(RealAgents, self._agents).agent_spec_resolver()

    @cached_property
    def _sandbox_resolver(self) -> AgentSandboxResolver | None:
        return cast(RealAgents, self._agents).agent_sandbox_resolver(self._decoders)

    def _allowed(self) -> RealAgents | None:
        """The host's agent services, if the test allows real agents now."""
        return self._agents if self._tests.allows(EffectKind.AGENT) else None

    # -- opening ------------------------------------------------------------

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
        host = self._opening()
        handle = host.open(
            agent,
            transport,
            name=name,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env,
        )
        return self._opened(host, handle)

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
        host = self._opening()
        handle = host.open_ephemeral(
            agent,
            transport,
            single_prompt=single_prompt,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env,
        )
        return self._opened(host, handle)

    def default(
        self,
        agent: AgentSpec,
        transport: str,
        *,
        permission_mode: PermissionMode = PermissionMode.NONE,
        sandbox: SandboxLimits | None = None,
        env: dict[str, str],
    ) -> str:
        if self._default is None:
            self._default = self.open(
                agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
            )
        return self._default

    def fork(self, handle: str) -> str:
        host = self._unsuspended(handle)
        return self._opened(host, host.fork(handle))

    def _opening(self) -> NativeRequestSessionHost:
        """The host of a session opened now."""
        agents = self._allowed()
        if agents is None:
            return self._fake
        if self._real_host is None:
            self._real_host = agents.session_host()
        return self._real_host

    def _opened(self, host: NativeRequestSessionHost, handle: str) -> str:
        if host is not self._fake:
            self._real.add(handle)
        return handle

    # -- using a session ----------------------------------------------------

    def _owner(self, handle: str) -> NativeRequestSessionHost:
        return (
            cast(NativeRequestSessionHost, self._real_host) if handle in self._real else self._fake
        )

    def _unsuspended(self, handle: str) -> NativeRequestSessionHost:
        """The host to reach the agent of *handle* through.

        A real session is refused within a handler, where nothing is allowed.
        """
        if handle in self._real:
            refused = self._tests.refusal(EffectKind.AGENT, effect_location())
            if refused is not None:
                raise AglRaise(refused)
        return self._owner(handle)

    def ask(self, handle: str, prompt: str) -> str:
        return self._unsuspended(handle).ask(handle, prompt)

    def ask_request(self, handle: str, request: AgentRequest) -> AgentResponse:
        return self._unsuspended(handle).ask_request(handle, request)

    def chat(self, handle: str, prompt: str) -> None:
        self._unsuspended(handle).chat(handle, prompt)

    def compact(self, handle: str, instructions: str = "") -> None:
        self._unsuspended(handle).compact(handle, instructions)

    def agent_chat(self, request: AgentRequest) -> AgentResponse:
        """Chat outside any session: with the real agent if allowed, else the fake."""
        agents = self._allowed()
        if agents is None:
            return self._fake.agent_chat(request)
        return run_agent_chat(request, get_sandbox_context=agents.sandbox_context)

    def output_schema(self, handle: str, agent: AgentSpec, schema: str) -> str | None:
        return self._owner(handle).output_schema(handle, agent, schema)

    def reset(self, handle: str) -> None:
        self._owner(handle).reset(handle)

    def set_name(self, handle: str, name: str) -> None:
        self._owner(handle).set_name(handle, name)

    def stats(self, handle: str) -> SessionStats:
        return self._owner(handle).stats(handle)

    def snapshot(self, handle: str) -> SessionSnapshot:
        return self._owner(handle).snapshot(handle)

    def close(self, handle: str) -> None:
        self._owner(handle).close(handle)

    # -- all sessions -------------------------------------------------------

    def reset_all(self) -> None:
        self._default = None
        steps = [self._fake.reset_all]
        if self._real_host is not None:
            steps.append(self._real_host.reset_all)
        run_cleanup_steps(steps)

    def close_all(self) -> None:
        if self._real_host is not None:
            self._real_host.close_all()

    def portable(self, handles: Sequence[str]) -> PortableSet:
        real = [handle for handle in handles if handle in self._real]
        if real:
            refuse_in_companion(self._tests, EffectKind.AGENT)
        self._fake.portable([handle for handle in handles if handle not in self._real])
        self._carried = frozenset(handles)
        if self._real_host is None:
            return PortableSet()
        return self._real_host.portable(real)

    def enter_forked_child(self, portables: PortableSet) -> None:
        self._fake.enter_forked_child(PortableSet())
        if self._real_host is not None:
            self._real_host.enter_forked_child(portables)
        if self._default not in self._carried:
            self._default = None


class _FakeSessionHost(AgentDispatcherSessionHost):
    """Sessions held in memory, whose agent is the handler the test has installed.

    A prompt or chat goes to the handler installed when it is sent; without one it is
    refused. Lifecycle operations only check the handle.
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
            refused = tests.refusal(EffectKind.AGENT, location) or tests.refuse(
                EffectKind.AGENT, _UNANSWERED, location
            )
            raise AglRaise(refused)
        args = (
            agent_value(agent, tests.nominals),
            TextValue(prompt),
            TextValue(session),
            IntValue(attempt),
            BoolValue(interactive),
        )
        reply = tests.call_handler(handler, args, location)
        return cast(TextValue, reply).value
