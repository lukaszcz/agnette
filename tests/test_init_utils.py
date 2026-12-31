"""`agm init` over real git repositories, through the in-process CLI."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from agnette.agm.commands.init import looks_like_repo_url
from tests._agm_helpers import invoke_agm
from tests._dry_run_helpers import unplanned_lines
from tests._git_helpers import (
    clone_bare_remote,
    commit_file,
    git_output,
    git_rev,
    git_run,
    init_repo,
)

SPLIT_DIRS = {"config", "deps", "notes", "repo", "scripts", "worktrees"}
EMBEDDED_DIRS = SPLIT_DIRS - {"repo"}
IGNORED = [".agm", ".agent-files"]


@pytest.fixture(autouse=True)
def cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run every command from an empty directory of its own."""
    directory = tmp_path / "work"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


def _directories(path: Path) -> set[str]:
    return {entry.name for entry in path.iterdir() if entry.is_dir() and entry.name != ".git"}


def _repositories(path: Path) -> set[str]:
    return {entry.name for entry in path.iterdir() if (entry / ".git").exists()}


def _project_name(config_dir: Path) -> object:
    config = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
    return config["project"]["name"]


def _published_repo(tmp_path: Path, env: dict[str, str]) -> Path:
    """Publish ``my-lib.git`` with a file on ``main`` and one only on ``dev``; return its path."""
    source = init_repo(tmp_path / "source", env)
    git_run(source, ["checkout", "-qb", "dev"], env)
    commit_file(source, env, name="dev.txt")
    git_run(source, ["checkout", "-q", "main"], env)
    bare, _clone = clone_bare_remote(source, tmp_path / "published", env, name="my-lib")
    return bare.rename(bare.with_name("my-lib.git"))


@pytest.mark.parametrize(
    ("argument", "is_url"),
    [
        ("https://example.com/org/repo", True),
        ("ssh://git@example.com/org/repo", True),
        ("git@example.com:org/repo", True),
        ("github.com:org/repo", True),
        ("github.com/org/repo", True),
        ("some-local-path.git", True),
        ("/home/user/project.git", True),
        ("git@nodomain", False),
        ("host:org/repo", False),
        ("myproject", False),
        ("../myproject", False),
        ("/home/user/project", False),
        ("", False),
    ],
)
def test_a_single_argument_is_a_url_only_in_the_documented_forms(
    argument: str, is_url: bool
) -> None:
    assert looks_like_repo_url(argument) is is_url


@pytest.mark.parametrize(
    "argv",
    [
        ["a", "b", "c"],
        ["--clone", "myproject"],
        ["--clone"],
        ["--branch", "feat"],
        ["--branch", "feat", "myproject"],
        # These name no directory; `..` once made init claim the parent as the project.
        ["--clone", "https://example.com/org/.."],
        ["--clone", "git@example.com:"],
    ],
)
def test_unusable_arguments_are_rejected_before_anything_is_created(
    cwd: Path, argv: list[str]
) -> None:
    result = invoke_agm("init", *argv)

    assert result.exit_code != 0
    assert result.stderr
    assert list(cwd.iterdir()) == []


