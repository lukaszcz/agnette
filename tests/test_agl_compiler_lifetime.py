"""Compiler scratch ownership ends without waiting for cyclic collection."""

from __future__ import annotations

import gc
from collections.abc import Iterable, Iterator
from weakref import ref

import pytest

from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.lower.program import lower_program
from agnette.agl.matchcompile import compile_program_matches
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.scope.program import ResolvedProgram, resolve_program
from agnette.agl.semantics.types import FunctionType, IntType, RecordType, TextType
from agnette.agl.syntax.nodes import FuncDef, LetDecl
from agnette.agl.typecheck.env import AglTypeError, TypeEnvironment
from agnette.agl.typecheck.program import check_program
from agnette.util.graph import sccs
from tests.agl.module_graph import build_inline_entry_graph, build_module_graph

pytestmark = pytest.mark.usefixtures("no_cyclic_gc")


def _resolve(source: str, *, inline: bool = False, stdlib: bool = False) -> ResolvedProgram:
    build = build_inline_entry_graph if inline else build_module_graph
    graph, _ = build(source, origin_path=None, default_stdlib=stdlib)
    return resolve_program(graph)


def _live_environments() -> int:
    """Count live type environments; exact type, as a dead weak proxy breaks ``isinstance``."""
    return sum(1 for item in gc.get_objects() if type(item) is TypeEnvironment)


@pytest.mark.parametrize(
    "source",
    ["let value = 1", "record Box[T]\n  value: T\nlet item = Box(1)"],
)
def test_completed_check_preserves_its_module_and_releases_environments_after_drop(
    source: str,
) -> None:
    resolved = _resolve(source)
    baseline = _live_environments()
    program = check_program(resolved)
    module = program.modules[ENTRY_ID]
    facts = module.type_env.own_facts()
    assert facts.entries
    del program, resolved

    assert module.type_env.own_facts() == facts
    binding = module.resolved.program.body.items[-1]
    assert isinstance(binding, LetDecl)
    binding_type = module.type_env.get_binding_type(binding.node_id)
    assert binding_type == module.node_types[binding.value.node_id]
    if isinstance(binding_type, IntType):
        assert binding_type == IntType()
    else:
        assert isinstance(binding_type, RecordType)
        assert module.type_env.type_table.record_fields(binding_type) == {"value": IntType()}
    assert _live_environments() > baseline
    del module, binding, binding_type

    assert _live_environments() == baseline


@pytest.mark.parametrize(
    ("source", "inline"),
    [
        ("def identity(value: int) = value", False),
        ("def first(value: int) = second(value)\ndef second(value: int) = value", False),
        (
            "def odd(n: int) = if n == 0 => false else => even(n - 1)\n"
            "def even(n: int) = if n == 0 => true else => odd(n - 1)",
            False,
        ),
        ('let outer = 1\ndef choose() =\n  let outer = "local"\n  outer', False),
        (
            "record Box\n  value: int\ndef Box::read(self) = self.value\n"
            "def read(box: Box) = box.read()",
            False,
        ),
        ("def first(value: int = second()) = value\ndef second() = 1", False),
        # Entry bindings holding a function are followed into its references.
        ("def second() = 1\nlet alias = second\ndef first() = alias() + 1\nfirst()", True),
        ("def second() = 1\nvar alias = second\ndef first() = alias() + 1\nfirst()", True),
    ],
)
def test_candidate_inference_releases_environments_after_outputs_drop(
    source: str, inline: bool
) -> None:
    resolved = _resolve(source, inline=inline)
    baseline = _live_environments()
    checked = check_program(resolved)
    module = checked.modules[resolved.entry_id]
    for item in module.resolved.program.body.items:
        if isinstance(item, FuncDef):
            signature = module.type_env.get_binding_type(item.node_id)
            assert isinstance(signature, FunctionType)
            if item.name in {"choose"}:
                assert signature.result == TextType()
            if item.name in {"first", "second", "default"}:
                assert signature.result == IntType()
    del checked, module, item

    assert _live_environments() == baseline


@pytest.mark.parametrize(
    "source",
    [
        'let value = 1\nlet invalid: int = "text"',
        'def first(value: int = "text") = value',
        "def first() = second()\ndef second() = first()",
    ],
)
def test_failed_checks_release_their_environments_after_exception_drop(source: str) -> None:
    resolved = _resolve(source)
    baseline = _live_environments()
    with pytest.raises(AglTypeError):
        check_program(resolved)

    assert _live_environments() == baseline


_SHOWN = "record Tag\n  label: text\ninstance Show[Tag]\n  def show(self) = self.label\n"
"""A program with an instance, whose constancy checks wait for the whole module."""


@pytest.mark.parametrize(
    ("body", "failure"),
    [
        ('let text = "%{1}"\nrecord Note\n  title: text = "%{2}"', False),
        ('let text = "%{1}"\nlet invalid: int = "text"', True),
        ('record Note\n  title: text = "%{Tag("a")}"', True),
    ],
)
def test_checks_waiting_for_holes_release_their_environments(body: str, failure: bool) -> None:
    # The library's checked modules, environments included, are retained on their first check.
    check_program(_resolve(_SHOWN, stdlib=True))
    resolved = _resolve(_SHOWN + body, stdlib=True)
    # Checked library modules are retained for later compilations: count without them.
    clear_retained_artifacts()
    baseline = _live_environments()
    if failure:
        with pytest.raises(AglTypeError):
            check_program(resolved)
    else:
        check_program(resolved)
    clear_retained_artifacts()

    assert _live_environments() == baseline


class _Graph(dict[int, Iterable[int]]):
    """Weak-referenceable caller-owned graph."""


class _Key:
    def __init__(self, fail_at: int = 0) -> None:
        self.calls = 0
        self.fail_at = fail_at

    def key(self, node: int) -> int:
        self.calls += 1
        if self.calls == self.fail_at:
            raise ValueError
        return node


@pytest.mark.parametrize("fail_at", [0, 1, 3, 4])
def test_scc_releases_borrowed_graph_and_key_on_success_or_sort_error(fail_at: int) -> None:
    graph = _Graph({1: (2,), 2: ()})
    key = _Key(fail_at)
    graph_owner, key_owner = ref(graph), ref(key)
    if fail_at:
        with pytest.raises(ValueError):
            sccs(graph, key=key.key)
    else:
        assert sccs(graph, key=key.key) == ((2,), (1,))
    assert graph == {1: (2,), 2: ()}
    del graph, key

    assert graph_owner() is None
    assert key_owner() is None


def test_scc_releases_inputs_after_successor_iteration_error() -> None:
    def successors() -> Iterator[int]:
        yield 2
        raise ValueError

    graph = _Graph({1: successors(), 2: ()})
    key = _Key()
    graph_owner, key_owner = ref(graph), ref(key)
    with pytest.raises(ValueError):
        sccs(graph, key=key.key)
    assert set(graph) == {1, 2}
    del graph, key

    assert graph_owner() is None
    assert key_owner() is None


def test_completed_lowering_releases_the_checked_program_after_drop() -> None:
    resolved = _resolve("let value = 1")
    baseline = _live_environments()
    compiled = compile_program_matches(check_program(resolved)).compiled
    assert compiled is not None
    executable = lower_program(compiled)
    del compiled

    assert _live_environments() == baseline
    assert executable.modules[ENTRY_ID].initializers
