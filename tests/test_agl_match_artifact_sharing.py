"""Persisted match-compilation artifacts are shared by every host."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.matchcompile import stage
from agnette.agl.matchcompile.compiler import CompiledMatchSite
from agnette.agl.matchcompile.model import NormalizedMatchSite
from agnette.agl.modules.ids import ModuleId
from agnette.agl.repl import ReplSession
from agnette.agl.repl import session as repl_session_module


def _run_program() -> None:
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    assert driver.run("program def main() -> unit = ()\n", check_only=True).ok


def _run_repl() -> None:
    session = ReplSession()
    assert session.open() == ()
    assert session.eval_entry("1 + 1").ok


def _as_new_process() -> None:
    clear_retained_artifacts()
    repl_session_module._bootstrap_cache.clear()


def _match_artifact_sizes(
    cache: Path, monkeypatch: pytest.MonkeyPatch, *hosts: object
) -> dict[str, int]:
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    for host in hosts:
        _as_new_process()
        assert callable(host)
        host()
    return {path.name: path.stat().st_size for path in cache.rglob("*.matches")}


@pytest.mark.parametrize(
    "hosts", [(_run_repl, _run_program), (_run_program, _run_repl)], ids=["repl-first", "after"]
)
def test_a_repl_session_leaves_match_artifacts_as_small_as_a_program_run_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hosts: tuple[object, ...]
) -> None:
    alone = _match_artifact_sizes(tmp_path / "alone", monkeypatch, _run_program)

    shared = _match_artifact_sizes(tmp_path / "shared", monkeypatch, *hosts)

    assert alone
    # Equal content can pickle to slightly different sizes, as objects are shared differently.
    assert {name: shared[name] for name in alone if shared[name] > 1.1 * alone[name]} == {}


@pytest.mark.parametrize(
    ("first", "second"),
    [(_run_repl, _run_program), (_run_program, _run_repl), (_run_repl, _run_repl)],
    ids=["repl-then-program", "program-then-repl", "repl-then-repl"],
)
def test_a_later_host_reuses_the_persisted_library_match_sites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: object, second: object
) -> None:
    _match_artifact_sizes(tmp_path, monkeypatch, first)
    compiled: list[NormalizedMatchSite] = []
    original = stage.compile_match_site

    def counted(site: NormalizedMatchSite) -> CompiledMatchSite:
        compiled.append(site)
        return original(site)

    monkeypatch.setattr(stage, "compile_match_site", counted)

    _match_artifact_sizes(tmp_path, monkeypatch, second)

    assert compiled == []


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


@pytest.mark.parametrize(
    "declarations",
    [(_OWN_BUILTIN,), (_OWN_BUILTIN, _REPLACED_BUILTIN)],
    ids=["live", "replaced"],
)
@pytest.mark.parametrize("session_first", [True, False], ids=["session-first", "program-first"])
def test_a_session_declaring_a_builtin_shares_no_library_match_sites(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declarations: tuple[str, ...],
    session_first: bool,
) -> None:
    (tmp_path / "lib.agl").write_text(_LIBRARY)

    def run_program() -> None:
        driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
        result = driver.run(
            "import lib\nprogram def main() -> unit = ()\n",
            check_only=True,
            entry_path=tmp_path / "main.agl",
        )
        assert result.ok, result.diagnostics

    def run_session() -> None:
        session = ReplSession(cwd=tmp_path)
        assert session.open() == ()
        for entry in (*declarations, "import lib"):
            result = session.eval_entry(entry)
            assert result.ok, result.diagnostics

    hosts = (run_session, run_program) if session_first else (run_program, run_session)
    _match_artifact_sizes(tmp_path / "cache", monkeypatch, hosts[0])
    compiled: list[ModuleId] = []
    original = stage.compile_match_site

    def counted(site: NormalizedMatchSite) -> CompiledMatchSite:
        compiled.append(site.case_context.module_id)
        return original(site)

    monkeypatch.setattr(stage, "compile_match_site", counted)

    _match_artifact_sizes(tmp_path / "cache", monkeypatch, hosts[1])

    assert ModuleId.from_path("lib") in compiled


def test_reset_publishes_matches_under_the_restored_builtin_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "lib.agl").write_text(_LIBRARY)
    _as_new_process()
    session = ReplSession(cwd=tmp_path)
    assert session.open() == ()
    assert session.eval_entry("import lib").ok
    assert session.eval_entry(_OWN_BUILTIN).ok
    assert session.eval_entry("import lib").ok
    session.reset()
    assert session.eval_entry("import lib").ok

    _as_new_process()
    compiled: list[ModuleId] = []
    original = stage.compile_match_site

    def counted(site: NormalizedMatchSite) -> CompiledMatchSite:
        compiled.append(site.case_context.module_id)
        return original(site)

    monkeypatch.setattr(stage, "compile_match_site", counted)
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = driver.run(
        "import lib\nprogram def main() -> unit = ()\n",
        check_only=True,
        entry_path=tmp_path / "main.agl",
    )
    assert result.ok, result.diagnostics
    assert ModuleId.from_path("lib") not in compiled
