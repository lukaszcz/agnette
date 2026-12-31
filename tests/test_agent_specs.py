"""Pure host-side command construction for typed AgL ``Agent`` values."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.agent.runner import (
    PromptDelivery,
    PromptRunResult,
    cleanup_temp_files,
    command_with_prompt_target,
    prepare_rendered_prompt_run,
    prompt_run_result_error,
    result_stderr_tail,
    run_prepared_prompt_result,
)
from agnette.agent.spec import (
    AgentClaude,
    AgentCodex,
    AgentCommand,
    AgentPi,
    AgentSpec,
    PermissionMode,
)
from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS
from agnette.agl.runtime.agents import decode_agent_value
from agnette.agl.semantics.values import RecordValue
from agnette.config.general import CommandSetting, RunConfig
from agnette.sandbox.prepare import SandboxContext, SandboxRun
from agnette.sandbox.request import SandboxSpec
from tests._agent_cli_helpers import AgentOutput, FakeAgentCli
from tests._agl_helpers import agent_value
from tests._sandbox_helpers import MINIMAL_SETTINGS_JSON


def _sandbox_context(
    tmp_path: Path, *, memory: str | None = None, swap: str | None = None
) -> SandboxContext:
    """A `SandboxContext` with a default settings candidate so `prepare()` succeeds."""
    home = tmp_path / "home"
    cwd = tmp_path / "work"
    (home / ".agm" / "sandbox").mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    (home / ".agm" / "sandbox" / "default.json").write_text(MINIMAL_SETTINGS_JSON, encoding="utf-8")
    run_config = RunConfig(
        alias=CommandSetting(default=None, overrides={}),
        memory=CommandSetting(default=memory, overrides={}),
        swap=CommandSetting(default=swap, overrides={}),
        pty=CommandSetting(default=True, overrides={}),
    )
    return SandboxContext(home=home, proj_dir=None, cwd=cwd, run_config=run_config)


def _sandbox_run(tmp_path: Path, *, profile_name: str = "claude") -> SandboxRun:
    """A `SandboxRun` pairing *profile_name* with a fresh `_sandbox_context`."""
    return SandboxRun(
        limits=SandboxSpec(profile_name=profile_name), context=_sandbox_context(tmp_path)
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            agent_value("AgentCommand", command="agent --prompt %{PROMPT_FILE}"),
            AgentCommand("agent --prompt %{PROMPT_FILE}"),
        ),
        (
            agent_value("AgentClaude", model="sonnet", thinking="high"),
            AgentClaude("sonnet", "high"),
        ),
        (agent_value("AgentCodex", model="o3", thinking="high"), AgentCodex("o3", "high")),
        (
            agent_value("AgentPi", provider="openai", model="gpt", thinking="high"),
            AgentPi("openai", "gpt", "high"),
        ),
    ],
)
def test_decode_round_trips_runtime_agent_enum(value: RecordValue, expected: AgentSpec) -> None:
    assert decode_agent_value(value, NO_BUILTIN_DECLARATIONS) == expected


def test_agent_argv_includes_all_configured_flags_verbatim() -> None:
    assert AgentClaude("sonnet", "tool-defined").argv() == [
        "claude",
        "-p",
        "--model",
        "sonnet",
        "--effort",
        "tool-defined",
    ]
    assert AgentCodex("o3", "tool-defined").argv() == [
        "codex",
        "exec",
        "--model",
        "o3",
        "-c",
        "model_reasoning_effort=tool-defined",
        "-",
    ]
    assert AgentPi("openai", "gpt", "tool-defined").argv() == [
        "pi",
        "-p",
        "--provider",
        "openai",
        "--model",
        "gpt",
        "--thinking",
        "tool-defined",
    ]


def test_agent_argv_omits_empty_field_flags() -> None:
    assert AgentClaude("", "").argv() == ["claude", "-p"]
    assert AgentCodex("", "").argv() == ["codex", "exec", "-"]
    assert AgentPi("", "", "").argv() == ["pi", "-p"]


def test_claude_turn_output_uses_verbose_print_mode() -> None:
    assert AgentClaude("sonnet", "high").argv(verbose=True) == [
        "claude",
        "-p",
        "--model",
        "sonnet",
        "--effort",
        "high",
        "--verbose",
    ]


def test_session_argv_omits_empty_field_flags() -> None:
    assert AgentClaude("", "").session_argv("s") == ["claude", "-p", "--session-id", "s"]
    assert AgentCodex("", "").session_argv() == ["codex", "exec", "--json", "-"]
    assert AgentCodex("", "").session_argv("s") == ["codex", "exec", "resume", "s", "--json", "-"]
    assert AgentPi("", "", "").session_argv("s") == ["pi", "-p", "--session-id", "s"]
    assert AgentPi("", "", "").rpc_argv() == ["pi", "--mode", "rpc"]
    assert AgentPi("anthropic", "", "").rpc_argv() == [
        "pi",
        "--mode",
        "rpc",
        "--provider",
        "anthropic",
    ]


def test_agent_codex_argv_ends_with_stdin_marker() -> None:
    assert AgentCodex("o3", "high").argv()[-1] == "-"


def test_agent_prompt_via_stdin_flag_per_spec() -> None:
    assert AgentCommand("runner").prompt_via_stdin is False
    assert AgentClaude("sonnet", "high").prompt_via_stdin is False
    assert AgentPi("openai", "gpt", "high").prompt_via_stdin is False
    assert AgentCodex("o3", "high").prompt_via_stdin is True


def _run(
    prompt: str,
    agent: AgentSpec,
    env: dict[str, str],
    *,
    delivery: PromptDelivery = PromptDelivery.FILE,
    sandbox: SandboxRun | None = None,
    stderr_callback: Callable[[str], None] | None = None,
) -> PromptRunResult:
    """Prepare and run *agent* on *prompt*, removing its prompt file afterwards."""
    temp_files: list[Path] = []
    try:
        prepared = prepare_rendered_prompt_run(
            prompt,
            runner=agent.argv(permission_mode=PermissionMode.UNRESTRICTED),
            temp_files=temp_files,
            env=env,
            delivery=delivery,
            sandbox=sandbox,
        )
        return run_prepared_prompt_result(
            prepared, idle_timeout=None, stderr_callback=stderr_callback
        )
    finally:
        cleanup_temp_files(temp_files)
        assert not any(path.exists() for path in temp_files)


def test_cleanup_continues_past_a_missing_file(tmp_path: Path) -> None:
    remaining = tmp_path / "prompt.md"
    remaining.touch()

    cleanup_temp_files([tmp_path / "missing.md", remaining])

    assert not remaining.exists()


def test_a_prompt_is_delivered_on_stdin_or_in_an_attached_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Interpolation syntax inside the prompt reaches the agent unchanged either way."""
    prompt = "rendered $HOME %{HOME} %%"
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()] * 2)

    _run(prompt, AgentCodex("o3", "high"), cli.env, delivery=PromptDelivery.STDIN)
    _run(prompt, AgentClaude("sonnet", "high"), cli.env)

    codex, claude = cli.calls
    assert (codex.stdin, codex.prompt) == (prompt, None)
    assert codex.argv[-1] == "-"
    assert (claude.stdin, claude.prompt) == ("", prompt)
    assert claude.argv[-1].startswith("@")


