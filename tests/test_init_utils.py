"""Tests for agnette.agm.commands.init."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from typer.main import get_command

import agnette.agm.commands.init as init_module
import agnette.vcs.git as git_helpers
from agnette.agm.cli import app
from agnette.agm.cli_support.args import InitArgs
from agnette.agm.commands.init import (
    configure_project_dir,
    ensure_git_repo,
    ensure_gitignore_entry,
    looks_like_repo_url,
    run,
    use_embedded_layout,
    write_file_if_missing,
)
from tests._git_helpers import git_output, git_run, init_repo

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def run_git_init_for_real(cmd: list[str], **_kw: object) -> None:
    """Stand in for ``require_success`` while still creating real repositories.

    ``configure_project_dir`` records a per-clone ignore rule in the repository's
    common git directory, which only exists in a real repository. A stub that
    swallows ``git init`` leaves the layout looking like a repository without
    being one, so these tests let the init commands through and drop the rest.
    """
    if cmd[:2] == ["git", "init"]:
        subprocess.run(cmd, check=True, capture_output=True)


def make_args(
    positional: list[str] | None = None,
    *,
    branch: str | None = None,
    embedded: bool = False,
    split: bool = False,
    clone: bool = False,
    no_repo_git: bool = False,
    no_config_git: bool = False,
    no_notes_git: bool = False,
    no_scripts_git: bool = False,
    no_git_init: bool = False,
) -> InitArgs:
    return InitArgs(
        positional=positional or [],
        branch=branch,
        embedded=embedded,
        split=split,
        clone=clone,
        no_repo_git=no_repo_git,
        no_config_git=no_config_git,
        no_notes_git=no_notes_git,
        no_scripts_git=no_scripts_git,
        no_git_init=no_git_init,
    )


# ---------------------------------------------------------------------------
# looks_like_repo_url
# ---------------------------------------------------------------------------


class TestLooksLikeRepoUrl:
    def test_https_url(self) -> None:
        assert looks_like_repo_url("https://github.com/org/repo") is True

    def test_http_url(self) -> None:
        assert looks_like_repo_url("http://example.com/repo") is True

    def test_ssh_protocol_url(self) -> None:
        assert looks_like_repo_url("ssh://git@github.com/org/repo") is True

    def test_git_at_with_colon(self) -> None:
        assert looks_like_repo_url("git@github.com:org/repo") is True

    def test_git_at_without_colon_is_not_a_url(self) -> None:
        # starts with git@ but no colon — not a URL
        assert looks_like_repo_url("git@nodomain") is False

    def test_github_com_colon(self) -> None:
        assert looks_like_repo_url("github.com:org/repo") is True

    def test_github_com_slash(self) -> None:
        assert looks_like_repo_url("github.com/org/repo") is True

    def test_ends_with_dot_git(self) -> None:
        assert looks_like_repo_url("some-local-path.git") is True

    def test_plain_directory_name(self) -> None:
        assert looks_like_repo_url("myproject") is False

    def test_relative_path(self) -> None:
        assert looks_like_repo_url("../myproject") is False

    def test_absolute_path_without_git_suffix(self) -> None:
        assert looks_like_repo_url("/home/user/project") is False

    def test_absolute_path_with_git_suffix(self) -> None:
        assert looks_like_repo_url("/home/user/project.git") is True

    def test_empty_string(self) -> None:
        assert looks_like_repo_url("") is False

    def test_git_protocol_url(self) -> None:
        assert looks_like_repo_url("git://github.com/org/repo") is True

    def test_scp_like_github(self) -> None:
        assert looks_like_repo_url("git@github.com:org/repo.git") is True


# ---------------------------------------------------------------------------
# derive_project_name (name derivation itself is tested with repo_name_from_url)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("repo_url", ["https://example.com/org/..", "git@example.com:"])
def test_clone_of_a_url_naming_no_directory_exits_without_touching_the_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo_url: str,
) -> None:
    """Regression: `..` named the parent directory, which init then claimed as the project."""
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        run(make_args([repo_url], clone=True))

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert repo_url in err
    assert "PROJECT_NAME" in err
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# write_file_if_missing
# ---------------------------------------------------------------------------


class TestWriteFileIfMissing:
    def test_creates_file_when_missing(self, tmp_path: Path) -> None:
        target = tmp_path / "new.txt"
        write_file_if_missing(target, "hello")
        assert target.read_text(encoding="utf-8") == "hello\n"

    def test_does_not_overwrite_existing_file(self, tmp_path: Path) -> None:
        target = tmp_path / "existing.txt"
        target.write_text("original\n", encoding="utf-8")
        write_file_if_missing(target, "new content")
        assert target.read_text(encoding="utf-8") == "original\n"

    def test_appends_newline_to_content(self, tmp_path: Path) -> None:
        target = tmp_path / "file.txt"
        write_file_if_missing(target, "# comment")
        assert target.read_text(encoding="utf-8").endswith("\n")


# ---------------------------------------------------------------------------
# ensure_gitignore_entry
# ---------------------------------------------------------------------------


class TestEnsureGitignoreEntry:
    def test_empty_entry_is_noop(self, tmp_path: Path) -> None:
        gitignore = tmp_path / ".gitignore"
        ensure_gitignore_entry(gitignore, "")
        assert not gitignore.exists()

    def test_creates_file_when_missing(self, tmp_path: Path) -> None:
        gitignore = tmp_path / ".gitignore"
        ensure_gitignore_entry(gitignore, ".agm")
        assert gitignore.read_text(encoding="utf-8") == ".agm\n"

    def test_adds_entry_when_file_exists_without_it(self, tmp_path: Path) -> None:
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text("*.pyc\n", encoding="utf-8")
        ensure_gitignore_entry(gitignore, ".agm")
        lines = gitignore.read_text(encoding="utf-8").splitlines()
        assert ".agm" in lines
        assert "*.pyc" in lines

    def test_does_not_duplicate_existing_entry(self, tmp_path: Path) -> None:
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text(".agm\n*.pyc\n", encoding="utf-8")
        ensure_gitignore_entry(gitignore, ".agm")
        lines = gitignore.read_text(encoding="utf-8").splitlines()
        assert lines.count(".agm") == 1

    def test_adds_newline_before_entry_when_file_has_no_trailing_newline(
        self, tmp_path: Path
    ) -> None:
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text("*.pyc", encoding="utf-8")
        ensure_gitignore_entry(gitignore, ".agm")
        content = gitignore.read_text(encoding="utf-8")
        assert content == "*.pyc\n.agm\n"

    def test_appends_directly_when_file_already_ends_with_newline(self, tmp_path: Path) -> None:
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text("*.pyc\n", encoding="utf-8")
        ensure_gitignore_entry(gitignore, ".agm")
        content = gitignore.read_text(encoding="utf-8")
        assert content == "*.pyc\n.agm\n"

    def test_entry_ends_with_newline(self, tmp_path: Path) -> None:
        gitignore = tmp_path / ".gitignore"
        ensure_gitignore_entry(gitignore, ".agm")
        assert gitignore.read_text(encoding="utf-8").endswith("\n")

    def test_does_not_duplicate_when_entry_with_trailing_slash_exists(self, tmp_path: Path) -> None:
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text(".agent-files/\n*.pyc\n", encoding="utf-8")
        ensure_gitignore_entry(gitignore, ".agent-files")
        lines = gitignore.read_text(encoding="utf-8").splitlines()
        assert lines.count(".agent-files") == 0
        assert ".agent-files/" in lines
        assert lines.count(".agent-files/") == 1

    def test_does_not_duplicate_when_entry_without_trailing_slash_exists(
        self, tmp_path: Path
    ) -> None:
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text(".agent-files\n*.pyc\n", encoding="utf-8")
        ensure_gitignore_entry(gitignore, ".agent-files/")
        lines = gitignore.read_text(encoding="utf-8").splitlines()
        assert lines.count(".agent-files/") == 0
        assert ".agent-files" in lines
        assert lines.count(".agent-files") == 1


# ---------------------------------------------------------------------------
# ensure_git_repo
# ---------------------------------------------------------------------------


class TestEnsureGitRepo:
    def test_turns_a_plain_directory_into_a_repository(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        ensure_git_repo(tmp_path)

        assert git_helpers.is_git_repo(tmp_path)
        assert git_output(tmp_path, ["rev-parse", "--show-toplevel"], env) == str(tmp_path)

    def test_leaves_an_existing_repository_and_its_history_alone(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = init_repo(tmp_path / "repo", env)
        head = git_output(repo, ["rev-parse", "HEAD"], env)

        ensure_git_repo(repo)

        assert git_output(repo, ["rev-parse", "HEAD"], env) == head
        assert git_output(repo, ["rev-parse", "--abbrev-ref", "HEAD"], env) == "main"

    def test_repairs_a_directory_whose_git_entry_is_not_a_repository(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """A leftover ``.git`` from an interrupted clone must not be mistaken for a repo."""
        (tmp_path / ".git").mkdir()
        assert not git_helpers.is_git_repo(tmp_path)

        ensure_git_repo(tmp_path)

        assert git_helpers.is_git_repo(tmp_path)

    def test_gives_a_subdirectory_of_a_repository_its_own_repository(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Being *inside* a work tree is not being a repository root."""
        repo = init_repo(tmp_path / "repo", env)
        nested = repo / "nested"
        nested.mkdir()
        assert git_helpers.is_git_repo(nested)

        ensure_git_repo(nested)

        assert git_output(nested, ["rev-parse", "--show-toplevel"], env) == str(nested)


