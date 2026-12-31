"""Tests for the agm run command: sandbox delegation, resource limits, and dry run.

`agm run` is a thin client of `sandbox/prepare.py`; these tests assert its
user-visible behaviour (the argv/env/cleanup reaching `run_foreground`, alias
splitting, pty wrapping, limits, dry-run output, exit codes) through that seam,
with `srt`, `systemd-run` and `git` as fake or linked binaries on an isolated
`PATH` and `[run]` settings in a real home `config.toml`.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from agnette.agm.cli_support.args import RunArgs
from agnette.agm.commands import run as run_command
from agnette.core import dry_run
from tests._sandbox_helpers import MINIMAL_SETTINGS, MINIMAL_SETTINGS_JSON, complete_settings


@dataclass
class _Host:
    """An isolated `agm run` host: home, working directory, `PATH` and environment."""

    home: Path
    work: Path
    bin_dir: Path
    env: dict[str, str]
    captured: dict[str, object] = field(default_factory=dict)

    def config(self, text: str) -> None:
        (self.home / ".agm").mkdir(exist_ok=True)
        (self.home / ".agm" / "config.toml").write_text(text, encoding="utf-8")

    def sandbox_settings(self, content: str | bytes = MINIMAL_SETTINGS_JSON) -> None:
        sandbox_dir = self.home / ".agm" / "sandbox"
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        (sandbox_dir / "default.json").write_bytes(
            content if isinstance(content, bytes) else content.encode()
        )

    def layered_sandbox_settings(self) -> None:
        """Home and working-directory settings, which `agm run` merges into a temporary file."""
        self.sandbox_settings(json.dumps({**MINIMAL_SETTINGS, "allowPty": True}))
        (self.work / ".sandbox").mkdir()
        (self.work / ".sandbox" / "default.json").write_text(
            json.dumps({"allowPty": False}), encoding="utf-8"
        )

    def install(self, *names: str) -> None:
        """Put fake executables named *names* on `PATH`."""
        for name in names:
            tool = self.bin_dir / name
            tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            tool.chmod(0o755)


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Host:
    home = tmp_path / "home"
    work = tmp_path / "work"
    bin_dir = tmp_path / "bin"
    for directory in (home, work, bin_dir):
        directory.mkdir()
    git = shutil.which("git")
    assert git is not None
    (bin_dir / "git").symlink_to(git)
    env = {
        "HOME": str(home),
        "PATH": str(bin_dir),
        "GIT_CEILING_DIRECTORIES": os.environ["GIT_CEILING_DIRECTORIES"],
    }
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.chdir(work)
    return _Host(home=home, work=work, bin_dir=bin_dir, env=dict(env))


@pytest.fixture
def foreground(host: _Host, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Record the call reaching `run_foreground`, including any `--settings` file's content."""

    def fake_run_foreground(
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        interrupt_cleanup_cmd: list[str] | None = None,
        isolate_process_group: bool = False,
    ) -> int:
        host.captured.update(
            cmd=cmd,
            cwd=cwd,
            env=env,
            interrupt_cleanup_cmd=interrupt_cleanup_cmd,
            isolate_process_group=isolate_process_group,
        )
        if "--settings" in cmd:
            settings_path = Path(cmd[cmd.index("--settings") + 1])
            host.captured["settings_path"] = settings_path
            host.captured["settings"] = json.loads(settings_path.read_text())
        exit_code = host.captured.get("exit_code", 0)
        assert isinstance(exit_code, int)
        return exit_code

    monkeypatch.setattr(run_command, "run_foreground", fake_run_foreground)
    return host.captured


def _args(
    *command: str,
    no_sandbox: bool = False,
    no_patch: bool = False,
    memory: str | None = None,
    swap: str | None = None,
    no_memory_limit: bool = False,
    no_swap_limit: bool = False,
    settings_file: str | None = None,
    pty: bool | None = None,
) -> RunArgs:
    return RunArgs(
        run_command=list(command),
        no_sandbox=no_sandbox,
        no_patch=no_patch,
        memory=memory,
        swap=swap,
        no_memory_limit=no_memory_limit,
        no_swap_limit=no_swap_limit,
        settings_file=settings_file,
        pty=pty,
    )


