"""Decision-DAG compilation and structured match-diagnostic contracts."""

from __future__ import annotations

import decimal
import itertools
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from agnette.agl.ir.ids import NominalId
from agnette.agl.matchcompile.compiler import (
    CompiledMatchSite,
    compile_match_site,
    validate_compiled_case,
    validate_decision_dag,
)
from agnette.agl.matchcompile.diagnostics import (
    BoolWitness,
    ConstructorWitness,
    LiteralWitness,
    MatchWitness,
    NonExhaustiveIssue,
    OpenComplementWitness,
    RedundantArmIssue,
    WildcardWitness,
    WitnessField,
    open_remainders,
    render_witness,
)
from agnette.agl.matchcompile.model import (
    BoolConstructor,
    CaseSite,
    ClosedSignature,
    Decision,
    DecisionBranch,
    DecisionDecompose,
    DecisionFail,
    DecisionLeaf,
    DecisionSwitch,
    FieldOccurrenceProvenance,
    LiteralKind,
    NominalConstructor,
    Occurrence,
)
from agnette.agl.matchcompile.normalize import (
    MatchCompileInvariantError,
    normalize_case,
    signature_for_type,
)
from agnette.agl.modules.ids import ENTRY_ID, STD_PRELUDE_ID
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.scope.program import resolve_program
from agnette.agl.semantics.type_table import DeclKey, TypeTable
from agnette.agl.semantics.types import EnumType, IntType, RecordType
from agnette.agl.semantics.values import BoolValue, RecordValue, Value
from agnette.agl.syntax.nodes import Case
from agnette.agl.syntax.visitor import walk
from agnette.agl.typecheck.env import CheckedModule
from agnette.agl.typecheck.program import check_program
from tests._agl_helpers import run_inline_code
from tests.agl.ir_harness import make_graph_from_files
from tests.agl.match_reference import enum_variant_members, reference_action
from tests.agl.module_graph import resolve_and_check_inline_entry


def _by_own_name(decl: DeclKey, _case_node_id: int) -> str:
    """Name a constructor by its own name: these tests check which constructors are missing.

    How a scope spells them is covered by ``tests/test_agl_match_witness_spelling.py``.
    """
    return decl[2]


def _render(witness: MatchWitness) -> str:
    return render_witness(witness, _by_own_name)


def _remainders(witness: MatchWitness) -> tuple[str, ...]:
    return open_remainders(witness, _by_own_name)


def _compiled_cases(
    source: str,
) -> tuple[CheckedModule, tuple[tuple[Case, CompiledMatchSite], ...]]:
    """Compile every ``case`` site in *source* against one checked module.

    The frontend (parse, resolve, type-check) costs orders of magnitude more
    than compiling one match site, so a test covering many matrices states
    them as many ``case`` sites in a single program and compiles each site
    independently, exactly as it would one matrix per program.
    """
    checked = resolve_and_check_inline_entry(source)
    cases: list[Case] = []

    def collect(node: object) -> None:
        if isinstance(node, Case):
            cases.append(node)

    walk(checked.resolved.program, collect)
    return checked, tuple(
        (case, compile_match_site(normalize_case(case, checked))) for case in cases
    )


def _compile(source: str) -> tuple[CheckedModule, Case, CompiledMatchSite]:
    checked, compiled_cases = _compiled_cases(source)
    assert len(compiled_cases) == 1
    case, compiled = compiled_cases[0]
    return checked, case, compiled


def _matrix_batch_source(declarations: str, matrices: Sequence[Sequence[str]]) -> str:
    """Spell one discarded ``case value of`` site per matrix under *declarations*."""
    blocks = [
        "let _ = case value of\n"
        + "\n".join(f"  | {pattern} => {action}" for action, pattern in enumerate(patterns))
        for patterns in matrices
    ]
    return declarations + "\n".join(blocks) + "\n"


def test_case_source_payload_selects_non_exhaustive_issue() -> None:
    _, _, case_compiled = _compile("case true of | false => 0")
    assert isinstance(case_compiled.normalized.source, CaseSite)
    assert isinstance(case_compiled.issues[0], NonExhaustiveIssue)


def _compile_graph_case(tmp_path: Path, modules: dict[str, str]) -> CompiledMatchSite:
    graph = make_graph_from_files(tmp_path, modules)
    checked = check_program(resolve_program(graph)).modules[ENTRY_ID]
    cases: list[Case] = []

    def collect(node: object) -> None:
        if isinstance(node, Case):
            cases.append(node)

    walk(checked.resolved.program, collect)
    assert len(cases) == 1
    return compile_match_site(normalize_case(cases[0], checked))


def _compile_without_normalized_rows(source: str) -> tuple[Case, CompiledMatchSite]:
    _, case, compiled = _compile(source)
    normalized = replace(compiled.normalized, rows=())
    return case, compile_match_site(normalized)


def _branch_matches(
    constructor: object,
    value: Value,
    enum_variant_members: dict[tuple[NominalId, str], NominalId],
) -> bool:
    if isinstance(constructor, BoolConstructor):
        return isinstance(value, BoolValue) and value.value is constructor.value
    if isinstance(constructor, NominalConstructor):
        return isinstance(value, RecordValue) and value.nominal == NominalId(
            constructor.record_type.decl_id
        )
    raise AssertionError("finite generated tests only use boolean and enum constructors")


