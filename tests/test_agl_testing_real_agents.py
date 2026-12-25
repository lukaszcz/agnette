"""``allow-real-agents``: a test's sessions on real hosts, here over fake agent CLIs."""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path
from typing import NoReturn

import pytest

from agnette.agent.session.service import create_agl_session_host
from agnette.agent.spec import AgentPi, SessionTransport
from agnette.agl import PipelineDriver
from agnette.agl.ir.ids import Location, SourceId
from agnette.agl.runtime import test_context, test_sessions
from agnette.agl.runtime.effect_policy import EffectKind
from agnette.agl.runtime.process_records import Ended
from agnette.agl.runtime.processes import ProcessHost
from agnette.agl.runtime.sessions import performing_effect
from agnette.agl.runtime.test_sessions import RealAgents
from agnette.agm.cli_support.real_agents import host_real_agents
from agnette.config.context import ConfigContext
from agnette.core.record_log import read_records
from agnette.sandbox.prepare import SandboxContext
from tests._agent_cli_helpers import CaptureOutcome, CaptureTransport
from tests._agl_helpers import agl_roots
from tests._agl_testing_helpers import fake_claude, run_the_test, source_of_test
from tests._rpc_helpers import RpcStub, assert_exited
from tests.agl.isolated_runner import run_callable

pytestmark = pytest.mark.usefixtures("work_dir")

_HEADER = "import std/test::*\nimport std/agent\nimport std/config\n"
# The declared default agent is Pi over RPC; the captured CLI runs Claude.
_USE_CLAUDE = "std/config::agent := AgentClaude()\n"
# Without it, a real agent call asks for the sandbox of the hermetic ``std/config::sandbox``.
_UNSANDBOXED = "".join(f'[agent.{cli}]\nsandbox = "Disabled"\n' for cli in ("claude", "pi"))


def _real_agents(directory: Path, config: str = _UNSANDBOXED) -> RealAgents:
    """The host services ``agm test`` supplies, configured by *config* in a home of its own."""
    home = directory / "home"
    (home / ".agm").mkdir(parents=True, exist_ok=True)
    (home / ".agm" / "config.toml").write_text(config)
    return host_real_agents(ConfigContext(home=home, proj_dir=None, cwd=directory))


def _prompts(log: Path) -> list[str]:
    return [line.split()[-1] for line in log.read_text().splitlines()]


def _cli(monkeypatch: pytest.MonkeyPatch, *replies: str) -> CaptureTransport:
    transport = CaptureTransport([CaptureOutcome(reply) for reply in replies])
    transport.install(monkeypatch)
    return transport


def _run(
    directory: Path, body: str, *, header: str = _HEADER, config: str = _UNSANDBOXED
) -> tuple[object, list[str]]:
    """Run the test of *body* with real agents; return its exception and refusals."""
    return run_the_test(
        directory,
        source_of_test(body, header=header),
        real_agents=_real_agents(directory, config),
    )


def _passes(
    directory: Path, body: str, *, header: str = _HEADER, config: str = _UNSANDBOXED
) -> None:
    assert _run(directory, body, header=header, config=config) == (None, [])


def test_asks_and_sessions_reach_the_agent_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli(monkeypatch, "one", "two", "three", "four")

    _passes(
        tmp_path,
        _USE_CLAUDE
        + """allow-real-agents()
let free: text = ask("a")
let method: text = AgentClaude().ask("b")
let session = Session::open(AgentClaude())
let named: text = session.ask("c")
let again: text = session.ask("d")
assert-eq([free, method, named, again], ["one", "two", "three", "four"])
""",
    )

    assert len(cli.calls) == 4


def test_a_real_reply_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = _cli(monkeypatch, "many", "3")

    _passes(
        tmp_path,
        """allow-real-agents()
assert-eq(AgentCommand("tool").ask::[int]("count", sandbox = Disabled, parse-error-retries = 1), 3)
""",
    )

    assert len(cli.calls) == 2


