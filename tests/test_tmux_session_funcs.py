"""Tests for agnette.agm.tmux.session — create_tmux_session, queue_command_in_session,
focus_tmux_session, kill_tmux_session, close_tmux_session."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

import agnette.agm.tmux.session as session_module
from agnette.agm.tmux.layout import layout_for_window
from agnette.agm.tmux.session import (
    close_tmux_session,
    create_tmux_session,
    focus_tmux_session,
    kill_tmux_session,
    queue_command_in_session,
    require_session_absent,
    session_exists,
)
from agnette.core import dry_run
from tests._dry_run_helpers import unplanned_lines
from tests._timeouts import DEADLOCK_TIMEOUT
from tests._tmux_helpers import install_fake_tmux, logged_tmux_commands

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_dry_run() -> Generator[None, None, None]:
    """Ensure dry-run state is restored after every test."""
    original = dry_run.enabled()
    yield
    dry_run.set_enabled(original)


def _enable_dry_run() -> None:
    dry_run.set_enabled(True)


# ===========================================================================
# create_tmux_session — dry_run with env vars
# ===========================================================================


class TestCreateTmuxSessionWithEnvArgs:
    """Ensure env var args are included in the tmux command (tmux_env_args.extend path)."""

    def test_detached_dry_run_with_filtered_env_includes_e_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        # Provide an env with a safe variable that passes _filter_env
        result = create_tmux_session(
            detach=True,
            pane_count=None,
            session_name="s",
            cwd=tmp_path,
            env={"MY_CUSTOM_VAR": "value123"},
        )
        out = capsys.readouterr().out
        assert "-e MY_CUSTOM_VAR=value123" in out
        assert result == "s"

    def test_detached_dry_run_with_env_none_does_not_expand_current_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        monkeypatch.setenv("MY_CUSTOM_VAR", "value123")

        result = create_tmux_session(
            detach=True,
            pane_count=None,
            session_name="s",
            cwd=tmp_path,
            env=None,
        )

        out = capsys.readouterr().out
        assert " -e " not in out
        assert "MY_CUSTOM_VAR=value123" not in out
        assert result == "s"


# ===========================================================================
# focus_tmux_session
# ===========================================================================


class TestFocusTmuxSession:
    def test_dry_run_no_tmux_prints_attach_command(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        rc = focus_tmux_session(session_name="mysession", cwd=tmp_path, env={})
        assert rc == 0
        out = capsys.readouterr().out
        assert "attach-session" in out
        assert "mysession" in out

    def test_dry_run_with_tmux_env_prints_switch_command(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        rc = focus_tmux_session(
            session_name="mysession", cwd=tmp_path, env={"TMUX": "/tmp/tmux.sock"}
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "switch-client" in out
        assert "mysession" in out

    def test_live_calls_subprocess(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        class FakeResult:
            returncode = 0

        def fake_run(cmd: list[str], **kwargs: Any) -> FakeResult:
            calls.append(cmd)
            return FakeResult()

        # focus_tmux_session uses subprocess.run directly: interactive TTY takeover
        monkeypatch.setattr(session_module.subprocess, "run", fake_run)
        rc = focus_tmux_session(session_name="s1", cwd=tmp_path, env={})
        assert rc == 0
        assert calls[0][0] == "tmux"
        assert "attach-session" in calls[0]

    def test_live_switch_client_when_tmux_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        class FakeResult:
            returncode = 0

        def fake_run(cmd: list[str], **kwargs: Any) -> FakeResult:
            calls.append(cmd)
            return FakeResult()

        # focus_tmux_session uses subprocess.run directly: interactive TTY takeover
        monkeypatch.setattr(session_module.subprocess, "run", fake_run)
        rc = focus_tmux_session(session_name="s1", cwd=tmp_path, env={"TMUX": "/run/tmux.sock"})
        assert rc == 0
        assert "switch-client" in calls[0]


# ===========================================================================
# kill_tmux_session
# ===========================================================================


class TestKillTmuxSession:
    def test_dry_run_prints_kill_command(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        rc = kill_tmux_session(session_name="to-kill", cwd=tmp_path, env={})
        assert rc == 0
        out = capsys.readouterr().out
        assert "kill-session" in out
        assert "to-kill" in out

    def test_live_calls_subprocess(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def fake_foreground(cmd: list[str], **kwargs: Any) -> int:
            calls.append(cmd)
            return 0

        monkeypatch.setattr(session_module, "run_foreground", fake_foreground)
        rc = kill_tmux_session(session_name="to-kill", cwd=tmp_path, env={})
        assert rc == 0
        assert calls[0] == ["tmux", "kill-session", "-t", "=to-kill"]

    def test_live_returns_nonzero_returncode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(session_module, "run_foreground", lambda *a, **kw: 2)
        rc = kill_tmux_session(session_name="bad", cwd=tmp_path, env={})
        assert rc == 2

    def test_uses_os_environ_when_env_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[dict[str, Any]] = []

        def fake_foreground(cmd: list[str], **kwargs: Any) -> int:
            calls.append(kwargs)
            return 0

        monkeypatch.setattr(session_module, "run_foreground", fake_foreground)
        monkeypatch.setenv("AGM_TEST_TMUX_ENV", "inherited")
        kill_tmux_session(session_name="s", cwd=tmp_path)
        assert calls[0]["env"]["AGM_TEST_TMUX_ENV"] == "inherited"

    def test_uses_cwd_when_not_provided(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        calls: list[dict[str, Any]] = []

        def fake_foreground(cmd: list[str], **kwargs: Any) -> int:
            calls.append(kwargs)
            return 0

        monkeypatch.setattr(session_module, "run_foreground", fake_foreground)
        monkeypatch.setattr(session_module.Path, "cwd", staticmethod(lambda: tmp_path))
        kill_tmux_session(session_name="s", env={})
        assert calls[0]["cwd"] == tmp_path


# ===========================================================================
# close_tmux_session
# ===========================================================================


class TestCloseTmuxSession:
    def test_prints_closed_message_on_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(session_module, "run_foreground", lambda *a, **kw: 0)
        close_tmux_session(session_name="myses", cwd=tmp_path, env={})
        assert "myses" in capsys.readouterr().out

    def test_raises_system_exit_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(session_module, "run_foreground", lambda *a, **kw: 3)
        with pytest.raises(SystemExit) as exc_info:
            close_tmux_session(session_name="myses", cwd=tmp_path, env={})
        assert exc_info.value.code == 3
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "myses" in captured.err

    def test_dry_run_prints_kill_command(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        close_tmux_session(session_name="dryses", cwd=tmp_path, env={})
        out = capsys.readouterr().out
        assert "kill-session" in out
        assert unplanned_lines(out) == []


# ===========================================================================
# queue_command_in_session
# ===========================================================================


class TestQueueCommandInSession:
    def test_dry_run_prints_send_keys(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        queue_command_in_session(
            session_name="myses",
            command=["echo", "hello"],
            cwd=tmp_path,
            env={},
        )
        out = capsys.readouterr().out
        assert "send-keys" in out
        assert "myses" in out

    def test_live_calls_subprocess(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def fake_foreground(cmd: list[str], **kwargs: Any) -> int:
            calls.append(cmd)
            return 0

        monkeypatch.setattr(session_module, "run_foreground", fake_foreground)
        queue_command_in_session(
            session_name="s1",
            command=["agm", "setup"],
            cwd=tmp_path,
            env={},
        )
        assert "send-keys" in calls[0]
        assert "s1:^.{top-left}" in calls[0]

    def test_live_raises_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(session_module, "run_foreground", lambda *a, **kw: 5)
        with pytest.raises(SystemExit) as exc_info:
            queue_command_in_session(
                session_name="s1",
                command=["agm", "setup"],
                cwd=tmp_path,
                env={},
            )
        assert exc_info.value.code == 5
        assert "tmux send-keys" in capsys.readouterr().err

    def test_command_is_shell_quoted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def fake_foreground(cmd: list[str], **kwargs: Any) -> int:
            calls.append(cmd)
            return 0

        monkeypatch.setattr(session_module, "run_foreground", fake_foreground)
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
        command = [
            sys.executable,
            "-I",
            "-c",
            "import json, sys; print(json.dumps(sys.argv[1:]))",
            *arguments,
        ]
        queue_command_in_session(
            session_name="s1",
            command=command,
            cwd=tmp_path,
            env={},
        )

        assert calls == [["tmux", "send-keys", "-t", "s1:^.{top-left}", shlex.join(command), "C-m"]]
        shell_command = calls[0][4]
        assert shlex.split(shell_command) == command
        result = subprocess.run(
            ["/bin/sh", "-c", shell_command],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=DEADLOCK_TIMEOUT,
        )
        assert result.returncode == 0
        assert json.loads(result.stdout) == arguments
        assert not marker.exists()


# ===========================================================================
# create_tmux_session — dry_run paths
# ===========================================================================


class TestCreateTmuxSessionDryRun:
    def test_detached_dry_run_returns_session_name(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        result = create_tmux_session(
            detach=True,
            pane_count=None,
            session_name="mysession",
            cwd=tmp_path,
            env={},
        )
        assert result == "mysession"
        out = capsys.readouterr().out
        assert "new-session" in out

    def test_detached_dry_run_no_session_name_returns_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        result = create_tmux_session(
            detach=True,
            pane_count=None,
            session_name=None,
            cwd=tmp_path,
            env={},
        )
        assert result == "0"

    def test_detached_dry_run_prints_split_window_for_extra_panes(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        create_tmux_session(
            detach=True,
            pane_count="3",
            session_name="s",
            cwd=tmp_path,
            env={},
        )
        out = capsys.readouterr().out
        assert out.count("split-window") == 2

    def test_detached_dry_run_prints_select_pane(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        create_tmux_session(
            detach=True,
            pane_count=None,
            session_name="s",
            cwd=tmp_path,
            env={},
        )
        out = capsys.readouterr().out
        assert "select-pane" in out

    def test_detached_dry_run_no_switch_client_when_detach_true(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        create_tmux_session(
            detach=True,
            pane_count=None,
            session_name="s",
            cwd=tmp_path,
            env={"TMUX": "/run/tmux.sock"},
        )
        out = capsys.readouterr().out
        # detach=True means create_detached_session=True but switch_to_session=False
        assert "switch-client" not in out

    def test_detached_with_tmux_env_prints_switch_when_not_detach(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """When TMUX env is set and detach=False, switch_to_session=True."""
        _enable_dry_run()
        create_tmux_session(
            detach=False,
            pane_count=None,
            session_name="s",
            cwd=tmp_path,
            env={"TMUX": "/run/tmux.sock"},
        )
        out = capsys.readouterr().out
        assert "switch-client" in out

    def test_attached_dry_run_prints_new_session_returns_none(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        result = create_tmux_session(
            detach=False,
            pane_count=None,
            session_name=None,
            cwd=tmp_path,
            env={},
        )
        assert result is None
        out = capsys.readouterr().out
        assert "new-session" in out

    def test_detached_no_attach_when_detach_true(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """With detach=True and no TMUX, attach-session is NOT printed."""
        _enable_dry_run()
        create_tmux_session(
            detach=True,
            pane_count=None,
            session_name="s",
            cwd=tmp_path,
            env={},
        )
        out = capsys.readouterr().out
        assert "attach-session" not in out

    def test_non_detached_no_tmux_goes_to_non_detached_path(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """With detach=False and no TMUX env, non-detached path is used."""
        _enable_dry_run()
        create_tmux_session(
            detach=False,
            pane_count="1",
            session_name="s",
            cwd=tmp_path,
            env={},
        )
        out = capsys.readouterr().out
        assert "new-session" in out

    def test_attached_dry_run_includes_shell_command_for_each_pane(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _enable_dry_run()
        create_tmux_session(
            detach=False,
            pane_count="3",
            session_name="s",
            cwd=tmp_path,
            env={},
            shell_command="/tmp/agm-shell",
        )

        out = capsys.readouterr().out
        assert out.count("/tmp/agm-shell") == 3
        assert "new-session" in out
        assert out.count("split-window") == 2


# ===========================================================================
# create_tmux_session — live subprocess paths
# ===========================================================================


def _fake_tmux(tmp_path: Path, env: dict[str, str], *, fail: str | None = None) -> Path:
    """Put a logging fake tmux on ``env["PATH"]`` and return its log.

    Its pane ids are ``%17``; a *fail* subcommand prints to both streams and exits 3.
    """
    log = tmp_path / "tmux.log"
    install_fake_tmux(tmp_path / "fake", log, env)
    wrapper = tmp_path / "bin" / "tmux"
    wrapper.parent.mkdir()
    wrapper.write_text(
        "#!/bin/bash\n"
        f'if [[ "$1" == "{fail}" ]]; then echo tmux-out; echo tmux-err >&2; exit 3; fi\n'
        'if [[ "${*: -1}" == "#{pane_id}" ]]; then echo "%17"; exit 0; fi\n'
        f'exec {shlex.quote(str(tmp_path / "fake" / "tmux"))} "$@"\n'
    )
    wrapper.chmod(0o755)
    env["PATH"] = f"{wrapper.parent}{os.pathsep}{env['PATH']}"
    return log


class TestCreateTmuxSessionLive:
    def test_detached_session_is_split_laid_out_and_focused_on_its_first_pane(
        self, tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        log = _fake_tmux(tmp_path, env)

        result = create_tmux_session(
            detach=True, pane_count="4", session_name="mysession", cwd=tmp_path, env=env
        )

        assert result == "mysession"
        commands = [shlex.split(line) for line in logged_tmux_commands(log)]
        assert [command[0] for command in commands if command[0] != "display-message"] == [
            "new-session",
            "split-window",
            "split-window",
            "split-window",
            "select-layout",
            "select-pane",
        ]
        assert all(c[c.index("-t") + 1] == "@0" for c in commands if c[0] == "split-window")
        assert ["select-layout", "-t", "@0", layout_for_window(4, 200, 50)] in commands
        assert ["select-pane", "-t", "%17"] in commands
        assert "mysession" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("failing", "pane_count", "later"),
        [
            ("new-session", "1", "display-message"),
            ("display-message", "1", "select-pane"),
            ("split-window", "2", "select-layout"),
            ("select-layout", "1", "select-pane"),
            ("select-pane", "1", "switch-client"),
        ],
    )
    def test_a_failing_tmux_step_ends_the_session_setup_with_its_status(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capfd: pytest.CaptureFixture[str],
        failing: str,
        pane_count: str,
        later: str,
    ) -> None:
        log = _fake_tmux(tmp_path, env, fail=failing)

        with pytest.raises(SystemExit) as exc_info:
            create_tmux_session(
                detach=True, pane_count=pane_count, session_name="s", cwd=tmp_path, env=env
            )

        assert exc_info.value.code == 3
        captured = capfd.readouterr()
        assert "tmux-out" in captured.out
        assert "tmux-err" in captured.err
        assert f"tmux {failing}" in captured.err
        logged = logged_tmux_commands(log) if log.exists() else []
        assert not any(line.startswith(f"{later} ") for line in logged)

    def test_detached_session_inside_tmux_switches_the_client(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        log = _fake_tmux(tmp_path, env)
        env["TMUX"] = "/run/tmux.sock"

        with pytest.raises(SystemExit) as exc_info:
            create_tmux_session(
                detach=False, pane_count="1", session_name="s1", cwd=tmp_path, env=env
            )

        assert exc_info.value.code == 0
        assert logged_tmux_commands(log)[-1] == "switch-client -t s1"

    def test_attached_session_hands_the_terminal_to_tmux_and_exits_with_its_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        class FakeResult:
            returncode = 7

        def fake_run(cmd: list[str], **kwargs: Any) -> FakeResult:
            calls.append(cmd)
            return FakeResult()

        # Attaching takes over the terminal: tmux runs through subprocess.run directly.
        monkeypatch.setattr(session_module.subprocess, "run", fake_run)
        with pytest.raises(SystemExit) as exc_info:
            create_tmux_session(
                detach=False, pane_count="2", session_name=None, cwd=tmp_path, env={}
            )
        assert exc_info.value.code == 7
        assert calls[0][:2] == ["tmux", "new-session"]
        assert calls[0].count("split-window") == 1
        assert calls[0][-3:-1] == [";", "run-shell"]


# ===========================================================================
# session_exists / require_session_absent
# ===========================================================================


class TestSessionExists:
    """Detecting an already running tmux session."""

    def _record_tmux(self, monkeypatch: pytest.MonkeyPatch, *, returncode: int) -> list[list[str]]:
        calls: list[list[str]] = []

        def _fake_capture(cmd: list[str], **_kwargs: Any) -> tuple[int, str, str]:
            calls.append(cmd)
            return returncode, "", ""

        monkeypatch.setattr(session_module, "run_capture", _fake_capture)
        return calls

    def test_running_session_is_detected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._record_tmux(monkeypatch, returncode=0)

        assert session_exists("proj/feature", cwd=tmp_path, env={}) is True
        assert calls[0][:2] == ["tmux", "has-session"]

    def test_absent_session_is_reported_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._record_tmux(monkeypatch, returncode=1)

        assert session_exists("proj/feature", cwd=tmp_path, env={}) is False

    def test_require_session_absent_passes_when_no_session_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._record_tmux(monkeypatch, returncode=1)

        require_session_absent(session_name="proj/feature", cwd=tmp_path)

    def test_require_session_absent_exits_for_a_running_session(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._record_tmux(monkeypatch, returncode=0)

        with pytest.raises(SystemExit) as exc_info:
            require_session_absent(session_name="proj/feature", cwd=tmp_path, env={})

        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "proj/feature" in err
        assert "attach-session" in err

    def test_require_session_absent_suggests_switching_inside_tmux(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._record_tmux(monkeypatch, returncode=0)

        with pytest.raises(SystemExit):
            require_session_absent(
                session_name="proj/feature", cwd=tmp_path, env={"TMUX": "/tmp/socket,1,0"}
            )

        assert "switch-client" in capsys.readouterr().err

    def test_dry_run_does_not_consult_tmux(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enable_dry_run()
        calls = self._record_tmux(monkeypatch, returncode=0)

        require_session_absent(session_name="proj/feature", cwd=tmp_path)

        assert calls == []


# ===========================================================================
# missing tmux binary
# ===========================================================================


class TestMissingTmuxBinary:
    """Every tmux invocation reports a missing binary instead of a spawn traceback."""

    @staticmethod
    def _missing_tmux(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError(2, "No such file or directory", "tmux")

    def _assert_reports_missing_tmux(
        self, capsys: pytest.CaptureFixture[str], exc_info: pytest.ExceptionInfo[SystemExit]
    ) -> None:
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "tmux" in err
        assert "Errno" not in err

    def test_open_precheck_reports_missing_tmux(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(session_module, "run_capture", self._missing_tmux)

        with pytest.raises(SystemExit) as exc_info:
            require_session_absent(session_name="proj/feature", cwd=tmp_path, env={})

        self._assert_reports_missing_tmux(capsys, exc_info)

    def test_close_reports_missing_tmux(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(session_module, "run_foreground", self._missing_tmux)

        with pytest.raises(SystemExit) as exc_info:
            close_tmux_session(session_name="proj/feature", cwd=tmp_path, env={})

        self._assert_reports_missing_tmux(capsys, exc_info)

    def test_focus_reports_missing_tmux(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(session_module.subprocess, "run", self._missing_tmux)

        with pytest.raises(SystemExit) as exc_info:
            focus_tmux_session(session_name="proj/feature", cwd=tmp_path, env={})

        self._assert_reports_missing_tmux(capsys, exc_info)

    def test_interactive_open_reports_missing_tmux(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(session_module.subprocess, "run", self._missing_tmux)

        with pytest.raises(SystemExit) as exc_info:
            create_tmux_session(
                detach=False,
                pane_count=None,
                session_name="proj",
                cwd=tmp_path,
                env={},
            )

        self._assert_reports_missing_tmux(capsys, exc_info)

    def test_detached_open_reports_missing_tmux(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(session_module, "run_capture", self._missing_tmux)

        with pytest.raises(SystemExit) as exc_info:
            create_tmux_session(
                detach=True,
                pane_count=None,
                session_name="proj",
                cwd=tmp_path,
                env={},
            )

        self._assert_reports_missing_tmux(capsys, exc_info)

    def test_queued_command_reports_missing_tmux(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(session_module, "run_foreground", self._missing_tmux)

        with pytest.raises(SystemExit) as exc_info:
            queue_command_in_session(
                session_name="proj",
                command=["agm", "workspace", "setup"],
                cwd=tmp_path,
                env={},
            )

        self._assert_reports_missing_tmux(capsys, exc_info)