def test_agent_command_preserves_prompt_file_substitution() -> None:
    command = AgentCommand("runner --input=%{PROMPT_FILE} --copy=%%").argv()

    assert command_with_prompt_target(command, Path("prompt.md"), {}) == [
        "runner",
        "--input=prompt.md",
        "--copy=prompt.md",
    ]


def test_agent_command_appends_prompt_file_without_placeholder() -> None:
    command = AgentCommand("runner --quiet").argv()

    assert command_with_prompt_target(command, Path("prompt.md"), {}) == [
        "runner",
        "--quiet",
        "@prompt.md",
    ]


def test_command_with_prompt_target_can_suppress_the_append_fallback() -> None:
    """A stdin-delivered command still interpolates argv but never gets ``@<target>``."""
    command = AgentCommand("runner --quiet").argv()

    assert (
        command_with_prompt_target(command, Path("prompt.md"), {}, append_target=False) == command
    )


def test_command_with_prompt_target_still_resolves_the_hole_when_append_is_suppressed() -> None:
    """A ``%{PROMPT_FILE}`` hole still resolves even with the ``@<target>`` fallback off."""
    command = AgentCommand("runner --input=%{PROMPT_FILE}").argv()

    assert command_with_prompt_target(command, Path("prompt.md"), {}, append_target=False) == [
        "runner",
        "--input=prompt.md",
    ]


