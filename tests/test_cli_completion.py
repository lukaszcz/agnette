"""Tests for Typer completion helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import click
import pytest
import typer
from typer._completion_classes import ZshComplete

import agnette.agm.completion as completion
import agnette.vcs.git as git_helpers
from agnette.packages.layout import MODULE_TREE_DIRNAME
from agnette.packages.record import write_record
from agnette.packages.store import global_store
from tests._completion_helpers import values_here
from tests._exec_helpers import use_home
from tests._fs_helpers import make_undecodable_file
from tests._git_helpers import git_run, init_repo
from tests._package_helpers import install_directory, write_installed_package

_PARAM_SURFACE_PACKAGE = Path(__file__).parent / "agl" / "packages" / "param_surface"


def _make_ctx(**params: Any) -> click.Context:
    """Create a Click Context with the given params for completion testing."""
    ctx = click.Context(click.Command("test"))
    ctx.params.update(params)
    return ctx


def _root_ctx() -> click.Context:
    """Create a Context for the ``agm`` group, as shell completion resolves it."""
    from typer.main import get_command

    import agnette.agm.cli as cli

    return click.Context(get_command(cli.app))


def test_complete_registered_commands_reads_active_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import semver

    from agnette.packages.activation import (
        ActivationIndex,
        ActivePackage,
        CommandRegistration,
        write_activation_index,
    )

    home = tmp_path / "home"
    package_root = home / ".agm" / "packages" / "tools" / "1.0.0"
    package_root.mkdir(parents=True)
    (package_root / MODULE_TREE_DIRNAME).mkdir()
    (package_root / MODULE_TREE_DIRNAME / "lint.agl").write_text(
        "enum Level\n"
        '  | @name("silent") Silent\n'
        '  | @name("error") Error\n'
        '  | @name("warn") Warn\n'
        '  | @name("info") Info\n'
        '  | @name("debug") Debug\n'
        "\n"
        "@param\n"
        '@opt-name("log-level")\n'
        "var level: Level = Info\n"
        "\n"
        "program def main(\n"
        '  @arg-named @opt-name("program-level") mode: Level,\n'
        '  @arg-named @opt-name("optional-level") maybe: Option[Level],\n'
        '  @arg-named @opt-name("default-level") fallback: Optional[Level]\n'
        ") -> unit =\n"
        "  let _ = level\n",
        encoding="utf-8",
    )
    (package_root / "package.toml").write_text(
        """[package]
name = "tools"
version = "1.0.0"

[commands]
"tools lint" = { program = "tools/lint::main" }
review-tools = { program = "tools/review::main" }
""",
        encoding="utf-8",
    )
    write_record(package_root)
    write_activation_index(
        global_store(home=home),
        ActivationIndex(
            packages={"tools": ActivePackage(semver.Version.parse("1.0.0"))},
            commands={
                "tools lint": CommandRegistration("tools", "tools/lint::main"),
                "review-tools": CommandRegistration("tools", "tools/review::main"),
            },
        ),
    )
    use_home(monkeypatch, home, tmp_path)

    from agnette.agm.cli import app

    cli_command = typer.main.get_command(app)
    shell_complete = ZshComplete(cli_command, {}, "agm", "_AGM_COMPLETE")

    first_segments = [item.value for item in shell_complete.get_completions([], "to")]
    assert "tools" in first_segments
    assert "tools lint" not in first_segments

    next_segments = [item.value for item in shell_complete.get_completions(["tools"], "li")]
    assert next_segments == ["lint"]

    assert shell_complete.get_completions(["tools", "lint"], "") == []
    registered_options = [
        item.value for item in shell_complete.get_completions(["tools", "lint"], "--")
    ]
    assert "--log-level" in registered_options
    assert "--program-level" in registered_options
    assert "--optional-level" in registered_options
    assert "--default-level" in registered_options
    assert "--dry-run" not in registered_options
    levels = ["silent", "error", "warn", "info", "debug"]
    for flag, expected in (
        ("--log-level", levels),
        ("--program-level", levels),
        ("--optional-level", levels),
        ("--default-level", [*levels, "default"]),
    ):
        assert [
            item.value for item in shell_complete.get_completions(["tools", "lint", flag], "")
        ] == expected
    assert completion.complete_help_path(_make_ctx(help_command=[]), "to") == ["tools"]
    assert completion.complete_help_path(_make_ctx(help_command=["tools"]), "li") == ["lint"]


def test_one_completion_loads_the_command_index_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One TAB builds the registered-command index once, not once per completion surface."""
    import agnette.agm.cli_dispatch as cli_dispatch
    from agnette.packages.activation import ActivationIndex, CommandRegistration

    index = ActivationIndex(
        packages={}, commands={"tools lint": CommandRegistration("tools", "tools/lint::main")}
    )
    loads = 0

    def counted_load(*, home: Path, proj_dir: Path | None, cwd: Path) -> ActivationIndex:
        nonlocal loads
        loads += 1
        return index

    monkeypatch.setattr(cli_dispatch, "load_command_index", counted_load)
    use_home(monkeypatch, tmp_path, tmp_path)

    from agnette.agm.cli import app

    shell_complete = ZshComplete(typer.main.get_command(app), {}, "agm", "_AGM_COMPLETE")
    shell_complete.get_completions(["tools", "lint"], "--")

    assert loads == 1


_PATH_PROGRAM = (
    "type input-file = path\n"
    "program def main(\n"
    "  @arg-pos source: path,\n"
    "  @arg-pos count: int,\n"
    '  @opt-short("o") out: path = "out.txt",\n'
    "  journal: Option[path] = None,\n"
    '  name: text = "x",\n'
    "  extra: Optional[input-file] = Default,\n"
    ") -> unit = ()\n"
)


def _completion_values(args: list[str], incomplete: str) -> list[str]:
    from agnette.agm.cli import app

    shell_complete = ZshComplete(typer.main.get_command(app), {}, "agm", "_AGM_COMPLETE")
    return [cast(str, item.value) for item in shell_complete.get_completions(args, incomplete)]


class TestPathCompletionSurfaces:
    """A setting and an AgM command list paths by the same rules."""

    @pytest.fixture(autouse=True)
    def home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = tmp_path / "home"
        (home / "logs").mkdir(parents=True)
        (home / ".secret").write_text("")
        use_home(monkeypatch, home, tmp_path)

    @pytest.mark.parametrize("args", [["exec", "--trace-file"], ["config", "cp"]])
    @pytest.mark.parametrize(
        ("incomplete", "expected"),
        [("~/", ["~/logs/"]), ("~/.", ["~/.secret"]), ("", ["home/"])],
    )
    def test_completes_home_and_hidden_paths(
        self, args: list[str], incomplete: str, expected: list[str]
    ) -> None:
        assert _completion_values(args, incomplete) == expected

    def test_skips_a_name_that_is_not_utf8(self, tmp_path: Path) -> None:
        make_undecodable_file(tmp_path, b"bad\xff")

        assert _completion_values(["config", "cp"], "") == ["home/"]


