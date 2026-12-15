"""``deliver-plan`` of the ``devel`` package, with a scripted mock agent.

The orchestrator and the executor are each an agent or a session; the mock is a command agent
that logs what each role is asked to implement.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests._devel_helpers import run_devel_program
from tests._git_helpers import write_script

_TASKS = ("one", "two")

_MOCK_AGENT = f"""#!{sys.executable}
import json, re, sys
from pathlib import Path

scenario, prompt, role = Path(sys.argv[1]), Path(sys.argv[2]).read_text(), sys.argv[3]
implemented = scenario / "implemented"
names = [line.split()[1] for line in implemented.read_text().splitlines()]


def next_task():
    remaining = [name for name in {_TASKS!r} if name not in names]
    if not remaining:
        return {{"$case": "None"}}
    return {{"$case": "Some", "value": str(scenario / "tasks" / f"{{remaining[0]}}.md")}}


if implementation := re.search(r"Implement the task described in @(\\S+)\\.", prompt):
    with implemented.open("a") as log:
        log.write(f"{{role}} {{Path(implementation[1]).stem}}\\n")
elif verification := re.search(r"Verify if (\\S+) is completed", prompt):
    if names.count("one") == 1 and Path(verification[1]).stem == "one":
        print(json.dumps({{"$case": "Incomplete", "reason": "not yet"}}))
    else:
        print(json.dumps({{"$case": "Complete", "next-task-file": next_task()}}))
else:
    print(json.dumps(next_task()))
"""


@pytest.mark.parametrize(
    ("orchestrator", "executor", "verify", "implemented"),
    [
        pytest.param(
            "orchestrator", "Session::open(executor)", True, ["one", "one", "two"], id="verified"
        ),
        pytest.param(
            "Session::open(orchestrator)", "executor", False, ["one", "two"], id="unverified"
        ),
    ],
)
def test_an_agent_or_a_session_orchestrates_and_executes_each_task_in_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    orchestrator: str,
    executor: str,
    verify: bool,
    implemented: list[str],
) -> None:
    (tmp_path / "implemented").touch()
    script = write_script(tmp_path, "agent", _MOCK_AGENT)

    def agent(role: str) -> str:
        command = f"{script} {tmp_path} \\%{{PROMPT_FILE}} {role} \\%{{SESSION_ID}}"
        return f'let {role}: Agent = AgentCommand("{command}")'

    body = f"""
std/config::sandbox := Disabled
{agent("orchestrator")}
{agent("executor")}
{agent("reviewer")}
{orchestrator}.deliver-plan(
  "plan.md", "{tmp_path}/tasks", {executor}, reviewer, reviewer, {str(verify).lower()}, 0, false
)
"""

    run_devel_program(body, tmp_path, monkeypatch, imports=("std/config", "devel/deliver"))

    assert (tmp_path / "implemented").read_text().splitlines() == [
        f"executor {name}" for name in implemented
    ]