def _decision_action(compiled: CompiledMatchSite, subject: Value) -> int | None:
    occurrences = {occurrence.id: occurrence for occurrence in compiled.occurrences}
    members_by_variant = enum_variant_members(compiled.occurrences, compiled.normalized.type_table)

    def evaluate(decision: Decision, values: dict[object, Value]) -> int | None:
        if isinstance(decision, DecisionFail):
            return None
        if isinstance(decision, DecisionLeaf):
            return decision.action_id
        value = values[decision.occurrence.id]
        if isinstance(decision, DecisionDecompose):
            assert isinstance(value, RecordValue)
            next_values = dict(values)
            children = sorted(
                (
                    occurrence
                    for occurrence in occurrences.values()
                    if isinstance(occurrence.provenance, FieldOccurrenceProvenance)
                    and occurrence.provenance.parent == decision.occurrence.id
                    and occurrence.provenance.constructor == decision.constructor
                ),
                key=lambda occurrence: occurrence.creation_order,
            )
            for field, child in zip(decision.constructor.fields, children, strict=True):
                next_values[child.id] = value.fields[field.name]
            return evaluate(decision.child, next_values)
        for branch in decision.keyed_children:
            if not _branch_matches(branch.constructor, value, members_by_variant):
                continue
            next_values = dict(values)
            if isinstance(branch.constructor, NominalConstructor):
                assert isinstance(value, RecordValue)

                def creation_order(occurrence: Occurrence) -> int:
                    return occurrence.creation_order

                children = sorted(
                    (
                        occurrence
                        for occurrence in occurrences.values()
                        if isinstance(occurrence.provenance, FieldOccurrenceProvenance)
                        and occurrence.provenance.parent == decision.occurrence.id
                        and occurrence.provenance.constructor == branch.constructor
                    ),
                    key=creation_order,
                )
                for field, child in zip(branch.constructor.fields, children, strict=True):
                    next_values[child.id] = value.fields[field.name]
            return evaluate(branch.decision, next_values)
        assert decision.default is not None
        return evaluate(decision.default, values)

    return evaluate(compiled.root, {compiled.normalized.root.id: subject})


def _has_fail(root: Decision) -> bool:
    seen: set[int] = set()

    def visit(decision: Decision) -> bool:
        if id(decision) in seen:
            return False
        seen.add(id(decision))
        if isinstance(decision, DecisionFail):
            return True
        if isinstance(decision, DecisionLeaf):
            return False
        if isinstance(decision, DecisionDecompose):
            return visit(decision.child)
        return any(visit(branch.decision) for branch in decision.keyed_children) or (
            decision.default is not None and visit(decision.default)
        )

    return visit(root)


def _decision_references(root: Decision) -> tuple[int, int]:
    unique: set[int] = set()
    references = 0

    def visit(decision: Decision) -> None:
        nonlocal references
        references += 1
        if id(decision) in unique:
            return
        unique.add(id(decision))
        if isinstance(decision, DecisionDecompose):
            visit(decision.child)
        elif isinstance(decision, DecisionSwitch):
            for branch in decision.keyed_children:
                visit(branch.decision)
            if decision.default is not None:
                visit(decision.default)

    visit(root)
    return len(unique), references


def _wide_enum_source(size: int) -> str:
    variants = "".join(f"  | item{index}\n" for index in range(size))
    branches = "".join(f"  | item{index} => {index}\n" for index in range(size))
    return f"enum Choice\n{variants}let value: Choice = item0\ncase value of\n{branches}"


def _diagonal_source(size: int, *, exhaustive: bool) -> str:
    fields = ", ".join(f"slot{index}: Slot" for index in range(size))
    rows = [
        f"  | covered(value = vector(slot{index} = one(tail = end))) => {index}"
        for index in range(size)
    ]
    rows.append(f"  | covered(value = _) => {size}")
    if exhaustive:
        rows.append(f"  | missing => {size + 1}")
    return (
        "enum End\n"
        "  | end\n"
        "  | more\n"
        "enum Slot\n"
        "  | one(tail: End)\n"
        "  | empty\n"
        f"enum Vector\n  | vector({fields})\n"
        "enum Subject\n"
        "  | covered(value: Vector)\n"
        "  | missing\n"
        f"let value: Subject = missing\ncase value of\n{'\n'.join(rows)}"
    )


def _path_test_counts(root: Decision) -> tuple[int, ...]:
    counts: list[int] = []

    def visit(decision: Decision, count: int) -> None:
        if isinstance(decision, DecisionDecompose):
            visit(decision.child, count)
            return
        if not isinstance(decision, DecisionSwitch):
            counts.append(count)
            return
        for branch in decision.keyed_children:
            visit(branch.decision, count + 1)
        if decision.default is not None:
            visit(decision.default, count + 1)

    visit(root, 0)
    return tuple(counts)


def _nested_pair_value(
    pair_type: EnumType,
    bit_type: EnumType,
    left: str,
    right: str,
    type_table: TypeTable,
) -> RecordValue:
    bit_members = type_table.enum_member_names(bit_type)
    return RecordValue(
        nominal=NominalId(type_table.enum_member_names(pair_type)["pair"].decl_id),
        fields={
            "left": RecordValue(
                nominal=NominalId(bit_members[left].decl_id),
                fields={},
            ),
            "right": RecordValue(
                nominal=NominalId(bit_members[right].decl_id),
                fields={},
            ),
        },
    )


def test_singleton_nominals_decompose_without_a_discriminant_and_demand_only_used_fields() -> None:
    _, _, compiled = _compile(
        "enum Choice\n"
        "  | no\n"
        "  | yes\n"
        "record Packet\n"
        "  payload: Choice\n"
        "  note: text\n"
        'let value = Packet(payload = yes, note = "x")\n'
        "case value of | Packet(payload = yes) => 1 | Packet(payload = no) => 0"
    )

    root = cast(DecisionDecompose, compiled.root)
    assert isinstance(root.constructor, NominalConstructor)
    assert isinstance(root.child, DecisionSwitch)
    assert root.free_occurrences == (compiled.normalized.root.id,)
    assert [occurrence.provenance.field_name for occurrence in root.children] == ["payload", "note"]
    assert root.demanded_occurrences == (root.children[0].id,)
    validate_decision_dag(compiled.root)


