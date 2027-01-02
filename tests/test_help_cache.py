"""A repeated request for help prints the page of the first one until something in it changes."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

import agnette.agm.registered_commands
from agnette.agm.main import main
from agnette.config.context import invalidate_context_cache
from agnette.packages.install import install_directory_with_plan
from agnette.packages.store import context_layers, global_store
from tests._package_helpers import install_directory, write_file, write_tree
from tests.conftest import GIT_IDENTITY

_MANIFEST = '[package]\nname = "{name}"\nversion = "{version}"\n'
_GREET = """\
import my-lib/words::*

@command("tools greet")
@doc("Greet someone.")
program def main(
  @doc("{doc}")
  name: text = "you",
) -> unit = print("%{{word()}}%{{name}}")
"""
_WORDS = 'def word() -> text = "Hello, "\n'


@dataclass
class Agm:
    """Runs of the ``agm`` executable, each from a process's initial state."""

    monkeypatch: pytest.MonkeyPatch
    capsys: pytest.CaptureFixture[str]
    home: Path

    def __call__(self, *argv: str) -> tuple[object, str, str]:
        """The exit status, standard output and standard error of ``agm`` *argv*."""
        # A page is not kept if its sources were written as the run began.
        time.sleep(0.02)
        invalidate_context_cache()
        self.monkeypatch.setattr(sys, "argv", ["/opt/agm/bin/agm", *argv])
        self.capsys.readouterr()
        with pytest.raises(SystemExit) as ended:
            main()
        return ended.value.code, *self.capsys.readouterr()

    def kept(self, *argv: str) -> tuple[object, str, str] | None:
        """The result of ``agm`` *argv* if it needs no command line interface, else ``None``."""
        with self.monkeypatch.context() as patch:
            patch.setattr(
                agnette.agm.registered_commands,
                "run_registered_command",
                lambda _args: sys.exit("not kept"),
            )
            result = self(*argv)
        return None if result[0] == "not kept" else result

    def fresh(self, *argv: str) -> tuple[object, str, str]:
        """The result of ``agm`` *argv* with no page kept."""
        shutil.rmtree(self.pages, ignore_errors=True)
        return self(*argv)

    @property
    def pages(self) -> Path:
        return Path(os.environ["XDG_CACHE_HOME"], "agm", "help")


@pytest.fixture
def agm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Agm:
    """``agm`` in an empty directory, with an empty home and cache."""
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.chdir(work)
    monkeypatch.setattr(sys, "argv", ["/opt/agm/bin/agm"])
    return Agm(monkeypatch, capsys, home)


def _write_tools(root: Path, *, doc: str = "Whom to greet.", version: str = "1.0.0") -> Path:
    """Write a package with the command ``tools greet`` at *root*, and one it depends on."""
    write_tree(
        root,
        {
            "tools/package.toml": _MANIFEST.format(name="tools", version=version)
            + '\n[dependencies]\nmy-lib = "1.0"\n',
            "tools/src/greet.agl": _GREET.format(doc=doc),
            "my-lib/package.toml": _MANIFEST.format(name="my-lib", version="1.0.0"),
            "my-lib/src/words.agl": _WORDS,
        },
    )
    return root


def _install(root: Path, home: Path, *, editable: bool = False) -> None:
    for name in ("my-lib", "tools"):
        install_directory(root / name, home=home, editable=editable)


@pytest.fixture
def source(tmp_path: Path, agm: Agm) -> Path:
    """The directory of the source of the packages ``tools`` and ``my-lib``, both editable."""
    root = _write_tools(tmp_path / "source")
    _install(root, agm.home, editable=True)
    return root


_REGISTERED = [
    ("tools", "greet", "-h"),
    ("tools", "greet", "--help"),
    ("help", "tools", "greet"),
    ("tools",),
    ("tools", "-h"),
    ("help", "tools"),
    (),
    ("--help",),
    ("help",),
]


def test_a_repeated_request_prints_the_same_from_the_cache(
    agm: Agm, source: Path, subtests: pytest.Subtests
) -> None:
    for argv in (
        *_REGISTERED,
        ("config", "--help"),
        ("help", "exec"),
        ("exec", "-h"),
        ("run",),
        ("--version",),
    ):
        with subtests.test(argv=argv):
            first = agm.fresh(*argv)

            assert first[0] == 0 and first[1] and not first[2]
            assert agm.kept(*argv) == first


def test_what_is_no_plain_request_for_help_is_not_kept(
    agm: Agm, source: Path, subtests: pytest.Subtests
) -> None:
    for argv in (
        ("tools", "greet", "--name", "a/b", "-h"),
        ("tools", "missing", "-h"),
        ("help", "missing"),
        ("config", "missing"),
    ):
        with subtests.test(argv=argv):
            agm(*argv)

            assert agm.kept(*argv) is None


