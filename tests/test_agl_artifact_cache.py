"""Repeated program executions observe current source and isolated host state."""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from agnette.agl import artifact_cache, artifact_storage
from agnette.agl.lower.program import lower_program
from agnette.agl.matchcompile import compile_program_matches
from agnette.agl.matchcompile.diagnostics import NonExhaustiveIssue, render_witness
from agnette.agl.modules.ids import ModuleId
from agnette.agl.modules.loader import ModuleGraph
from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.scope.program import ResolvedProgram, resolve_program
from agnette.agl.scope.symbols import AglScopeError
from agnette.agl.semantics.types import TypeVarType
from agnette.agl.semantics.values import IntValue
from agnette.agl.typecheck.env import (
    AglTypeError,
    CheckedModule,
    CheckedModuleImage,
)
from agnette.agl.typecheck.program import check_program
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


def _retained_kind(graph: ModuleGraph) -> type | None:
    """How *graph*'s module ``lib`` is retained: as checked in memory, as an image on disk."""
    retainable = artifact_cache.retained_module_sources(graph)
    module = artifact_cache.retained_checked_modules(retainable).get(ModuleId.from_path("lib"))
    return None if module is None else type(module)


def test_opaque_record_stays_opaque_across_the_warm_and_disk_checked_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A library's ``@opaque`` record still rejects source construction once the
    library is served from the warm checked cache and from the disk cache."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "lib.agl").write_text("@opaque\nrecord Token\n  serial: int\n")
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    constructing = "import lib::*\nprint(Token(serial = 1).serial)\n"

    prepared = prepare_inline_code(constructing, roots=roots)
    assert prepared.resolved is not None
    graph = prepared.resolved.graph

    artifact_cache.clear_retained_artifacts()
    assert run_inline_code(runtime, "import lib::*\nprint(1)\n", roots=roots).ok
    assert _retained_kind(graph) is CheckedModule
    warm = run_inline_code(runtime, constructing, roots=roots)
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    assert _retained_kind(graph) is CheckedModuleImage
    from_disk = run_inline_code(runtime, constructing, roots=roots)

    for result in (warm, from_disk):
        assert not result.ok
        assert [diagnostic.line for diagnostic in result.diagnostics] == [2]


@pytest.mark.parametrize("restart", [False, True], ids=["memory", "disk"])
def test_imported_exec_inference_follows_the_current_builtin_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restart: bool,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "lib.agl").write_text('def greet() = shell("printf hello")\n')
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    roots = agl_roots(tmp_path)
    entry_import = "import lib::*\n"
    body = "print(greet().stdout)\n"
    override = (
        "scope Custom\n"
        "  builtin record ShellResult\n"
        "    stdout: text\n"
        "    exit-code: int\n"
        "    stderr: text\n"
        "end Custom\n"
    )
    artifact_cache.clear_retained_artifacts()
    # Both transitions: an override after a plain entry, and a plain entry after an override.
    for use_override in (False, True, False):
        if restart:
            artifact_cache.clear_retained_artifacts()
        source = entry_import + (override if use_override else "") + body
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == "hello\n"


def _library_witnesses(root: Path, library: str) -> tuple[type | None, list[str]]:
    """How module ``lib`` was retained before checking it, and the witnesses of its
    non-exhaustive ``case``, spelled where written.
    """
    modules = {
        "entry": "import lib\n",
        "lib": library,
        "other": "enum Color\n  | Red\n  | Blue\n",
    }
    graph = make_file_graph_from_files(root, modules)
    retained = _retained_kind(graph)
    resolved = resolve_program(graph)
    issues = compile_program_matches(check_program(resolved)).issues
    return retained, [
        render_witness(issue.witness, resolved.speller(issue.module_id))
        for issue in issues
        if isinstance(issue, NonExhaustiveIssue)
    ]


def test_a_witness_of_a_cached_module_is_spelled_as_when_it_was_first_resolved(
    tmp_path: Path,
) -> None:
    """A cached module's rejected ``case`` is spelled at its own region, from memory or disk."""
    header = "import other\nscope S\n  use other::Color\n"
    arms = "  def f(v: Color) -> int = case v of | Red => 0@@\nend S\n"
    artifact_cache.clear_retained_artifacts()
    # Source paths are part of cache identity: all three runs must use the same root.
    cold = _library_witnesses(tmp_path, header + arms.replace("@@", ""))
    memory = _library_witnesses(tmp_path, header + arms.replace("@@", ""))
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    disk = _library_witnesses(tmp_path, header + arms.replace("@@", ""))

    assert cold == (None, ["Blue"])
    assert memory == (CheckedModule, ["Blue"])
    assert disk == (CheckedModuleImage, ["Blue"])
    completed = header + arms.replace("@@", " | Blue => 1")
    assert _library_witnesses(tmp_path, completed) == (None, [])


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


