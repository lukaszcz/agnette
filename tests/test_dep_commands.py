"""Tests for agnette.agm.project.dependency_checkout and the dep remove/switch commands."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import cast

import pytest

import agnette.agm.commands.dep.remove as dep_remove
import agnette.agm.commands.dep.switch as dep_switch
from agnette.agm.cli_support.args import DepRemoveArgs, DepSwitchArgs
from agnette.agm.project.dependency_checkout import main_dep_repo
from agnette.vcs.git import default_branch_from_remote, default_branch_from_repo
from tests._git_helpers import (
    add_linked_worktree,
    clone_local_remote,
    commit_file,
    git_output,
    git_rev,
    git_run,
    init_repo,
)

# ---------------------------------------------------------------------------
# agnette.agm.project.dependency_checkout – default_branch_from_remote
# ---------------------------------------------------------------------------


class TestDefaultBranchFromRemote:
    def test_reports_the_default_branch_of_a_local_repository(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = init_repo(tmp_path / "repo", env)
        assert default_branch_from_remote(str(repo), env=env) == "main"

    def test_reports_a_non_main_default_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = init_repo(tmp_path / "repo", env, branch="develop")
        assert default_branch_from_remote(str(repo), env=env) == "develop"

    def test_exits_when_the_remote_cannot_be_reached(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        with pytest.raises(SystemExit):
            default_branch_from_remote(str(tmp_path / "missing"), env=env)

    def test_exits_when_the_remote_head_is_detached(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        source = init_repo(tmp_path / "source", env)
        bare = tmp_path / "bare.git"
        git_run(None, ["clone", "--bare", "-q", str(source), str(bare)], env)
        # A detached HEAD names no branch, so ls-remote reports no symref line.
        git_run(
            bare,
            ["update-ref", "--no-deref", "HEAD", git_output(source, ["rev-parse", "HEAD"], env)],
            env,
        )

        with pytest.raises(SystemExit):
            default_branch_from_remote(str(bare), env=env)

    # Kept as a behavioral fake: git always prints the target alongside a
    # ``ref:`` line, so a truncated one cannot be produced by a real remote.
    def test_exits_when_ref_line_has_no_parts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def truncated_remote_head(repo_url: str, *, env: dict[str, str] | None = None) -> str:
            return "ref:\n"

        monkeypatch.setattr("agnette.vcs.git.ls_remote_head", truncated_remote_head)
        with pytest.raises(SystemExit):
            default_branch_from_remote("https://github.com/org/repo")


# ---------------------------------------------------------------------------
# agnette.agm.project.dependency_checkout – default_branch_from_repo
# ---------------------------------------------------------------------------


class TestDefaultBranchFromRepo:
    def test_reports_the_default_branch_of_the_checkout(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        _source, clone = clone_local_remote(tmp_path, env)
        assert default_branch_from_repo(clone, env=env) == "main"

    def test_reports_a_non_main_default_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        _source, clone = clone_local_remote(tmp_path, env, default_branch="develop")
        assert default_branch_from_repo(clone, env=env) == "develop"

    def test_a_local_branch_named_like_the_remote_one_changes_nothing(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        _source, clone = clone_local_remote(tmp_path, env)
        git_run(clone, ["branch", "origin/main"], env)
        assert default_branch_from_repo(clone, env=env) == "main"

    def test_exits_when_the_checkout_has_no_origin(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = init_repo(tmp_path / "repo", env)
        with pytest.raises(SystemExit):
            default_branch_from_repo(repo, env=env)


# ---------------------------------------------------------------------------
# agnette.agm.project.dependency_checkout – main_dep_repo
# ---------------------------------------------------------------------------


class TestMainDepRepo:
    def test_returns_first_git_repo_dir(self, tmp_path: Path, env: dict[str, str]) -> None:
        dep_dir = tmp_path / "mydep"
        repo_dir = dep_dir / "repo"
        # A directory that merely carries a .git entry sorts first but is not a
        # checkout, so it must be skipped.
        (dep_dir / "broken" / ".git").mkdir(parents=True)
        git_run(None, ["init", "-q", "-b", "main", str(repo_dir)], env)

        assert main_dep_repo(dep_dir) == repo_dir

    def test_returns_first_sorted_git_repo_among_many(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        dep_dir = tmp_path / "mydep"
        git_run(None, ["init", "-q", "-b", "main", str(dep_dir / "alpha")], env)
        git_run(None, ["init", "-q", "-b", "main", str(dep_dir / "beta")], env)

        # sorted order: alpha < beta → should return alpha
        assert main_dep_repo(dep_dir) == dep_dir / "alpha"

    def test_returns_main_checkout_when_linked_worktree_sorts_first(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        dep_dir = tmp_path / "mydep"
        repo_dir = init_repo(dep_dir / "main", env)
        add_linked_worktree(repo_dir, dep_dir / "aaa", env, branch="feature")

        assert main_dep_repo(dep_dir) == repo_dir

    def test_exits_when_no_git_repo_found(self, tmp_path: Path) -> None:
        dep_dir = tmp_path / "mydep"
        (dep_dir / "notrepo").mkdir(parents=True)

        with pytest.raises(SystemExit):
            main_dep_repo(dep_dir)

    def test_exits_when_dep_dir_is_empty(self, tmp_path: Path) -> None:
        dep_dir = tmp_path / "mydep"
        dep_dir.mkdir()

        with pytest.raises(SystemExit):
            main_dep_repo(dep_dir)


# ---------------------------------------------------------------------------
# agnette.agm.commands.dep.remove – run
# ---------------------------------------------------------------------------


def _branches(repo: Path, env: dict[str, str]) -> set[str]:
    """Return the repository's branch names."""

    return set(git_output(repo, ["branch", "--format=%(refname:short)"], env).split())