class TestExecPathParameterCompletion:
    """``agm exec FILE`` completes a path-typed program parameter's value from the filesystem."""

    @pytest.fixture
    def program(self, tmp_path: Path) -> Path:
        source = tmp_path / "prog.agl"
        source.write_text(_PATH_PROGRAM, encoding="utf-8")
        (tmp_path / "data.txt").write_text("", encoding="utf-8")
        (tmp_path / "docs").mkdir()
        return source

    @pytest.mark.parametrize("flag", ["--out", "-o", "--journal", "--extra"])
    def test_a_path_option_value_completes_paths(self, program: Path, flag: str) -> None:
        values = values_here(["exec", str(program), flag], f"{program.parent}/d")

        assert f"{program.parent}/data.txt" in values
        assert f"{program.parent}/docs/" in values

    def test_an_attached_path_option_value_completes_paths(self, program: Path) -> None:
        values = values_here(["exec", str(program)], f"--out={program.parent}/da")

        assert values == [f"{program.parent}/data.txt"]

    @pytest.mark.parametrize("flag", ["--out", "--library.out"])
    def test_a_module_path_option_value_completes_paths(self, tmp_path: Path, flag: str) -> None:
        modules = tmp_path / "modules"
        modules.mkdir()
        (modules / "library.agl").write_text('@param let out: path = "out.txt"\n', encoding="utf-8")
        source = tmp_path / "prog.agl"
        source.write_text(
            "import library\nprogram def main() -> unit =\n  let _ = library::out\n",
            encoding="utf-8",
        )
        (tmp_path / "data.txt").write_text("", encoding="utf-8")

        values = values_here(["exec", "-I", str(modules), str(source), flag], f"{tmp_path}/da")

        assert values == [f"{tmp_path}/data.txt"]

    def test_an_attached_module_path_option_value_completes_paths(self, tmp_path: Path) -> None:
        modules = tmp_path / "modules"
        modules.mkdir()
        (modules / "library.agl").write_text('@param let out: path = "out.txt"\n', encoding="utf-8")
        source = tmp_path / "prog.agl"
        source.write_text(
            "import library\nprogram def main() -> unit =\n  let _ = library::out\n",
            encoding="utf-8",
        )
        (tmp_path / "data.txt").write_text("", encoding="utf-8")

        values = values_here(["exec", "-I", str(modules), str(source)], f"--out={tmp_path}/da")

        assert values == [f"{tmp_path}/data.txt"]

    def test_a_non_path_option_value_offers_nothing(self, program: Path) -> None:
        assert values_here(["exec", str(program), "--name"], f"{program.parent}/d") == []

    def test_a_path_positional_slot_completes_paths(self, program: Path) -> None:
        values = values_here(["exec", str(program), "--out", "o.txt"], f"{program.parent}/d")

        assert f"{program.parent}/data.txt" in values
        assert f"{program.parent}/docs/" in values

    def test_a_non_path_positional_slot_offers_nothing(self, program: Path) -> None:
        assert values_here(["exec", str(program), "a.txt"], f"{program.parent}/d") == []

    def test_an_unselected_program_offers_nothing(self, program: Path) -> None:
        program.write_text(
            _PATH_PROGRAM + "program def other(@arg-pos target: path) -> unit = ()\n",
            encoding="utf-8",
        )

        assert values_here(["exec", str(program)], f"{program.parent}/d") == []

    def test_the_file_slot_still_completes_agl_sources(self, program: Path) -> None:
        values = values_here(["exec"], f"{program.parent}/")

        assert str(program) in values
        assert f"{program.parent}/docs/" in values
        assert f"{program.parent}/data.txt" not in values


class TestEngineSettingCompletion:
    """The engine-only surface completes engine settings for ``agm repl`` and a bare ``exec``."""

    @pytest.fixture
    def data_dir(self, tmp_path: Path) -> Path:
        (tmp_path / "data.txt").write_text("", encoding="utf-8")
        return tmp_path

    def test_repl_completes_engine_setting_flags(self) -> None:
        values = _completion_values(["repl"], "--ti")

        assert "--timeout" in values

    def test_repl_offers_no_engine_flag_for_a_non_option_word(self) -> None:
        from typer._click.shell_completion import _resolve_context

        from agnette.agm.cli import app

        cli = typer.main.get_command(app)
        ctx = _resolve_context(cli, {}, "agm", ["repl"])
        repl_cmd = cast(click.Group, cli).commands["repl"]

        assert not any(item.value == "--timeout" for item in repl_cmd.shell_complete(ctx, "ti"))

    def test_repl_completes_an_engine_path_setting_value(self, data_dir: Path) -> None:
        values = _completion_values(["repl", "--trace-file"], f"{data_dir}/d")

        assert f"{data_dir}/data.txt" in values

    def test_exec_completes_an_engine_path_setting_value_before_the_file(
        self, data_dir: Path
    ) -> None:
        values = _completion_values(["exec", "--trace-file"], f"{data_dir}/d")

        assert f"{data_dir}/data.txt" in values

    def test_exec_without_a_program_completes_engine_setting_flags(self) -> None:
        assert "--timeout" in _completion_values(["exec"], "--ti")

    def test_exec_with_a_program_completes_each_engine_flag_once(self, tmp_path: Path) -> None:
        program = tmp_path / "prog.agl"
        program.write_text("program def main() -> unit = ()\n", encoding="utf-8")

        values = _completion_values(["exec", str(program)], "--ti")

        assert values.count("--timeout") == 1


