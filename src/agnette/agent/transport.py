"""Host-neutral diagnostics shared by agent transport implementations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, TypeAlias

from agnette.util.text import quoted_excerpt, quoted_tail

AgentOutputPhase: TypeAlias = Literal["progress", "final", "stderr"]
AgentOutputType: TypeAlias = Literal["message", "tool_call", "tool_result"]


class AgentOutputCallback(Protocol):
    def __call__(
        self,
        phase: AgentOutputPhase,
        text: str,
        *,
        event_type: AgentOutputType | None = None,
        tool_name: str | None = None,
        tool_call_id: str | None = None,
    ) -> None: ...


AgentTransportFailureCause: TypeAlias = Literal[
    "spawn_failure",
    "sandbox_failure",
    "timeout",
    "nonzero_exit",
    "interpolation_failure",
    "protocol_failure",
]


@dataclass(frozen=True, slots=True)
class AgentCallInfo:
    """Process details from one agent invocation, when a process was prepared.

    ``sandboxed``/``permission_mode`` record whether the call ran under the
    sandbox library and which :class:`~agnette.agent.spec.PermissionMode` its argv
    was built with, as that mode's plain string value — this module never
    imports ``agent.spec``, so callers pass ``PermissionMode.X.value``.
    """

    argv: list[str]
    prompt_via_stdin: bool
    elapsed: float
    exit_code: int | None
    sandboxed: bool
    permission_mode: str

    def to_trace(self) -> dict[str, object]:
        """Return the host-neutral call details in trace-record form."""
        return {
            "argv": self.argv,
            "prompt_via_stdin": self.prompt_via_stdin,
            "elapsed": self.elapsed,
            "exit_code": self.exit_code,
            "sandboxed": self.sandboxed,
            "permission_mode": self.permission_mode,
        }


_STDERR_TAIL_CHARS = 500


def stderr_tail(stderr: str) -> str:
    """Return the bounded stderr diagnostic retained for an agent failure."""
    return stderr[-_STDERR_TAIL_CHARS:]


#: What each failure cause means, worded to follow "failed: ".
_CAUSE_TEXT: dict[str, str] = {
    "spawn_failure": "the agent command could not be started",
    "sandbox_failure": "the sandbox could not be prepared",
    "timeout": "no output within the idle timeout (set by --timeout or [exec] timeout)",
    "interpolation_failure": "a placeholder in the agent command cannot be filled in",
    "protocol_failure": "the agent's output could not be read",
    "invalid_agent": "the agent command is invalid",
    "no_dispatcher": "this host runs no agents",
}


#: Causes whose tail is AgM's own wording of the failure, complete by itself.
_SELF_EXPLAINED = frozenset({"spawn_failure", "interpolation_failure", "invalid_agent"})


def unreadable_output(cli: str, problem: str, output: str) -> str:
    """Word a violation of *cli*'s output format: the *problem*, then the *output* showing it."""
    return (
        f"{problem}: {quoted_excerpt(output)}; "
        f"the installed {cli} version may be incompatible with this AgM version"
    )


def transport_failure_text(
    cause: str, exit_code: int | None, stderr_tail: str, detail: str | None = None
) -> str:
    """Word a transport failure on one line: its cause and detail, then its tail.

    The tail is host text explaining the failure — usually the end of the agent's
    stderr — so it is quoted, not labelled. One that only repeats *detail* is left out.
    """
    reason = " ".join(stderr_tail.split())
    if reason and cause in _SELF_EXPLAINED:
        return reason
    detail = " ".join((detail or "").split())
    tail = "" if detail.endswith(reason) else quoted_tail(stderr_tail)
    if cause == "nonzero_exit":
        summary = (
            f"exited with code {exit_code}" if exit_code else "the agent did not finish its answer"
        )
    else:
        summary = _CAUSE_TEXT.get(cause, cause)
    return summary + (f": {detail}" if detail else "") + (f": {tail}" if tail else "")


class AgentTransportError(Exception):
    """A transport failure with diagnostics independent of a host's error model."""

    def __init__(
        self,
        *,
        cause: AgentTransportFailureCause,
        exit_code: int | None,
        stderr_tail: str,
        elapsed: float,
        call_info: AgentCallInfo,
        detail: str | None = None,
        server_overloaded: bool = False,
    ) -> None:
        super().__init__(cause)
        self.cause = cause
        self.exit_code = exit_code
        self.stderr_tail = stderr_tail
        self.elapsed = elapsed
        self.call_info = call_info
        # Where a stream stopped being valid UTF-8, which the cause alone
        # cannot locate. Carried to whichever host error model reports it.
        self.detail = detail
        # The agent reported its server overloaded: a transient failure worth retrying.
        self.server_overloaded = server_overloaded
