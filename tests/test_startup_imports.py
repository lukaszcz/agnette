"""Warm-start import budget: what a trivial ``agm`` run must not import.

Every ``agm`` invocation imports afresh in its own process, so a module a run
never uses is pure startup cost. Each of these is loaded only by the work that
needs it; a repeated run, served from the disk caches, needs none of them.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import pytest

from agnette.packages.store import global_store
from tests._git_helpers import add_linked_worktree, init_repo, write_script
from tests._package_helpers import install_directory, write_installed_package, write_tree

# Modules a run imports only for the work that needs them: schema validation,
# format-preserving TOML edits, Python requirement checks, parsing, lenient output
# decoding, package file selection, and dotenv files; and AgM's agent session
# backends, test runner, and test sessions.
_DEFERRED = (
    "jsonschema",
    "tomlkit",
    "packaging",
    "lark",
    "json_repair",
    "pathspec",
    "importlib.metadata",
    "dotenv",
    "agnette.agent.session.cli_adapters",
    "agnette.agent.session.rpc",
    "agnette.agl.testing.runner",
    "agnette.agl.runtime.test_sessions",
)

# What compiles a program. A repeated run is served its kept compilation instead.
_FRONT_END = (
    "agnette.agl.lower",
    "agnette.agl.matchcompile",
    "agnette.agl.modules.loader",
    "agnette.agl.parser",
    "agnette.agl.pipeline",
    "agnette.agl.scope",
    "agnette.agl.syntax.nodes",
    "agnette.agl.typecheck",
)

# The command line interface of the built-in commands, which running a package's program skips.
_BUILT_IN_INTERFACE = ("typer", "agnette.agm.cli", "agnette.agm.completion")

# Library modules that a run imports but leaves unused, so that they must not be loaded.
_UNUSED = ("argparse", "inspect", "shutil", "subprocess", "tokenize", "traceback")

# What only other commands and package installation use.
_OTHER_WORK = (
    "agnette.agm.cli_support.args",
    "agnette.packages.record",
)

# The settle window guards against edits within timestamp granularity; a store
# installed a moment ago would otherwise keep the stdlib check off its fast path.
# Widening it imports modules ahead of ``main``, so what ``main`` does first comes first here.
_RUN = """\
import sys
from agnette.core.deferred_modules import RARELY_USED, defer_modules
defer_modules(RARELY_USED)
from agnette.core.lazy_dataclasses import install_lazy_methods
install_lazy_methods()
import agnette.core.fs
agnette.core.fs._SETTLE_WINDOW_NS = 0
sys.argv = ["agm", *sys.argv[1:]]
from agnette.agm.main import main
try:
    main()
except SystemExit as exit:
    assert not exit.code, exit.code
deferred = {deferred!r}
loaded = sorted(
    name
    for name, module in sys.modules.items()
    if any(f"{{name}}.".startswith(f"{{d}}.") for d in deferred) and type(module) is type(sys)
)
assert not loaded, loaded
"""


def _run(
    command: Sequence[str], cwd: Path, env: Mapping[str, str], deferred: Sequence[str] = ()
) -> subprocess.CompletedProcess[str]:
    """Run ``agm`` in a process of its own, which fails if it loads any of *deferred*."""
    return subprocess.run(
        [sys.executable, "-c", _RUN.format(deferred=tuple(deferred)), *command],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


def _failures(
    expected: Mapping[tuple[str, ...], str],
    cwd: Path,
    env: Mapping[str, str],
    deferred: Sequence[str],
) -> dict[tuple[str, ...], str]:
    """Run each command of *expected* without *deferred*; return what went wrong, by command."""
    runs = {command: _run(command, cwd, env, deferred) for command in expected}
    return {
        command: run.stderr or f"printed {run.stdout!r}"
        for command, run in runs.items()
        if (run.returncode, run.stdout) != (0, expected[command])
    }


@pytest.mark.parametrize("installed_std", [False, True])
def test_a_repeated_trivial_run_imports_no_deferred_module(
    tmp_path: Path,
    env: dict[str, str],
    install_store_stdlib: Callable[..., Path],
    installed_std: bool,
) -> None:
    # Configured settings are validated on every run, so a repeated one validates its values again.
    config = Path(env["HOME"]) / ".agm" / "config.toml"
    config.parent.mkdir()
    config.write_text('[agent.claude]\nsandbox = "native"\n', encoding="utf-8")
    if installed_std:
        install_store_stdlib(global_store(home=Path(env["HOME"]), env=env))
        # The suite pins the shipped tree; a user's run selects the installed copy.
        del env["AGM_STDLIB"]
    command = ("exec", "-c", 'print "Hello"')
    warm = _run(command, tmp_path, env)
    assert warm.returncode == 0, warm.stderr

    assert _failures({command: "Hello\n"}, tmp_path, env, _DEFERRED) == {}


_PACKAGE = {
    "package.toml": '[package]\nname = "my-lib"\nversion = "1.0.0"\n',
    "src/main.agl": '@command("greet")\n'
    'program def main(name: text = "you") -> unit = print name\n',
}


_REVIEW_PACKAGE = {
    "package.toml": '[package]\nname = "my-lib"\nversion = "1.0.0"\n',
    "src/main.agl": """\
