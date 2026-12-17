"""AgL's invariant self-checks are optional and gated by a single flag.

The checks re-verify artifacts the compiler itself just produced — the
typechecker's own closed-output boundary, match compilation, the structural
validation of the lowered IR, and the extern registry's one-shape-per-nominal-
identity premise — and never change a result, so they are disabled in normal
execution.  The test suite enables them globally (see ``tests/conftest.py``);
these tests pin the gating contract and confirm the production path —
validation disabled — trusts the checker, the compiler, the lowerer, and the
registry without re-checking any of them.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.program import NominalDescriptor, NominalKind
from agnette.agl.ir.validate import InvalidIrError
from agnette.agl.lower import LinkImage, lower_program, lower_repl_program
from agnette.agl.lower.lowerer import _LinkState
from agnette.agl.matchcompile import MatchCompiledProgram
from agnette.agl.matchcompile.normalize import MatchCompileInvariantError
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.repl import ReplSession
from agnette.agl.runtime.externs import ExternRegistry
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.type_table import TypeDef, TypeTable
from agnette.agl.semantics.types import InferenceVarType
from agnette.agl.semantics.values import IntValue
from agnette.agl.typecheck.env import assert_checked_module_closed
from agnette.agm.cli_support.args import ExecArgs
from agnette.agm.commands import exec_program as exec_command
from tests.agl.ir_harness import (
    _compiled_inline_program,
)
from tests.agl.match_reference import case_sites
from tests.agl.module_graph import resolve_and_check_inline_entry

_SOURCE = "let x = 1\nx"

# A case that specializes a constructor column, so compiling it drives every
# pattern-matrix operation that carries an optional self-check.
_MATCH_SOURCE = (
    "enum Pair\n"
    "  | pair(left: bool, right: bool)\n"
    "  | empty\n"
    "let subject: Pair = pair(left = false, right = true)\n"
    "case subject of\n"
    "  | pair(left = false, right = _) => 1\n"
    "  | pair(left = true, right = false) => 2\n"
    "  | _ => 3\n"
)


class _SwallowingSymbols(dict):
    """A symbol table that silently discards every write.

    ``lower_program`` builds its final ``ExecutableProgram.symbols`` straight
    from the shared ``_LinkState.symbols`` it links into, so swapping that
    dict for one that never actually stores anything reproduces "every
    lowering emits IR whose loads dangle off an empty symbol table" without
    reaching into ``_Lowerer`` internals.
    """

    def __setitem__(self, key: object, value: object) -> None:
        pass


def _broken_link() -> _LinkState:
    link = _LinkState()
    link.symbols = _SwallowingSymbols()
    return link


def test_optional_self_checks_are_enabled_for_the_suite() -> None:
    assert self_validation_enabled() is True


# Drives every optional check down its production branch: match compilation and
# its artifact boundaries, generic and first-class generic extern inference,
# descriptors, and lowering.
_PRODUCTION_PROGRAM = (
    "enum Pair\n"
    "  | pair(left: bool, right: bool)\n"
    "  | empty\n"
    "\n"
    "extern def identity[T](value: T) -> T\n"
    "\n"
    "def same[T](value: T) -> T = value\n"
    "\n"
    "program def main() -> unit =\n"
    "  let subject: Pair = pair(left = false, right = true)\n"
    "  let chosen = case subject of\n"
    "    | pair(left = false, right = _) => 1\n"
    "    | pair(left = true, right = false) => 2\n"
    "    | _ => 3\n"
    "  let apply: (int) -> int = identity\n"
    '  print("%{chosen} %{same(2)} %{apply(3)}")\n'
)


def test_production_runs_trust_every_self_check(
    self_validation_disabled: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With the checks off, programs and REPL entries run exactly as validated ones do."""
    monkeypatch.chdir(tmp_path)
    entry = tmp_path / "production.agl"
    entry.write_text(_PRODUCTION_PROGRAM)
    entry.with_suffix(".py").write_text("def identity(value):\n    return value\n")

    exec_command.run(ExecArgs(file=str(entry), argument_tokens=["--no-trace"]))
    assert capsys.readouterr().out == "1 2 3\n"

    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    rejected = driver.run(
        "program def main() -> unit =\n  case true of\n    | true => ()\n", check_only=True
    )
    assert [diagnostic.line for diagnostic in rejected.diagnostics] == [2]

    session = ReplSession()
    for source in ("record Box\n  value: int", "let box = Box(value = 5)", _MATCH_SOURCE):
        assert session.eval_entry(source).ok
    assert session.eval_entry("record Box\n  other: int").ok
    assert session.eval_entry("box.value").value == IntValue(5)


def test_a_match_artifact_rejects_corruption_at_construction() -> None:
    """A match-compiled artifact validates itself once, where it is built."""
    compiled = _compiled_inline_program("case true of | true => 1 | false => 2")
    entry_sites = compiled.sites_by_module[ENTRY_ID]
    (case_id,) = tuple(case_sites(entry_sites))
    corrupt = dict(entry_sites)
    corrupt[case_id] = replace(case_sites(entry_sites)[case_id], reachable_action_ids=())

    with pytest.raises(MatchCompileInvariantError):
        MatchCompiledProgram(compiled.checked, {**compiled.sites_by_module, ENTRY_ID: corrupt})


def _broken_image() -> LinkImage:
    image = LinkImage()
    image._state = _broken_link()
    return image


def test_repl_entry_lowering_validates_ir_when_enabled() -> None:
    """With the flag on (the suite default), every REPL lowering is an IR invariant oracle."""
    with pytest.raises(InvalidIrError):
        lower_repl_program(
            _compiled_inline_program(_SOURCE, default_stdlib=False),
            image=_broken_image(),
            source_text=_SOURCE,
        )


