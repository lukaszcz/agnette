"""What an ``AgentCommand`` must satisfy to hold a session, whoever hosts it."""

from __future__ import annotations

from dataclasses import dataclass

from agnette.agent.runner import command_targets_session_id
from agnette.agent.session.protocol import SessionAgentError, SessionHostError
from agnette.agent.spec import AgentCommand
from agnette.util.interp import InterpolationError

__all__ = ["CommandSessionRules", "command_session_rules"]


@dataclass(frozen=True, slots=True)
class CommandSessionRules:
    """A command admitted to a session.

    ``continues_conversation`` is whether *command* takes a ``%{SESSION_ID}``, without
    which every prompt is on its own.
    """

    command: list[str]
    continues_conversation: bool


def command_session_rules(
    agent: AgentCommand, *, name: str, single_use: bool
) -> CommandSessionRules:
    """Admit *agent* to a session.

    A *single_use* session is never continued by its holder, so needs no
    ``%{SESSION_ID}``. Raises ``SessionHostError`` for a *name* or for a continuing
    session without one, and ``SessionAgentError`` for a command that does not parse.
    """
    if name:
        raise SessionHostError("Command sessions do not support names", "open")
    try:
        command = agent.argv()
        continues = command_targets_session_id(command)
    except (ValueError, InterpolationError) as exc:
        raise SessionAgentError(str(exc), "open", "invalid_agent") from exc
    if not continues and not single_use:
        raise SessionHostError(
            "A continuing command session requires a %{SESSION_ID} placeholder in its "
            "command; without one, ask through the agent value: AgentCommand(...).ask(...)",
            "open",
        )
    return CommandSessionRules(command, continues)
