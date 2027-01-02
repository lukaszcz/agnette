"""Programs and REPL sessions share the match artifacts they leave in the cache."""

from __future__ import annotations

from pathlib import Path

from agnette.agl import PipelineDriver, artifact_storage
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from agnette.agl.repl import ReplSession
from tests._agl_helpers import agl_roots
from tests._compiler_cache_helpers import become_new_process, cache_files, file_versions
from tests.agl.isolated_runner import run_callable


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


def _match_artifacts(workdir: Path) -> dict[str, tuple[int, int]]:
    """The identity and modification time of each match artifact in the cache of *workdir*."""
    return {
        path.name: version
        for path, version in file_versions(workdir).items()
        if path.suffix == ".matches"
    }


def _sizes(workdir: Path) -> dict[str, int]:
    return {path.name: path.stat().st_size for path in cache_files(workdir)}


def test_programs_and_repl_sessions_share_the_match_artifacts_of_the_library(
    tmp_path: Path,
) -> None:
    hosts = {"program": _run_program, "repl": _run_repl}
    orders = {"program": ("repl",), "repl": ("repl", "program")}
    added: dict[str, set[str]] = {}
    sizes: dict[str, dict[str, int]] = {}
    for first, later in orders.items():
        workdir = tmp_path / first
        workdir.mkdir()
        run_callable(hosts[first], workdir)
        left = _match_artifacts(workdir)
        assert left
        sizes[first] = _sizes(workdir)
        for second in later:
            run_callable(hosts[second], workdir)
            found = _match_artifacts(workdir)
            added[f"{second} after {first}"] = {
                name for name in found if found[name] != left.get(name)
            }
            sizes[f"{second} after {first}"] = _sizes(workdir)

    assert added == {
        "repl after program": set(),
        "repl after repl": set(),
        "program after repl": set(),
    }
    # A session leaves them as small as a program does. Equal content can pickle to slightly
    # different sizes, as objects are shared differently.
    alone = {name: sizes["program"][name] for name in _match_artifacts(tmp_path / "program")}
    assert {
        order: {name for name, size in alone.items() if found[name] > 1.1 * size}
        for order, found in sizes.items()
    } == {order: set() for order in sizes}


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


def test_a_library_matches_alike_beside_a_session_declaring_a_builtin(tmp_path: Path) -> None:
    sessions = {"live": [_OWN_BUILTIN], "replaced": [_OWN_BUILTIN, _REPLACED_BUILTIN]}
    orders = [
        ("live", "program", "live"),
        ("replaced", "program"),
        ("program", "live", "replaced", "program"),
    ]
    found: dict[tuple[str, ...], list[str]] = {}
    for order in orders:
        workdir = tmp_path / "-".join(order)
        workdir.mkdir()
        (workdir / "lib.agl").write_text(_LIBRARY)
        found[order] = [
            run_callable(
                _run_library_from_a_session, workdir, {"declarations": sessions[host]}
            ).stdout
            if host in sessions
            else run_callable(_run_library_from_a_program, workdir).stdout
            for host in order
        ]

    assert found == {order: ["hi\n\n"] * len(order) for order in orders}
