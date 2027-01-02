"""Tests for the ``agm test`` command.

Running tests forks, so a run that reaches them goes through the isolated runner;
listing, compilation failures and command-line errors run in this process.
"""

from __future__ import annotations

import contextlib
import io
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from click.testing import CliRunner

import agnette.agm.cli as cli
import agnette.agm.cli_support.args as cli_args
import agnette.agm.commands.test as test_command
from agnette.agl.parser import parser
from agnette.agl.syntax.spans import SourceId
from tests._agl_helpers import write_sandbox_home
from tests._agl_testing_helpers import fake_claude
from tests._cli_command import agm_command
from tests._package_helpers import write_file, write_installed_package
from tests._timeouts import DEADLOCK_TIMEOUT
from tests.agl.isolated_runner import run_callable

_PASSING = """\
import std/test::*

@test
def adds() -> unit = assert-eq(1 + 1, 2)
"""
_FAILING = """\
import std/test::*

@test
def breaks() -> unit = assert(false)
"""
_TABBED = "@test\ndef tabbed() -> unit =\n\t()\n"
_PRINTS = """\
@test
def speaks() -> unit = print "said by the test"
"""
_CASES = """\
import std/test::*

scope sums
  @test
  @cases([1, 2])
  def positive(n: int) -> unit = assert(n > 0)
end sums

@test
def other() -> unit = ()
"""


@dataclass(frozen=True)
class Ran:
    code: int
    out: str
    err: str


def _main(argv: list[str]) -> Ran:
    """Run ``agm`` on *argv* as its entry point does, capturing what it prints."""
    out, err = io.StringIO(), io.StringIO()
    arguments = sys.argv
    sys.argv = ["agm", *argv]
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main()
            except SystemExit as exit:
                code = exit.code
            else:
                raise AssertionError("agm returned without exiting")
    finally:
        sys.argv = arguments
    assert isinstance(code, int)
    return Ran(code, out.getvalue(), err.getvalue())


def _scenario(workdir: Path, argv: list[str], cwd: str) -> list[object]:
    os.chdir(cwd)
    ran = _main(["test", *argv])
    return [ran.code, ran.out, ran.err]


def _forking(tmp_path: Path, *argv: str) -> Ran:
    """``agm test *argv*`` from the current directory, in a process that may fork."""
    workdir = tmp_path / "isolated"
    workdir.mkdir(exist_ok=True)
    result = run_callable(
        _scenario,
        workdir,
        {"argv": list(argv), "cwd": os.getcwd()},
        timeout=DEADLOCK_TIMEOUT,
    )
    code, out, err = result.value
    return Ran(code, out, err)


def _package(root: Path, name: str, tables: str = "", **tests: str) -> Path:
    """A package *name* at *root* with *tables* in its manifest and the test modules *tests*."""
    write_file(root / "package.toml", f'[package]\nname = "{name}"\nversion = "1.0.0"\n{tables}')
    (root / "src").mkdir(exist_ok=True)
    for module, source in tests.items():
        write_file(root / "tests" / f"{module}.agl", source)
    return root


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    return path