def test_true_single_variant_enum_decomposes_before_its_refutable_payload() -> None:
    _, _, compiled = _compile(
        "enum Only\n"
        "  | only(value: bool)\n"
        "let value: Only = only(value = true)\n"
        "case value of | only(value = true) => 1 | only(value = false) => 0"
    )

    root = cast(DecisionDecompose, compiled.root)
    assert isinstance(root.constructor, NominalConstructor)
    assert isinstance(root.child, DecisionSwitch)
    assert root.demanded_occurrences == (root.children[0].id,)
    validate_compiled_case(compiled)


def test_irrefutable_leaf_finalizes_binder_and_has_no_issues() -> None:
    _, case, compiled = _compile("let value = 1\ncase value of | _ as captured => captured")

    assert isinstance(compiled.root, DecisionLeaf)
    assert compiled.root.action_id == case.branches[0].node_id
    assert compiled.root.binder_assignments[0].occurrence == compiled.normalized.root.id
    assert compiled.root.free_occurrences == (compiled.normalized.root.id,)
    assert compiled.reachable_action_ids == (case.branches[0].node_id,)
    assert compiled.issues == ()
    assert compiled.site_node_id == case.node_id
    assert compiled.source.actions == compiled.normalized.source.actions


def test_boolean_switch_is_complete_and_has_signature_order() -> None:
    _, case, compiled = _compile("let value = false\ncase value of | true => 1 | false => 0")

    assert isinstance(compiled.root, DecisionSwitch)
    assert [branch.constructor for branch in compiled.root.keyed_children] == [
        BoolConstructor(False),
        BoolConstructor(True),
    ]
    assert compiled.root.default is None
    assert compiled.issues == ()
    assert compiled.reachable_action_ids == tuple(branch.node_id for branch in case.branches)


def test_nested_missing_witness_is_structured_from_the_first_failure_path() -> None:
    _, case, compiled = _compile(
        "enum Box\n"
        "  | box(flag: bool)\n"
        "  | empty\n"
        "let value: Box = box(flag = false)\n"
        "case value of | box(flag = false) => 1 | empty => 0"
    )

    assert len(compiled.issues) == 1
    issue = compiled.issues[0]
    assert isinstance(issue, NonExhaustiveIssue)
    assert issue.site_node_id == case.node_id
    assert issue.span == case.span
    assert isinstance(issue.witness, ConstructorWitness)
    assert issue.witness.constructor[2] == "box"
    assert issue.witness.fields[0].name == "flag"
    assert issue.witness.fields[0].witness == BoolWitness(True)
    assert "box" in _render(issue.witness)


def test_nested_enum_and_boolean_signatures_can_be_exhaustive_without_default() -> None:
    _, _, compiled = _compile(
        "enum Box\n"
        "  | box(flag: bool)\n"
        "  | empty\n"
        "let value: Box = empty\n"
        "case value of\n"
        "  | box(flag = false) => 0\n"
        "  | box(flag = true) => 1\n"
        "  | empty => 2\n"
    )

    assert compiled.issues == ()
    assert not _has_fail(compiled.root)


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("let value = 1\ncase value of | 1 => 1 | 2 => 2", LiteralKind.NUMERIC),
        ('let value = "x"\ncase value of | "x" => 1', LiteralKind.TEXT),
    ],
)
def test_open_domains_require_catch_all_with_symbolic_complement(
    source: str, kind: LiteralKind
) -> None:
    _, _, compiled = _compile(source)

    issue = compiled.issues[0]
    assert isinstance(issue, NonExhaustiveIssue)
    assert isinstance(issue.witness, OpenComplementWitness)
    assert [constructor.kind for constructor in issue.witness.excluded] == [kind] * len(
        issue.witness.excluded
    )
    assert _render(issue.witness) == "_"
    assert "other than" in _remainders(issue.witness)[0]


def test_every_arm_on_a_bottom_scrutinee_is_redundant() -> None:
    _, case, compiled = _compile(
        "exception E extends Exception\n"
        "  code: int\n"
        'case (raise E(message = "x", code = 1)) of | _ => 1 | _ as value => 2'
    )

    assert not any(isinstance(issue, NonExhaustiveIssue) for issue in compiled.issues)
    redundant = [issue for issue in compiled.issues if isinstance(issue, RedundantArmIssue)]
    assert [issue.action_id for issue in redundant] == [branch.node_id for branch in case.branches]


def test_duplicate_subsumed_and_uninhabited_arms_are_each_redundant() -> None:
    _, case, compiled = _compile(
        "let value: int = 1\ncase value of | 1 => 1 | 1.0 => 2 | _ => 3 | 1.5 => 4"
    )

    redundant = [issue for issue in compiled.issues if isinstance(issue, RedundantArmIssue)]
    assert [issue.action_id for issue in redundant] == [
        case.branches[1].node_id,
        case.branches[3].node_id,
    ]
    assert [issue.span for issue in redundant] == [
        case.branches[1].pattern.span,
        case.branches[3].pattern.span,
    ]
    assert not any(isinstance(issue, NonExhaustiveIssue) for issue in compiled.issues)


def test_partially_overlapping_arm_remains_reachable() -> None:
    _, case, compiled = _compile(
        "enum Pair\n"
        "  | pair(left: bool, right: bool)\n"
        "let value = pair(left = false, right = false)\n"
        "case value of\n"
        "  | pair(left = false) => 1\n"
        "  | pair(right = false) => 2\n"
        "  | _ => 3\n"
    )

    assert compiled.issues == ()
    assert compiled.reachable_action_ids == tuple(branch.node_id for branch in case.branches)


