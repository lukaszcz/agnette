"""The agent sessions of a test: fake, held by its policy, or real, held by the host."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Protocol, cast

from agnette.agent.session.protocol import PortableSet
from agnette.agent.spec import PermissionMode
from agnette.agl.runtime.agents import run_agent_chat
from agnette.agl.runtime.effect_policy import EffectKind, PolicySessionHost, companion_handler
from agnette.agl.runtime.sessions import (
    NativeOutputSessionHost,
    SessionHost,
    SessionRequestHost,
    effect_location,
)
from agnette.core.cleanup import run_cleanup_steps

if TYPE_CHECKING:
    from agnette.agent.spec import AgentSpec
    from agnette.agent.spec_defaults import AgentSpecResolver
    from agnette.agl.ir.contracts import ParamDecoder
    from agnette.agl.runtime.effect_policy import EffectPolicy
    from agnette.agl.runtime.engine_config import AgentSandboxResolver
    from agnette.agl.runtime.request import AgentRequest, AgentResponse
    from agnette.agl.runtime.sessions import SessionSnapshot, SessionStats
    from agnette.agl.semantics.values import Value
    from agnette.sandbox.prepare import SandboxContext
    from agnette.sandbox.request import SandboxLimits

__all__ = ["NativeRequestSessionHost", "RealAgents", "TestSessionHost"]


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
        policy: EffectPolicy,
        agents: RealAgents | None,
        decoders: Mapping[str, ParamDecoder],
    ) -> None:
        self._policy = policy
        self._agents = agents
        self._decoders = decoders
        self._fake = PolicySessionHost(policy)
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
        return self._agents if self._policy.allows(EffectKind.AGENT) else None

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
            self._policy.handler(EffectKind.AGENT, effect_location())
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
        self._unsuspended(handle).reset(handle)

    def set_name(self, handle: str, name: str) -> None:
        self._unsuspended(handle).set_name(handle, name)

    def stats(self, handle: str) -> SessionStats:
        return self._unsuspended(handle).stats(handle)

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
            companion_handler(self._policy, EffectKind.AGENT)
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
