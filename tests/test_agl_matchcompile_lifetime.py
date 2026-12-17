"""Match compilation releases the checked context once its caller drops the outputs."""

from __future__ import annotations

from weakref import ref

import pytest

from agnette.agl.matchcompile import compile_program_matches
from agnette.agl.scope.program import resolve_program
from agnette.agl.typecheck.program import check_program
from tests.agl.module_graph import build_inline_entry_graph

pytestmark = pytest.mark.usefixtures("no_cyclic_gc")


@pytest.mark.parametrize(
    ("source", "exhaustive"),
    [
        ("case true of | true => 1 | false => 2", True),
        ("case true of | true => 1", False),
        ("case 1 of | 1 => 1 | _ => 2", True),
        ("record Box\n  value: bool\ncase Box(true) of | Box(value) => value", True),
        ("record Marker\ncase Marker() of | Marker() => 1", True),
        ("case true of | _ as value => value", True),
    ],
)
def test_compiled_matches_release_the_checked_context_after_drop(
    source: str, exhaustive: bool
) -> None:
    graph, _ = build_inline_entry_graph(source, origin_path=None, default_stdlib=False)
    checked = check_program(resolve_program(graph))
    owner = ref(checked.modules[graph.entry_id].type_env.type_table)
    result = compile_program_matches(checked)
    assert (result.compiled is not None) is exhaustive
    assert (result.issues == ()) is exhaustive
    del graph, checked

    # A compiled program owns its checked context; issues alone do not.
    assert (owner() is not None) is exhaustive
    del result
    # Release needs no cyclic collection.
    assert owner() is None
