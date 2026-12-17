"""Deterministic complexity regressions for pattern-match compilation."""

from __future__ import annotations

import pytest

from agnette.agl.matchcompile.compiler import compile_match_site, validate_decision_dag
from agnette.agl.matchcompile.matrix import (
    OccurrenceAllocator,
    head_constructors,
    matrix_from_normalized,
    specialize,
)
from agnette.agl.matchcompile.model import DecisionDecompose, DecisionSwitch
from agnette.agl.matchcompile.normalize import normalize_case
from agnette.agl.semantics.types import EnumType
from agnette.agl.syntax.nodes import Case
from agnette.agl.syntax.visitor import walk
from agnette.agl.typecheck.env import CheckedModule
from tests.agl.module_graph import resolve_and_check_inline_entry


def _normalized(source: str) -> tuple[CheckedModule, Case]:
    checked = resolve_and_check_inline_entry(source)
    cases: list[Case] = []

    def collect(node: object) -> None:
        if isinstance(node, Case):
            cases.append(node)

    walk(checked.resolved.program, collect)
    assert len(cases) == 1
    return checked, cases[0]


def test_specializing_many_heads_only_classifies_source_rows_once(
    monkeypatch: pytest.MonkeyPatch,
    self_validation_disabled: None,
) -> None:
    head_count = 80
    variants = "\n".join(f"  | v{index}" for index in range(head_count))
    branches = "\n".join(f"  | v{index}() => {index}" for index in range(head_count))
    checked, case = _normalized(
        f"enum Wide\n{variants}\nlet subject: Wide = v0()\ncase subject of\n{branches}"
    )
    normalized = normalize_case(case, checked)
    matrix = matrix_from_normalized(normalized)
    heads = head_constructors(matrix, 0)
    allocator = OccurrenceAllocator.for_case(normalized)
    classifications = 0
    original_hash = EnumType.__hash__

    def counted_hash(enum_type: EnumType) -> int:
        nonlocal classifications
        classifications += 1
        return original_hash(enum_type)

    monkeypatch.setattr(EnumType, "__hash__", counted_hash)
    action_ids: list[int] = []
    for head in heads:
        specialized = specialize(matrix, 0, head, allocator)
        allocator = specialized.allocator
        action_ids.append(specialized.matrix.rows[0].action_id)

    assert action_ids == [branch.node_id for branch in case.branches]
    assert classifications <= head_count * 8


def test_deep_singleton_product_patterns_keep_a_linear_decomposition_dag(
    self_validation_disabled: None,
) -> None:
    depth = 40
    declarations = ["record R0\n  value: bool"]
    for index in range(1, depth + 1):
        declarations.append(f"record R{index}\n  child: R{index - 1}")
    value = "R0(value = true)"
    for index in range(1, depth + 1):
        value = f"R{index}(child = {value})"
    checked, case = _normalized(
        "\n".join((*declarations, f"let value = {value}", f"case value of | {value} => 1"))
    )

    compiled = compile_match_site(normalize_case(case, checked))
    nodes: set[int] = set()

    def visit(decision: object) -> None:
        if id(decision) in nodes:
            return
        nodes.add(id(decision))
        if isinstance(decision, DecisionDecompose):
            visit(decision.child)
        elif isinstance(decision, DecisionSwitch):
            for branch in decision.keyed_children:
                visit(branch.decision)
            if decision.default is not None:
                visit(decision.default)

    visit(compiled.root)
    assert len(nodes) <= depth + 4
    validate_decision_dag(compiled.root)
