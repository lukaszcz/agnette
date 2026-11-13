"""REPL diagnostics spell a superseded declaration apart from the one that replaced it."""

from __future__ import annotations

import pytest

from agnette.agl.ir.reserved_nominals import NO_DECL_ID
from agnette.agl.modules.ids import NominalLabels, diagnostic_spelling, rebind_diagnostic_spelling
from agnette.agl.repl import ReplSession, meta
from agnette.agl.repl.render import render_entry_result
from agnette.agl.semantics.traits import NO_GIVENS, owning_enum_widenings
from agnette.agl.semantics.type_table import qualified_decl_name
from agnette.agl.semantics.types import (
    ArrayType,
    InferenceVarType,
    IntType,
    RecordType,
    runtime_label,
)
from tests.test_agl_repl_session import open_session

# Per kind: the declaration, a definition typed by it, then a use of that definition that
# the redeclared name must reject.
_KINDS = {
    "record": (
        "record P\n  x: int",
        "def make() -> P = P(x = 1)",
        "def use() -> P = make()",
    ),
    "enum": ("enum P = A | B", "def make() -> P = A", "def use() -> P = make()"),
    "exception": (
        "exception P extends Exception",
        'def make() -> P = P(message = "m")',
        "def use() -> P = make()",
    ),
    "trait": (
        "trait P[A]\n  def show(x: A) -> text",
        'def make() -> P[int] = P(show = fn(x: int) => "s")',
        "def use() -> P[int] = make()",
    ),
}


def _error(session: ReplSession, entry: str) -> str:
    result = session.eval_entry(entry)
    assert not result.ok
    return "\n".join(diagnostic.message for diagnostic in result.diagnostics)


@pytest.mark.parametrize("kind", _KINDS)
def test_a_superseded_declaration_is_spelled_apart_from_its_successor(kind: str) -> None:
    declaration, make, use = _KINDS[kind]
    session = open_session()
    for entry in (declaration, make, declaration):
        assert session.eval_entry(entry).ok

    message = _error(session, use)

    assert "P#1" in message
    assert message.count("P#1") == 1


def test_each_superseded_generation_is_spelled_distinctly() -> None:
    declaration, make, use = _KINDS["record"]
    session = open_session()
    for entry in (declaration, make, declaration, "def again() -> P = P(x = 2)", declaration):
        assert session.eval_entry(entry).ok

    first = _error(session, use)
    second = _error(session, "def use-again() -> P = again()")

    assert "P#1" in first
    assert "P#2" in second


def test_generations_count_the_declarations_the_session_kept() -> None:
    session = open_session()
    _run(session, "record P\n  x: int", "let v = P(x = 1)")
    # Fails at run time before the declaration of P takes effect: it is released, never kept.
    assert not session.eval_entry("let bad: int = [1][5]\nrecord P\n  y: int").ok
    _run(session, "record P\n  z: int", "let w = P(z = 1)", "record P\n  q: int")

    listing = meta.dispatch_meta(":bindings", meta.MetaContext(session=session)).text

    assert "v : P#1" in listing
    assert "w : P#2" in listing


def test_a_declaration_is_spelled_plainly_when_nothing_supersedes_it() -> None:
    session = open_session()
    for entry in ("record P\n  x: int", "def make() -> P = P(x = 1)"):
        assert session.eval_entry(entry).ok

    assert "#" not in _error(session, "def use() -> int = make()")


def _run(session: ReplSession, *entries: str) -> None:
    for entry in entries:
        assert session.eval_entry(entry).ok, entry


_SHAPE = (
    "trait D[A]\n  def d(self) -> text",
    "enum S = Ci(r: int) | Sq(s: int)",
    'instance D[S]\n  def d(self) = "s"',
    "def show[A]{D[A]}(a: A) -> text = a.d()",
)


def test_a_match_on_a_superseded_enum_spells_it_apart() -> None:
    session = open_session()
    _run(session, "enum E = A | B", "def mk() -> E = A", "enum E = A | C")

    message = _error(session, "case mk() of\n  A => 1")

    assert "E#1" in message