def test_binder_in_specialized_default_row_targets_the_dominated_child_occurrence() -> None:
    _, case, compiled = _compile(
        "enum Box\n"
        "  | box(flag: bool)\n"
        "let value = box(flag = false)\n"
        "case value of | box(flag = false) => false | box(flag = _ as captured) => captured"
    )
    root = cast(DecisionDecompose, compiled.root)
    nested = cast(DecisionSwitch, root.child)
    fallback = cast(DecisionLeaf, nested.default)
    assignment = fallback.binder_assignments[0]

    assert fallback.action_id == case.branches[1].node_id
    assert assignment.occurrence != compiled.normalized.root.id
    assert isinstance(
        next(
            occurrence.provenance
            for occurrence in compiled.occurrences
            if occurrence.id == assignment.occurrence
        ),
        FieldOccurrenceProvenance,
    )


def test_multiple_issues_are_sorted_by_primary_source_span() -> None:
    _, case, compiled = _compile("let value = false\ncase value of | false => 1 | false => 2")

    assert [type(issue) for issue in compiled.issues] == [
        NonExhaustiveIssue,
        RedundantArmIssue,
    ]
    assert cast(RedundantArmIssue, compiled.issues[1]).action_id == case.branches[1].node_id


def test_qba_reordering_preserves_source_priority_for_every_pair_value() -> None:
    checked, case, compiled = _compile(
        "enum Pair\n"
        "  | pair(left: bool, right: bool)\n"
        "let value = pair(left = false, right = false)\n"
        "case value of\n"
        "  | pair(right = false) => 1\n"
        "  | pair(left = false) => 2\n"
        "  | _ => 3\n"
    )
    root = cast(DecisionDecompose, compiled.root)
    pair = cast(NominalConstructor, root.constructor)

    for left, right in itertools.product((False, True), repeat=2):
        value = RecordValue(
            nominal=NominalId(pair.record_type.decl_id),
            fields={"left": BoolValue(left), "right": BoolValue(right)},
        )
        assert _decision_action(compiled, value) == reference_action(case, checked, value)


def test_decision_oracle_distinguishes_same_named_enum_members() -> None:
    """A same-named variant from another enum must take the fallback branch."""
    _, _, compiled = _compile(
        "enum Left\n  | same(payload: bool)\n  | other\n"
        "enum Right\n  | same(payload: bool)\n  | other\n"
        "enum Pair\n  | pair(left: Left, right: Right)\n"
        "let value = pair(left = Left::same(payload = false), "
        "right = Right::same(payload = false))\n"
        "case value of\n"
        "  | pair(left = Left::same(payload = false), right = Right::same(payload = false)) => 1\n"
        "  | _ => 2\n"
    )
    root = cast(DecisionDecompose, compiled.root)
    pair = cast(NominalConstructor, root.constructor)
    pair_type = cast(EnumType, compiled.normalized.root.type)
    right_type = cast(EnumType, pair.fields[1].type)
    foreign_left = RecordValue(
        nominal=NominalId(right_type.decl_id),
        fields={"payload": BoolValue(False)},
    )
    subject = RecordValue(
        nominal=NominalId(pair_type.decl_id),
        fields={
            "left": foreign_left,
            "right": RecordValue(
                nominal=NominalId(right_type.decl_id),
                fields={"payload": BoolValue(False)},
            ),
        },
    )

    assert _decision_action(compiled, subject) == compiled.normalized.rows[1].action_id


_FINITE_ROW_PATTERNS = (
    "pair(left = false, right = false)",
    "pair(left = false)",
    "pair(right = true)",
    "pair(left = true, right = true)",
    "_",
)

_FINITE_DECLARATIONS = (
    "enum Pair\n  | pair(left: bool, right: bool)\n"
    "let value: Pair = pair(left = false, right = false)\n"
)


@pytest.mark.parametrize("leading_row", range(len(_FINITE_ROW_PATTERNS)))
def test_generated_finite_matrices_match_reference_reachability_and_failure(
    leading_row: int,
) -> None:
    """Check every three-row matrix over the pattern alphabet against the oracle.

    The parameter partitions the full ``len(_FINITE_ROW_PATTERNS) ** 3``
    product by its first row, so the parameters together still cover the whole
    product while each one stays bounded.
    """
    matrices = [
        [_FINITE_ROW_PATTERNS[index] for index in (leading_row, *rest)]
        for rest in itertools.product(range(len(_FINITE_ROW_PATTERNS)), repeat=2)
    ]
    checked, compiled_cases = _compiled_cases(_matrix_batch_source(_FINITE_DECLARATIONS, matrices))

    assert len(compiled_cases) == len(matrices)
    for case, compiled in compiled_cases:
        pair_type = cast(EnumType, compiled.normalized.root.type)
        pair_nominal = NominalId(
            compiled.normalized.type_table.enum_member_names(pair_type)["pair"].decl_id
        )
        expected_actions: set[int] = set()
        unmatched = False
        for left, right in itertools.product((False, True), repeat=2):
            value = RecordValue(
                nominal=pair_nominal,
                fields={"left": BoolValue(left), "right": BoolValue(right)},
            )
            expected = reference_action(case, checked, value)
            actual = _decision_action(compiled, value)
            assert actual == expected
            unmatched |= expected is None
            if expected is not None:
                expected_actions.add(expected)
        assert set(compiled.reachable_action_ids) == expected_actions
        assert _has_fail(compiled.root) is unmatched


_NESTED_ROW_PATTERNS = (
    "pair(left = zero, right = zero)",
    "pair(left = zero)",
    "pair(right = one)",
    "pair(left = one, right = one)",
    "pair(left = left)",
    "pair(right = right)",
    "missing",
    "_",
)

# Three-row matrices that pair rows alone cannot express: a nested column that
# stays live past two tests, a wildcard tail after a nullary row, and a
# binder-only row followed by a complementary binder-only row.
_NESTED_THREE_ROW_INDICES = (
    (0, 2, 7),
    (1, 2, 7),
    (2, 1, 7),
    (1, 3, 6),
    (4, 5, 6),
    (0, 0, 7),
    (7, 0, 6),
)

