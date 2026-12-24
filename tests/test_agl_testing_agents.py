"""Agent fakes and the in-memory sessions of a test: ``fake-agent`` and ``script-agent``."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

import pytest

from agnette.agent.spec import AgentSpec
from tests._agl_testing_helpers import (
    assert_outside_test_error,
    assert_passes,
    run_the_test,
    source_of_test,
)
from tests.agl.isolated_runner import run_callable

_AGENT_PROGRAMS = frozenset({"claude", "codex", "pi", "tool"})


@pytest.fixture(autouse=True)
def _no_agent_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    popen = subprocess.Popen

    def guarded(args: Sequence[str], *rest: Any, **options: Any) -> subprocess.Popen[Any]:
        if Path(args[0]).name in _AGENT_PROGRAMS:
            pytest.fail("an agent process was started in a test")
        return popen(args, *rest, **options)

    monkeypatch.setattr(subprocess, "Popen", guarded)


_IMPORT = "import std/test::*\n"


def _source(body: str, header: str = "") -> str:
    return source_of_test(body, header=_IMPORT + header)


def _passes(directory: Path, body: str, *, header: str = "") -> None:
    assert_passes(directory, _source(body, header))


_ECHO = 'let calls = fake-agent(fn(call) => "reply to %{call.prompt}")\n'


def test_an_ask_reaches_the_handler_with_its_call(tmp_path: Path) -> None:
    body = (
        _ECHO
        + """let free: text = ask("hi")
let other: text = AgentCodex("m", "high").ask("there")
assert-eq(free, "reply to hi")
assert-eq(other, "reply to there")
assert-eq(calls.size(), 2)
let first = calls.all()[0]
assert-eq(first.agent, std/config::agent)
assert-eq(first.prompt, "hi")
assert(first.session != "")
assert-eq(first.attempt, 0)
assert(not first.interactive)
let second = calls.all()[1]
assert-eq(second.agent, AgentCodex("m", "high"))
assert(second.session != first.session)
"""
    )

    _passes(tmp_path, body, header="import std/config\n")


@pytest.mark.parametrize(
    "agent",
    [
        'AgentCommand("tool {}")',
        'AgentClaude("sonnet", "high")',
        "AgentCodex()",
        'AgentPi("p", "m", "t")',
    ],
)
def test_the_agent_of_a_call_is_the_one_asked(agent: str, tmp_path: Path) -> None:
    body = (
        _ECHO
        + f"""let _ = {agent}.ask("hi")
assert-eq(calls.all()[0].agent, {agent})
"""
    )

    _passes(tmp_path, body)


def test_named_and_default_sessions_answer_under_their_own_ids(tmp_path: Path) -> None:
    body = (
        _ECHO
        + """let named = Session::open(AgentCodex(), name = "work")
let reply: text = named.ask("one")
let _ = named.ask("two")
let _ = Session::default().ask("three")
let _ = Session::default().ask("four")
assert-eq(reply, "reply to one")
let sessions = calls.all().map(.session)
assert-eq(sessions[0], sessions[1])
assert-eq(sessions[2], sessions[3])
assert(sessions[0] != sessions[2])
assert-eq(calls.all()[0].agent, AgentCodex())
"""
    )

    _passes(tmp_path, body)


def test_ask_request_sends_nothing(tmp_path: Path) -> None:
    body = (
        _ECHO
        + """let request = ask-request::[int]("count")
assert-eq(request.prompt, "count")
assert-eq(calls.size(), 0)
"""
    )

    _passes(tmp_path, body)


def test_a_typed_reply_is_decoded_and_the_prompt_carries_the_format(tmp_path: Path) -> None:
    body = """let calls = script-agent(["{\\"name\\": \\"a\\", \\"count\\": 2}"])
let item: Item = ask("describe")
assert-eq(item, Item("a", 2))
let prompt = calls.all()[0].prompt
assert(prompt.starts-with("describe\\n\\n") and prompt.contains("count"))
"""

    _passes(tmp_path, body, header="record Item\n  name: text\n  count: int\n")


@pytest.mark.parametrize(
    "asked",
    [
        'ask::[int]("count", parse-error-retries = 2)',
        'AgentClaude().ask::[int]("count", parse-error-retries = 2)',
        'Session::open(AgentClaude()).ask::[int]("count", parse-error-retries = 2)',
    ],
)
def test_an_invalid_reply_is_retried_with_a_rising_attempt(asked: str, tmp_path: Path) -> None:
    body = f"""let calls = script-agent(["many", "lots", "3"])
