"""The effect policy without a test: no refusal log, a message naming the use."""

from __future__ import annotations

import textwrap
from contextlib import nullcontext

import pytest

from agnette.agent.spec import AgentClaude, AgentCommand
from agnette.agl import PipelineDriver
from agnette.agl.eval.ir_interpreter import IrInterpreter
from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS
from agnette.agl.runtime.effect_policy import (
    EffectKind,
    EffectPolicy,
    PolicySessionHost,
    blocked_policy,
)
from agnette.agl.runtime.host_session import HostSession
from agnette.agl.runtime.sessions import SessionHostError, performing_effect
from agnette.agl.semantics.exceptions import AglRaise, make_builtin_exception
from agnette.agl.semantics.values import TextValue
from tests._agl_helpers import agl_roots, prepare_inline_code, unavailable_sandbox_context

_USE = "reading a command-line argument"


def _bound_policy() -> EffectPolicy:
    policy = blocked_policy(_USE)
    policy.bind(
        nominals=NO_BUILTIN_DECLARATIONS,
        sources={},
        user_site=lambda location: (None, None),
        invoke=lambda function, args, location: TextValue(""),
    )
    return policy


def _message(error: AglRaise) -> str:
    blocked = make_builtin_exception("BlockedEffectError", "", nominals=NO_BUILTIN_DECLARATIONS)
    assert error.exc.nominal == blocked.nominal
    message = error.exc.fields["message"]
    assert isinstance(message, TextValue)
    return message.value


@pytest.mark.parametrize("kind", [EffectKind.AGENT, EffectKind.HTTP])
def test_a_blocked_effect_is_refused_with_its_use(kind: EffectKind) -> None:
    with pytest.raises(AglRaise) as raised:
        _bound_policy().handler(kind)

    assert _USE in _message(raised.value)


def test_the_shell_is_real() -> None:
    policy = _bound_policy()

    assert policy.allows(EffectKind.SHELL)
    assert policy.handler(EffectKind.SHELL) is None
    policy.require_real(EffectKind.SHELL)


def test_sessions_refuse_the_agent() -> None:
    sessions = PolicySessionHost(_bound_policy())
    handle = sessions.open(AgentClaude("", ""), "cli", env={})

    with pytest.raises(AglRaise) as raised, performing_effect(None):
        sessions.chat(handle, "hi")

    assert _USE in _message(raised.value)
    sessions.close(handle)


def test_default_command_session_requires_session_id() -> None:
    sessions = PolicySessionHost(_bound_policy())
    with pytest.raises(SessionHostError):
        sessions.default(AgentCommand("runner"), "cli", env={})
    handle = sessions.default(AgentCommand("runner %{SESSION_ID}"), "cli", env={})
    assert sessions.snapshot(handle).continues_conversation


@pytest.mark.parametrize("carried", [False, True])
def test_forked_policy_host_keeps_only_a_carried_default_session(carried: bool) -> None:
    sessions = PolicySessionHost(_bound_policy())
    agent = AgentClaude("", "")
    original = sessions.default(agent, "cli", env={})
    portable = sessions.portable([original] if carried else [])
    sessions.enter_forked_child(portable)

    with nullcontext() if carried else pytest.raises(SessionHostError):
        sessions.compact(original)
    current = sessions.default(agent, "cli", env={})
    assert (current == original) is carried
    sessions.snapshot(current)


def test_a_program_reaches_the_shell_and_no_agent(capsys: pytest.CaptureFixture[str]) -> None:
    source = textwrap.dedent("""\
        @test
        def check() -> unit =
          let out: text = exec "printf real"
          print out
          try
            let _ = ask("hi")
          catch BlockedEffectError as error =>
            print error.message
        """)
    driver = PipelineDriver(
        resolve_agent_spec=None, get_sandbox_context=unavailable_sandbox_context
    )
    suite = driver.discover_tests(prepare_inline_code(source, roots=agl_roots()))
    assert suite.diagnostics == (), suite.diagnostics
    [test] = suite.tests
    assert suite.linked is not None
    executable = suite.linked.executable
    policy = blocked_policy(_USE)
    host = HostSession(PolicySessionHost(policy), fallback_debug=lambda: False, policy=policy)
    interpreter = IrInterpreter(
        executable, host=host, get_sandbox_context=unavailable_sandbox_context
    )

    with host.serving(interpreter), host.owned():
        interpreter.run(entry=executable.tests[test.node_id].function_id, arguments=())

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "real"
    assert _USE in lines[1]
