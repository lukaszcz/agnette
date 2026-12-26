"""Instance declarations: their programs, their reuse, and the conditions on their heads."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import artifact_cache
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.semantics.instances import (
    first_paterson_violation,
    heads_equivalent,
    heads_overlap,
)
from agnette.agl.semantics.type_table import ConstraintSpec
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
    DictType,
    FunctionType,
    IntType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
)
from tests._agl_helpers import agl_roots, run_inline_code
from tests.agl.ir_harness import age_file, write_module_file

_LIB = """\
trait Display[A]
  def display(x: A) -> text

record Box[T]
  value: T

instance Display[int]
  def display(x) = "int"

instance[A]{Display[A]} Display[array[A]]
  def display(x) = "array of " ++ display(x[0])

instance display-box[B]{b: Display[B]}: Display[Box[B]]
  def display(x) = "box of " ++ b.display(x.value)

instance def display-text: Display[text] = Display(display = fn(x: text) => "text")

scope Kit
  instance Display[bool]
    def display(x) = "bool"
end Kit
"""
_MIDDLE = """\
import lib::*
record Tag
instance Display[Tag]
  def display(x) = "tag beside " ++ display(1)
"""


def _driver() -> PipelineDriver:
    return PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)


def test_every_instance_of_a_library_applies_in_each_program_importing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Whether the library is checked afresh, kept in memory, or read back from the disk cache."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "root"
    for name, source in (("lib", _LIB), ("middle", _MIDDLE)):
        age_file(write_module_file(root, name, source))  # only a settled file is cached on disk
    shown = {
        "1": "int",
        "[true]": "array of bool",
        'Box(["a"])': "box of array of text",
        "Tag()": "tag beside int",
    }

    def run(first: str) -> None:
        calls = "\n".join(f"print(display({value}))" for value in (first, *shown))
        source = f"import lib::*\nimport middle::*\n{calls}\n"
        result = run_inline_code(_driver(), source, roots=agl_roots(root))
        assert result.ok, result.diagnostics
        assert capsys.readouterr().out.splitlines() == [shown[first], *shown.values()]

    artifact_cache.clear_retained_artifacts()
    run("1")
    run("[true]")
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    run("Tag()")


@pytest.mark.parametrize(("head", "accepted"), [("int", True), ("text", False)])
def test_a_reference_to_a_named_instance_is_typed_by_its_head(
    head: str, accepted: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    source = f"""\
trait Display[A]
  def display(x: A) -> text
instance display-int: Display[int]
  def display(x) = "int"
def inferred() = display-int
let instance-value: Display[{head}] = inferred()
print(instance-value.display(3))
"""
    result = run_inline_code(_driver(), source)

    assert result.ok is accepted
    if accepted:
        assert capsys.readouterr().out == "int\n"
    else:
        assert [diagnostic.line for diagnostic in result.diagnostics] == [6]


# --- Paterson conditions and overlap over trait applications ---


def _show_of(*args: Type) -> TraitType:
    return TraitType("Show", args, decl_id=1)


def _cmp_of(*args: Type) -> TraitType:
    return TraitType("Cmp", args, decl_id=2)


_A, _B = TypeVarType("A"), TypeVarType("B")


def _context(*traits: TraitType) -> tuple[ConstraintSpec, ...]:
    return tuple(ConstraintSpec(trait) for trait in traits)


def test_a_smaller_context_satisfies_the_paterson_conditions() -> None:
    head = _show_of(ArrayType(_A))
    assert first_paterson_violation(head, _context(_show_of(_A))) is None
    assert first_paterson_violation(head, ()) is None


def test_a_context_that_is_not_smaller_is_a_size_violation() -> None:
    head = _show_of(ArrayType(_A))
    violation = first_paterson_violation(head, _context(_show_of(_A), _show_of(ArrayType(_A))))
    assert violation is not None
    assert (violation.entry, violation.variable) == (1, None)


def test_a_variable_more_frequent_than_in_the_head_is_an_occurrence_violation() -> None:
    head = _show_of(DictType(_A, IntType()))
    violation = first_paterson_violation(head, _context(_cmp_of(_A, _A)))
    assert violation is not None
    assert (violation.entry, violation.variable) == (0, "A")


@pytest.mark.parametrize(
    ("left", "right", "overlap"),
    [
        (_show_of(ArrayType(_A)), _show_of(ArrayType(IntType())), True),
        (_show_of(_A), _show_of(TextType()), True),
        (_show_of(ArrayType(_A)), _show_of(ArrayType(_A)), True),
        (_show_of(ArrayType(IntType())), _show_of(ArrayType(TextType())), False),
        (_show_of(ArrayType(_A)), _show_of(DictType(_A, _B)), False),
        (_show_of(ArrayType(_A)), _show_of(BoolType()), False),
        (_show_of(DictType(_A, _A)), _show_of(DictType(IntType(), TextType())), False),
        (_cmp_of(_A, ArrayType(_A)), _cmp_of(_B, _B), False),
        (_cmp_of(_A, _B), _cmp_of(_B, _A), True),
        (
            _show_of(FunctionType((_A,), _A)),
            _show_of(FunctionType((IntType(),), TextType())),
            False,
        ),
    ],
)
def test_heads_overlap_when_their_variables_can_be_chosen_to_make_them_equal(
    left: TraitType, right: TraitType, overlap: bool
) -> None:
    assert heads_overlap(left, right) is overlap
    assert heads_overlap(right, left) is overlap


@pytest.mark.parametrize(
    ("left", "left_params", "right", "right_params", "equivalent"),
    [
        (_show_of(ArrayType(_A)), ("A",), _show_of(ArrayType(_B)), ("B",), True),
        (_show_of(ArrayType(IntType())), (), _show_of(ArrayType(IntType())), (), True),
        (_show_of(ArrayType(_A)), ("A",), _show_of(ArrayType(IntType())), (), False),
        (_show_of(ArrayType(IntType())), (), _show_of(ArrayType(_A)), ("A",), False),
        (_cmp_of(_A, _A), ("A",), _cmp_of(_A, _B), ("A", "B"), False),
        (_cmp_of(_A, _B), ("A", "B"), _cmp_of(_B, _A), ("A", "B"), True),
    ],
)
def test_heads_are_equivalent_exactly_when_they_differ_only_in_parameter_names(
    left: TraitType,
    left_params: tuple[str, ...],
    right: TraitType,
    right_params: tuple[str, ...],
    equivalent: bool,
) -> None:
    assert heads_equivalent(left, left_params, right, right_params) is equivalent
    assert heads_equivalent(right, right_params, left, left_params) is equivalent