let n = {asked}
assert-eq(n, 3)
assert-eq(calls.all().map(.attempt), [0, 1, 2])
let prompts = calls.all().map(.prompt)
assert(prompts[0].starts-with("count"))
assert(not prompts[1].starts-with("count"))
assert-eq(calls.all()[0].session, calls.all()[2].session)
"""

    _passes(tmp_path, body)


def test_retries_used_up_raise_the_real_parse_error(tmp_path: Path) -> None:
    body = """let calls = script-agent(["many", "lots"])
let error = raised(fn() => ask::[int]("count", parse-error-retries = 1))
assert(error is AgentParseError)
assert-eq(calls.size(), 2)
"""

    _passes(tmp_path, body)


def test_a_unit_ask_reaches_the_handler(tmp_path: Path) -> None:
    body = _ECHO + 'ask::[unit]("go")\nassert-eq(calls.size(), 1)\n'

    _passes(tmp_path, body)


def test_every_interactive_form_reaches_the_handler_and_ignores_the_reply(
    tmp_path: Path,
) -> None:
    body = (
        _ECHO
        + """let session = Session::open(AgentCodex())
session.chat("one")
AgentPi().chat("two")
std/agent::chat("three", agent = AgentClaude())
std/agent::chat()
assert-eq(calls.all().map(.prompt), ["one", "two", "three", ""])
assert-eq(calls.all().map(.interactive), [true, true, true, true])
assert-eq(calls.all().map(.attempt), [0, 0, 0, 0])
assert-eq(calls.all().map(.session), [session-id, "", "", ""])
assert-eq(calls.all()[1].agent, AgentPi())
assert-eq(calls.all()[2].agent, AgentClaude())
"""
    ).replace("session-id", "calls.all()[0].session")

    _passes(tmp_path, body, header="import std/agent\n")


@pytest.mark.parametrize(
    "call",
    ['AgentClaude().chat("hi")', 'std/agent::chat("hi")', 'Session::default().chat("hi")'],
)
def test_an_agent_call_error_of_a_handler_propagates_from_a_chat(call: str, tmp_path: Path) -> None:
    body = f"""let calls = fake-agent(fn(call) =>
  raise AgentCallError(message = "down", agent = call.agent, cause = "x", metadata = null))
let error = raised(fn() => {call})
assert(error is AgentCallError)
assert-eq(error.message, "down")
"""

    _passes(tmp_path, body, header="import std/agent\n")


def test_an_agent_call_error_of_a_handler_is_not_retried(tmp_path: Path) -> None:
    body = """let calls = fake-agent(fn(call) =>
  raise AgentCallError(message = "down", agent = call.agent, cause = "x", metadata = null))
assert(raised(fn() => ask::[int]("a", parse-error-retries = 3)) is AgentCallError)
assert-eq(calls.size(), 1)
assert(raised(fn() => Session::default().ask("b")) is AgentCallError)
"""

    _passes(tmp_path, body)


def test_the_handler_in_force_at_the_call_answers_a_session(tmp_path: Path) -> None:
    body = """let session = Session::open(AgentCodex())
let early = raised(fn() => session.ask::[text]("a"))
assert(early is BlockedEffectError)
let first = script-agent(["1"])
let a: text = session.ask("a")
let second = script-agent(["2"])
let b: text = session.ask("b")
assert-eq([a, b], ["1", "2"])
assert-eq(first.size(), 1)
assert-eq(second.size(), 1)
"""

    error, refused = run_the_test(tmp_path, _source(body))

    assert (error, refused) == (None, ["agent"])


def test_a_script_fails_once_exhausted_at_the_users_call(tmp_path: Path) -> None:
    source = _source(
        """let calls = script-agent(["only"])
let _ = ask("a")
let _ = ask("b")
"""
    )

    error, _ = run_the_test(tmp_path, source)

    assert error is not None
    assert error.type_name == "AssertionError"
    assert "1" in str(error.fields["message"])
    assert error.line == source.splitlines().index('  let _ = ask("b")') + 1


def test_an_exception_of_a_handler_is_that_of_the_call(tmp_path: Path) -> None:
    body = """let calls = fake-agent(fn(_) => raise Abort(message = "no"))
assert(raised(fn() => ask("a")) is Abort)
assert-eq(calls.size(), 1)
"""

    _passes(tmp_path, body, header="import std/errors::Abort\n")


def test_within_a_handler_agents_are_blocked_and_the_shell_is_real(tmp_path: Path) -> None:
    header = """import std/agent
import std/http
import std/test-http::fake-http

def answer(call: AgentCall) -> text =
  let inner = raised(fn() => ask("inner"))
  let chatted = raised(fn() => std/agent::chat("inner"))
  assert(inner is BlockedEffectError and chatted is BlockedEffectError)
  assert(raised(fn() => http::get("https://example.invalid/")) is BlockedEffectError)
  let real: text = exec "printf real"
  "%{real} %{call.prompt}"
"""
    body = """let shell = fake-exec(fn(_) => ExecResult("faked", 0, "", false))
