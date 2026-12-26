"""Programs and REPL sessions share the match artifacts they leave in the cache."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver, artifact_storage
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from agnette.agl.repl import ReplSession
from tests._agl_helpers import agl_roots
from tests._compiler_cache_helpers import become_new_process, cache_files, file_versions
from tests.agl.isolated_runner import run_callable

type _Host = Callable[[Path], None]


def _start_cold(workdir: Path) -> None:
    """Make this process, forked by the isolated runner, compile even the standard library."""
    become_new_process(workdir)
    clear_parsed_module_cache()
    clear_retained_artifacts()


def _run_program(workdir: Path) -> None:
    _start_cold(workdir)
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    assert driver.run("program def main() -> unit = ()\n", check_only=True).ok
    artifact_storage.finish_prune()


def _run_repl(workdir: Path) -> None:
    _start_cold(workdir)
    session = ReplSession()
    assert session.open() == ()
    assert session.eval_entry("1 + 1").ok
    artifact_storage.finish_prune()


def _match_artifact_sizes(workdir: Path, *hosts: _Host) -> dict[str, int]:
    """Run each host in a process of its own over the cache of *workdir*."""
    workdir.mkdir(exist_ok=True)
    for host in hosts:
        run_callable(host, workdir)
    return {
        path.name: path.stat().st_size for path in cache_files(workdir) if path.suffix == ".matches"
    }


@pytest.mark.parametrize(
    "hosts", [(_run_repl, _run_program), (_run_program, _run_repl)], ids=["repl-first", "after"]
)
def test_a_repl_session_leaves_match_artifacts_as_small_as_a_program_run_does(
    tmp_path: Path, hosts: tuple[_Host, ...]
) -> None:
    alone = _match_artifact_sizes(tmp_path / "alone", _run_program)

    shared = _match_artifact_sizes(tmp_path / "shared", *hosts)

    assert alone
    # Equal content can pickle to slightly different sizes, as objects are shared differently.
    assert {name: shared[name] for name in alone if shared[name] > 1.1 * alone[name]} == {}


@pytest.mark.parametrize(
    ("first", "second"),
    [(_run_repl, _run_program), (_run_program, _run_repl), (_run_repl, _run_repl)],
    ids=["repl-then-program", "program-then-repl", "repl-then-repl"],
)
def test_a_later_host_adds_no_match_artifacts_of_the_library(
    tmp_path: Path, first: _Host, second: _Host
) -> None:
    run_callable(first, tmp_path)
    before = file_versions(tmp_path)

    run_callable(second, tmp_path)

    after = file_versions(tmp_path)
    matches = {path for path in after if path.suffix == ".matches"}
    assert matches
    assert {path: after[path] for path in matches} == {path: before.get(path) for path in matches}


_LIBRARY = """def wrap[T](x: T) -> Option[T] = Some(x)
def run() -> text =
  case wrap(shell("echo hi")) of
    | None => ""
    | Some(value) => value.stdout
"""
_OWN_BUILTIN = """scope Custom
  builtin record ShellResult
    stdout: text
    exit-code: int
    stderr: text
end Custom"""
_REPLACED_BUILTIN = """scope Custom
  record ShellResult
    other: int
end Custom"""


def _run_library_from_a_program(workdir: Path) -> None:
    become_new_process(workdir)
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = driver.run(
        "import lib\nprogram def main() -> unit = print(lib::run())\n",
        roots=agl_roots(workdir),
        entry_path=workdir / "main.agl",
    )
    assert result.ok, result.diagnostics


def _run_library_from_a_session(workdir: Path, declarations: list[str]) -> None:
    become_new_process(workdir)
    session = ReplSession(cwd=workdir)
    assert session.open() == ()
    for entry in (*declarations, "import lib", "print(lib::run())"):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics


@pytest.mark.parametrize(
    "declarations",
    [[_OWN_BUILTIN], [_OWN_BUILTIN, _REPLACED_BUILTIN]],
    ids=["live", "replaced"],
)
@pytest.mark.parametrize("session_first", [True, False], ids=["session-first", "program-first"])
def test_a_library_matches_alike_beside_a_session_declaring_a_builtin(
    tmp_path: Path, declarations: list[str], session_first: bool
) -> None:
    (tmp_path / "lib.agl").write_text(_LIBRARY)

    def run_session() -> str:
        arguments = {"declarations": declarations}
        return run_callable(_run_library_from_a_session, tmp_path, arguments).stdout

    def run_program() -> str:
        return run_callable(_run_library_from_a_program, tmp_path).stdout

    hosts = (run_session, run_program) if session_first else (run_program, run_session)

    assert [host() for host in (*hosts, *hosts)] == ["hi\n\n"] * 4
