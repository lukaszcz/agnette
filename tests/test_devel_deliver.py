"""Sequential plan delivery of the ``devel`` package, with a scripted mock agent.

The orchestrator, the executor and the reviewer are each an agent or a session; the mock is a
command agent that logs what each role is asked to implement or review.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests._devel_helpers import run_devel_program, scripted_agent
from tests._git_helpers import write_script

_TASKS = ("one", "two")

_MOCK_AGENT = f"""#!{sys.executable}
import json, re, sys
from pathlib import Path

scenario, role, prompt = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]).read_text()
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
elif prompt.startswith("Review "):
    with (scenario / "reviewed").open("a") as log:
        log.write(f"{{role}}\\n")
    print(json.dumps({{"issues": []}}))
else:
    print(json.dumps(next_task()))
"""


def _deliver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery: str) -> list[str]:
    """Run the AgL *delivery* on the mock roles; return the tasks implemented, in order."""
    (tmp_path / "implemented").touch()
    (tmp_path / "reviewed").touch()
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "PROGRESS.md").touch()
    script = write_script(tmp_path, "agent", _MOCK_AGENT)
    roles = "\n".join(
        scripted_agent(role, script, tmp_path, role)
        for role in ("orchestrator", "executor", "reviewer")
    )
    body = f"std/config::sandbox := Disabled\n{roles}\n{delivery}\n"

    run_devel_program(body, tmp_path, monkeypatch, imports=("std/config", "devel/deliver"))

    implemented = (tmp_path / "implemented").read_text().splitlines()
    assert all(line.split()[0] == "executor" for line in implemented)
    return [line.split()[1] for line in implemented]


@pytest.mark.parametrize(
    ("orchestrator", "executor", "reviewer", "verify", "refine_steps", "implemented"),
    [
        pytest.param(
            "orchestrator",
            "Session::open(executor)",
            "reviewer",
            True,
            0,
            ["one", "one", "two"],
            id="verified",
        ),
        pytest.param(
            "Session::open(orchestrator)",
            "executor",
            "Session::open(reviewer)",
            False,
            1,
            ["one", "two"],
            id="refined",
        ),
    ],
)
def test_an_agent_or_a_session_fills_each_role_of_a_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    orchestrator: str,
    executor: str,
    reviewer: str,
    verify: bool,
    refine_steps: int,
    implemented: list[str],
) -> None:
    delivery = f"""
let review-agent = {reviewer}
{orchestrator}.deliver-plan(
  "plan.md", "{tmp_path}/tasks", {executor}, review-agent, review-agent,
  {str(verify).lower()}, {refine_steps}, false
)
"""

    assert _deliver(tmp_path, monkeypatch, delivery) == implemented

    reviewed = (tmp_path / "reviewed").read_text().split()
    assert reviewed == ["reviewer"] * refine_steps * len(implemented)


def test_the_deliver_command_runs_one_task_at_a_time_in_place_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Outside a git repository, so a task run in a worktree would fail.
    delivery = f"""
deliver::deliver-main(
  plan-file = "plan.md", tasks-dir = "{tmp_path}/tasks", agent = orchestrator, exec-agent = executor
)
"""

    assert _deliver(tmp_path, monkeypatch, delivery) == ["one", "one", "two"]
