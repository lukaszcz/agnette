"""Comprehensive tests for agnette.vcs.git."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.vcs.git import (
    WorktreeInfo,
    branch_can_delete,
    branch_delete,
    branch_upstream,
    checkout_root,
    create_tracking_branch,
    current_branch,
    default_branch_from_remote,
    default_branch_from_repo,
    default_remote_branch_ref,
    exact_repo_root,
    fetch,
    fetch_output,
    fetch_prune_all,
    find_checkout_root,
    find_first_git_repo,
    first_git_repo,
    git_common_dir,
    has_commits,
    has_staged_changes,
    is_git_repo,
    local_branch_exists,
    ls_remote_head,
    merge,
    names_commit,
    remote_unmerged_branches,
    remotes_with_branch,
    repo_name_from_url,
    unique_remote_branch_ref,
    worktree_add,
    worktree_has_submodules,
    worktree_is_clean,
    worktree_list,
    worktree_prune,
    worktree_remove,
)
from tests._git_helpers import (
    add_linked_worktree,
    clone_local_remote,
    clone_with_fork_remote,
    commit_file,
    git_output,
    git_run,
    init_repo,
    write_file,
)


def _plain(repo: Path, _env: dict[str, str]) -> Path:
    return repo


def _plain_file(repo: Path, _env: dict[str, str]) -> Path:
    return repo / "README.md"


def _git_directory(repo: Path, _env: dict[str, str]) -> Path:
    return repo / ".git" / "refs"


def _linked_worktree(repo: Path, env: dict[str, str]) -> Path:
    return add_linked_worktree(repo, repo / "nested" / "linked", env, branch="topic/one")


def _linked_worktree_of_a_bare_repository(repo: Path, env: dict[str, str]) -> Path:
    git_run(repo, ["config", "core.bare", "true"], env)
    return _linked_worktree(repo, env)


def _detached(repo: Path, env: dict[str, str]) -> Path:
    git_run(repo, ["checkout", "-q", "--detach"], env)
    return repo


def _nested_repository(repo: Path, env: dict[str, str]) -> Path:
    return init_repo(repo / "inner", env, branch="other")


def _nested_bare_repository(repo: Path, env: dict[str, str]) -> Path:
    git_run(repo, ["init", "-q", "--bare", "inner.git"], env)
    return repo / "inner.git"


def _submodule(repo: Path, env: dict[str, str]) -> Path:
    source = init_repo(repo.parent / "source", env)
    allow = ["-c", "protocol.file.allow=always"]
    git_run(repo, [*allow, "submodule", "add", "-q", str(source), "part"], env)
    return repo / "part"


def _configured_work_tree(repo: Path, env: dict[str, str]) -> Path:
    (repo.parent / "elsewhere").mkdir()
    git_run(repo, ["config", "core.worktree", str(repo.parent / "elsewhere")], env)
    return repo


def _invalid_git_directory(repo: Path, _env: dict[str, str]) -> Path:
    (repo / "inner" / ".git").mkdir(parents=True)
    return repo / "inner"


def _dangling_git_file(repo: Path, _env: dict[str, str]) -> Path:
    (repo / "inner").mkdir()
    write_file(repo, "inner/.git", "gitdir: /nonexistent\n")
    return repo / "inner"


def _named_by_variable(repo: Path, env: dict[str, str]) -> Path:
    other = init_repo(repo.parent / "other", env, branch="other")
    env["GIT_DIR"] = str(other / ".git")
    return repo


def _beneath_a_ceiling(repo: Path, env: dict[str, str]) -> Path:
    (repo / "fenced" / "below").mkdir(parents=True)
    env["GIT_CEILING_DIRECTORIES"] = str(repo / "fenced")
    return repo / "fenced" / "below"


def _at_a_ceiling(repo: Path, env: dict[str, str]) -> Path:
    env["GIT_CEILING_DIRECTORIES"] = str(repo)
    return repo


def _at_the_file_system_root(_repo: Path, env: dict[str, str]) -> Path:
    del env["GIT_CEILING_DIRECTORIES"]
    return Path("/")


def _through_a_link(repo: Path, _env: dict[str, str]) -> Path:
    (repo / "src").mkdir()
    (repo.parent / "link").symlink_to(repo / "src")
    return repo.parent / "link"


_PLACES = [
    _plain,
    _plain_file,
    _git_directory,
    _linked_worktree,
    _linked_worktree_of_a_bare_repository,
    _detached,
    _nested_repository,
    _nested_bare_repository,
    _submodule,
    _configured_work_tree,
    _invalid_git_directory,
    _dangling_git_file,
    _named_by_variable,
    _beneath_a_ceiling,
    _at_a_ceiling,
    _at_the_file_system_root,
    _through_a_link,
]


# ---------------------------------------------------------------------------
# find_checkout_root / exact_repo_root
# ---------------------------------------------------------------------------


class TestFindCheckoutRoot:
    def test_returns_none_for_missing_path(self, tmp_path: Path) -> None:
        assert find_checkout_root(tmp_path / "missing") is None

    def test_returns_none_for_plain_dir(self, tmp_path: Path) -> None:
        # A plain directory that is not inside any git repo → None.
        plain = tmp_path / "plain"
        plain.mkdir()
        assert find_checkout_root(plain) is None

    def test_returns_repo_root(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        assert find_checkout_root(repo, env=env) == repo

    def test_returns_repo_root_from_subdir(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        subdir = repo / "src"
        subdir.mkdir()
        assert find_checkout_root(subdir, env=env) == repo

    @pytest.mark.parametrize("arrange", _PLACES)
    def test_agrees_with_git_wherever_it_is_asked(
        self,
        tmp_path: Path,
        env: dict[str, str],
        arrange: Callable[[Path, dict[str, str]], Path],
    ) -> None:
        init_repo(tmp_path / "repo", env)
        place = arrange(tmp_path / "repo", env)
        answers = [
            subprocess.run(
                ["git", "-C", str(place), *query], env=env, capture_output=True, text=True
            )
            for query in (["rev-parse", "--show-toplevel"], ["branch", "--show-current"])
        ]
        root = find_checkout_root(place, env=env)
        if answers[0].returncode:
            assert root is None
        else:
            assert root == Path(answers[0].stdout.strip())
            assert current_branch(place, env=env) == (answers[1].stdout.strip() or "HEAD")

    @pytest.mark.parametrize("branch", ["main", "topic/one"])
    def test_an_ordinary_checkout_is_recognized_without_running_git(
        self, tmp_path: Path, env: dict[str, str], branch: str
    ) -> None:
        main = init_repo(tmp_path / "repo", env)
        place = (
            main
            if branch == "main"
            else add_linked_worktree(main, tmp_path / "linked", env, branch=branch)
        )
        without_git = {**env, "PATH": str(tmp_path / "empty")}
        assert find_checkout_root(place, env=without_git) == place
        assert current_branch(place, env=without_git) == branch


class TestExactRepoRoot:
    def test_returns_path_for_exact_repo_root(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        assert exact_repo_root(repo, env=env) == repo

    def test_returns_none_for_subdir_of_repo(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        subdir = repo / "src"
        subdir.mkdir()
        assert exact_repo_root(subdir, env=env) is None

    def test_returns_none_for_plain_dir(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        assert exact_repo_root(plain) is None


class TestGenericGitProbeHelpers:
    def test_has_commits_returns_false_for_unborn_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, env=env, check=True)

        assert has_commits(repo, env=env) is False

    def test_has_commits_returns_true_after_initial_commit(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)

        assert has_commits(repo, env=env) is True

    def test_has_staged_changes_exits_when_git_fails(
        self, tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = init_repo(tmp_path / "repo", env)
        outside = tmp_path / "outside"

        with pytest.raises(SystemExit) as raised:
            has_staged_changes(repo, [outside], env=env)

        assert raised.value.code == 128
        assert str(outside) in capsys.readouterr().err

    def test_has_staged_changes_returns_false_when_nothing_staged(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        # Nothing staged after the initial commit.
        assert has_staged_changes(repo, [repo / "README.md"], env=env) is False

    def test_has_staged_changes_returns_true_when_file_staged(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        new_file = repo / "new.txt"
        new_file.write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "new.txt"], cwd=repo, env=env, check=True)
        assert has_staged_changes(repo, [new_file], env=env) is True


# ---------------------------------------------------------------------------
# repo_name_from_url
# ---------------------------------------------------------------------------


class TestRepoNameFromUrl:
    """The name `agm init --clone` and `agm dep new` give a repository's directory."""

    @pytest.mark.parametrize(
        ("url", "name"),
        [
            ("https://github.com/org/mylib", "mylib"),
            ("https://github.com/org/mylib.git", "mylib"),
            ("https://github.com/org/mylib/", "mylib"),
            ("https://github.com/org/mylib.git//", "mylib"),
            ("https://github.com/org/mylib.git.git", "mylib.git"),
            ("ssh://git@github.com/org/my-lib.git", "my-lib"),
            ("git://example.com/my_lib", "my_lib"),
            ("git@github.com:org/mylib.git", "mylib"),
            ("git@github.com:org/mylib", "mylib"),
            ("git@github.com:mylib.git", "mylib"),
            ("host:mylib", "mylib"),
            ("/home/user/repos/mylib", "mylib"),
            ("../repos/mylib.git", "mylib"),
            ("./dir:with-colon/mylib", "mylib"),
            ("mylib.git", "mylib"),
            ("mylib", "mylib"),
            ("projekt-żółw", "projekt-żółw"),
        ],
    )
    def test_names_the_last_path_segment_without_its_git_suffix(self, url: str, name: str) -> None:
        assert repo_name_from_url(url) == name

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "/",
            "///",
            ".",
            "..",
            ".git",
            "..git",
            "https://github.com/org/..",
            "https://github.com/org/../",
            "https://github.com/org/.git",
            "git@github.com:",
            "git@github.com:..",
        ],
    )
    def test_rejects_a_url_naming_no_directory_of_its_own(self, url: str) -> None:
        with pytest.raises(ValueError):
            repo_name_from_url(url)