let requests = fake-http(fn(call) =>
  http::Response(200, http::headers({}), "faked", call.url, call.method, {}, 0))
let calls = fake-agent(answer)
let out: text = ask("outer")
assert-eq(out, "real outer")
assert-eq([calls.size(), shell.size(), requests.size()], [1, 0, 0])
"""

    error, refused = run_the_test(tmp_path, _source(body, header))

    assert (error, refused) == (None, ["agent", "agent", "http"])


def test_the_hosts_agent_configuration_plays_no_part(tmp_path: Path) -> None:
    def broken(spec: AgentSpec) -> NoReturn:
        raise ValueError("unresolvable agent configuration")

    body = (
        _ECHO
        + """let _ = ask("a")
let _ = AgentClaude().ask("b")
Session::open(AgentCodex()).chat("c")
std/agent::chat("d")
assert-eq(calls.size(), 4)
"""
    )

    error, refused = run_the_test(
        tmp_path,
        _source(body, "import std/agent\n"),
        resolve_agent_spec=broken,
        resolve_agent_sandbox=broken,
    )

    assert (error, refused) == (None, [])


def test_session_operations_succeed_in_memory(tmp_path: Path) -> None:
    body = (
        _ECHO
        + """let session = Session::open(AgentCodex())
session.compact("short")
session.reset()
session.set-name("other")
let stats = session.stats()
assert-eq([stats.input-tokens, stats.output-tokens], [0, 0])
assert-eq([stats.cost, stats.context-percent], [0.0, 0.0])
let forked = session.fork()
let _ = session.ask("a")
let _ = forked.ask("b")
assert(calls.all()[0].session != calls.all()[1].session)
session.close()
session.close()
let after: text = forked.ask("c")
assert-eq(after, "reply to c")
"""
    )

    _passes(tmp_path, body)


_OPERATIONS = [
    'let _ = closed.ask("a")',
    'closed.chat("a")',
    "closed.compact()",
    "closed.reset()",
    "let _ = closed.fork()",
    "let _ = closed.stats()",
    'closed.set-name("a")',
]


@pytest.mark.parametrize("fake", [False, True])
@pytest.mark.parametrize("opened", ["Session::open(AgentCodex())", "Session::default()"])
@pytest.mark.parametrize("operation", _OPERATIONS)
def test_using_a_closed_session_fails(
    operation: str, opened: str, fake: bool, tmp_path: Path
) -> None:
    faking = _ECHO if fake else ""
    body = f"""{faking}let closed = {opened}
closed.close()
{operation}
"""

    error, refused = run_the_test(tmp_path, _source(body))

    assert error is not None
    assert (error.type_name, refused) == ("SessionError", [])


def test_a_session_opened_by_the_parent_is_not_the_childs(tmp_path: Path) -> None:
    run_callable(_sessions_in_forks, tmp_path)


def _sessions_in_forks(workdir: Path) -> None:
    header = """import std/ps

def use(session: Session) -> text = session.ask("child")

def use-default() -> text = Session::default().ask("child default")

def refused(session: Session) -> bool = raised(fn() => session.ask::[text]("no")) is SessionError

def operation-refused(child: ps::Process[text]) -> text =
  try
    ps::wait(child)
  catch SessionError as e =>
    e.operation
"""
    body = (
        _ECHO
        + """let carried = Session::open(AgentCodex())
let left = Session::open(AgentClaude())
let default = Session::default()
let _ = default.ask("parent")
let child = ps::fork(fn() => use(carried), sessions = [carried])
assert-eq(ps::wait(child), "reply to child")
assert(ps::wait(ps::fork(fn() => refused(left))))
assert-eq(operation-refused(ps::fork(fn() => use(left))), "ask")
assert-eq(ps::wait(ps::fork(use-default, sessions = [default])), "reply to child default")
assert-eq(ps::wait(ps::fork(use-default)), "reply to child default")
let ids = calls.all().map(.session)
assert-eq(calls.size(), 4)
assert-eq(ids[2], ids[0])
assert(ids[3] != ids[0])
let _ = carried.ask("parent again")
let _ = left.ask("parent again")
let closed = Session::open(AgentCodex())
closed.close()
assert(raised(fn() => ps::fork(use-default, sessions = [closed])) is SessionError)
"""
    )
    _passes(workdir, body, header=header)


def test_a_refusal_names_the_functions_that_fake_and_allow(tmp_path: Path) -> None:
    body = """let message = raised(fn() => ask("a")).message
assert(message.contains("fake-agent") and message.contains("allow-real-agents"))
"""

    error, refused = run_the_test(tmp_path, _source(body))

    assert (error, refused) == (None, ["agent"])


def _calls_from_children(workdir: Path) -> None:
    header = """import std/ps

def prompt(name: text) -> text = ask(name)