def test_registered_command_completes_path_parameter_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import semver

    from agnette.packages.activation import (
        ActivationIndex,
        ActivePackage,
        CommandRegistration,
        write_activation_index,
    )

    home = tmp_path / "home"
    package_root = home / ".agm" / "packages" / "tools" / "1.0.0"
    (package_root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (package_root / MODULE_TREE_DIRNAME / "lint.agl").write_text(_PATH_PROGRAM, encoding="utf-8")
    (package_root / "package.toml").write_text(
        '[package]\nname = "tools"\nversion = "1.0.0"\n\n'
        '[commands]\n"tools lint" = { program = "tools/lint::main" }\n',
        encoding="utf-8",
    )
    write_record(package_root)
    write_activation_index(
        global_store(home=home),
        ActivationIndex(
            packages={"tools": ActivePackage(semver.Version.parse("1.0.0"))},
            commands={"tools lint": CommandRegistration("tools", "tools/lint::main")},
        ),
    )
    use_home(monkeypatch, home, tmp_path)
    files = tmp_path / "files"
    files.mkdir()
    (files / "data.txt").write_text("", encoding="utf-8")
    expected = f"{files}/data.txt"

    assert expected in values_here(["tools", "lint", "--out"], f"{files}/d")
    assert expected in values_here(["tools", "lint", "-o"], f"{files}/d")
    assert values_here(["tools", "lint"], f"--journal={files}/d") == [expected]
    assert expected in values_here(["tools", "lint"], f"{files}/d")
    assert expected in values_here(
        ["tools", "lint", "--trace-file", "trace.jsonl", "--no-trace"], f"{files}/d"
    )
    assert values_here(["tools", "lint", "--name"], f"{files}/d") == []
    assert values_here(["tools", "lint", "--timeout"], f"{files}/d") == []
    assert values_here(["tools", "lint", "a.txt"], f"{files}/d") == []
    assert values_here(["tools", "lint", "a.txt", "3"], f"{files}/d") == []
    assert completion.registered_command_positional_completion(["nope"], "", _make_ctx()) == []


def test_installed_exec_reference_offers_program_value_argument_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import semver

    from agnette.packages.activation import ActivationIndex, ActivePackage, write_activation_index

    home = tmp_path / "home"
    package_root = home / ".agm" / "packages" / "tools" / "1.0.0"
    module = package_root / MODULE_TREE_DIRNAME / "review.agl"
    module.parent.mkdir(parents=True)
    (package_root / "package.toml").write_text(
        '[package]\nname = "tools"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    module.write_text(
        "program def main(@arg-named region: text, verbose: bool = false) -> unit = print region\n",
        encoding="utf-8",
    )
    write_record(package_root)
    write_activation_index(
        global_store(home=home),
        ActivationIndex({"tools": ActivePackage(semver.Version.parse("1.0.0"))}),
    )
    use_home(monkeypatch, home, tmp_path)

    from agnette.agm.cli import app

    shell_complete = ZshComplete(typer.main.get_command(app), {}, "agm", "_AGM_COMPLETE")
    values = [
        item.value for item in shell_complete.get_completions(["exec", "tools/review::main"], "--")
    ]

    assert "--region" in values
    assert "--verbose" in values
    assert "--no-verbose" in values


def test_installed_exec_reference_uses_its_selected_program_for_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import semver

    from agnette.packages.activation import ActivationIndex, ActivePackage, write_activation_index

    home = tmp_path / "home"
    package_root = home / ".agm" / "packages" / "tools" / "1.0.0"
    module = package_root / MODULE_TREE_DIRNAME / "review.agl"
    module.parent.mkdir(parents=True)
    (package_root / "package.toml").write_text(
        '[package]\nname = "tools"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    module.write_text(
        "program def first(@arg-named level: text) -> unit = ()\n"
        "program def second(@arg-named region: text) -> unit = ()\n",
        encoding="utf-8",
    )
    write_record(package_root)
    write_activation_index(
        global_store(home=home),
        ActivationIndex({"tools": ActivePackage(semver.Version.parse("1.0.0"))}),
    )
    use_home(monkeypatch, home, tmp_path)

    from agnette.agm.cli import app

    shell_complete = ZshComplete(typer.main.get_command(app), {}, "agm", "_AGM_COMPLETE")
    values = [
        item.value
        for item in shell_complete.get_completions(["exec", "tools/review::second"], "--")
    ]

    assert "--region" in values
    assert "--level" not in values


@pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="permission bits are meaningless for root or on non-POSIX platforms",
)
def test_completion_treats_an_unreadable_colon_named_file_as_a_file_not_a_reference(
    tmp_path: Path,
) -> None:
    """Regression: completion used to decide "installed reference" by catching
    ``OSError`` from reading the file, which disagreed with execution's
    ``is_file()``-based rule for an existing-but-unreadable file whose name
    contains ``::``. Both must classify it as a file (and so both simply fail
    to read it) rather than treating it as a package reference.
    """
    unreadable = tmp_path / "pkg::mod.agl"
    unreadable.write_text("let level: int = 1\n", encoding="utf-8")
    unreadable.chmod(0)
    try:
        from agnette.agm.cli_support.exec_target import is_installed_reference

        assert is_installed_reference(str(unreadable), code=None) is False

        from agnette.agm.cli import app

        shell_complete = ZshComplete(typer.main.get_command(app), {}, "agm", "_AGM_COMPLETE")
        values = [
            item.value for item in shell_complete.get_completions(["exec", str(unreadable)], "--")
        ]

        # Degrades to base completion (the file can't be read) rather than
        # attempting package resolution for "pkg::mod.agl" as a reference.
        assert "--agent" in values
        assert "--level" not in values
    finally:
        unreadable.chmod(0o644)


@pytest.mark.usefixtures("self_validation_disabled")
def test_registered_param_completion_degrades_on_unknown_or_unavailable_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import agnette.agm.cli_dispatch as dispatch
    from agnette.packages.activation import ActivationIndex

    use_home(monkeypatch, tmp_path / "home", tmp_path)
    monkeypatch.setattr(dispatch, "load_command_index", lambda **_: ActivationIndex())

    assert (
        completion.registered_command_param_completion(["tools", "lint"], "--", _root_ctx()) == []
    )

    monkeypatch.setattr(
        dispatch,
        "load_command_index",
        lambda **_: (_ for _ in ()).throw(RuntimeError("unavailable")),
    )

    assert (
        completion.registered_command_param_completion(["tools", "lint"], "--", _root_ctx()) == []
    )


def test_registered_command_param_completion_offers_program_value_argument_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completion for a registered command offers the referenced program's
    own value-parameter flags (and ``--no-`` forms).
    """
    import semver

    from agnette.packages.activation import (
        ActivationIndex,
        ActivePackage,
        CommandRegistration,
        write_activation_index,
    )

    home = tmp_path / "home"
    package_root = home / ".agm" / "packages" / "tools" / "1.0.0"
    package_root.mkdir(parents=True)
    (package_root / MODULE_TREE_DIRNAME).mkdir()
    (package_root / MODULE_TREE_DIRNAME / "lint.agl").write_text(
        "@param let module-verbose: bool = false\n"
        "program def main(@arg-named tag: text, verbose: bool = false) -> unit =\n"
        "  let _ = module-verbose\n",
        encoding="utf-8",
    )
    (package_root / "package.toml").write_text(
        """[package]
name = "tools"
version = "1.0.0"