class TestSplitLayout:
    def test_creates_the_directories_repositories_and_config_of_a_named_project(
        self, cwd: Path, env: dict[str, str]
    ) -> None:
        assert invoke_agm("init", "demo").exit_code == 0

        project = cwd / "demo"
        config = project / "config"
        assert _directories(project) == SPLIT_DIRS
        assert _repositories(project) == {"config", "notes", "repo", "scripts"}
        assert _project_name(config) == "demo"
        assert (config / "setup.sh").stat().st_mode & 0o111 == 0o111
        assert git_output(config, ["ls-files"], env).split() == [
            "config.toml",
            "env.sh",
            "setup.sh",
        ]
        assert git_output(config, ["status", "--porcelain"], env) == ""

    def test_ignores_agent_files_in_every_checkout_without_committing_the_rule(
        self, cwd: Path, env: dict[str, str]
    ) -> None:
        invoke_agm("init", "demo")

        repo = cwd / "demo" / "repo"
        assert (repo / ".gitignore").read_text(encoding="utf-8") == ".agent-files\n"
        assert git_output(repo, ["status", "--porcelain"], env) == "?? .gitignore"
        # The rule of a branch worktree, whose tree has no .gitignore.
        (repo / ".gitignore").unlink()
        (repo / ".agent-files").mkdir()
        (repo / ".agent-files" / "notes.md").write_text("notes\n")
        assert git_output(repo, ["status", "--porcelain"], env) == ""

    @pytest.mark.parametrize(
        ("flags", "repositories"),
        [
            (["--no-repo-git"], {"config", "notes", "scripts"}),
            (["--no-config-git", "--no-notes-git"], {"repo", "scripts"}),
            (["--no-notes-git"], {"config", "repo", "scripts"}),
            (["--no-scripts-git"], {"config", "notes", "repo"}),
            (["--no-git-init"], set()),
        ],
    )
    def test_creates_only_the_selected_repositories(
        self, cwd: Path, flags: list[str], repositories: set[str]
    ) -> None:
        assert invoke_agm("init", *flags, "demo").exit_code == 0

        project = cwd / "demo"
        assert _directories(project) == SPLIT_DIRS
        assert _repositories(project) == repositories
        assert (project / "repo" / ".gitignore").exists() == ("repo" in repositories)
        assert _project_name(project / "config") == "demo"


class TestEmbeddedLayout:
    def test_creates_a_usable_project_named_after_its_directory(
        self, cwd: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
    ) -> None:
        assert invoke_agm("init", "--embedded", "demo").exit_code == 0

        project = cwd / "demo"
        assert _directories(project) == {".agm"}
        assert _directories(project / ".agm") == EMBEDDED_DIRS
        assert _repositories(project / ".agm") == {"config", "notes", "scripts"}
        assert _project_name(project / ".agm" / "config") == "demo"
        assert git_output(project, ["show", "HEAD:.gitignore"], env).splitlines() == IGNORED
        monkeypatch.chdir(project)
        assert invoke_agm("workspace", "list").exit_code == 0

    @pytest.mark.parametrize("flag", ["--no-git-init", "--no-repo-git"])
    def test_creates_no_repository_when_told_not_to(self, cwd: Path, flag: str) -> None:
        assert invoke_agm("init", "--embedded", flag, "demo").exit_code == 0

        assert not (cwd / "demo" / ".git").exists()
        assert _project_name(cwd / "demo" / ".agm" / "config") == "demo"

    def test_a_directory_inside_a_repository_gets_no_repository_of_its_own(
        self, cwd: Path, env: dict[str, str]
    ) -> None:
        repo = init_repo(cwd / "outer", env)
        head = git_rev(repo, env)
        (repo / "demo").mkdir()

        assert invoke_agm("init", "--embedded", "outer/demo").exit_code == 0

        assert not (repo / "demo" / ".git").exists()
        assert (repo / "demo" / ".agm" / "config" / ".git").is_dir()
        assert git_rev(repo, env) == head

    @pytest.mark.parametrize(
        ("existing", "expected"),
        [
            ("*.pyc\n", "*.pyc\n.agm\n.agent-files\n"),
            ("*.pyc", "*.pyc\n.agm\n.agent-files\n"),
            (".agm\n*.pyc\n", ".agm\n*.pyc\n.agent-files\n"),
            # A trailing slash names the same directory.
            (".agent-files/\n.agm/\n", ".agent-files/\n.agm/\n"),
        ],
    )
    def test_adds_only_the_missing_entries_to_an_existing_gitignore(
        self, cwd: Path, env: dict[str, str], existing: str, expected: str
    ) -> None:
        repo = init_repo(cwd, env)
        (repo / ".gitignore").write_text(existing, encoding="utf-8")

        assert invoke_agm("init").exit_code == 0

        assert (repo / ".gitignore").read_text(encoding="utf-8") == expected

    @pytest.mark.parametrize("has_commits", [False, True])
    def test_commits_the_gitignore_only_in_an_unborn_repository(
        self, cwd: Path, env: dict[str, str], has_commits: bool
    ) -> None:
        """An unborn repository gets ``.gitignore`` as its first commit; history is left alone."""
        if has_commits:
            init_repo(cwd, env)
        else:
            git_run(cwd, ["init", "-q", "-b", "main"], env)
        (cwd / "staged.txt").write_text("mine\n")
        git_run(cwd, ["add", "staged.txt"], env)
        before = git_output(cwd, ["rev-list", "--all"], env)

        assert invoke_agm("init").exit_code == 0

        if has_commits:
            assert git_output(cwd, ["rev-list", "--all"], env) == before
        else:
            assert git_output(cwd, ["rev-list", "--all", "--count"], env) == "1"
            assert git_output(cwd, ["ls-tree", "--name-only", "HEAD"], env) == ".gitignore"