def _worktree_paths(repo: Path, env: dict[str, str]) -> set[Path]:
    """Return the resolved paths of every worktree git still tracks for *repo*."""

    listing = git_output(repo, ["worktree", "list", "--porcelain"], env).splitlines()
    return {
        Path(line[len("worktree ") :]).resolve() for line in listing if line.startswith("worktree ")
    }


class TestDepRemoveRun:
    def _dep_project(self, tmp_path: Path, env: dict[str, str]) -> tuple[Path, Path, Path]:
        """Build a real project whose ``deps/mylib/main`` is a git repository."""
        project_dir = tmp_path / "project"
        init_repo(project_dir / "repo", env)
        dep_dir = project_dir / "deps" / "mylib"
        return project_dir, dep_dir, init_repo(dep_dir / "main", env)

    @pytest.mark.parametrize(
        ("scenario", "remove_all", "target"),
        [
            ("parent", True, ".."),
            ("traversal", False, "mylib/../other"),
            ("external-symlink", True, "escape"),
            ("deps-root-symlink", True, "escape"),
            ("external-worktree", True, "mylib"),
        ],
    )
    def test_unsafe_removal_preserves_every_checkout(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        scenario: str,
        remove_all: bool,
        target: str,
    ) -> None:
        project_dir = tmp_path / "project"
        project_repo = init_repo(project_dir / "repo", env)
        deps_dir = project_dir / "deps"
        dep_repo = init_repo(deps_dir / "mylib" / "main", env)
        preserved = [project_repo / "README.md", dep_repo / "README.md"]

        if scenario == "traversal":
            other = add_linked_worktree(dep_repo, deps_dir / "other", env, branch="other")
            preserved.append(other / "README.md")
        elif scenario == "external-symlink":
            outside_repo = init_repo(tmp_path / "outside" / "main", env)
            outside_worktree = add_linked_worktree(
                outside_repo,
                tmp_path / "outside" / "feature",
                env,
                branch="feature",
            )
            (deps_dir / "escape").symlink_to(outside_repo.parent, target_is_directory=True)
            preserved.extend([outside_repo / "README.md", outside_worktree / "README.md"])
        elif scenario == "deps-root-symlink":
            (deps_dir / "escape").symlink_to(deps_dir, target_is_directory=True)
        elif scenario == "external-worktree":
            outside_worktree = add_linked_worktree(
                dep_repo,
                tmp_path / "outside-worktree",
                env,
                branch="external",
            )
            preserved.append(outside_worktree / "README.md")

        monkeypatch.chdir(project_dir)
        with pytest.raises(SystemExit):
            dep_remove.run(DepRemoveArgs(all=remove_all, target=target))

        assert all(marker.is_file() for marker in preserved)

    @pytest.mark.parametrize(
        ("checkout", "branch", "target"),
        [
            ("checkout-dir", "feature", "mylib/feature"),
            ("feat/x", "feat/x", "mylib/feat/x"),
            ("feat-a", "different-branch-name", "mylib/feat-a"),
        ],
        ids=["by-branch", "nested-ref", "by-path"],
    )
    def test_removes_the_selected_worktree_and_its_branch(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        checkout: str,
        branch: str,
        target: str,
    ) -> None:
        """A target names a checkout either by its branch or by its directory."""
        project_dir, dep_dir, repo = self._dep_project(tmp_path, env)
        worktree = add_linked_worktree(repo, dep_dir / checkout, env, branch=branch)
        kept = add_linked_worktree(repo, dep_dir / "kept", env, branch="kept")

        monkeypatch.chdir(project_dir)
        dep_remove.run(DepRemoveArgs(all=False, target=target))

        assert not worktree.exists()
        assert branch not in _branches(repo, env)
        assert _worktree_paths(repo, env) == {repo.resolve(), kept.resolve()}
        assert (kept / "README.md").is_file()

    def test_removes_a_detached_checkout_without_deleting_any_branch(
        self, tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project_dir, dep_dir, repo = self._dep_project(tmp_path, env)
        detached = dep_dir / "detached"
        git_run(repo, ["worktree", "add", "--detach", str(detached), "HEAD", "-q"], env)
        before = _branches(repo, env)

        monkeypatch.chdir(project_dir)
        dep_remove.run(DepRemoveArgs(all=False, target="mylib/detached"))

        assert not detached.exists()
        assert _branches(repo, env) == before
        assert _worktree_paths(repo, env) == {repo.resolve()}

    def test_remove_all_removes_every_linked_worktree_and_the_dep_dir(
        self, tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project_dir, dep_dir, repo = self._dep_project(tmp_path, env)
        add_linked_worktree(repo, dep_dir / "feat-a", env, branch="feat-a")
        add_linked_worktree(repo, dep_dir / "feat-b", env, branch="feat-b")

        monkeypatch.chdir(project_dir)
        dep_remove.run(DepRemoveArgs(all=True, target="mylib"))

        assert not dep_dir.exists()
        assert (project_dir / "repo" / "README.md").is_file()

    def test_remove_all_keeps_everything_when_a_worktree_is_detached(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A detached checkout has no branch to restore it from, so nothing is removed."""
        project_dir, dep_dir, repo = self._dep_project(tmp_path, env)
        attached = add_linked_worktree(repo, dep_dir / "feat-a", env, branch="feat-a")
        detached = dep_dir / "detached"
        git_run(repo, ["worktree", "add", "--detach", str(detached), "HEAD", "-q"], env)

        monkeypatch.chdir(project_dir)
        with pytest.raises(SystemExit):
            dep_remove.run(DepRemoveArgs(all=True, target="mylib"))

        assert "agm dep rm mylib/detached" in capsys.readouterr().err
        assert _worktree_paths(repo, env) == {
            repo.resolve(),
            attached.resolve(),
            detached.resolve(),
        }
        assert (attached / "README.md").is_file()

    @pytest.mark.parametrize("state", ["unmerged", "dirty", "locked", "submodule"])
    @pytest.mark.parametrize(
        ("remove_all", "target"), [(True, "mylib"), (False, "mylib/feat-b")], ids=["all", "one"]
    )
    def test_refused_removal_changes_nothing(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        state: str,
        remove_all: bool,
        target: str,
    ) -> None:
        """Every worktree is checked first, so one that cannot go keeps the others too."""
        project_dir, dep_dir, repo = self._dep_project(tmp_path, env)
        config_dir = self._declare(project_dir, env, {"config.toml": 'mylib = "feat-b"\n'})
        submodule = ["-c", "protocol.file.allow=always", "submodule", "--quiet"]
        if state == "submodule":
            library = init_repo(tmp_path / "library", env)
            git_run(repo, [*submodule, "add", str(library), "library"], env)
            git_run(repo, ["commit", "-q", "-m", "add a submodule"], env)
        add_linked_worktree(repo, dep_dir / "feat-a", env, branch="feat-a")
        kept = add_linked_worktree(repo, dep_dir / "feat-b", env, branch="feat-b")
        if state == "submodule":
            git_run(kept, [*submodule, "update", "--init"], env)
        elif state == "unmerged":
            commit_file(kept, env, name="work.txt")
        elif state == "dirty":
            (kept / "work.txt").write_text("work\n", encoding="utf-8")
        else:
            git_run(repo, ["worktree", "lock", str(kept)], env)
        paths = _worktree_paths(repo, env)
        branches = _branches(repo, env)
        config_head = git_rev(config_dir, env)

        monkeypatch.chdir(project_dir)
        with pytest.raises(SystemExit) as exc_info:
            dep_remove.run(DepRemoveArgs(all=remove_all, target=target))

        assert exc_info.value.code == 1
        assert _worktree_paths(repo, env) == paths
        assert _branches(repo, env) == branches
        assert all((path / "README.md").is_file() for path in paths)
        assert git_rev(config_dir, env) == config_head
        assert self._deps(config_dir, "config.toml") == {"mylib": "feat-b"}

    def _declare(self, project_dir: Path, env: dict[str, str], tables: dict[str, str]) -> Path:
        """Commit each ``[deps]`` body of *tables*, keyed by config path, in a config repo."""
        config_dir = init_repo(project_dir / "config", env)
        for config_path, table in tables.items():
            (config_dir / config_path).parent.mkdir(parents=True, exist_ok=True)
            commit_file(config_dir, env, name=config_path, content=f"[deps]\n{table}")
        return config_dir

    def _deps(self, config_dir: Path, config_path: str) -> object:
        with (config_dir / config_path).open("rb") as handle:
            return tomllib.load(handle).get("deps")

    @pytest.mark.parametrize(
        ("remove_all", "target"), [(True, "mylib"), (False, "mylib/repo")], ids=["all", "repo"]
    )
    def test_removing_a_dependency_removes_its_config_entries(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        remove_all: bool,
        target: str,
    ) -> None:
        """Regression: every config kept selecting the removed dependency."""
        project_dir, _dep_dir, _repo = self._dep_project(tmp_path, env)
        config_dir = self._declare(
            project_dir,
            env,
            {
                "config.toml": 'mylib = "main"\nother = "main"\n',
                "worktrees/feat/config.toml": 'mylib = "main"\n',
            },
        )

        monkeypatch.chdir(project_dir)
        dep_remove.run(DepRemoveArgs(all=remove_all, target=target))

        assert self._deps(config_dir, "config.toml") == {"other": "main"}
        assert self._deps(config_dir, "worktrees/feat/config.toml") == {}
        assert git_output(config_dir, ["status", "--porcelain"], env) == ""
        out = capsys.readouterr().out
        assert "config/config.toml" in out
        assert "config/worktrees/feat/config.toml" in out

    def test_removing_a_selected_worktree_selects_the_main_checkout(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Regression: a workspace kept selecting the removed checkout."""
        project_dir, dep_dir, repo = self._dep_project(tmp_path, env)
        add_linked_worktree(repo, dep_dir / "feature", env, branch="feature")
        add_linked_worktree(repo, dep_dir / "kept", env, branch="kept")
        config_dir = self._declare(
            project_dir,
            env,
            {
                "config.toml": 'mylib = "kept"\n',
                "worktrees/feat/config.toml": 'mylib = "feature"\n',
            },
        )

        monkeypatch.chdir(project_dir)
        dep_remove.run(DepRemoveArgs(all=False, target="mylib/feature"))

        assert self._deps(config_dir, "config.toml") == {"mylib": "kept"}
        assert self._deps(config_dir, "worktrees/feat/config.toml") == {"mylib": "main"}
        assert git_output(config_dir, ["status", "--porcelain"], env) == ""
        out = capsys.readouterr().out
        assert "config/config.toml" not in out
        assert "config/worktrees/feat/config.toml" in out

    def test_exits_when_dep_dir_does_not_exist(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        project_dir, _dep_dir, _repo = self._dep_project(tmp_path, env)

        monkeypatch.chdir(project_dir)
        with pytest.raises(SystemExit):
            dep_remove.run(DepRemoveArgs(all=False, target="mylyb/feature"))
        assert "did you mean 'mylib'" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("target", "remove_all", "identifiers"),
        [
            ("mylib", False, ("DEP/BRANCH",)),
            ("mylib/", False, ("DEP/BRANCH",)),
            ("mylib", False, ("agm dep rm --all mylib",)),
            ("mylib/branch", True, ("--all", "DEP")),
            ("/branch", False, ("/branch",)),
            ("", False, ("dependency",)),
        ],
    )
    def test_invalid_targets_report_target_usage_outside_a_project(
        self,
        tmp_path: Path,
        target: str,
        remove_all: bool,
        identifiers: tuple[str, ...],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)

        with pytest.raises(SystemExit) as raised:
            dep_remove.run(DepRemoveArgs(all=remove_all, target=target))

        assert raised.value.code == 1
        diagnostic = capsys.readouterr().err
        assert diagnostic.startswith("error:")
        assert all(identifier in diagnostic for identifier in identifiers)

    @pytest.mark.parametrize("ref", ["repo", "main"], ids=["by-name", "by-path"])
    def test_removing_the_main_checkout_removes_the_whole_dependency(
        self, tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch, ref: str
    ) -> None:
        """``repo`` names the main checkout, whatever directory it actually lives in."""
        project_dir, dep_dir, _repo = self._dep_project(tmp_path, env)

        monkeypatch.chdir(project_dir)
        dep_remove.run(DepRemoveArgs(all=False, target=f"mylib/{ref}"))

        assert not dep_dir.exists()

    def test_removing_the_main_checkout_exits_while_linked_worktrees_exist(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        project_dir, dep_dir, repo = self._dep_project(tmp_path, env)
        worktree = add_linked_worktree(repo, dep_dir / "feature", env, branch="feature")

        monkeypatch.chdir(project_dir)
        with pytest.raises(SystemExit):
            dep_remove.run(DepRemoveArgs(all=False, target="mylib/repo"))

        err = capsys.readouterr().err
        assert "deps/mylib/feature" in err
        assert "agm dep rm --all mylib" in err
        assert (repo / "README.md").is_file()
        assert (worktree / "README.md").is_file()

    def test_exits_when_no_checkout_matches_the_target(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        project_dir, dep_dir, repo = self._dep_project(tmp_path, env)
        other = add_linked_worktree(repo, dep_dir / "other-checkout", env, branch="other")

        monkeypatch.chdir(project_dir)
        with pytest.raises(SystemExit):
            dep_remove.run(DepRemoveArgs(all=False, target="mylib/nonexistent"))

        assert "'other-checkout'" in capsys.readouterr().err
        assert _worktree_paths(repo, env) == {repo.resolve(), other.resolve()}


# ---------------------------------------------------------------------------
# agnette.agm.commands.dep.switch – run
# ---------------------------------------------------------------------------


class TestDepSwitchRun:
    def _setup_dep(self, tmp_path: Path, env: dict[str, str]) -> tuple[Path, Path, Path]:
        project_dir = tmp_path / "project"
        init_repo(project_dir / "repo", env)
        config_dir = init_repo(project_dir / "config", env)
        commit_file(
            config_dir,
            env,
            name="config.toml",
            content='[deps]\nmylib = "repo"\nother = "kept"\n[project]\nname = "sample"\n',
        )
        dep_dir = project_dir / "deps" / "mylib"
        _source, repo_path = clone_local_remote(
            tmp_path, env, clone_name=str(dep_dir / "repo"), default_branch="develop"
        )
        return project_dir, dep_dir, repo_path

    def _assert_config(
        self,
        project_dir: Path,
        env: dict[str, str],
        checkout: str,
        *,
        workspace: str | None = None,
    ) -> None:
        config_dir = project_dir / "config"
        config_path = "config.toml" if workspace is None else f"worktrees/{workspace}/config.toml"
        content = (config_dir / config_path).read_text(encoding="utf-8")
        assert cast(dict[str, object], tomllib.loads(content)) == {
            "deps": {"mylib": checkout, "other": "kept"},
            "project": {"name": "sample"},
        }
        assert git_output(config_dir, ["show", f"HEAD:{config_path}"], env) == content.strip()
        assert git_output(config_dir, ["status", "--porcelain"], env) == ""

    @pytest.mark.parametrize("checkout", ["feature", "group/feature"])
    @pytest.mark.parametrize("workspace", [None, "topic"])
    def test_switches_to_existing_checkout_updates_only_current_workspace_config(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        checkout: str,
        workspace: str | None,
    ) -> None:
        project_dir, dep_dir, repo_path = self._setup_dep(tmp_path, env)
        existing_wt = add_linked_worktree(repo_path, dep_dir / checkout, env, branch="feature")
        config_dir = project_dir / "config"
        original_config = (config_dir / "config.toml").read_text(encoding="utf-8")
        cwd = project_dir / "repo"
        if workspace is not None:
            cwd = add_linked_worktree(
                cwd, project_dir / "worktrees" / workspace, env, branch=workspace
            )
            (config_dir / "worktrees" / workspace).mkdir(parents=True)
            commit_file(
                config_dir, env, name=f"worktrees/{workspace}/config.toml", content=original_config
            )
        before_worktrees = _worktree_paths(repo_path, env)
        before_head = git_rev(existing_wt, env)
        monkeypatch.chdir(cwd)

        dep_switch.run(DepSwitchArgs(dep="mylib", branch="feature", create_branch=False))

        self._assert_config(project_dir, env, checkout, workspace=workspace)
        assert _worktree_paths(repo_path, env) == before_worktrees
        assert git_rev(existing_wt, env) == before_head
        if workspace is not None:
            assert (config_dir / "config.toml").read_text(encoding="utf-8") == original_config

    def test_existing_checkout_path_takes_priority_over_branch_match(
        self, tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project_dir, dep_dir, repo_path = self._setup_dep(tmp_path, env)
        branch_match = add_linked_worktree(
            repo_path, dep_dir / "branch-checkout", env, branch="feature"
        )
        path_match = add_linked_worktree(repo_path, dep_dir / "feature", env, branch="other-branch")
        monkeypatch.chdir(project_dir)

        dep_switch.run(DepSwitchArgs(dep="mylib", branch="feature", create_branch=False))

        self._assert_config(project_dir, env, "feature")
        assert git_output(path_match, ["branch", "--show-current"], env) == "other-branch"
        assert git_output(branch_match, ["branch", "--show-current"], env) == "feature"

    @pytest.mark.parametrize("location", ["dep-root", "outside"])
    def test_rejects_a_branch_checked_out_outside_the_dependency_checkouts(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        location: str,
    ) -> None:
        project_dir, dep_dir, repo_path = self._setup_dep(tmp_path, env)
        if location == "dep-root":
            relocated = tmp_path / "relocated"
            repo_path.rename(relocated)
            dep_dir.rmdir()
            worktree = add_linked_worktree(relocated, dep_dir, env, branch="feature")
            relocated.rename(repo_path)
            git_run(repo_path, ["worktree", "repair"], env)
        else:
            worktree = add_linked_worktree(repo_path, tmp_path / "outside", env, branch="feature")
        before_worktrees = _worktree_paths(repo_path, env)
        config_head = git_rev(project_dir / "config", env)
        monkeypatch.chdir(project_dir)

        with pytest.raises(SystemExit) as raised:
            dep_switch.run(
                DepSwitchArgs(dep="mylib", branch="feature", create_branch=False, no_fetch=True)
            )

        assert raised.value.code != 0
        # The branch exists, so nothing may suggest creating it.
        assert "hint:" not in capsys.readouterr().err
        self._assert_config(project_dir, env, "repo")
        assert git_rev(project_dir / "config", env) == config_head
        assert _worktree_paths(repo_path, env) == before_worktrees
        assert not (dep_dir / "feature").exists()
        assert (worktree / "README.md").is_file()

    def test_exits_when_dep_dir_missing(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        project_dir, _dep_dir, _repo_path = self._setup_dep(tmp_path, env)
        config_head = git_rev(project_dir / "config", env)
        monkeypatch.chdir(project_dir)

        with pytest.raises(SystemExit) as raised:
            dep_switch.run(DepSwitchArgs(dep="nonexistent", branch="feature", create_branch=False))

        assert raised.value.code == 1
        err = capsys.readouterr().err
        assert "'mylib'" in err
        assert err.count("error:") == 1
        assert not (project_dir / "deps" / "nonexistent").exists()
        self._assert_config(project_dir, env, "repo")
        assert git_rev(project_dir / "config", env) == config_head

    def test_exits_when_target_dir_already_exists(
        self, tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project_dir, dep_dir, repo_path = self._setup_dep(tmp_path, env)
        target = dep_dir / "new-branch"
        target.mkdir()
        marker = target / "keep.txt"
        marker.write_text("not a checkout\n", encoding="utf-8")
        config_head = git_rev(project_dir / "config", env)
        monkeypatch.chdir(project_dir)

        with pytest.raises(SystemExit) as raised:
            dep_switch.run(DepSwitchArgs(dep="mylib", branch="new-branch", create_branch=False))

        assert raised.value.code == 1
        assert marker.read_text(encoding="utf-8") == "not a checkout\n"
        assert _worktree_paths(repo_path, env) == {repo_path.resolve()}
        self._assert_config(project_dir, env, "repo")
        assert git_rev(project_dir / "config", env) == config_head

    def test_failed_switch_to_a_nested_branch_leaves_no_directory(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        project_dir, dep_dir, repo_path = self._setup_dep(tmp_path, env)
        before = sorted(path.name for path in dep_dir.iterdir())
        config_head = git_rev(project_dir / "config", env)
        monkeypatch.chdir(project_dir)

        with pytest.raises(SystemExit):
            dep_switch.run(DepSwitchArgs(dep="mylib", branch="feat/missing", create_branch=False))

        err = capsys.readouterr().err
        assert "'feat/missing'" in err
        assert "--fetch" in err
        assert sorted(path.name for path in dep_dir.iterdir()) == before
        assert _worktree_paths(repo_path, env) == {repo_path.resolve()}
        self._assert_config(project_dir, env, "repo")
        assert git_rev(project_dir / "config", env) == config_head

    @pytest.mark.parametrize("no_fetch", [True, False])
    def test_adds_worktree_for_existing_remote_branch(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        no_fetch: bool,
    ) -> None:
        project_dir, dep_dir, repo_path = self._setup_dep(tmp_path, env)
        source = tmp_path / "source"
        git_run(source, ["checkout", "-qb", "feature"], env)
        commit_file(source, env, name="feature.txt", content="cached version\n")
        git_run(repo_path, ["fetch", "-q"], env)
        cached_head = git_rev(source, env)
        commit_file(source, env, name="feature.txt", content="new remote version\n")
        remote_head = git_rev(source, env)
        monkeypatch.chdir(project_dir)

        dep_switch.run(
            DepSwitchArgs(dep="mylib", branch="feature", create_branch=False, no_fetch=no_fetch)
        )

        worktree = dep_dir / "feature"
        assert git_rev(worktree, env) == (cached_head if no_fetch else remote_head)
        assert (worktree / "feature.txt").read_text(encoding="utf-8") == (
            "cached version\n" if no_fetch else "new remote version\n"
        )
        assert git_output(worktree, ["branch", "--show-current"], env) == "feature"
        assert _worktree_paths(repo_path, env) == {repo_path.resolve(), worktree.resolve()}
        self._assert_config(project_dir, env, "feature")

    @pytest.mark.parametrize("no_fetch", [True, False])
    def test_creates_new_branch_from_default(
        self,
        tmp_path: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        no_fetch: bool,
    ) -> None:
        project_dir, dep_dir, repo_path = self._setup_dep(tmp_path, env)
        default_head = git_rev(repo_path, env)
        git_run(repo_path, ["checkout", "-qb", "unrelated"], env)
        commit_file(repo_path, env, name="unrelated.txt")
        commit_file(tmp_path / "source", env, name="remote-only.txt")
        remote_head = git_rev(tmp_path / "source", env)
        monkeypatch.chdir(project_dir)

        dep_switch.run(
            DepSwitchArgs(dep="mylib", branch="new/feat", create_branch=True, no_fetch=no_fetch)
        )

        worktree = dep_dir / "new" / "feat"
        assert git_rev(worktree, env) == default_head
        assert git_output(worktree, ["branch", "--show-current"], env) == "new/feat"
        assert not (worktree / "unrelated.txt").exists()
        assert git_rev(repo_path, env, "origin/develop") == (
            default_head if no_fetch else remote_head
        )
        assert _worktree_paths(repo_path, env) == {repo_path.resolve(), worktree.resolve()}
        self._assert_config(project_dir, env, "new/feat")