[commands]
"tools lint" = { program = "tools/lint::main" }
""",
        encoding="utf-8",
    )
    write_record(package_root)
    write_activation_index(
        global_store(home=home),
        ActivationIndex(
            packages={"tools": ActivePackage(semver.Version.parse("1.0.0"))},
            commands={"tools lint": CommandRegistration("tools", "tools/lint::main")},
        ),
    )
    use_home(monkeypatch, home, tmp_path)

    values = [
        item.value
        for item in completion.registered_command_param_completion(
            ["tools", "lint"], "--", _root_ctx()
        )
    ]

    assert "--tag" in values
    assert "--verbose" in values
    assert "--no-verbose" in values
    assert "--tools.lint.module-verbose" in values
    assert "--no-tools.lint.module-verbose" in values
    assert "--dry-run" not in values
    assert "--trace-file" in values
    assert "--no-timeout" in values
    assert "--module-path" not in values


def test_registered_parameter_fixture_completion_offers_qualified_module_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registered completion exposes resolving spellings from every fixture module."""

    home = tmp_path / "home"
    install_directory(_PARAM_SURFACE_PACKAGE, home=home, env={})
    use_home(monkeypatch, home, tmp_path)

    values = [
        item.value
        for item in completion.registered_command_param_completion(
            ["param", "review"], "--", _root_ctx()
        )
    ]

    assert "--retries" in values
    assert "--logging.level" in values
    assert "--param_tools.logging.level" in values
    assert "--format.level" in values
    assert "--param_tools.format.level" in values
    assert "--level" not in values


@pytest.mark.usefixtures("self_validation_disabled")
def test_complete_registered_commands_silently_degrades_on_bad_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import agnette.agm.cli_dispatch as dispatch

    use_home(monkeypatch, tmp_path / "home", tmp_path)
    monkeypatch.setattr(
        dispatch,
        "load_command_index",
        lambda **_: (_ for _ in ()).throw(ValueError("bad index")),
    )

    assert completion.complete_registered_commands([], "", _root_ctx()) == []


