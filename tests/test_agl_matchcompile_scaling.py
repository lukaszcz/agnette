"""Pattern-match compilation of wide and deep types."""

from __future__ import annotations

from agnette.agl.matchcompile.compiler import compile_match_site, validate_decision_dag
from agnette.agl.matchcompile.model import DecisionDecompose, DecisionSwitch
from agnette.agl.matchcompile.normalize import normalize_case
from agnette.agl.semantics.values import ArrayValue, IntValue
from agnette.agl.syntax.nodes import Case
from agnette.agl.syntax.visitor import walk
from agnette.agl.typecheck.env import CheckedModule
from tests.agl.ir_harness import evaluate_ir
from tests.agl.loop_steps import loop_step_growth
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


def test_a_case_over_a_wide_enum_selects_the_arm_of_every_member() -> None:
    size = 80
    members = "".join(f"  | V{index}\n" for index in range(size))
    arms = "".join(f"  | V{index} => {index}\n" for index in reversed(range(size)))
    values = ", ".join(f"V{index}" for index in range(size))
    source = (
        f"enum Wide\n{members}\ndef position(subject: Wide) -> int = case subject of\n{arms}\n"
        f"let subjects: array[Wide] = [{values}]\n"
        "let positions = subjects.map(position)\n"
    )

    positions = evaluate_ir(source)["positions"]

    assert isinstance(positions, ArrayValue)
    assert positions.elements == [IntValue(index) for index in range(size)]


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


def test_arms_testing_disjoint_fields_do_not_multiply_the_work() -> None:
    def select_first_true_pair(size: int) -> None:
        fields = "".join(f"  a{index}: bool\n  b{index}: bool\n" for index in range(size))
        arms = "".join(
            f"  | Flags(a{index} = true, b{index} = true) => {index}\n" for index in range(size)
        )
        last = ", ".join(
            f"a{index} = true, b{index} = {index == size - 1}" for index in range(size)
        )
        source = (
            f"record Flags\n{fields}\n"
            f"def first-pair(flags: Flags) -> int = case flags of\n{arms}  | _ => -1\n\n"
            f"let found = first-pair(Flags({last.lower()}))\n"
        )
        assert evaluate_ir(source)["found"] == IntValue(size - 1)

    assert loop_step_growth(select_first_true_pair, 4) < 8