def asked(name: text) -> ps::Process[text] = ps::fork(fn() => prompt(name))
"""
    body = (
        _ECHO
        + """let replies = ps::wait-all(["a", "b", "c"].map(asked))
assert-eq(replies, ["reply to a", "reply to b", "reply to c"])
assert-eq(calls.size(), 3)
assert(["a", "b", "c"].all(fn(name) => calls.all().map(.prompt).contains(name)))
"""
    )
    _passes(workdir, body, header=header)


def test_calls_from_several_children_are_recorded(tmp_path: Path) -> None:
    run_callable(_calls_from_children, tmp_path)


def _script_shared_by_forks(workdir: Path) -> None:
    header = """import std/ps

def prompt(name: text) -> text = ask(name)

def asked(name: text) -> ps::Process[text] = ps::fork(fn() => prompt(name))
"""
    body = """let calls = script-agent(["1", "2", "3"])
let replies = ps::wait-all(["a", "b", "c"].map(asked))
assert(["1", "2", "3"].all(fn(reply) => replies.contains(reply)))
assert-eq(calls.size(), 3)
try
  let _ = ps::wait(asked("d"))
  assert(false, "no error")
catch AssertionError as error =>
  assert(error.message.contains("3"))
assert-eq(calls.size(), 4)
"""
    _passes(workdir, body, header=header)


def test_a_script_is_shared_by_forked_processes(tmp_path: Path) -> None:
    run_callable(_script_shared_by_forks, tmp_path)


def _blocked_in_a_fork(workdir: Path) -> list[object]:
    header = """import std/ps

def prompt() -> text = ask("hi")
"""
    body = """let _ = ps::wait(ps::fork(prompt))
"""
    error, refused = run_the_test(workdir, _source(body, header))
    assert error is not None
    return [refused]


def test_an_unfaked_agent_call_is_blocked_in_a_forked_process(tmp_path: Path) -> None:
    assert run_callable(_blocked_in_a_fork, tmp_path).value == [["agent"]]


_PLAIN = 'AgentCommand("tool")'
_CONTINUING = r'AgentCommand("tool \%{SESSION_ID}")'


def test_a_command_without_a_session_id_is_sent_the_whole_prompt_again(tmp_path: Path) -> None:
    body = f"""let calls = script-agent(["many", "3"])
let n = {_PLAIN}.ask::[int]("count", parse-error-retries = 1)
assert-eq(n, 3)
assert(calls.all()[1].prompt.starts-with("count"))
"""

    _passes(tmp_path, body)


def test_a_command_with_a_session_id_continues_its_conversation(tmp_path: Path) -> None:
    body = f"""let calls = script-agent(["many", "3", "many", "3", "many", "3"])
let _ = {_CONTINUING}.ask::[int]("count", parse-error-retries = 1)
let _ = Session::open({_CONTINUING}).ask::[int]("count", parse-error-retries = 1)
std/config::agent := {_CONTINUING}
let _ = Session::default().ask::[int]("count", parse-error-retries = 1)
assert-eq(calls.all().map(fn(call) => call.prompt.starts-with("count")),
  [true, false, true, false, true, false])
"""

    _passes(tmp_path, body, header="import std/config\n")


@pytest.mark.parametrize(
    "opening",
    [
        f"Session::open({_PLAIN})",
        "Session::default()",
        'ask::[text]("hi")',
        f'Session::open({_CONTINUING}, name = "work")',
        'Session::open(AgentCommand("\'"))',
    ],
    ids=["open", "default", "free_ask", "named", "unparsable"],
)
def test_a_command_session_is_refused_as_by_the_real_host(opening: str, tmp_path: Path) -> None:
    header = f"""import std/config
def open-it() -> unit =
  let _ = {opening}
  ()
"""
    body = f"""std/config::agent := {_PLAIN}
for _ in [1, 2] do
  try
    open-it()
    assert(false, "opened")
  catch SessionError as error =>
    assert-eq(error.operation, "open")
"""

    _passes(tmp_path, body, header=header)


def test_an_unparsable_command_fails_an_ask_as_an_invalid_agent(tmp_path: Path) -> None:
    body = """let calls = script-agent([])
try
  let _ = AgentCommand("'").ask("hi")
  assert(false, "asked")
catch AgentCallError as error =>
  assert-eq(error.cause, "invalid_agent")
assert-eq(calls.size(), 0)
"""

    _passes(tmp_path, body)


@pytest.mark.parametrize(
    "call",
    ['fake-agent(fn(_) => "")', "script-agent([])", "allow-real-agents()"],
    ids=["fake", "script", "allow"],
)
def test_outside_a_test_the_agent_controls_raise(call: str, tmp_path: Path) -> None:
    assert_outside_test_error(tmp_path, _IMPORT, call)