def _unlimited(
    *command: str,
    no_patch: bool = False,
    settings_file: str | None = None,
    pty: bool | None = None,
) -> RunArgs:
    """Arguments for a sandboxed run with neither a memory nor a swap limit."""
    return _args(
        *command,
        no_patch=no_patch,
        no_memory_limit=True,
        no_swap_limit=True,
        settings_file=settings_file,
        pty=pty,
    )


def _run(args: RunArgs) -> int | str | None:
    """Run `agm run` and return its exit code."""
    with pytest.raises(SystemExit) as exc_info:
        run_command.run(args)
    return exc_info.value.code


def _cmd(captured: dict[str, object]) -> list[str]:
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    return cmd


def _properties(cmd: list[str]) -> list[str]:
    """The `-p` properties of a `systemd-run` argv."""
    return [cmd[index + 1] for index, arg in enumerate(cmd) if arg == "-p"]


class TestSandboxedRun:
    def test_runs_the_command_under_srt_inside_a_memory_limited_scope(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("srt", "systemd-run")
        host.sandbox_settings()

        assert _run(_args("echo", "hi")) == 0

        cmd = _cmd(foreground)
        assert cmd[:4] == ["systemd-run", "--user", "--scope", "-q"]
        assert _properties(cmd) == ["MemoryMax=32G", "MemorySwapMax=0", "Delegate=yes"]
        assert cmd[cmd.index("srt") + 1] == "--settings"
        assert cmd[-3:] == ["--", "echo", "hi"]
        assert foreground["cwd"] == host.work
        unit = cmd[cmd.index("--unit") + 1]
        assert foreground["interrupt_cleanup_cmd"] == [
            "systemctl",
            "--user",
            "--no-block",
            "stop",
            unit,
        ]
        assert foreground["isolate_process_group"] is True
        assert foreground["env"] == {**os.environ, "NODE_USE_ENV_PROXY": "1"}

    def test_removes_the_merged_settings_file_after_the_run(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("srt")
        host.layered_sandbox_settings()

        assert _run(_unlimited("echo", "hi")) == 0

        assert foreground["settings"] == {**MINIMAL_SETTINGS, "allowPty": False}
        settings_path = foreground["settings_path"]
        assert isinstance(settings_path, Path)
        assert not settings_path.exists()

    def test_a_later_settings_file_overrides_any_other_top_level_key(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("srt")
        host.sandbox_settings(json.dumps({**MINIMAL_SETTINGS, "kept": 1, "changed": {"a": 1}}))
        (host.work / ".sandbox").mkdir()
        (host.work / ".sandbox" / "default.json").write_text(
            json.dumps({"changed": {"b": 2}, "added": [3]}), encoding="utf-8"
        )

        assert _run(_unlimited("echo", "hi")) == 0

        assert foreground["settings"] == {
            **MINIMAL_SETTINGS,
            "kept": 1,
            "changed": {"b": 2},
            "added": [3],
        }

    def test_removes_the_merged_settings_file_on_interrupt(
        self, host: _Host, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host.install("srt")
        host.layered_sandbox_settings()
        settings_paths: list[Path] = []

        def interrupted(cmd: list[str], **_kwargs: object) -> int:
            settings_path = Path(cmd[cmd.index("--settings") + 1])
            assert settings_path.exists()
            settings_paths.append(settings_path)
            raise KeyboardInterrupt

        monkeypatch.setattr(run_command, "run_foreground", interrupted)

        assert _run(_unlimited("echo", "hi")) == 130

        assert len(settings_paths) == 1
        assert not settings_paths[0].exists()

    @pytest.mark.parametrize(
        ("pty_override", "interactive", "wrapped"),
        [(None, True, True), (False, True, False), (True, False, False)],
    )
    def test_allocates_a_pty_only_for_enabled_interactive_runs(
        self,
        host: _Host,
        foreground: dict[str, object],
        monkeypatch: pytest.MonkeyPatch,
        pty_override: bool | None,
        interactive: bool,
        wrapped: bool,
    ) -> None:
        host.install("srt")
        host.sandbox_settings()
        monkeypatch.setattr(run_command.os, "isatty", lambda _fd: interactive)

        _run(_unlimited("echo", "hi", pty=pty_override))

        cmd = _cmd(foreground)
        if wrapped:
            assert cmd[-6:] == [sys.executable, "-m", "agnette.sandbox.pty", "--", "echo", "hi"]
        else:
            assert cmd[-3:] == ["--", "echo", "hi"]
            assert sys.executable not in cmd

    def test_a_per_command_pty_setting_overrides_the_default(
        self, host: _Host, foreground: dict[str, object], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host.install("srt")
        host.sandbox_settings()
        host.config("[run]\npty = true\n\n[run.echo]\npty = false\n")
        monkeypatch.setattr(run_command.os, "isatty", lambda _fd: True)

        _run(_unlimited("echo", "hi"))

        assert _cmd(foreground)[-3:] == ["--", "echo", "hi"]
        assert sys.executable not in _cmd(foreground)

    def test_patches_the_sandbox_for_a_discovered_project(
        self, host: _Host, foreground: dict[str, object], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host.install("srt")
        host.sandbox_settings()
        project = host.work / "project"
        (project / "repo").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(project / "repo")], env=host.env, check=True)
        monkeypatch.chdir(project / "repo")

        _run(_unlimited("echo", "hi"))

        settings = foreground["settings"]
        assert isinstance(settings, dict)
        allow_write = settings["filesystem"]["allowWrite"]
        assert str(project / "notes") in allow_write
        assert str(project / "deps") in allow_write
        assert str(project / "repo" / ".git") in allow_write

    def test_no_memory_limit_omits_memory_max_but_keeps_the_swap_limit(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("srt", "systemd-run")
        host.sandbox_settings()
        host.config('[run]\nmemory = "10G"\n\n[run.echo]\nmemory = "5G"\n')

        _run(_args("echo", "hi", no_memory_limit=True))

        assert _properties(_cmd(foreground)) == ["MemorySwapMax=0", "Delegate=yes"]
        assert foreground["interrupt_cleanup_cmd"] is not None

    def test_no_memory_and_no_swap_limit_skip_the_scope(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("srt")
        host.sandbox_settings()
        host.config('[run]\nmemory = "10G"\n')

        _run(_unlimited("echo", "hi"))

        cmd = _cmd(foreground)
        assert cmd[0] == "srt"
        assert "systemd-run" not in cmd
        assert foreground["interrupt_cleanup_cmd"] is None

    def test_no_swap_limit_omits_memory_swap_max(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("srt", "systemd-run")
        host.sandbox_settings()

        _run(_args("echo", "hi", no_swap_limit=True))

        assert _properties(_cmd(foreground)) == ["MemoryMax=32G", "Delegate=yes"]
        assert foreground["interrupt_cleanup_cmd"] is not None

    @pytest.mark.parametrize(
        ("config", "properties"),
        [
            ('[run]\nmemory = "0"\n', ["MemoryMax=0", "MemorySwapMax=0"]),
            (
                '[run]\nmemory = "10G"\n\n[run.echo]\nmemory = "5G"\n',
                ["MemoryMax=5G", "MemorySwapMax=0"],
            ),
            (
                '[run]\nswap = "1G"\n\n[run.echo]\nswap = "2G"\n',
                ["MemoryMax=32G", "MemorySwapMax=2G"],
            ),
        ],
    )
    def test_configured_limits_apply_with_per_command_overrides(
        self, host: _Host, foreground: dict[str, object], config: str, properties: list[str]
    ) -> None:
        host.install("srt", "systemd-run")
        host.sandbox_settings()
        host.config(config)

        _run(_args("echo", "hi"))

        assert _properties(_cmd(foreground)) == [*properties, "Delegate=yes"]

    def test_an_empty_memory_flag_falls_back_to_the_default_limit(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("srt", "systemd-run")
        host.sandbox_settings()

        _run(_args("echo", "hi", memory="", no_swap_limit=True))

        assert _properties(_cmd(foreground)) == ["MemoryMax=32G", "Delegate=yes"]

    def test_an_alias_with_flags_splits_into_separate_arguments(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("srt")
        host.sandbox_settings()
        host.config('[run.claude]\nalias = "claude --dangerously-skip-permissions"\n')

        _run(_unlimited("claude", "--some-arg"))

        assert _cmd(foreground)[-4:] == [
            "--",
            "claude",
            "--dangerously-skip-permissions",
            "--some-arg",
        ]


class TestUnsandboxedRun:
    def test_runs_the_command_directly_and_exits_with_its_status(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        foreground["exit_code"] = 3

        assert _run(_args("echo", "hi", no_sandbox=True, no_patch=True)) == 3

        assert foreground["cmd"] == ["echo", "hi"]
        assert foreground["interrupt_cleanup_cmd"] is None

    def test_a_command_killed_by_a_signal_exits_with_the_shell_status(self, host: _Host) -> None:
        program = host.bin_dir / "killed"
        program.write_text("#!/bin/sh\nkill -TERM $$\n", encoding="utf-8")
        program.chmod(0o755)

        assert _run(_args("killed", no_sandbox=True)) == 128 + signal.SIGTERM

    def test_an_interrupt_exits_130(self, host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
        def interrupted(cmd: list[str], **_kwargs: object) -> int:
            raise KeyboardInterrupt

        monkeypatch.setattr(run_command, "run_foreground", interrupted)

        assert _run(_args("echo", "hi", no_sandbox=True)) == 130

    def test_an_explicit_swap_limit_wraps_the_command_in_a_scope(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("systemd-run")

        _run(_args("echo", "hi", no_sandbox=True, swap="2G", no_memory_limit=True))

        cmd = _cmd(foreground)
        assert _properties(cmd) == ["MemorySwapMax=2G", "Delegate=yes"]
        assert cmd[-2:] == ["echo", "hi"]
        cleanup = foreground["interrupt_cleanup_cmd"]
        assert isinstance(cleanup, list)
        assert cleanup[:4] == ["systemctl", "--user", "--no-block", "stop"]

    @pytest.mark.parametrize(
        ("alias", "expected"),
        [
            ("claude --dangerously-skip-permissions", ["claude", "--dangerously-skip-permissions"]),
            ("agent", ["agent"]),
        ],
    )
    def test_an_alias_replaces_the_command_name(
        self, host: _Host, foreground: dict[str, object], alias: str, expected: list[str]
    ) -> None:
        host.config(f'[run.claude]\nalias = "{alias}"\n')

        _run(_args("claude", "--some-arg", no_sandbox=True))

        assert foreground["cmd"] == [*expected, "--some-arg"]

    @pytest.mark.parametrize(("executable", "exit_code"), [(None, 127), (False, 126)])
    def test_a_command_that_cannot_start_exits_with_the_shell_status(
        self,
        host: _Host,
        capsys: pytest.CaptureFixture[str],
        executable: bool | None,
        exit_code: int,
    ) -> None:
        program = "agm-test-no-such-program"
        if executable is not None:
            script = host.work / "tool"
            script.write_text("#!/bin/sh\n", encoding="utf-8")
            script.chmod(0o644)
            program = str(script)
        host.config("[run]\npty = false\n")

        assert _run(_args(program, no_sandbox=True)) == exit_code

        err = capsys.readouterr().err
        assert Path(program).name in err.splitlines()[-1]
        assert "Traceback" not in err


class TestRunErrors:
    def test_an_empty_command_exits_1(
        self, host: _Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _run(_args("--")) == 1
        assert capsys.readouterr().err != ""

    def test_missing_srt_exits_1(self, host: _Host, capsys: pytest.CaptureFixture[str]) -> None:
        host.sandbox_settings()

        assert _run(_unlimited("echo", "hi")) == 1
        assert capsys.readouterr().err != ""

    def test_missing_settings_exit_1(self, host: _Host, capsys: pytest.CaptureFixture[str]) -> None:
        host.install("srt")

        assert _run(_unlimited("echo", "hi")) == 1
        assert "default.json" in capsys.readouterr().err

    def test_a_missing_explicit_settings_file_exits_1_naming_it(
        self, host: _Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt")
        missing = host.work / "missing.json"

        assert _run(_unlimited("echo", "hi", settings_file=str(missing))) == 1
        assert "missing.json" in capsys.readouterr().err

    def test_an_invalid_memory_limit_exits_1_naming_it(
        self, host: _Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _run(_args("echo", "hi", no_sandbox=True, memory="not-a-valid-limit")) == 1
        assert "not-a-valid-limit" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "content",
        [b"{not valid json", b"\xff", b'["not", "an object"]', b"null"],
        ids=["json", "utf-8", "array", "null"],
    )
    def test_a_malformed_settings_file_exits_1_without_a_traceback(
        self, host: _Host, capsys: pytest.CaptureFixture[str], content: bytes
    ) -> None:
        """Regression: undecodable text was an invalid settings path, a non-object no settings."""
        host.install("srt")
        host.sandbox_settings(content)

        assert _run(_unlimited("echo", "hi")) == 1
        err = capsys.readouterr().err
        assert "failed to load" in err
        assert "default.json" in err
        assert "Traceback" not in err

    @pytest.mark.parametrize(
        ("section", "key", "value"),
        [
            (None, "network", []),
            (None, "filesystem", None),
            (None, "enableWeakerNestedSandbox", "yes"),
            (None, "mandatoryDenySearchDepth", 0),
            (None, "ignoreViolations", {"git": "/tmp"}),
            (None, "allowPty", None),
            ("network", "allowedDomains", "example.com"),
            ("network", "allowedDomains", ["ok.example.com", 3]),
            ("network", "allowedDomains", ["https://example.com"]),
            ("network", "allowedDomains", ["*.com"]),
            ("network", "allowedDomains", ["*"]),
            ("network", "allowedDomains", ["example.com:0"]),
            ("network", "deniedDomains", ["example.com/path"]),
            ("network", "allowAllUnixSockets", 1),
            ("network", "httpProxyPort", True),
            ("network", "httpProxyPort", 70000),
            ("network", "mitmProxy", {"socketPath": 1}),
            ("network", "mitmProxy", {"socketPath": "/run/m.sock", "domains": []}),
            ("filesystem", "denyRead", "~/.ssh"),
            ("filesystem", "denyWrite", [""]),
            ("filesystem", "allowWrite", [{"path": "/tmp"}]),
        ],
    )
    def test_a_bad_value_of_a_known_setting_stops_the_run(
        self,
        host: _Host,
        foreground: dict[str, object],
        capsys: pytest.CaptureFixture[str],
        section: str | None,
        key: str,
        value: object,
    ) -> None:
        """`srt` may run a command without any of the rules of a file it finds invalid."""
        host.install("srt")
        host.sandbox_settings(MINIMAL_SETTINGS_JSON)
        (host.work / ".sandbox").mkdir()
        (host.work / ".sandbox" / "echo.json").write_text(
            json.dumps({key: value} if section is None else {section: {key: value}}),
            encoding="utf-8",
        )

        assert _run(_unlimited("echo", "hi")) == 1

        err = capsys.readouterr().err
        assert "echo.json" in err
        assert (key if section is None else f"{section}.{key}") in err
        assert foreground == {}

    def test_every_bad_setting_of_a_file_is_reported_at_once(
        self, host: _Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt")
        host.sandbox_settings('{"network": {"allowedDomains": 1}, "filesystem": {"denyRead": 2}}')

        assert _run(_unlimited("echo", "hi")) == 1

        err = capsys.readouterr().err
        assert "network.allowedDomains" in err
        assert "filesystem.denyRead" in err

    def test_settings_without_a_required_list_stop_the_run(
        self, host: _Host, foreground: dict[str, object], capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt")
        host.sandbox_settings(
            json.dumps(
                {
                    "network": {"allowedDomains": [], "deniedDomains": []},
                    "filesystem": {"denyReads": ["~/.ssh"], "allowWrite": []},
                }
            )
        )

        assert _run(_unlimited("echo", "hi")) == 1

        err = capsys.readouterr().err
        assert "filesystem.denyRead" in err
        assert "filesystem.denyWrite" in err
        assert "network" not in err
        assert "default.json" in err
        assert foreground == {}

    @pytest.mark.parametrize(
        ("settings", "missing"),
        [
            ({"ripgrep": {"args": ["--hidden"]}}, "ripgrep.command"),
            (
                {"network": {"mitmProxy": {"socketPath": "/run/m.sock"}}},
                "network.mitmProxy.domains",
            ),
        ],
    )
    def test_an_optional_section_without_its_required_key_stops_the_run(
        self,
        host: _Host,
        foreground: dict[str, object],
        capsys: pytest.CaptureFixture[str],
        settings: dict[str, object],
        missing: str,
    ) -> None:
        host.install("srt")
        host.sandbox_settings(json.dumps(complete_settings(settings)))

        assert _run(_unlimited("echo", "hi")) == 1

        assert missing in capsys.readouterr().err
        assert foreground == {}

    def test_a_misspelled_required_key_is_named_in_the_error(
        self, host: _Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt")
        host.sandbox_settings(
            json.dumps(
                {
                    "network": MINIMAL_SETTINGS["network"],
                    "filesystem": {"denyReed": [], "allowWrite": [], "denyWrite": []},
                }
            )
        )

        assert _run(_unlimited("echo", "hi")) == 1

        assert "filesystem.denyReed" in capsys.readouterr().err

    def test_the_project_patch_keeps_literal_path_entries(
        self, host: _Host, foreground: dict[str, object]
    ) -> None:
        host.install("srt")
        project = host.work.parent / "project"
        (project / "repo").mkdir(parents=True)
        os.environ["PROJ_DIR"] = str(project)
        entry = {"path": "/data/[x]", "literal": True}
        host.sandbox_settings(
            json.dumps(complete_settings({"filesystem": {"allowWrite": [entry]}}))
        )

        assert _run(_unlimited("echo", "hi")) == 0

        settings = foreground["settings"]
        assert isinstance(settings, dict)
        allow_write = settings["filesystem"]["allowWrite"]
        assert entry in allow_write
        assert str(project / "notes") in allow_write

    def test_the_layers_may_each_set_a_part_of_the_required_lists(
        self, host: _Host, foreground: dict[str, object], capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt")
        host.sandbox_settings(json.dumps({"network": MINIMAL_SETTINGS["network"]}))
        (host.work / ".sandbox").mkdir()
        (host.work / ".sandbox" / "default.json").write_text(
            json.dumps({"filesystem": MINIMAL_SETTINGS["filesystem"]}), encoding="utf-8"
        )

        assert _run(_unlimited("echo", "hi")) == 0

        assert foreground["settings"] == MINIMAL_SETTINGS
        assert capsys.readouterr().err == ""

    def test_an_unknown_setting_is_passed_on_with_a_warning(
        self, host: _Host, foreground: dict[str, object], capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt")
        settings = {
            **MINIMAL_SETTINGS,
            "futureRule": 1,
            "network": {"allowedDomains": [], "deniedDomains": [], "strictAllowList": True},
        }
        host.sandbox_settings(json.dumps(settings))

        assert _run(_unlimited("echo", "hi")) == 0

        warnings = capsys.readouterr().err.splitlines()
        assert len(warnings) == 2
        assert all(line.startswith("warning: ") and "default.json" in line for line in warnings)
        assert any("futureRule" in line for line in warnings)
        assert any(
            "network.strictAllowList" in line and "'strictAllowlist'" in line for line in warnings
        )
        assert foreground["settings"] == settings

    def test_settings_of_every_known_kind_pass_without_a_warning(
        self, host: _Host, foreground: dict[str, object], capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt")
        settings = {
            "network": {
                "allowedDomains": [
                    "localhost",
                    "example.com",
                    "*.example.com",
                    "example.com:8443",
                    "[2001:db8::1]:443",
                ],
                "deniedDomains": ["*", "bad.example.com"],
                "allowUnixSockets": ["/run/a.sock"],
                "httpProxyPort": 8080,
                "allowLocalPorts": [3000],
                "mitmProxy": {"socketPath": "/run/m.sock", "domains": ["example.com"]},
            },
            "filesystem": {
                "denyRead": ["~/.ssh", {"path": "/a[b]", "literal": True}],
                "allowWrite": ["."],
                "denyWrite": [],
                "allowGitConfig": False,
            },
            "ignoreViolations": {"*": ["/usr/bin"]},
            "mandatoryDenySearchDepth": 5,
            "ripgrep": {"command": "rg", "args": ["--hidden"]},
            "seccomp": {"applyPath": "/opt/apply"},
        }
        host.sandbox_settings(json.dumps(settings))

        assert _run(_unlimited("echo", "hi")) == 0

        assert capsys.readouterr().err == ""
        assert foreground["settings"] == settings

    def test_a_limit_without_systemd_run_exits_1(
        self, host: _Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _run(_args("echo", "hi", no_sandbox=True, memory="10G")) == 1
        assert "--no-memory-limit" in capsys.readouterr().err


def _dry_run_command(out: str) -> list[str]:
    """The argv of the one `dry-run: command [...]:` line in *out*."""
    (line,) = [line for line in out.splitlines() if line.startswith("dry-run: command [")]
    tokens = shlex.split(line.split("]: ", 1)[1].removeprefix("(").removesuffix(")"))
    return tokens[tokens.index("&&") + 1 :] if "&&" in tokens else tokens


class TestRunDryRun:
    @pytest.fixture(autouse=True)
    def _dry_run(self, host: _Host) -> None:
        dry_run.set_enabled(True)

    def test_unsandboxed_prints_the_command_without_running_it(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run_command.run(_args("mycommand", "arg", no_sandbox=True))

        out = capsys.readouterr().out
        assert _dry_run_command(out) == ["mycommand", "arg"]
        assert "dry-run:   memory limit: disabled" in out.splitlines()
        assert "dry-run:   swap limit: disabled" in out.splitlines()

    def test_sandboxed_prints_the_srt_command(
        self, host: _Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt")

        run_command.run(_unlimited("echo", "hi"))

        out = capsys.readouterr().out
        assert "dry-run: sandbox configuration" in out.splitlines()
        assert "dry-run:   settings source: merged" in out.splitlines()
        assert _dry_run_command(out) == [
            "srt",
            "--settings",
            "<dry-run-settings>",
            "--",
            "echo",
            "hi",
        ]

    def test_an_alias_target_selects_the_sandbox_profile(
        self, host: _Host, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host.install("srt")
        agm_home = host.work.parent / "agm-home"
        (agm_home / "sandbox").mkdir(parents=True)
        (agm_home / "config.toml").write_text('[run.myagent]\nalias = "claude"\n')
        (agm_home / "sandbox" / "claude.json").write_text("{}", encoding="utf-8")
        os.environ["AGM_HOME"] = str(agm_home)
        monkeypatch.setattr(run_command.os, "isatty", lambda _fd: True)

        run_command.run(_unlimited("myagent", "--some-arg"))

        out = capsys.readouterr().out
        assert "claude.json" in out
        assert "myagent.json" not in out
        assert _dry_run_command(out)[-6:] == [
            sys.executable,
            "-m",
            "agnette.sandbox.pty",
            "--",
            "claude",
            "--some-arg",
        ]

    def test_an_invalid_memory_limit_fails_before_printing(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _run(_args("echo", "hi", no_sandbox=True, memory="not-a-valid-limit")) == 1

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "not-a-valid-limit" in captured.err

    def test_missing_srt_fails_after_printing_the_configuration(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _run(_unlimited("echo", "hi")) == 1

        captured = capsys.readouterr()
        assert "dry-run: run configuration" in captured.out.splitlines()
        assert "dry-run: sandbox configuration" in captured.out.splitlines()
        assert captured.err != ""

    @pytest.mark.parametrize(("no_patch", "patch_path"), [(False, "."), (True, "disabled")])
    def test_shows_the_project_patch_target(
        self, host: _Host, capsys: pytest.CaptureFixture[str], no_patch: bool, patch_path: str
    ) -> None:
        host.install("srt")
        os.environ["PROJ_DIR"] = str(host.work)

        run_command.run(_unlimited("echo", "hi", no_patch=no_patch))

        out = capsys.readouterr().out.splitlines()
        assert f"dry-run:   patch proj dir path: {patch_path}" in out
        assert f"dry-run:   patch proj dir: {'disabled' if no_patch else 'enabled'}" in out

    def test_a_sandboxed_limit_combines_the_scope_and_srt_in_one_command(
        self, host: _Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt", "systemd-run")

        run_command.run(_args("echo", "hi", memory="4G", no_swap_limit=True))

        cmd = _dry_run_command(capsys.readouterr().out)
        assert cmd[0] == "systemd-run"
        assert _properties(cmd) == ["MemoryMax=4G", "Delegate=yes"]
        assert cmd[-6:] == ["srt", "--settings", "<dry-run-settings>", "--", "echo", "hi"]

    @pytest.mark.parametrize(
        ("memory", "swap", "properties"),
        [
            ("10G", None, ["MemoryMax=10G"]),
            (None, "2G", ["MemorySwapMax=2G"]),
            (" Unlimited ", "UNLIMITED", ["MemoryMax=infinity", "MemorySwapMax=infinity"]),
            ("20G 512M", "50%", ["MemoryMax=20G 512M", "MemorySwapMax=50%"]),
        ],
    )
    def test_unsandboxed_limits_wrap_the_command_in_a_scope(
        self,
        host: _Host,
        capsys: pytest.CaptureFixture[str],
        memory: str | None,
        swap: str | None,
        properties: list[str],
    ) -> None:
        host.install("systemd-run")

        run_command.run(
            _args(
                "echo",
                "hi",
                no_sandbox=True,
                memory=memory,
                swap=swap,
                no_memory_limit=memory is None,
                no_swap_limit=swap is None,
            )
        )

        out = capsys.readouterr().out
        cmd = _dry_run_command(out)
        assert _properties(cmd) == [*properties, "Delegate=yes"]
        assert cmd[-2:] == ["echo", "hi"]
        if memory is not None:
            # The detail line shows the value as given; the argv carries the normalized one.
            assert f"dry-run:   memory limit: {memory}" in out.splitlines()

    def test_an_explicit_settings_file_is_shown(
        self, host: _Host, capsys: pytest.CaptureFixture[str]
    ) -> None:
        host.install("srt")
        settings_file = host.work / "custom.json"
        settings_file.write_text("{}", encoding="utf-8")

        run_command.run(_unlimited("echo", "hi", settings_file=str(settings_file)))

        out = capsys.readouterr().out.splitlines()
        assert "dry-run:   settings source: explicit" in out
        assert "dry-run:   settings candidates: custom.json" in out


def test_a_wrong_typed_run_setting_is_an_error_naming_its_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    config_file = home / ".agm" / "config.toml"
    config_file.write_text("[run]\nmemory = 4096\n")
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(run_command.Path, "cwd", staticmethod(lambda: tmp_path / "work"))
    monkeypatch.setattr(os, "environ", {"HOME": str(home), "PATH": "/bin"})
    monkeypatch.setattr(
        run_command, "run_foreground", lambda *_a, **_k: pytest.fail("ran the command")
    )

    with pytest.raises(SystemExit) as exc_info:
        run_command.run(
            RunArgs(
                run_command=["echo", "hi"],
                no_sandbox=True,
                no_patch=False,
                memory=None,
                swap=None,
                no_memory_limit=False,
                no_swap_limit=False,
                settings_file=None,
            )
        )

    err = capsys.readouterr().err
    assert exc_info.value.code == 1
    assert "run.memory" in err
    assert str(config_file) in err