# ---------------------------------------------------------------------------
# configure_project_dir – split layout
# ---------------------------------------------------------------------------


class TestConfigureProjectDirWorkspace:
    def test_creates_expected_directories(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project_dir = tmp_path / "proj"
        configure_project_dir(project_dir, embedded=False)

        assert (project_dir / "repo").is_dir()
        assert (project_dir / "deps").is_dir()
        assert (project_dir / "notes").is_dir()
        assert (project_dir / "scripts").is_dir()
        assert (project_dir / "config").is_dir()
        assert (project_dir / "worktrees").is_dir()

    def test_adds_agent_files_to_workspace_repo_gitignore(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(init_module, "require_success", run_git_init_for_real)

        project_dir = tmp_path / "proj"
        configure_project_dir(project_dir, embedded=False)

        lines = (project_dir / "repo" / ".gitignore").read_text(encoding="utf-8").splitlines()
        assert ".agent-files" in lines
        exclude = project_dir / "repo" / ".git" / "info" / "exclude"
        assert ".agent-files" in exclude.read_text(encoding="utf-8").splitlines()

    def test_creates_config_files(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project_dir = tmp_path / "proj"
        configure_project_dir(project_dir, embedded=False)

        assert (project_dir / "config" / "env.sh").is_file()
        assert (project_dir / "config" / "setup.sh").is_file()

    def test_setup_sh_is_executable(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project_dir = tmp_path / "proj"
        configure_project_dir(project_dir, embedded=False)

        setup_sh = project_dir / "config" / "setup.sh"
        assert setup_sh.stat().st_mode & 0o111 != 0

    def test_does_not_overwrite_existing_config_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        (project_dir / "config").mkdir()
        env_sh = project_dir / "config" / "env.sh"
        env_sh.write_text("# custom\n", encoding="utf-8")

        configure_project_dir(project_dir, embedded=False)

        assert env_sh.read_text(encoding="utf-8") == "# custom\n"


# ---------------------------------------------------------------------------
# configure_project_dir – embedded layout
# ---------------------------------------------------------------------------


class TestConfigureProjectDirEmbedded:
    def test_creates_dot_agm_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project = tmp_path / "proj"
        project.mkdir()
        agm_dir = project / ".agm"
        configure_project_dir(agm_dir, embedded=True)

        assert agm_dir.is_dir()

    def test_creates_expected_subdirectories_under_dot_agm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project = tmp_path / "proj"
        project.mkdir()
        agm_dir = project / ".agm"
        configure_project_dir(agm_dir, embedded=True)

        assert (agm_dir / "deps").is_dir()
        assert (agm_dir / "notes").is_dir()
        assert (agm_dir / "scripts").is_dir()
        assert (agm_dir / "config").is_dir()
        assert (agm_dir / "worktrees").is_dir()

    def test_adds_embedded_layout_entries_to_gitignore(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project = tmp_path / "proj"
        project.mkdir()
        agm_dir = project / ".agm"
        configure_project_dir(agm_dir, embedded=True)

        gitignore = project / ".gitignore"
        assert gitignore.is_file()
        lines = gitignore.read_text(encoding="utf-8").splitlines()
        assert ".agm" in lines
        assert ".agent-files" in lines

    def test_adds_agent_files_to_existing_gitignore(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project = tmp_path / "proj"
        project.mkdir()
        (project / ".gitignore").write_text("*.pyc\n.agm\n", encoding="utf-8")
        agm_dir = project / ".agm"
        configure_project_dir(agm_dir, embedded=True)

        lines = (project / ".gitignore").read_text(encoding="utf-8").splitlines()
        assert ".agm" in lines
        assert ".agent-files" in lines
        assert lines.count(".agm") == 1

    def test_creates_config_files_under_dot_agm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project = tmp_path / "proj"
        project.mkdir()
        agm_dir = project / ".agm"
        configure_project_dir(agm_dir, embedded=True)

        config_dir = agm_dir / "config"
        assert (config_dir / "env.sh").is_file()
        assert (config_dir / "setup.sh").is_file()

    def test_does_not_create_repo_directory_at_top_level(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        project = tmp_path / "proj"
        project.mkdir()
        agm_dir = project / ".agm"
        configure_project_dir(agm_dir, embedded=True)

        assert not (project / "repo").exists()


# ---------------------------------------------------------------------------
# use_embedded_layout
# ---------------------------------------------------------------------------


class TestUseEmbeddedLayout:
    @pytest.mark.parametrize(
        ("existing_repo", "flags", "repo_url", "expected"),
        [
            (False, {"embedded": True}, "", True),
            (False, {"split": True}, "", False),
            (False, {}, "https://github.com/org/repo", False),
            (False, {}, "", False),
            # An existing repository is embedded into, unless a flag or URL says otherwise.
            (True, {}, "", True),
            (True, {"split": True}, "", False),
            (True, {}, "https://github.com/org/repo", False),
        ],
    )
    def test_chooses_the_layout(
        self,
        tmp_path: Path,
        env: dict[str, str],
        existing_repo: bool,
        flags: dict[str, bool],
        repo_url: str,
        expected: bool,
    ) -> None:
        project_dir = tmp_path / "proj"
        if existing_repo:
            init_repo(project_dir, env)
        args = make_args(**flags)
        assert use_embedded_layout(args, project_dir=project_dir, repo_url=repo_url) is expected


# ---------------------------------------------------------------------------
# run – argument validation
# ---------------------------------------------------------------------------


class TestRunArgumentValidation:
    def test_too_many_positional_args_exits(self) -> None:
        args = make_args(["a", "b", "c"])
        with pytest.raises(SystemExit) as exc_info:
            run(args)
        assert exc_info.value.code == 1

    def test_clone_without_repo_url_exits(self, capsys: pytest.CaptureFixture[str]) -> None:
        args = make_args(["myproject"], clone=True)
        with pytest.raises(SystemExit):
            run(args)
        err = capsys.readouterr().err
        assert "REPO_URL" in err
        assert "'myproject'" in err

    def test_branch_without_repo_url_exits(self, capsys: pytest.CaptureFixture[str]) -> None:
        args = make_args([], branch="feat")
        with pytest.raises(SystemExit):
            run(args)
        assert "REPO_URL" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# run – no-repo-url paths (local project init)
# ---------------------------------------------------------------------------


class TestRunLocalInit:
    def test_init_in_cwd_when_no_positional_args(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        args = make_args(split=True)
        run(args)

        assert (tmp_path / "config").is_dir()

    def test_init_with_project_name_creates_subdir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        args = make_args(["myproject"], split=True)
        run(args)

        assert (tmp_path / "myproject" / "config").is_dir()

    def test_single_positional_treated_as_project_name_when_not_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        args = make_args(["notaurl"], split=True)
        run(args)

        assert (tmp_path / "notaurl").is_dir()

    def test_single_positional_treated_as_repo_url_when_looks_like_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cloned: list[list[str]] = []

        def fake_require_success(cmd: list[str], **_kw: object) -> None:
            if cmd[0] == "git" and "clone" in cmd:
                cloned.append(cmd)
                # simulate a clone by creating the target directory
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(init_module, "require_success", fake_require_success)

        url = "https://github.com/org/myrepo"
        args = make_args([url], split=True)
        run(args)

        assert cloned == [["git", "clone", url, str(tmp_path / "repo")]]

    def test_two_positionals_are_project_and_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cloned: list[list[str]] = []

        def fake_require_success(cmd: list[str], **_kw: object) -> None:
            if cmd[0] == "git" and "clone" in cmd:
                cloned.append(cmd)
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(init_module, "require_success", fake_require_success)

        url = "https://github.com/org/myrepo"
        args = make_args(["customname", url], split=True)
        run(args)

        assert cloned == [["git", "clone", url, str(tmp_path / "customname" / "repo")]]


# ---------------------------------------------------------------------------
# run – clone flow
# ---------------------------------------------------------------------------


class TestRunClone:
    def test_clone_derives_project_name_from_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        clone_calls: list[list[str]] = []

        def fake_require_success(cmd: list[str], **_kw: object) -> None:
            if "clone" in cmd:
                clone_calls.append(cmd)
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(init_module, "require_success", fake_require_success)

        url = "https://github.com/org/derived-name.git"
        args = make_args([url], clone=True, split=True)
        run(args)

        assert (tmp_path / "derived-name").is_dir()

    def test_clone_passes_branch_when_provided(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        clone_calls: list[list[str]] = []

        def fake_require_success(cmd: list[str], **_kw: object) -> None:
            if "clone" in cmd:
                clone_calls.append(cmd)
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(init_module, "require_success", fake_require_success)

        url = "https://github.com/org/myrepo.git"
        args = make_args([url], clone=True, branch="dev", split=True)
        run(args)

        assert clone_calls, "git clone should have been called"
        assert "--branch" in clone_calls[0]
        assert "dev" in clone_calls[0]

    def test_clone_errors_when_target_dir_not_empty(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)

        url = "https://github.com/org/myrepo.git"
        # Pre-populate the repo directory with content
        repo_dir = tmp_path / "myrepo" / "repo"
        repo_dir.mkdir(parents=True)
        (repo_dir / "somefile.txt").write_text("content\n", encoding="utf-8")

        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)
        args = make_args([url], clone=True, split=True)

        with pytest.raises(SystemExit):
            run(args)

        assert "already exists" in capsys.readouterr().err

    def test_clone_errors_with_absolute_path_when_repo_dir_outside_cwd(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Use a cwd that is NOT a parent of the repo_dir so that
        # repo_dir.relative_to(Path.cwd()) raises ValueError, exercising the
        # `except ValueError: display_dir = str(repo_dir)` branch.
        cwd_dir = tmp_path / "cwd"
        cwd_dir.mkdir()
        other_root = tmp_path / "other"
        # Create a non-empty repo dir under a completely separate tree
        repo_dir = other_root / "myrepo" / "repo"
        repo_dir.mkdir(parents=True)
        (repo_dir / "somefile.txt").write_text("content\n", encoding="utf-8")

        monkeypatch.chdir(cwd_dir)

        # Use two-positional form so project_dir is an absolute path outside cwd
        url = "https://github.com/org/myrepo.git"
        args = make_args([str(other_root / "myrepo"), url], split=True)
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        with pytest.raises(SystemExit):
            run(args)

        captured = capsys.readouterr()
        assert "already exists" in captured.err
        # The display should be the absolute path string, not a relative one
        assert str(repo_dir) in captured.err

    def test_clone_without_branch_omits_branch_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        clone_calls: list[list[str]] = []

        def fake_require_success(cmd: list[str], **_kw: object) -> None:
            if "clone" in cmd:
                clone_calls.append(cmd)
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(init_module, "require_success", fake_require_success)

        url = "https://github.com/org/myrepo.git"
        args = make_args([url], clone=True, split=True)
        run(args)

        assert clone_calls, "git clone should have been called"
        assert "--branch" not in clone_calls[0]


# ---------------------------------------------------------------------------
# run – embedded layout selection
# ---------------------------------------------------------------------------


class TestRunEmbeddedLayout:
    def test_embedded_flag_chooses_embedded_layout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        args = make_args(["proj"], embedded=True)
        run(args)

        assert (tmp_path / "proj" / ".agm").is_dir()

    def test_split_flag_chooses_split_layout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(init_module, "require_success", lambda _cmd, **_kw: None)

        args = make_args(["proj"], split=True)
        run(args)

        assert (tmp_path / "proj" / "repo").is_dir()
        assert not (tmp_path / "proj" / ".agm").exists()

    @pytest.mark.parametrize("has_commits", [False, True])
    def test_init_commits_the_gitignore_only_in_an_unborn_repository(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        has_commits: bool,
    ) -> None:
        """An unborn repository gets ``.gitignore`` as its first commit; history is left alone."""
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        project = tmp_path / "proj"
        if has_commits:
            init_repo(project, env)
        else:
            project.mkdir()
            git_run(project, ["init", "-q", "-b", "main"], env)
        before = git_output(project, ["rev-list", "--all"], env)
        monkeypatch.chdir(project)

        run(make_args(no_config_git=True, no_notes_git=True, no_scripts_git=True))

        commits = git_output(project, ["rev-list", "--all"], env).splitlines()
        if has_commits:
            assert commits == before.splitlines()
        else:
            assert len(commits) == 1
            committed = git_output(project, ["ls-tree", "--name-only", "HEAD"], env)
            assert committed.splitlines() == [".gitignore"]


# ---------------------------------------------------------------------------
# configure_project_dir – alternative paths
# ---------------------------------------------------------------------------


class TestConfigureProjectDirAlternatives:
    def test_split_repo_gitignore_is_written_after_repo_git_init(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        """The rule lands in both files, which needs the repository to exist first."""
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        project_dir = tmp_path / "proj"
        configure_project_dir(project_dir, embedded=False)

        repo_dir = project_dir / "repo"
        assert (repo_dir / ".gitignore").read_text(encoding="utf-8").splitlines() == [
            ".agent-files"
        ]
        exclude = repo_dir / ".git" / "info" / "exclude"
        assert ".agent-files" in exclude.read_text(encoding="utf-8").splitlines()


# ---------------------------------------------------------------------------
# integration: real git init (split layout)
# ---------------------------------------------------------------------------


class TestConfigureProjectDirRealGit:
    """The layout's repositories, built by real git and read back from disk."""

    @pytest.mark.parametrize(
        ("flags", "repositories"),
        [
            ({}, {"repo", "config", "notes", "scripts"}),
            ({"no_repo_git": True}, {"config", "notes", "scripts"}),
            ({"no_config_git": True, "no_notes_git": True}, {"repo", "scripts"}),
            ({"no_notes_git": True}, {"repo", "config", "scripts"}),
            ({"no_scripts_git": True}, {"repo", "config", "notes"}),
            ({"no_git_init": True}, set()),
        ],
        ids=[
            "all",
            "no-repo-git",
            "no-config-or-notes-git",
            "no-notes-git",
            "no-scripts-git",
            "no-git-init",
        ],
    )
    def test_split_layout_initializes_the_selected_repositories(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        flags: dict[str, bool],
        repositories: set[str],
    ) -> None:
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        project_dir = tmp_path / "proj"
        configure_project_dir(project_dir, embedded=False, **flags)

        initialized = {
            name
            for name in ("repo", "config", "notes", "scripts")
            if git_helpers.is_git_repo(project_dir / name)
        }
        assert initialized == repositories

    def test_the_config_repository_carries_its_initial_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        """Skipping the config repository also skips the commit that fills it."""
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        committed = tmp_path / "committed"
        configure_project_dir(committed, embedded=False)
        skipped = tmp_path / "skipped"
        configure_project_dir(skipped, embedded=False, no_git_init=True)

        tracked = git_output(committed / "config", ["ls-files"], env).split()
        assert "env.sh" in tracked and "setup.sh" in tracked
        assert not (skipped / "config" / ".git").exists()


def _agm(*argv: str) -> Result:
    return CliRunner().invoke(get_command(app), list(argv), prog_name="agm")


class TestInitEmbeddedWithoutRepository:
    def test_creates_a_usable_project_named_after_its_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        monkeypatch.chdir(tmp_path)

        assert _agm("init", "--embedded", "demo").exit_code == 0

        project = tmp_path / "demo"
        assert git_output(project, ["show", "HEAD:.gitignore"], env).splitlines() == [
            ".agm",
            ".agent-files",
        ]
        assert _project_name(project / ".agm" / "config") == "demo"
        monkeypatch.chdir(project)
        assert _agm("workspace", "list").exit_code == 0

    @pytest.mark.parametrize("flag", ["--no-git-init", "--no-repo-git"])
    def test_creates_no_repository_when_told_not_to(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
    ) -> None:
        monkeypatch.chdir(tmp_path)

        assert _agm("init", "--embedded", flag, "demo").exit_code == 0

        assert not (tmp_path / "demo" / ".git").exists()
        assert _project_name(tmp_path / "demo" / ".agm" / "config") == "demo"


def _project_name(config_dir: Path) -> object:
    config = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
    return config["project"]["name"]


@pytest.mark.parametrize(
    ("configured", "expected"), [("custom", "custom"), ("", "demo")], ids=["set", "empty"]
)
def test_running_init_again_keeps_a_configured_project_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str, expected: str
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _agm("init", "demo").exit_code == 0
    config_file = tmp_path / "demo" / "config" / "config.toml"
    config_file.write_text(f'[project]\nname = "{configured}"\n', encoding="utf-8")

    assert _agm("init", "demo").exit_code == 0

    assert _project_name(config_file.parent) == expected
