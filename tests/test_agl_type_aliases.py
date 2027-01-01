"""Alias identity on semantic types: preservation by every rebuild, and identity operations."""

from __future__ import annotations

import pickle
import sys
from collections.abc import Callable
from dataclasses import replace
from itertools import permutations
from typing import get_args

import pytest

from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.semantics.types import (
    AliasRef,
    ArrayType,
    BoolType,
    BottomType,
    DecimalType,
    DictType,
    EnumType,
    ExceptionType,
    FunctionType,
    InferenceVarType,
    IntType,
    JsonType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypePool,
    TypeVarType,
    UnitType,
    contains_inference_var,
    convertible,
    expand_aliases,
    join_aliases,
    replace_type_children,
    reroot_type,
    same_identity,
    substitute,
    transform_type,
    type_children,
    with_aliases,
)
from agnette.agl.syntax.spans import SourceId, SourceSpan
from agnette.agl.typecheck.inference import (
    ConstraintOrigin,
    ConstraintRole,
    InferenceEngine,
    InferenceError,
)


def _ref(name: str, *type_args: Type, decl_id: int = 1) -> AliasRef:
    return AliasRef(name, ENTRY_ID, (), decl_id, type_args)


def _aliased(typ: Type, *refs: AliasRef) -> Type:
    return with_aliases(typ, refs)


# Each variant built with aliases at the top and on every child, all carrying *arg*.
def _samples(variable: InferenceVarType) -> dict[type, Callable[[Type], Type]]:
    def child(arg: Type) -> Type:
        return _aliased(TextType(), _ref("Child", arg))

    shapes: dict[type, Callable[[Type], Type]] = {
        TextType: lambda _: TextType(),
        JsonType: lambda _: JsonType(),
        BoolType: lambda _: BoolType(),
        IntType: lambda _: IntType(),
        DecimalType: lambda _: DecimalType(),
        ArrayType: lambda arg: ArrayType(child(arg)),
        DictType: lambda arg: DictType(child(arg), child(arg)),
        RecordType: lambda arg: RecordType("R", (child(arg),)),
        EnumType: lambda arg: EnumType("E", (child(arg),)),
        ExceptionType: lambda _: ExceptionType("X"),
        TraitType: lambda arg: TraitType("Tr", (child(arg),)),
        UnitType: lambda _: UnitType(),
        FunctionType: lambda arg: FunctionType((child(arg),), child(arg)),
        BottomType: lambda _: BottomType(),
        TypeVarType: lambda _: TypeVarType("U"),
        InferenceVarType: lambda _: variable,
    }

    def wrap(shape: Callable[[Type], Type]) -> Callable[[Type], Type]:
        return lambda arg: _aliased(shape(arg), _ref("Outer", arg), _ref("Inner", arg, decl_id=2))

    return {variant: wrap(shape) for variant, shape in shapes.items()}


def _span() -> SourceSpan:
    return SourceSpan(1, 1, 1, 2, 0, 1, SourceId("<test>"))


def _solve(engine: InferenceEngine, variable: InferenceVarType, typ: Type) -> None:
    origin = engine.origin(_span(), role=ConstraintRole.FUNCTION_ARGUMENT, subject="f")
    engine.unify(variable, typ, origin)


def _requirement(engine: InferenceEngine) -> ConstraintOrigin:
    return engine.origin(
        _span(), role=ConstraintRole.FUNCTION_ARGUMENT, subject="f", type_param="T"
    )


# A rebuild takes the sample built with the returned "before" argument to the one with "after".
Rebuild = tuple[Callable[[Type], Type], Type, Type]


def _replace_children(engine: InferenceEngine) -> Rebuild:
    return lambda t: replace_type_children(t, type_children(t)), IntType(), IntType()


def _substitute(engine: InferenceEngine) -> Rebuild:
    before = ArrayType(TypeVarType("T"))
    return lambda t: substitute(t, {"T": IntType()}), before, ArrayType(IntType())


def _transform(engine: InferenceEngine) -> Rebuild:
    def transform(node: Type) -> Type:
        return TextType() if node == TypeVarType("T") else node

    return lambda t: transform_type(t, transform), TypeVarType("T"), TextType()


def _reroot(engine: InferenceEngine) -> Rebuild:
    before = RecordType("P", scope_path=("A",))
    return lambda t: reroot_type(t, ("A",)), before, RecordType("P")


def _zonk(engine: InferenceEngine) -> Rebuild:
    solved = engine.fresh()
    _solve(engine, solved, IntType())
    return engine.zonk, solved, IntType()


