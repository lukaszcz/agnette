"""Traits, instances and evidence survive every compiler artifact cache."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from agnette.agl import artifact_cache, artifact_serialization, artifact_storage
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.ir.program import ExecutableProgram
from agnette.agl.lower.program import lower_program
from agnette.agl.matchcompile import compile_program_matches
from agnette.agl.modules import disk_cache
from agnette.agl.modules.ids import STD_PRELUDE_ID, ModuleId
from agnette.agl.modules.loader import _parse_imported_module
from agnette.agl.modules.parsed_module_cache import module_node_id_base
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.repl import ReplSession
from agnette.agl.scope.program import ResolvedProgram, resolve_program
from agnette.agl.semantics.evidence import (
    DecodableEv,
    DerivedEv,
    EvidenceTerm,
    ExplicitEv,
    GivenEv,
    ImpliedEv,
    InstanceEv,
    ParseGroupEv,
    TermEv,
)
from agnette.agl.semantics.values import TextValue
from agnette.agl.typecheck.env import (
    CheckedModule,
    CheckedModuleImage,
)
from agnette.agl.typecheck.program import _prepare_program, check_program
from tests._agl_helpers import agl_roots, eval_ok, run_inline_code
from tests.agl.ir_harness import make_file_graph_from_files
from tests.agl.module_graph import load_graph

_KIT = """\
trait Namer[A]
  def name(x: A) -> text

trait Tagger[A] extends Namer[A]
  def tag(x: A) -> text = name(x) ++ "!"
  def pick[B]{Namer[B]}(x: A, y: B) -> text

instance Namer[int]
  def name(x) = "i%{x}"

instance named-text: Namer[text]
  def name(x) = x

instance[B]{Namer[B]} Namer[array[B]]
  def name(x) = "[" ++ name(x[0]) ++ "]"

instance Tagger[int]
  def pick[B]{Namer[B]}(x, y) = name(x) ++ name(y)