def test_chats_reach_the_agent_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = fake_claude(tmp_path, monkeypatch)

    _passes(
        tmp_path,
        """allow-real-agents()
std/agent::chat("first", agent = AgentClaude())
AgentClaude().chat("second")
Session::open(AgentClaude()).chat("third")
""",
    )

    assert _prompts(log) == ["first", "second", "third"]


def test_a_failing_chat_is_an_agent_call_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))

    _passes(
        tmp_path,
        """allow-real-agents()
assert(raised(fn() => std/agent::chat("a", agent = AgentClaude())) is AgentCallError)
""",
    )


def test_a_session_opened_real_stays_real_after_a_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli(monkeypatch, "one", "two", '{"type": "result", "structured_output": {"result": 3}}')

    _passes(
        tmp_path,
        _USE_CLAUDE
        + """allow-real-agents()
let session = Session::open(AgentClaude())
let default = Session::default()
let calls = fake-agent(fn(_) => "faked")
let real: text = session.ask("a")
let used: text = default.ask("b")
assert-eq([real, used], ["one", "two"])
assert-eq(session.ask::[int]("c"), 3)
let free: text = AgentClaude().ask("d")
let fresh: text = Session::open(AgentClaude()).ask("e")
assert-eq([free, fresh], ["faked", "faked"])
assert-eq(calls.size(), 2)
""",
    )

    # The real session keeps the agent's native output schema.
    assert "--json-schema" in cli.calls[2][0]


def test_a_session_opened_fake_uses_the_newest_fake(tmp_path: Path) -> None:
    _passes(
        tmp_path,
        """allow-real-agents()
let first = script-agent(["1"])
let session = Session::open(AgentClaude())
let a: text = session.ask("a")
let second = script-agent(["2"])
let b: text = session.ask("b")
assert-eq([a, b], ["1", "2"])
""",
    )


