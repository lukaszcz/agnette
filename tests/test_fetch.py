"""Real-git repository discovery tests for sync commands."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import agnette.agm.commands.sync.fetch as fetch_cmd


def _init_git_repo(path: Path) -> None:
    """Initialize a minimal git repository at *path* (no commits needed)."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)


class TestFetchProjectRepos:
    """Repository discovery against the filesystem and git, without mocks."""

    def test_returns_main_repo_only_without_deps_dir(self, tmp_path: Path) -> None:
        project_dir = tmp_path / "proj"
        repo_dir = project_dir / "repo"
        _init_git_repo(repo_dir)

        assert fetch_cmd.project_git_repos(project_dir) == [repo_dir]

    def test_a_project_without_a_repo_is_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project_dir = tmp_path / "acme"
        (project_dir / "repo").mkdir(parents=True)

        with pytest.raises(SystemExit) as raised:
            fetch_cmd.project_git_repos(project_dir)

        assert raised.value.code == 1
        assert "acme/repo" in capsys.readouterr().err

    def test_returns_main_repo_and_dependency_repos(self, tmp_path: Path) -> None:
        project_dir = tmp_path / "proj"
        repo_dir = project_dir / "repo"
        dep1_repo = project_dir / "deps" / "libfoo" / "main"
        _init_git_repo(repo_dir)
        _init_git_repo(dep1_repo)

        assert fetch_cmd.project_git_repos(project_dir) == [repo_dir, dep1_repo]

    def test_a_directory_git_does_not_accept_is_no_dependency_repo(self, tmp_path: Path) -> None:
        project_dir = tmp_path / "proj"
        _init_git_repo(project_dir / "repo")
        (project_dir / "deps" / "mylib" / "broken" / ".git").mkdir(parents=True)
        working = project_dir / "deps" / "mylib" / "main"
        _init_git_repo(working)

        assert fetch_cmd.project_git_repos(project_dir) == [project_dir / "repo", working]

    def test_embedded_project_ignores_main_repo_directories_during_dependency_discovery(
        self, tmp_path: Path
    ) -> None:
        repo_dir = tmp_path / "proj"
        project_dir = repo_dir / ".agm"
        dep_repo = project_dir / "deps" / "lib" / "release" / "v1"
        _init_git_repo(repo_dir)
        _init_git_repo(dep_repo)

        assert fetch_cmd.project_git_repos(project_dir) == [repo_dir, dep_repo]
