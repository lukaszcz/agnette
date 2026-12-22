"""Call-scoped agent services for standard-library companions."""

from __future__ import annotations

import contextvars
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from agnette.agl.ir.builtin_nominals import BuiltinNominals
from agnette.util.scoping import ScopedVar

if TYPE_CHECKING:
    from agnette.agent.spec import AgentSpec
    from agnette.agent.spec_defaults import AgentSpecResolver
    from agnette.agl.runtime.request import AgentRequest, AgentResponse
    from agnette.agl.semantics.values import Value


@dataclass(frozen=True, slots=True)
class HostAgentServices:
    """Agent identities, configured defaults, and foreground chats owned by the host.

    ``default_sandbox`` is the ``AgentSandbox`` a call of a resolved spec omitting ``sandbox`` uses.
    ``chat`` hands the terminal to a fresh conversation, raising as ``run_agent_chat`` does.
    """

    nominals: BuiltinNominals
    resolve_agent_spec: AgentSpecResolver | None
    default_sandbox: Callable[[AgentSpec], Value]
    chat: Callable[[AgentRequest], AgentResponse]


_ACTIVE_SERVICES: contextvars.ContextVar[HostAgentServices] = contextvars.ContextVar(
    "agl_host_agent_services"
)


def active_agent_services(services: HostAgentServices) -> ScopedVar[HostAgentServices]:
    return ScopedVar(_ACTIVE_SERVICES, services)


def current_agent_services() -> HostAgentServices:
    """Return the services published by :func:`active_agent_services`.

    Valid only inside an extern call under that scope; raises ``LookupError`` outside.
    """
    return _ACTIVE_SERVICES.get()
