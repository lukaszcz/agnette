"""The ``devel`` package's agent-assisted merge on real git, with a mocked agent."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests._devel_helpers import run_devel_program, scripted_agent
from tests._git_helpers import (
    commit_file,
    conflicting_branches,
    git_output,
    git_parents,
    git_rev,
    git_run,
    init_repo,
    write_file,
    write_script,
)
from tests.conftest import FakeAgentTransport

_BODY = """
try
  AgentClaude("sonnet", "high").merge("%s")
  print("merged")
catch GitError =>
  print("raised")
"""

# Resolves the conflict of ``conflicting_branches``, or commits everything, as the prompt asks.
_MOCK_AGENT = f"""#!{sys.executable}
import subprocess, sys
from pathlib import Path

if "Fix all conflicts" in Path(sys.argv[1]).read_text():
    Path("f.txt").write_text("both\\n")
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-q", "--no-edit", "-m", "by the agent"], check=True)
print("agent output")
"""


def _run_merge(
    ref: str, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> str:
    """Run ``devel/git``'s ``merge(ref)`` on an agent in *repo*; return ``merged`` or ``raised``."""
    run_devel_program(_BODY % ref, repo, monkeypatch, imports=("devel/git",))
    return capsys.readouterr().out.strip()


def test_conflicting_merge_asks_the_agent_to_finish_it(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_agent_transport: FakeAgentTransport,
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    conflicting_branches(repo, env)
    main = git_rev(repo, env)

    def resolve() -> object:
        write_file(repo, "f.txt", "both\n")
        git_run(repo, ["add", "f.txt"], env)
        git_run(repo, ["commit", "--no-edit", "-q"], env)
        return fake_agent_transport.success("done")

    fake_agent_transport.queue(resolve)

    assert _run_merge("other", repo, monkeypatch, capsys) == "merged"
    assert len(fake_agent_transport.calls) == 1
    assert git_parents(repo, env) == [
        main,
        git_rev(repo, env, "other"),
    ]
    assert git_output(repo, ["show", "HEAD:f.txt"], env) == "both"
    assert git_output(repo, ["status", "--porcelain"], env) == ""


def test_clean_merge_does_not_ask_the_agent(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_agent_transport: FakeAgentTransport,
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    git_run(repo, ["checkout", "-qb", "other"], env)
    commit_file(repo, env, name="theirs.txt")
    git_run(repo, ["checkout", "-q", "main"], env)
    commit_file(repo, env, name="ours.txt")
    main = git_rev(repo, env)

    assert _run_merge("other", repo, monkeypatch, capsys) == "merged"
    assert fake_agent_transport.calls == []
    assert git_parents(repo, env) == [
        main,
        git_rev(repo, env, "other"),
    ]


def test_failing_merge_raises_git_error_without_asking_the_agent(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_agent_transport: FakeAgentTransport,
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    head = git_rev(repo, env)

    assert _run_merge("no-such-ref", repo, monkeypatch, capsys) == "raised"
    assert fake_agent_transport.calls == []
    assert git_rev(repo, env) == head


@pytest.mark.parametrize("interactive", [False, True])
def test_merge_command_resolves_conflicts_in_a_chat_only_on_request(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_transport: FakeAgentTransport,
    interactive: bool,
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    conflicting_branches(repo, env)
    body = f"""
std/config::sandbox := Disabled
agent-git::merge-main(
  ref = "other", agent = AgentClaude("sonnet", "high"), interactive = {str(interactive).lower()}
)
"""

    run_devel_program(body, repo, monkeypatch, imports=("std/config", "devel/git as agent-git"))

    ((_, argv),) = fake_agent_transport.calls
    assert ("-p" in argv) != interactive


@pytest.mark.parametrize("interactive", [False, True])
def test_a_session_resolves_a_conflicting_merge_and_commits(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    interactive: bool,
) -> None:
    """A chat gives the agent the terminal, so only then does its output reach it uncaptured."""
    repo = init_repo(tmp_path / "repo", env)
    conflicting_branches(repo, env)
    script = write_script(tmp_path, "agent", _MOCK_AGENT)
    body = f"""
std/config::sandbox := Disabled
{scripted_agent("agent", script)}
let session = Session::open(agent)
session.merge("other", {str(interactive).lower()})
std/fs::write("left.txt", "left")
session.commit()
"""

    run_devel_program(body, repo, monkeypatch, imports=("std/config", "std/fs", "devel/git"))

    assert capfd.readouterr().out.count("agent output") == (1 if interactive else 0)
    assert git_output(repo, ["show", "HEAD~1:f.txt"], env) == "both"
    assert git_output(repo, ["show", "HEAD:left.txt"], env) == "left"
    assert git_output(repo, ["status", "--porcelain"], env) == ""
