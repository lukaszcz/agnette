"""Run the one ``@test`` of an AgL source, or a source outside a test."""

from __future__ import annotations

import json
import os
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.agent.spec_defaults import AgentSpecResolver
from agnette.agl import PipelineDriver
from agnette.agl.pipeline import PreparedProgram
from agnette.agl.program_host import RunError
from agnette.agl.runtime import test_context
from agnette.agl.runtime.engine_config import AgentSandboxResolver
from agnette.agl.runtime.test_sessions import RealAgents
from agnette.core.record_log import read_records
from agnette.sandbox.prepare import SandboxContext
from tests._agl_helpers import agl_roots, unavailable_sandbox_context

_CLAUDE = """#!{python}
import sys
print("cli reply")
with open({log!r}, "a") as log:
    log.write(" ".join(sys.argv[1:]).replace(chr(10), " ") + chr(10))
"""


def run_the_test(
    directory: Path,
    source: str,
    *,
    resolve_agent_spec: AgentSpecResolver | None = None,
    resolve_agent_sandbox: AgentSandboxResolver | None = None,
    get_sandbox_context: Callable[[], SandboxContext] = unavailable_sandbox_context,
    real_agents: RealAgents | None = None,
) -> tuple[RunError | None, list[str]]:
    """Run the one test of *source*; return its exception and the refused effect kinds."""
    log = directory / "blocked"
    driver = PipelineDriver(
        resolve_agent_spec=resolve_agent_spec,
        resolve_agent_sandbox=resolve_agent_sandbox,
        get_sandbox_context=get_sandbox_context,
        real_agents=real_agents,
    )
    suite = driver.discover_tests(_prepare(directory, source))
    assert suite.diagnostics == (), suite.diagnostics
    [test] = suite.tests
    result = driver.run_test(
        suite, test, context=test_context.TestContext(log), process_environment=dict(os.environ)
    )
    assert result.diagnostics == []
    return result.error, [json.loads(record)["kind"] for record in read_records(log)]


def source_of_test(body: str, *, header: str) -> str:
    """The source of a test running *body* below *header*."""
    return f"{header}\n@test\ndef check() -> unit =\n{textwrap.indent(body, '  ')}"


def assert_passes(directory: Path, source: str) -> None:
    """Require the one test of *source* to pass with no effect refused."""
    error, refused = run_the_test(directory, source)
    assert (error, refused) == (None, []), error


def assert_outside_test_error(directory: Path, header: str, call: str) -> None:
    """Require *call*, made by a program below *header*, to raise ``OutsideTestError``."""
    source = f"""{header}
program def main() -> unit =
  let _ = {call}
"""
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = driver.run_prepared(_prepare(directory, source), select_default_program=True)

    assert result.diagnostics == []
    assert result.error is not None
    assert result.error.type_name == "OutsideTestError"


def fake_claude(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a fake ``claude`` on ``PATH`` and return the log of its arguments."""
    binaries = directory / "bin"
    binaries.mkdir()
    log = directory / "claude.log"
    claude = binaries / "claude"
    claude.write_text(_CLAUDE.format(python=sys.executable, log=str(log)))
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binaries}{os.pathsep}{os.environ['PATH']}")
    return log


def _prepare(directory: Path, source: str) -> PreparedProgram:
    entry = directory / "entry.agl"
    entry.write_text(source)
    return PipelineDriver.prepare_program(source, entry_path=entry, roots=agl_roots(directory))