def label[A]{Namer[A]}(x: A) -> text = name(x)
def labels() -> text = label([1]) ++ label::{named-text}("q") ++ tag(5) ++ pick(5, "z")
def decode[T]{Decodable[T]}(s: text) -> T = s as T
def decoded() -> array[int] = decode::[array[int]]("[1]")
def made() -> Namer[int] = Namer(name = fn(x) => "n")
"""

_KIT_ID = ModuleId.from_path("kit")


@dataclass(frozen=True)
class _Compiled:
    resolved: ResolvedProgram
    module: CheckedModule


@pytest.fixture
def compiled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Compiled]:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    clear_retained_artifacts()
    graph = make_file_graph_from_files(
        tmp_path, {"entry": "import kit::*\nprogram def main() -> unit = ()\n", "kit": _KIT}
    )
    resolved = resolve_program(graph)
    yield _Compiled(resolved, check_program(resolved).modules[_KIT_ID])
    clear_retained_artifacts()


def _restored(image: CheckedModuleImage) -> CheckedModuleImage:
    key = os.urandom(16)
    artifact_serialization.save(key, "test-trait-image", image)
    restored = artifact_serialization.load(key, "test-trait-image")
    assert isinstance(restored, CheckedModuleImage)
    return restored


def _rehydrated(compiled: _Compiled, image: CheckedModuleImage) -> CheckedModule:
    prepared = _prepare_program(compiled.resolved)
    return image.rehydrate(compiled.resolved.modules[_KIT_ID], prepared.module_envs[_KIT_ID])


def test_the_fixture_exercises_every_trait_table(compiled: _Compiled) -> None:
    module = compiled.module
    interface = module.interface

    assert [trait.name for trait in interface.traits] == ["Namer", "Tagger"]
    assert len(interface.instances) == 4
    assert {instance.is_named for instance in interface.instances} == {True, False}
    assert any(instance.context for instance in interface.instances)
    terms = [term for found in module.evidence.values() for term in found]
    kinds = {
        GivenEv,
        ImpliedEv,
        ExplicitEv,
        InstanceEv,
        DecodableEv,
        TermEv,
        DerivedEv,
        ParseGroupEv,
    }
    assert {type(term) for term in terms} == kinds
    assert any(isinstance(term, GivenEv) and term.path for term in terms)
    assert module.member_evidence_bases
    assert module.constructor_signatures


def test_the_checked_image_carries_the_trait_tables_through_the_disk_cache(
    compiled: _Compiled,
) -> None:
    image = compiled.module.image()

    restored = _restored(image)

    assert restored == image
    assert restored.interface.instances == compiled.module.interface.instances
    assert restored.evidence == compiled.module.evidence
    assert restored.member_evidence_bases == compiled.module.member_evidence_bases
    assert restored.constructor_signatures == compiled.module.constructor_signatures
    assert all(
        isinstance(term, EvidenceTerm) for terms in restored.evidence.values() for term in terms
    )


def test_a_rehydrated_module_answers_instance_and_trait_queries_as_the_original(
    compiled: _Compiled,
) -> None:
    original = compiled.module.type_env.type_table
    for image in (compiled.module.image(), _restored(compiled.module.image())):
        module = _rehydrated(compiled, image)
        table = module.type_env.type_table

        assert module.image() == compiled.module.image()
        assert module.evidence == compiled.module.evidence
        assert module.member_evidence_bases == compiled.module.member_evidence_bases
        assert module.constructor_signatures == compiled.module.constructor_signatures
        assert module.interface.traits == compiled.module.interface.traits
        assert table.instances() == original.instances()
        for trait in compiled.module.interface.traits:
            assert table.trait_named(trait.declaration_key) == trait
            assert table.instances_of(trait.decl_node_id) == original.instances_of(
                trait.decl_node_id
            )


def test_the_retained_checked_cache_restores_the_trait_tables(
    tmp_path: Path, compiled: _Compiled
) -> None:
    graph = make_file_graph_from_files(
        tmp_path / "again",
        {"entry": "import kit::*\nprogram def main() -> unit = ()\n", "kit": _KIT},
    )
    retainable = artifact_cache.retained_module_sources(graph)
    checked = check_program(resolve_program(graph))
    artifact_cache.retain_checked_modules(retainable, checked.modules)
    artifact_cache.clear_retained_artifacts()

    restored = artifact_cache.retained_checked_modules(retainable)

    kit = restored[_KIT_ID]
    assert isinstance(kit, CheckedModuleImage)
    assert kit == checked.modules[_KIT_ID].image()
    assert kit.interface.instances


def test_parsed_trait_and_instance_syntax_round_trips_through_the_disk_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    path = tmp_path / "kit.agl"
    path.write_text(_KIT)
    base = module_node_id_base(STD_PRELUDE_ID, path, _KIT, False)
    module, next_id = _parse_imported_module(STD_PRELUDE_ID, path, base, _KIT, default_stdlib=False)

    disk_cache.save(module, next_id, start_id=base, default_stdlib=False)
    restored = disk_cache.load(STD_PRELUDE_ID, path, _KIT, base, False)

    assert restored is not None
    assert restored[0].program == module.program


_MAIN = "program def main() -> unit = ()\n"


def _lowered_file(root: Path, source: str = "import kit::*\n" + _MAIN) -> ExecutableProgram:
    graph = load_graph(source, entry_path=root / "main.agl", roots=agl_roots(root))
    checked = check_program(resolve_program(graph))
    result = compile_program_matches(checked)
    assert result.compiled is not None
    return lower_program(result.compiled)


@pytest.fixture
def cached_kit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, ExecutableProgram]]:
    clear_retained_artifacts()
    # Warm the prelude separately so the test cache contains only kit artifacts.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "stdlib-cache"))
    _lowered_file(tmp_path, _MAIN)
    cache_home = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    (tmp_path / "kit.agl").write_text(_KIT)
    yield cache_home, _lowered_file(tmp_path)
    clear_retained_artifacts()


@contextmanager
def _expect_disk_cache_hit(cache_home: Path, kind: str) -> Iterator[None]:
    artifact_storage.finish_prune()
    (entry,) = cache_home.glob(f"agm/agl/*.{kind}")
    os.utime(entry, (1, 1))
    before = entry.stat()
    clear_retained_artifacts()
    yield
    after = entry.stat()
    # A read refreshes recency; a rebuild replaces the file.
    assert after.st_mtime_ns > before.st_mtime_ns
    assert after.st_ino == before.st_ino


def test_file_mode_ir_of_traits_and_instances_is_served_from_the_disk_cache(
    tmp_path: Path,
    cached_kit: tuple[Path, ExecutableProgram],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_home, first = cached_kit
    with _expect_disk_cache_hit(cache_home, "ir"):
        second = _lowered_file(tmp_path)

    assert second.modules[_KIT_ID] == first.modules[_KIT_ID]
    assert second.functions == first.functions
    assert second.type_descriptors == first.type_descriptors
    assert any(descriptor.is_trait for descriptor in second.nominals.values())
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, "import kit::*\nprint(labels())", roots=agl_roots(tmp_path))
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "[i1]qi5!i5z\n"


def test_a_repl_session_can_extend_an_imported_trait_from_the_disk_cache(
    tmp_path: Path, cached_kit: tuple[Path, ExecutableProgram]
) -> None:
    cache_home, _ = cached_kit
    session = ReplSession(cwd=tmp_path)
    assert session.open() == ()
    try:
        with _expect_disk_cache_hit(cache_home, "checked"):
            eval_ok(session, "import kit::*")
        eval_ok(session, "let saved-labels = labels")
        eval_ok(session, "record Flag\n  on: bool")
        eval_ok(session, 'instance Namer[Flag]\n  def name(x) = "b"')
        result = eval_ok(session, "saved-labels() ++ label(Flag(on = true))")
    finally:
        session.close()

    assert result.value == TextValue("[i1]qi5!i5zb")


_SHOWING_KIT = """\
record Celsius
  degrees: int

instance Show[Celsius]
  def show(self) = "C"

trait Named[T]
  def name(self) -> text = show(self)
  def pick[U](x: U) -> text = show(x)

instance Named[Celsius]

def labels() -> text = Celsius(1).name() ++ Named::pick::[Celsius, Celsius](Celsius(1))
"""


def test_cached_ir_keeps_the_show_evidence_of_trait_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clear_retained_artifacts()
    cache_home = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    (tmp_path / "kit.agl").write_text(_SHOWING_KIT)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    for _ in ("cold", "warm"):
        result = run_inline_code(
            runtime, "import kit::*\nprint(labels())", roots=agl_roots(tmp_path)
        )
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out == "CC\n"
        artifact_storage.finish_prune()
        clear_retained_artifacts()