@pytest.mark.parametrize("use", ['session.ask::[text]("x")', 'session.chat("x")'])
@pytest.mark.parametrize("opened", ["Session::open(AgentClaude())", "Session::default()"])
@pytest.mark.parametrize("faked", [False, True])
def test_a_session_opened_fake_is_blocked_after_allowing_real_agents(
    use: str, opened: str, faked: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli(monkeypatch)
    before = 'let _ = fake-agent(fn(_) => "faked")\n' if faked else ""

    outcome = _run(
        tmp_path,
        f"""{before}let session = {opened}
allow-real-agents()
assert(raised(fn() => {use}) is BlockedEffectError)
""",
    )

    assert outcome == (None, ["agent"])
    assert cli.calls == []


_KEEPING = [("session.reset()", "session"), ("let forked = session.fork()", "forked")]


@pytest.mark.parametrize(("operation", "used"), _KEEPING, ids=["reset", "fork"])
def test_a_reset_or_forked_fake_session_stays_fake(
    operation: str, used: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli(monkeypatch)

    outcome = _run(
        tmp_path,
        f"""let session = Session::open(AgentClaude())
allow-real-agents()
{operation}
assert(raised(fn() => {used}.ask::[text]("x")) is BlockedEffectError)
""",
    )

    assert outcome == (None, ["agent"])
    assert cli.calls == []


def test_a_reset_real_session_stays_real(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = _cli(monkeypatch, "one", "two")

    _passes(
        tmp_path,
        """allow-real-agents()
let session = Session::open(AgentClaude())
let _: text = session.ask("a")
let calls = fake-agent(fn(_) => "faked")
session.reset()
let _: text = session.ask("b")
assert-eq(calls.size(), 0)
""",
    )

    assert len(cli.calls) == 2


def test_the_default_session_is_opened_at_its_first_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli(monkeypatch, "one")

    _passes(
        tmp_path,
        _USE_CLAUDE
        + """let _ = fake-agent(fn(_) => "faked")
let _ = ask-request("nothing is opened")
allow-real-agents()
let first: text = ask("a")
assert-eq(first, "one")
""",
    )

    assert len(cli.calls) == 1


def test_the_last_of_fake_and_allow_decides_calls_outside_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli(monkeypatch, "one", "two")
    log = fake_claude(tmp_path, monkeypatch)

    _passes(
        tmp_path,
        """let calls = script-agent([])
allow-real-agents()
let real: text = AgentClaude().ask("a")
let again = script-agent(["faked", "ignored"])
let faked: text = AgentClaude().ask("b")
std/agent::chat("c", agent = AgentClaude())
allow-real-agents()
let back: text = AgentClaude().ask("d")
std/agent::chat("e", agent = AgentClaude())
assert-eq([real, faked, back], ["one", "faked", "two"])
assert-eq(calls.size(), 0)
assert-eq(again.all().map(.prompt), ["b", "c"])
""",
    )

    assert len(cli.calls) == 2
    assert _prompts(log) == ["e"]


def test_allowing_within_a_handler_takes_effect_when_it_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli(monkeypatch, "one", "two")
    header = """def answer(session: Session, call: AgentCall) -> text =
  allow-real-agents()
  assert(raised(fn() => AgentClaude().ask::[text]("inner")) is BlockedEffectError)
  assert(raised(fn() => session.ask::[text]("inner")) is BlockedEffectError)
  assert(raised(fn() => session.chat("inner")) is BlockedEffectError)
  assert(raised(fn() => session.compact()) is BlockedEffectError)
  "faked"
"""

    outcome = _run(
        tmp_path,
        """allow-real-agents()
let session = Session::open(AgentClaude())
let _ = fake-agent(answer(session, ?))
let faked: text = AgentClaude().ask("a")
let after: text = AgentClaude().ask("b")
let kept: text = session.ask("c")
assert-eq([faked, after, kept], ["faked", "one", "two"])
""",
        header=_HEADER + header,
    )

    assert outcome == (None, ["agent"] * 4)
    assert len(cli.calls) == 2


def test_within_a_handler_real_sessions_are_refused_where_they_are_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = fake_claude(tmp_path, monkeypatch)
    header = """import std/ps

def answer(session: Session, call: AgentCall) -> text =
  assert(raised(fn() => std/agent::chat("chat", agent = AgentClaude())) is BlockedEffectError)
  session.compact()
  "unreached"
"""

    error, refused = _run(
        tmp_path,
        """allow-real-agents()
let session = Session::open(AgentClaude())
let _ = fake-agent(answer(session, ?))
assert(raised(fn() => AgentClaude().ask::[text]("a")) is BlockedEffectError)
""",
        header=_HEADER + header,
    )

    assert (error, refused) == (None, ["agent", "agent"])
    lines = (tmp_path / "entry.agl").read_text().splitlines()
    records = [json.loads(record) for record in read_records(tmp_path / "blocked")]
    assert "session.compact()" in lines[records[1]["location"]["line"] - 1]
    assert not log.exists()


@pytest.mark.parametrize("use", ["session.reset()", 'session.set-name("n")', "session.stats()"])
def test_within_a_handler_no_operation_reaches_a_real_session(
    use: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    header = f"""def answer(session: Session, call: AgentCall) -> text =
  assert(raised(fn() => {use}) is BlockedEffectError)
  session.close()
  "faked"
"""

    outcome = _run(
        tmp_path,
        """allow-real-agents()
let session = Session::open(AgentPi("p", "m", "t"))
let _ = session.ask("a")
let _ = fake-agent(answer(session, ?))
assert-eq(AgentClaude().ask::[text]("b"), "faked")
""",
        header=_HEADER + header,
    )

    assert outcome == (None, ["agent"])
    [pid] = stub.pids()
    assert_exited(pid)


@pytest.mark.parametrize(
    "fork",
    ["session.fork()", "ps::fork(fn() => (), sessions = [session])"],
    ids=["fork", "process"],
)
def test_within_a_handler_a_real_session_is_not_forked(fork: str, tmp_path: Path) -> None:
    # Forking a process takes a single-threaded one.
    run_callable(_fork_within_a_handler, tmp_path, {"fork": fork})


def _fork_within_a_handler(workdir: Path, fork: str) -> None:
    header = f"""import std/ps

def answer(session: Session, call: AgentCall) -> text =
  assert(raised(fn() => {fork}) is BlockedEffectError)
  "faked"
"""
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(workdir)
        log = fake_claude(workdir, patch)
        cli = _cli(patch, "one")

        outcome = _run(
            workdir,
            """allow-real-agents()
let session = Session::open(AgentClaude())
let _: text = session.ask("a")
let _ = fake-agent(answer(session, ?))
assert-eq(AgentClaude().ask::[text]("b"), "faked")
""",
            header=_HEADER + header,
        )

        assert outcome == (None, ["agent"])
        assert len(cli.calls) == 1
        assert not log.exists()


def test_a_real_session_still_forks_after_a_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli(monkeypatch, "one", '{"session_id": "child"}', "two")

    _passes(
        tmp_path,
        """allow-real-agents()
let session = Session::open(AgentClaude())
let _: text = session.ask("a")
let _ = fake-agent(fn(_) => "faked")
let forked = session.fork()
assert-eq(forked.ask::[text]("b"), "two")
""",
    )

    assert len(cli.calls) == 3


def test_the_hosts_agent_configuration_applies_only_to_real_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli(monkeypatch, "one", "two")

    _passes(
        tmp_path,
        """let calls = fake-agent(fn(_) => "faked")
let _ = AgentClaude().ask("a")
assert-eq(calls.all()[0].agent, AgentClaude())
assert-eq(std/agent::default-sandbox(AgentClaude()), std/config::sandbox)
allow-real-agents()
assert-eq(std/agent::default-sandbox(AgentClaude()), Disabled)
let _ = AgentClaude().ask("b")
let session = Session::open(AgentClaude())
assert-eq(session.sandbox, Disabled)
let _ = session.ask("c")
""",
        config='[agent.claude]\nmodel = "configured"\nsandbox = "Disabled"\n',
    )

    assert len(cli.calls) == 2
    assert all("configured" in argv for argv, _ in cli.calls)


@pytest.mark.parametrize(
    ("setting", "milliseconds"),
    [("", "0"), ('background-wait = "30m"\n', "1800000")],
    ids=["unlimited", "configured"],
)
def test_real_claude_agents_get_the_configured_background_wait(
    setting: str, milliseconds: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    variable = "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"
    monkeypatch.delenv(variable, raising=False)
    cli = _cli(monkeypatch, "one", "two")

    _passes(
        tmp_path,
        """allow-real-agents()
let _ = AgentClaude().ask("a")
let _ = Session::open(AgentClaude()).ask("b")
""",
        config=f'[agent.claude]\nsandbox = "Disabled"\n{setting}',
    )

    assert [env and env[variable] for env in cli.envs] == [milliseconds] * 2


def test_a_program_setting_outranks_the_configured_sandbox(tmp_path: Path) -> None:
    _passes(
        tmp_path,
        """allow-real-agents()
std/config::sandbox := Native
assert-eq(std/agent::default-sandbox(AgentClaude()), Native)
""",
    )


def _sandbox_context(directory: Path, marker: str) -> SandboxContext:
    """A context whose every preparation fails, naming *marker*."""
    return SandboxContext(home=directory, proj_dir=None, cwd=directory, run_config=marker)


def test_allowing_real_agents_leaves_the_sandbox_of_shell_commands(tmp_path: Path) -> None:
    real = _real_agents(tmp_path)

    def of_the_host() -> SandboxContext:
        return _sandbox_context(tmp_path, "of-the-host")

    agents = RealAgents(
        session_host=lambda: create_agl_session_host(
            idle_timeout=None, get_sandbox_context=of_the_host
        ),
        sandbox_context=of_the_host,
        agent_spec_resolver=real.agent_spec_resolver,
        agent_sandbox_resolver=real.agent_sandbox_resolver,
    )
    header = """import std/sandbox::Sandbox

def refusal() -> text = raised(fn() => exec("true", sandbox = Some(Sandbox()))).message
"""
    body = """assert(refusal().contains("of-the-test"))
allow-real-agents()
assert(refusal().contains("of-the-test"))
let asked = raised(fn() => AgentClaude().ask::[text]("a", sandbox = Sandbox()))
assert(asked is AgentCallError and asked.message.contains("of-the-host"))
let chatted = raised(fn() => std/agent::chat("a", agent = AgentClaude(), sandbox = Sandbox()))
assert(chatted is AgentCallError and chatted.message.contains("of-the-host"))
"""

    outcome = run_the_test(
        tmp_path,
        source_of_test(body, header=_HEADER + header),
        get_sandbox_context=lambda: _sandbox_context(tmp_path, "of-the-test"),
        real_agents=agents,
    )

    assert outcome == (None, [])


def _unwanted(*_args: object) -> NoReturn:
    pytest.fail("a test that allows no real agents asked for the host's agent services")


@pytest.mark.parametrize(
    "config",
    ['[agent.claude]\nsandbox = "Nonsense"\n', "[agent.claude\n"],
    ids=["bad-value", "malformed"],
)
@pytest.mark.parametrize(
    "use",
    [
        'AgentClaude().ask::[text]("a")',
        'std/agent::chat("a", agent = AgentClaude())',
        "Session::open(AgentClaude())",
    ],
    ids=["ask", "chat", "open"],
)
def test_a_host_configuration_error_ends_the_test(
    use: str,
    config: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = _cli(monkeypatch)

    with pytest.raises(SystemExit) as exit_info:
        _run(tmp_path, f"allow-real-agents()\nlet _ = raised(fn() => {use})\n", config=config)

    assert exit_info.value.code == 1
    assert "config.toml" in capsys.readouterr().err
    assert cli.calls == []


def test_without_allowing_nothing_of_the_host_is_asked_for(tmp_path: Path) -> None:
    agents = RealAgents(
        session_host=_unwanted,
        sandbox_context=_unwanted,
        agent_spec_resolver=_unwanted,
        agent_sandbox_resolver=_unwanted,
    )
    body = """let calls = fake-agent(fn(_) => "faked")
let _ = ask("a")
let _ = AgentClaude().ask("b")
let session = Session::open(AgentClaude())
session.chat("c")
let _ = session.fork()
std/agent::chat("d")
let _ = std/agent::default-sandbox(AgentClaude())
let _: text = exec "true"
"""

    outcome = run_the_test(tmp_path, source_of_test(body, header=_HEADER), real_agents=agents)

    assert outcome == (None, [])


def test_a_host_without_real_agents_keeps_sessions_fake(tmp_path: Path) -> None:
    body = """allow-real-agents()
assert(raised(fn() => ask("a")) is BlockedEffectError)
assert(raised(fn() => std/agent::chat("b")) is BlockedEffectError)
"""

    outcome = run_the_test(tmp_path, source_of_test(body, header=_HEADER))

    assert outcome == (None, ["agent", "agent"])


def test_real_sessions_answer_their_lifecycle_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)

    _passes(
        tmp_path,
        """allow-real-agents()
let session = Session::open(AgentPi("p", "m", "t"))
let _ = session.ask("a")
session.compact("short")
session.set-name("other")
assert-eq(session.stats().input-tokens, 11)
let forked = session.fork()
let _ = forked.ask("b")
session.reset()
forked.close()
assert(raised(fn() => forked.ask("c")) is SessionError)
""",
    )

    for pid in stub.pids(2):
        assert_exited(pid)


def test_resetting_all_sessions_starts_the_default_anew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    tests = test_context.TestContext(tmp_path / "blocked")
    sessions = test_sessions.TestSessionHost(tests, _real_agents(tmp_path), {})
    agent = AgentPi("p", "m", "t")

    def default() -> str:
        return sessions.default(agent, SessionTransport.RPC, env=dict(os.environ))

    fake = default()
    tests.allow(EffectKind.AGENT)
    assert default() == fake
    sessions.reset_all()
    real = default()
    with performing_effect(Location(SourceId(0), 0, 0, 1, 0)):
        assert sessions.ask(real, "a") == "answer"
    sessions.reset_all()

    [pid] = stub.pids()
    assert_exited(pid)
    anew = default()
    assert anew not in (fake, real)
    with performing_effect(Location(SourceId(0), 0, 0, 1, 0)):
        assert sessions.ask(anew, "b") == "answer"
    sessions.close_all()

    for pid in stub.pids(2):
        assert_exited(pid)


def test_sessions_and_the_default_are_carried_into_a_child(tmp_path: Path) -> None:
    run_callable(_carried_into_a_child, tmp_path)


def _carried_into_a_child(workdir: Path) -> None:
    header = """import std/ps

def pi() -> Agent = AgentPi("p", "m", "t")

def both(real: Session, fake: Session) -> text =
  let a: text = real.ask("child")
  let b: text = fake.ask("child")
  let c: text = Session::default().ask("child default")
  "%{a} %{b} %{c}"

def refused(session: Session) -> bool = raised(fn() => session.ask::[text]("no")) is SessionError

def use-default() -> text = Session::default().ask("fresh default")

def allow-and-ask() -> text =
  allow-real-agents()
  Session::open(pi()).ask("opened by the child")
"""
    body = """let _ = fake-agent(fn(call) => "faked %{call.prompt}")
let fake = Session::open(AgentClaude())
assert-eq(ps::wait(ps::fork(allow-and-ask)), "answer")
allow-real-agents()
std/config::agent := pi()
let real = Session::open(pi())
let default = Session::default()
let _ = default.ask("parent")
let _ = fake-agent(fn(call) => "faked %{call.prompt}")
let child = ps::fork(fn() => both(real, fake), sessions = [real, fake, default])
assert-eq(ps::wait(child), "answer faked child answer")
assert(ps::wait(ps::fork(fn() => refused(real))))
assert-eq(ps::wait(ps::fork(use-default)), "faked fresh default")
let after: text = real.ask("parent again")
assert-eq(after, "answer")
"""
    with pytest.MonkeyPatch.context() as patch:
        stub = RpcStub(workdir, patch)
        _passes(workdir, body, header=_HEADER + header)
        # The child's own, the parent's two, and the child's copies of those two.
        for pid in stub.pids(5):
            assert_exited(pid)


@pytest.mark.parametrize("agent", ["pi", "claude"])
def test_no_agent_process_outlives_a_terminated_test(agent: str, tmp_path: Path) -> None:
    run_callable(_terminate_an_asking_test, tmp_path, {"agent": agent})


def _terminate_an_asking_test(workdir: Path, agent: str) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(workdir)
        # Its ``pi`` never settles a prompt; the ``claude`` beside it never replies.
        stub = RpcStub(workdir, patch, {"prompt": [{"gate": "prompt"}]})
        started = stub.root / "waiting-prompt"
        claude = stub.root / "claude"
        claude.write_text(
            f"#!/bin/sh\necho $$ > {started}.tmp\nmv {started}.tmp {started}\nexec sleep 1000\n"
        )
        claude.chmod(0o755)
        asked = 'AgentPi("p", "m", "t")' if agent == "pi" else "AgentClaude()"
        source = source_of_test(f'allow-real-agents()\nlet _ = {asked}.ask("a")\n', header=_HEADER)
        entry = workdir / "entry.agl"
        entry.write_text(source)
        driver = PipelineDriver(
            resolve_agent_spec=None,
            get_sandbox_context=None,
            real_agents=_real_agents(workdir),
        )
        prepared = PipelineDriver.prepare_program(
            source, entry_path=entry, roots=agl_roots(workdir)
        )
        suite = driver.discover_tests(prepared)
        [test] = suite.tests

        def run() -> bytes:
            driver.run_test(
                suite,
                test,
                context=test_context.TestContext(workdir / "blocked"),
                process_environment=dict(os.environ),
            )
            return b""

        host = ProcessHost()
        info = host.fork(run, ())
        stub.wait_for_file(started.name)
        pid = stub.pids()[0] if agent == "pi" else int(started.read_text())
        host.terminate(info.id)

        assert_exited(pid)
        assert host.outcome(info.id) == Ended(exit_code=None, signal=signal.SIGTERM)
