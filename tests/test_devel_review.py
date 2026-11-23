"""Severity thresholds in the shipped review workflows."""

import json
from pathlib import Path

import pytest

from agnette.agm.cli_support.args import ExecArgs
from agnette.agm.commands.exec import run
from tests.conftest import FakeAgentTransport

_ENTRY = Path(__file__).resolve().parents[1] / "packages/devel/src/review.agl"
_VALID = '{"result":{"$case":"Valid","fix-description":"Fixed issue"}}'


def _review(severity: str) -> dict[str, list[dict[str, str]]]:
    return {"issues": [{"severity": severity, "location": "app.py:1:1", "description": "Bug"}]}


@pytest.mark.usefixtures("config_home")
@pytest.mark.parametrize(
    ("severity", "high_valid"), [("MEDIUM", False), ("HIGH", True), ("CRITICAL", True)]
)
def test_revise_reports_only_high_or_critical_issues(
    severity: str,
    high_valid: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fake_agent_transport: FakeAgentTransport,
) -> None:
    review = tmp_path / "review.json"
    review.write_text(json.dumps(_review(severity)), encoding="utf-8")
    fake_agent_transport.queue(fake_agent_transport.codex_success(_VALID))

    run(
        ExecArgs(
            file=str(_ENTRY),
            program="revise-main",
            argument_tokens=["--no-trace", "--agent", "codex/o3", str(review)],
        )
    )

    report = capsys.readouterr().out.strip().splitlines()[-1]
    assert report == (
        "At least one HIGH or CRITICAL issue was valid."
        if high_valid
        else "There were no valid HIGH or CRITICAL issues."
    )
    assert len(fake_agent_transport.calls) == 1


@pytest.mark.usefixtures("config_home")
def test_refine_continues_after_valid_medium_issue(
    fake_agent_transport: FakeAgentTransport,
) -> None:
    fake_agent_transport.queue(
        fake_agent_transport.codex_success(json.dumps({"result": _review("MEDIUM")})),
        fake_agent_transport.codex_success(_VALID),
        fake_agent_transport.codex_success('{"result":{"issues":[]}}'),
    )

    run(
        ExecArgs(
            file=str(_ENTRY),
            program="refine-main",
            argument_tokens=[
                "--no-trace",
                "--review-agent",
                "codex/o3",
                "--revise-agent",
                "codex/o3",
                "--no-save-reviews",
                "against main",
            ],
        )
    )

    assert len(fake_agent_transport.calls) == 3
