"""tmux sessions: `agm tmux open`/`close` and the session primitives workspaces share.

Every command runs a real process, the fake ``tmux`` that logs its arguments.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from agnette.agm.tmux.layout import layout_for_window
from agnette.agm.tmux.session import (
    create_tmux_session,
    focus_tmux_session,
    queue_command_in_session,
    require_session_absent,
    session_running,
)
from agnette.core import dry_run
from tests._agm_helpers import invoke_agm
from tests._dry_run_helpers import unplanned_lines
from tests._timeouts import DEADLOCK_TIMEOUT
from tests._tmux_helpers import logged_tmux_commands, running_tmux_sessions, use_fake_tmux


@pytest.fixture(autouse=True)
def cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "work"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


def _commands(log: Path) -> list[list[str]]:
    """Return the logged argument lists, without the queries, which change nothing."""
    commands = [shlex.split(line) for line in logged_tmux_commands(log)]
    return [command for command in commands if command[0] != "display-message"]


def _planned(stdout: str) -> list[list[str]]:
    """Return the ``tmux`` argument lists a dry run printed; it must print only planned lines."""
    assert unplanned_lines(stdout) == []
    # A command in a directory reads `(cd DIR && tmux ...)`; its `)` is no argument.
    commands = re.findall(r"^dry-run: \(cd \S+ && tmux (.*)\)$", stdout, re.MULTILINE)
    return [shlex.split(command) for command in commands]


class TestOpen:
    @pytest.mark.parametrize(("options", "panes"), [([], 4), (["-n", "1"], 1), (["-n", "3"], 3)])
    def test_detached_session_is_split_laid_out_and_focused_on_its_first_pane(
        self,
        tmp_path: Path,
        cwd: Path,
        monkeypatch: pytest.MonkeyPatch,
        options: list[str],
        panes: int,
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch)
        # Detaching leaves the client alone inside tmux too.
        monkeypatch.setenv("TMUX", "/run/tmux.sock")

        result = invoke_agm("tmux", "open", "--detach", *options, "work")

        assert result.exit_code == 0
        assert "work" in result.stdout
        assert _commands(log) == [
            ["new-session", "-dP", "-F", "#{session_name}", "-c", str(cwd), "-s", "work"],
            *[["split-window", "-d", "-h", "-t", "@0", "-c", str(cwd)]] * (panes - 1),
            ["select-layout", "-t", "@0", layout_for_window(panes, 200, 50)],
            ["select-pane", "-t", "%17"],
        ]

    def test_without_a_name_tmux_names_the_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch)

        assert invoke_agm("tmux", "open", "--detach").exit_code == 0

        assert "-s" not in _commands(log)[0]
        assert running_tmux_sessions(log) == ["0"]

    def test_inside_tmux_the_client_switches_to_the_new_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch)
        monkeypatch.setenv("TMUX", "/run/tmux.sock")

        assert invoke_agm("tmux", "open", "-n", "1", "work").exit_code == 0

        assert running_tmux_sessions(log) == ["work"]
        assert _commands(log)[-1] == ["switch-client", "-t", "work"]

    def test_a_failed_switch_is_the_exit_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_fake_tmux(tmp_path, monkeypatch, failing="switch-client")
        monkeypatch.setenv("TMUX", "/run/tmux.sock")

        assert invoke_agm("tmux", "open", "-n", "1", "work").exit_code == 3

    def test_outside_tmux_one_attached_command_creates_every_pane(
        self, tmp_path: Path, cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch, failing="run-shell")

        result = invoke_agm("tmux", "open", "-n", "3", "work")

        assert result.exit_code == 3  # That of tmux.
        [command] = _commands(log)
        split = [";", "split-window", "-d", "-h", "-c", str(cwd)]
        opened = ["new-session", "-c", str(cwd), "-s", "work", *split, *split, ";", "run-shell"]
        assert command[: len(opened)] == opened
        assert command[len(opened) :][-3:] == ["tmux", "layout", "3"]

    @pytest.mark.parametrize(
        ("failing", "never_run"),
        [
            ("new-session", "display-message"),
            ("display-message", "split-window"),
            ("split-window", "select-layout"),
            ("select-layout", "select-pane"),
            ("select-pane", "switch-client"),
        ],
    )
    def test_a_failing_step_ends_the_setup_with_its_status(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
        failing: str,
        never_run: str,
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch, failing=failing)
        monkeypatch.setenv("TMUX", "/run/tmux.sock")

        with pytest.raises(SystemExit) as exc_info:
            create_tmux_session(detach=False, pane_count="2", session_name="work")

        assert exc_info.value.code == 3
        captured = capfd.readouterr()
        assert "tmux-out" in captured.out
        assert "tmux-err" in captured.err
        assert f"tmux {failing}" in captured.err
        assert not any(line.startswith(never_run) for line in logged_tmux_commands(log))

    @pytest.mark.parametrize("command", ["open", "layout"])
    @pytest.mark.parametrize("count", ["0", "-1", "abc", "1.5", "", " 4", "4a", "²"])
    def test_a_pane_count_that_is_no_positive_integer_is_a_usage_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, count: str
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch)

        argv = ["open", f"--num-panes={count}"] if command == "open" else ["layout", "--", count]
        result = invoke_agm("tmux", *argv)

        assert result.exit_code == 1
        assert f"'{count}'" in result.stderr
        assert f"agm tmux {command}" in result.stderr
        assert logged_tmux_commands(log) == []


class TestOpenDryRun:
    @pytest.mark.parametrize(
        ("options", "inside_tmux", "switches"),
        [(["--detach"], False, False), (["--detach"], True, False), ([], True, True)],
    )
    def test_plans_the_steps_of_a_detached_session(
        self,
        tmp_path: Path,
        cwd: Path,
        monkeypatch: pytest.MonkeyPatch,
        options: list[str],
        inside_tmux: bool,
        switches: bool,
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch)
        if inside_tmux:
            monkeypatch.setenv("TMUX", "/run/tmux.sock")

        result = invoke_agm("tmux", "open", *options, "-n", "3", "--dry-run", "work")

        assert result.exit_code == 0
        assert _planned(result.stdout) == [
            ["new-session", "-dP", "-F", "#{session_name}", "-c", str(cwd), "-s", "work"],
            *[["split-window", "-d", "-h", "-t", "work:^", "-c", str(cwd)]] * 2,
            ["select-pane", "-t", "work:^.{top-left}"],
            *([["switch-client", "-t", "work"]] if switches else []),
        ]
        assert logged_tmux_commands(log) == []

    def test_plans_the_very_command_that_attaches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch, failing="run-shell")

        planned = _planned(invoke_agm("tmux", "open", "-n", "2", "--dry-run", "work").stdout)

        assert logged_tmux_commands(log) == []
        invoke_agm("tmux", "open", "-n", "2", "work")
        [command] = logged_tmux_commands(log)
        assert [" ".join(args) for args in planned] == [command]


@pytest.mark.parametrize("detach", [False, True])
@pytest.mark.parametrize("planned", [False, True])
def test_a_shell_command_runs_in_every_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    detach: bool,
    planned: bool,
) -> None:
    log = use_fake_tmux(tmp_path, monkeypatch, failing="run-shell")
    dry_run.set_enabled(planned)

    try:
        create_tmux_session(
            detach=detach, pane_count="3", session_name="work", shell_command="/bin/my-shell"
        )
    except SystemExit:
        assert not detach and not planned

    commands = _planned(capsys.readouterr().out) if planned else _commands(log)
    args = [arg for command in commands for arg in [*command, ";"]]
    endings = [args[i - 1] for i, arg in enumerate(args) if arg == ";"]
    assert endings.count("/bin/my-shell") == 3


class TestSessionEnvironment:
    """Only variables a shell may assign, and not terminal or session ones, are pinned."""

    @pytest.mark.parametrize(
        ("name", "pinned"),
        [
            ("MY_CUSTOM", True),
            ("PATH", True),
            ("TMUXSOMETHING", True),
            ("SSHKEY", True),
            ("TMUX_PANE", False),
            ("TERM_PROGRAM", False),
            ("SSH_AUTH_SOCK", False),
            ("DBUS_SESSION_BUS_ADDRESS", False),
            ("XDG_RUNTIME_DIR", False),
            ("TMUX", False),
            ("1VAR", False),
            ("MY-VAR", False),
        ],
    )
    def test_variable_is_pinned_only_when_safe_and_not_session_scoped(
        self, capsys: pytest.CaptureFixture[str], name: str, pinned: bool
    ) -> None:
        dry_run.set_enabled(True)

        create_tmux_session(
            detach=True,
            pane_count="1",
            session_name="s",
            env={name: "value with spaces", "KEEP": "1"},
        )

        new_session = _planned(capsys.readouterr().out)[0]
        pins = [new_session[i + 1] for i, arg in enumerate(new_session) if arg == "-e"]
        assert pins == ([f"{name}=value with spaces"] if pinned else []) + ["KEEP=1"]

    def test_the_inherited_environment_is_not_pinned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch)
        monkeypatch.setenv("MY_CUSTOM_VAR", "value123")

        invoke_agm("tmux", "open", "--detach", "work")

        assert "-e" not in _commands(log)[0]


class TestClose:
    def test_closes_only_the_named_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch, running=["work/feature", "work", "other"])

        result = invoke_agm("tmux", "close", "work")

        assert result.exit_code == 0
        assert "work" in result.stdout
        assert running_tmux_sessions(log) == ["work/feature", "other"]

    def test_a_session_that_is_not_running_is_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """tmux itself would pick a session whose name only starts with the given one."""
        log = use_fake_tmux(tmp_path, monkeypatch, running=["work/feature"])

        result = invoke_agm("tmux", "close", "work")

        assert result.exit_code == 1
        assert result.stdout == ""
        assert "'work'" in result.stderr
        assert running_tmux_sessions(log) == ["work/feature"]

    def test_dry_run_plans_the_kill(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch, running=["work"])

        result = invoke_agm("tmux", "close", "--dry-run", "work")

        assert result.exit_code == 0
        assert _planned(result.stdout) == [["kill-session", "-t", "=work"]]
        assert running_tmux_sessions(log) == ["work"]


class TestFocus:
    @pytest.mark.parametrize(
        ("inside_tmux", "command"), [(False, "attach-session"), (True, "switch-client")]
    )
    @pytest.mark.parametrize("planned", [False, True])
    def test_attaches_outside_tmux_and_switches_inside(
        self,
        tmp_path: Path,
        cwd: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        inside_tmux: bool,
        command: str,
        planned: bool,
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch)
        if inside_tmux:
            monkeypatch.setenv("TMUX", "/run/tmux.sock")
        dry_run.set_enabled(planned)

        assert focus_tmux_session(session_name="work", cwd=cwd) == 0

        assert _planned(capsys.readouterr().out) == ([[command, "-t", "work"]] if planned else [])
        assert _commands(log) == ([] if planned else [[command, "-t", "work"]])


class TestQueueCommand:
    def test_the_first_pane_gets_the_command_quoted_for_its_shell(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        marker = tmp_path / "injected"
        arguments = [
            "hello world",
            "single'quote",
            'double"quote',
            "",
            "line one\nline two",
            "$HOME",
            f"$(touch {marker})",
            f"`touch {marker}`",
            f"; touch {marker}",
            f"> {marker}",
            "*?[a-z]",
            "left | right && next & last",
        ]
        script = "import json, sys; print(json.dumps(sys.argv[1:]))"
        dry_run.set_enabled(True)

        queue_command_in_session(
            session_name="work", command=[sys.executable, "-I", "-c", script, *arguments]
        )

        *_, target, shell_command, _enter = shlex.split(capsys.readouterr().out)
        assert target == "work:^.{top-left}"
        result = subprocess.run(
            ["/bin/sh", "-c", shell_command],
            capture_output=True,
            text=True,
            timeout=DEADLOCK_TIMEOUT,
            check=True,
        )
        assert json.loads(result.stdout) == arguments
        assert not marker.exists()

    def test_the_command_reaches_a_live_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch)

        queue_command_in_session(session_name="work", command=["true", "a b"])

        assert logged_tmux_commands(log) == ["send-keys -t work:^.{top-left} true 'a b' C-m"]

    def test_a_failure_exits_with_the_status_of_tmux(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        use_fake_tmux(tmp_path, monkeypatch, failing="send-keys")

        with pytest.raises(SystemExit) as exc_info:
            queue_command_in_session(session_name="work", command=["true"])

        assert exc_info.value.code == 3
        assert "tmux send-keys" in capsys.readouterr().err


class TestRequireSessionAbsent:
    @pytest.mark.parametrize("running", [[], ["proj/feature-two"]], ids=["none", "longer-name"])
    def test_passes_unless_a_session_has_exactly_the_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, running: list[str]
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch, running=running)

        require_session_absent(session_name="proj/feature")

        assert len(logged_tmux_commands(log)) == 1
        assert not session_running("proj/feature", env=dict(os.environ))

    @pytest.mark.parametrize(
        ("inside_tmux", "focus"), [(False, "attach-session"), (True, "switch-client")]
    )
    def test_exits_for_a_running_session_saying_how_to_focus_it(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        inside_tmux: bool,
        focus: str,
    ) -> None:
        use_fake_tmux(tmp_path, monkeypatch, running=["proj/feature"])
        if inside_tmux:
            monkeypatch.setenv("TMUX", "/tmp/socket,1,0")

        with pytest.raises(SystemExit) as exc_info:
            require_session_absent(session_name="proj/feature")

        assert exc_info.value.code == 1
        assert f"tmux {focus} -t proj/feature" in capsys.readouterr().err

    def test_dry_run_does_not_consult_tmux(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = use_fake_tmux(tmp_path, monkeypatch, running=["proj/feature"])
        dry_run.set_enabled(True)

        require_session_absent(session_name="proj/feature")

        assert logged_tmux_commands(log) == []


@pytest.mark.parametrize(
    "argv",
    [
        ["open", "work"],
        ["open", "--detach", "work"],
        ["close", "work"],
        ["layout", "4"],
        ["layout", "--window", "@1", "4"],
    ],
)
def test_a_missing_tmux_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    result = invoke_agm("tmux", *argv)

    assert result.exit_code == 1
    assert "tmux" in result.stderr
    assert result.stdout == ""


def test_queueing_a_command_reports_a_missing_tmux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    with pytest.raises(SystemExit) as exc_info:
        queue_command_in_session(session_name="work", command=["true"])

    assert exc_info.value.code == 1
    assert "tmux" in capsys.readouterr().err
    assert not session_running("work", env=dict(os.environ))