class TestLayoutChoice:
    @pytest.mark.parametrize(
        ("existing_repo", "flags", "embedded"),
        [
            (False, [], False),
            (False, ["--embedded"], True),
            (False, ["--split"], False),
            # An existing repository is embedded into, unless a flag says otherwise.
            (True, [], True),
            (True, ["--split"], False),
        ],
    )
    def test_without_a_url(
        self, cwd: Path, env: dict[str, str], existing_repo: bool, flags: list[str], embedded: bool
    ) -> None:
        if existing_repo:
            init_repo(cwd / "demo", env)

        assert invoke_agm("init", *flags, "demo").exit_code == 0

        assert _directories(cwd / "demo") == ({".agm"} if embedded else SPLIT_DIRS)

    @pytest.mark.parametrize("existing_repo", [False, True])
    def test_a_url_selects_the_split_layout(
        self, tmp_path: Path, cwd: Path, env: dict[str, str], existing_repo: bool
    ) -> None:
        url = _published_repo(tmp_path, env)
        if existing_repo:
            init_repo(cwd / "demo", env)

        assert invoke_agm("init", "demo", str(url)).exit_code == 0

        assert _directories(cwd / "demo") == SPLIT_DIRS


class TestClone:
    @pytest.mark.parametrize(
        ("options", "project"),
        [([], "."), (["--clone"], "my-lib"), (["demo"], "demo"), (["--clone", "demo"], "demo")],
    )
    def test_the_repository_is_cloned_into_the_named_project(
        self, tmp_path: Path, cwd: Path, env: dict[str, str], options: list[str], project: str
    ) -> None:
        url = _published_repo(tmp_path, env)

        assert invoke_agm("init", *options, str(url)).exit_code == 0

        repo = cwd / project / "repo"
        assert git_output(repo, ["remote", "get-url", "origin"], env) == str(url)
        assert git_output(repo, ["branch", "--show-current"], env) == "main"
        assert _project_name(cwd / project / "config") == (cwd / project).name
        # The rule is left for the user to commit.
        assert git_output(repo, ["status", "--porcelain"], env) == "?? .gitignore"

    def test_a_branch_is_checked_out(self, tmp_path: Path, cwd: Path, env: dict[str, str]) -> None:
        url = _published_repo(tmp_path, env)

        assert invoke_agm("init", "--branch", "dev", "demo", str(url)).exit_code == 0

        repo = cwd / "demo" / "repo"
        assert git_output(repo, ["branch", "--show-current"], env) == "dev"
        assert (repo / "dev.txt").is_file()

    def test_embedded_clones_into_the_project_directory(
        self, tmp_path: Path, cwd: Path, env: dict[str, str]
    ) -> None:
        url = _published_repo(tmp_path, env)

        assert invoke_agm("init", "--embedded", "demo", str(url)).exit_code == 0

        project = cwd / "demo"
        assert git_output(project, ["remote", "get-url", "origin"], env) == str(url)
        assert _directories(project) == {".agm"}
        assert git_rev(project, env) == git_rev(url, env, "main")

    @pytest.mark.parametrize(("options", "occupied"), [([], "demo/repo"), (["--embedded"], "demo")])
    @pytest.mark.parametrize("outside_cwd", [False, True])
    def test_a_directory_with_content_is_refused(
        self,
        tmp_path: Path,
        cwd: Path,
        env: dict[str, str],
        options: list[str],
        occupied: str,
        outside_cwd: bool,
    ) -> None:
        url = _published_repo(tmp_path, env)
        parent = tmp_path / "elsewhere" if outside_cwd else cwd
        target = parent / occupied
        target.mkdir(parents=True)
        (target / "existing.txt").write_text("mine\n")
        name = str(parent / "demo") if outside_cwd else "demo"

        result = invoke_agm("init", *options, name, str(url))

        assert result.exit_code == 1
        # A path outside the current directory is named in full.
        assert f"{target if outside_cwd else occupied} " in result.stderr
        assert [entry.name for entry in target.iterdir()] == ["existing.txt"]
        assert _directories(parent / "demo") <= {"repo"}

    def test_a_failed_clone_creates_no_project_and_can_be_retried(
        self, tmp_path: Path, cwd: Path, env: dict[str, str]
    ) -> None:
        url = _published_repo(tmp_path, env)

        failed = invoke_agm("init", "--branch", "absent", "demo", str(url))

        assert failed.exit_code != 0
        assert not (cwd / "demo" / "config").exists()
        assert invoke_agm("init", "demo", str(url)).exit_code == 0
        assert (cwd / "demo" / "repo" / "README.md").is_file()


