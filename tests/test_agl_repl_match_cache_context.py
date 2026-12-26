"""A REPL's retained match sites stay in their original builtin context."""

from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.matchcompile import stage
from agnette.agl.matchcompile.compiler import CompiledMatchSite
from agnette.agl.matchcompile.model import NormalizedMatchSite
from agnette.agl.modules.ids import ModuleId
from agnette.agl.repl import ReplSession


def test_a_program_does_not_use_a_retained_match_sites_old_builtin_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "lib.agl").write_text(
        'import std/exec::*\n\ndef run() -> unit =\n  case shell("echo hi") of\n    | _ => ()\n'
    )
    (tmp_path / "other.agl").write_text(
        "scope Custom\n"
        "  builtin record ShellResult\n"
        "    stdout: text\n"
        "    exit-code: int\n"
        "    stderr: text\n"
        "end Custom\n"
    )
    session = ReplSession(cwd=tmp_path, default_stdlib=False)
    try:
        for entry in ("import lib", "import other"):
            result = session.eval_entry(entry)
            assert result.ok, result.diagnostics
    finally:
        session.close()

    clear_retained_artifacts()
    compiled: list[ModuleId] = []
    original = stage.compile_match_site

    def counted(site: NormalizedMatchSite) -> CompiledMatchSite:
        compiled.append(site.case_context.module_id)
        return original(site)

    monkeypatch.setattr(stage, "compile_match_site", counted)
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = driver.run(
        "import lib\nimport other\nprogram def main() -> unit = ()\n",
        entry_path=tmp_path / "main.agl",
        default_stdlib=False,
        check_only=True,
    )

    assert result.ok, result.diagnostics
    assert ModuleId.from_path("lib") in compiled