def test_running_a_command_keeps_nothing(agm: Agm, source: Path) -> None:
    assert agm("tools", "greet", "--name", "me")[1] == "Hello, me\n"

    assert not agm.pages.exists()


def test_a_page_serves_every_directory_outside_a_project(
    agm: Agm, source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = agm("tools", "greet", "-h")
    other = tmp_path / "other" / "deep"
    other.mkdir(parents=True)
    monkeypatch.chdir(other)

    assert agm.kept("tools", "greet", "-h") == first


def _edit_program(source: Path, home: Path) -> None:
    write_file(source / "tools/src/greet.agl", _GREET.format(doc="Somebody."))


def _edit_dependency(source: Path, home: Path) -> None:
    write_file(source / "my-lib/src/words.agl", "def other() -> int = 1\n")


def _add_command(source: Path, home: Path) -> None:
    write_file(
        source / "tools/src/nested/leave.agl",
        '@command("tools leave")\nprogram def main() -> unit = ()\n',
    )


def _uninstall(source: Path, home: Path) -> None:
    global_store(home=home).index_path.unlink()


def _switch_version(source: Path, home: Path) -> None:
    root = _write_tools(source.parent / "next", doc="Somebody else.", version="1.1.0")
    install_directory(root / "tools", home=home)


def _add_ambiguous_module(source: Path, home: Path) -> None:
    write_file(home / ".agm/lib/my-lib/words.agl", _WORDS)


@pytest.mark.parametrize(
    ("change", "pages"),
    [
        (_edit_program, [("tools", "greet", "-h")]),
        (_edit_dependency, [("tools", "greet", "-h")]),
        (_add_ambiguous_module, [("tools", "greet", "-h")]),
        (_switch_version, [("tools", "greet", "-h")]),
        (_add_command, [("tools",), ("--help",)]),
        (_uninstall, [("tools", "greet", "-h"), ("tools",), ("--help",)]),
    ],
)
def test_a_change_of_packages_shows_in_the_next_page(
    agm: Agm,
    source: Path,
    change: Callable[[Path, Path], None],
    pages: list[tuple[str, ...]],
) -> None:
    before = {argv: agm(*argv) for argv in pages}
    assert {argv: agm.kept(*argv) for argv in pages} == before

    change(source, agm.home)
    after = {argv: agm(*argv) for argv in pages}

    assert [argv for argv in pages if after[argv] == before[argv]] == []
    assert after == {argv: agm.fresh(*argv) for argv in pages}


def test_the_page_of_a_program_that_cannot_be_read_is_not_kept(agm: Agm, source: Path) -> None:
    write_file(source / "my-lib/src/words.agl", "def (\n")

    agm("tools", "greet", "-h")

    assert agm.kept("tools", "greet", "-h") is None


def test_the_overview_without_the_registered_commands_is_not_kept(agm: Agm, source: Path) -> None:
    global_store(home=agm.home).index_path.write_text("[", encoding="utf-8")

    assert agm("--help")[0] == 0

    assert agm.kept("--help") is None


def test_a_created_or_edited_config_file_is_read_again(agm: Agm, source: Path) -> None:
    config = agm.home / ".agm/config.toml"
    argv = ("tools", "greet", "-h")
    agm(*argv)

    # Pinned to a version that is not there, the package has no command.
    for content in ('[packages]\ntools = "9.0.0"\n', "", '[packages]\ntools = "8.0.0"\n'):
        write_file(config, content)
        assert agm.kept(*argv) is None
        assert agm(*argv) == agm.fresh(*argv)


def test_a_variable_that_a_config_file_refers_to_is_read_again(
    agm: Agm, source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_file(agm.home / ".agm/config.toml", '[modules]\nlib_root = "$MY_LIBRARY"\n')
    monkeypatch.setenv("MY_LIBRARY", str(tmp_path / "library"))
    argv = ("tools", "greet", "-h")
    first = agm(*argv)
    assert first[2] == ""
    assert agm.kept(*argv) == first

    monkeypatch.setenv("MY_LIBRARY", str(tmp_path / "other"))

    assert agm.kept(*argv) is None


def test_a_module_added_to_a_configured_root_shows_in_the_next_page(
    agm: Agm, source: Path, tmp_path: Path
) -> None:
    write_file(agm.home / ".agm/config.toml", '[modules]\nroots = ["../../shared"]\n')
    (tmp_path / "shared").mkdir()
    argv = ("tools", "greet", "-h")
    before = agm(*argv)
    assert agm.kept(*argv) == before

    # It makes the program's import of a module of that path ambiguous.
    write_file(tmp_path / "shared/my-lib/words.agl", _WORDS)
    after = agm(*argv)

    assert after != before
    assert after == agm.fresh(*argv)


@pytest.mark.parametrize("name", ["COLUMNS", "AGM_HOME"])
def test_each_width_and_home_has_its_own_page(
    agm: Agm, source: Path, name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first = agm("tools", "greet", "-h")
    with monkeypatch.context() as patch:
        patch.setenv(name, "50" if name == "COLUMNS" else str(tmp_path / "elsewhere"))
        assert agm.kept("tools", "greet", "-h") is None
        assert agm("tools", "greet", "-h") != first

    assert agm.kept("tools", "greet", "-h") == first


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=cwd, env={**os.environ, **GIT_IDENTITY}, check=True, capture_output=True
    )


def test_a_project_around_the_working_directory_has_its_own_packages(
    agm: Agm, source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    inner = project / "notes/today"
    inner.mkdir(parents=True)
    monkeypatch.chdir(inner)
    argv = ("tools", "greet", "-h")
    outside = agm(*argv)

    (project / "repo").mkdir()
    _git(project / "repo", "init")
    assert agm.kept(*argv) is None
    assert agm(*argv) == outside
    assert agm.kept(*argv) == outside

    write_file(project / "config/config.toml", '[packages]\ntools = "9.0.0"\n')
    assert agm(*argv) != outside

    write_file(project / "config/config.toml", "")
    root = _write_tools(tmp_path / "next", doc="Somebody else.", version="1.1.0")
    install_directory_with_plan(
        context_layers(home=agm.home, proj_dir=project), root / "tools", editable=False
    )
    assert agm(*argv) != outside

    monkeypatch.chdir(tmp_path)
    assert agm.kept(*argv) == outside


def test_a_project_below_the_root_of_a_repository_has_its_own_packages(
    agm: Agm, source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repository"
    project, beside = repo / "project", repo / "beside"
    beside.mkdir(parents=True)
    _git(repo, "init")
    write_file(project / ".agm/config/config.toml", '[packages]\ntools = "9.0.0"\n')
    argv = ("tools", "greet", "-h")
    monkeypatch.chdir(beside)
    outside = agm(*argv)
    assert agm.kept(*argv) == outside

    monkeypatch.chdir(project)
    assert agm.kept(*argv) is None
    assert agm(*argv) != outside


def test_a_page_in_a_repository_is_for_its_branch(
    agm: Agm, source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo-with-branches"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "commit", "--allow-empty", "-m", "start")
    _git(repo, "worktree", "add", "-b", "side", str(tmp_path / "side"))
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(repo, "config", "--worktree", "core.bare", "false")
    for directory in (repo, tmp_path / "side"):
        monkeypatch.chdir(directory)
        assert agm.kept("tools") is None
        first = agm("tools")
        assert agm.kept("tools") == first

        _git(directory, "switch", "-c", f"new-{directory.name}")
        assert agm.kept("tools") is None


def test_nothing_is_kept_where_git_or_the_project_may_be_elsewhere(
    agm: Agm,
    source: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subtests: pytest.Subtests,
) -> None:
    for doubt in ("include", "reftable", "bare", "variable", "relative"):
        repo = tmp_path / doubt
        repo.mkdir()
        _git(repo, "init")
        with subtests.test(doubt=doubt), monkeypatch.context() as patch:
            patch.chdir(repo)
            if doubt == "include":
                _git(repo, "config", "include.path", str(tmp_path / "more"))
            elif doubt == "reftable":
                (repo / ".git/reftable").mkdir()
            elif doubt == "bare":
                patch.chdir(repo / ".git")
            elif doubt == "variable":
                patch.setenv("GIT_DIR", str(repo / ".git"))
            else:
                patch.setenv("PROJ_DIR", "somewhere")

            agm("tools")

            assert agm.kept("tools") is None


def test_a_damaged_page_is_rendered_again(
    agm: Agm, source: Path, subtests: pytest.Subtests
) -> None:
    first = agm("tools")
    (path,) = agm.pages.iterdir()
    data = path.read_bytes()
    for damage in (
        "cut",
        "changed",
        "empty",
        "directory",
    ):
        with subtests.test(damage=damage):
            path.unlink()
            if damage == "directory":
                path.mkdir()
            else:
                path.write_bytes(
                    {"cut": data[:-1], "changed": data[:-1] + b"\0", "empty": b""}[damage]
                )

            assert agm.kept("tools") is None
            assert agm("tools") == first
            assert [left.name for left in agm.pages.iterdir()] == [path.name]


def test_a_page_that_cannot_be_stored_leaves_nothing_behind(
    agm: Agm, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    agm("run")
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", full)
        assert agm("config", "--help")[::2] == (0, "")

    assert [path.name for path in agm.pages.iterdir()] == ["+run"]


def test_a_read_only_cache_does_not_disturb_help(agm: Agm) -> None:
    agm.pages.mkdir(parents=True)
    agm.pages.chmod(0o500)

    assert agm("config", "--help")[::2] == (0, "")


def test_a_cache_that_cannot_be_written_does_not_disturb_help(agm: Agm, tmp_path: Path) -> None:
    (tmp_path / "cache").write_text("", encoding="utf-8")

    assert agm("config", "--help")[::2] == (0, "")


def test_a_page_whose_source_changes_while_it_is_rendered_is_not_kept(
    agm: Agm, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_command = agnette.agm.registered_commands.run_registered_command

    def edited_meanwhile(args: Sequence[str]) -> bool:
        _edit_program(source, agm.home)
        return run_command(args)

    with monkeypatch.context() as patch:
        patch.setattr(agnette.agm.registered_commands, "run_registered_command", edited_meanwhile)
        agm("tools", "greet", "-h")

    assert agm.kept("tools", "greet", "-h") is None


def test_the_cache_stays_bounded(agm: Agm, source: Path) -> None:
    for number in range(270):
        write_file(agm.pages / f"+old-{number}", "")
    agm("tools")
    for width in range(40, 52):
        agm.monkeypatch.setenv("COLUMNS", str(width))
        agm("tools")

    assert len(list(agm.pages.iterdir())) <= 256
    assert agm.kept("tools") is not None
    agm.monkeypatch.setenv("COLUMNS", "40")
    assert agm.kept("tools") is None


def test_links_in_a_package_are_part_of_it(agm: Agm, source: Path, tmp_path: Path) -> None:
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    link = source / "tools/src/data"
    link.symlink_to(tmp_path / "one")
    write_file(source / "tools/src/__pycache__/x.pyc", "")
    first = agm("tools")
    assert agm.kept("tools") == first

    link.unlink()
    link.symlink_to(tmp_path / "two")

    assert agm.kept("tools") is None


@pytest.mark.parametrize("repository", ["none", "plain", "uncertain"])
def test_an_installation_keeps_the_help_of_every_command(
    agm: Agm, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: str
) -> None:
    root = _write_tools(tmp_path / "source")
    directory = tmp_path / "here"
    directory.mkdir()
    if repository != "none":
        _git(directory, "init")
    if repository == "uncertain":
        _git(directory, "config", "include.path", str(tmp_path / "more"))
    monkeypatch.chdir(directory)

    for name in ("my-lib", "tools"):
        assert agm("pkg", "install", str(root / name))[0] == 0

    kept_in = [tmp_path / "work", *([directory] if repository != "uncertain" else [])]
    for place in kept_in:
        monkeypatch.chdir(place)
        pages = {argv: agm.kept(*argv) for argv in _REGISTERED[:6]}
        assert None not in pages.values()
        assert {argv: agm(*argv) for argv in pages} == pages
    assert {argv: agm.fresh(*argv) for argv in pages} == pages


def test_switching_versions_keeps_the_help_of_the_selected_one(agm: Agm, tmp_path: Path) -> None:
    for version, doc in (("1.0.0", "Old."), ("2.0.0", "New.")):
        root = _write_tools(tmp_path / version, doc=doc, version=version)
        _install(root, agm.home)

    assert agm("pkg", "switch", "tools@1.0.0")[0] == 0

    page = agm.kept("tools", "greet", "-h")
    assert page is not None
    assert page == agm.fresh("tools", "greet", "-h")


def test_a_dry_run_of_an_installation_keeps_nothing(agm: Agm, tmp_path: Path) -> None:
    root = _write_tools(tmp_path / "source")
    _install(root, agm.home)

    assert agm("pkg", "install", "--reinstall", "--dry-run", str(root / "tools"))[0] == 0

    assert agm.kept("tools", "greet", "-h") is None


def test_an_installation_keeps_no_help_of_a_command_that_cannot_be_described(
    agm: Agm, source: Path, tmp_path: Path
) -> None:
    write_file(source / "my-lib/src/words.agl", "def word() -> text = 3\n")
    write_tree(
        tmp_path / "other",
        {
            "package.toml": _MANIFEST.format(name="other", version="1.0.0"),
            "src/main.agl": '@command("other")\nprogram def main() -> unit = ()\n',
        },
    )

    assert agm("pkg", "install", str(tmp_path / "other")) == (0, "installed other 1.0.0\n", "")

    assert agm.kept("tools", "greet", "-h") is None
    assert agm.kept("tools") is not None
    assert agm.kept("other", "-h") is not None
