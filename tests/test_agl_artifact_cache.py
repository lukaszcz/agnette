"""Repeated program executions observe current source and isolated host state."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from agnette.agl import artifact_cache, artifact_serialization, artifact_storage
from agnette.agl.lower.lowerer import _Lowerer
from agnette.agl.lower.program import lower_program
from agnette.agl.matchcompile import compile_program_matches
from agnette.agl.matchcompile.diagnostics import NonExhaustiveIssue, render_witness
from agnette.agl.modules.ids import ModuleId
from agnette.agl.modules.loader import ModuleGraph, build_repl_graph, parse_entry_module
from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.scope.program import ResolvedProgram, resolve_program
from agnette.agl.scope.symbols import AglScopeError
from agnette.agl.semantics.types import TypeVarType
from agnette.agl.syntax.nodes import static_function_items, static_type_items
from agnette.agl.typecheck.env import (
    AglTypeError,
    CheckedModule,
    CheckedModuleImage,
    EnvironmentFacts,
    TypeEnvironment,
)
from agnette.agl.typecheck.program import _prepare_program, _PreparedProgram, check_program
from tests._agl_helpers import agl_roots, prepare_inline_code, run_inline_code
from tests.agl.ir_harness import (
    make_file_graph_from_files,
    make_inline_graph_from_files,
    write_module_file,
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("print([1, 2, 3].map(fn(n: int) -> int => n * 2)[2])", "6\n"),
        ("print(case 1 of | 1 => 2 | _ => 3)", "2\n"),
        ("var counter = 0\ncounter := counter + 1\nprint(counter)", "1\n"),
    ],
    ids=["library-method", "match", "fresh-mutable-state"],
)
def test_repeated_executions_produce_the_expected_output(
    source: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    for _ in range(2):
        result = run_inline_code(runtime, source)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == expected


@pytest.mark.parametrize(
    ("replacement", "expected"),
    [("def helper() -> int = 7\n", "7\n"), ('def helper() -> text = "new"\n', "new\n")],
    ids=["same-size-edit", "changed-return-type"],
)
def test_edited_imports_change_the_next_execution(
    tmp_path: Path, replacement: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "helper.agl"
    path.write_text("def helper() -> int = 1\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import helper::*\nprint(helper())\n"
    assert run_inline_code(runtime, source, roots=roots).ok
    assert capsys.readouterr().out == "1\n"

    path.write_text(replacement)
    result = run_inline_code(runtime, source, roots=roots)

    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == expected


def test_field_default_survives_the_module_cache_disk_round_trip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A cached library module's constructor field default round-trips
    through ``LoweredModule.capture()``/``link_into()`` and an on-disk
    artifact restore.

    ``clear_retained_artifacts()`` drops only in-memory retention (disk
    persists), forcing the second compile to rehydrate ``lib``'s
    ``LoweredModule`` -- and with it, ``NominalDescriptor.field_defaults`` for
    its defaulted record -- from ``artifact_serialization`` rather than reuse
    the in-process object.
    """
    (tmp_path / "lib.agl").write_text("record Limits\n  retries: int = 3\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import lib::*\nprint(Limits().retries)\n"

    artifact_cache.clear_retained_artifacts()
    assert run_inline_code(runtime, source, roots=roots).ok
    assert capsys.readouterr().out == "3\n"

    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    result = run_inline_code(runtime, source, roots=roots)

    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "3\n"


def test_opaque_record_stays_opaque_across_the_warm_and_disk_checked_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A library's ``@opaque`` record still rejects source construction once the
    library is served from the warm checked cache and from the disk cache."""
    from agnette.agl.typecheck import program as program_module

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    lookup = program_module.retained_checked_modules
    served: list[CheckedModule | CheckedModuleImage | None] = []

    def spied(
        retainable: artifact_cache.RetainedSources,
    ) -> dict[ModuleId, CheckedModule | CheckedModuleImage]:
        cached = lookup(retainable)
        served.append(cached.get(ModuleId.from_path("lib")))
        return cached

    monkeypatch.setattr(program_module, "retained_checked_modules", spied)
    (tmp_path / "lib.agl").write_text("@opaque\nrecord Token\n  serial: int\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    constructing = "import lib::*\nprint(Token(serial = 1).serial)\n"

    artifact_cache.clear_retained_artifacts()
    assert run_inline_code(runtime, "import lib::*\nprint(1)\n", roots=roots).ok
    assert served == [None]  # cold: nothing retained yet, so the library was checked fresh
    served.clear()
    warm = run_inline_code(runtime, constructing, roots=roots)
    assert served and all(isinstance(module, CheckedModule) for module in served)
    served.clear()
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    from_disk = run_inline_code(runtime, constructing, roots=roots)
    assert served and all(isinstance(module, CheckedModuleImage) for module in served)

    for result in (warm, from_disk):
        assert not result.ok
        assert [diagnostic.line for diagnostic in result.diagnostics] == [2]


@pytest.mark.parametrize("restart", [False, True], ids=["memory", "disk"])
@pytest.mark.parametrize("override_first", [False, True])
def test_imported_exec_inference_follows_the_current_builtin_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restart: bool,
    override_first: bool,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "lib.agl").write_text('def greet() = exec("printf hello")\n')
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    roots = agl_roots(tmp_path)
    entry_import = "import lib::*\n"
    body = "print(greet().stdout)\n"
    override = (
        "scope Custom\n"
        "  builtin record ExecResult\n"
        "    stdout: text\n"
        "    exit-code: int\n"
        "    stderr: text\n"
        "    timed-out: bool\n"
        "end Custom\n"
    )
    artifact_cache.clear_retained_artifacts()
    for use_override in (override_first, not override_first):
        if restart:
            artifact_cache.clear_retained_artifacts()
        source = entry_import + (override if use_override else "") + body
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == "hello\n"


def test_rehydrated_checked_modules_reuse_match_sites_with_correct_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "lib.agl").write_text(
        "enum Choice\n"
        "  | First\n"
        "  | Second\n"
        "def choose(value: Choice) -> int =\n"
        "  case value of\n"
        "    | First => 10\n"
        "    | Second => 20\n"
    )
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    roots = agl_roots(tmp_path)
    source = "import lib::*\nprint(choose(First))\nprint(choose(Second))\n"
    prepared = prepare_inline_code(source, roots=roots)
    original = runtime.discover_programs(prepared)
    assert original.compiled is not None
    assert runtime.run_prepared(
        prepared, compiled=original.compiled, select_default_program=True
    ).ok
    assert capsys.readouterr().out == "10\n20\n"

    artifact_cache._CHECKED.clear()  # Rehydrate checked bodies while retaining match sites.
    prepared = prepare_inline_code(source, roots=roots)
    restored = runtime.discover_programs(prepared)
    assert restored.compiled is not None
    lib_id = ModuleId.from_path("lib")
    assert lib_id in restored.compiled.reused_modules
    assert (
        restored.compiled.checked.modules[lib_id] is not original.compiled.checked.modules[lib_id]
    )
    original_sites = original.compiled.sites_by_module[lib_id]
    reused_sites = restored.compiled.sites_by_module[lib_id]
    assert reused_sites
    assert all(site is original_sites[node_id] for node_id, site in reused_sites.items())

    # Keep checked/match disk reads intact, but force fresh lowering on the second run.
    load_artifact = artifact_serialization.load

    def without_persisted_ir(key: bytes, kind: str, anchors: tuple[object, ...] = ()) -> object:
        return None if kind == "ir" else load_artifact(key, kind, anchors)

    artifact_cache._LOWERED.clear()
    monkeypatch.setattr(artifact_serialization, "load", without_persisted_ir)
    with patch.object(
        _Lowerer,
        "_lower_compiled_decision",
        autospec=True,
        side_effect=_Lowerer._lower_compiled_decision,
    ) as lowering:
        assert runtime.run_prepared(
            prepared, compiled=restored.compiled, select_default_program=True
        ).ok
    assert capsys.readouterr().out == "10\n20\n"
    assert all(
        any(call.args[1] is site for call in lowering.call_args_list)
        for site in reused_sites.values()
    )


def _library_witnesses(root: Path, library: str) -> list[str]:
    """The witnesses of the non-exhaustive ``case`` of module ``lib``, spelled where written."""
    modules = {
        "entry": "import lib\n",
        "lib": library,
        "other": "enum Color\n  | Red\n  | Blue\n",
    }
    graph = make_file_graph_from_files(root, modules)
    resolved = resolve_program(graph)
    issues = compile_program_matches(check_program(resolved)).issues
    return [
        render_witness(issue.witness, resolved.speller(issue.module_id))
        for issue in issues
        if isinstance(issue, NonExhaustiveIssue)
    ]


def test_a_witness_of_a_cached_module_is_spelled_as_when_it_was_first_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cached module's rejected ``case`` is spelled at its own region, from memory or disk."""
    from agnette.agl.typecheck import program as program_module

    lookup = program_module.retained_checked_modules
    served: list[CheckedModule | CheckedModuleImage | None] = []

    def spied(
        retainable: artifact_cache.RetainedSources,
    ) -> dict[ModuleId, CheckedModule | CheckedModuleImage]:
        cached = lookup(retainable)
        served.append(cached.get(ModuleId.from_path("lib")))
        return cached

    monkeypatch.setattr(program_module, "retained_checked_modules", spied)
    header = "import other\nscope S\n  use other::Color\n"
    arms = "  def f(v: Color) -> int = case v of | Red => 0@@\nend S\n"
    artifact_cache.clear_retained_artifacts()
    # Source paths are part of cache identity: all three runs must use the same root.
    cold = _library_witnesses(tmp_path, header + arms.replace("@@", ""))
    memory = _library_witnesses(tmp_path, header + arms.replace("@@", ""))
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    disk = _library_witnesses(tmp_path, header + arms.replace("@@", ""))

    assert cold == memory == disk == ["Blue"]
    assert served[0] is None
    assert isinstance(served[1], CheckedModule)
    assert isinstance(served[2], CheckedModuleImage)
    completed = header + arms.replace("@@", f" | {cold[0]} => 1")
    assert _library_witnesses(tmp_path, completed) == []


def test_a_warm_checked_module_cache_still_resolves_an_imported_var_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unchanged library module served from the warm cache still exports its var."""
    path = tmp_path / "store.agl"
    path.write_text("var total: int = 0\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import store::*\ntotal := total + 5\nprint(total)\n"
    for _ in range(2):
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == "5\n"


def test_a_warm_checked_module_cache_still_resolves_an_unannotated_imported_var_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unchanged library module served from the warm cache still exports its
    unannotated var, with its published binding type read straight off the
    cached module instead of being re-inferred."""
    path = tmp_path / "store.agl"
    path.write_text("var total = 0\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import store::*\ntotal := total + 5\nprint(total)\n"
    for _ in range(2):
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == "5\n"


def test_exception_downcast_and_is_stay_stable_across_a_warm_artifact_cache_reuse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A descendant declared only in the entry module still conforms, via
    `as?`, `is`, and a `catch` of the library's base type, after the library
    module's checked/lowered artifacts are served from the warm cache."""
    lib_path = tmp_path / "lib.agl"
    lib_path.write_text(
        "exception Problem extends Exception\n"
        "  code: int\n"
        "exception Detailed extends Problem\n"
        "  detail: text\n"
        "def detail-of(e: Problem) -> Option[Detailed] = e as? Detailed\n"
        "def is-detailed(e: Problem) -> bool = e is Detailed\n"
        "def guarded(f: () -> int) -> int =\n"
        "  try f() catch Problem as p => p.code\n"
    )
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = """\
import lib::*
exception VeryDetailed extends Detailed
  hint: text
let v = VeryDetailed(message = "m", code = 1, detail = "d", hint = "h")
case detail-of(v) of
  | Some(value) => print(value.detail)
  | None => print("none")
print(is-detailed(v))
print(guarded(fn() => raise VeryDetailed(message = "m", code = 2, detail = "d", hint = "h")))
"""
    for _ in range(2):
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == "d\ntrue\n2\n"


def test_editing_an_unannotated_exported_binding_type_invalidates_the_warm_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source edit that changes an unannotated exported binding's inferred
    type invalidates the warm cache: the importer never sees a stale type."""
    path = tmp_path / "store.agl"
    path.write_text("let value = 1\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import store::*\nprint(value)\n"
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "1\n"

    path.write_text('let value = "changed"\n')
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "changed\n"


def test_warm_cached_importer_reflects_a_changed_unannotated_transitive_binding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A cached library importer's own source never changes, but its
    transitive dependency's unannotated binding does: the importer is
    rechecked (not served stale from cache) and observes the new type/value."""
    store_path = tmp_path / "store.agl"
    mid_path = tmp_path / "mid.agl"
    mid_path.write_text("import store\ndef get() = store::value\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import mid::*\nprint(get())\n"

    store_path.write_text("let value = 1\n")
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "1\n"

    store_path.write_text('let value = "changed"\n')
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "changed\n"


def test_editing_a_folded_constant_invalidates_the_warm_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A constant a module folds into another of its bindings is part of that
    module's own source, so editing it re-lowers the module rather than
    serving the previously folded text."""
    path = tmp_path / "store.agl"
    path.write_text('let part = "one"\nlet whole = "[%{part}]"\n')
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import store::*\nprint(whole)\n"
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "[one]\n"

    path.write_text('let part = "two"\nlet whole = "[%{part}]"\n')
    result = run_inline_code(runtime, source, roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "[two]\n"


def test_invalid_import_edit_is_rejected_and_can_be_repaired(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "helper.agl"
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    source = "import helper::*\nprint(helper())\n"
    path.write_text("def helper() -> int = 1\n")
    assert run_inline_code(runtime, source, roots=roots).ok
    assert capsys.readouterr().out == "1\n"

    path.write_text('def helper() -> int = "bad"\n')
    failed = run_inline_code(runtime, source, roots=roots)
    assert not failed.ok
    assert failed.diagnostics
    assert capsys.readouterr().out == ""

    path.write_text("def helper() -> int = 9\n")
    assert run_inline_code(runtime, source, roots=roots).ok
    assert capsys.readouterr().out == "9\n"


def test_same_named_imports_are_isolated_between_roots(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    for name, value in (("first", 1), ("second", 7), ("first", 1)):
        root = tmp_path / name
        root.mkdir(exist_ok=True)
        (root / "helper.agl").write_text(f"def helper() -> int = {value}\n")
        result = run_inline_code(
            runtime, "import helper::*\nprint(helper())\n", roots=agl_roots(root)
        )
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == f"{value}\n"


def test_discarding_compilation_state_preserves_program_behavior(
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = "print([1, 2, 3].map(fn(n: int) -> int => n * 2)[2])"
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    assert run_inline_code(runtime, source).ok
    assert capsys.readouterr().out == "6\n"

    artifact_cache.clear_retained_artifacts()

    assert run_inline_code(runtime, source).ok
    assert capsys.readouterr().out == "6\n"


def test_non_entry_cycle_member_is_retained_against_the_entry_source(tmp_path: Path) -> None:
    graph = make_file_graph_from_files(
        tmp_path,
        {"entry": "import helper\n()", "helper": "()"},
        default_stdlib=False,
    )
    entry = graph.modules[graph.entry_id]
    graph.modules[graph.entry_id] = replace(entry, path=tmp_path / "entry.agl")
    helper_id = next(module_id for module_id in graph.modules if module_id != graph.entry_id)
    graph.adjacency[helper_id] = (graph.entry_id,)

    retained = artifact_cache.retained_module_sources(graph)

    assert tuple(module.module_id for module in retained[helper_id]) == (
        graph.entry_id,
        helper_id,
    )
    assert graph.entry_id not in retained


def test_config_attribute_program_configs_round_trip_through_the_resolved_cache(
    tmp_path: Path,
) -> None:
    """A program def's @config entries survive the disk-backed resolved-module cache."""
    graph = make_file_graph_from_files(
        tmp_path,
        {
            "entry": "import helper\n\nprogram def main() -> unit = ()\n",
            "helper": (
                "import std/config\n\n"
                "@config(config::trace = true)\n"
                "program def build() -> unit = ()\n"
            ),
        },
    )
    resolved_program = resolve_program(graph)
    retainable = artifact_cache.retained_module_sources(graph)
    artifact_cache.retain_resolved_modules(retainable, resolved_program.modules)
    artifact_cache.clear_retained_artifacts()

    restored = artifact_cache.retained_resolved_modules(retainable)

    helper_id = next(mid for mid in graph.modules if mid != graph.entry_id)
    original = resolved_program.modules[helper_id].resolved.attributes.program_configs
    round_tripped = restored[helper_id].resolved.attributes.program_configs
    assert original
    assert round_tripped == original


def test_config_attribute_program_config_targets_round_trip_through_the_checked_cache(
    tmp_path: Path,
) -> None:
    """A program def's resolved '@config' targets survive the disk-backed checked-module cache."""
    graph = make_file_graph_from_files(
        tmp_path,
        {
            "entry": "import helper\n\nprogram def main() -> unit = ()\n",
            "helper": (
                "import std/config\n\n"
                "@config(config::trace = true)\n"
                "program def build() -> unit = ()\n"
            ),
        },
    )
    resolved_program = resolve_program(graph)
    retainable = artifact_cache.retained_module_sources(graph)
    checked = check_program(resolved_program)
    artifact_cache.retain_checked_modules(retainable, checked.modules)
    artifact_cache.clear_retained_artifacts()

    restored = artifact_cache.retained_checked_modules(retainable)

    helper_id = next(mid for mid in graph.modules if mid != graph.entry_id)
    original = checked.modules[helper_id].program_config_targets
    round_tripped = restored[helper_id]
    assert original
    assert isinstance(round_tripped, CheckedModuleImage)
    assert round_tripped.program_config_targets == original


def test_reference_summaries_round_trip_through_the_checked_cache(tmp_path: Path) -> None:
    """A module's static reference summary survives the disk-backed checked-module cache."""
    graph = make_file_graph_from_files(
        tmp_path,
        {
            "entry": "import helper::*\n\nprogram def main() -> unit =\n  let _ = build()\n",
            "helper": (
                "@param let limit: int = 1\n\n"
                "let twin: int = limit\n\n"
                "def leaf() -> int = limit\n\n"
                "def build() -> int = leaf()\n"
            ),
        },
        default_stdlib=False,
    )
    retainable = artifact_cache.retained_module_sources(graph)
    checked = check_program(resolve_program(graph))
    artifact_cache.retain_checked_modules(retainable, checked.modules)
    artifact_cache.clear_retained_artifacts()

    restored = artifact_cache.retained_checked_modules(retainable)

    helper_id = next(mid for mid in graph.modules if mid != graph.entry_id)
    original = checked.modules[helper_id].declaration_references
    round_tripped = restored[helper_id]
    assert any(original.values())
    assert isinstance(round_tripped, CheckedModuleImage)
    assert round_tripped.declaration_references == original
    assert any(checked.modules[helper_id].binding_references.values())
    assert round_tripped.binding_references == checked.modules[helper_id].binding_references


def test_constraint_block_bounds_round_trip_through_the_checked_cache(tmp_path: Path) -> None:
    """A generic declaration's constraint block survives the disk-backed checked-module cache."""
    graph = make_file_graph_from_files(
        tmp_path,
        {
            "entry": "import helper\n\nprogram def main() -> unit = ()\n",
            "helper": "def same[T]{Eq[T]}(a: T, b: T) -> bool = a == b\n",
        },
    )
    resolved_program = resolve_program(graph)
    retainable = artifact_cache.retained_module_sources(graph)
    checked = check_program(resolved_program)
    artifact_cache.retain_checked_modules(retainable, checked.modules)
    artifact_cache.clear_retained_artifacts()

    restored = artifact_cache.retained_checked_modules(retainable)

    helper_id = next(mid for mid in graph.modules if mid != graph.entry_id)
    original = checked.modules[helper_id].function_signatures["same"].constraints
    round_tripped = restored[helper_id]
    assert isinstance(round_tripped, CheckedModuleImage)
    assert [(spec.trait.name, spec.trait.type_args) for spec in original] == [
        ("Eq", (TypeVarType("T"),))
    ]
    assert round_tripped.function_signatures["same"].constraints == original


def test_traits_round_trip_through_the_checked_cache(tmp_path: Path) -> None:
    """A module's trait shells and supertraits survive the disk-backed checked-module cache."""
    graph = make_file_graph_from_files(
        tmp_path,
        {
            "entry": "import helper\n\nprogram def main() -> unit = ()\n",
            "helper": "trait Named[A]\ntrait Tagged[A] extends Named[A]\n",
        },
    )
    retainable = artifact_cache.retained_module_sources(graph)
    checked = check_program(resolve_program(graph))
    artifact_cache.retain_checked_modules(retainable, checked.modules)
    artifact_cache.clear_retained_artifacts()

    restored = artifact_cache.retained_checked_modules(retainable)

    helper_id = next(mid for mid in graph.modules if mid != graph.entry_id)
    original = checked.modules[helper_id].interface.traits
    round_tripped = restored[helper_id]
    assert isinstance(round_tripped, CheckedModuleImage)
    assert [trait.name for trait in original] == ["Named", "Tagged"]
    assert [trait.name for trait in original[1].supertraits] == ["Named"]
    assert round_tripped.interface.traits == original


def test_trait_members_round_trip_through_the_checked_cache(tmp_path: Path) -> None:
    """A trait's members and their published signatures survive the checked-module cache."""
    graph = make_file_graph_from_files(
        tmp_path,
        {
            "entry": "import helper\n\nprogram def main() -> unit = ()\n",
            "helper": "trait Show[A]\n  def show(x: A) -> text\n  def tag[B](x: A, y: B) -> int\n",
        },
    )
    retainable = artifact_cache.retained_module_sources(graph)
    checked = check_program(resolve_program(graph))
    artifact_cache.retain_checked_modules(retainable, checked.modules)
    artifact_cache.clear_retained_artifacts()

    restored = artifact_cache.retained_checked_modules(retainable)

    helper_id = next(mid for mid in graph.modules if mid != graph.entry_id)
    original = checked.modules[helper_id].interface.traits
    round_tripped = restored[helper_id]
    assert isinstance(round_tripped, CheckedModuleImage)
    assert [member.name for member in original[0].members] == ["show", "tag"]
    assert round_tripped.interface.traits == original
    assert round_tripped.published_signatures == checked.modules[helper_id].published_signatures
    assert round_tripped.published_signatures is not None
    assert {r.name for r in round_tripped.published_signatures.values()} == {"show", "tag"}


def test_a_params_flip_invalidates_a_warm_checked_module_cache(tmp_path: Path) -> None:
    """A cross-module ``@config`` target's ``@param``-ness is rechecked, not cached stale."""
    entry_source = "import helper\n\n@config(helper::value = 2)\nprogram def main() -> unit = ()\n"

    def _round_trip(helper_source: str) -> None:
        graph = make_file_graph_from_files(
            tmp_path, {"entry": entry_source, "helper": helper_source}
        )
        resolved_program = resolve_program(graph)
        retainable = artifact_cache.retained_module_sources(graph)
        cached = artifact_cache.retained_checked_modules(retainable)
        checked = check_program(resolved_program, cached_checked_modules=cached)
        artifact_cache.retain_checked_modules(retainable, checked.modules)

    _round_trip("@param let value: int = 1\n")

    with pytest.raises(AglTypeError):
        _round_trip("let value: int = 1\n")

    _round_trip("@param let value: int = 1\n")


def _persisted_checked_entry_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, imports: tuple[str, ...]
) -> int:
    """Compile a library importing *imports* stdlib modules and size its ``checked`` entry."""
    root = tmp_path / scenario / "root"
    root.mkdir(parents=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / scenario / "cache"))
    library_source = "".join(f"import std/{name}::*\n" for name in imports) + (
        'def greet() -> text = "hi"\n'
    )
    write_module_file(root, "library", library_source)
    clear_parsed_module_cache()
    artifact_cache.clear_retained_artifacts()
    parsed = parse_entry_module("import library::*\ngreet()", entry_path=None, inline_code=True)
    graph, _next_id, _new_modules = build_repl_graph(
        parsed.program,
        parsed.next_id,
        path=None,
        cached={},
        roots=agl_roots(root, include_stdlib=True),
        default_stdlib=False,
        source_text="import library::*\ngreet()",
    )
    resolved = resolve_program(graph)
    check_program(resolved)
    library_id = next(mid for mid in graph.modules if mid.path_str() == "library")
    retainable = artifact_cache.retained_module_sources(graph)
    key = artifact_cache._disk_key(retainable[library_id])
    path, _identity = artifact_storage.artifact_entry(key, "checked")
    return path.stat().st_size


def test_a_persisted_checked_entry_stays_small_regardless_of_import_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The disk artifact holds only a module's own facts, not the program's type environment.

    Before rehydration, a persisted ``checked`` entry embedded a copy of the
    whole-program type environment, so its size scaled with everything the
    module could see -- not with what it declares. ``assert one < budget`` is
    the assertion with real teeth: importing even one stdlib module used to
    pull that module's whole-program environment onto disk, well past this
    budget. The other two assertions only tighten the bound: importing twelve
    stdlib modules must not cost dramatically more to persist than one.
    """
    twelve_modules = (
        "text",
        "array",
        "dict",
        "math",
        "option",
        "pair",
        "either",
        "result",
        "time",
        "random",
        "json",
        "toml",
    )
    one = _persisted_checked_entry_size(tmp_path, monkeypatch, "one", ("text",))
    twelve = _persisted_checked_entry_size(tmp_path, monkeypatch, "twelve", twelve_modules)

    # This fixture is a single-member dependency group (one library, one
    # entry importing it): a multi-member group's shared entry can legitimately
    # persist larger, since all members' facts share one disk entry.
    budget = 32 * 1024
    assert one < budget
    assert twelve < budget
    assert twelve < one * 4


def test_rehydration_onto_a_cached_preparation_matches_a_cache_free_compile(
    tmp_path: Path,
) -> None:
    """Rehydrating onto an environment prepared with ``cached_checked_modules`` still
    reproduces every declaration query the spec enumerates for a checked module.

    ``cached_checked_modules`` short-circuits per-module body checking for the
    library, so its own preparation (the method-header registration loop) must
    read the unannotated method's and function's inferred signature -- recorded
    only via candidate inference, never journaled -- identically whether the
    library is a live object or a disk-served image. This reproduces a real
    regression where that loop read ``.resolved`` off the image and crashed
    with an ``AttributeError``, because a ``CheckedModuleImage`` carries no
    ``resolved``. Beyond function signatures and binding types, this also
    checks the whole-module queries (own-facts journal, closed interface,
    named-type/template resolution, enum forms, generic types) that a
    body-check-skipping preparation could equally leave stale.
    """
    graph = make_inline_graph_from_files(
        tmp_path,
        {
            "entry": "import lib::*\nincrement(Box(value = 1).double())",
            "lib": (
                "record Box\n"
                "  value: int\n"
                "def Box::double(self) = self.value * 2\n"
                "def increment(x: int) = x + 1\n"
                "def triple(x: int) = x * 3\n"
                "record Pair[A, B]\n"
                "  first: A\n"
                "  second: B\n"
                "enum Shape\n"
                "  | circle(radius: int)\n"
                "  | square(side: int)\n"
            ),
        },
        default_stdlib=False,
    )
    resolved = resolve_program(graph)
    checked = check_program(resolved)
    lib_id = next(mid for mid in resolved.modules if mid.path_str() == "lib")
    cm = checked.modules[lib_id]
    image = cm.image()

    prepared = _prepare_program(resolved, cached_checked_modules={lib_id: image})
    rehydrated = image.rehydrate(resolved.modules[lib_id], prepared.module_envs[lib_id])

    for item in static_function_items(cm.resolved.program.body.items):
        assert rehydrated.type_env.get_function_signature_by_node_id(
            item.node_id
        ) == cm.type_env.get_function_signature_by_node_id(item.node_id)
        for param in item.params:
            assert rehydrated.type_env.get_binding_type(
                param.node_id
            ) == cm.type_env.get_binding_type(param.node_id)

    # own_facts / interface: whole-environment summaries a stale header loop
    # could leave desynchronized from the image they were meant to reproduce.
    assert rehydrated.type_env.own_facts() == image.environment_facts
    assert rehydrated.interface == image.interface

    for item in static_type_items(cm.resolved.program.body.items):
        scope_path = tuple(segment.name for segment in item.scope_path)
        assert rehydrated.type_env.declared_type_template(
            lib_id, item.name, scope_path=scope_path
        ) == cm.type_env.declared_type_template(lib_id, item.name, scope_path=scope_path)

    # generic types: a registry populated by the same header loop.
    assert rehydrated.type_env.all_generic_types() == cm.type_env.all_generic_types()


_CANDIDATE_CALLEE_SRC = "def factorial(n: int) = if n <= 1 => 1 else => n * factorial(n - 1)\n"
_CANDIDATE_CONSUMER_SRC = (
    "import lib_candidate_callee::*\ndef increment-factorial(n: int) -> int = factorial(n) + 1\n"
)
_UNRELATED_SRC = "def unrelated-value() -> int = 5\n"
_ENTRY_SRC = (
    "import lib_candidate_consumer::*\n"
    "import lib_unrelated::*\n"
    "def summarize() -> int = increment-factorial(3) + unrelated-value()\n"
)


def _method_registry_content(registry: object) -> list[tuple[str, ...]]:
    """Flatten a ``TypeTable`` method registry into an order-free comparable form."""
    assert isinstance(registry, dict)
    return sorted(
        (repr(owner), name, repr(declaration_key), repr(method))
        for owner, names in registry.items()
        for name, candidates in names.items()
        for declaration_key, method in candidates.items()
    )


def _normalize_env_value(value: object) -> object:
    """Make a ``TypeEnvironment`` attribute value comparable across two preparations.

    A ``TypeTable`` has no ``__eq__`` (identity equality), yet the two
    preparations under comparison legitimately build distinct instances with
    the same content, so it is compared by content instead: its declaration
    entries, the name index that decides which of them a name path resolves
    to, and its method registries -- declaration data of their own, reachable
    through no whole-table accessor. Bound methods/functions stored as
    attribute values are never meaningfully comparable across instances, so
    they are treated as always equal.
    """
    from agnette.agl.semantics.type_table import TypeTable

    if isinstance(value, TypeTable):
        return (
            "TypeTable",
            sorted(repr(entry) for entry in value.entries()),
            sorted(repr(item) for item in vars(value)["_name_index"].items()),
            _method_registry_content(vars(value)["_methods"]),
            _method_registry_content(vars(value)["_builtin_methods"]),
        )
    if callable(value) and not isinstance(value, type):
        return "<callable>"
    return value


def test_prepared_environments_match_cache_free_across_every_module(tmp_path: Path) -> None:
    """A cached preparation must reproduce a cache-free one for EVERY module's
    ``TypeEnvironment``, not just the cached module's own declarations.

    Regression test: ``_prepare_module_environment``'s bulk seeding step used
    to seed the whole ``program_func_sig_table`` -- including candidate
    (unannotated-function) records restored from ``cached_checked_modules``
    -- into every module environment, name-keyed as well as node-id-keyed. A
    freshly inferred candidate is published far more narrowly (by
    ``function_inference._register_signature``): by name only into its own
    declaring module, by node id only into its own import SCC and later ones.
    So supplying a cache-served image for ``lib_candidate_callee`` (whose
    ``factorial`` is unannotated, hence a candidate) used to leak
    ``factorial`` into ``lib_unrelated``'s environment, even though
    ``lib_unrelated`` neither imports nor is imported by it.

    Table contents are compared by reading ``TypeEnvironment`` instance
    attributes directly (via ``vars()``), because several of the tables this
    bug touches (``_binding_types``, ``_function_signatures_by_node_id``) have
    no public enumeration accessor -- only single-key lookups
    (``get_binding_type``, ``get_function_signature_by_node_id``) -- and
    ``all_function_signatures()`` exposes only the root-scope name-keyed
    table, not the other two.
    ``_import_env``/``_scope_nodes`` are excluded: both preparations share the
    identical input objects for them by construction, so they carry no
    information about this bug. Every module is compared, the entry included.
    """
    graph = make_inline_graph_from_files(
        tmp_path,
        {
            "entry": _ENTRY_SRC,
            "lib_candidate_callee": _CANDIDATE_CALLEE_SRC,
            "lib_candidate_consumer": _CANDIDATE_CONSUMER_SRC,
            "lib_unrelated": _UNRELATED_SRC,
        },
        default_stdlib=False,
    )
    resolved = resolve_program(graph)
    checked = check_program(resolved)
    callee_id = next(mid for mid in resolved.modules if mid.path_str() == "lib_candidate_callee")
    image = checked.modules[callee_id].image()

    fresh = _prepare_program(resolved)
    cached = _prepare_program(resolved, cached_checked_modules={callee_id: image})

    ignored_attrs = {"_import_env", "_scope_nodes"}
    diffs: list[str] = []
    for mid, fresh_env in fresh.module_envs.items():
        cached_env = cached.module_envs[mid]
        for name, fresh_value in vars(fresh_env).items():
            if name in ignored_attrs:
                continue
            cached_value = vars(cached_env).get(name, "<missing>")
            if _normalize_env_value(fresh_value) != _normalize_env_value(cached_value):
                diffs.append(f"{mid.path_str()}.{name}")
    assert not diffs, f"cached vs cache-free preparation diverged: {diffs}"


def test_check_program_lowers_identically_after_rehydrating_disk_checked_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``check_program`` itself, serving and rehydrating ``checked`` images off
    disk, lowers to the same program as a from-scratch compile.

    Image/rehydrate parity is proven elsewhere over a hand-reassembled
    ``CheckedProgram``; this drives the production path instead: one compile
    warms the disk cache, ``clear_retained_artifacts()`` drops only the
    in-memory retention, and the second compile must serve images from disk --
    which a spy on ``retained_checked_modules`` asserts actually happened, so
    an accidentally all-fresh second compile cannot pass.
    """
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    modules = {
        "entry": (
            "import lib_a::*\nimport lib_b::*\ndef summarize() -> int = double(3) + quadruple(2)\n"
        ),
        "lib_a": "def double(x: int) -> int = x * 2\n",
        "lib_b": "import lib_a::*\ndef quadruple(x: int) -> int = double(double(x))\n",
    }

    def _resolved() -> ResolvedProgram:
        clear_parsed_module_cache()
        graph = make_inline_graph_from_files(tmp_path, modules, default_stdlib=False)
        return resolve_program(graph)

    artifact_cache.clear_retained_artifacts()
    warm_checked = check_program(_resolved())  # populates the disk-backed "checked" entries
    original_executable = lower_program(compile_program_matches(warm_checked).compiled)

    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists

    from agnette.agl.typecheck import program as program_module

    original_served = program_module.retained_checked_modules
    served_images: list[ModuleId] = []

    def spied(
        retainable: artifact_cache.RetainedSources,
    ) -> dict[ModuleId, CheckedModule | CheckedModuleImage]:
        served = original_served(retainable)
        served_images.extend(
            mid for mid, module in served.items() if isinstance(module, CheckedModuleImage)
        )
        return served

    monkeypatch.setattr(program_module, "retained_checked_modules", spied)

    rehydrated_checked = check_program(_resolved())
    rehydrated_executable = lower_program(compile_program_matches(rehydrated_checked).compiled)

    assert served_images, "expected check_program to serve at least one disk-rehydrated image"
    assert rehydrated_executable == original_executable


def test_a_corrupted_binding_replay_fails_a_rehydrated_module_via_env_assert_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``TypeEnvironment.assert_closed()`` catches a broken-journal binding leak.

    A rehydrated module is never added to ``check_program``'s
    ``reused_modules``, so ``assert_checked_module_output_closed`` validates it like a
    freshly checked one -- specifically, the ``module.type_env.assert_closed()``
    half of that check, since ``set_binding_type`` mutates the type
    environment, not any of the ``CheckedModule`` fields
    ``assert_checked_output_closed`` inspects. Corrupting
    ``TypeEnvironment.replay`` to leak a stray inference variable simulates a
    broken own-facts journal and must make this assertion fire on the next
    compilation that rehydrates the disk-served image (see the sibling test
    below for the ``assert_checked_output_closed`` half, which this corruption
    does not exercise).
    """
    from agnette.agl.semantics.types import InferenceVarType

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    library_source = "def value() -> int = 1\n"

    def _resolved() -> ResolvedProgram:
        clear_parsed_module_cache()
        graph = make_inline_graph_from_files(
            tmp_path,
            {"entry": "import lib::*\nvalue()", "lib": library_source},
            default_stdlib=False,
        )
        return resolve_program(graph)

    artifact_cache.clear_retained_artifacts()
    check_program(_resolved())  # populates the disk-backed "checked" entry

    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists

    original_replay = TypeEnvironment.replay

    def broken_replay(self: TypeEnvironment, facts: EnvironmentFacts) -> None:
        original_replay(self, facts)
        self.set_binding_type(node_id=-1, typ=InferenceVarType())

    monkeypatch.setattr(TypeEnvironment, "replay", broken_replay)

    with pytest.raises(AssertionError):
        check_program(_resolved())


def test_a_corrupted_node_types_entry_fails_a_rehydrated_module_via_output_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``assert_checked_output_closed`` catches a corrupted ``node_types`` entry.

    ``node_types`` lives on ``CheckedModuleImage``/``CheckedModule`` directly,
    outside the type environment ``TypeEnvironment.assert_closed()`` walks --
    the sibling test above corrupts a binding instead, which that other check
    alone catches. Wrapping ``retained_checked_modules`` to inject a stray
    inference variable into a served image's ``node_types`` proves the two
    checks ``assert_checked_module_output_closed`` runs cover disjoint data: this
    corruption is invisible to ``env.assert_closed()`` and is caught only by
    ``assert_checked_output_closed``.
    """
    from agnette.agl.semantics.types import InferenceVarType
    from agnette.agl.typecheck import program as program_module

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    library_source = "def value() -> int = 1\n"

    def _resolved() -> ResolvedProgram:
        clear_parsed_module_cache()
        graph = make_inline_graph_from_files(
            tmp_path,
            {"entry": "import lib::*\nvalue()", "lib": library_source},
            default_stdlib=False,
        )
        return resolve_program(graph)

    artifact_cache.clear_retained_artifacts()
    check_program(_resolved())  # populates the disk-backed "checked" entry

    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists

    original = program_module.retained_checked_modules

    def corrupted(
        retainable: artifact_cache.RetainedSources,
    ) -> dict[ModuleId, CheckedModule | CheckedModuleImage]:
        served = original(retainable)
        return {
            mid: (
                replace(module, node_types={**module.node_types, -1: InferenceVarType()})
                if isinstance(module, CheckedModuleImage)
                else module
            )
            for mid, module in served.items()
        }

    monkeypatch.setattr(program_module, "retained_checked_modules", corrupted)

    with pytest.raises(AssertionError):
        check_program(_resolved())


def test_an_in_memory_reused_module_skips_closure_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module reused verbatim from memory is trusted, not re-validated.

    It is the very object an earlier ``check_program`` call already sealed and
    validated; re-walking it on every subsequent compilation that imports it
    would be pure waste. Freshly published module annotations are validated;
    rehydrated modules also validate their restored environment.
    """
    calls: list[ModuleId] = []
    from agnette.agl.typecheck import program as program_module

    original = program_module._assert_checked_module_annotations_closed

    def validate_annotations(module: CheckedModule) -> None:
        calls.append(module.module_id)
        original(module)

    monkeypatch.setattr(
        program_module, "_assert_checked_module_annotations_closed", validate_annotations
    )

    graph = make_inline_graph_from_files(
        tmp_path,
        {"entry": "import lib::*\nvalue()", "lib": "def value() -> int = 1\n"},
        default_stdlib=False,
    )
    resolved = resolve_program(graph)
    checked = check_program(resolved)
    lib_id = next(mid for mid in resolved.modules if mid.path_str() == "lib")
    assert lib_id in calls
    calls.clear()

    # Same `resolved` object, same in-memory `CheckedModule`: the identity gate
    # in `check_program`'s reuse filter accepts it without rechecking its body.
    second = check_program(resolved)

    assert lib_id not in calls
    # Trusted, not just present: reuse must be the identical object, not a
    # coincidentally-equal recheck that skipped validation for some other reason.
    assert second.modules[lib_id] is checked.modules[lib_id]


def _validated_libraries(
    root: Path,
    entries: list[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    failing: int = -1,
    rebuilt: str = "",
) -> list[set[str]]:
    """Lower each entry against the libraries under *root*; report each lowering's trusted IR.

    The *failing*-th lowering's validation rejects the program; the last lowering finds
    module *rebuilt*'s IR as an equal artifact rebuilt since.
    """
    from agnette.agl.ir.program import ExecutableProgram
    from agnette.agl.ir.validate import InvalidIrError
    from agnette.agl.lower import module as module_cache
    from agnette.agl.lower import program as lower_module

    trusted: list[set[str]] = []
    original_validate = lower_module.validate_ir
    original_load = module_cache.load

    def validate(
        program: ExecutableProgram, *, deep: bool, validated_modules: frozenset[ModuleId]
    ) -> None:
        trusted.append({module.path_str() for module in validated_modules})
        if len(trusted) - 1 == failing:
            raise InvalidIrError("rejected")
        original_validate(program, deep=deep, validated_modules=validated_modules)

    def load(key: bytes) -> module_cache.LoweredModule | None:
        loaded = original_load(key)
        if loaded is not None and loaded.module.module_id.path_str() == rebuilt:
            return replace(loaded)
        return loaded

    monkeypatch.setattr(lower_module, "validate_ir", validate)
    for index, entry in enumerate(entries):
        if index == len(entries) - 1:
            monkeypatch.setattr(module_cache, "load", load)
        graph = make_inline_graph_from_files(
            root, {"entry": entry}, default_stdlib=False, module_root=root
        )
        compiled = compile_program_matches(check_program(resolve_program(graph))).compiled
        assert compiled is not None
        try:
            lower_program(compiled)
        except InvalidIrError:
            pass
    return trusted


@pytest.fixture
def libraries(tmp_path: Path) -> Path:
    write_module_file(tmp_path, "base", "def base() -> int = 1\n")
    write_module_file(tmp_path, "lib", "import base::*\ndef value() -> int = base()\n")
    write_module_file(tmp_path, "other", "def other() -> int = 2\n")
    return tmp_path


def test_library_ir_validated_with_the_same_dependencies_is_not_walked_again(
    libraries: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = "import lib::*\nimport other::*\nvalue() + other()"
    entries = ["import lib::*\nvalue()", both, both]

    trusted = _validated_libraries(libraries, entries, monkeypatch)

    assert trusted == [set(), {"base", "lib"}, {"base", "lib", "other"}]


def test_library_ir_is_walked_again_after_a_dependency_is_rebuilt(
    libraries: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = ["import lib::*\nvalue()"] * 2

    trusted = _validated_libraries(libraries, entries, monkeypatch, rebuilt="base")

    assert trusted == [set(), set()]


def test_library_ir_a_rejected_program_carried_is_walked_again(
    libraries: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = ["import lib::*\nvalue()"] * 3

    trusted = _validated_libraries(libraries, entries, monkeypatch, failing=0)

    assert trusted == [set(), set(), {"base", "lib"}]


_SHARED_LIBRARY_SRC = (
    "record Box\n"
    "  value: int\n"
    "def Box::doubled(self) = self.value * 2\n"
    "def increment(x: int) = x + 1\n"
    "record Pair[A, B]\n"
    "  first: A\n"
    "  second: B\n"
    "type Count = int\n"
    "enum Shape\n"
    "  | Circle(radius: int)\n"
    "  | Square(side: int)\n"
    "exception Failure\n"
    "  code: int\n"
    "let limit = 10\n"
    "trait Sized[A]\n"
    "  def size(x: A) -> int\n"
)
_SHARED_ENTRY_SRC = (
    "import util::*\n"
    "import shapes::*\n"
    "record Local\n"
    "  box: Box\n"
    "  pair: Pair[Count, Shape]\n"
    "def Local::sum(self) = twice(self.box) + increment(limit) + self.pair.first\n"
    "def Box::tripled(self) = self.value * 3\n"
    "let local = Local(box = Box(value = 1), pair = Pair(first = 2, second = Circle(radius = 1)))\n"
    "local.sum() + Box(value = 2).tripled()\n"
)


@pytest.fixture
def shared_libraries(tmp_path: Path) -> Path:
    write_module_file(tmp_path, "shapes", _SHARED_LIBRARY_SRC)
    write_module_file(tmp_path, "util", "import shapes::*\ndef twice(b: Box) = b.doubled() * 2\n")
    return tmp_path


def _resolved_over(root: Path, entry: str) -> ResolvedProgram:
    return resolve_program(
        make_inline_graph_from_files(root, {"entry": entry}, default_stdlib=False, module_root=root)
    )


def test_programs_importing_the_same_checked_libraries_prepare_them_once(
    shared_libraries: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agnette.agl.typecheck import program as program_module

    prepared: list[set[str]] = []
    original = program_module._build_program_type_table

    def spied(resolved: ResolvedProgram, **kwargs: Any) -> Any:
        prepared.append(
            {"entry" if mid == resolved.entry_id else mid.path_str() for mid in resolved.modules}
        )
        return original(resolved, **kwargs)

    monkeypatch.setattr(program_module, "_build_program_type_table", spied)
    for entry in (
        _SHARED_ENTRY_SRC,
        _SHARED_ENTRY_SRC.replace("tripled()", "tripled() + 1"),
        _SHARED_ENTRY_SRC.replace("tripled()", "tripled() + 2"),
        "import shapes::*\nlimit\n",
    ):
        check_program(_resolved_over(shared_libraries, entry))

    libraries = {"shapes", "util"}
    assert prepared == [
        {"entry", *libraries},  # nothing checked yet: one preparation of everything
        libraries,  # the libraries' preparation, shared from here on
        {"entry"},
        {"entry"},
        {"shapes"},  # another set of libraries
        {"entry"},
    ]


def _entry_preparation_state(prepared: _PreparedProgram, entry_id: ModuleId) -> dict[str, object]:
    """Everything a prepared program hands the entry's check, in comparable form."""
    state = {
        name: _normalize_env_value(value)
        for name, value in vars(prepared.module_envs[entry_id]).items()
        if name not in {"_import_env", "_scope_nodes"}
    }
    state["program_type_table"] = prepared.program_type_table
    state["program_func_sig_table"] = prepared.program_func_sig_table
    state["candidate_records"] = prepared.candidate_records
    state["declaration_spans"] = prepared.declaration_spans
    state["ordered_mids"] = prepared.ordered_mids
    return state


def test_a_shared_library_preparation_matches_a_cache_free_one(shared_libraries: Path) -> None:
    resolved = _resolved_over(shared_libraries, _SHARED_ENTRY_SRC)
    checked = check_program(resolved)
    retainable = artifact_cache.retained_module_sources(resolved.graph)
    libraries = {mid: cm for mid, cm in checked.modules.items() if mid != resolved.entry_id}

    cache_free = _entry_preparation_state(_prepare_program(resolved), resolved.entry_id)
    # The first preparation builds the shared libraries' state, the second reuses it.
    for _ in range(2):
        shared = _prepare_program(resolved, cached_checked_modules=libraries, retainable=retainable)
        state = _entry_preparation_state(shared, resolved.entry_id)
        assert set(shared.module_envs) == {resolved.entry_id}
        assert [name for name in cache_free if cache_free[name] != state.get(name)] == []


def _first_type_error(root: Path, entry: str) -> tuple[str, object, object]:
    with pytest.raises(AglTypeError) as caught:
        check_program(_resolved_over(root, entry))
    return str(caught.value), caught.value.span, caught.value.related


@pytest.mark.parametrize(
    "entry",
    [
        "import shapes::*\ndef Box::value(self) = 1\n()",
        (
            "import shapes::*\n"
            "exception Sub extends Failure\n"
            "  detail: text\n"
            "def Sub::code(self) = 1\n"
            "()"
        ),
        "import shapes::*\nrecord Loop\n  next: Loop\n()",
        "import shapes::*\nrecord Bad\n  thing: Missing\n()",
        "import shapes::*\ndef bad() -> Count = true\n()",
    ],
    ids=["field-collision", "inherited-field-collision", "uninhabited", "unknown-type", "body"],
)
def test_an_entry_over_a_shared_library_preparation_fails_as_in_a_cold_compile(
    shared_libraries: Path, entry: str
) -> None:
    artifact_cache.clear_retained_artifacts()
    cold = _first_type_error(shared_libraries, entry)
    for _ in range(2):  # check the libraries, then share their preparation
        check_program(_resolved_over(shared_libraries, "import shapes::*\nlimit\n"))

    assert _first_type_error(shared_libraries, entry) == cold


def test_a_program_over_a_shared_library_preparation_lowers_as_a_cold_compile(
    shared_libraries: Path,
) -> None:
    def lowered() -> object:
        checked = check_program(_resolved_over(shared_libraries, _SHARED_ENTRY_SRC))
        compiled = compile_program_matches(checked).compiled
        assert compiled is not None
        return lower_program(compiled)

    artifact_cache.clear_retained_artifacts()
    cold = lowered()
    lowered()

    assert lowered() == cold


def _inline_graph(root: Path, entry: str, *, default_stdlib: bool = False) -> ModuleGraph:
    return make_inline_graph_from_files(
        root, {"entry": entry}, default_stdlib=default_stdlib, module_root=root
    )


def test_graphs_over_the_same_libraries_share_their_source_groups(
    shared_libraries: Path,
) -> None:
    first, second = (
        _inline_graph(shared_libraries, _SHARED_ENTRY_SRC.replace("tripled()", replacement))
        for replacement in ("tripled()", "tripled() + 1")
    )

    retained = artifact_cache.retained_module_sources(first)
    assert artifact_cache.retained_module_sources(second) is retained


def test_an_entry_declaring_a_builtin_type_is_among_its_libraries_sources(
    shared_libraries: Path,
) -> None:
    artifact_cache.retained_module_sources(_inline_graph(shared_libraries, _SHARED_ENTRY_SRC))
    overriding = _inline_graph(
        shared_libraries,
        "import util::*\n"
        "\n"
        "scope Custom\n  builtin record ExecResult\n    stdout: text\nend Custom\n\n()",
    )

    entry = overriding.modules[overriding.entry_id]
    retained = artifact_cache.retained_module_sources(overriding)
    assert set(retained) == {ModuleId.from_path("shapes"), ModuleId.from_path("util")}
    assert all(entry in sources.modules for sources in retained.values())


def test_programs_importing_the_same_libraries_merge_their_scope_tables_once(
    shared_libraries: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agnette.agl.scope import program as program_module

    merged: list[set[str]] = []
    original = program_module._module_share

    def spied(module_id: ModuleId, *args: Any) -> Any:
        merged[-1].add("entry" if module_id.is_entry else module_id.path_str())
        return original(module_id, *args)

    monkeypatch.setattr(program_module, "_module_share", spied)
    for entry in (
        _SHARED_ENTRY_SRC,
        _SHARED_ENTRY_SRC.replace("tripled()", "tripled() + 1"),
        "import shapes::*\nlimit\n",
        "import shapes::*\nlimit + 1\n",
    ):
        merged.append(set())
        _resolved_over(shared_libraries, entry)

    assert merged == [{"entry", "shapes", "util"}, {"entry"}, {"entry", "shapes"}, {"entry"}]


_STDLIB_ENTRY_SRC = (
    "let session = Session::open(AgentPi())\nlet xs = [1, 2].map(fn(n: int) -> int => n * 2)\n"
)


@pytest.mark.parametrize(
    ("entry", "default_stdlib"),
    [(_SHARED_ENTRY_SRC, False), (_STDLIB_ENTRY_SRC, True)],
    ids=["libraries", "stdlib"],
)
def test_a_resolution_over_shared_library_tables_matches_a_cold_one(
    shared_libraries: Path, entry: str, default_stdlib: bool
) -> None:
    artifact_cache.clear_retained_artifacts()
    graph = _inline_graph(shared_libraries, entry, default_stdlib=default_stdlib)

    # The first resolution merges every module's tables, the second shares the libraries'.
    cold, shared = (resolve_program(graph).modules[graph.entry_id] for _ in range(2))

    assert shared.resolved == cold.resolved
    assert shared.import_env == cold.import_env
    assert (shared.exports, shared.scope_exports) == (cold.exports, cold.scope_exports)


def _first_scope_error(root: Path, entry: str) -> tuple[str, object]:
    with pytest.raises(AglScopeError) as caught:
        _resolved_over(root, entry)
    return str(caught.value), caught.value.span


@pytest.mark.parametrize(
    "entry",
    [
        "import shapes::*\nmissing()",
        "import shapes::nothing\n()",
        "import shapes::*\nShape::Triangle(side = 1)",
        "import util::*\nincrement(1)",
    ],
    ids=["unknown-value", "unknown-import-item", "unknown-member", "unimported-value"],
)
def test_an_entry_over_shared_library_tables_fails_as_in_a_cold_resolution(
    shared_libraries: Path, entry: str
) -> None:
    artifact_cache.clear_retained_artifacts()
    cold = _first_scope_error(shared_libraries, entry)
    _resolved_over(shared_libraries, "import util::*\nimport shapes::*\nlimit\n")

    assert _first_scope_error(shared_libraries, entry) == cold


def test_dependency_source_groups_are_shared_across_cycle_members_and_passes(
    tmp_path: Path,
) -> None:
    graph = make_file_graph_from_files(
        tmp_path,
        {
            "entry": "import left\nimport right\n()",
            "left": "import right\nimport leaf\n()",
            "right": "import left\n()",
            "leaf": "()",
        },
        default_stdlib=False,
    )
    left, right, leaf = (ModuleId.from_path(name) for name in ("left", "right", "leaf"))
    retained = artifact_cache.retained_module_sources(graph)
    groups = artifact_cache._groups(retained)

    assert artifact_cache.retained_module_sources(graph) is retained
    assert retained[left] is retained[right]
    assert retained[leaf] is not retained[left]
    assert retained[left].modules is graph.dependency_closures()[left]
    assert retained[left].identities == tuple(id(module) for module in retained[left])
    assert artifact_cache._groups(retained) is groups
    assert groups == ((left, right), (leaf,))
    # Public callers may also supply ordinary mappings with independently built source sets.
    independent = {
        mid: artifact_cache.Sources(sources.modules) for mid, sources in retained.items()
    }
    assert artifact_cache._groups(independent) == groups
    assert graph.entry_id not in retained


def test_shared_cycle_source_groups_restore_each_members_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    graph = make_file_graph_from_files(
        tmp_path,
        {
            "entry": "import left",
            "left": "import right\ndef left_value() -> int = 1",
            "right": "import left\ndef right_value() -> int = 2",
        },
        default_stdlib=False,
    )
    retained = artifact_cache.retained_module_sources(graph)
    resolved = resolve_program(graph)
    checked = check_program(resolved)
    members = {ModuleId.from_path(name) for name in ("left", "right")}
    assert set(retained) == members
    warm = artifact_cache.retained_checked_modules(retained)
    assert set(warm) == members
    assert all(module is checked.modules[mid] for mid, module in warm.items())

    artifact_cache.clear_retained_artifacts()

    restored_resolved = artifact_cache.retained_resolved_modules(retained)
    restored_checked = artifact_cache.retained_checked_modules(retained)
    assert set(restored_resolved) == set(restored_checked) == members
    assert all(isinstance(module, CheckedModuleImage) for module in restored_checked.values())
    for mid in members:
        assert restored_resolved[mid].source is graph.modules[mid].program


@pytest.mark.parametrize("change", ["module", "edges", "entry", "path"])
def test_replaced_graphs_rebuild_dependency_source_groups(tmp_path: Path, change: str) -> None:
    graph = make_file_graph_from_files(
        tmp_path,
        {"entry": "import helper\n()", "helper": "import leaf\n()", "leaf": "()"},
        default_stdlib=False,
    )
    helper, leaf = (ModuleId.from_path(name) for name in ("helper", "leaf"))
    retained = artifact_cache.retained_module_sources(graph)
    store: artifact_cache._ArtifactStore[str, ModuleId] = artifact_cache._ArtifactStore(
        persist=False
    )
    store.put(helper, retained[helper], "retained")
    if change == "module":
        changed = replace(graph, modules={**graph.modules, leaf: replace(graph.modules[leaf])})
    elif change == "edges":
        changed = replace(graph, adjacency={**graph.adjacency, helper: ()})
    elif change == "entry":
        changed = replace(graph, entry_id=helper)
    else:
        changed = replace(
            graph, modules={**graph.modules, helper: replace(graph.modules[helper], path=None)}
        )
    current = artifact_cache.retained_module_sources(changed)

    assert current is not retained
    assert artifact_cache.retained_module_sources(changed) is current
    assert artifact_cache.retained_module_sources(graph) is retained
    if change in {"entry", "path"}:
        assert helper not in current
    else:
        assert store.get(helper, current[helper]) is None
    assert store.get(helper, retained[helper]) == "retained"
    if change == "module":
        assert (
            next(module for module in current[helper] if module.module_id == leaf)
            is changed.modules[leaf]
        )
    elif change == "edges":
        assert current[helper].modules == (changed.modules[helper],)
    assert {mid for group in artifact_cache._groups(current) for mid in group} == set(current)


def test_empty_dependency_source_groups_are_reused(tmp_path: Path) -> None:
    graph = make_file_graph_from_files(tmp_path, {"entry": "()"}, default_stdlib=False)
    retained = artifact_cache.retained_module_sources(graph)

    assert not retained
    assert artifact_cache.retained_module_sources(graph) is retained
    assert artifact_cache._groups(retained) == ()


def test_source_sets_retain_the_objects_named_by_precomputed_identities(tmp_path: Path) -> None:
    graph = make_file_graph_from_files(
        tmp_path, {"entry": "import helper\n()", "helper": "()"}, default_stdlib=False
    )
    modules = tuple(graph.modules.values())
    sources = artifact_cache.Sources(modules)
    assert sources.identities == tuple(id(module) for module in modules)
    assert all(left is right for left, right in zip(sources, modules, strict=True))


@pytest.mark.parametrize("change", ["equal-replacement", "order", "length"])
def test_artifact_source_identity_includes_each_object_and_its_position(
    tmp_path: Path, change: str
) -> None:
    graph = make_file_graph_from_files(
        tmp_path, {"entry": "import helper\n()", "helper": "()"}, default_stdlib=False
    )
    modules = tuple(graph.modules.values())
    sources = artifact_cache.Sources(modules)
    store: artifact_cache._ArtifactStore[str, str] = artifact_cache._ArtifactStore()
    store.put("artifact", sources, "retained")
    assert store.get("artifact", artifact_cache.Sources(modules)) == "retained"
    if change == "equal-replacement":
        changed = (replace(modules[0]), *modules[1:])
    elif change == "order":
        changed = tuple(reversed(modules))
    else:
        changed = modules[:-1]
    assert store.get("artifact", artifact_cache.Sources(changed)) is None
    assert store.get("artifact", sources) == "retained"


def test_a_store_keeps_the_recent_source_versions_of_each_artifact(tmp_path: Path) -> None:
    """Compilations alternating between copies of one library each keep their own artifacts."""
    graph = make_file_graph_from_files(tmp_path, {"entry": "()"}, default_stdlib=False)
    module = next(iter(graph.modules.values()))
    count = artifact_cache._VERSIONS + 1
    versions = [artifact_cache.Sources((replace(module),)) for _ in range(count)]
    store: artifact_cache._ArtifactStore[int, str] = artifact_cache._ArtifactStore(capacity=1)
    for index, sources in enumerate(versions):
        store.put("artifact", sources, index)
    assert store.get("artifact", versions[1]) == 1

    store.put("artifact", versions[0], 0)

    served = [store.get("artifact", sources) for sources in versions]
    assert served == [0, 1, None, *range(3, count)]


def test_the_image_is_bounded_and_evicts_the_least_recently_used() -> None:
    """Retention is capped, so a long-lived process cannot grow without limit.

    The store is exercised directly: filling the production cap through real
    compilations would mean building hundreds of distinct standard libraries.
    """
    store: artifact_cache._ArtifactStore[str] = artifact_cache._ArtifactStore(capacity=2)
    sources = artifact_cache.Sources()
    store.put(("a",), sources, "first")
    store.put(("b",), sources, "second")
    assert store.get(("a",), sources) == "first"

    store.put(("c",), sources, "third")

    assert store.get(("b",), sources) is None
    assert store.get(("a",), sources) == "first"
    assert store.get(("c",), sources) == "third"


_HEADER_LIB_SRC = (
    "type Count = int\n"
    "record Box\n"
    "  value: Count\n"
    "record Pair[A, B]\n"
    "  first: A\n"
    "  second: B\n"
    "enum Shape\n"
    "  | circle(radius: int)\n"
    "  | square(side: int)\n"
    "exception Broken\n"
    "  reason: text\n"
    "def Box::doubled(self) -> int = self.value * 2\n"
    "def Shape::sides(self) -> int = case self of | circle => 0 | square => 4\n"
    "def int::tripled(self) -> int = self * 3\n"
    "def widen(n: Count) -> int = n\n"
)
_HEADER_ENTRY_SRC = (
    "import lib_headers::*\n"
    "Box(value = 1).doubled() + circle(radius = 2).sides() + 5.tripled() + widen(1)\n"
)


def test_replayed_module_headers_reproduce_a_from_source_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serving a module's headers from the memo must leave every environment
    exactly as preparing them from source would.

    Header preparation resolves each declaration's body and each declared
    function header, writing name-keyed types, generic templates, alias
    targets and frozen templates, constructor signatures and field kinds, and
    function signatures -- and, into the program-wide shared table,
    declaration identities and method headers. The memo replays a journal of
    those writes instead, so this drives a library declaring one of each and
    compares the WHOLE of every prepared ``TypeEnvironment`` (the entry
    module, which is never memoized, included) against a preparation that
    never consulted the memo. A spy on the lookup rules out a vacuous pass in
    which the second preparation silently re-prepared everything from source.
    """
    graph = make_inline_graph_from_files(
        tmp_path,
        {"entry": _HEADER_ENTRY_SRC, "lib_headers": _HEADER_LIB_SRC},
        default_stdlib=False,
    )
    resolved = resolve_program(graph)
    retainable = artifact_cache.retained_module_sources(resolved.graph)
    lib_id = next(mid for mid in resolved.modules if mid.path_str() == "lib_headers")

    from_source = _prepare_program(resolved)
    _prepare_program(resolved, retainable=retainable)

    served: list[dict[ModuleId, EnvironmentFacts]] = []
    lookup = artifact_cache.retained_module_headers
    monkeypatch.setattr(
        "agnette.agl.typecheck.program.retained_module_headers",
        lambda *args: served.append(lookup(*args)) or served[-1],
    )
    replayed = _prepare_program(resolved, retainable=retainable)

    assert served == [{lib_id: served[0][lib_id]}], "the library's headers were not served"
    assert served[0][lib_id].entries, "an empty journal would make the comparison vacuous"

    diffs = [
        f"{mid.path_str()}.{name}"
        for mid, source_env in from_source.module_envs.items()
        for name, value in vars(source_env).items()
        if name not in {"_import_env", "_scope_nodes"}
        and _normalize_env_value(value)
        != _normalize_env_value(vars(replayed.module_envs[mid]).get(name, "<missing>"))
    ]
    assert not diffs, f"replayed vs from-source header preparation diverged: {diffs}"


def test_match_sites_preserve_the_matching_owner_over_a_different_global_owner(
    tmp_path: Path,
) -> None:
    from agnette.agl.matchcompile import cached_module_sites

    graph = make_inline_graph_from_files(
        tmp_path,
        {
            "entry": "import lib::*\npick(1)\n",
            "lib": "def pick(n: int) -> int = case n of | 1 => 2 | _ => 3\n",
        },
        default_stdlib=False,
    )
    original_checked = check_program(resolve_program(graph))
    compiled = compile_program_matches(original_checked).compiled
    assert compiled is not None
    retainable = artifact_cache.retained_module_sources(graph)
    cached = cached_module_sites(compiled)
    lib_id = ModuleId.from_path("lib")
    original_owner = original_checked.modules[lib_id]
    assert cached[lib_id].sites
    assert cached[lib_id].owner is original_owner
    artifact_cache.retain_match_sites(retainable, cached)

    # Rehydration can publish an equivalent checked module with a new identity.
    global_owner = replace(original_owner)
    assert global_owner == original_owner
    assert global_owner is not original_owner
    artifact_cache.retain_checked_modules(retainable, {lib_id: global_owner})
    assert artifact_cache.retained_checked_modules(retainable)[lib_id] is global_owner

    retained = artifact_cache.retained_match_sites(retainable, owners=original_checked.modules)

    assert retained[lib_id].owner is original_owner
    assert retained[lib_id] is cached[lib_id]
    reused = compile_program_matches(original_checked, retained).compiled
    assert reused is not None
    assert lib_id in reused.reused_modules


def test_persisted_match_sites_are_not_served_without_their_checked_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agnette.agl.matchcompile import cached_module_sites

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    graph = make_inline_graph_from_files(
        tmp_path,
        {
            "entry": "import lib::*\npick(1)\n",
            "lib": "def pick(n: int) -> int = case n of | 1 => 2 | _ => 3\n",
        },
        default_stdlib=False,
    )
    resolved = resolve_program(graph)
    artifact_cache.clear_retained_artifacts()
    compiled = compile_program_matches(check_program(resolved)).compiled
    assert compiled is not None
    retainable = artifact_cache.retained_module_sources(resolved.graph)
    artifact_cache.retain_match_sites(retainable, cached_module_sites(compiled))

    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists

    assert artifact_cache.retained_match_sites(retainable) == {}
