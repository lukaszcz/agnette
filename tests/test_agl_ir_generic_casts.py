"""Generic casts: hidden type terms in the IR, their validation, and reuse across programs."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from agnette.agl import artifact_cache
from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.nodes import IrGenericCast, IrTypeTerm
from agnette.agl.ir.program import ValueDescriptors
from agnette.agl.ir.type_terms import NominalTerm, ParamTerm
from agnette.agl.ir.validate import InvalidIrError, validate_ir
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.repl.session import ReplSession
from agnette.agl.runtime.boundary import BoundaryViolation, encode_boundary_value
from agnette.agl.runtime.render import AglNonDataValue, render_value
from agnette.agl.runtime.serialize import WalkTags, value_to_json_obj, value_to_trace_json_obj
from agnette.agl.semantics.values import JsonValue, TypeTermValue
from tests._agl_helpers import agl_roots, repl_session_with_root, run_inline_code
from tests.agl.ir_harness import (
    evaluate_ir_output,
    evaluate_ir_raises,
    lower_ir,
    program_nodes,
)

_GENERIC = """\
def encoded[T](x: T) -> json = x as json

program def main() -> unit = print(encoded([1]))
"""


def test_functions_without_generic_casts_take_no_type_terms() -> None:
    program = lower_ir(
        "def first[T](xs: array[T]) -> T = xs[0]\n"
        "def shown[T](x: T) -> text = x as text\n"
        "def widened(x: Option::Some[int]) -> Option[int] = x as Option[int]\n"
        "program def main() -> unit =\n"
        "  print(first([1]) as json)\n"
        "  print(shown([1]))\n"
        "  print(widened(Option::Some(1)))\n"
    )

    assert not program_nodes(program, IrTypeTerm)
    assert not program_nodes(program, IrGenericCast)


@pytest.mark.parametrize(
    "term", [NominalTerm(NominalId(10_000)), ParamTerm(0)], ids=["unshaped", "missing-leaf"]
)
def test_type_terms_must_be_well_formed(term: NominalTerm | ParamTerm) -> None:
    program = lower_ir(_GENERIC)
    (node, *_) = program_nodes(program, IrTypeTerm)
    validate_ir(program, deep=True)
    object.__setattr__(node, "term", term)

    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_a_cast_between_types_differing_beside_shared_arguments_fails() -> None:
    declarations = (
        "record Triple[A, B, C]\n"
        "  first: A\n"
        "  second: B\n"
        "  third: C\n\n"
        "def retyped[A, B, C, D](x: Triple[A, B, B]) -> Triple[C, D, D] = x as Triple[C, D, D]\n\n"
        "let numbers = Triple(1, [1], [2])\n"
    )

    same = evaluate_ir_output(
        declarations + "print(retyped::[int, array[int], int, array[int]](numbers).first)"
    )
    error = evaluate_ir_raises(
        declarations + "print(retyped::[int, array[int], text, array[int]](numbers).first)"
    )

    assert same == "1\n"
    assert error.type_name == "CastError"


def test_shaped_nominals_must_have_facts() -> None:
    program = lower_ir(_GENERIC)

    with pytest.raises(InvalidIrError):
        validate_ir(replace(program, nominal_facts={}), deep=True)


def test_type_terms_are_not_data() -> None:
    term = TypeTermValue(ParamTerm(0), ParamTerm(0))
    descriptors = ValueDescriptors(nominals={}, functions={}, exception_field_encodes={})

    with pytest.raises(AglNonDataValue):
        render_value(term, descriptors)
    with pytest.raises(AglNonDataValue):
        value_to_json_obj(term, tags=WalkTags(member_tags={}, field_names={}))
    with pytest.raises(BoundaryViolation):
        encode_boundary_value(term, descriptors)
    traced = value_to_trace_json_obj(term, descriptors, NO_BUILTIN_DECLARATIONS)
    assert isinstance(traced, str)


def test_later_repl_entries_cast_through_an_earlier_generic_function() -> None:
    session = ReplSession()
    for entry in (
        "def encoded[T](x: Option[T]) -> json = x as json",
        "record Point\n  x: int",
        "type Spot = Point",
    ):
        assert session.eval_entry(entry).ok

    result = session.eval_entry("encoded::[Spot](Some(Point(x = 1)))")

    assert result.ok, result.diagnostics
    assert isinstance(result.value, JsonValue)
    assert result.value.raw == {"$case": "Some", "value": {"x": 1}}


_LIBRARY = """\
exception Problem extends Exception
  code: int

def encoded[T](x: array[T]) -> json = x as json

def encode-problem() -> unit =
  try
    print(encoded([Problem(message = "m", code = 1)]))
  catch CastError as e =>
    print("no json form")
"""
_OPAQUE_DESCENDANT = "exception Opaque extends Problem\n  run: () -> int\n"


def test_a_later_repl_import_changes_what_has_a_json_form(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "lib.agl").write_text(_LIBRARY)
    (tmp_path / "more.agl").write_text("import lib::*\n" + _OPAQUE_DESCENDANT)
    session = repl_session_with_root(tmp_path)
    for entry in ("import lib::*", "encode-problem()", "import more", "encode-problem()"):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics

    first, second = capsys.readouterr().out.split("}]\n")
    assert '"code": 1' in first
    assert second == "no json form\n"


def test_programs_sharing_a_cache_see_their_own_descendants(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "lib.agl").write_text(_LIBRARY)
    roots = agl_roots(tmp_path)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    plain = "import lib::*\nencode-problem()\n"
    opaque = "import lib::*\n" + _OPAQUE_DESCENDANT + "encode-problem()\n"
    outputs: list[str] = []
    for source in (plain, opaque, plain):
        result = run_inline_code(runtime, source, roots=roots)
        assert result.ok, result.diagnostics
        outputs.append(capsys.readouterr().out)
        artifact_cache.clear_retained_artifacts()  # the next run reads the disk cache

    assert outputs[1] == "no json form\n"
    assert outputs[0] == outputs[2] != outputs[1]