def test_the_size_of_a_cached_library_does_not_grow_with_its_imports(tmp_path: Path) -> None:
    """Its files hold what it declares, not every declaration it can see."""
    names = "text array dict math option pair either result time random json toml".split()
    imports = {"one": names[:1], "twelve": names}
    for name, modules in imports.items():
        (tmp_path / f"{name}.agl").write_text(
            "".join(f"import std/{module}\n" for module in modules) + 'def greet() -> text = "hi"\n'
        )
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    def added(source: str) -> dict[str, int]:
        """Run *source*; return the size of each kind of file it adds to the session's cache."""
        cache = Path(os.environ["XDG_CACHE_HOME"])
        before = {path for path in cache.rglob("*") if path.is_file()}
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        artifact_storage.finish_prune()
        sizes: Counter[str] = Counter()
        for path in cache.rglob("*"):
            if path.is_file() and path not in before:
                sizes[path.suffix] += path.stat().st_size
        return sizes

    # The standard library's own files are not counted below.
    added("".join(f"import std/{name}\n" for name in names) + "()")
    one, twelve = (added(f"import {name}\nprint({name}::greet())") for name in imports)

    assert 0 < sum(twelve.values()) < 4 * sum(one.values())
    # A copy of the declarations in sight would not fit, even those of the prelude alone.
    assert 0 < one[".checked"] < 32 * 1024
    assert 0 < twelve[".checked"] < 32 * 1024