def _git(cwd: Path, *args: str) -> None:
    git_run(cwd, list(args), dict(os.environ))


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A split project with branches, workspaces, a remote-tracking ref, and dependencies.

    ``repo`` is on ``main`` and has local ``feature/local``, remote-tracking
    ``origin/feature/remote``, a branch workspace ``feat/a``, a detached
    workspace at ``worktrees/feat/b``, and a detached worktree outside the
    project. ``deps/alpha`` has a checkout with a ``feature/x`` worktree, a
    detached ``pinned`` one, and a detached one outside it; ``deps/beta`` has
    no checkout. The project is the working directory.
    """
    project = tmp_path / "project"
    repo = init_repo(project / "repo", dict(os.environ))
    _git(repo, "branch", "feature/local")
    _git(repo, "update-ref", "refs/remotes/origin/feature/remote", "HEAD")
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/feature/remote")
    _git(repo, "worktree", "add", "-q", "-b", "feat/a", str(project / "worktrees" / "feat" / "a"))
    _git(repo, "worktree", "add", "-q", "--detach", str(project / "worktrees" / "feat" / "b"))
    _git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "elsewhere"))
    alpha = init_repo(project / "deps" / "alpha" / "repo", dict(os.environ))
    alpha_worktrees = alpha.parent / "worktrees"
    _git(alpha, "worktree", "add", "-q", "-b", "feature/x", str(alpha_worktrees / "feature" / "x"))
    _git(alpha, "worktree", "add", "-q", "--detach", str(alpha_worktrees / "pinned"))
    _git(alpha, "worktree", "add", "-q", "--detach", str(tmp_path / "alpha-elsewhere"))
    (project / "deps" / "beta").mkdir()
    (project / "deps" / "notes.txt").write_text("", encoding="utf-8")
    monkeypatch.chdir(project)
    return project


_PROJECT_BRANCHES = ["feat/a", "feature/local", "feature/remote", "main"]


def test_open_target_completes_the_repo_and_every_branch(project: Path) -> None:
    assert completion.complete_open_target("") == [*_PROJECT_BRANCHES, "repo"]
    assert completion.complete_open_target("feat") == ["feat/a", "feature/local", "feature/remote"]


def test_worktree_branch_completes_every_branch(project: Path) -> None:
    assert completion.complete_worktree_branch("") == _PROJECT_BRANCHES


def test_close_branch_completes_branch_workspaces(project: Path) -> None:
    assert completion.complete_close_branch("feat/") == ["feat/a", "feat/b"]


def test_branch_completion_keeps_a_remote_branch_a_local_name_makes_ambiguous(
    project: Path,
) -> None:
    _git(project / "repo", "branch", "origin/feature/remote")

    assert completion.complete_worktree_branch("") == sorted(
        [*_PROJECT_BRANCHES, "origin/feature/remote"]
    )


def test_branch_completion_omits_a_detached_main_checkout(project: Path) -> None:
    _git(project / "repo", "checkout", "-q", "--detach")

    assert completion.complete_worktree_branch("") == _PROJECT_BRANCHES


@pytest.mark.parametrize(
    "fault",
    ["current_branch", "worktree_list", "fetch_output"],
)
def test_branch_completion_keeps_what_git_still_reports(
    project: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    def failing(*_args: object, **_kwargs: object) -> object:
        if fault == "fetch_output":
            return 1, "", "error"
        raise SystemExit(1)

    monkeypatch.setattr(git_helpers, fault, failing)

    expected = ["feat/a", "main"] if fault == "fetch_output" else _PROJECT_BRANCHES
    assert completion.complete_worktree_branch("") == expected


def test_dep_name_completes_dependency_directories(project: Path) -> None:
    assert completion.complete_dep_name("") == ["alpha", "beta"]


@pytest.mark.parametrize(
    ("dep", "expected"),
    [("alpha", ["feature/x", "main"]), ("beta", []), ("missing", []), ("", [])],
)
def test_dep_branch_completes_the_selected_dependency(
    project: Path, dep: str, expected: list[str]
) -> None:
    assert completion.complete_dep_branch(_make_ctx(dep=dep), "") == expected


def test_dep_target_completes_dependencies_their_repos_and_worktrees(project: Path) -> None:
    assert completion.complete_dep_target("") == [
        "alpha",
        "alpha/feature/x",
        "alpha/pinned",
        "alpha/repo",
        "beta",
    ]


def test_dep_target_lists_no_worktrees_of_a_dependency_without_commits(project: Path) -> None:
    alpha = project / "deps" / "alpha"
    shutil.rmtree(alpha)
    _git(project, "init", "-q", "-b", "main", str(alpha / "repo"))

    assert completion.complete_dep_target("alpha") == ["alpha", "alpha/repo"]


@pytest.mark.parametrize("fault", ["current_branch", "worktree_list"])
def test_dep_target_omits_worktrees_git_cannot_list(
    project: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr(git_helpers, fault, lambda *_a, **_k: (_ for _ in ()).throw(SystemExit(1)))

    assert completion.complete_dep_target("alpha") == ["alpha", "alpha/repo"]


@pytest.mark.parametrize(
    "complete",
    [
        lambda: completion.complete_open_target(""),
        lambda: completion.complete_worktree_branch(""),
        lambda: completion.complete_close_branch(""),
        lambda: completion.complete_dep_name(""),
        lambda: completion.complete_dep_branch(_make_ctx(dep="alpha"), ""),
        lambda: completion.complete_dep_target(""),
    ],
    ids=["open", "worktree", "close", "dep-name", "dep-branch", "dep-target"],
)
def test_project_completers_offer_nothing_outside_a_project(
    complete: Callable[[], list[str]],
) -> None:
    assert complete() == []


def test_branch_completion_of_a_repo_without_commits_offers_its_checked_out_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    _git(tmp_path, "init", "-q", "-b", "main", str(project / "repo"))
    monkeypatch.chdir(project)

    assert completion.complete_open_target("") == ["main", "repo"]


def test_dep_completers_offer_nothing_without_a_deps_directory(project: Path) -> None:
    shutil.rmtree(project / "deps")

    assert completion.complete_dep_name("") == []
    assert completion.complete_dep_target("") == []


def test_complete_help_path_suggests_subcommands() -> None:
    assert completion.complete_help_path(_make_ctx(help_command=["wt"]), "n") == ["new"]
    assert completion.complete_help_path(_make_ctx(help_command=["config"]), "e") == ["env"]
    assert completion.complete_help_path(_make_ctx(help_command=["dep"]), "") == [
        "list",
        "new",
        "remove",
        "rm",
        "switch",
    ]
    assert completion.complete_help_path(_make_ctx(help_command=["sync", "pull"]), "") == []
    assert completion.complete_help_path(_make_ctx(help_command=[]), "o") == ["open"]
    assert completion.complete_help_path(_make_ctx(), "r") == ["repl", "run"]


def test_complete_help_path_offers_every_built_in_command() -> None:
    from typer.core import TyperGroup
    from typer.main import get_command

    import agnette.agm.cli as cli

    def missing(command: object, path: tuple[str, ...]) -> list[str]:
        if not isinstance(command, TyperGroup):
            return []
        ctx = click.Context(command)
        names = command.list_commands(ctx)
        offered = completion.complete_help_path(_make_ctx(help_command=list(path)), "")
        gaps = [" ".join((*path, name)) for name in names if name not in offered]
        for name in names:
            gaps += missing(command.get_command(ctx, name), (*path, name))
        return gaps

    assert missing(get_command(cli.app), ()) == []


def test_nested_registered_help_does_not_leak_builtin_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    write_installed_package(home, "tools", commands={"tools pkg lint": "tools/main::main"})
    monkeypatch.setenv("HOME", str(home))

    assert completion.complete_help_path(_make_ctx(help_command=["tools", "pkg"]), "") == ["lint"]
    assert completion.complete_help_path(_make_ctx(help_command=("tools", "pkg")), "") == ["lint"]


def _write_executables(bin_dir: Path, *names: str, mode: int = 0o755) -> None:
    bin_dir.mkdir(exist_ok=True)
    for name in names:
        tool = bin_dir / name
        tool.write_text("#!/bin/sh\n")
        tool.chmod(mode)


def test_complete_run_command_lists_executables_and_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin"
    _write_executables(bin_dir, "npm", "npx")
    _write_executables(bin_dir, "npm-notes", mode=0o644)
    monkeypatch.setenv("PATH", os.pathsep.join(["", str(tmp_path / "missing-bin"), str(bin_dir)]))
    cwd = tmp_path / "work"
    cwd.mkdir()
    (cwd / "package.json").write_text("{}")
    monkeypatch.chdir(cwd)

    assert completion.complete_run_command(_make_ctx(), "np") == ["npm", "npx"]
    assert completion.complete_run_command(_make_ctx(run_command_args=["npm"]), "pack") == [
        "package.json"
    ]


def test_complete_run_command_lists_executables_without_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_executables(tmp_path / "bin", "npm")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.chdir(tmp_path)

    assert completion.complete_run_command(_make_ctx(), "np") == ["npm"]


def test_complete_run_command_includes_config_aliases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    init_repo(project / "repo", dict(os.environ))
    git = shutil.which("git")
    assert git is not None
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "git").symlink_to(git)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    (project / "config").mkdir()
    (project / "config" / "config.toml").write_text(
        '[run.ai-review]\nalias = "python"\n[run.publish]\nalias = "uv"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(project)

    assert completion.complete_run_command(_make_ctx(), "ai") == ["ai-review"]


@pytest.mark.parametrize("broken", ["malformed", "directory"])
def test_complete_run_command_ignores_an_unreadable_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: str
) -> None:
    _write_executables(tmp_path / "bin", "npm")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    config = tmp_path / ".agm" / "config.toml"
    config.parent.mkdir()
    if broken == "malformed":
        config.write_text("[run\n", encoding="utf-8")
    else:
        config.mkdir()
    monkeypatch.chdir(tmp_path)

    assert completion.complete_run_command(_make_ctx(), "") == ["npm"]


def _fake_tmux(monkeypatch: pytest.MonkeyPatch, *, returncode: int = 0, stdout: str = "") -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        del args, kwargs
        return subprocess.CompletedProcess(["tmux"], returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)


def test_complete_tmux_session_reads_tmux_output(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_tmux(monkeypatch, stdout="alpha\nbeta\n")

    assert completion.complete_tmux_session("a") == ["alpha"]


def test_complete_tmux_window_reads_tmux_output(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_tmux(monkeypatch, stdout="@1\n@2\n")

    assert completion.complete_tmux_window("@") == ["@1", "@2"]


@pytest.mark.parametrize(
    "complete", [completion.complete_tmux_session, completion.complete_tmux_window]
)
def test_tmux_completion_offers_nothing_when_tmux_fails(
    monkeypatch: pytest.MonkeyPatch, complete: Callable[[str], list[str]]
) -> None:
    _fake_tmux(monkeypatch, returncode=1, stdout="stale\n")

    assert complete("") == []


@pytest.mark.usefixtures("self_validation_disabled")
@pytest.mark.parametrize(
    "complete", [completion.complete_tmux_session, completion.complete_tmux_window]
)
def test_tmux_completion_ignores_missing_tmux(
    monkeypatch: pytest.MonkeyPatch, complete: Callable[[str], list[str]]
) -> None:
    monkeypatch.setenv("PATH", "")

    assert complete("") == []


def test_completion_propagates_termination(monkeypatch: pytest.MonkeyPatch) -> None:
    from agnette.core.process import TerminationExit

    def terminate(*args: object, **kwargs: object) -> None:
        raise TerminationExit

    monkeypatch.setattr(completion.subprocess, "run", terminate)
    with pytest.raises(TerminationExit):
        completion.complete_tmux_session("")


def test_completion_failure_surfaces_under_self_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "")

    with pytest.raises(FileNotFoundError):
        completion.complete_tmux_session("a")


def test_a_completer_that_exits_with_an_error_leaves_the_prompt_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Commands report why they exit on stderr; completion must not print that over the prompt."""
    monkeypatch.setenv("PROJ_DIR", str(tmp_path / "missing"))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)

    assert completion.complete_close_branch("") == []
    assert capsys.readouterr().err == ""


def test_complete_pane_count_returns_common_values() -> None:
    assert completion.complete_pane_count("1") == ["1", "12", "16"]


