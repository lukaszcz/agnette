"""Agent and shell output are read by their type's data form, never by its own ``Parse``."""

from __future__ import annotations

from decimal import Decimal

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.runtime.agents import value_driven_agent_factory
from agnette.agl.semantics.values import ArrayValue, DecimalValue, Value
from tests._agl_helpers import hermetic_get_sandbox_context, run_inline_code
from tests.conftest import FakeAgentTransport

# ``duration`` has its own ``Parse``, which reads "5m"; its data form is the seconds.
_CASES = [
    ("duration", "30", DecimalValue(Decimal(30))),
    ("array[duration]", "[30]", ArrayValue([DecimalValue(Decimal(30))])),
]
_OWN_NOTATION = [("duration", "5m"), ("array[duration]", '["5m"]')]


def _read(source: str) -> tuple[Value | None, str | None]:
    """Run *source*, which binds ``result``; return it, else the name of what was raised."""
    runtime = PipelineDriver(
        resolve_agent_spec=None,
        agent_dispatcher=value_driven_agent_factory(
            idle_timeout=None, get_sandbox_context=hermetic_get_sandbox_context()
        ),
        get_sandbox_context=hermetic_get_sandbox_context(),
    )
    result = run_inline_code(runtime, source + "\nresult")
    assert not result.diagnostics, result.diagnostics
    if result.error is not None:
        return None, result.error.type_name
    return result.bindings["result"], None


def _exec(typ: str, output: str) -> str:
    return (
        f"let result = exec::[{typ}](\"printf %s '{output.replace(chr(34), chr(92) + chr(34))}'\")"
    )


def _ask(typ: str) -> str:
    return (
        f'let result = ask::[{typ}]("how long", agent = AgentCommand("runner"),\n'
        "  sandbox = AgentSandbox::Disabled, parse-error-retries = 0)"
    )


@pytest.mark.parametrize(("typ", "output", "value"), _CASES)
def test_shell_output_is_read_by_the_data_form(typ: str, output: str, value: Value) -> None:
    assert _read(_exec(typ, output)) == (value, None)


@pytest.mark.parametrize(("typ", "output"), _OWN_NOTATION)
def test_shell_output_in_the_type_s_own_notation_is_refused(typ: str, output: str) -> None:
    assert _read(_exec(typ, output)) == (None, "ExecError")


@pytest.mark.parametrize(("typ", "output", "value"), _CASES)
def test_agent_output_is_read_by_the_data_form(
    typ: str, output: str, value: Value, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success(output))

    assert _read(_ask(typ)) == (value, None)


@pytest.mark.parametrize(("typ", "output"), _OWN_NOTATION)
def test_agent_output_in_the_type_s_own_notation_is_refused(
    typ: str, output: str, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success(output))

    assert _read(_ask(typ)) == (None, "AgentParseError")