_NESTED_DECLARATIONS = (
    "enum Bit\n  | zero\n  | one\n"
    "enum Subject\n"
    "  | pair(left: Bit, right: Bit)\n"
    "  | missing\n"
    "let value: Subject = missing\n"
)


@pytest.mark.parametrize("leading_row", range(len(_NESTED_ROW_PATTERNS)))
def test_generated_nested_multi_column_matrices_match_the_reference(leading_row: int) -> None:
    """Check nested two-column matrices against the oracle, grouped by first row.

    The parameter partitions both generated families — every two-row matrix
    over the pattern alphabet and the explicit three-row matrices — by their
    first row, so the parameters together still cover both families in full.
    """
    generated_indices = (
        *((leading_row, second) for second in range(len(_NESTED_ROW_PATTERNS))),
        *(indices for indices in _NESTED_THREE_ROW_INDICES if indices[0] == leading_row),
    )
    matrices = [[_NESTED_ROW_PATTERNS[index] for index in indices] for indices in generated_indices]
    checked, compiled_cases = _compiled_cases(_matrix_batch_source(_NESTED_DECLARATIONS, matrices))

    assert len(compiled_cases) == len(matrices)
    for case, compiled in compiled_cases:
        pair_type = cast(EnumType, compiled.normalized.root.type)
        pair_constructor = cast(
            NominalConstructor,
            cast(
                ClosedSignature, signature_for_type(pair_type, checked.type_env.type_table)
            ).constructors[0],
        )
        bit_type = cast(EnumType, pair_constructor.fields[0].type)
        values: tuple[Value, ...] = (
            *(
                _nested_pair_value(pair_type, bit_type, left, right, checked.type_env.type_table)
                for left, right in itertools.product(("zero", "one"), repeat=2)
            ),
            RecordValue(
                nominal=NominalId(
                    checked.type_env.type_table.enum_member_names(pair_type)["missing"].decl_id
                ),
                fields={},
            ),
        )
        expected_actions: set[int] = set()
        unmatched = False
        for value in values:
            expected = reference_action(case, checked, value)
            assert _decision_action(compiled, value) == expected
            unmatched |= expected is None
            if expected is not None:
                expected_actions.add(expected)
        assert set(compiled.reachable_action_ids) == expected_actions
        assert _has_fail(compiled.root) is unmatched
        validate_decision_dag(compiled.root)


@pytest.mark.parametrize(
    ("size", "unique_nodes", "decision_references", "paths"),
    [(2, 10, 12, 8), (3, 13, 16, 16), (4, 16, 20, 32)],
)
def test_paper_diagonal_matrices_have_stable_structural_counts(
    size: int,
    unique_nodes: int,
    decision_references: int,
    paths: int,
) -> None:
    _, _, compiled = _compile(_diagonal_source(size, exhaustive=True))

    assert _decision_references(compiled.root) == (unique_nodes, decision_references)
    assert len(_path_test_counts(compiled.root)) == paths
    assert unique_nodes < decision_references
    validate_decision_dag(compiled.root)


def test_compiled_decisions_are_acyclic_single_test_paths_and_locally_shared() -> None:
    _, _, compiled = _compile(
        "enum Pair\n"
        "  | pair(left: bool, right: bool)\n"
        "let value = pair(left = false, right = false)\n"
        "case value of | pair(left = false, right = false) => 1 | _ => 2"
    )

    validate_decision_dag(compiled.root)
    unique, references = _decision_references(compiled.root)
    assert (unique, references) == (5, 6)
    assert _path_test_counts(compiled.root) == (2, 2, 1)
    repeated: Counter[int] = Counter()

    def collect(decision: Decision) -> None:
        repeated[id(decision)] += 1
        if isinstance(decision, DecisionDecompose):
            collect(decision.child)
        elif isinstance(decision, DecisionSwitch):
            for branch in decision.keyed_children:
                collect(branch.decision)
            if decision.default is not None:
                collect(decision.default)

    collect(compiled.root)
    assert max(repeated.values()) > 1
    assert unique < references
    root = cast(DecisionDecompose, compiled.root)
    left = cast(DecisionSwitch, root.child)
    right = cast(DecisionSwitch, left.keyed_children[0].decision)
    assert right.default is left.default


def test_large_paper_diagonal_matrix_validates_shared_dag_without_path_expansion() -> None:
    _, _, compiled = _compile(_diagonal_source(15, exhaustive=True))

    validate_decision_dag(compiled.root)


def test_wide_enum_match_does_not_rebuild_its_signature_per_matrix_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    original = TypeTable.enum_member_names

    def count_enum_member_names(self: TypeTable, handle: EnumType) -> Mapping[str, RecordType]:
        nonlocal calls
        calls += 1
        return original(self, handle)

    monkeypatch.setattr(TypeTable, "enum_member_names", count_enum_member_names)

    size = 20
    _compile(_wide_enum_source(size))

    assert calls < 7 * size**2


@pytest.mark.parametrize("exhaustive", [False, True])
def test_checking_a_case_with_exponentially_many_decision_paths_completes(
    exhaustive: bool,
) -> None:
    """The matched paths double with each row: a check following every one would never end."""
    result = run_inline_code(
        PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None),
        _diagonal_source(40, exhaustive=exhaustive),
        check_only=True,
    )

    assert result.ok is exhaustive
    assert [diagnostic.severity for diagnostic in result.diagnostics] == (
        [] if exhaustive else ["error"]
    )


def test_decisions_do_not_share_between_source_cases() -> None:
    _, _, first = _compile("let value = false\ncase value of | false => 0 | true => 1")
    _, _, second = _compile("let value = false\ncase value of | false => 0 | true => 1")

    assert first.root is not second.root
    assert isinstance(first.root, DecisionSwitch)
    assert isinstance(second.root, DecisionSwitch)
    assert first.root.keyed_children[0].decision is not second.root.keyed_children[0].decision