class TestPathCompletion:
    @pytest.fixture()
    def work(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        work = tmp_path / "work"
        (work / "sub").mkdir(parents=True)
        (work / "sub" / "alpha.txt").write_text("x")
        (work / "sub" / "beta.txt").write_text("x")
        (work / "mydir").mkdir()
        (work / "myfile.txt").write_text("x")
        (work / "flow.agl").write_text("")
        (work / "bundle.agmpkg").write_text("")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "target.txt").write_text("x")
        (work / "ext").symlink_to(outside)
        monkeypatch.chdir(work)
        return work

    @pytest.mark.parametrize(
        ("incomplete", "expected"),
        [
            ("my", ["mydir/", "myfile.txt"]),
            ("sub/", ["sub/alpha.txt", "sub/beta.txt"]),
            ("sub/a", ["sub/alpha.txt"]),
            ("ext/t", ["ext/target.txt"]),
            ("../o", ["../outside/"]),
            ("missing/", []),
            ("missing/prefix", []),
        ],
    )
    def test_path_argument_completes_entries_as_typed(
        self, work: Path, incomplete: str, expected: list[str]
    ) -> None:
        assert completion.complete_path_argument(_make_ctx(), [], incomplete) == expected

    def test_dir_argument_completes_only_directories(self, work: Path) -> None:
        assert completion.complete_dir_argument(_make_ctx(), [], "") == ["ext/", "mydir/", "sub/"]

    def test_agl_file_completes_sources_and_directories(self, work: Path) -> None:
        assert completion.complete_agl_file(_make_ctx(), [], "") == [
            "ext/",
            "flow.agl",
            "mydir/",
            "sub/",
        ]

    def test_path_completion_offers_nothing_from_a_deleted_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gone = tmp_path / "gone"
        gone.mkdir()
        monkeypatch.chdir(gone)
        gone.rmdir()

        assert completion.complete_path_argument(_make_ctx(), [], "") == []


class TestExecCommandShellComplete:
    """Integration tests: ``ExecCommand.shell_complete`` wired through the real CLI.

    These tests drive completion through the Click/Typer shell_complete API
    (not just the bare helper function) to prove ``--<param>`` options are
    offered end-to-end in a real shell tab-completion session.
    """

    def _get_cli(self) -> click.BaseCommand:
        from agnette.agm.cli import app

        return typer.main.get_command(app)

    def _complete(self, args: list[str], incomplete: str) -> list[str]:
        sc = ZshComplete(self._get_cli(), {}, "agm", "_AGM_COMPLETE")
        return [c.value for c in sc.get_completions(args, incomplete)]

    def test_implicit_positional_enum_completes_values(self, tmp_path: Path) -> None:
        """A required enum parameter completes at its positional slot."""
        agl_file = tmp_path / "prog.agl"
        agl_file.write_text(
            'enum Mode\n  | @name("fast") Fast\n  | @name("slow") Slow\n\n'
            "program def main(mode: Mode) -> unit = ()\n"
        )

        assert self._complete(["exec", str(agl_file)], "") == ["fast", "slow"]
        assert self._complete(["exec", str(agl_file)], "f") == ["fast"]

    def test_enum_completion_omits_members_requiring_arguments(self, tmp_path: Path) -> None:
        """Only members a bare name can construct are offered as values."""
        agl_file = tmp_path / "prog.agl"
        agl_file.write_text(
            "enum Mode\n  | Fast\n  | Tuned(level: int)\n  | Custom(level: int = 1)\n\n"
            "program def main(mode: Mode) -> unit = ()\n"
        )

        assert self._complete(["exec", str(agl_file)], "") == ["Fast", "Custom"]

    def test_file_program_omits_implicit_positional_flag(self, tmp_path: Path) -> None:
        """``agm exec FILE --<TAB>`` offers flags only for named CLI parameters."""
        agl_file = tmp_path / "prog.agl"
        agl_file.write_text(
            "program def main(name: text, verbose: bool = false) -> unit = print name\n"
        )

        result = self._complete(["exec", str(agl_file)], "--")

        assert "--name" not in result
        assert "--verbose" in result
        assert "--no-verbose" in result

    def test_file_program_offers_both_polarities_of_a_required_negatable_parameter(
        self, tmp_path: Path
    ) -> None:
        """A required ``bool`` or optional-enum parameter keeps its flag pair."""
        agl_file = tmp_path / "prog.agl"
        agl_file.write_text(
            "program def main(tag: Option[text], dry: bool, name: text) -> unit = print name\n"
        )

        result = self._complete(["exec", str(agl_file)], "--")

        assert {"--tag", "--no-tag", "--dry", "--no-dry"} <= set(result)
        assert "--name" not in result

    def test_command_flag_source_offers_program_value_argument_flags(self) -> None:
        """``agm exec -c 'program def ...' --<TAB>`` discovers value-argument flags too."""
        result = self._complete(
            ["exec", "-c", "program def main(@arg-named count: int) -> unit = print count"],
            "--",
        )
        assert "--count" in result

    def test_file_program_offers_qualified_module_parameter_flags(self, tmp_path: Path) -> None:
        modules = tmp_path / "modules"
        logging = modules / "A" / "logging.agl"
        logging.parent.mkdir(parents=True)
        logging.write_text(
            "@param let verbose: bool = false\n"
            "@param @opt-hidden let secret: bool = false\n"
            "@param let unreferenced: bool = false\n",
            encoding="utf-8",
        )
        source = tmp_path / "prog.agl"
        source.write_text(
            "import A/logging\n"
            "program def main() -> unit =\n"
            "  let _ = A/logging::verbose\n"
            "  let _ = A/logging::secret\n",
            encoding="utf-8",
        )

        result = self._complete(["exec", "-I", str(modules), str(source)], "--")

        assert "--verbose" in result
        assert "--A.logging.verbose" in result
        assert "--no-A.logging.verbose" in result
        assert "--secret" not in result
        assert "--unreferenced" not in result
        assert "--A.logging.unreferenced" not in result

    def test_file_program_offers_reached_function_parameter_flags(self, tmp_path: Path) -> None:
        modules = tmp_path / "modules"
        logging = modules / "A" / "logging.agl"
        logging.parent.mkdir(parents=True)
        logging.write_text(
            "def level(@param severity: int = 1) -> int = severity\n"
            "def spare(@param unreached: int = 1) -> int = unreached\n",
            encoding="utf-8",
        )
        source = tmp_path / "prog.agl"
        source.write_text(
            "import A/logging\nprogram def main() -> unit = print A/logging::level()\n",
            encoding="utf-8",
        )

        result = self._complete(["exec", "-I", str(modules), str(source)], "--")

        assert {"--severity", "--A.logging.level.severity", "--logging.level.severity"} <= set(
            result
        )
        assert "--unreached" not in result

    def test_nonexistent_file_degrades_to_base_completion(self) -> None:
        """Unreadable file degrades to standard exec option completion (no crash)."""
        result = self._complete(["exec", "/nonexistent/prog.agl"], "--")
        # Built-in options should still appear.
        assert "--agent" in result
        # No param options (nothing to discover).
        assert "--count" not in result

    def test_no_file_no_command_returns_base_completion(self) -> None:
        """Without FILE or -c, only built-in exec options are offered."""
        result = self._complete(["exec"], "--")
        assert "--agent" in result


