"""Instructions sent to agents by the shipped development workflows."""

from pathlib import Path

import pytest

from agnette.agm.cli_support.args import ExecArgs
from agnette.agm.commands.exec import run
from tests.conftest import FakeAgentTransport


@pytest.mark.usefixtures("config_home")
@pytest.mark.parametrize(
    ("module", "program", "args", "instructions"),
    [
        (
            "deliver",
            "make-tasks-main",
            ["plan.md"],
            ["Unless explicitly specified otherwise in the plan"],
        ),
        (
            "plan",
            "plan-design",
            [],
            [
                "Use subagents for the research",
                "cite every source by link",
                "Do NOT leave unverified assumptions or open design decisions",
            ],
        ),
    ],
)
def test_devel_prompt_requirements(
    module: str,
    program: str,
    args: list[str],
    instructions: list[str],
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_transport: FakeAgentTransport,
) -> None:
    monkeypatch.setenv("VISUAL", "true")
    entry = Path(__file__).resolve().parents[1] / f"packages/devel/src/{module}.agl"
    run(
        ExecArgs(
            file=str(entry),
            program=program,
            argument_tokens=["--no-trace", "--agent", "claude/sonnet", *args],
        )
    )

    ((prompt, _),) = fake_agent_transport.calls
    for instruction in instructions:
        assert instruction in prompt