def test_validator_rejects_a_repeated_occurrence_test_on_one_path() -> None:
    _, _, compiled = _compile("let value = false\ncase value of | false => 0 | true => 1")
    root = cast(DecisionSwitch, compiled.root)
    invalid = DecisionSwitch(
        occurrence=root.occurrence,
        keyed_children=(type(root.keyed_children[0])(BoolConstructor(False), root),),
        default=None,
        free_occurrences=root.free_occurrences,
    )

    with pytest.raises(MatchCompileInvariantError, match="cycle|more than once"):
        validate_decision_dag(invalid)


def test_enum_witness_uses_wildcards_for_unconstrained_fields() -> None:
    _, _, compiled = _compile(
        "enum Pair\n"
        "  | pair(left: bool, right: bool)\n"
        "  | empty\n"
        "let value: Pair = empty\n"
        "case value of | empty => 0"
    )
    issue = cast(NonExhaustiveIssue, compiled.issues[0])
    witness = cast(ConstructorWitness, issue.witness)

    assert witness.constructor[2] == "pair"
    assert [field.witness for field in witness.fields] == [
        WildcardWitness(),
        WildcardWitness(),
    ]
    assert _render(witness) == "pair(left = _, right = _)"


@pytest.mark.parametrize(
    ("covered_pattern", "rendered"),
    [
        ("Left::item(value = _)", "Left::empty"),
        ("Left::empty", "Left::item(value = _)"),
    ],
)
def test_same_spelled_local_variants_use_scrutinee_directed_witnesses(
    covered_pattern: str, rendered: str
) -> None:
    _, _, compiled = _compile(
        "enum Left\n  | empty\n  | item(value: int)\n"
        "enum Right\n  | empty\n  | item(value: int)\n"
        "let value: Left = Left::empty\n"
        f"case value of | {covered_pattern} => 0"
    )
    issue = cast(NonExhaustiveIssue, compiled.issues[0])
    witness = cast(ConstructorWitness, issue.witness)

    assert _render(witness) == rendered.removeprefix("Left::")


def test_nested_same_spelled_variants_use_scrutinee_directed_witnesses() -> None:
    _, _, compiled = _compile(
        "enum LeftInner\n  | missing\n  | present\n"
        "enum RightInner\n  | missing\n  | present\n"
        "enum LeftOuter\n  | wrap(value: LeftInner)\n  | finished\n"
        "enum RightOuter\n  | wrap(value: RightInner)\n  | finished\n"
        "let value: LeftOuter = LeftOuter::wrap(value = LeftInner::present)\n"
        "case value of\n"
        "  | LeftOuter::wrap(value = LeftInner::present) => 1\n"
        "  | LeftOuter::finished => 0\n"
    )
    outer = cast(ConstructorWitness, cast(NonExhaustiveIssue, compiled.issues[0]).witness)

    assert _render(outer) == "wrap(value = missing)"


def test_hidden_imported_type_allows_irrefutable_case(
    tmp_path: Path,
) -> None:
    compiled = _compile_graph_case(
        tmp_path,
        {
            "library/remote": (
                "enum Remote\n  | empty\n  | item(value: int)\ndef make() -> Remote = empty\n"
            ),
            "entry": (
                "import library/remote::{make}\nlet value = make()\ncase value of | _ => 0\n"
            ),
        },
    )

    assert compiled.issues == ()

    unavailable = compile_match_site(replace(compiled.normalized, rows=()))
    issue = cast(NonExhaustiveIssue, unavailable.issues[0])
    assert isinstance(issue.witness, ConstructorWitness)


def test_imported_transformed_generic_alias_matches_concrete_enum_owner(
    tmp_path: Path,
) -> None:
    compiled = _compile_graph_case(
        tmp_path,
        {
            "library/remote": (
                "record Pair[A, B]\n  first: A\n  second: B\n"
                "enum Remote[T]\n  | empty\n  | item(value: T)\n"
                "type Flipped[A, B] = Remote[Pair[B, A]]\n"
                "def make() -> Remote[Pair[int, text]] = Remote::empty\n"
            ),
            "entry": (
                "import library/remote::{Flipped, make}\n"
                "let value = make()\n"
                "case value of | Flipped::empty => 0\n"
            ),
        },
    )
    witness = cast(ConstructorWitness, cast(NonExhaustiveIssue, compiled.issues[0]).witness)

    assert _render(witness) == "item(value = _)"


def test_imported_generic_alias_with_fixed_argument_matches_enum_owner(
    tmp_path: Path,
) -> None:
    compiled = _compile_graph_case(
        tmp_path,
        {
            "library/remote": (
                "record Pair[A, B]\n  first: A\n  second: B\n"
                "enum Remote[T]\n  | empty\n  | item(value: T)\n"
                "type Fixed[T] = Remote[Pair[T, int]]\n"
                "def make() -> Remote[Pair[text, int]] = Remote::empty\n"
            ),
            "entry": (
                "import library/remote::{Fixed, make}\n"
                "let value = make()\n"
                "case value of | Fixed::empty => 0\n"
            ),
        },
    )
    witness = cast(ConstructorWitness, cast(NonExhaustiveIssue, compiled.issues[0]).witness)

    assert _render(witness) == "item(value = _)"


def test_negative_alias_to_other_enum_is_not_selected_as_owner(tmp_path: Path) -> None:
    compiled = _compile_graph_case(
        tmp_path,
        {
            "library/remote": (
                "enum Remote\n  | empty\n  | item(value: int)\n"
                "enum Other\n  | empty\n  | item(value: int)\n"
                "type Wrong = Other\n"
                "def make() -> Remote = Remote::empty\n"
            ),
            "entry": (
                "import library/remote::{Wrong, make}\nlet value = make()\ncase value of | _ => 0\n"
            ),
        },
    )
    unavailable = compile_match_site(replace(compiled.normalized, rows=()))
    issue = cast(NonExhaustiveIssue, unavailable.issues[0])

    assert isinstance(issue.witness, ConstructorWitness)