def _intern(engine: InferenceEngine) -> Rebuild:
    arg = _aliased(TextType(), _ref("Arg", IntType()))
    return TypePool().intern, arg, arg


def _pickle(engine: InferenceEngine) -> Rebuild:
    arg = _aliased(TextType(), _ref("Arg", IntType()))
    return lambda t: pickle.loads(pickle.dumps(t)), arg, arg


@pytest.mark.parametrize("variant", get_args(Type), ids=lambda v: v.__name__)
@pytest.mark.parametrize(
    "rebuild",
    [_replace_children, _substitute, _transform, _reroot, _zonk, _intern, _pickle],
    ids=lambda r: r.__name__.lstrip("_"),
)
def test_rebuilding_preserves_aliases(
    variant: type, rebuild: Callable[[InferenceEngine], Rebuild]
) -> None:
    engine = InferenceEngine()
    sample = _samples(engine.fresh())[variant]
    function, before, after = rebuild(engine)

    assert same_identity(function(sample(before)), sample(after))


def test_every_variant_has_a_sample() -> None:
    assert set(_samples(InferenceVarType())) == set(get_args(Type))


class TestReplacingVariables:
    def test_substitute_prepends_the_occurrence_aliases(self) -> None:
        occurrence = _aliased(TypeVarType("T"), _ref("Id", TypeVarType("T")))
        replacement = _aliased(TextType(), _ref("path", decl_id=2))

        result = substitute(ArrayType(occurrence), {"T": replacement})

        expected = _aliased(TextType(), _ref("Id", replacement), _ref("path", decl_id=2))
        assert same_identity(result, ArrayType(expected))

    def test_substitute_rewrites_alias_arguments_of_unreplaced_variables(self) -> None:
        occurrence = _aliased(TypeVarType("U"), _ref("Id", TypeVarType("T")))

        result = substitute(occurrence, {"T": IntType()})

        assert same_identity(result, _aliased(TypeVarType("U"), _ref("Id", IntType())))

    def test_zonk_prepends_the_occurrence_aliases(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        solution = _aliased(TextType(), _ref("path", decl_id=2))
        _solve(engine, variable, solution)
        occurrence = _aliased(variable, _ref("Id", variable))

        result = engine.zonk(occurrence)

        expected = _aliased(TextType(), _ref("Id", solution), _ref("path", decl_id=2))
        assert same_identity(result, expected)
        assert same_identity(engine.zonk(variable), solution)

    def test_requirements_cover_variables_in_alias_arguments(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        engine.require_solved(_aliased(variable, _ref("Id", variable)), _requirement(engine))

        with pytest.raises(InferenceError):
            engine.check_requirements(_aliased(TextType(), _ref("Phantom", variable)))


@pytest.mark.parametrize(
    "variant",
    [variant for variant in get_args(Type) if variant is not TraitType],
    ids=lambda v: v.__name__,
)
def test_equality_and_hashing_ignore_aliases(variant: type) -> None:
    sample = _samples(InferenceVarType())[variant](IntType())
    bare = expand_aliases(sample)

    assert sample == bare
    assert hash(sample) == hash(bare)


def test_trait_types_distinguish_aliases_in_their_arguments() -> None:
    sample = _samples(InferenceVarType())[TraitType](IntType())

    assert sample != expand_aliases(sample)
    assert sample == with_aliases(sample, (_ref("Id", sample),))


def test_inference_variables_keep_their_identity_when_aliased() -> None:
    variable = InferenceVarType()

    assert with_aliases(variable, (_ref("Id"),)) == variable


def test_contains_inference_var_looks_into_alias_arguments() -> None:
    variable = InferenceVarType()

    assert contains_inference_var(_aliased(TextType(), _ref("Phantom", variable)))
    assert contains_inference_var(_aliased(RecordType("R"), _ref("Phantom", variable)))
    assert not contains_inference_var(_aliased(TextType(), _ref("Phantom", IntType())))


def test_interning_separates_alias_identities() -> None:
    pool = TypePool()

    def interned(typ: Type) -> Type:
        return pool.intern(RecordType("Box", (typ,)))

    path = _aliased(TextType(), _ref("path"))
    plain = interned(TextType())

    assert interned(path) is not plain
    assert interned(path) is interned(_aliased(TextType(), _ref("path")))
    assert interned(_aliased(TextType(), _ref("ref", decl_id=2))) is not interned(path)
    assert interned(_aliased(TextType(), _ref("T", IntType()))) is not interned(
        _aliased(TextType(), _ref("T", path))
    )
    assert same_identity(interned(path), RecordType("Box", (path,)))


def test_expand_aliases_removes_aliases_at_every_depth() -> None:
    samples = _samples(InferenceVarType())
    shared = samples[FunctionType](IntType())

    for typ in (shared, DictType(shared, shared)):
        expanded = expand_aliases(typ)

        assert expanded == typ
        assert same_identity(expanded, expand_aliases(expanded))
        assert not expanded.aliases
        assert all(not child.aliases for child in type_children(expanded))


# ``path``/``ref`` are siblings over ``text``; ``sub`` is defined from ``path``.
PATH = _ref("path", decl_id=2)
REF = _ref("ref", decl_id=3)
SUB = _ref("sub", decl_id=4)
TEXT = TextType()
P = _aliased(TEXT, PATH)
R = _aliased(TEXT, REF)
S = _aliased(TEXT, SUB, PATH)


def _tagged(arg: Type) -> Type:
    return _aliased(TEXT, _ref("Tagged", arg, decl_id=5))


def _doubled(leaf: Type, depth: int = 40) -> Type:
    for _ in range(depth):
        leaf = DictType(leaf, leaf)
    return leaf


# left, right, convertible, join
CASES: list[tuple[str, Type, Type, bool, Type]] = [
    ("same", P, P, True, P),
    ("target", P, TEXT, True, TEXT),
    ("chain", S, P, True, P),
    ("chain-to-underlying", S, TEXT, True, TEXT),
    ("siblings", P, R, False, TEXT),
    ("siblings-under-target", S, R, False, TEXT),
    ("same-name-other-declaration", P, _aliased(TEXT, _ref("path", decl_id=9)), False, TEXT),
    ("nested", ArrayType(S), ArrayType(P), True, ArrayType(P)),
    ("nested-siblings", ArrayType(P), ArrayType(R), False, ArrayType(TEXT)),
    ("mixed-directions", DictType(S, TEXT), DictType(P, R), True, DictType(P, TEXT)),
    ("function", FunctionType((P,), S), FunctionType((TEXT,), P), True, FunctionType((TEXT,), P)),
    (
        "function-siblings",
        FunctionType((P,), TEXT),
        FunctionType((R,), TEXT),
        False,
        FunctionType((TEXT,), TEXT),
    ),
    (
        "nominal-arguments",
        RecordType("B", (P,)),
        RecordType("B", (R,)),
        False,
        RecordType("B", (TEXT,)),
    ),
    (
        "alias-over-container",
        _aliased(ArrayType(P), _ref("Paths")),
        ArrayType(TEXT),
        True,
        ArrayType(TEXT),
    ),
    ("alias-arguments-convert", _tagged(S), _tagged(P), True, _tagged(P)),
    ("alias-arguments-siblings", _tagged(P), _tagged(R), False, _tagged(TEXT)),
    ("alias-arguments-differ", _tagged(IntType()), _tagged(TEXT), False, TEXT),
    ("shared-subterms", _doubled(S), _doubled(P), True, _doubled(P)),
    ("shared-siblings", _doubled(P), _doubled(R), False, _doubled(TEXT)),
    (
        "shared-arguments",
        _tagged(_doubled(S)),
        _tagged(_doubled(P)),
        True,
        _tagged(_doubled(P)),
    ),
    (
        "shared-argument-siblings",
        _tagged(_doubled(P)),
        _tagged(_doubled(R)),
        False,
        _tagged(_doubled(TEXT)),
    ),
]


@pytest.mark.parametrize(
    ("left", "right", "converts", "join"),
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_identity_operations(left: Type, right: Type, converts: bool, join: Type) -> None:
    for a, b in ((left, right), (right, left)):
        assert convertible(a, b) is converts
        assert same_identity(join_aliases(a, b), join)
        assert same_identity(a, b) is (left is right)
        assert convertible(a, join_aliases(a, b))


@pytest.mark.parametrize(
    "types",
    [(S, P, R), (S, P, TEXT), (_tagged(S), _tagged(P), _tagged(R)), (S, S, P)],
    ids=["sibling", "target", "arguments", "repeat"],
)
def test_join_does_not_depend_on_order(types: tuple[Type, Type, Type]) -> None:
    results = [
        join
        for a, b, c in permutations(types)
        for join in (join_aliases(join_aliases(a, b), c), join_aliases(a, join_aliases(b, c)))
    ]

    assert all(same_identity(results[0], other) for other in results)


def test_join_drops_alias_with_invariant_trait_arguments() -> None:
    left = _tagged(TraitType("Tr", (P,)))
    right = _tagged(TraitType("Tr", (R,)))
    joined = join_aliases(left, right)

    assert same_identity(joined, TEXT)
    assert convertible(left, joined)
    assert convertible(right, joined)


def test_identity_requires_structural_equality() -> None:
    other = _aliased(IntType(), PATH)

    assert not convertible(P, other)
    assert not same_identity(P, other)


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        (ArrayType(P), ArrayType(_aliased(TEXT, PATH)), True),
        (ArrayType(S), ArrayType(P), False),
        (_tagged(P), _tagged(_aliased(TEXT, PATH)), True),
        (_tagged(P), _tagged(TEXT), False),
        (_doubled(P), _doubled(_aliased(TEXT, PATH)), True),
    ],
    ids=["nested", "nested-chain", "arguments", "argument-alias", "shared-subterms"],
)
def test_same_identity(left: Type, right: Type, same: bool) -> None:
    assert same_identity(left, right) is same


def _nested(leaf: Type, depth: int = 40) -> Type:
    """``L[L[…L[leaf]]]`` for ``type L[T] = array[T]``: each argument is also a child."""
    for _ in range(depth):
        leaf = _aliased(ArrayType(leaf), _ref("L", leaf))
    return leaf


def test_traversals_are_linear_in_nested_alias_applications() -> None:
    engine = InferenceEngine()
    variable = engine.fresh()
    typ = _nested(TypeVarType("T"))
    flexible = substitute(typ, {"T": variable})
    pool = TypePool()

    assert contains_inference_var(flexible)
    assert not contains_inference_var(typ)
    assert same_identity(transform_type(typ, lambda node: node), typ)
    assert same_identity(reroot_type(typ, ("A",)), typ)
    assert same_identity(engine.zonk(flexible), flexible)
    _solve(engine, variable, IntType())
    solved = engine.zonk(flexible)
    assert same_identity(solved, _nested(IntType()))
    [argument] = solved.aliases[0].type_args
    assert argument is type_children(solved)[0]
    engine.require_solved(variable, _requirement(engine))
    engine.check_requirements(flexible)
    assert pool.intern(typ) is pool.intern(_nested(TypeVarType("T")))
    assert same_identity(expand_aliases(solved), expand_aliases(_nested(IntType())))
    assert convertible(solved, _nested(IntType()))
    assert same_identity(join_aliases(solved, _nested(IntType())), solved)


class TestCyclicAliasArguments:
    """A solution never mentions its own variable, also not through an alias argument."""

    def test_direct(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()

        _solve(engine, variable, _aliased(TEXT, PATH, _ref("Ph", variable)))

        assert same_identity(engine.zonk(variable), P)

    def test_through_another_variable(self) -> None:
        engine = InferenceEngine()
        first, second = engine.fresh(), engine.fresh()
        _solve(engine, first, _aliased(TEXT, _ref("Ph", second)))

        _solve(engine, second, ArrayType(first))

        assert same_identity(engine.zonk(second), ArrayType(TEXT))
        assert same_identity(engine.zonk(first), _aliased(TEXT, _ref("Ph", ArrayType(TEXT))))

    def test_from_context(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        origin = engine.origin(_span(), role=ConstraintRole.EXPECTED_RESULT, subject="f")
        context = ArrayType(_aliased(TEXT, _ref("Ph", variable)))

        engine.complete_from_context(variable, ArrayType(context), origin)

        assert same_identity(engine.zonk(variable), ArrayType(ArrayType(TEXT)))

    def test_context_made_of_the_variable_itself_is_ignored(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        origin = engine.origin(_span(), role=ConstraintRole.EXPECTED_RESULT, subject="f")
        context = ArrayType(variable)

        engine.complete_from_context(variable, _aliased(context, _ref("L", variable)), origin)
        _solve(engine, variable, TEXT)

        assert same_identity(engine.zonk(variable), TEXT)

    def test_keeps_outer_aliases_once_inner_ones_are_dropped(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        inner = _aliased(TEXT, _ref("Ph", variable))

        _solve(engine, variable, _aliased(ArrayType(inner), _ref("L", inner)))

        expected = _aliased(ArrayType(TEXT), _ref("L", TEXT))
        assert same_identity(engine.zonk(variable), expected)


@pytest.mark.parametrize(
    "arg",
    [TextType(), ArrayType(_aliased(TextType(), _ref("path")))],
    ids=["alias-free", "aliased"],
)
def test_keying_freshly_built_types_retains_none_of_them(arg: Type) -> None:
    pool = TypePool()

    def build() -> RecordType:
        return RecordType("Box", type_args=(replace(arg),), decl_id=1)

    key = pool.exact_key(build())
    for _ in range(3):
        typ = build()
        held = sys.getrefcount(typ)
        assert pool.exact_key(typ) == key
        assert sys.getrefcount(typ) == held
