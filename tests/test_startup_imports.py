"""Warm-start import budget: what a trivial ``agm`` run must not import.

Every ``agm`` invocation imports afresh in its own process, so a module a run
never uses is pure startup cost. Each of these is loaded only by the work that
needs it; a repeated run, served from the disk caches, needs none of them.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.packages.store import global_store
from tests._package_helpers import write_installed_package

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

# The settle window guards against edits within timestamp granularity; a store
# installed a moment ago would otherwise keep the stdlib check off its fast path.
_RUN = """\
import sys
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
    name for name in sys.modules if any(f"{{name}}.".startswith(f"{{d}}.") for d in deferred)
)
assert not loaded, loaded
"""


@pytest.mark.parametrize(
    ("command", "installed_std"),
    [
        (["exec", "-c", 'print "Hello"'], False),
        (["exec", "-c", 'print "Hello"'], True),
        (["--version"], False),
    ],
)
def test_a_repeated_trivial_run_imports_no_deferred_module(
    tmp_path: Path,
    env: dict[str, str],
    install_store_stdlib: Callable[..., Path],
    command: list[str],
    installed_std: bool,
) -> None:
    run_env = {**env, "XDG_CACHE_HOME": str(tmp_path / "cache")}
    # Configured settings are validated on every run, so a repeated one validates its values again.
    config = Path(env["HOME"]) / ".agm" / "config.toml"
    config.parent.mkdir()
    config.write_text('[agent.claude]\nsandbox = "native"\n', encoding="utf-8")
    if installed_std:
        install_store_stdlib(global_store(home=Path(env["HOME"]), env=env))
        # The suite pins the shipped tree; a user's run selects the installed copy.
        del run_env["AGM_STDLIB"]
    argv = [sys.executable, "-c", _RUN.format(deferred=()), *command]
    warm = subprocess.run(argv, cwd=tmp_path, env=run_env, capture_output=True, text=True)
    assert warm.returncode == 0, warm.stderr

    argv = [sys.executable, "-c", _RUN.format(deferred=_DEFERRED), *command]
    result = subprocess.run(argv, cwd=tmp_path, env=run_env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


def test_help_does_not_load_the_agl_front_end(tmp_path: Path, env: dict[str, str]) -> None:
    script = _RUN.format(deferred=("agnette.agl.syntax", "agnette.agl.diagnostics"))
    argv = [sys.executable, "-c", script, "--help"]

    result = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "command",
    [["tools", "greet", "-h"], ["tools"], ["--help"], ["config", "--help"], ["--version"]],
)
def test_repeated_help_loads_no_command_line_interface(
    tmp_path: Path, env: dict[str, str], command: list[str]
) -> None:
    write_installed_package(
        Path(env["HOME"]),
        "tools",
        source="program def main() -> unit = ()\n",
        commands={"tools greet": "tools/main::main"},
    )
    run_env = {**env, "XDG_CACHE_HOME": str(tmp_path / "cache")}
    deferred = ("typer", "click", "agnette.agl", "agnette.agm.cli", "agnette.config")
    first, repeated = (
        subprocess.run(
            [sys.executable, "-c", _RUN.format(deferred=names), *command],
            cwd=tmp_path,
            env=run_env,
            capture_output=True,
            text=True,
        )
        for names in ((), deferred)
    )

    assert first.returncode == 0, first.stderr
    assert first.stdout
    assert (repeated.returncode, repeated.stdout, repeated.stderr) == (0, first.stdout, "")


def test_completing_an_engine_setting_does_not_load_the_library(
    tmp_path: Path, env: dict[str, str]
) -> None:
    deferred = (
        *_DEFERRED,
        "agnette.agl.parser",
        "agnette.agl.modules.loader",
        "agnette.agl.semantics.type_table",
    )
    run_env = {
        **env,
        "_AGM_COMPLETE": "complete_zsh",
        "_TYPER_COMPLETE_ARGS": "agm exec --agent ",
    }
    argv = [sys.executable, "-c", _RUN.format(deferred=deferred)]

    result = subprocess.run(argv, cwd=tmp_path, env=run_env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert "AgentClaude" in result.stdout


def test_completing_sandbox_loads_only_the_needed_library(
    tmp_path: Path, env: dict[str, str]
) -> None:
    # Sandbox spellings come from the selected stdlib, requiring AgL discovery.
    deferred = tuple(name for name in _DEFERRED if name != "lark")
    run_env = {
        **env,
        "_AGM_COMPLETE": "complete_zsh",
        "_TYPER_COMPLETE_ARGS": "agm exec --sandbox ",
    }
    argv = [sys.executable, "-c", _RUN.format(deferred=deferred)]

    result = subprocess.run(argv, cwd=tmp_path, env=run_env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert "native" in result.stdout