enum Severity
  | LOW
  | HIGH

record Issue
  severity: Severity
  line: int

record Review
  issues: array[Issue]

@command("review")
program def main(agent: Agent) -> unit =
  let files: text = exec("echo a.py")
  let review: Review = agent.ask::[Review] "Review %{files}."
  for issue in review.issues do
    print issue.line
  done
""",
}


def test_valid_agent_answers_load_no_validation_library(
    tmp_path: Path, env: dict[str, str]
) -> None:
    write_tree(tmp_path / "my-lib", _REVIEW_PACKAGE)
    install_directory(tmp_path / "my-lib", home=Path(env["HOME"]), env=env)
    (tmp_path / "bin").mkdir()
    write_script(
        tmp_path / "bin",
        "reviewer",
        """#!/bin/sh\necho '{"issues": [{"severity": "HIGH", "line": 7}]}'\n""",
    )
    env["PATH"] = f"{tmp_path / 'bin'}{os.pathsep}{env['PATH']}"
    command = ("review", "--sandbox", "none", "reviewer")
    warm = _run(command, tmp_path, env)
    assert (warm.returncode, warm.stdout) == (0, "7\n"), warm.stderr

    unused = ("jsonschema", "json_repair", "typer", "inspect")
    assert _failures({command: "7\n"}, tmp_path, env, unused) == {}


@pytest.mark.parametrize("editable", [False, True])
def test_a_repeated_program_run_does_not_load_the_agl_front_end(
    tmp_path: Path, env: dict[str, str], editable: bool
) -> None:
    source = tmp_path / "my-lib"
    write_tree(source, _PACKAGE)
    install_directory(source, home=Path(env["HOME"]), env=env, editable=editable)
    first = {
        command: _run(command, source, env)
        for command in (
            ("greet",),
            ("greet", "--help"),
            ("exec", "my-lib/main::main"),
            ("exec", "src/main.agl"),
            ("exec", "src/main.agl", "--help"),
        )
    }
    assert {run.returncode for run in first.values()} == {0}, first

    repeated = {command: run.stdout for command, run in first.items()}
    repeated["exec", "src/main.agl", "--name", "me"] = "me\n"
    assert _failures(repeated, source, env, (*_DEFERRED, *_FRONT_END)) == {}
    greetings = {("greet",): "you\n", ("greet", "--name", "me"): "me\n"}
    used_elsewhere = (*_BUILT_IN_INTERFACE, *_UNUSED, *_OTHER_WORK)
    assert _failures(greetings, source, env, (*_DEFERRED, *_FRONT_END, *used_elsewhere)) == {}


