"""Configuration fallback for the shipped ``devel implement-plan`` command."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from agnette.agm.cli_support.args import ExecArgs
from agnette.agm.commands.exec import run
from tests.conftest import FakeAgentTransport


def test_implement_plan_inherits_implement_tasks_settings(
    config_home: Callable[[str], None], fake_agent_transport: FakeAgentTransport
) -> None:
    config_home(
        '[devel.implement-tasks]\nimpl-model = "impl-test"\nreview-model = "review-test"\n'
        "jobs = 3\ninteractive = true\n"
    )
    entry = Path(__file__).resolve().parents[1] / "packages/devel/src/deliver.agl"
    run(
        ExecArgs(
            file=str(entry),
            program="implement-plan-main",
            argument_tokens=["--no-trace", "--agent", "claude/sonnet"],
        )
    )

    (_, make_tasks_argv), (prompt, implement_tasks_argv) = fake_agent_transport.calls
    assert "-p" in make_tasks_argv
    assert "-p" not in implement_tasks_argv
    assert "impl-test" in prompt
    assert "review-test" in prompt
    assert "3 parallel subagents" in prompt