@pytest.fixture()
def demo(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The package ``demo``, entered as the working directory."""
    root = _package(tmp_path / "demo", "demo")
    monkeypatch.chdir(root)
    return root


def _verdicts(ran: Ran) -> list[str]:
    """The report's line of each test, without its duration."""
    return [
        line.rsplit(" (", 1)[0]
        for line in ran.out.splitlines()
        if line.startswith(("PASS ", "FAIL ", "NOT RUN "))
    ]


class TestTargets:
    def test_no_target_runs_the_tests_of_the_containing_package(
        self, tmp_path: Path, demo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_file(demo / "tests" / "a.agl", _PASSING)
        (demo / "src" / "deep").mkdir()
        monkeypatch.chdir(demo / "src" / "deep")

        ran = _forking(tmp_path)

        assert ran.code == 0, ran
        assert [line.startswith("PASS ") for line in _verdicts(ran)] == [True]

    @pytest.mark.usefixtures("home")
    def test_no_target_outside_a_package_is_a_command_line_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)

        ran = _main(["test"])

        assert (ran.code, ran.out) == (2, "")
        assert ran.err

    def test_a_broken_package_manifest_fails_the_run(self, demo: Path) -> None:
        write_file(demo / "package.toml", "name = ")

        ran = _main(["test"])

        assert ran.code == 1
        assert ran.err.startswith("error:")

    def test_targets_select_a_scope_and_a_case(self, demo: Path) -> None:
        write_file(demo / "tests" / "a.agl", _CASES)

        listed = _main(["test", "--list", "tests/a.agl::sums", "tests/a.agl::other"])
        case = _main(["test", "--list", "tests/a.agl::sums::positive[2]"])

        assert listed.code == case.code == 0
        assert listed.out.splitlines() == [
            "'tests/a.agl::sums::positive[1]'",
            "'tests/a.agl::sums::positive[2]'",
            "tests/a.agl::other",
        ]
        assert case.out.splitlines() == ["'tests/a.agl::sums::positive[2]'"]

    def test_selects_listed_labels_with_a_stateful_companion(
        self, tmp_path: Path, demo: Path
    ) -> None:
        write_file(
            demo / "tests" / "a.agl",
            """\
import std/test::*

extern def count() -> text

record Item
  value: int

instance Show[Item]
  def show(self) = count()

@test
@cases([Item(0)])
def earlier(item: Item) -> unit = ()

@test
@cases([Item(1), Item(2)])
def later(item: Item) -> unit = assert(item.value == 2)
""",
        )
        write_file(
            demo / "tests" / "a.py",
            "calls = 0\n\ndef count():\n    global calls\n    calls += 1\n    return str(calls)\n",
        )

        listed = _forking(tmp_path, "--list", "tests/a.agl")
        assert listed.code == 0, listed
        _, _, last = listed.out.splitlines()

        ran = _forking(tmp_path, *shlex.split(last))
        assert ran.code == 0, ran
        assert _verdicts(ran) == [f"PASS {last}"]

    def test_a_target_naming_no_tests_is_a_command_line_error(
        self, demo: Path, subtests: pytest.Subtests
    ) -> None:
        write_file(demo / "tests" / "a.agl", _PASSING)
        write_file(demo / "src" / "main.agl", "def f() -> int = 1\n")
        for target in (
            "nowhere",
            "tests/a.agl::",
            "src/main.agl",
        ):
            with subtests.test(target=target):
                ran = _main(["test", target])

                assert (ran.code, ran.out) == (2, "")

    def test_a_missing_target_is_told_from_one_of_the_wrong_kind(self, demo: Path) -> None:
        write_file(demo / "notes.txt", "notes\n")

        assert "does not exist" in _main(["test", "nowhere"]).err
        assert "does not exist" not in _main(["test", "notes.txt"]).err

    def test_a_target_matching_nothing_fails_the_run(self, demo: Path) -> None:
        write_file(demo / "tests" / "a.agl", _PASSING)

        ran = _main(["test", "--list", "tests/a.agl", "tests/a.agl::absent"])

        assert ran.code == 1
        assert ran.out.splitlines() == ["tests/a.agl::adds"]
        assert "tests/a.agl::absent" in ran.err

    @pytest.mark.parametrize("listing", [True, False])
    def test_selecting_nothing_fails_the_run(
        self, tmp_path: Path, demo: Path, listing: bool
    ) -> None:
        ran = _main(["test", "--list"]) if listing else _forking(tmp_path)

        assert ran.code == 1


class TestRunning:
    def test_a_failing_test_or_file_fails_the_run(self, tmp_path: Path, demo: Path) -> None:
        write_file(demo / "tests" / "a.agl", _PASSING)
        write_file(demo / "tests" / "b.agl", _FAILING)
        write_file(demo / "tests" / "c.agl", "@test\ndef wrong() -> unit = 1\n")

        ran = _forking(tmp_path)

        assert ran.code == 1
        assert sorted(_verdicts(ran)) == [
            "FAIL tests/b.agl::breaks",
            "FAIL tests/c.agl: did not compile",
            "PASS tests/a.agl::adds",
        ]

    def test_listing_a_file_that_does_not_compile_fails(self, demo: Path) -> None:
        write_file(demo / "tests" / "a.agl", _PASSING)
        write_file(demo / "tests" / "c.agl", "@test\ndef wrong() -> unit = 1\n")

        ran = _main(["test", "--list"])

        assert ran.code == 1
        assert "tests/a.agl::adds" in ran.out.splitlines()

    @pytest.mark.parametrize("source", [_PASSING, _TABBED, "def (\n"])
    def test_a_selected_file_is_parsed_once(
        self, demo: Path, monkeypatch: pytest.MonkeyPatch, source: str
    ) -> None:
        file = write_file(demo / "tests" / "a.agl", source)
        parse = parser.parse_program_seeded
        parsed: list[str] = []

        def counting(text: str, *, start_id: int, source: SourceId) -> object:
            parsed.append(source.label)
            return parse(text, start_id=start_id, source=source)

        monkeypatch.setattr(parser, "parse_program_seeded", counting)

        _main(["test", "--list", "tests", "tests/a.agl"])

        assert parsed.count(str(file.resolve())) == 1

    @pytest.mark.parametrize("shown", [False, True])
    def test_show_output_shows_what_passing_tests_print(
        self, tmp_path: Path, demo: Path, shown: bool
    ) -> None:
        write_file(demo / "tests" / "a.agl", _PRINTS)

        ran = _forking(tmp_path, *(["--show-output"] if shown else []))

        assert ran.code == 0, ran
        assert ("said by the test" in ran.out) is shown

    def test_quiet_names_only_the_tests_that_fail(self, tmp_path: Path, demo: Path) -> None:
        write_file(demo / "tests" / "a.agl", _PASSING)
        write_file(demo / "tests" / "b.agl", _FAILING)

        ran = _forking(tmp_path, "--quiet")

        assert ran.code == 1
        assert ran.out.splitlines()[0] == ".F"
        assert _verdicts(ran) == ["FAIL tests/b.agl::breaks"]

    def test_fail_fast_starts_nothing_after_a_failure(self, tmp_path: Path, demo: Path) -> None:
        write_file(demo / "tests" / "a.agl", _FAILING)
        write_file(demo / "tests" / "b.agl", _PASSING)

        ran = _forking(tmp_path, "--fail-fast", "--jobs", "1")

        assert ran.code == 1
        assert _verdicts(ran) == ["FAIL tests/a.agl::breaks", "NOT RUN tests/b.agl::adds"]

    def test_jobs_sets_how_many_tests_run_at_once(self, tmp_path: Path, demo: Path) -> None:
        here, there = tmp_path / "here", tmp_path / "there"
        os.mkfifo(here)
        os.mkfifo(there)
        # Each test needs the other to be running.
        write_file(
            demo / "tests" / "a.agl",
            f'@test\ndef first() -> unit =\n  let _ = exec "echo > {here}; cat {there}"\n',
        )
        write_file(
            demo / "tests" / "b.agl",
            f'@test\ndef second() -> unit =\n  let _ = exec "cat {here}; echo > {there}"\n',
        )

        ran = _forking(tmp_path, "--jobs", "2")

        assert ran.code == 0, ran

    def test_one_job_runs_the_tests_one_after_another(self, tmp_path: Path, demo: Path) -> None:
        log = tmp_path / "log"
        # Tests that overlapped would mix their entries.
        names, entries = "abcd", 4
        for name in names:
            write_file(
                demo / "tests" / f"{name}.agl",
                "@test\ndef logs() -> unit =\n"
                + f'  let _ = exec "echo {name} >> {log}"\n' * entries,
            )

        ran = _forking(tmp_path, "--jobs", "1")

        assert ran.code == 0, ran
        assert log.read_text().split() == [name for name in names for _ in range(entries)]

    def test_an_invalid_option_is_a_command_line_error(
        self, demo: Path, subtests: pytest.Subtests
    ) -> None:
        write_file(demo / "tests" / "a.agl", _PASSING)
        for option in (
            ["--jobs", "0"],
            ["--jobs", "many"],
            ["--timeout", "0"],
            ["--timeout", "-1"],
            ["--timeout", "nan"],
            ["--timeout", "inf"],
            ["--timeout", "10x"],
            ["--timeout", "0m"],
            ["--timeout", "9999999999h"],
            ["--warning", "nonsense"],
            ["--unknown"],
        ):
            with subtests.test(option=option):
                ran = _main(["test", *option])

                assert (ran.code, ran.out) == (2, "")


class TestModules:
    def test_a_loose_file_imports_from_an_added_root(
        self, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        write_file(tmp_path / "libs" / "lib.agl", "def one() -> int = 1\n")
        write_file(
            tmp_path / "loose" / "t.agl",
            "import lib::*\nimport std/test::*\n@test\ndef uses() -> unit = assert-eq(one(), 1)\n",
        )

        found = _forking(tmp_path, "-I", "libs", "loose")
        missing = _main(["test", "loose"])

        assert found.code == 0, found
        assert missing.code == 1
        assert _verdicts(missing) == ["FAIL loose/t.agl: did not compile"]

    def test_an_invalid_added_root_fails_its_files(self, demo: Path) -> None:
        write_file(demo / "tests" / "a.agl", _PASSING)

        ran = _main(["test", "--list", "-I", "absent"])

        assert ran.code == 1
        assert "absent" in ran.out
        assert ran.err == ""

    def test_no_stdlib_leaves_out_the_prelude(self, demo: Path) -> None:
        write_file(demo / "tests" / "a.agl", _PRINTS)

        assert _main(["test", "--list"]).code == 0
        assert _main(["test", "--list", "--no-stdlib"]).code == 1

    def test_a_denied_warning_fails_the_file(self, demo: Path) -> None:
        write_file(demo / "tests" / "a.agl", _TABBED)

        warned = _main(["test", "--list"])
        denied = _main(["test", "--list", "--warning", "tab-indentation=deny"])

        assert warned.code == 0
        assert warned.err
        assert denied.code == 1

    @pytest.mark.parametrize("level", ["deny", "no-such-level"])
    def test_the_warnings_config_does_not_reach_a_run(
        self, home: Path, demo: Path, level: str
    ) -> None:
        write_file(home / ".agm" / "config.toml", f'[warnings]\ntab-indentation = "{level}"\n')
        write_file(demo / "tests" / "a.agl", _TABBED)

        ran = _main(["test", "--list"])

        assert ran.code == 0, ran
        assert "warning: " in ran.err

    def test_each_warning_and_error_is_reported_once(self, home: Path, demo: Path) -> None:
        write_file(home / ".agm" / "config.toml", '[modules]\nroots = ["nonexistent-root"]\n')
        write_file(demo / "src" / "tabbed.agl", "def f() -> unit =\n\t()\n")
        write_file(demo / "src" / "broken.agl", "def g() -> int = missing-name\n")
        for name in ("a", "b"):
            write_file(demo / "tests" / f"{name}.agl", f"import demo/tabbed\n{_PASSING}")
            write_file(demo / "tests" / f"broken-{name}.agl", f"import demo/broken\n{_PASSING}")

        ran = _main(["test", "--list"])

        assert ran.code == 1
        assert ran.out.count("missing-name") == 1
        assert ran.err.count("'nonexistent-root'") == 1
        assert ran.err.count("tab-indentation") == 1
        assert _verdicts(ran) == [
            "FAIL tests/broken-a.agl: did not compile",
            "FAIL tests/broken-b.agl: did not compile",
        ]
        # The second file points to where its errors are.
        assert "tests/broken-a.agl" in ran.out.split("broken-b.agl: did not compile")[1]


def test_a_sandboxed_exec_is_confined_by_the_settings_files_and_ignores_run_config(
    tmp_path: Path, home: Path, demo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_sandbox_home(home, run_toml="[run]\nmemory = 5\n")
    srt = write_file(
        tmp_path / "bin" / "srt", '#!/bin/sh\nshift 3\nprintf "sandboxed "\nexec "$@"\n'
    )
    srt.chmod(0o755)
    monkeypatch.setenv("PATH", f"{srt.parent}{os.pathsep}{os.environ['PATH']}")
    write_file(
        demo / "tests" / "a.agl",
        "import std/test::*\n"
        "@test\n"
        "def confined() -> unit =\n"
        '  let out: text = exec("echo hi", sandbox = Some(Sandbox(memory = None, swap = None)))\n'
        '  assert-eq(out, "sandboxed hi")\n',
    )

    ran = _forking(tmp_path)

    assert ran.code == 0, ran


def test_allowed_agents_are_the_configured_ones(
    tmp_path: Path, home: Path, demo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_claude(tmp_path, monkeypatch)
    write_file(
        home / ".agm" / "config.toml",
        '[agent.claude]\nsandbox = "Disabled"\nmodel = "configured"\n',
    )
    write_file(
        demo / "tests" / "a.agl",
        "import std/test::*\n"
        "@test\n"
        "def asks() -> unit =\n"
        "  allow-real-agents()\n"
        '  assert-eq(AgentClaude().ask::[text]("hello"), "cli reply\\n")\n',
    )

    ran = _forking(tmp_path)

    assert ran.code == 0, ran
    assert "--model configured" in calls.read_text()


_USES_LIB = (
    "import lib/main::*\nimport std/test::*\n@test\ndef uses() -> unit = assert-eq(one(), 1)\n"
)
_ONE = "def one() -> int = 1\n"


class TestRequirements:
    """A test module's requirements are checked against what is mounted for it."""

    def _repair_of(self, demo: Path) -> str:
        return f"agm pkg install --editable {demo}"

    def test_an_uninstalled_test_dependency_names_the_install_command(self, demo: Path) -> None:
        _package(
            demo,
            "demo",
            '[test.dependencies]\nlib = { version = "1", url = "https://example.invalid/l", '
            f'hash = "sha256={"0" * 64}" }}\n',
            a=_USES_LIB,
        )

        ran = _main(["test", "--list"])

        assert ran.code == 1
        assert _verdicts(ran) == ["FAIL tests/a.agl: did not compile"], ran.err
        assert self._repair_of(demo) in ran.out

    def test_an_inactive_newer_version_does_not_meet_the_floor(
        self, home: Path, demo: Path
    ) -> None:
        write_installed_package(home, "lib", source=_ONE, version="2.0.0")
        write_installed_package(home, "lib", source=_ONE, version="1.0.0")
        _package(demo, "demo", '[test.dependencies]\nlib = "2"\n', a=_USES_LIB)

        ran = _main(["test", "--list"])

        assert ran.code == 1
        assert self._repair_of(demo) in ran.out

    def test_an_active_test_dependency_is_used(
        self, tmp_path: Path, home: Path, demo: Path
    ) -> None:
        write_installed_package(home, "lib", source=_ONE)
        _package(demo, "demo", '[test.dependencies]\nlib = "1"\n', a=_USES_LIB)

        ran = _forking(tmp_path)

        assert ran.code == 0, ran

    def test_a_test_dependency_may_depend_back_on_the_tested_package(
        self, tmp_path: Path, demo: Path
    ) -> None:
        _package(
            tmp_path / "lib", "lib", '[dependencies]\ndemo = { version = "1", path = "../demo" }\n'
        )
        write_file(
            tmp_path / "lib" / "src" / "main.agl",
            "import demo/main::*\ndef one() -> int = base()\n",
        )
        write_file(demo / "src" / "main.agl", "def base() -> int = 1\n")
        _package(
            demo,
            "demo",
            '[test.dependencies]\nlib = { version = "1", path = "../lib" }\n',
            a=_USES_LIB,
        )

        ran = _forking(tmp_path)

        assert ran.code == 0, ran

    def test_a_pinned_version_below_the_floor_points_to_the_pin(
        self, home: Path, demo: Path
    ) -> None:
        write_installed_package(home, "lib", source=_ONE, version="1.0.0")
        write_installed_package(home, "lib", source=_ONE, version="2.0.0")
        write_file(home / ".agm" / "config.toml", '[packages]\nlib = "1.0.0"\n')
        _package(demo, "demo", '[test.dependencies]\nlib = "2"\n', a=_USES_LIB)

        ran = _main(["test", "--list"])

        assert ran.code == 1
        assert self._repair_of(demo) in ran.out
        assert "[packages]" in ran.out

    def test_a_version_from_the_project_store_is_replaced_there(
        self, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = tmp_path / "project"
        write_installed_package(tmp_path / "staging", "lib", source=_ONE, version="1.0.0")
        project.mkdir()
        (tmp_path / "staging" / ".agm" / "packages").rename(project / "packages")
        _package(project / "repo", "demo", '[test.dependencies]\nlib = "2"\n', a=_USES_LIB)
        subprocess.run(["git", "init", "-q", str(project / "repo")], check=True)
        (project / "worktrees").mkdir()
        monkeypatch.chdir(project / "repo")

        ran = _main(["test", "--list"])

        assert ran.code == 1
        assert f"agm pkg install --editable --project {project / 'repo'}" in ran.out

    @pytest.mark.parametrize(
        "tables",
        [
            '[dependencies]\nlib = "2"\n',
            '[dependencies]\nold = { version = "2", path = "../old" }\n',
            "[unknown\n",
        ],
    )
    def test_the_report_says_why_the_packages_cannot_be_mounted(
        self, tmp_path: Path, home: Path, demo: Path, tables: str
    ) -> None:
        write_installed_package(home, "lib", source=_ONE, version="1.0.0")
        _package(tmp_path / "old", "old")
        _package(demo, "demo", tables, a=_PASSING, b=_PASSING)

        ran = _main(["test", "--list", "tests"])

        assert ran.code == 1
        assert ran.err == ""
        assert ran.out.count("error: ") == 1

    def test_the_repair_of_a_path_with_a_space_is_quoted(
        self, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = _package(
            tmp_path / "my demo", "demo", '[python]\ndependencies = ["no-such-dist"]\n', a=_PASSING
        )
        monkeypatch.chdir(root)

        ran = _main(["test", "--list"])

        assert ran.code == 1
        assert f"'{root}'" in ran.out

    def test_std_floors_of_test_dependencies_are_checked(self, demo: Path) -> None:
        _package(demo, "demo", '[test.dependencies]\nstd = "99"\n', a=_PASSING)

        ran = _main(["test", "--list"])

        assert ran.code == 1
        assert self._repair_of(demo) not in ran.out

    @pytest.mark.parametrize("table", ["python", "test.python"])
    def test_unmet_python_requirements_fail_the_file(self, demo: Path, table: str) -> None:
        _package(demo, "demo", f'[{table}]\ndependencies = ["no-such-distribution"]\n', a=_PASSING)

        ran = _main(["test", "--list"])

        assert ran.code == 1
        assert "no-such-distribution" in ran.out
        assert f"{demo}`" in ran.out

    def test_met_python_requirements_let_the_file_compile(self, demo: Path) -> None:
        _package(demo, "demo", '[python]\ndependencies = ["pytest"]\n', a=_PASSING)

        ran = _main(["test", "--list"])

        assert ran.code == 0, ran

    def test_modules_outside_the_test_tree_need_no_test_requirements(self, demo: Path) -> None:
        _package(
            demo,
            "demo",
            '[test.dependencies]\nlib = "1"\n[test.python]\ndependencies = ["no-such-dist"]\n',
        )
        write_file(demo / "extra" / "a.agl", _PASSING)

        assert _main(["test", "--list", "extra"]).code == 0

        write_file(demo / "tests" / "a.agl", _PASSING)

        assert _main(["test", "--list", "tests"]).code == 1


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], cli_args.TestArgs()),
        (
            [
                *("x.agl", "y", "-I", "a", "--module-path", "b", "--no-stdlib", "--jobs", "3"),
                *("--timeout", "1.5m", "--fail-fast", "--show-output", "--quiet"),
                "--list",
            ],
            cli_args.TestArgs(
                targets=["x.agl", "y"],
                module_paths=["a", "b"],
                no_stdlib=True,
                jobs=3,
                timeout=90.0,
                fail_fast=True,
                show_output=True,
                quiet=True,
                list_only=True,
            ),
        ),
    ],
)
def test_arguments_reach_the_command(
    home: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], expected: object
) -> None:
    recorded: list[object] = []
    monkeypatch.setattr(test_command, "run", lambda args, **_: recorded.append(args))

    result = CliRunner().invoke(agm_command(), ["test", *argv], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    assert recorded == [expected]


def test_closed_standard_descriptors_do_not_disturb_a_run(
    demo: Path, subtests: pytest.Subtests
) -> None:
    write_file(
        demo / "tests" / "a.agl",
        _PRINTS + '\n@test\ndef execs() -> unit =\n  let _ = exec "true"\n',
    )
    command = [sys.executable, "-c", "from agnette.agm.main import main; main()", "test"]
    for closing in (
        "<&-",
        ">&-",
        "<&- >&- 2>&-",
    ):
        with subtests.test(closing=closing):
            ran = subprocess.run(
                ["sh", "-c", f'exec "$@" {closing}', "sh", *command], timeout=DEADLOCK_TIMEOUT
            )

            assert ran.returncode == 0


@pytest.mark.parametrize("argv", [["help", "test"], ["test", "--help"]])
def test_help_is_available(argv: list[str]) -> None:
    result = CliRunner().invoke(agm_command(), argv, catch_exceptions=False)

    assert result.exit_code == 0
    assert "agm test" in result.output
