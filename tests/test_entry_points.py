"""Tests for simple run() entry-point wrappers in commands subpackages."""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import pytest

import agnette.agm.commands.config.copy as config_copy_cmd
import agnette.agm.commands.config.env as config_env_cmd
import agnette.agm.commands.tmux.close as tmux_close_cmd
import agnette.agm.commands.tmux.layout as tmux_layout_cmd
import agnette.agm.commands.tmux.open as tmux_open_cmd
import agnette.agm.commands.workspace.setup as setup_cmd
import agnette.agm.commands.worktree.new as worktree_new_cmd
import agnette.agm.commands.worktree.remove as worktree_remove_cmd
import agnette.agm.tmux.layout as tmux_layout
from agnette.agm.cli_support.args import (
    ConfigCopyArgs,
    ConfigEnvArgs,
    TmuxCloseArgs,
    TmuxLayoutArgs,
    TmuxOpenArgs,
    WorktreeNewArgs,
    WorktreeRemoveArgs,
)
from agnette.core import dry_run as dry_run_module
from tests._dry_run_helpers import unplanned_lines
from tests._git_helpers import commit_file, git_output, git_rev, init_repo

# ---------------------------------------------------------------------------
# agnette.agm.commands.tmux.close
# ---------------------------------------------------------------------------


class TestTmuxCloseRun:
    def test_closes_named_session_in_dry_run(self, capsys: pytest.CaptureFixture[str]) -> None:
        dry_run_module.set_enabled(True)

        tmux_close_cmd.run(TmuxCloseArgs(session_name="mysession"))

        out = capsys.readouterr().out
        assert "tmux kill-session -t =mysession" in out
        assert unplanned_lines(out) == []


# ---------------------------------------------------------------------------
# agnette.agm.commands.tmux.open
# ---------------------------------------------------------------------------


class TestTmuxOpenRun:
    def test_opens_detached_session_in_dry_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        dry_run_module.set_enabled(True)
        monkeypatch.chdir(tmp_path)

        tmux_open_cmd.run(TmuxOpenArgs(detach=True, pane_count="4", session_name="s"))

        out = capsys.readouterr().out
        assert "tmux new-session -dP" in out
        assert "-s s" in out
        assert out.count("tmux split-window") == 3
        assert unplanned_lines(out) == []


# ---------------------------------------------------------------------------
# agnette.agm.commands.tmux.layout
# ---------------------------------------------------------------------------


class TestTmuxLayoutRun:
    def test_applies_layout_to_resolved_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        commands: list[list[str]] = []

        def fake_require_capture(cmd: list[str]) -> str:
            if "#{window_width}" in cmd:
                return "200\n"
            if "#{window_height}" in cmd:
                return "50\n"
            return "@1\n"

        monkeypatch.setattr(tmux_layout, "require_capture", fake_require_capture)
        monkeypatch.setattr(
            tmux_layout, "require_success", lambda cmd, **_kwargs: commands.append(cmd)
        )

        tmux_layout_cmd.run(TmuxLayoutArgs(pane_count="4", window_id="@1"))

        assert len(commands) == 1
        assert commands[0][:4] == ["tmux", "select-layout", "-t", "@1"]
        assert "200x50" in commands[0][-1]


# ---------------------------------------------------------------------------
# agnette.agm.commands.worktree.new
# ---------------------------------------------------------------------------


class TestWorktreeNewRun:
    def test_creates_git_worktree_outside_a_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        """A plain repository gets the worktree and no project config commit."""
        repo = tmp_path / "app"
        init_repo(repo, env)
        head = git_rev(repo, env)
        monkeypatch.chdir(repo)

        worktrees_dir = tmp_path / "external-worktrees"
        worktree_new_cmd.run(WorktreeNewArgs(branch="feature", worktrees_dir=str(worktrees_dir)))

        assert (worktrees_dir / "feature" / "README.md").is_file()
        assert git_rev(repo, env) == head

    def test_commits_the_new_workspace_config_in_a_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        """The branch config inherits the main workspace's dependency and is committed."""
        project = tmp_path / "project"
        init_repo(project / "repo", env)
        init_repo(project / "deps" / "mylib" / "main", env)
        config = init_repo(project / "config", env)
        commit_file(config, env, name="config.toml", content='[deps]\nmylib = "main"\n')
        monkeypatch.chdir(project / "repo")

        worktree_new_cmd.run(WorktreeNewArgs(branch="feature", worktrees_dir=None, no_fetch=True))

        assert (project / "worktrees" / "feature" / "README.md").is_file()
        assert git_output(config, ["log", "-1", "--format=%s"], env) == (
            "chore: add config for feature"
        )
        assert git_output(config, ["ls-files", "worktrees/feature"], env) != ""


# ---------------------------------------------------------------------------
# agnette.agm.commands.worktree.remove
# ---------------------------------------------------------------------------


class TestWorktreeRemoveRun:
    def test_removes_git_worktree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        worktree = tmp_path / "worktrees" / "feature"
        init_repo(repo, env)
        subprocess.run(
            ["git", "worktree", "add", "-b", "feature", str(worktree)],
            cwd=repo,
            env=env,
            check=True,
        )
        monkeypatch.chdir(repo)

        worktree_remove_cmd.run(WorktreeRemoveArgs(force=True, branch="feature"))

        assert not worktree.exists()
        branches = subprocess.run(
            ["git", "branch", "--list", "feature"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert branches.stdout == ""


# ---------------------------------------------------------------------------
# agnette.agm.commands.workspace.setup
# ---------------------------------------------------------------------------


class TestSetupRun:
    def test_runs_project_setup_script(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        project = tmp_path / "project"
        repo = project / "repo"
        config = project / "config"
        repo.mkdir(parents=True)
        config.mkdir()
        init_repo(repo, env)
        marker = tmp_path / "setup-ran"
        setup_script = config / "setup.sh"
        setup_script.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        setup_script.chmod(setup_script.stat().st_mode | stat.S_IEXEC)
        monkeypatch.chdir(project)

        setup_cmd.run()

        assert marker.is_file()


# ---------------------------------------------------------------------------
# agnette.agm.commands.config.copy
# ---------------------------------------------------------------------------


class TestConfigCopyRun:
    def test_copies_config_to_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        project = tmp_path / "project"
        repo = project / "repo"
        target = tmp_path / "target"
        repo.mkdir(parents=True)
        (project / "config").mkdir()
        target.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, env=env, check=True)
        (project / "config" / ".env").write_text("CONFIG_KEY=value\n", encoding="utf-8")
        monkeypatch.chdir(project)

        config_copy_cmd.run(ConfigCopyArgs(dirname=str(target)))

        assert (target / ".env").read_text(encoding="utf-8") == "CONFIG_KEY=value\n"

    def test_a_missing_target_is_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as raised:
            config_copy_cmd.run(ConfigCopyArgs(dirname=str(tmp_path / "absent")))

        assert raised.value.code == 1
        assert "absent" in capsys.readouterr().err
        assert not (tmp_path / "absent").exists()


# ---------------------------------------------------------------------------
# agnette.agm.commands.config.env
# ---------------------------------------------------------------------------


class TestConfigEnvRun:
    def test_prints_the_statements_that_load_the_workspace_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        project = tmp_path / "project"
        init_repo(project / "repo", env)
        (project / "config").mkdir()
        (project / "config" / ".env").write_text("AGM_TEST_VAR='a b'\n", encoding="utf-8")
        monkeypatch.chdir(project / "repo")

        config_env_cmd.run(ConfigEnvArgs())

        assert "export AGM_TEST_VAR='a b'" in capsys.readouterr().out.splitlines()