def test_reexported_alias_chain_selects_its_target_enum(tmp_path: Path) -> None:
    compiled = _compile_graph_case(
        tmp_path,
        {
            "library/base": (
                "enum Remote\n  | empty\n  | item(value: int)\n"
                "type Alias = Remote\n"
                "type Chained = Alias\n"
            ),
            "library/facade": "export library/base::{Chained as Public}",
            "entry": (
                "import library/facade::{Public}\n"
                "let value: Public = Public::empty\n"
                "case value of | Public::empty => 0\n"
            ),
        },
    )
    witness = cast(ConstructorWitness, cast(NonExhaustiveIssue, compiled.issues[0]).witness)

    assert _render(witness) == "item(value = _)"


def test_nested_witness_selects_alias_for_each_concrete_instantiation(
    tmp_path: Path,
) -> None:
    compiled = _compile_graph_case(
        tmp_path,
        {
            "library/remote": (
                "enum Remote[T]\n  | empty\n  | item(value: T)\n"
                "type IntRemote = Remote[int]\n"
                "type TextRemote = Remote[text]\n"
                "enum Pair\n"
                "  | pair(left: Remote[int], right: Remote[text])\n"
                "def make() -> Pair = Pair::pair(\n"
                "  left = Remote::empty, right = Remote::empty\n"
                ")\n"
            ),
            "entry": (
                "import library/remote::{IntRemote, TextRemote, Pair as RemotePair, make}\n"
                "let value = make()\n"
                "case value of\n"
                "  | RemotePair::pair(left = IntRemote::empty, right = _) => 0\n"
                "  | RemotePair::pair(left = _, right = TextRemote::empty) => 1\n"
            ),
        },
    )
    witness = cast(ConstructorWitness, cast(NonExhaustiveIssue, compiled.issues[0]).witness)

    assert _render(witness) == "pair(left = item(value = _), right = item(value = _))"


def test_polymorphic_nested_instantiation_selects_generic_alias_template(
    tmp_path: Path,
) -> None:
    compiled = _compile_graph_case(
        tmp_path,
        {
            "library/perfect": (
                "enum Box[T]\n  | box(value: T)\n"
                "enum Perfect[T]\n"
                "  | end\n"
                "  | value(item: T)\n"
                "  | next(value: Perfect[Box[T]])\n"
                "type Root[T] = Perfect[T]\n"
                "type Nested[T] = Perfect[Box[T]]\n"
                "def make() -> Perfect[int] = Perfect::end\n"
            ),
            "entry": (
                "import library/perfect::{Nested as N, make}\n"
                "import library/perfect as p\n"
                "let value = make()\n"
                "case value of\n"
                "  | p::Root::end => 0\n"
                "  | p::Root::value(item = _) => 1\n"
                "  | p::Root::next(value = N::end) => 2\n"
            ),
        },
    )
    witness = cast(ConstructorWitness, cast(NonExhaustiveIssue, compiled.issues[0]).witness)

    assert _render(witness) == "next(value = value(item = _))"


def test_whole_generic_enum_domain_uses_first_declaration_order_constructor() -> None:
    _, case, compiled = _compile(
        "enum Box[T]\n"
        "  | filled(value: T)\n"
        "  | empty\n"
        "let value: Box[int] = filled(value = 1)\n"
        "case value of | filled(value = 1.5) => 0"
    )

    assert compiled.normalized.rows == ()
    assert [type(issue) for issue in compiled.issues] == [
        NonExhaustiveIssue,
        RedundantArmIssue,
    ]
    assert cast(RedundantArmIssue, compiled.issues[1]).action_id == case.branches[0].node_id
    witness = cast(NonExhaustiveIssue, compiled.issues[0]).witness
    assert isinstance(witness, ConstructorWitness)
    assert witness.constructor[2] == "filled"
    assert witness.fields == (WitnessField("value", WildcardWitness()),)
    assert _render(witness) == "filled(value = _)"


def test_polymorphic_recursive_enum_discovers_enum_in_growing_type_argument() -> None:
    _, _, compiled = _compile(
        "enum Box[T]\n"
        "  | box(value: T)\n"
        "enum Perfect[T]\n"
        "  | end\n"
        "  | value(item: T)\n"
        "  | next(value: Perfect[Box[T]])\n"
        "let subject: Perfect[int] = Perfect::end\n"
        "case subject of\n"
        "  | Perfect::end => 0\n"
        "  | Perfect::value(item = _) => 1\n"
        "  | Perfect::next(value = Perfect::end) => 2\n"
        "  | Perfect::next(\n"
        "      value = Perfect::value(item = Box::box(value = 0))\n"
        "    ) => 3\n"
    )
    issue = cast(NonExhaustiveIssue, compiled.issues[0])

    assert "box(value = _)" in _render(issue.witness)
    assert _remainders(issue.witness) == ("'value.item.value' is any 'int' value other than 0",)


def test_whole_boolean_domain_uses_first_signature_constructor() -> None:
    case, compiled = _compile_without_normalized_rows(
        "let value = false\ncase value of | true => 1"
    )

    assert [type(issue) for issue in compiled.issues] == [
        NonExhaustiveIssue,
        RedundantArmIssue,
    ]
    assert cast(RedundantArmIssue, compiled.issues[1]).action_id == case.branches[0].node_id
    witness = cast(NonExhaustiveIssue, compiled.issues[0]).witness
    assert witness == BoolWitness(False)
    assert _render(witness) == "false"