def test_a_binding_of_a_superseded_type_is_described_apart() -> None:
    session = open_session()
    _run(session, "record P\n  x: int", "let v = P(x = 1)", "record P\n  y: int")

    description = session.info_of("v")

    assert description is not None
    assert "P#1" in description


def test_a_missing_member_of_a_superseded_record_spells_it_apart() -> None:
    session = open_session()
    _run(session, "record P\n  x: int", "let v = P(x = 1)", "record P\n  y: int")

    assert "P#1" in _error(session, "v.y")


def test_a_with_update_of_a_superseded_record_spells_it_apart() -> None:
    session = open_session()
    _run(session, "record P\n  x: int", "let v = P(x = 1)", "record P\n  y: int")

    assert "P#1" in _error(session, "v with y = 2")


def test_the_echo_of_a_binding_of_a_superseded_type_labels_its_type() -> None:
    session = open_session()
    _run(session, "record P\n  x: int", "let v = P(x = 1)", "record P\n  y: int")

    result = session.eval_entry("let w = v")
    echo = render_entry_result(result, echo=True)

    assert echo is not None
    assert "w : P#1 =" in echo
    assert "P#1" not in echo.split("=", 1)[1]


def test_the_echo_of_a_binding_of_a_current_type_is_plain() -> None:
    session = open_session()
    _run(session, "record P\n  x: int")

    echo = render_entry_result(session.eval_entry("let w = P(x = 1)"), echo=True)

    assert echo is not None
    assert "#" not in echo


def test_a_member_record_labels_its_superseded_owner() -> None:
    session = open_session()
    _run(session, "enum P = A | B", "def make() -> P::A = A", "enum P = A | C")

    message = _error(session, "def use() -> P::A = make()")

    assert "P#1::A" in message
    assert "A#1" not in message


def test_a_member_record_of_a_redeclared_enum_without_it_is_labelled() -> None:
    session = open_session()
    _run(session, "enum P = A | C", "def make() -> P::C = C", "enum P = A | B")

    assert "P#1::C" in _error(session, "def use() -> P = make()")


def test_the_enum_hint_names_a_current_enum() -> None:
    session = open_session()
    _run(session, *_SHAPE)

    assert "show::[S]" in _error(session, "show(Ci(r = 1))")


def test_the_enum_hint_is_withheld_for_a_superseded_enum() -> None:
    session = open_session()
    _run(session, *_SHAPE, "def mk() -> S::Ci = Ci(r = 1)", "enum S = Ci(r: int) | Sq(s: int)")

    message = _error(session, "show(mk())")

    assert "show::[" not in message
    assert "S#1" in message


def test_the_enum_hint_is_not_code_when_another_type_argument_is_not_nameable() -> None:
    session = open_session()
    _run(
        session,
        *_SHAPE,
        "record R\n  x: int",
        "def mk() -> R = R(x = 1)",
        "record R\n  x: int",
        "def pair[B, A]{D[A]}(b: B, a: A) -> text = a.d()",
    )

    message = _error(session, "pair(mk(), Ci(r = 1))")

    assert "pair::[" not in message
    assert "'A'" in message
    assert "'S'" in message


def test_the_enum_hint_is_offered_at_an_infix_operator_call() -> None:
    session = open_session()
    _run(session, *_SHAPE, "infixl <+> at 20\ndef <+>[B, A]{D[A]}(b: B, a: A) -> text = a.d()")

    assert "<+>::[int, S]" in _error(session, "1 <+> Ci(r = 1)")


def test_the_enum_hint_does_not_spell_the_enum_as_a_type_parameter_that_shadows_it() -> None:
    session = open_session()
    _run(session, *_SHAPE, "def pair[B, A]{D[A]}(b: B, a: A) -> text = a.d()")

    message = _error(session, "def shadow[S](t: S) -> text = pair(t, Ci(r = 2))")

    assert "pair::[S, S]" not in message


def test_the_constraint_suggestion_names_a_current_trait() -> None:
    session = open_session()
    _run(session, *_SHAPE)

    assert "{D[T]}" in _error(session, "def k[T](t: T) -> text = show(t)")