def test_agent_command_rejects_an_empty_command() -> None:
    with pytest.raises(ValueError):
        AgentCommand("").argv()


def test_agent_command_rejects_malformed_shell_words() -> None:
    with pytest.raises(ValueError):
        AgentCommand('runner "unterminated').argv()


def test_a_promptless_run_does_not_read_the_hosts_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()])
    typed = tmp_path / "typed"
    typed.write_text("typed at the terminal")
    host_stdin = os.dup(0)
    try:
        with typed.open() as file:
            os.dup2(file.fileno(), 0)
        _run("", AgentClaude("", ""), cli.env, delivery=PromptDelivery.NONE)
    finally:
        os.dup2(host_stdin, 0)
        os.close(host_stdin)

    [call] = cli.calls
    assert (call.stdin, call.prompt) == ("", None)


# ---------------------------------------------------------------------------
# PermissionMode: flags owned by each spec, appended after its own options
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "flags"),
    [
        (PermissionMode.NATIVE, ["--permission-mode", "auto"]),
        (PermissionMode.UNRESTRICTED, ["--dangerously-skip-permissions"]),
        (PermissionMode.NONE, []),
    ],
)
def test_claude_argv_appends_permission_flags_after_model_options(
    mode: PermissionMode, flags: list[str]
) -> None:
    assert AgentClaude("sonnet", "high").argv(permission_mode=mode) == [
        "claude",
        "-p",
        "--model",
        "sonnet",
        "--effort",
        "high",
        *flags,
    ]


def test_claude_session_argv_appends_permission_flags_after_model_options() -> None:
    assert AgentClaude("sonnet", "high").session_argv(
        "sid", permission_mode=PermissionMode.UNRESTRICTED
    ) == [
        "claude",
        "-p",
        "--session-id",
        "sid",
        "--model",
        "sonnet",
        "--effort",
        "high",
        "--dangerously-skip-permissions",
    ]


def test_claude_session_output_uses_verbose_print_mode() -> None:
    assert AgentClaude("sonnet", "high").session_argv("sid", verbose=True) == [
        "claude",
        "-p",
        "--session-id",
        "sid",
        "--model",
        "sonnet",
        "--effort",
        "high",
        "--verbose",
    ]


@pytest.mark.parametrize(
    ("mode", "flags"),
    [
        (PermissionMode.NATIVE, ["--approve-for-me"]),
        (PermissionMode.UNRESTRICTED, ["--dangerously-bypass-approvals-and-sandbox"]),
        (PermissionMode.NONE, []),
    ],
)
def test_codex_argv_appends_permission_flags_before_the_stdin_marker(
    mode: PermissionMode, flags: list[str]
) -> None:
    assert AgentCodex("o3", "high").argv(permission_mode=mode) == [
        "codex",
        "exec",
        "--model",
        "o3",
        "-c",
        "model_reasoning_effort=high",
        *flags,
        "-",
    ]


@pytest.mark.parametrize(
    ("mode", "flags"),
    [
        (PermissionMode.NATIVE, ["--approve-for-me"]),
        (PermissionMode.UNRESTRICTED, ["--dangerously-bypass-approvals-and-sandbox"]),
        (PermissionMode.NONE, []),
    ],
)
def test_codex_new_session_argv_appends_permission_flags_before_the_stdin_marker(
    mode: PermissionMode, flags: list[str]
) -> None:
    assert AgentCodex("o3", "high").session_argv(permission_mode=mode) == [
        "codex",
        "exec",
        "--json",
        "--model",
        "o3",
        "-c",
        "model_reasoning_effort=high",
        *flags,
        "-",
    ]