class TestProgramArgumentCompletionItems:
    """The program-argument flags ``agm exec FILE`` completes."""

    @pytest.fixture(autouse=True)
    def _in_tmp(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)

    def _values(self, source: str, requested: str | None, incomplete: str) -> list[str]:
        """Return the completions offered after ``agm exec [-p REQUESTED] prog.agl``."""
        from agnette.agm.cli import app

        Path("prog.agl").write_text(source, encoding="utf-8")
        selection = [] if requested is None else ["-p", requested]
        shell_complete = ZshComplete(typer.main.get_command(app), {}, "agm", "_AGM_COMPLETE")
        base = {
            item.value
            for args in (["exec"], ["exec", "-c", "()"])
            for item in shell_complete.get_completions(args, incomplete)
        }
        return [
            item.value
            for item in shell_complete.get_completions(["exec", *selection, "prog.agl"], incomplete)
            if item.value not in base
        ]

    def test_text_and_bool_value_parameters_offer_their_flags(self) -> None:
        values = self._values(
            "program def main(@arg-named name: text, verbose: bool = false) -> unit = print name\n",
            None,
            "--",
        )

        assert sorted(values) == ["--name", "--no-verbose", "--verbose"]

    def test_incomplete_prefix_filters_results(self) -> None:
        values = self._values(
            "program def main(@arg-named apple: text, @arg-named banana: text) -> unit = ()\n",
            None,
            "--a",
        )

        assert values == ["--apple"]

    def test_no_selected_program_returns_empty(self) -> None:
        assert (
            self._values(
                "program def one() -> unit = ()\nprogram def two() -> unit = ()\n", None, "--"
            )
            == []
        )

    def test_requested_name_selects_among_several_programs(self) -> None:
        values = self._values(
            "program def one(@arg-named alpha: text) -> unit = ()\n"
            "program def two(@arg-named beta: text) -> unit = ()\n",
            "two",
            "--",
        )

        assert values == ["--beta"]

    def test_short_spellings_are_offered(self) -> None:
        values = self._values(
            'program def main(@opt-short("t") tag: text = "a") -> unit = print tag\n',
            None,
            "-",
        )

        assert sorted(values) == ["--tag", "-t"]

    def test_a_hidden_parameter_is_never_offered(self) -> None:
        values = self._values(
            "program def main(\n"
            '    tag: text = "a",\n'
            '    @opt-hidden @opt-short("s") secret: text = "",\n'
            ") -> unit = print tag\n",
            None,
            "-",
        )

        assert values == ["--tag"]

    def test_reservation_collision_degrades_to_empty(self) -> None:
        assert (
            self._values("program def main(@arg-named help: text) -> unit = ()\n", None, "--") == []
        )


