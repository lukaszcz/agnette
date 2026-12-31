"""Checker warnings survive later match-compilation failures on every pipeline surface."""

from __future__ import annotations

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.pipeline import ProgramDiscovery
from agnette.agl.program_host import RunResult
from agnette.agl.repl.session import EntryResult, ReplSession
from tests._agl_helpers import prepare_inline_code, run_inline_code

_FAILING_SOURCE = (
    'let idle = AgentCommand("idle")\n'
    'let response: text = ask("Q", parse-error-retries = 0)\n'
    "case true of\n"
    "  | true => ()\n"
)


def _assert_warning_then_match_error(
    result: RunResult | ProgramDiscovery | EntryResult,
) -> None:
    assert [(item.line, item.severity, item.warning_name) for item in result.warnings] == [
        (2, "warning", "noop-parse-retries")
    ]
    assert [(item.line, item.severity) for item in result.diagnostics] == [(3, "error")]


@pytest.mark.parametrize("check_only", [False, True])
def test_run_preserves_checker_warning_before_match_failure(check_only: bool) -> None:
    result = run_inline_code(
        PipelineDriver(
            resolve_agent_spec=None, agent_dispatcher=lambda _request: "", get_sandbox_context=None
        ),
        _FAILING_SOURCE,
        check_only=check_only,
    )

    assert not result.ok
    _assert_warning_then_match_error(result)


def test_discovery_preserves_checker_warning_before_match_failure() -> None:
    runtime = PipelineDriver(
        resolve_agent_spec=None, agent_dispatcher=lambda _request: "", get_sandbox_context=None
    )
    result = runtime.discover_programs(prepare_inline_code(_FAILING_SOURCE))

    assert result.compiled is None
    _assert_warning_then_match_error(result)


def test_repl_preserves_checker_warning_before_match_failure() -> None:
    result = ReplSession(agent_dispatcher=lambda _request: "").eval_entry(_FAILING_SOURCE)

    assert not result.ok
    _assert_warning_then_match_error(result)
