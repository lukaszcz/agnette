"""Shared fakes for CLI agent session tests: the runner subprocess seam and a backend opener."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from agnette.agent.session.cli_adapters import open_cli_session
from agnette.agent.session.protocol import SessionOpenRequest
from agnette.agent.spec import AgentSpec, PermissionMode, SessionTransport
from agnette.core.process import CapturedOutput, ProcessCaptureResult
from agnette.sandbox.request import SandboxLimits
from tests._agl_helpers import unavailable_sandbox_context


@dataclass(frozen=True)
class CaptureOutcome:
    """One subprocess result returned by :class:`CaptureTransport`."""

    stdout: str = "answer"
    returncode: int | None = 0
    stderr: str = ""
    timed_out: bool = False
    spawn_error: str | None = None


class CaptureTransport:
    """The runner subprocess seam, recording argv and stdin without an agent CLI."""

    def __init__(self, outcomes: list[CaptureOutcome | Callable[[], CaptureOutcome]]) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[list[str], str | None]] = []
        self.envs: list[dict[str, str] | None] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def run(argv: list[str], **kwargs: object) -> ProcessCaptureResult:
            stdin_text = kwargs.get("stdin_text")
            self.calls.append((argv, stdin_text if isinstance(stdin_text, str) else None))
            env = kwargs.get("env")
            self.envs.append(env if isinstance(env, dict) else None)
            scripted = self.outcomes.pop(0)
            outcome = scripted if isinstance(scripted, CaptureOutcome) else scripted()
            stdout_callback = kwargs.get("stdout_callback")
            if callable(stdout_callback) and outcome.stdout:
                stdout_callback(outcome.stdout)
            stderr_callback = kwargs.get("stderr_callback")
            if callable(stderr_callback) and outcome.stderr:
                stderr_callback(outcome.stderr)
            return ProcessCaptureResult(
                returncode=outcome.returncode,
                stdout=CapturedOutput(data=outcome.stdout.encode(), truncated=outcome.timed_out),
                stderr=CapturedOutput(data=outcome.stderr.encode(), truncated=outcome.timed_out),
                elapsed=0.1,
                timed_out=outcome.timed_out,
                spawn_error=outcome.spawn_error,
            )

        monkeypatch.setattr("agnette.agent.runner.run_capture_result", run)


def open_cli_backend(
    agent: AgentSpec,
    *,
    name: str = "",
    single_prompt: bool = False,
    permission_mode: PermissionMode = PermissionMode.NONE,
    sandbox: SandboxLimits | None = None,
    env: dict[str, str] | None = None,
    get_sandbox_context=unavailable_sandbox_context,
) -> Any:
    return open_cli_session(
        SessionOpenRequest(
            agent=agent,
            transport=SessionTransport.CLI,
            name=name,
            single_prompt=single_prompt,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env=env or {},
        ),
        idle_timeout=None,
        get_sandbox_context=get_sandbox_context,
    )