class TestExecCommandShellCompleteEdgeCases:
    """Coverage for edge branches in ``ExecCommand.shell_complete``."""

    def _get_cli(self) -> click.BaseCommand:
        from agnette.agm.cli import app

        return typer.main.get_command(app)

    def _get_exec_cmd(self) -> completion.ExecCommand:
        from agnette.agm.cli import app

        cli = typer.main.get_command(app)
        # cli is a TyperGroup (click.Group); .commands is dict[str, click.Command]
        cmd = cast(click.Group, cli).commands["exec"]
        assert isinstance(cmd, completion.ExecCommand)
        return cmd

    def _complete(self, args: list[str], incomplete: str) -> list[str]:
        sc = ZshComplete(self._get_cli(), {}, "agm", "_AGM_COMPLETE")
        return [c.value for c in sc.get_completions(args, incomplete)]

    def test_non_option_incomplete_returns_base_only(self, tmp_path: Path) -> None:
        """When incomplete does not start with '-', shell_complete returns base result only."""
        from typer._click.shell_completion import _resolve_context

        agl_file = tmp_path / "prog.agl"
        agl_file.write_text("program def main(@arg-named msg: text) -> unit = ()\n")

        cli = self._get_cli()
        exec_cmd = self._get_exec_cmd()
        ctx = _resolve_context(cli, {}, "agm", ["exec", str(agl_file)])
        # Call shell_complete directly with a non-option incomplete
        result = exec_cmd.shell_complete(ctx, "foo")
        # "--msg" must not appear since we short-circuit on non-option prefix
        assert not any(item.value == "--msg" for item in result)

    @pytest.mark.parametrize("module_paths", [None, [1]])
    def test_non_string_module_paths_are_ignored(
        self, tmp_path: Path, module_paths: object
    ) -> None:
        from typer._click.shell_completion import _resolve_context

        agl_file = tmp_path / "prog.agl"
        agl_file.write_text("program def main(@arg-named msg: text) -> unit = ()\n")
        cli = self._get_cli()
        ctx = _resolve_context(cli, {}, "agm", ["exec", str(agl_file)])
        ctx.params["module_paths"] = module_paths

        result = self._get_exec_cmd().shell_complete(ctx, "--")

        assert any(item.value == "--msg" for item in result)

    @pytest.mark.usefixtures("self_validation_disabled")
    def test_exception_in_program_argument_discovery_degrades_to_base(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An exception inside the extra-items block returns base completion (no crash)."""
        agl_file = tmp_path / "prog.agl"
        agl_file.write_text("program def main(msg: text) -> unit = ()\n")

        # Patch _program_argument_completion_items to raise
        monkeypatch.setattr(
            completion,
            "_program_argument_completion_items",
            lambda programs, requested, incomplete: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        result = self._complete(["exec", str(agl_file)], "--")
        # Built-in options still returned via base completion.
        assert "--agent" in result
        # No program-argument items.
        assert "--msg" not in result


def test_pkg_install_completion_includes_directories_and_archives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "package").mkdir()
    (work / "package.agmpkg").write_bytes(b"archive")
    (work / "notes.txt").write_text("not a package", encoding="utf-8")
    monkeypatch.chdir(work)

    from agnette.agm.cli import app

    cli = typer.main.get_command(app)
    shell_complete = ZshComplete(cli, {}, "agm", "_AGM_COMPLETE")
    candidates = [
        item.value for item in shell_complete.get_completions(["pkg", "install"], "package")
    ]

    assert candidates == ["package.agmpkg", "package/"]


_CANDIDATES_PROGRAM = """\
enum Mode
  | Fast
  | @name("very-slow") Slow
  | Tuned(level: int)

record Branch
  name: text

instance Complete[Branch]
  def completions(prefix) = ["main"]

program def main(
  @arg-pos flag: bool,
  @arg-pos maybe: Optional[Mode],
  @opt-short("m") @arg-named mode: Option[Mode] = None,
  @arg-named label: text = "",
  @arg-named force: Option[bool] = None,
  @arg-named nested: Option[Option[bool]] = None,
  @arg-named branch: Option[Branch] = None,
  @arg-named count: int = 1,
) -> unit = ()
"""


_PARSED_ONLY_PROGRAM = """\
enum Step
  | Skip
  | Run(action: () -> unit)

record Matcher
  accepts: (text) -> bool

instance Parse[Step]
  def parse(source, origin) = Step::Skip

instance Parse[Matcher]
  def parse(source, origin) = Matcher(fn(value) => value == source)

program def main(
  @arg-named step: Step = Step::Skip,
  @arg-named steps: Option[Step] = None,
  @arg-named matcher: Option[Matcher] = None,
) -> unit = ()
"""


def _safe_completion_values(args: list[str], incomplete: str) -> list[str]:
    from agnette.agm.cli import app
    from agnette.agm.shell_completion import SafeZshComplete, _word_completions

    shell = SafeZshComplete(typer.main.get_command(app), {}, "agm", "_AGM_COMPLETE")
    items, _, _ = _word_completions(shell, args, incomplete)
    return [cast(str, item.value) for item in items]


class TestDerivedValueCompletion:
    """A value completes the candidates its type derives, in every slot taking one."""

    @pytest.fixture
    def program(self, tmp_path: Path) -> str:
        source = tmp_path / "prog.agl"
        source.write_text(_CANDIDATES_PROGRAM, encoding="utf-8")
        return str(source)

    @pytest.mark.parametrize("flag", ["--mode", "-m"])
    def test_an_option_value(self, program: str, flag: str) -> None:
        assert _completion_values(["exec", program, flag], "") == ["Fast", "very-slow"]
        assert _completion_values(["exec", program, flag], "v") == ["very-slow"]

    def test_an_attached_option_value(self, program: str) -> None:
        assert _completion_values(["exec", program], "--mode=F") == ["Fast"]

    def test_file_separator_does_not_end_program_options(self, program: str) -> None:
        assert _safe_completion_values(["exec", "--", program, "--mode"], "F") == ["Fast"]
        assert _safe_completion_values(["exec", "--", program], "--mode=F") == ["--mode=Fast"]
        assert _safe_completion_values(["exec", "--", program, "--label", "--", "--mode"], "F") == [
            "Fast"
        ]

    def test_option_looking_value_is_not_pending(self, program: str) -> None:
        assert _safe_completion_values(["exec", program, "--label", "--mode"], "") == [
            "true",
            "false",
        ]
        assert _safe_completion_values(["exec", program, "--"], "--mode=F") == []

    def test_an_optional_boolean(self, program: str) -> None:
        assert _completion_values(["exec", program, "--force"], "") == ["true", "false"]

    @pytest.mark.parametrize("flag", ["--nested", "--count"])
    def test_a_value_with_no_derived_candidates(self, program: str, flag: str) -> None:
        assert _completion_values(["exec", program, flag], "") == []

    def test_positional_slots(self, program: str) -> None:
        assert _completion_values(["exec", program], "") == ["true", "false"]
        assert _completion_values(["exec", program, "true"], "") == [
            "Fast",
            "very-slow",
            "default",
        ]
        assert _completion_values(["exec", program, "true"], "d") == ["default"]

    @pytest.mark.parametrize(
        ("flag", "expected"), [("--step", ["Skip"]), ("--matcher", []), ("--steps", ["Skip"])]
    )
    def test_a_type_read_only_by_its_parse(
        self, tmp_path: Path, flag: str, expected: list[str]
    ) -> None:
        source = tmp_path / "parsed.agl"
        source.write_text(_PARSED_ONLY_PROGRAM, encoding="utf-8")

        assert _completion_values(["exec", str(source), flag], "") == expected

    @pytest.mark.parametrize("command", [["repl"], ["exec"]])
    @pytest.mark.parametrize(
        ("flag", "expected"),
        [
            ("--agent", ["AgentClaude", "AgentCodex", "AgentPi"]),
            ("--sandbox", ["none", "native", "auto", "Sandbox"]),
            ("--timeout", []),
        ],
    )
    def test_an_engine_setting(self, command: list[str], flag: str, expected: list[str]) -> None:
        assert _completion_values([*command, flag], "") == expected

    @pytest.mark.parametrize(
        ("flag", "type_name"), [("--agent", "Agent"), ("--sandbox", "AgentSandbox")]
    )
    def test_an_engine_setting_spells_values_as_the_library_does(
        self, tmp_path: Path, flag: str, type_name: str
    ) -> None:
        program = tmp_path / "library.agl"
        program.write_text(
            f"import std/agent\nprogram def main(value: std/agent::{type_name}) -> unit = ()\n",
            encoding="utf-8",
        )

        declared = _completion_values(["exec", str(program), "--value"], "")

        assert declared
        assert _completion_values(["exec", flag], "") == declared

    @pytest.mark.parametrize("command", [["exec"], ["repl"]])
    def test_engine_sandbox_uses_selected_library_names(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
    ) -> None:
        library = tmp_path / "stdlib"
        shutil.copytree(Path(os.environ["AGM_STDLIB"]), library)
        agent = library / "src" / "agent.agl"
        agent.write_text(
            agent.read_text(encoding="utf-8").replace('@name("native", "auto")', '@name("local")'),
            encoding="utf-8",
        )
        monkeypatch.setenv("AGM_STDLIB", str(library))
        assert _completion_values([*command, "--sandbox"], "") == ["none", "local", "Sandbox"]
        assert _completion_values([*command, "--sandbox"], "n") == ["none"]
        assert _completion_values([*command, "--sandbox"], "l") == ["local"]
        if command == ["exec"]:
            program = tmp_path / "program.agl"
            program.write_text("program def main() -> unit = ()\n", encoding="utf-8")
            assert _completion_values([*command, str(program), "--sandbox"], "l") == ["local"]

    def test_engine_sandbox_uses_entry_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        library = tmp_path / "checkout"
        shutil.copytree(Path(os.environ["AGM_STDLIB"]), library)
        agent = library / "src" / "agent.agl"
        agent.write_text(
            agent.read_text(encoding="utf-8").replace('@name("native", "auto")', '@name("local")'),
            encoding="utf-8",
        )
        program = library / "src" / "example.agl"
        program.write_text("program def main() -> unit = ()\n", encoding="utf-8")
        monkeypatch.delenv("AGM_STDLIB")
        monkeypatch.chdir(tmp_path)

        assert _completion_values(["exec", str(program), "--sandbox"], "") == [
            "none",
            "local",
            "Sandbox",
        ]

    def test_an_engine_setting_beside_a_program(self, program: str) -> None:
        assert _completion_values(["exec", program, "--sandbox"], "n") == ["none", "native"]
