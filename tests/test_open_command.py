"""Tests for agnette.agm.commands.workspace.open."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest

import agnette.agm.commands.workspace.open as open_module
from agnette.agm.cli_support.args import OpenArgs
from agnette.agm.commands.workspace.open import (
    checkout_workspace,
    create_workspace,
    open_or_create_workspace,
    open_workspace,
    queue_setup_and_focus_workspace_session,
    validate_pane_count,
)
from agnette.agm.project import workspace_shell
from agnette.core import dry_run
from tests._agm_helpers import invoke_agm
from tests._dry_run_helpers import unplanned_lines
from tests._git_helpers import (
    add_linked_worktree,
    clone_with_fork_remote,
    commit_file,
    git_output,
    git_run,
    init_repo,
)
from tests._tmux_helpers import logged_tmux_commands, running_tmux_sessions, use_fake_tmux


@pytest.fixture(autouse=True)
def tmux_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the session shell wrappers under the test's own directory and fake tmux; its log."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return use_fake_tmux(tmp_path, monkeypatch)


def _make_git_project(tmp_path: Path, env: dict[str, str]) -> Path:
    project = tmp_path / "proj"
    repo = project / "repo"
    (project / "config").mkdir(parents=True)
    init_repo(repo, env)
    return project


# ===========================================================================
# validate_pane_count
# ===========================================================================


class TestValidatePaneCount:
    @pytest.mark.parametrize(("pane_count", "expected"), [("4", 4), ("1", 1), (None, 4)])
    def test_returns_the_count_or_the_default(self, pane_count: str | None, expected: int) -> None:
        assert validate_pane_count(pane_count) == expected

    @pytest.mark.parametrize("pane_count", ["bad", "0", "-1"])
    def test_rejects_a_non_positive_or_malformed_count(
        self, pane_count: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            validate_pane_count(pane_count)
        assert exc_info.value.code == 1
        assert pane_count in capsys.readouterr().err


# ===========================================================================
# queue_setup_and_focus_workspace_session
# ===========================================================================


class TestQueueSetupAndFocusSession:
    def test_detached_returns_without_focusing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        dry_run.set_enabled(True)

        queue_setup_and_focus_workspace_session(
            detached=True,
            pane_count=None,
            session_name="s",
            project_dir=tmp_path / "project",
            repo_path=tmp_path,
        )

        out = capsys.readouterr().out
        assert "tmux new-session -dP" in out
        assert str(workspace_shell.workspace_shell_dir("s") / "shell") in out
        assert ".agent-files" not in out
        assert "tmux send-keys -t 's:^.{top-left}' 'agm workspace setup' C-m" in out
        assert out.index("tmux new-session") < out.index("agm workspace setup")
        assert "tmux attach-session" not in out
        assert "tmux switch-client" not in out

    def test_not_detached_raises_system_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        dry_run.set_enabled(True)
        monkeypatch.delenv("TMUX", raising=False)

        with pytest.raises(SystemExit) as exc_info:
            queue_setup_and_focus_workspace_session(
                detached=False,
                pane_count=None,
                session_name="s",
                project_dir=tmp_path / "project",
                repo_path=tmp_path,
            )
        assert exc_info.value.code == 0
        out = capsys.readouterr().out
        wrapper = str(workspace_shell.workspace_shell_dir("s") / "shell")
        assert "tmux new-session -dP" in out
        assert wrapper in out
        assert ".agent-files" not in out
        assert "tmux send-keys -t 's:^.{top-left}' 'agm workspace setup' C-m" in out
        assert out.index("tmux new-session") < out.index("agm workspace setup")
        assert "tmux attach-session -t s" in out


# ===========================================================================
# open_workspace
# ===========================================================================


class TestOpenSession:
    """Tests for open_workspace.

    Note: the happy-path behaviors are also covered end-to-end by TestOpen in
    test_e2e.py; these unit tests add dry-run output assertions and additional
    scenario coverage, all driven by real on-disk project/worktree state.
    """

    def test_opens_main_repo_session_when_branch_is_none(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)

        open_workspace(detached=True, pane_count=None, branch=None, cwd=project)

        out = capsys.readouterr().out
        repo_dir = project / "repo"
        assert "tmux new-session -dP" in out
        assert f"-c {repo_dir}" in out
        assert unplanned_lines(out) == []

    def test_a_branch_checked_out_without_agm_gets_its_workspace_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_git_project(tmp_path, env)
        config = init_repo(project / "config", env)
        init_repo(project / "deps" / "mylib" / "main", env)
        commit_file(config, env, name="config.toml", content='[deps]\nmylib = "main"\n')
        add_linked_worktree(
            project / "repo", project / "worktrees" / "feature", env, branch="feature"
        )

        open_workspace(detached=True, pane_count=None, branch="feature", cwd=project)

        settings = (config / "worktrees" / "feature" / "config.toml").read_text(encoding="utf-8")
        assert tomllib.loads(settings) == {"deps": {"mylib": "main"}}
        assert git_output(config, ["status", "--porcelain"], env) == ""

    def test_exits_when_worktree_not_at_expected_path(
        self, tmp_path: Path, env: dict[str, str], tmux_log: Path
    ) -> None:
        # "feature" worktree is absent — has_expected_worktree returns False for real.
        project = _make_git_project(tmp_path, env)
        with pytest.raises(SystemExit) as exc_info:
            open_workspace(detached=True, pane_count=None, branch="feature", cwd=project)
        assert exc_info.value.code == 1
        assert not tmux_log.exists()
        assert not (project / "config" / "worktrees").exists()

    def test_opens_branch_session_when_worktree_exists(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)
        feat_path = project / "worktrees" / "feature"
        subprocess.run(
            ["git", "worktree", "add", "-b", "feature", str(feat_path)],
            cwd=project / "repo",
            env=env,
            check=True,
        )

        open_workspace(detached=True, pane_count=None, branch="feature", cwd=project)

        out = capsys.readouterr().out
        assert "tmux new-session -dP" in out
        assert f"-c {feat_path}" in out
        # Set up when it was created.
        assert "workspace setup" not in out
        assert unplanned_lines(out) == []

    def test_commits_config_with_worktree_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
    ) -> None:
        project = _make_git_project(tmp_path, env)
        config_dir = project / "config"
        subprocess.run(["git", "init", "-b", "main"], cwd=config_dir, env=env, check=True)
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "init"], cwd=config_dir, env=env, check=True
        )
        feature_config = config_dir / "worktrees" / "feature"
        feature_config.mkdir(parents=True)
        (feature_config / "config.toml").write_text("[settings]\n", encoding="utf-8")
        # The per-branch env.sh sets a DIFFERENT git author than the process env, so the
        # commit author proves load_workspace_env's env was actually plumbed through to
        # commit_config_dir_changes. If the env were dropped, the git subprocess would
        # inherit the process env ("Process Env") and the assertion below would fail.
        (feature_config / "env.sh").write_text(
            'export GIT_AUTHOR_NAME="Worktree Env"\nexport GIT_COMMITTER_NAME="Worktree Env"\n',
            encoding="utf-8",
        )
        feat_path = project / "worktrees" / "feature"
        subprocess.run(
            ["git", "worktree", "add", "-b", "feature", str(feat_path)],
            cwd=project / "repo",
            env=env,
            check=True,
        )
        # Process env carries a DIFFERENT author; only the worktree env.sh sets "Worktree Env".
        monkeypatch.setenv("GIT_AUTHOR_NAME", "Process Env")
        monkeypatch.setenv("GIT_COMMITTER_NAME", "Process Env")
        monkeypatch.setenv("GIT_AUTHOR_EMAIL", "worktree@test.com")
        monkeypatch.setenv("GIT_COMMITTER_EMAIL", "worktree@test.com")
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

        use_fake_tmux(tmp_path, monkeypatch)

        open_workspace(detached=True, pane_count=None, branch="feature", cwd=project)

        result = subprocess.run(
            ["git", "log", "-1", "--format=%an"],
            cwd=config_dir,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert result.stdout.strip() == "Worktree Env"


# ===========================================================================
# create_workspace
# ===========================================================================


class TestNewSession:
    def test_plans_new_worktree_and_setup_queue(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)

        create_workspace(detached=True, pane_count=None, parent=None, branch="feature", cwd=project)

        out = capsys.readouterr().out
        assert "dry-run: agm mkdir" in out
        assert "git -C" in out
        assert "worktree add -b feature" in out
        assert "tmux send-keys" in out

    def test_plans_new_worktree_in_a_project_with_env_sh(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)
        (project / "config" / "env.sh").write_text("export FROM_ENV_SH=1\n")

        create_workspace(detached=True, pane_count=None, parent=None, branch="feature", cwd=project)

        assert "worktree add -b feature" in capsys.readouterr().out
        assert not (project / "worktrees" / "feature").exists()

    def test_a_new_workspace_starts_with_its_parents_commits_and_config(
        self, tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = _make_git_project(tmp_path, env)
        dependency = init_repo(project / "deps" / "mylib" / "main", env)
        add_linked_worktree(dependency, dependency.parent / "v2", env, branch="v2")
        develop = add_linked_worktree(
            project / "repo", project / "worktrees" / "develop", env, branch="develop"
        )
        commit_file(develop, env, name="develop.txt", content="develop\n")
        parent_config = project / "config" / "worktrees" / "develop"
        parent_config.mkdir(parents=True)
        (parent_config / "config.toml").write_text('[deps]\nmylib = "v2"\n', encoding="utf-8")
        # Sourced in the new workspace, before its files are checked out.
        (parent_config / "env.sh").write_text('basename "$PWD" > "$PROJ_DIR/sourced-in"\n')
        monkeypatch.chdir(project)

        result = invoke_agm("open", "-d", "-p", "develop", "topic")

        assert result.exit_code == 0
        assert (project / "worktrees" / "topic" / "develop.txt").is_file()
        config = (project / "config" / "worktrees" / "topic" / "config.toml").read_text()
        assert tomllib.loads(config) == {"deps": {"mylib": "v2"}}
        assert (project / "sourced-in").read_text() == "topic\n"

    def test_plans_new_worktree_from_parent_start_point(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)
        subprocess.run(
            ["git", "branch", "shallow-parent"], cwd=project / "repo", env=env, check=True
        )

        create_workspace(
            detached=True,
            pane_count=None,
            parent="shallow-parent",
            branch="feature",
            cwd=project,
        )

        out = capsys.readouterr().out
        assert "worktree add -b feature" in out
        assert "shallow-parent" in out

    def test_errors_when_parent_branch_does_not_exist(
        self,
        tmp_path: Path,
        env: dict[str, str],
        tmux_log: Path,
    ) -> None:
        project = _make_git_project(tmp_path, env)

        with pytest.raises(SystemExit) as exc_info:
            create_workspace(
                detached=True,
                pane_count=None,
                parent="missing-parent",
                branch="feature",
                cwd=project,
            )

        assert exc_info.value.code == 1
        assert not (project / "worktrees" / "feature").exists()
        assert running_tmux_sessions(tmux_log) == []


# ===========================================================================
# checkout_workspace
# ===========================================================================


class TestCheckoutSession:
    def test_plans_checkout_of_existing_branch(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)

        checkout_workspace(detached=True, pane_count=None, branch="feature", cwd=project)

        out = capsys.readouterr().out
        assert "worktree add" in out
        assert "-b feature" not in out
        assert "feature" in out
        assert "tmux send-keys" in out


# ===========================================================================
# open_or_create_workspace
# ===========================================================================


class TestSmartOpenSession:
    @pytest.mark.parametrize("target", ["main", "repo"])
    def test_the_main_workspace_ignores_a_parent(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        tmux_log: Path,
        target: str,
    ) -> None:
        project = _make_git_project(tmp_path, env)
        monkeypatch.chdir(project)

        result = invoke_agm("open", "-d", "-p", "develop", target)

        assert (result.exit_code, result.stderr) == (0, "")
        assert running_tmux_sessions(tmux_log) == ["proj"]
        assert not (project / "config" / "worktrees").exists()

    def test_opens_main_session_when_main_branch(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)

        open_or_create_workspace(
            detached=True, pane_count=None, parent=None, branch="main", cwd=project
        )

        out = capsys.readouterr().out
        assert "tmux new-session -dP" in out
        assert f"-c {project / 'repo'}" in out

    def test_opens_existing_worktree_session(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)
        subprocess.run(
            ["git", "worktree", "add", "-b", "feature", str(project / "worktrees" / "feature")],
            cwd=project / "repo",
            env=env,
            check=True,
        )

        open_or_create_workspace(
            detached=True, pane_count=None, parent=None, branch="feature", cwd=project
        )

        out = capsys.readouterr().out
        assert "tmux new-session -dP" in out
        assert f"-c {project / 'worktrees' / 'feature'}" in out

    def test_parent_errors_when_existing_branch_workspace_exists(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)
        subprocess.run(
            ["git", "worktree", "add", "-b", "feature", str(project / "worktrees" / "feature")],
            cwd=project / "repo",
            env=env,
            check=True,
        )

        with pytest.raises(SystemExit) as exc_info:
            open_or_create_workspace(
                detached=True,
                pane_count=None,
                parent="main",
                branch="feature",
                cwd=project,
            )

        captured = capsys.readouterr()
        assert exc_info.value.code == 1
        assert "workspace" in captured.err
        assert "omit it" in captured.err
        assert "tmux new-session" not in captured.out

    def test_parent_warns_when_existing_branch_has_no_workspace(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)
        subprocess.run(["git", "branch", "feature"], cwd=project / "repo", env=env, check=True)

        open_or_create_workspace(
            detached=True,
            pane_count=None,
            parent="main",
            branch="feature",
            cwd=project,
        )

        captured = capsys.readouterr()
        assert "warning" in captured.err
        assert "--parent" in captured.err
        assert "worktree add" in captured.out
        assert "-b feature" not in captured.out

    def test_checks_out_existing_remote_branch(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)
        subprocess.run(["git", "branch", "remote-feat"], cwd=project / "repo", env=env, check=True)

        open_or_create_workspace(
            detached=True, pane_count=None, parent=None, branch="remote-feat", cwd=project
        )

        out, err = capsys.readouterr()
        assert err == ""
        assert "worktree add" in out
        assert "-b remote-feat" not in out
        assert "remote-feat" in out

    def test_errors_when_parent_branch_does_not_exist(
        self,
        tmp_path: Path,
        env: dict[str, str],
        tmux_log: Path,
    ) -> None:
        project = _make_git_project(tmp_path, env)

        with pytest.raises(SystemExit) as exc_info:
            open_or_create_workspace(
                detached=True,
                pane_count=None,
                parent="missing-parent",
                branch="feature",
                cwd=project,
            )

        assert exc_info.value.code == 1
        assert not (project / "worktrees" / "feature").exists()
        assert running_tmux_sessions(tmux_log) == []

    def test_creates_create_workspace_when_branch_doesnt_exist(
        self,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)

        open_or_create_workspace(
            detached=True, pane_count=None, parent=None, branch="new-branch", cwd=project
        )

        out = capsys.readouterr().out
        assert "worktree add -b new-branch" in out

    def test_keeps_the_workspace_config_apart_from_a_project_entry_of_the_same_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        """Regression: the workspace config was written into the project's sandbox settings."""
        project = _make_git_project(tmp_path, env)
        settings = project / "config" / "sandbox" / "default.json"
        settings.parent.mkdir()
        settings.write_text("{}\n")
        (project / "config" / "config.toml").write_text('[run]\nmemory = "1G"\n')
        use_fake_tmux(tmp_path, monkeypatch)

        open_or_create_workspace(
            detached=True, pane_count=None, parent=None, branch="sandbox", cwd=project
        )

        assert [path.name for path in settings.parent.iterdir()] == ["default.json"]
        assert (project / "worktrees" / "sandbox").is_dir()

    def test_a_new_workspace_gets_its_own_config_wherever_it_is_opened_from(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        project = _make_git_project(tmp_path, env)
        current = add_linked_worktree(
            project / "repo", project / "worktrees" / "current", env, branch="current"
        )
        for branch in ("current", "new"):
            config = project / "config" / "worktrees" / branch
            config.mkdir(parents=True)
            (config / f".{branch}-tool").write_text(branch)
        (project / "config" / ".shared-tool").write_text("shared")
        use_fake_tmux(tmp_path, monkeypatch)
        monkeypatch.chdir(current)

        assert invoke_agm("open", "--detach", "new").exit_code == 0

        copied = {path.name for path in (project / "worktrees" / "new").glob(".*-tool")}
        assert copied == {".shared-tool", ".new-tool"}


# ===========================================================================
# run (entry point)
# ===========================================================================


class TestOpenRun:
    def test_run_opens_main_branch_in_dry_run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dry_run.set_enabled(True)
        project = _make_git_project(tmp_path, env)
        monkeypatch.chdir(project)

        open_module.run(OpenArgs(detached=True, pane_count=None, parent=None, branch="main"))

        out = capsys.readouterr().out
        repo_dir = project / "repo"
        assert "tmux new-session -dP" in out
        assert f"-c {repo_dir}" in out
        assert unplanned_lines(out) == []


# ===========================================================================
# open_or_create_workspace — remotes and running sessions
# ===========================================================================


class TestOpenWorkspaceRemoteBranches:
    """Opening branches carried by a remote other than origin."""

    def _project(self, tmp_path: Path, env: dict[str, str], *, on_origin: bool = False) -> Path:
        project = tmp_path / "proj"
        (project / "config").mkdir(parents=True)
        (project / "worktrees").mkdir(parents=True)
        clone_with_fork_remote(
            tmp_path,
            env,
            branch="branch-x",
            on_origin=on_origin,
            on_fork=True,
            repo_dir=project / "repo",
        )
        return project

    def test_checks_out_the_fork_branch_instead_of_creating_a_new_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        project = self._project(tmp_path, env)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        tmux_log = use_fake_tmux(tmp_path, monkeypatch)

        open_or_create_workspace(
            detached=True, pane_count=None, parent=None, branch="branch-x", cwd=project
        )

        workspace = project / "worktrees" / "branch-x"
        assert (workspace / "fork.txt").exists()
        new_sessions = [
            line for line in logged_tmux_commands(tmux_log) if line.startswith("new-session")
        ]
        assert len(new_sessions) == 1
        assert "-s proj/branch-x" in new_sessions[0]

    @pytest.mark.parametrize("no_fetch", [False, True])
    def test_fetches_a_branch_published_after_the_clone_unless_told_not_to(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        no_fetch: bool,
    ) -> None:
        """Fetching finds the newly published branch; without it a fresh branch is created."""
        project = self._project(tmp_path, env)
        git_run(tmp_path / "source", ["push", "-q", str(tmp_path / "origin.git"), "branch-x"], env)
        git_run(project / "repo", ["remote", "remove", "fork"], env)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        use_fake_tmux(tmp_path, monkeypatch)

        open_or_create_workspace(
            detached=True,
            pane_count=None,
            parent=None,
            branch="branch-x",
            no_fetch=no_fetch,
            cwd=project,
        )

        workspace = project / "worktrees" / "branch-x"
        assert (workspace / ".git").exists()
        assert (workspace / "fork.txt").exists() is not no_fetch

    @pytest.mark.parametrize("branch", ["branch-x", "brand-new"])
    def test_a_requested_fetch_happens_once(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
        branch: str,
    ) -> None:
        project = self._project(tmp_path, env)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        use_fake_tmux(tmp_path, monkeypatch)

        dry_run.set_enabled(True)

        open_or_create_workspace(
            detached=True,
            pane_count=None,
            parent=None,
            branch=branch,
            no_fetch=False,
            cwd=project,
        )

        planned = [line for line in capsys.readouterr().out.splitlines() if line.endswith(" fetch")]
        assert planned == [f"dry-run: git -C {project / 'repo'} fetch"]

    def test_exits_when_the_branch_lives_on_several_remotes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        project = self._project(tmp_path, env, on_origin=True)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        use_fake_tmux(tmp_path, monkeypatch)

        with pytest.raises(SystemExit) as exc_info:
            open_or_create_workspace(
                detached=True, pane_count=None, parent=None, branch="branch-x", cwd=project
            )

        assert exc_info.value.code == 1
        assert not (project / "worktrees" / "branch-x" / ".git").exists()


class TestOpenWorkspaceRunningSession:
    """A workspace whose tmux session is already running is not reopened."""

    @pytest.mark.parametrize("state", ["repo", "main", "missing", "branch", "worktree"])
    def test_running_session_is_reported_before_fetch_or_workspace_changes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        state: str,
    ) -> None:
        project = _make_git_project(tmp_path, env)
        repo = project / "repo"
        source = init_repo(tmp_path / "source", env)
        git_run(repo, ["remote", "add", "origin", str(source)], env)
        branch = state if state in {"repo", "main"} else "feature"
        session_name = "proj" if state in {"repo", "main"} else "proj/feature"
        if state == "branch":
            git_run(repo, ["branch", branch], env)
        elif state == "worktree":
            git_run(
                repo, ["worktree", "add", "-b", branch, str(project / "worktrees" / branch)], env
            )
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.chdir(project)

        def project_files() -> dict[Path, bytes | None]:
            return {
                path.relative_to(project): path.read_bytes() if path.is_file() else None
                for path in project.rglob("*")
            }

        refs_before = git_output(repo, ["for-each-ref"], env)
        worktrees_before = git_output(repo, ["worktree", "list", "--porcelain"], env)
        use_fake_tmux(tmp_path, monkeypatch, running=[session_name])
        files_before = project_files()

        result = invoke_agm("workspace", "open", "--fetch", "--detach", branch)

        assert result.exit_code == 1
        assert session_name in result.stderr
        # A fetch would leave `FETCH_HEAD` and the remote's branches.
        assert git_output(repo, ["for-each-ref"], env) == refs_before
        assert git_output(repo, ["worktree", "list", "--porcelain"], env) == worktrees_before
        assert project_files() == files_before


@pytest.mark.parametrize(
    ("target", "checked_out"),
    [("feature", "other"), ("feature", None), ("other", "other")],
    ids=["on-another-branch", "detached", "branch-in-another-workspace"],
)
def test_a_workspace_on_another_branch_is_reported_without_changing_anything(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    target: str,
    checked_out: str | None,
) -> None:
    project = _make_git_project(tmp_path, env)
    repo = project / "repo"
    git_run(repo, ["branch", "other"], env)
    worktree = add_linked_worktree(repo, project / "worktrees" / "feature", env, branch="feature")
    git_run(worktree, ["checkout", "-q", checked_out or "--detach"], env)
    tmux_log = use_fake_tmux(tmp_path, monkeypatch)
    monkeypatch.chdir(project)
    paths = set(project.rglob("*"))

    result = invoke_agm("open", "--detach", target)

    assert result.exit_code == 1
    assert (checked_out or "detached") in result.stderr
    assert "worktrees/feature" in result.stderr
    assert set(project.rglob("*")) == paths
    assert "new-session" not in tmux_log.read_text(encoding="utf-8")