def test_a_program_runs_in_a_branch_workspace_without_git(
    tmp_path: Path, env: dict[str, str]
) -> None:
    """The project and its branch, whose configuration applies, are found from files alone."""
    write_tree(tmp_path / "my-lib", _PACKAGE)
    install_directory(tmp_path / "my-lib", home=Path(env["HOME"]), env=env)
    project = tmp_path / "project"
    init_repo(project / "repo", env)
    workspace = add_linked_worktree(
        project / "repo", project / "worktrees" / "topic", env, branch="topic"
    )
    write_tree(
        project,
        {"config/worktrees/topic/config.toml": '[my-lib.main.main]\nname = "branch"\n'},
    )
    calls = tmp_path / "calls"
    (tmp_path / "bin").mkdir()
    write_script(tmp_path / "bin", "git", f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 1\n')

    env["PATH"] = f"{tmp_path / 'bin'}{os.pathsep}{env['PATH']}"

    result = _run(["greet"], workspace, env)

    assert (result.returncode, result.stdout) == (0, "branch\n"), result.stderr
    assert not calls.exists(), calls.read_text()


@pytest.mark.parametrize("arguments", [[], ["--name", "me"]])
def test_the_first_run_of_an_installed_command_does_not_load_the_agl_front_end(
    tmp_path: Path, env: dict[str, str], arguments: list[str]
) -> None:
    # The compiler cache outlives a test, so the program is one that no other test compiles.
    source = f"program def first-run{len(arguments)}"
    package = {name: text.replace("program def main", source) for name, text in _PACKAGE.items()}
    write_tree(tmp_path / "my-lib", package)
    installed = _run(["pkg", "install", "my-lib"], tmp_path, env)
    assert installed.returncode == 0, installed.stderr

    result = _run(["greet", *arguments], tmp_path, env, _FRONT_END)

    assert result.returncode == 0, result.stderr


def test_help_does_not_load_the_agl_front_end(tmp_path: Path, env: dict[str, str]) -> None:
    result = _run(["--help"], tmp_path, env, ("agnette.agl.syntax", "agnette.agl.diagnostics"))

    assert result.returncode == 0, result.stderr


def test_repeated_help_loads_no_command_line_interface(tmp_path: Path, env: dict[str, str]) -> None:
    write_installed_package(
        Path(env["HOME"]),
        "tools",
        source="program def main() -> unit = ()\n",
        commands={"tools greet": "tools/main::main"},
    )
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
    first = {
        command: _run(command, tmp_path, env)
        for command in (
            ("tools", "greet", "-h"),
            ("tools",),
            ("--help",),
            ("config", "--help"),
            ("--version",),
        )
    }
    assert all(run.returncode == 0 and run.stdout for run in first.values()), first

    pages = {command: run.stdout for command, run in first.items()}
    deferred = (*_DEFERRED, "typer", "click", "agnette.agl", "agnette.agm.cli", "agnette.config")
    assert _failures(pages, tmp_path, env, deferred) == {}


def test_completing_an_engine_setting_does_not_load_the_library(
    tmp_path: Path, env: dict[str, str]
) -> None:
    deferred = (
        *_DEFERRED,
        "agnette.agl.parser",
        "agnette.agl.modules.loader",
        "agnette.agl.semantics.type_table",
    )
    env |= {
        "_AGM_COMPLETE": "complete_zsh",
        "_TYPER_COMPLETE_ARGS": "agm exec --agent ",
    }

    result = _run([], tmp_path, env, deferred)

    assert result.returncode == 0, result.stderr
    assert "AgentClaude" in result.stdout


def test_completing_sandbox_loads_only_the_needed_library(
    tmp_path: Path, env: dict[str, str]
) -> None:
    # Sandbox spellings come from the selected stdlib, requiring AgL discovery.
    deferred = tuple(name for name in _DEFERRED if name != "lark")
    env |= {
        "_AGM_COMPLETE": "complete_zsh",
        "_TYPER_COMPLETE_ARGS": "agm exec --sandbox ",
    }

    result = _run([], tmp_path, env, deferred)

    assert result.returncode == 0, result.stderr
    assert "native" in result.stdout