@pytest.mark.parametrize(
    ("mode", "flags"),
    [
        # A resumed thread inherits the approval policy recorded when its
        # session was created, so the native mode re-asserts nothing: the
        # resume form accepts no approval flag. The bypass flag is an explicit
        # escalation and is accepted on both forms.
        (PermissionMode.NATIVE, []),
        (PermissionMode.UNRESTRICTED, ["--dangerously-bypass-approvals-and-sandbox"]),
        (PermissionMode.NONE, []),
    ],
)
def test_codex_resumed_session_argv_re_asserts_no_approval_policy(
    mode: PermissionMode, flags: list[str]
) -> None:
    assert AgentCodex("o3", "high").session_argv("sid", permission_mode=mode) == [
        "codex",
        "exec",
        "resume",
        "sid",
        "--json",
        "--model",
        "o3",
        "-c",
        "model_reasoning_effort=high",
        *flags,
        "-",
    ]


@pytest.mark.parametrize("mode", list(PermissionMode))
def test_pi_adds_no_permission_flags_in_any_mode(mode: PermissionMode) -> None:
    spec = AgentPi("openai", "gpt", "high")
    base = ["pi", "-p", "--provider", "openai", "--model", "gpt", "--thinking", "high"]
    assert spec.argv(permission_mode=mode) == base
    assert spec.session_argv("sid", permission_mode=mode) == [
        "pi",
        "-p",
        "--session-id",
        "sid",
        "--provider",
        "openai",
        "--model",
        "gpt",
        "--thinking",
        "high",
    ]
    assert spec.rpc_argv(permission_mode=mode) == [
        "pi",
        "--mode",
        "rpc",
        "--provider",
        "openai",
        "--model",
        "gpt",
        "--thinking",
        "high",
    ]


@pytest.mark.parametrize("mode", list(PermissionMode))
def test_agent_command_is_verbatim_in_every_permission_mode(mode: PermissionMode) -> None:
    assert AgentCommand("runner --flag").argv(permission_mode=mode) == ["runner", "--flag"]


def test_permission_mode_defaults_to_none() -> None:
    assert AgentClaude("sonnet", "high").argv() == AgentClaude("sonnet", "high").argv(
        permission_mode=PermissionMode.NONE
    )
    assert AgentCodex("o3", "high").argv() == AgentCodex("o3", "high").argv(
        permission_mode=PermissionMode.NONE
    )


# ---------------------------------------------------------------------------
# Runner: sandboxed prepared runs
# ---------------------------------------------------------------------------


def test_agent_call_info_trace_carries_sandbox_and_permission_mode() -> None:
    from agnette.agent.transport import AgentCallInfo

    info = AgentCallInfo(
        argv=["claude"],
        prompt_via_stdin=False,
        elapsed=1.0,
        exit_code=0,
        sandboxed=True,
        permission_mode="unrestricted",
    )
    assert info.to_trace() == {
        "argv": ["claude"],
        "prompt_via_stdin": False,
        "elapsed": 1.0,
        "exit_code": 0,
        "sandboxed": True,
        "permission_mode": "unrestricted",
    }


@pytest.mark.parametrize(
    ("agent", "delivery"),
    [
        (AgentClaude("sonnet", "high"), PromptDelivery.FILE),
        (AgentCodex("o3", "high"), PromptDelivery.STDIN),
    ],
)
def test_a_sandboxed_run_starts_the_agent_inside_the_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: AgentSpec, delivery: PromptDelivery
) -> None:
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput("answer")])
    cli.install_sandbox()
    sandbox = _sandbox_run(tmp_path)

    result = _run("prompt", agent, cli.env, delivery=delivery, sandbox=sandbox)

    assert result.stdout.text() == "answer"
    assert cli.sandbox_settings == [tmp_path / "home" / ".agm" / "sandbox" / "default.json"]
    [call] = cli.calls
    assert (call.stdin if delivery is PromptDelivery.STDIN else call.prompt) == "prompt"
    assert ("--no-daemon" in call.argv) is isinstance(agent, AgentCodex)
    # Node agents honour the sandbox's proxy only with this variable.
    assert call.env.items() >= {**cli.env, "NODE_USE_ENV_PROXY": "1"}.items()