@pytest.mark.parametrize(
    ("source", "remainder"),
    [
        ("let value: int = 1\ncase value of | 1.5 => 0", "any 'int' value"),
        ("let value: decimal = 1.5\ncase value of | 1.5 => 0", "any 'decimal' value"),
        ('let value = "x"\ncase value of | "x" => 0', "any 'text' value"),
        ("let value: json = null\ncase value of | null => 0", "any 'json' value"),
    ],
)
def test_whole_open_domain_uses_empty_exclusion_complement(source: str, remainder: str) -> None:
    case, compiled = _compile_without_normalized_rows(source)

    assert [type(issue) for issue in compiled.issues] == [
        NonExhaustiveIssue,
        RedundantArmIssue,
    ]
    assert cast(RedundantArmIssue, compiled.issues[1]).action_id == case.branches[0].node_id
    witness = cast(NonExhaustiveIssue, compiled.issues[0]).witness
    assert witness == OpenComplementWitness(compiled.normalized.root.type, ())
    assert _render(witness) == "_"
    assert _remainders(witness) == (remainder,)


@pytest.mark.parametrize(
    "source",
    [
        "let value: int = 1\ncase value of | 1 => 0 | 2 => 0",
        "let value: decimal = 1.5\ncase value of | 1.5 => 0",
        'let value = "x"\ncase value of | "x" => 0',
        "let value: json = null\ncase value of | null => 0",
        "record Box\n  value: int\nlet value = Box(value = 1)\ncase value of | Box(value = 1) => 0",
    ],
)
def test_an_open_remainder_witness_is_a_pattern_completing_its_case(source: str) -> None:
    _, _, compiled = _compile(source)
    (issue,) = compiled.issues
    assert isinstance(issue, NonExhaustiveIssue)

    _, _, completed = _compile(f"{source} | {_render(issue.witness)} => 9")

    assert completed.issues == ()


def test_nested_failure_path_can_contain_a_concrete_literal_witness() -> None:
    _, _, compiled = _compile(
        "enum Packet\n"
        "  | packet(code: int, flag: bool)\n"
        "let value = packet(code = 1, flag = false)\n"
        "case value of | packet(code = 1, flag = false) => 0"
    )
    issue = cast(NonExhaustiveIssue, compiled.issues[0])
    witness = cast(ConstructorWitness, issue.witness)

    assert witness.fields[0].witness == LiteralWitness(LiteralKind.NUMERIC, decimal.Decimal("1"))
    assert "1" in _render(witness)


def test_witness_renderer_covers_atomic_and_empty_complement_forms() -> None:
    _, _, compiled = _compile("let value: json = null\ncase value of | null => 0")
    issue = cast(NonExhaustiveIssue, compiled.issues[0])
    assert "null" in _remainders(issue.witness)[0]
    assert _render(WildcardWitness()) == "_"
    assert _render(BoolWitness(False)) == "false"
    assert _render(LiteralWitness(LiteralKind.TEXT, "x")) == '"x"'
    assert _render(LiteralWitness(LiteralKind.TEXT, "\x1b")) == '"\\u001b"'
    assert _render(LiteralWitness(LiteralKind.TEXT, "%{name}")) == '"\\%{name}"'
    assert _render(LiteralWitness(LiteralKind.TEXT, "\\%{name}")) == '"\\\\\\%{name}"'
    assert _render(LiteralWitness(LiteralKind.NUMERIC, decimal.Decimal("1E-7"))) == "0.0000001"
    empty_enum = ConstructorWitness((STD_PRELUDE_ID, (), "empty"), 0, ())
    assert _render(empty_enum) == "empty"
    empty_complement = OpenComplementWitness(IntType(), ())
    assert _render(empty_complement) == "_"
    assert _remainders(empty_complement) == ("any 'int' value",)
    unspelled = ConstructorWitness(
        (STD_PRELUDE_ID, (), "box"), 0, (WitnessField("value", empty_complement),)
    )
    assert open_remainders(unspelled, lambda _decl, _node: None) == ()


def test_leaf_free_interface_deduplicates_an_occurrence() -> None:
    _, _, compiled = _compile("let value = 1\ncase value of | _ as captured => captured")
    leaf = cast(DecisionLeaf, compiled.root)
    first = leaf.binder_assignments[0]
    duplicate_occurrence = replace(
        first,
        binder=replace(first.binder, node_id=first.binder.node_id + 1),
    )

    assert DecisionLeaf(leaf.action_id, (first, duplicate_occurrence)).free_occurrences == (
        first.occurrence,
    )


def test_normalization_uses_checked_pattern_metadata_without_scope_provenance() -> None:
    checked, case, _ = _compile(
        "enum Choice\n  | empty\nlet value: Choice = Choice::empty\ncase value of | _ => 0\n"
    )
    normalize_case(case, checked)


def test_validator_rejects_each_malformed_switch_shape_and_cycles() -> None:
    _, _, compiled = _compile("let value = false\ncase value of | false => 0 | true => 1")
    root = cast(DecisionSwitch, compiled.root)
    occurrence = root.occurrence
    leaf = root.keyed_children[0].decision
    false_branch = DecisionBranch(BoolConstructor(False), leaf)

    malformed = (
        (
            DecisionSwitch(occurrence, (), None, (occurrence.id,)),
            "non-empty",
        ),
        (
            DecisionSwitch(
                occurrence,
                (false_branch, false_branch),
                None,
                (occurrence.id,),
            ),
            "unique",
        ),
        (
            DecisionSwitch(
                occurrence,
                (false_branch,),
                None,
                (occurrence.id, occurrence.id),
            ),
            "duplicates",
        ),
        (DecisionSwitch(occurrence, (false_branch,), None, ()), "omits"),
    )
    for decision, message in malformed:
        with pytest.raises(MatchCompileInvariantError, match=message):
            validate_decision_dag(decision)

    cyclic = DecisionSwitch(
        occurrence,
        (false_branch,),
        None,
        (occurrence.id,),
    )
    object.__setattr__(
        cyclic,
        "keyed_children",
        (DecisionBranch(BoolConstructor(False), cyclic),),
    )
    with pytest.raises(MatchCompileInvariantError, match="cycle"):
        validate_decision_dag(cyclic)