def test_lowering_validates_ir_when_enabled() -> None:
    """With the flag on (the suite default), every lowering is an IR invariant oracle."""
    with pytest.raises(InvalidIrError):
        lower_program(
            _compiled_inline_program(_SOURCE, default_stdlib=False),
            _link=_broken_link(),
        )


# ---------------------------------------------------------------------------
# Typechecker self-checks: the closed-output boundary and its call sites
# ---------------------------------------------------------------------------


def test_enabled_validation_rejects_a_conflicting_typedef_re_registration() -> None:
    """With the flag on (the suite default), a genuinely conflicting redefinition is caught."""
    table = TypeTable()
    table.register(TypeDef(kind="record", name="Box", module_id=ENTRY_ID, decl_node_id=1))

    with pytest.raises(AssertionError):
        table.register(
            TypeDef(
                kind="record", name="Box", module_id=ENTRY_ID, type_params=("T",), decl_node_id=1
            )
        )


def test_enabled_validation_rejects_a_conflicting_set_nominals_re_registration() -> None:
    """With the flag on (the suite default), a genuinely conflicting re-registration is caught."""
    nominal = NominalId(8_100_002)
    registry = ExternRegistry()
    registry.set_nominals(
        {
            nominal: NominalDescriptor(
                nominal=nominal,
                module_id=ENTRY_ID,
                scope_path=(),
                declared_name="Box",
                kind=NominalKind.RECORD,
                fields=("value",),
                field_json_names=("value",),
            )
        },
    )

    with pytest.raises(AssertionError):
        registry.set_nominals(
            {
                nominal: NominalDescriptor(
                    nominal=nominal,
                    module_id=ENTRY_ID,
                    scope_path=(),
                    declared_name="Box",
                    kind=NominalKind.RECORD,
                    fields=("other",),
                    field_json_names=("other",),
                )
            },
        )


def test_enabled_validation_rejects_a_re_registration_whose_field_gains_a_different_type() -> None:
    """A field that itself changes runtime type (e.g. ``base`` gaining a parent) is still caught.

    Exercises the shape comparison's own type-mismatch branch directly,
    distinct from a same-typed-but-unequal field (covered above): this is
    what actually differs between one exception declaration and its
    ``extends`` clause being edited.
    """
    nominal = NominalId(8_100_004)
    registry = ExternRegistry()
    registry.set_nominals(
        {
            nominal: NominalDescriptor(
                nominal=nominal,
                module_id=ENTRY_ID,
                scope_path=(),
                declared_name="Oops",
                kind=NominalKind.EXCEPTION,
                base=None,
            )
        },
    )

    with pytest.raises(AssertionError):
        registry.set_nominals(
            {
                nominal: NominalDescriptor(
                    nominal=nominal,
                    module_id=ENTRY_ID,
                    scope_path=(),
                    declared_name="Oops",
                    kind=NominalKind.EXCEPTION,
                    base=NominalId(1),
                )
            },
        )


def test_enabled_validation_rejects_a_re_registration_that_loses_a_field_default() -> None:
    """A relink that drops a genuine field default (not just its expression) is caught.

    ``_comparable_shape`` projects out each field default's lowered
    ``IrExpr`` (rebuilt, with renumbered ids, on every relink) but must keep
    *which* fields carry one: losing that from ``(None, expr)`` to
    ``(None, None)`` is a real shape change, distinct from the identical
    default expression simply being rebuilt with fresh ids.
    """
    from agnette.agl.ir.ids import SourceId
    from agnette.agl.ir.nodes import IrConstInt, Location

    loc = Location(source_id=SourceId(0), start_offset=0, end_offset=1, start_line=1, start_col=0)
    nominal = NominalId(8_100_005)
    registry = ExternRegistry()
    registry.set_nominals(
        {
            nominal: NominalDescriptor(
                nominal=nominal,
                module_id=ENTRY_ID,
                scope_path=(),
                declared_name="Point",
                kind=NominalKind.RECORD,
                fields=("x", "y"),
                field_defaults=(None, IrConstInt(loc, 0)),
                field_json_names=("x", "y"),
            )
        },
    )

    with pytest.raises(AssertionError):
        registry.set_nominals(
            {
                nominal: NominalDescriptor(
                    nominal=nominal,
                    module_id=ENTRY_ID,
                    scope_path=(),
                    declared_name="Point",
                    kind=NominalKind.RECORD,
                    fields=("x", "y"),
                    field_defaults=(None, None),
                    field_json_names=("x", "y"),
                )
            },
        )


def test_closed_output_covers_constructor_signatures() -> None:
    """A leaked inference variable in a recorded constructor signature is caught."""
    checked = resolve_and_check_inline_entry("record Box[T]\n  value: T\nBox(value = 1)\n")
    (node_id, signature), *_ = checked.constructor_signatures.items()
    leaked = replace(
        checked,
        constructor_signatures={node_id: replace(signature, field_templates=(InferenceVarType(),))},
    )

    with pytest.raises(AssertionError):
        assert_checked_module_closed(leaked)


def test_closed_output_covers_explicit_builtin_targets() -> None:
    """A leaked inference variable in ``explicit_builtin_targets`` is caught like any sibling.

    ``explicit_builtin_targets`` is the side table for an explicit ``::[T]``
    type argument on a builtin call (``print``, ``ask``, ``exec``, ...); it must
    be walked by the closed-output boundary exactly like every other
    type-bearing side table.
    """
    checked = resolve_and_check_inline_entry(_SOURCE)
    leaked = replace(checked, explicit_builtin_targets={-1: InferenceVarType()})

    with pytest.raises(AssertionError):
        assert_checked_module_closed(leaked)
