"""The bundled ``devel`` package, installed and run through its registered commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from typer.main import get_command

import agnette.agm.cli as cli
from tests._package_helpers import install_directory
from tests.conftest import FakeAgentTransport

_DEVEL = Path(__file__).resolve().parents[1] / "packages" / "devel"

_ISSUE = {"severity": "HIGH", "location": "one.py:1:1", "description": "Wrong bound"}


def test_refine_alternates_the_review_and_revise_agents_configured_for_their_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    install_directory(_DEVEL, home=home, env={})
    (home / ".agm" / "config.toml").write_text(
        '[devel.review]\nagent = "claude/reviewer"\n'
        '[devel.revise]\nagent = "claude/reviser"\nfresh-sessions = true\n'
    )

    def answer(value: object) -> object:
        return fake_agent_transport.success(
            json.dumps({"type": "result", "structured_output": value})
        )

    fake_agent_transport.queue(
        answer({"issues": [_ISSUE]}),
        answer({"$case": "Valid", "fix-description": "Fixed the bound"}),
        answer({"issues": []}),
    )

    result = CliRunner().invoke(
        get_command(cli.app),
        ["devel", "refine", "the last commit"],
        prog_name="agm",
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    prompts = [prompt for prompt, _ in fake_agent_transport.calls]
    models = [argv[argv.index("--model") + 1] for _, argv in fake_agent_transport.calls]
    assert models == ["reviewer", "reviser", "reviewer"]
    assert "the last commit" in prompts[0]
    assert "Wrong bound" in prompts[1]
    reviews = (tmp_path / ".agent-files" / "reviews").glob("*.json")
    assert sorted(json.loads(review.read_text())["issues"] for review in reviews) == [[], [_ISSUE]]