# ---------------------------------------------------------------------------
# is_git_repo
# ---------------------------------------------------------------------------


class TestIsGitRepo:
    def test_returns_true_for_real_repo(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        assert is_git_repo(repo) is True

    def test_returns_false_for_plain_dir(self, tmp_path: Path) -> None:
        plain = tmp_path / "notarepo"
        plain.mkdir()
        assert is_git_repo(plain) is False

    def test_returns_false_inside_the_git_directory(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Git answers "false" with success inside ``.git``, which is no work tree."""
        repo = tmp_path / "repo"
        init_repo(repo, env)
        assert is_git_repo(repo / ".git") is False

    def test_an_absent_git_answers_no_quietly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Discovery runs for commands that need no git, so it must not exit."""
        monkeypatch.setenv("PATH", str(tmp_path))
        (tmp_path / ".git").mkdir()
        assert is_git_repo(tmp_path) is False
        assert find_checkout_root(tmp_path) is None
        assert capsys.readouterr().err == ""


# ---------------------------------------------------------------------------
# checkout_root
# ---------------------------------------------------------------------------


class TestCheckoutRoot:
    def test_returns_toplevel_when_cwd_is_git_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "myrepo"
        init_repo(repo, env)
        assert checkout_root(cwd=repo) == repo

    def test_returns_toplevel_from_subdir(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "myrepo"
        init_repo(repo, env)
        subdir = repo / "src"
        subdir.mkdir()
        assert checkout_root(cwd=subdir) == repo

    def test_falls_back_to_repo_subdir_when_cwd_is_not_git(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        # cwd is a plain dir that contains a "repo/" subdir that IS a git repo.
        project = tmp_path / "project"
        project.mkdir()
        init_repo(project / "repo", env)
        assert checkout_root(cwd=project) == project / "repo"

    def test_exits_when_neither_cwd_nor_repo_subdir_is_git(self, tmp_path: Path) -> None:
        plain = tmp_path / "notarepo"
        plain.mkdir()
        with pytest.raises(SystemExit) as exc_info:
            checkout_root(cwd=plain)
        assert exc_info.value.code == 1

    def test_exits_when_cwd_not_git_and_repo_subdir_not_git(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project = tmp_path / "project"
        project.mkdir()
        (project / "repo").mkdir()  # repo/ exists but is not a git repo
        with pytest.raises(SystemExit) as exc_info:
            checkout_root(cwd=project)
        assert exc_info.value.code == 1
        assert str(project) in capsys.readouterr().err

    def test_an_absent_git_is_reported_as_the_cause(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("PATH", str(tmp_path))
        with pytest.raises(SystemExit) as exc_info:
            checkout_root(cwd=tmp_path)
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "git is not installed" in err
        assert "not a git repository" not in err


# ---------------------------------------------------------------------------
# git_common_dir
# ---------------------------------------------------------------------------


class TestGitCommonDir:
    def test_returns_common_dir_for_main_repo(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        assert git_common_dir(cwd=repo) == repo / ".git"

    def test_returns_common_dir_from_worktree(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        wt = tmp_path / "wt"
        # Create a linked worktree; its --git-common-dir points to the main .git.
        subprocess.run(
            ["git", "worktree", "add", str(wt), "-b", "wt-branch"],
            cwd=repo,
            env=env,
            check=True,
        )
        assert git_common_dir(cwd=wt) == repo / ".git"


# ---------------------------------------------------------------------------
# fetch / fetch_prune_all
# ---------------------------------------------------------------------------


class TestFetch:
    def test_brings_remote_commits_into_the_tracking_ref(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        source, clone = clone_local_remote(tmp_path, env)
        commit_file(source, env, name="later.txt")
        source_head = git_output(source, ["rev-parse", "HEAD"], env)
        assert git_output(clone, ["rev-parse", "origin/main"], env) != source_head

        fetch(clone, env=env)

        assert git_output(clone, ["rev-parse", "origin/main"], env) == source_head

    def test_uses_the_supplied_environment(self, tmp_path: Path, env: dict[str, str]) -> None:
        # The remote is only reachable through a rewrite rule in the git config
        # of the HOME that *env* points at, so a fetch run under any other
        # environment cannot resolve the remote at all.
        source, clone = clone_local_remote(tmp_path, env)
        git_run(clone, ["remote", "set-url", "origin", "agm-remote/source"], env)
        Path(env["HOME"], ".gitconfig").write_text(
            f'[url "{tmp_path}/"]\n\tinsteadOf = "agm-remote/"\n', encoding="utf-8"
        )
        commit_file(source, env, name="later.txt")

        fetch(clone, env=env)

        assert git_output(clone, ["rev-parse", "origin/main"], env) == git_output(
            source, ["rev-parse", "HEAD"], env
        )

    def test_prune_all_drops_tracking_refs_deleted_on_every_remote(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = clone_with_fork_remote(
            tmp_path, env, branch="branch-x", on_origin=True, on_fork=True
        )
        assert remotes_with_branch(repo, "branch-x", env=env) == ["fork", "origin"]
        git_run(tmp_path / "origin.git", ["branch", "-D", "branch-x", "-q"], env)
        git_run(tmp_path / "fork.git", ["branch", "-D", "branch-x", "-q"], env)
        # Only the git config of *env*'s HOME says where this remote is.
        git_run(repo, ["remote", "set-url", "fork", "agm-remote/fork.git"], env)
        Path(env["HOME"], ".gitconfig").write_text(
            f'[url "{tmp_path}/"]\n\tinsteadOf = "agm-remote/"\n', encoding="utf-8"
        )

        fetch_prune_all(repo, env=env)

        assert remotes_with_branch(repo, "branch-x", env=env) == []


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------


class TestMerge:
    def test_merges_upstream_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)

        # Create a feature branch with one extra commit.
        subprocess.run(["git", "checkout", "-b", "feature", "-q"], cwd=repo, env=env, check=True)
        (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True)
        subprocess.run(
            ["git", "commit", "-m", "feature commit", "-q"], cwd=repo, env=env, check=True
        )

        # Back to main; configure feature as main's merge target so that
        # `git merge` (no args) knows what to merge.
        subprocess.run(["git", "checkout", "main", "-q"], cwd=repo, env=env, check=True)
        subprocess.run(
            ["git", "branch", "--set-upstream-to=feature", "main"],
            cwd=repo,
            env=env,
            check=True,
        )

        merge(repo, env=env)

        # Fast-forward: feature.txt is now present on main.
        assert (repo / "feature.txt").exists()


# ---------------------------------------------------------------------------
# current_branch
# ---------------------------------------------------------------------------


class TestCurrentBranch:
    def test_returns_main_branch_name(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        assert current_branch(repo, env=env) == "main"

    def test_returns_branch_after_checkout(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        subprocess.run(["git", "checkout", "-b", "feature", "-q"], cwd=repo, env=env, check=True)
        assert current_branch(repo, env=env) == "feature"


# ---------------------------------------------------------------------------
# worktree_add
# ---------------------------------------------------------------------------


class TestWorktreeAdd:
    def test_add_existing_branch_creates_worktree_on_disk(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        subprocess.run(["git", "branch", "feature"], cwd=repo, env=env, check=True)
        wt = tmp_path / "wt-feature"
        worktree_add(repo, wt, "feature", env=env)
        assert wt.is_dir()

    def test_add_with_create_creates_new_branch_and_worktree(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        wt = tmp_path / "wt-new"
        worktree_add(repo, wt, "new-branch", create=True, env=env)
        assert wt.is_dir()
        # The new branch must exist in the main repo.
        result = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/new-branch"],
            cwd=repo,
            env=env,
        )
        assert result.returncode == 0

    def test_add_with_create_and_start_point_uses_start_point_content(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        # Create a develop branch with an extra file.
        subprocess.run(["git", "checkout", "-b", "develop", "-q"], cwd=repo, env=env, check=True)
        (repo / "dev.txt").write_text("dev\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True)
        subprocess.run(["git", "commit", "-m", "dev commit", "-q"], cwd=repo, env=env, check=True)
        subprocess.run(["git", "checkout", "main", "-q"], cwd=repo, env=env, check=True)

        wt = tmp_path / "wt-from-develop"
        worktree_add(repo, wt, "new-branch", create=True, start_point="develop", env=env)

        # The worktree was created from develop, so dev.txt is present.
        assert wt.is_dir()
        assert (wt / "dev.txt").exists()

    def test_add_with_create_and_tag_start_point_uses_tag_content(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        (repo / "tagged.txt").write_text("tagged\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True)
        subprocess.run(
            ["git", "commit", "-m", "tagged commit", "-q"], cwd=repo, env=env, check=True
        )
        subprocess.run(["git", "tag", "v1"], cwd=repo, env=env, check=True)
        (repo / "tagged.txt").unlink()
        subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True)
        subprocess.run(
            ["git", "commit", "-m", "remove tagged file", "-q"],
            cwd=repo,
            env=env,
            check=True,
        )

        wt = tmp_path / "wt-from-tag"
        worktree_add(repo, wt, "new-branch", create=True, start_point="v1", env=env)

        assert wt.is_dir()
        assert current_branch(wt, env=env) == "new-branch"
        assert (wt / "tagged.txt").exists()

    def test_add_with_create_and_remote_only_start_point_keeps_new_branch_name(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        source = tmp_path / "source"
        init_repo(source, env)
        subprocess.run(
            ["git", "checkout", "-b", "cloud-native", "-q"], cwd=source, env=env, check=True
        )
        (source / "cloud.txt").write_text("cloud\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=source, env=env, check=True)
        subprocess.run(
            ["git", "commit", "-m", "cloud commit", "-q"], cwd=source, env=env, check=True
        )
        bare = tmp_path / "origin.git"
        subprocess.run(["git", "init", "--bare", str(bare)], env=env, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", str(bare)], cwd=source, env=env, check=True
        )
        subprocess.run(["git", "checkout", "main", "-q"], cwd=source, env=env, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=source, env=env, check=True)
        subprocess.run(
            ["git", "push", "-u", "origin", "cloud-native"], cwd=source, env=env, check=True
        )
        subprocess.run(
            ["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=bare, env=env, check=True
        )
        repo = tmp_path / "repo"
        subprocess.run(["git", "clone", str(bare), str(repo)], env=env, check=True)
        assert local_branch_exists(repo, "cloud-native", env=env) is False
        assert remotes_with_branch(repo, "cloud-native", env=env) == ["origin"]

        wt = tmp_path / "wt-from-remote-parent"
        worktree_add(
            repo,
            wt,
            "tool-history-cloud-backend",
            create=True,
            start_point="cloud-native",
            env=env,
        )

        upstream_remote = subprocess.run(
            ["git", "config", "--get", "branch.tool-history-cloud-backend.remote"],
            cwd=repo,
            env=env,
            check=False,
        )
        upstream_merge = subprocess.run(
            ["git", "config", "--get", "branch.tool-history-cloud-backend.merge"],
            cwd=repo,
            env=env,
            check=False,
        )

        assert wt.is_dir()
        assert current_branch(wt, env=env) == "tool-history-cloud-backend"
        assert (wt / "cloud.txt").exists()
        assert upstream_remote.returncode != 0
        assert upstream_merge.returncode != 0

    def test_add_existing_remote_branch_tracks_its_remote(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        source = tmp_path / "source"
        init_repo(source, env)
        subprocess.run(
            ["git", "checkout", "-b", "existing-remote", "-q"],
            cwd=source,
            env=env,
            check=True,
        )
        (source / "remote.txt").write_text("remote\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=source, env=env, check=True)
        subprocess.run(
            ["git", "commit", "-m", "remote commit", "-q"], cwd=source, env=env, check=True
        )
        bare = tmp_path / "origin.git"
        subprocess.run(["git", "init", "--bare", str(bare)], env=env, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", str(bare)], cwd=source, env=env, check=True
        )
        subprocess.run(["git", "checkout", "main", "-q"], cwd=source, env=env, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=source, env=env, check=True)
        subprocess.run(
            ["git", "push", "-u", "origin", "existing-remote"],
            cwd=source,
            env=env,
            check=True,
        )
        subprocess.run(
            ["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=bare, env=env, check=True
        )
        repo = tmp_path / "repo"
        subprocess.run(["git", "clone", str(bare), str(repo)], env=env, check=True)
        assert local_branch_exists(repo, "existing-remote", env=env) is False
        assert remotes_with_branch(repo, "existing-remote", env=env) == ["origin"]

        wt = tmp_path / "wt-from-existing-remote"
        worktree_add(repo, wt, "existing-remote", env=env)

        upstream_remote = subprocess.run(
            ["git", "config", "--get", "branch.existing-remote.remote"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )
        upstream_merge = subprocess.run(
            ["git", "config", "--get", "branch.existing-remote.merge"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )

        assert wt.is_dir()
        assert current_branch(wt, env=env) == "existing-remote"
        assert (wt / "remote.txt").exists()
        assert upstream_remote.stdout.strip() == "origin"
        assert upstream_merge.stdout.strip() == "refs/heads/existing-remote"


# ---------------------------------------------------------------------------
# worktree_remove
# ---------------------------------------------------------------------------


class TestWorktreeRemove:
    def test_remove_clean_worktree(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        wt = tmp_path / "wt"
        subprocess.run(
            ["git", "worktree", "add", str(wt), "-b", "wt-branch"],
            cwd=repo,
            env=env,
            check=True,
        )
        assert wt.exists()

        worktree_remove(repo, wt, env=env)

        assert not wt.exists()
        assert wt not in [info.path for info in worktree_list(repo, env=env)]

    def test_force_removes_dirty_worktree(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        wt = tmp_path / "wt"
        subprocess.run(
            ["git", "worktree", "add", str(wt), "-b", "wt-branch"],
            cwd=repo,
            env=env,
            check=True,
        )
        # Dirty the worktree by modifying a tracked file: a non-force removal
        # would refuse this, so success here proves --force was applied.
        (wt / "README.md").write_text("modified\n", encoding="utf-8")

        worktree_remove(repo, wt, force=True, env=env)

        assert not wt.exists()
        assert wt not in [info.path for info in worktree_list(repo, env=env)]


# ---------------------------------------------------------------------------
# worktree_prune
# ---------------------------------------------------------------------------


class TestWorktreePrune:
    def test_prune_removes_stale_worktree_registration(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        wt = tmp_path / "wt"
        subprocess.run(
            ["git", "worktree", "add", str(wt), "-b", "wt-branch"],
            cwd=repo,
            env=env,
            check=True,
        )
        # Delete the worktree directory behind git's back, leaving a stale
        # administrative registration that prune should drop.  We assert
        # against raw `git worktree list` output here rather than through
        # worktree_list(), because our helper already filters prunable
        # entries — only the raw state distinguishes "before prune" from
        # "after prune" and thus actually exercises worktree_prune.
        shutil.rmtree(wt)

        def raw_worktree_paths() -> str:
            return subprocess.run(
                ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            ).stdout

        assert str(wt) in raw_worktree_paths()

        worktree_prune(repo, env=env)

        assert str(wt) not in raw_worktree_paths()


# ---------------------------------------------------------------------------
# worktree_list — porcelain parsing
# ---------------------------------------------------------------------------


class TestWorktreeList:
    def test_lists_every_worktree_with_its_branch(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = init_repo(tmp_path / "repo", env)
        nested = add_linked_worktree(repo, tmp_path / "wt", env, branch="feature/nested")
        detached = tmp_path / "detached"
        subprocess.run(
            ["git", "worktree", "add", "-q", "--detach", str(detached)],
            cwd=repo,
            env=env,
            check=True,
        )

        assert {(info.path, info.branch) for info in worktree_list(repo, env=env)} == {
            (repo, "main"),
            (nested, "feature/nested"),
            (detached, None),
        }

    @pytest.mark.parametrize("gone_last", [True, False])
    def test_skips_a_worktree_whose_directory_is_gone(
        self, tmp_path: Path, env: dict[str, str], gone_last: bool
    ) -> None:
        """git lists a vanished worktree as prunable; callers must never operate on it."""
        repo = init_repo(tmp_path / "repo", env)
        kept = add_linked_worktree(repo, tmp_path / ("a" if gone_last else "z"), env, branch="kept")
        gone = add_linked_worktree(repo, tmp_path / "m", env, branch="gone")
        shutil.rmtree(gone)

        assert worktree_list(repo, env=env) == [
            WorktreeInfo(path=repo, branch="main"),
            WorktreeInfo(path=kept, branch="kept"),
        ]


# ---------------------------------------------------------------------------
# branch_delete
# ---------------------------------------------------------------------------


class TestBranchDelete:
    def test_deletes_merged_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        # A branch with no commits beyond main is trivially merged, so the
        # safe `-d` deletion accepts it.
        subprocess.run(["git", "branch", "merged"], cwd=repo, env=env, check=True)
        assert local_branch_exists(repo, "merged", env=env) is True

        branch_delete(repo, "merged", env=env)

        assert local_branch_exists(repo, "merged", env=env) is False

    def test_force_deletes_unmerged_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        # Create a branch with a commit that is not merged into main: a plain
        # `-d` deletion would refuse it, so success proves `-D` (force) ran.
        subprocess.run(["git", "checkout", "-b", "unmerged", "-q"], cwd=repo, env=env, check=True)
        (repo / "extra.txt").write_text("extra\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True)
        subprocess.run(
            ["git", "commit", "-m", "unmerged commit", "-q"], cwd=repo, env=env, check=True
        )
        subprocess.run(["git", "checkout", "main", "-q"], cwd=repo, env=env, check=True)
        assert local_branch_exists(repo, "unmerged", env=env) is True

        branch_delete(repo, "unmerged", force=True, env=env)

        assert local_branch_exists(repo, "unmerged", env=env) is False


class TestBranchCanDelete:
    def test_absent_branch_is_never_deletable(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = init_repo(tmp_path / "repo", env)

        assert branch_can_delete(repo, "missing", env=env) is False
        assert branch_can_delete(repo, "missing", force=True, env=env) is False

    def test_force_accepts_a_branch_safe_deletion_refuses(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = init_repo(tmp_path / "repo", env)
        git_run(repo, ["checkout", "-b", "unmerged", "-q"], env)
        commit_file(repo, env, name="unmerged.txt")
        git_run(repo, ["checkout", "main", "-q"], env)

        assert branch_can_delete(repo, "unmerged", env=env) is False
        assert branch_can_delete(repo, "unmerged", force=True, env=env) is True

    def test_branch_merged_into_head_without_upstream_is_deletable(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = init_repo(tmp_path / "repo", env)
        git_run(repo, ["branch", "merged"], env)

        assert branch_can_delete(repo, "merged", env=env) is True

    def test_branch_merged_into_its_upstream_is_deletable_though_head_is_behind(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        source, clone = clone_local_remote(tmp_path, env)
        commit_file(source, env, name="later.txt")
        git_run(clone, ["fetch", "-q"], env)
        # feature sits on the advanced origin/main it tracks, while the checked
        # out main still points at the older commit.
        git_run(clone, ["branch", "--track", "feature", "origin/main"], env)

        assert branch_can_delete(clone, "feature", env=env) is True

    def test_branch_ahead_of_its_upstream_is_not_deletable_even_when_checked_out(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        _source, clone = clone_local_remote(tmp_path, env)
        git_run(clone, ["checkout", "-b", "feature", "--track", "origin/main", "-q"], env)
        commit_file(clone, env, name="ahead.txt")
        # HEAD is the branch itself, so only consulting the upstream can tell
        # that the branch carries a commit the upstream has not taken.
        assert current_branch(clone, env=env) == "feature"

        assert branch_can_delete(clone, "feature", env=env) is False


# ---------------------------------------------------------------------------
# local_branch_exists
# ---------------------------------------------------------------------------


class TestLocalBranchExists:
    def test_returns_true_when_branch_exists(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        assert local_branch_exists(repo, "main", env=env) is True

    def test_returns_false_when_branch_missing(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        assert local_branch_exists(repo, "nonexistent", env=env) is False


# ---------------------------------------------------------------------------
# default_remote_branch_ref
# ---------------------------------------------------------------------------


class TestDefaultRemoteBranchRef:
    def test_returns_the_tracking_ref_of_origins_default_branch(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        _source, clone = clone_local_remote(tmp_path, env)
        assert default_remote_branch_ref(clone, env=env) == "refs/remotes/origin/main"

    def test_follows_a_non_main_default_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        _source, clone = clone_local_remote(tmp_path, env, default_branch="develop")
        assert default_remote_branch_ref(clone, env=env) == "refs/remotes/origin/develop"

    def test_a_repo_without_origin_says_so(
        self, tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, env)
        with pytest.raises(SystemExit) as exc_info:
            default_remote_branch_ref(repo, env=env)
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert err.startswith("error: ")
        assert "no remote named 'origin'" in err

    def test_an_origin_without_a_recorded_head_names_the_fix(
        self, tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        _source, clone = clone_local_remote(tmp_path, env)
        git_run(clone, ["remote", "set-head", "origin", "--delete"], env)
        with pytest.raises(SystemExit) as exc_info:
            default_remote_branch_ref(clone, env=env)
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "origin/HEAD is not set" in err
        assert "remote set-head origin --auto" in err


# ---------------------------------------------------------------------------
# remote_unmerged_branches
# ---------------------------------------------------------------------------


class TestRemoteUnmergedBranches:
    def test_lists_remote_branches_not_merged_into_the_base_ref(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        _source, clone = clone_local_remote(tmp_path, env, branches=["feature-a", "feature-b"])

        from_main = remote_unmerged_branches(clone, base_ref="origin/main", env=env)
        from_feature_a = remote_unmerged_branches(clone, base_ref="origin/feature-a", env=env)

        assert set(from_main) == {"origin/feature-a", "origin/feature-b"}
        # feature-a and everything it contains drop out once it is the base.
        assert set(from_feature_a) == {"origin/feature-b"}

    def test_returns_empty_when_every_remote_branch_is_merged(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        _source, clone = clone_local_remote(tmp_path, env)
        assert remote_unmerged_branches(clone, base_ref="origin/main", env=env) == []

    # Kept as a behavioral fake: real `git for-each-ref` never emits empty
    # lines, so the filtering guard can only be exercised on synthetic output.


# ---------------------------------------------------------------------------
# create_tracking_branch
# ---------------------------------------------------------------------------


class TestCreateTrackingBranch:
    def test_creates_a_local_branch_tracking_the_remote_ref(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        _source, clone = clone_local_remote(tmp_path, env, branches=["feature"])
        # git's own automatic upstream setup is switched off, so tracking can
        # only come from the helper itself.
        Path(env["HOME"], ".gitconfig").write_text(
            "[branch]\n\tautoSetupMerge = false\n", encoding="utf-8"
        )
        assert local_branch_exists(clone, "feature", env=env) is False

        create_tracking_branch(clone, "feature", "origin/feature", env=env)

        assert local_branch_exists(clone, "feature", env=env) is True
        assert git_output(clone, ["rev-parse", "feature"], env) == git_output(
            clone, ["rev-parse", "origin/feature"], env
        )
        assert git_output(clone, ["rev-parse", "--abbrev-ref", "feature@{upstream}"], env) == (
            "origin/feature"
        )


# ---------------------------------------------------------------------------
# ls_remote_head
# ---------------------------------------------------------------------------


class TestLsRemoteHead:
    def test_returns_symref_for_local_repo(self, tmp_path: Path, env: dict[str, str]) -> None:
        # `git ls-remote --symref <path> HEAD` resolves HEAD against a local
        # repository path with no network access, so a real repo exercises the
        # helper end to end.
        repo = tmp_path / "repo"
        init_repo(repo, env)
        result = ls_remote_head(str(repo), env=env)
        # HEAD symbolically resolves to refs/heads/main, plus the HEAD sha line.
        assert "ref: refs/heads/main\tHEAD" in result
        assert "\tHEAD" in result


# ---------------------------------------------------------------------------
# find_first_git_repo
# ---------------------------------------------------------------------------


class TestFindFirstGitRepo:
    def test_finds_the_repo_among_plain_directories(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        (tmp_path / "beta").mkdir()
        init_repo(tmp_path / "gamma", env)

        assert find_first_git_repo(tmp_path) == tmp_path / "gamma"

    def test_returns_the_first_repo_in_sorted_order(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        init_repo(tmp_path / "aaa", env)
        init_repo(tmp_path / "bbb", env)

        assert find_first_git_repo(tmp_path) == tmp_path / "aaa"

    def test_searches_nested_directories(self, tmp_path: Path, env: dict[str, str]) -> None:
        nested = init_repo(tmp_path / "outer" / "inner", env)

        assert find_first_git_repo(tmp_path) == nested

    def test_accepts_a_relative_parent_directory(
        self, tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        nested = init_repo(tmp_path / "deps" / "repo", env)
        monkeypatch.chdir(tmp_path)

        assert find_first_git_repo(Path("deps")) == nested

    def test_prefers_a_shallower_repo_to_an_earlier_deeper_one(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        init_repo(tmp_path / "a" / "x" / "repo", env)
        shallow = init_repo(tmp_path / "b", env)

        assert find_first_git_repo(tmp_path) == shallow

    def test_skips_a_stray_git_marker_that_is_no_repository(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        (tmp_path / "a-stray" / ".git").mkdir(parents=True)
        repo = init_repo(tmp_path / "b-repo", env)

        assert find_first_git_repo(tmp_path) == repo

    def test_main_only_skips_a_linked_worktree(self, tmp_path: Path, env: dict[str, str]) -> None:
        main = init_repo(tmp_path / "b-main", env)
        linked = add_linked_worktree(main, tmp_path / "a-linked", env, branch="feature")

        assert find_first_git_repo(tmp_path) == linked
        assert find_first_git_repo(tmp_path, main_only=True) == main

    def test_include_parent_returns_the_parent_checkout_itself(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        parent = init_repo(tmp_path / "parent", env)
        init_repo(parent / "child", env)

        assert first_git_repo(parent, include_parent=True) == parent
        assert first_git_repo(parent) == parent / "child"

    def test_include_parent_with_main_only_passes_over_a_linked_parent(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        main = init_repo(tmp_path / "main", env)
        linked = add_linked_worktree(main, tmp_path / "linked", env, branch="feature")

        assert first_git_repo(linked, include_parent=True) == linked
        assert first_git_repo(linked, main_only=True, include_parent=True) is None

    def test_exits_when_no_git_repo_found(self, tmp_path: Path) -> None:
        (tmp_path / "notarepo").mkdir()
        with pytest.raises(SystemExit) as exc_info:
            find_first_git_repo(tmp_path)
        assert exc_info.value.code == 1

    def test_exits_when_parent_dir_is_empty(self, tmp_path: Path) -> None:
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        with pytest.raises(SystemExit) as exc_info:
            find_first_git_repo(empty_dir)
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# fetch_output
# ---------------------------------------------------------------------------


class TestFetchOutput:
    def test_captures_the_output_of_a_command_run_in_cwd(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = init_repo(tmp_path / "repo", env)

        returncode, stdout, stderr = fetch_output(
            ["git", "rev-parse", "--show-toplevel"], cwd=repo, env=env
        )

        assert returncode == 0
        assert Path(stdout.strip()) == repo
        assert stderr == ""

    def test_uses_the_supplied_environment(self, tmp_path: Path, env: dict[str, str]) -> None:
        repo = init_repo(tmp_path / "repo", env)
        probe_env = {**env, "GIT_AUTHOR_NAME": "Env Probe"}

        returncode, stdout, _stderr = fetch_output(
            ["git", "var", "GIT_AUTHOR_IDENT"], cwd=repo, env=probe_env
        )

        assert returncode == 0
        assert "Env Probe" in stdout

    def test_reports_the_failure_of_the_command(self, tmp_path: Path, env: dict[str, str]) -> None:
        returncode, stdout, stderr = fetch_output(
            ["git", "-C", str(tmp_path / "missing"), "status"], env=env
        )

        assert returncode != 0
        assert stdout == ""
        assert stderr != ""


# ---------------------------------------------------------------------------
# Remote branch resolution across multiple remotes
# ---------------------------------------------------------------------------


class TestRemoteBranchResolution:
    def test_remotes_with_branch_lists_only_remotes_carrying_it(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = clone_with_fork_remote(
            tmp_path, env, branch="branch-x", on_origin=False, on_fork=True
        )
        assert remotes_with_branch(repo, "branch-x", env=env) == ["fork"]
        assert remotes_with_branch(repo, "main", env=env) == ["fork", "origin"]
        assert remotes_with_branch(repo, "absent", env=env) == []

    def test_remotes_configured_only_by_the_supplied_environment_count(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = init_repo(tmp_path / "repo", env)
        git_run(repo, ["update-ref", "refs/remotes/extra/branch-x", "HEAD"], env)
        Path(env["HOME"], ".gitconfig").write_text(
            '[remote "extra"]\n\turl = nowhere\n', encoding="utf-8"
        )

        assert remotes_with_branch(repo, "branch-x", env=env) == ["extra"]

    def test_unique_remote_branch_ref_resolves_single_remote(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = clone_with_fork_remote(
            tmp_path, env, branch="branch-x", on_origin=False, on_fork=True
        )
        assert unique_remote_branch_ref(repo, "branch-x", env=env) == "fork/branch-x"

    def test_unique_remote_branch_ref_is_none_without_any_remote(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = clone_with_fork_remote(
            tmp_path, env, branch="branch-x", on_origin=False, on_fork=True
        )
        assert unique_remote_branch_ref(repo, "absent", env=env) is None

    def test_unique_remote_branch_ref_exits_when_several_remotes_match(
        self, tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = clone_with_fork_remote(
            tmp_path, env, branch="branch-x", on_origin=True, on_fork=True
        )
        with pytest.raises(SystemExit) as exc_info:
            unique_remote_branch_ref(repo, "branch-x", env=env)
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "fork" in err
        assert "origin" in err

    def test_worktree_add_with_track_creates_branch_tracking_the_remote(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        repo = clone_with_fork_remote(
            tmp_path, env, branch="branch-x", on_origin=False, on_fork=True
        )
        wt = tmp_path / "wt-branch-x"

        worktree_add(
            repo, wt, "branch-x", create=True, track=True, start_point="fork/branch-x", env=env
        )

        assert (wt / "fork.txt").exists()
        assert current_branch(wt, env=env) == "branch-x"
        upstream = subprocess.run(
            ["git", "config", "--get", "branch.branch-x.remote"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert upstream.stdout.strip() == "fork"


# ---------------------------------------------------------------------------
# The environment git runs in
# ---------------------------------------------------------------------------


def test_operations_run_git_in_the_supplied_environment(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _source, repo = clone_local_remote(tmp_path, env, branches=("work",))
    tree = tmp_path / "tree"
    # Only the supplied environment finds git.
    monkeypatch.setenv("PATH", str(tmp_path))

    assert find_checkout_root(repo, env=env) == repo
    assert exact_repo_root(repo, env=env) == repo
    assert has_commits(repo, env=env)
    assert not has_staged_changes(repo, ["README.md"], env=env)
    assert current_branch(repo, env=env) == "main"
    assert names_commit(repo, "main", env=env)
    merge(repo, env=env)
    assert branch_upstream(repo, env=env) == "origin/main"
    assert unique_remote_branch_ref(repo, "work", env=env) == "origin/work"
    assert remote_unmerged_branches(repo, base_ref="main", env=env) == ["origin/work"]
    assert default_branch_from_repo(repo, env=env) == "main"
    assert default_branch_from_remote(str(repo), env=env) == "main"

    worktree_add(repo, tree, "added", create=True, start_point="work", env=env)
    assert len(worktree_list(repo, env=env)) == 2
    assert worktree_is_clean(tree, env=env)
    assert not worktree_has_submodules(tree, env=env)
    worktree_remove(repo, tree, env=env)
    worktree_prune(repo, env=env)

    create_tracking_branch(repo, "work", "origin/work", env=env)
    assert local_branch_exists(repo, "work", env=env)
    assert branch_can_delete(repo, "work", env=env)
    branch_delete(repo, "work", env=env)