class TestInitAgain:
    @pytest.mark.parametrize(
        ("configured", "expected"), [("custom", "custom"), ("", "demo")], ids=["set", "empty"]
    )
    def test_keeps_a_configured_project_name(
        self, cwd: Path, configured: str, expected: str
    ) -> None:
        assert invoke_agm("init", "demo").exit_code == 0
        config_file = cwd / "demo" / "config" / "config.toml"
        config_file.write_text(f'[project]\nname = "{configured}"\n', encoding="utf-8")

        assert invoke_agm("init", "demo").exit_code == 0

        assert _project_name(config_file.parent) == expected

    def test_keeps_edited_templates_and_makes_setup_executable(self, cwd: Path) -> None:
        invoke_agm("init", "demo")
        config = cwd / "demo" / "config"
        (config / "env.sh").write_text("export MINE=1\n")
        (config / "setup.sh").write_text("echo mine\n")
        (config / "setup.sh").chmod(0o640)

        assert invoke_agm("init", "demo").exit_code == 0

        assert (config / "env.sh").read_text() == "export MINE=1\n"
        assert (config / "setup.sh").read_text() == "echo mine\n"
        assert (config / "setup.sh").stat().st_mode & 0o777 == 0o751

    def test_changes_nothing_in_an_initialized_project(
        self, cwd: Path, env: dict[str, str]
    ) -> None:
        invoke_agm("init", "demo")
        project = cwd / "demo"
        commit_file(project / "notes", env, name="notes.md")
        heads = {name: git_rev(project / name, env) for name in ("config", "notes")}

        planned = invoke_agm("init", "--dry-run", "demo")
        assert invoke_agm("init", "demo").exit_code == 0

        assert {name: git_rev(project / name, env) for name in heads} == heads
        assert git_output(project / "config", ["status", "--porcelain"], env) == ""
        assert unplanned_lines(planned.stdout) == []
        assert "git init" not in planned.stdout

    def test_dry_run_plans_the_repositories_it_would_create(self, cwd: Path) -> None:
        planned = invoke_agm("init", "--dry-run", "demo")
        assert not (cwd / "demo").exists()
        assert invoke_agm("init", "demo").exit_code == 0

        prefix = "dry-run: git init -q "
        assert {
            Path(line.removeprefix(prefix)).relative_to(cwd)
            for line in planned.stdout.splitlines()
            if line.startswith(prefix)
        } == {marker.parent.relative_to(cwd) for marker in cwd.rglob(".git")}

    def test_replaces_a_git_directory_left_by_an_interrupted_run(
        self, cwd: Path, env: dict[str, str]
    ) -> None:
        """An empty ``.git`` is not a repository, even inside another repository."""
        (cwd / "demo" / "notes" / ".git").mkdir(parents=True)

        assert invoke_agm("init", "demo").exit_code == 0

        notes = cwd / "demo" / "notes"
        assert git_output(notes, ["rev-parse", "--show-toplevel"], env) == str(notes)