@pytest.mark.parametrize("scenario", ["success", "nonzero_exit", "keyboard_interrupt"])
def test_sandbox_artifacts_and_scope_are_released_however_the_run_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scenario: str
) -> None:
    returncode = {"success": 0, "nonzero_exit": 1, "keyboard_interrupt": None}[scenario]
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput("", returncode, "started")])
    cli.install_sandbox()
    stopped = tmp_path / "stopped"
    systemctl = cli.bin / "systemctl"
    systemctl.write_text(f"#!/bin/sh\necho \"$@\" > '{stopped}'\n")
    systemctl.chmod(0o755)
    sandbox = _sandbox_run(tmp_path)
    # A second settings candidate makes preparation write a merged temporary settings file.
    (tmp_path / "work" / ".sandbox").mkdir()
    (tmp_path / "work" / ".sandbox" / "default.json").write_text("{}", encoding="utf-8")

    def interrupt(_text: str) -> None:
        assert cli.sandbox_settings[0].exists()
        raise KeyboardInterrupt

    if scenario == "keyboard_interrupt":
        with pytest.raises(KeyboardInterrupt):
            _run(
                "prompt",
                AgentClaude("", ""),
                cli.env,
                sandbox=sandbox,
                stderr_callback=interrupt,
            )
    else:
        result = _run("prompt", AgentClaude("", ""), cli.env, sandbox=sandbox)
        assert result.returncode == returncode

    [settings] = cli.sandbox_settings
    assert settings.parent != tmp_path / "home" / ".agm" / "sandbox"
    assert not settings.exists()
    # Killing the wrapper leaves its systemd scope running, so an interrupt stops the scope.
    assert stopped.exists() is (scenario == "keyboard_interrupt")
    if stopped.exists():
        assert stopped.read_text().split()[-1] == cli.sandbox_scope


def test_sandboxed_run_follows_the_process_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A sandboxed agent runs in the process's current directory (e.g. after
    `os::chdir`), not the directory its sandbox context was built in.
    """
    cli = FakeAgentCli(monkeypatch, tmp_path, [])
    cli.install_sandbox()
    moved = tmp_path / "moved"
    moved.mkdir()
    sandbox = _sandbox_run(tmp_path)
    monkeypatch.chdir(moved)

    result = _run("prompt", AgentCommand("sh -c pwd"), cli.env, sandbox=sandbox)

    assert result.stdout.text().strip() == str(moved)


@pytest.mark.parametrize("problem", ["no-systemd-run", "removed-directory"])
def test_a_sandbox_that_cannot_be_prepared_is_a_reported_failure(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
    problem: str,
) -> None:
    """Preparation neither raises, prints, nor falls back to running the agent unsandboxed."""
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()])
    sandbox = _sandbox_run(tmp_path)
    if problem == "removed-directory":
        cli.install_sandbox()
        gone = tmp_path / "gone"
        gone.mkdir()
        monkeypatch.chdir(gone)
        gone.rmdir()

    result = _run("prompt", AgentClaude("sonnet", "high"), cli.env, sandbox=sandbox)

    assert cli.calls == []
    assert result.returncode is None
    assert (result.stdout.text(), result.stderr.text()) == ("", "")
    failure = prompt_run_result_error(result)
    assert failure is not None
    assert failure.cause == "sandbox_failure"
    assert result_stderr_tail(result)
    if problem == "no-systemd-run":
        assert "systemd-run" in result_stderr_tail(result)
    assert capfd.readouterr() == ("", "")
