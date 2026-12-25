"""``agm exec``, ``agm repl`` and registered commands apply the configured agent defaults."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from typer.main import get_command

import agnette.agm.cli as cli
from agnette.packages.layout import MODULE_TREE_DIRNAME
from tests._agl_helpers import write_file_program
from tests._package_helpers import install_directory
from tests._rpc_helpers import RpcStub
from tests.conftest import FakeAgentTransport

_AGM_COMMAND = get_command(cli.app)

_OPUS_HIGH = '[agent.claude]\neffort = "low"\n[agent.claude.opus]\neffort = "high"\n'

_BACKGROUND_WAIT = "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run every command from *tmp_path* with a HOME of its own and no project."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AGM_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    return home


def _write_config(root: Path, body: str) -> None:
    (root / ".agm").mkdir(parents=True, exist_ok=True)
    (root / ".agm" / "config.toml").write_text(body)


def _invoke(argv: list[str], *, input: str | None = None) -> Result:
    return CliRunner().invoke(
        _AGM_COMMAND, argv, input=input, prog_name="agm", catch_exceptions=False
    )


def _exec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    *,
    home_config: str | None = None,
    project_config: str | None = None,
    flags: tuple[str, ...] = (),
) -> Result:
    home = tmp_path / "home"
    if home_config is not None:
        _write_config(home, home_config)
    if project_config is not None:
        proj_dir = tmp_path / "proj"
        (proj_dir / "config").mkdir(parents=True)
        (proj_dir / "config" / "config.toml").write_text(project_config)
        monkeypatch.setenv("PROJ_DIR", str(proj_dir))
    program = tmp_path / "program.agl"
    write_file_program(program, source)
    return _invoke(["exec", "--no-trace", *flags, str(program)])


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[index + 1] for index, arg in enumerate(argv) if arg == flag]


_AGENT_ASK = (
    'let answer: text = AgentClaude("opus", "").ask("hi", sandbox = AgentSandbox::Disabled)\n'
    "print answer\n"
)
_SESSION_ASK = (
    'let session = Session::open(AgentClaude("opus", ""), sandbox = AgentSandbox::Disabled)\n'
    'let answer: text = session.ask("hi")\n'
    "print answer\n"
)
_FREE_ASK = (
    "import std/config\n"
    'std/config::agent := AgentClaude("opus", "")\n'
    "std/config::sandbox := AgentSandbox::Disabled\n"
    'let answer: text = ask("hi")\n'
    "print answer\n"
)


@pytest.mark.parametrize(
    "source", [_AGENT_ASK, _SESSION_ASK, _FREE_ASK], ids=["agent-ask", "session", "free-ask"]
)
@pytest.mark.parametrize("layer", ["home", "project"])
def test_exec_applies_the_configured_effort_to_an_agent_without_thinking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_transport: FakeAgentTransport,
    source: str,
    layer: str,
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))
    config = {f"{layer}_config": _OPUS_HIGH}

    result = _exec(tmp_path, monkeypatch, source, **config)

    assert result.exit_code == 0, result.output
    assert result.output == "done\n"
    [(_prompt, argv)] = fake_agent_transport.calls
    assert argv[0] == "claude"
    assert _flag_values(argv, "--effort") == ["high"]


@pytest.mark.parametrize(
    "source", [_AGENT_ASK, _SESSION_ASK, _FREE_ASK], ids=["agent-ask", "session", "free-ask"]
)
@pytest.mark.parametrize(
    ("config", "milliseconds"),
    [("", "0"), ('[agent.claude.opus]\nbackground-wait = "30m"\n', "1800000")],
    ids=["unlimited", "configured"],
)
def test_exec_applies_the_background_wait_to_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_transport: FakeAgentTransport,
    source: str,
    config: str,
    milliseconds: str,
) -> None:
    monkeypatch.delenv(_BACKGROUND_WAIT, raising=False)
    fake_agent_transport.queue(fake_agent_transport.success("done"))

    result = _exec(tmp_path, monkeypatch, source, home_config=config)

    assert result.exit_code == 0, result.output
    [env] = fake_agent_transport.envs
    assert env[_BACKGROUND_WAIT] == milliseconds


def test_exec_applies_the_configured_effort_to_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(fake_agent_transport.codex_success("done"))
    source = _AGENT_ASK.replace('AgentClaude("opus", "")', 'AgentCodex("gpt-5.1-codex", "")')

    result = _exec(
        tmp_path,
        monkeypatch,
        source,
        home_config='[agent.codex."gpt-5.1-codex"]\neffort = "xhigh"\n',
    )

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert argv[:2] == ["codex", "exec"]
    assert _flag_values(argv, "-c") == ["model_reasoning_effort=xhigh"]


def test_exec_applies_the_configured_effort_to_a_pi_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))
    source = (
        'let session = Session::open(AgentPi("anthropic", "sonnet", ""), '
        "transport = Some(SessionTransport::Cli), sandbox = AgentSandbox::Disabled)\n"
        'let answer: text = session.ask("hi")\n'
        "print answer\n"
    )

    result = _exec(
        tmp_path,
        monkeypatch,
        source,
        home_config='[agent.pi]\neffort = "low"\n[agent.pi.anthropic]\neffort = "medium"\n',
    )

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert argv[0] == "pi"
    assert _flag_values(argv, "--thinking") == ["medium"]


def test_every_retry_attempt_carries_the_configured_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(
        fake_agent_transport.success(
            '{"type":"result","structured_output":{"result":"not a number"}}'
        ),
        fake_agent_transport.success('{"type":"result","structured_output":{"result":7}}'),
    )
    source = (
        'let answer: int = AgentClaude("opus", "").ask("hi", '
        "parse-error-retries = 2, sandbox = AgentSandbox::Disabled)\n"
        "print answer\n"
    )

    result = _exec(tmp_path, monkeypatch, source, home_config=_OPUS_HIGH)

    assert result.exit_code == 0, result.output
    assert result.output == "7\n"
    assert len(fake_agent_transport.calls) == 2
    for _prompt, argv in fake_agent_transport.calls:
        assert _flag_values(argv, "--effort") == ["high"]


_BUILTIN_DEFAULT_ASK = (
    "import std/config\n"
    "std/config::sandbox := AgentSandbox::Disabled\n"
    'let answer: text = ask("hi")\n'
    "print answer\n"
)


_OPUS_DEFAULT = '[agent.claude]\nmodel = "opus"\n[agent.claude.opus]\neffort = "high"\n'


_SONNET_DEFAULT = (
    '[agent.pi]\nprovider = "anthropic"\n[agent.pi.anthropic]\nmodel = "sonnet"\n'
    '[agent.pi.anthropic.sonnet]\neffort = "high"\n'
)


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            _SONNET_DEFAULT,
            ["--provider", "anthropic", "--model", "sonnet", "--thinking", "high"],
        ),
        ('[agent.pi]\neffort = "low"\n', ["--thinking", "low"]),
        (None, []),
    ],
    ids=["provider-model-and-effort", "effort-only", "unconfigured"],
)
def test_a_plain_ask_on_the_builtin_agent_takes_the_configured_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str | None, expected: list[str]
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)

    result = _exec(tmp_path, monkeypatch, _BUILTIN_DEFAULT_ASK, home_config=config)

    assert result.exit_code == 0, result.output
    [start] = stub.records("starts.jsonl")
    argv = start["argv"]
    assert isinstance(argv, list)
    assert argv[:2] == ["--mode", "rpc"]
    assert argv[len(argv) - len(expected) :] == expected
    for flag in ("--provider", "--model", "--thinking"):
        assert (flag in argv) == (flag in expected)


def _ask_with(agent: str) -> str:
    return _AGENT_ASK.replace('AgentClaude("opus", "")', agent)


@pytest.mark.parametrize("config", [_OPUS_DEFAULT, None], ids=["configured", "unconfigured"])
def test_exec_applies_the_configured_model_and_its_effort_to_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_transport: FakeAgentTransport,
    config: str | None,
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))

    result = _exec(tmp_path, monkeypatch, _ask_with("AgentClaude()"), home_config=config)

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    expected = ["--model", "opus", "--effort", "high"] if config else []
    assert argv == ["claude", "-p", *expected]


def test_exec_applies_the_configured_model_to_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(fake_agent_transport.codex_success("done"))
    config = '[agent.codex]\nmodel = "gpt-5.1-codex"\neffort = "low"\n'

    result = _exec(
        tmp_path, monkeypatch, _ask_with('AgentCodex(thinking = "high")'), home_config=config
    )

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert argv == [
        "codex",
        "exec",
        "--json",
        "--model",
        "gpt-5.1-codex",
        "-c",
        "model_reasoning_effort=high",
        "-",
    ]


@pytest.mark.parametrize(
    ("agent", "expected"),
    [
        ("AgentPi()", ["--provider", "anthropic", "--model", "sonnet", "--thinking", "high"]),
        (
            'AgentPi(provider = "openai")',
            ["--provider", "openai", "--model", "fallback", "--thinking", "low"],
        ),
    ],
)
def test_exec_applies_the_configured_pi_provider_model_and_effort(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_transport: FakeAgentTransport,
    agent: str,
    expected: list[str],
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))
    config = (
        '[agent.pi]\nprovider = "anthropic"\nmodel = "fallback"\neffort = "low"\n'
        '[agent.pi.anthropic]\nmodel = "sonnet"\n'
        '[agent.pi.anthropic.sonnet]\neffort = "high"\n'
    )

    source = (
        f"let session = Session::open({agent}, "
        "transport = Some(SessionTransport::Cli), sandbox = AgentSandbox::Disabled)\n"
        'let answer: text = session.ask("hi")\n'
        "print answer\n"
    )

    result = _exec(tmp_path, monkeypatch, source, project_config=config)

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert argv[:2] == ["pi", "-p"]
    assert argv[-len(expected) :] == expected


def test_exec_applies_the_configured_pi_defaults_to_a_default_rpc_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    config = (
        '[agent.pi]\nprovider = "anthropic"\n[agent.pi.anthropic]\nmodel = "sonnet"\n'
        '[agent.pi.anthropic.sonnet]\neffort = "high"\n'
    )
    source = (
        "let session = Session::open(AgentPi(), sandbox = AgentSandbox::Disabled)\n"
        'let answer: text = session.ask("hi")\n'
        "print answer\n"
    )

    result = _exec(tmp_path, monkeypatch, source, home_config=config)

    assert result.exit_code == 0, result.output
    assert result.output == "answer\n"
    [start] = stub.records("starts.jsonl")
    argv = start["argv"]
    assert isinstance(argv, list)
    assert argv[:2] == ["--mode", "rpc"]
    assert argv[-6:] == ["--provider", "anthropic", "--model", "sonnet", "--thinking", "high"]


def test_exec_without_configured_effort_passes_no_effort_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))

    result = _exec(tmp_path, monkeypatch, _AGENT_ASK, home_config='[agent.codex]\neffort = "x"\n')

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert _flag_values(argv, "--effort") == []


def test_an_explicit_empty_effort_passes_no_effort_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))
    config = '[agent.claude]\neffort = "low"\n[agent.claude.opus]\neffort = ""\n'

    result = _exec(tmp_path, monkeypatch, _AGENT_ASK, home_config=config)

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert _flag_values(argv, "--effort") == []


def test_exec_never_overrides_an_explicit_thinking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))
    source = _AGENT_ASK.replace('AgentClaude("opus", "")', 'AgentClaude("opus", "medium")')

    result = _exec(tmp_path, monkeypatch, source, home_config=_OPUS_HIGH)

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert _flag_values(argv, "--effort") == ["medium"]


def test_exec_keeps_the_agent_value_itself_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))
    source = (
        'let agent = AgentClaude("opus", "")\n'
        'let answer: text = agent.ask("hi", sandbox = AgentSandbox::Disabled)\n'
        'print (agent == AgentClaude("opus", ""))\n'
    )

    result = _exec(tmp_path, monkeypatch, source, home_config=_OPUS_HIGH)

    assert result.exit_code == 0, result.output
    assert result.output == "true\n"


@pytest.mark.parametrize(
    "config",
    [
        '[agent]\neffort = "high"\n',
        '[agent.claude]\nefort = "high"\n',
        "[agent.claude.opus]\neffort = 3\n",
        '[agent.claude.opus]\nmodel = "x"\n',
        "[agent.pi]\nprovider = 1\n",
        '[agent.opencode]\neffort = "high"\n',
        '[agent.claude.opus.fast]\neffort = "high"\n',
    ],
)
def test_exec_rejects_a_malformed_agent_section_before_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str
) -> None:
    result = _exec(tmp_path, monkeypatch, 'print "ran"\n', home_config=config)

    assert result.exit_code == 1
    assert "ran" not in result.stdout


def test_agent_config_tables_do_not_configure_the_std_agent_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _exec(tmp_path, monkeypatch, 'import std/agent\nprint "ok"\n', home_config=_OPUS_HIGH)

    assert result.exit_code == 0, result.output
    assert result.output == "ok\n"


def test_a_registered_command_applies_the_configured_effort(
    tmp_path: Path, home: Path, fake_agent_transport: FakeAgentTransport
) -> None:
    source = tmp_path / "source"
    (source / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (source / "package.toml").write_text('[package]\nname = "tools"\nversion = "1.0.0"\n')
    (source / MODULE_TREE_DIRNAME / "main.agl").write_text(
        '@command("tools ask")\n'
        "program def main() -> unit =\n"
        '  let answer: text = AgentClaude("opus", "").ask("hi", sandbox = AgentSandbox::Disabled)\n'
        "  print answer\n"
    )
    install_directory(source, home=home, env={})
    _write_config(home, _OPUS_HIGH)
    fake_agent_transport.queue(fake_agent_transport.success("done"))

    result = _invoke(["tools", "ask"])

    assert result.exit_code == 0, result.output
    assert result.stdout == "done\n"
    [(_prompt, argv)] = fake_agent_transport.calls
    assert _flag_values(argv, "--effort") == ["high"]


def _run_repl(*entries: str) -> Result:
    """Feed *entries*, one per line, to a plain ``agm repl`` and end its input."""
    return _invoke(["repl", "--plain", "--no-trace"], input="".join(f"{e}\n" for e in entries))


def test_repl_applies_the_configured_effort(
    home: Path, fake_agent_transport: FakeAgentTransport
) -> None:
    _write_config(home, _OPUS_HIGH)
    fake_agent_transport.queue(fake_agent_transport.success("done"))

    result = _run_repl('AgentClaude("opus", "").ask("hi", sandbox = AgentSandbox::Disabled)')

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert _flag_values(argv, "--effort") == ["high"]


def test_repl_applies_the_configured_background_wait(
    home: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    monkeypatch.delenv(_BACKGROUND_WAIT, raising=False)
    _write_config(home, '[agent.claude]\nbackground-wait = "30m"\n')

    result = _run_repl(
        'AgentClaude("opus", "").ask("hi", sandbox = AgentSandbox::Disabled)',
        'Session::open(AgentClaude("opus", ""), sandbox = AgentSandbox::Disabled).ask("hi")',
    )

    assert result.exit_code == 0, result.output
    assert [env[_BACKGROUND_WAIT] for env in fake_agent_transport.envs] == ["1800000"] * 2


def test_repl_rejects_a_malformed_agent_section_at_startup(home: Path) -> None:
    _write_config(home, '[agent.claude]\nefort = "high"\n')

    result = _run_repl('print "not-run"')

    assert result.exit_code == 1
    assert "not-run" not in result.stdout


# ---------------------------------------------------------------------------
# Per-agent sandbox mode
# ---------------------------------------------------------------------------

#: Claude's own permission flags under ``Native``; ``Disabled`` passes none.
_NATIVE_FLAGS = ["--permission-mode", "auto"]

_NATIVE_CLAUDE = '[exec]\nsandbox = "Disabled"\n[agent.claude]\nsandbox = "Native"\n'


def _is_native(argv: list[str]) -> bool:
    return _flag_values(argv, "--permission-mode") == ["auto"]


_OMITTED_SANDBOX_SOURCES = {
    "agent-ask": 'let answer: text = AgentClaude("opus", "").ask("hi")\nprint answer\n',
    "free-ask-with-agent": (
        'let answer: text = ask("hi", agent = AgentClaude("opus", ""))\nprint answer\n'
    ),
    "session": (
        'let session = Session::open(AgentClaude("opus", ""))\n'
        'let answer: text = session.ask("hi")\n'
        "print answer\n"
    ),
    "default-session": (
        "import std/config\n"
        'std/config::agent := AgentClaude("opus", "")\n'
        'let answer: text = ask("hi")\n'
        "print answer\n"
    ),
}


@pytest.mark.parametrize(
    "source", list(_OMITTED_SANDBOX_SOURCES.values()), ids=list(_OMITTED_SANDBOX_SOURCES)
)
def test_exec_applies_the_configured_sandbox_to_a_call_omitting_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_transport: FakeAgentTransport,
    source: str,
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))

    result = _exec(tmp_path, monkeypatch, source, home_config=_NATIVE_CLAUDE)

    assert result.exit_code == 0, result.output
    assert result.output == "done\n"
    [(_prompt, argv)] = fake_agent_transport.calls
    assert argv[0] == "claude"
    assert _is_native(argv)


@pytest.mark.parametrize(
    "call", ['chat("hi", AgentClaude("opus", ""))', 'AgentClaude("opus", "").chat()']
)
def test_chat_applies_the_configured_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    import agnette.core.process as process

    commands: list[list[str]] = []

    def foreground(argv: list[str], **_: object) -> int:
        commands.append(argv)
        return 0

    monkeypatch.setattr(process, "run_foreground_ignoring_signals", foreground)

    result = _exec(tmp_path, monkeypatch, f"{call}\n", home_config=_NATIVE_CLAUDE)

    assert result.exit_code == 0, result.output
    [argv] = commands
    assert _is_native(argv)


def test_the_configured_sandbox_is_visible_on_requests_and_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = (
        'print AgentClaude().ask-request("hi").sandbox\n'
        "print default-sandbox(AgentClaude())\n"
        "print default-sandbox(AgentCodex())\n"
        "print Session::open(AgentClaude()).sandbox\n"
    )

    result = _exec(tmp_path, monkeypatch, source, home_config=_NATIVE_CLAUDE)

    assert result.exit_code == 0, result.output
    assert result.output == (
        "AgentSandbox::Native\nAgentSandbox::Native\nAgentSandbox::Disabled\nAgentSandbox::Native\n"
    )


@pytest.mark.parametrize(
    ("config", "agent", "native"),
    [
        (
            '[exec]\nsandbox = "Disabled"\n[agent.claude.opus]\nsandbox = "Native"\n',
            'AgentClaude("opus", "")',
            True,
        ),
        (
            '[exec]\nsandbox = "Disabled"\n[agent.claude.opus]\nsandbox = "Native"\n',
            'AgentClaude("sonnet", "")',
            False,
        ),
        (
            '[exec]\nsandbox = "Disabled"\n[agent.claude]\nmodel = "opus"\n'
            '[agent.claude.opus]\nsandbox = "Native"\n',
            "AgentClaude()",
            True,
        ),
        (
            '[exec]\nsandbox = "Native"\n[agent.claude]\nsandbox = "Disabled"\n'
            '[agent.claude.opus]\nsandbox = ""\n',
            'AgentClaude("opus", "")',
            True,
        ),
        (
            '[exec]\nsandbox = "Native"\n[agent.codex]\nsandbox = "Disabled"\n',
            'AgentClaude("opus", "")',
            True,
        ),
    ],
    ids=["model-table", "other-model", "configured-model", "empty-masks", "other-cli"],
)
def test_the_most_specific_table_on_the_resolved_agent_selects_the_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_transport: FakeAgentTransport,
    config: str,
    agent: str,
    native: bool,
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))
    source = f'let answer: text = {agent}.ask("hi")\nprint answer\n'

    result = _exec(tmp_path, monkeypatch, source, home_config=config)

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert _is_native(argv) is native


_PLAIN_ASK = 'let answer: text = AgentClaude("opus", "").ask("hi")\nprint answer\n'


@pytest.mark.parametrize(
    ("source", "flags", "project_config"),
    [
        (
            'let answer: text = AgentClaude("opus", "").ask("hi", sandbox = Disabled)\n'
            "print answer\n",
            (),
            None,
        ),
        ("import std/config\nstd/config::sandbox := Disabled\n" + _PLAIN_ASK, (), None),
        (_PLAIN_ASK, ("--sandbox", "Disabled"), None),
        (_PLAIN_ASK, (), '[program.main]\nsandbox = "Disabled"\n'),
        (
            "import std/config\n@config(config::sandbox = Disabled)\nprogram def main() -> unit =\n"
            '  let answer: text = AgentClaude("opus", "").ask("hi")\n'
            "  print answer\n",
            (),
            None,
        ),
    ],
    ids=["call-operand", "source-write", "cli", "program-table", "config-attribute"],
)
def test_a_sandbox_set_above_exec_overrides_the_configured_agent_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_transport: FakeAgentTransport,
    source: str,
    flags: tuple[str, ...],
    project_config: str | None,
) -> None:
    fake_agent_transport.queue(fake_agent_transport.success("done"))

    result = _exec(
        tmp_path,
        monkeypatch,
        source,
        home_config='[exec]\nsandbox = "Native"\n[agent.claude]\nsandbox = "Native"\n',
        project_config=project_config,
        flags=flags,
    )

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert not _is_native(argv)


def test_a_source_write_overrides_the_configured_sandbox_from_then_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent_transport: FakeAgentTransport
) -> None:
    fake_agent_transport.queue(
        fake_agent_transport.success("one"), fake_agent_transport.success("two")
    )
    source = (
        "import std/config\n"
        'let first: text = AgentClaude("opus", "").ask("hi")\n'
        "std/config::sandbox := Disabled\n"
        'let second: text = AgentClaude("opus", "").ask("hi")\n'
        "print first\nprint second\n"
    )

    result = _exec(tmp_path, monkeypatch, source, home_config=_NATIVE_CLAUDE)

    assert result.exit_code == 0, result.output
    assert [_is_native(argv) for _prompt, argv in fake_agent_transport.calls] == [True, False]


@pytest.mark.parametrize(
    "config",
    [
        '[agent.claude]\nsandbox = "Bogus"\n',
        '[agent.pi.anthropic]\nsandbox = "Sandbox(memory = 3)"\n',
        "[agent.claude]\nsandbox = 3\n",
    ],
)
def test_exec_rejects_an_invalid_configured_sandbox_before_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str
) -> None:
    result = _exec(tmp_path, monkeypatch, 'print "ran"\n', home_config=config)

    assert result.exit_code == 1
    assert "ran" not in result.stdout


def _install_ask_command(source: Path, home: Path, manifest_config: str) -> None:
    (source / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (source / "package.toml").write_text(
        '[package]\nname = "tools"\nversion = "1.0.0"\n' + manifest_config
    )
    (source / MODULE_TREE_DIRNAME / "main.agl").write_text(
        '@command("tools ask")\n'
        "program def main() -> unit =\n"
        '  let answer: text = AgentClaude("opus", "").ask("hi")\n'
        "  print answer\n"
    )
    install_directory(source, home=home, env={})


@pytest.mark.parametrize(
    ("manifest_config", "native"),
    [("", True), ('[config]\nsandbox = "Disabled"\n', False)],
    ids=["exec-only", "manifest-config"],
)
def test_a_registered_command_applies_the_configured_sandbox_below_its_manifest(
    tmp_path: Path,
    home: Path,
    fake_agent_transport: FakeAgentTransport,
    manifest_config: str,
    native: bool,
) -> None:
    _install_ask_command(tmp_path / "source", home, manifest_config)
    _write_config(home, '[exec]\nsandbox = "Disabled"\n[agent.claude]\nsandbox = "Native"\n')
    fake_agent_transport.queue(fake_agent_transport.success("done"))

    result = _invoke(["tools", "ask"])

    assert result.exit_code == 0, result.output
    [(_prompt, argv)] = fake_agent_transport.calls
    assert _is_native(argv) is native


def test_repl_applies_the_configured_sandbox_until_a_source_write(
    home: Path, fake_agent_transport: FakeAgentTransport
) -> None:
    _write_config(home, _NATIVE_CLAUDE)
    fake_agent_transport.queue(
        fake_agent_transport.success("one"),
        fake_agent_transport.success("two"),
        fake_agent_transport.success("three"),
    )

    result = _run_repl(
        "import std/config",
        'AgentClaude("opus", "").ask("hi")',
        "std/config::sandbox := Disabled",
        'AgentClaude("opus", "").ask("hi")',
        ":reset",
        'AgentClaude("opus", "").ask("hi")',
    )

    assert result.exit_code == 0, result.output

    assert [_is_native(argv) for _prompt, argv in fake_agent_transport.calls] == [
        True,
        False,
        True,
    ]


def test_repl_rejects_an_invalid_configured_sandbox_at_startup(home: Path) -> None:
    _write_config(home, '[agent.claude]\nsandbox = "Bogus"\n')

    result = _run_repl('print "not-run"')

    assert result.exit_code == 1
    assert "not-run" not in result.stdout
