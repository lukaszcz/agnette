"""The agent sessions of a test, which never reach a backend."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agnette.agent.spec import PermissionMode
from agnette.agl.runtime.sessions import AgentDispatcherSessionHost

if TYPE_CHECKING:
    from agnette.agent.spec import AgentSpec
    from agnette.sandbox.request import SandboxLimits

__all__ = ["TestSessionHost"]


class TestSessionHost(AgentDispatcherSessionHost):
    """Sessions held in memory, with no agent behind them.

    Prompts and chats are the evaluator's to refuse before they reach a session.
    """

    def __init__(self) -> None:
        super().__init__(None)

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
        del name
        return self.open_ephemeral(
            agent, transport, permission_mode=permission_mode, sandbox=sandbox, env=env
        )

    def reset(self, handle: str) -> None:
        self._snapshot_for(handle, "reset")

    def fork(self, handle: str) -> str:
        snapshot = self._snapshot_for(handle, "fork")
        fork = self._new_handle()
        self._sessions[fork] = snapshot
        return fork