def test_check_program_lowers_identically_after_rehydrating_disk_checked_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``check_program`` itself, serving and rehydrating ``checked`` images off
    disk, lowers to the same program as a from-scratch compile.

    One compile warms the disk cache, and with memory cleared the second one is served
    ``lib``'s image from disk.
    """
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    modules = {
        "entry": (
            "import lib::*\nimport lib_b::*\ndef summarize() -> int = double(3) + quadruple(2)\n"
        ),
        "lib": "def double(x: int) -> int = x * 2\n",
        "lib_b": "import lib::*\ndef quadruple(x: int) -> int = double(double(x))\n",
    }

    def _resolved() -> ResolvedProgram:
        clear_parsed_module_cache()
        graph = make_inline_graph_from_files(tmp_path, modules, default_stdlib=False)
        return resolve_program(graph)

    artifact_cache.clear_retained_artifacts()
    warm_checked = check_program(_resolved())  # populates the disk-backed "checked" entries
    original_executable = lower_program(compile_program_matches(warm_checked).compiled)

    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists

    resolved = _resolved()
    assert _retained_kind(resolved.graph) is CheckedModuleImage
    rehydrated_checked = check_program(resolved)
    rehydrated_executable = lower_program(compile_program_matches(rehydrated_checked).compiled)

    assert rehydrated_executable == original_executable


_SHARED_LIBRARY_SRC = (
    "record Box\n"
    "  value: int\n"
    "def Box::doubled(self) = self.value * 2\n"
    "def increment(x: int) = x + 1\n"
    "record Duo[A, B]\n"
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
    "  pair: Duo[Count, Shape]\n"
    "def Local::sum(self) = twice(self.box) + increment(limit) + self.pair.first\n"
    "def Box::tripled(self) = self.value * 3\n"
    "let local = Local(box = Box(value = 1), pair = Duo(first = 2, second = Circle(radius = 1)))\n"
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


def test_programs_importing_the_same_libraries_each_get_their_own_result(
    shared_libraries: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    *declarations, value = _SHARED_ENTRY_SRC.splitlines()
    program = "\n".join((*declarations, f"print({value}@@)"))
    entries = [program.replace("@@", addend) for addend in ("", " + 1", " + 2")]
    artifact_cache.clear_retained_artifacts()

    for entry in (*entries, "import shapes::*\nprint(limit)", entries[0]):
        result = run_inline_code(runtime, entry, roots=agl_roots(shared_libraries))
        assert result.ok, result.diagnostics

    assert capsys.readouterr().out == "23\n24\n25\n10\n23\n"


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


def test_an_entry_alone_retains_no_library_sources(tmp_path: Path) -> None:
    graph = make_file_graph_from_files(tmp_path, {"entry": "()"}, default_stdlib=False)

    assert not artifact_cache.retained_module_sources(graph)


def test_an_entry_declaring_a_builtin_type_is_among_its_libraries_sources(
    shared_libraries: Path,
) -> None:
    artifact_cache.retained_module_sources(_inline_graph(shared_libraries, _SHARED_ENTRY_SRC))
    overriding = _inline_graph(
        shared_libraries,
        "import util::*\n"
        "\n"
        "scope Custom\n  builtin record ShellResult\n    stdout: text\nend Custom\n\n()",
    )

    entry = overriding.modules[overriding.entry_id]
    retained = artifact_cache.retained_module_sources(overriding)
    assert set(retained) == {ModuleId.from_path("shapes"), ModuleId.from_path("util")}
    assert all(entry in sources.modules for sources in retained.values())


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


def test_a_long_lived_process_keeps_many_libraries_apart(tmp_path: Path) -> None:
    """More libraries of one name, and more libraries in all, than a process keeps compiled."""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    count = 70
    for index in range(count):
        write_module_file(tmp_path / str(index), "helper", f"def helper() -> int = {index}\n")

    def run(index: int) -> None:
        roots = agl_roots(tmp_path / str(index))
        source = "import helper::*\nlet found = helper()\n"
        result = run_inline_code(runtime, source, roots=roots, default_stdlib=False)
        assert result.ok, result.diagnostics
        assert result.bindings["found"] == IntValue(index)

    for index in (*range(count), 0, count - 1):
        run(index)


@pytest.mark.parametrize("cold", [False, True], ids=["memory", "disk"])
def test_match_sites_are_paired_with_the_asking_compilations_checked_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cold: bool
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
    original = check_program(resolved)
    compiled = compile_program_matches(original).compiled
    assert compiled is not None
    retainable = artifact_cache.retained_module_sources(resolved.graph)
    artifact_cache.retain_match_sites(retainable, cached_module_sites(compiled))

    lib_id = ModuleId.from_path("lib")
    if cold:
        artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
        checked = check_program(resolved)
    else:
        owner = replace(original.modules[lib_id])
        checked = replace(original, modules={**original.modules, lib_id: owner})
    retained = artifact_cache.retained_match_sites(retainable, checked.modules)

    assert retained[lib_id].owner is checked.modules[lib_id]
    assert retained[lib_id].owner is not original.modules[lib_id]
    assert retained[lib_id].sites.keys() == compiled.sites_by_module[lib_id].keys()
    if cold:
        table = checked.modules[lib_id].type_env.type_table
        assert all(site.normalized.type_table is table for site in retained[lib_id].sites.values())
    reused = compile_program_matches(checked, retained).compiled
    assert reused is not None
    assert lib_id in reused.reused_modules


def test_a_persisted_entry_lacking_a_module_is_a_miss_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Modules importing each other share an entry, which may hold only some of them."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    modules = {
        "entry": "import ping::*\nstart(1)\n",
        "ping": "import pong\ndef start(n: int) -> int = n\n",
        "pong": "import ping\ndef next(n: int) -> int = ping::start(n)\n",
    }
    graph = make_inline_graph_from_files(tmp_path, modules, default_stdlib=False)
    checked = check_program(resolve_program(graph))
    retainable = artifact_cache.retained_module_sources(graph)
    ping = ModuleId.from_path("ping")
    artifact_cache.clear_retained_artifacts()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "other-cache"))

    artifact_cache.retain_checked_modules(retainable, {ping: checked.modules[ping]})
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists

    assert artifact_cache.retained_checked_modules(retainable).keys() == {ping}


_UNRELATED_INSTANCE_CASES = {
    # Another enum of the record, with its own instance.
    "owning-enum": {
        "base": (
            "trait Tr[A]\n  def m(self) -> text\n"
            "record R\n  v: int\n"
            "enum E\n  | ::R\n  | Other\n"
            'instance Tr[E]\n  def m(self) = "E"\n'
        ),
        "user": "import base::*\ndef run() -> text = R(v = 1).m()\n",
        "extra": (
            'import base::*\nenum F\n  | base::R\n  | Extra\ninstance Tr[F]\n  def m(self) = "F"\n'
        ),
    },
    # Another trait's instance for the receiver's type, naming a type of its own.
    "other-trait": {
        "base": (
            "trait Conv[A, B]\n  def conv(self) -> text\n"
            "trait Plain[A]\n  def conv(self) -> text\n"
            'instance Plain[int]\n  def conv(self) = "E"\n'
        ),
        "user": "import base::*\ndef run() -> text = 5.conv()\n",
        "extra": (
            'import base::*\nrecord T\n  v: int\ninstance Conv[int, T]\n  def conv(self) = "F"\n'
        ),
    },
}


@pytest.mark.parametrize(
    "modules", _UNRELATED_INSTANCE_CASES.values(), ids=_UNRELATED_INSTANCE_CASES
)
def test_an_unrelated_modules_instances_select_no_method_cold_or_warm(
    tmp_path: Path, modules: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    for name, source in modules.items():
        write_module_file(tmp_path, name, source)
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    both = "import user\nimport extra\nprint(user::run())\n"

    artifact_cache.clear_retained_artifacts()
    cold = run_inline_code(runtime, both, roots=roots)
    assert cold.ok, cold.diagnostics
    assert capsys.readouterr().out == "E\n"

    artifact_cache.clear_retained_artifacts()
    assert run_inline_code(runtime, "import user\nprint(user::run())\n", roots=roots).ok
    warm = run_inline_code(runtime, both, roots=roots)
    assert warm.ok, warm.diagnostics
    assert capsys.readouterr().out == "E\nE\n"


_AMBIGUOUS_METHOD_CASES = {
    "two-traits": {
        "base": "record R\n  v: int\n",
        "first": (
            "import base::*\ntrait First[A]\n  def m(self) -> text\n"
            'instance First[R]\n  def m(self) = "a"\n'
        ),
        "second": (
            "import base::*\ntrait Second[A]\n  def m(self) -> text\n"
            'instance Second[R]\n  def m(self) = "b"\n'
        ),
    },
    "two-owning-enums": {
        "base": "record R\n  v: int\ntrait Tr[A]\n  def m(self) -> text\n",
        "first": (
            'import base::*\nenum E\n  | base::R\n  | Other\ninstance Tr[E]\n  def m(self) = "a"\n'
        ),
        "second": (
            'import base::*\nenum F\n  | base::R\n  | Extra\ninstance Tr[F]\n  def m(self) = "b"\n'
        ),
    },
}


@pytest.mark.parametrize("modules", _AMBIGUOUS_METHOD_CASES.values(), ids=_AMBIGUOUS_METHOD_CASES)
def test_an_ambiguous_method_reads_the_same_cold_or_warm(
    tmp_path: Path, modules: dict[str, str]
) -> None:
    for name, source in modules.items():
        write_module_file(tmp_path, name, source)
    write_module_file(
        tmp_path,
        "user",
        "import base::*\nimport first::*\nimport second::*\ndef run() -> text = R(v = 1).m()\n",
    )
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    def rejection() -> list[str]:
        result = run_inline_code(runtime, "import user\n()", roots=roots)
        assert not result.ok
        return [diagnostic.message for diagnostic in result.diagnostics]

    artifact_cache.clear_retained_artifacts()
    cold = rejection()

    artifact_cache.clear_retained_artifacts()
    assert run_inline_code(runtime, "import second\n()", roots=roots).ok

    assert rejection() == cold


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_overlap_between_modules_names_both_cold_or_warm(tmp_path: Path, warm: bool) -> None:
    write_module_file(tmp_path, "convs", "trait Conv[A, B]\n  def conv(x: A, y: B) -> text\n")
    write_module_file(
        tmp_path,
        "sources",
        'import convs::*\nrecord X\ninstance[B] Conv[X, B]\n  def conv(x, y) = "from X"\n',
    )
    write_module_file(
        tmp_path,
        "targets",
        'import convs::*\nrecord Y\n\n\ninstance[A] Conv[A, Y]\n  def conv(x, y) = "to Y"\n',
    )
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    artifact_cache.clear_retained_artifacts()
    if warm:
        for module in ("sources", "targets"):
            assert run_inline_code(runtime, f"import {module}\n()", roots=roots).ok

    result = run_inline_code(runtime, "import sources\nimport targets\n()", roots=roots)

    [diagnostic] = result.diagnostics
    [related] = diagnostic.related
    assert diagnostic.source_label is not None and diagnostic.source_label.endswith("targets.agl")
    assert diagnostic.line == 5
    assert related.source_label is not None and related.source_label.endswith("sources.agl")
    assert related.line == 3
