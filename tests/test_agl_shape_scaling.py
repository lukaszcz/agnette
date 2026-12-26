from agnette.agl.ir.type_terms import DictTerm, ParamTerm
from agnette.agl.semantics.shapes import ShapeBuilder
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import DictType, Type, TypeVarType


def test_shared_type_dag_converts_without_expansion() -> None:
    typ: Type = TypeVarType("T")
    for _ in range(20):
        typ = DictType(typ, typ)

    builder = ShapeBuilder(TypeTable())
    leaves: dict[str, int] = {}
    term = builder.term(typ, leaves)
    display = builder.display_term(typ, leaves)
    assert leaves == {"T": 0}
    for _ in range(20):
        assert isinstance(term, DictTerm)
        assert isinstance(display, DictTerm)
        assert term.key is term.value
        assert display.key is display.value
        term, display = term.key, display.key
    assert term == display == ParamTerm(0)


def test_conversion_uses_each_callers_leaf_mapping() -> None:
    builder = ShapeBuilder(TypeTable())
    typ = TypeVarType("T")
    assert builder.term(typ, {"T": 3}) == ParamTerm(3)
    assert builder.term(typ, {"T": 1}) == ParamTerm(1)
    assert builder.display_term(typ, {"T": 2}) == ParamTerm(2)