def test_the_constraint_suggestion_is_not_code_for_a_superseded_trait() -> None:
    session = open_session()
    _run(session, *_SHAPE, "trait D[A]\n  def d(self) -> text")

    message = _error(session, "def k[T](t: T) -> text = show(t)")

    assert "{D" not in message
    assert "D#1" in message


def test_runtime_names_never_carry_supersession_labels() -> None:
    session = open_session()
    _run(session, "record P\n  x: int", "let v = P(x = 1)", "record P\n  y: int")

    result = session.eval_entry("v")

    assert result.ok
    assert result.descriptors is not None
    assert result.value is not None
    assert "#" not in result.descriptors.nominals[result.value.nominal].display_name


def _superseded_record(session: ReplSession) -> RecordType:
    _run(session, "record P\n  x: int", "let v = P(x = 1)", "record P\n  y: int")
    handle = session.bindings()[0][1]
    assert isinstance(handle, RecordType)
    return handle


def test_one_spelling_serves_handles_and_declaration_names() -> None:
    session = open_session()
    old = _superseded_record(session)
    table = session._type_env.type_table

    with diagnostic_spelling(table.spelling_labels):
        assert "P#1" in repr(old)
        assert "P#1" in qualified_decl_name(table.typedef_of(old.decl_id))
        assert "#" not in runtime_label(old)

    assert "#" not in repr(old)


def test_rebinding_without_an_active_labelling_changes_nothing() -> None:
    session = open_session()
    old = _superseded_record(session)

    rebind_diagnostic_spelling(session._type_env.type_table.spelling_labels)

    assert "#" not in repr(old)


def test_a_declaration_the_table_does_not_hold_is_never_superseded() -> None:
    table = open_session()._type_env.type_table

    assert table.spelling_labels(NO_DECL_ID) == NominalLabels()


def test_a_superseded_trait_is_not_nameable() -> None:
    session = open_session()
    _run(session, *_SHAPE[:1], "trait D[A]\n  def d(self) -> text")
    table = session._type_env.type_table
    traits = [trait for trait in table.traits_by_id().values() if trait.name == "D"]
    assert len(traits) == 2
    old, current = sorted(traits, key=lambda trait: trait.decl_node_id)

    assert not table.is_nameable(old.handle())
    assert table.is_nameable(current.handle())


def _widenings(session: ReplSession, binding: str) -> tuple[object, ...]:
    table = session._type_env.type_table
    trait = next(t for t in table.traits_by_id().values() if t.name == "D")
    member = next(b[1] for b in session.bindings() if b[0] == binding)
    assert isinstance(member, RecordType)
    return owning_enum_widenings(trait.handle((member,)), table, NO_GIVENS, frozenset())


def test_no_widening_is_offered_when_the_member_leaves_an_enum_parameter_open() -> None:
    session = open_session()
    _run(
        session,
        "trait D[A]\n  def d(self) -> text",
        "enum G[T] = M(x: T) | N",
        'instance D[G[int]]\n  def d(self) = "g"',
        "let n = N",
    )

    assert _widenings(session, "n") == ()


def test_no_widening_is_offered_when_no_instance_solves_the_enum() -> None:
    session = open_session()
    _run(session, "trait D[A]\n  def d(self) -> text", "enum S = Ci(r: int) | Sq(s: int)")
    _run(session, "let c = Ci(r = 1)")

    assert _widenings(session, "c") == ()


def test_no_widening_is_offered_for_an_enum_instantiated_at_a_superseded_type() -> None:
    session = open_session()
    _run(
        session,
        "trait D[A]\n  def d(self) -> text",
        "record R\n  x: int",
        "enum H[T] = Hm(x: T) | Hn",
        'instance D[H[R]]\n  def d(self) = "h"',
        "let h = Hm(x = R(x = 1))",
        "record R\n  x: int",
    )

    assert _widenings(session, "h") == ()


def test_a_type_with_an_unknown_part_is_not_nameable() -> None:
    table = open_session()._type_env.type_table

    assert not table.is_nameable(ArrayType(InferenceVarType()))
    assert table.is_nameable(ArrayType(IntType()))
