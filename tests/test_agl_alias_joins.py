"""Joins of aliased types: the closest common ancestor, independent of operand order."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import combinations_with_replacement, permutations
from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglTypeError
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.syntax.nodes import LetDecl
from tests._agl_helpers import check_agl_program
from tests.agl.qualifier_support import span_text

_DECLARATIONS = """
type P = text
type R = text
type PP = P
type Id[T] = T
type Tag[T] = text
type Span = decimal
type Cost = decimal
type Count = int
record Box[T]
  value: T
enum Opt[T]
  | One(value: T)
  | Zero

def pick[A](a: A, b: A, c: A) -> A = a
def pick-with[A](a: A, f: A -> A, b: A) -> A = a
def one[A](a: A) -> A = a
def none[A]() -> array[A] = []
def keep[A](box: Box[A], value: A) -> A = value
def wrapped[A](a: Id[A], b: Id[A], c: A) -> A = c
def tagged[A](tag: Tag[A], value: A) -> A = value
"""

_PARAMETERS = (
    "p: P, r: R, pp: PP, t: text, ip: Id[P], span: Span, cost: Cost, count: Count, "
    "n: int, d: decimal, tag-p: Tag[P], tag-r: Tag[R]"
)


def _probe(declarations: str, expressions: Sequence[str], parameters: str = _PARAMETERS) -> str:
    """A program whose function ``probe`` binds each expression with a ``let``."""
    lets = "".join(f"  let v{i} = {expression}\n" for i, expression in enumerate(expressions))
    return f"{_DECLARATIONS}{declarations}\ndef probe({parameters}) -> unit =\n{lets}  ()\n()\n"


def _let_types(tmp_path: Path, source: str) -> list[str]:
    """The type of every ``let`` of the ``probe`` in *source*."""
    module = check_agl_program(tmp_path, {"entry": source}).modules[ENTRY_ID]
    probe = next(
        item
        for item in module.resolved.program.body.items
        if getattr(item, "name", None) == "probe"
    )
    return [
        repr(module.node_types[item.value.node_id])
        for item in probe.body.items
        if isinstance(item, LetDecl)
    ]


def _rejected_at(tmp_path: Path, source: str) -> str | None:
    """The text of *source* its type error points at."""
    with pytest.raises(AglTypeError) as caught:
        check_agl_program(tmp_path, {"entry": source})
    return span_text(source, caught.value.span)


def _joined(tmp_path: Path, expression: str, declarations: str = "") -> str:
    """The type of *expression* over the declared parameters."""
    [joined] = _let_types(tmp_path, _probe(declarations, [expression]))
    return joined


_FORMS = (
    "[{0}, {1}, {2}]",
    "pick({0}, {1}, {2})",
    "if true => {0} | false => {1} | else => {2}",
    "case 1 of\n    | 1 => {0}\n    | 2 => {1}\n    | _ => {2}",
    '{{"a": {0}, "b": {1}, "c": {2}}}',
)


def _wrap(form: str, typ: str) -> str:
    if form.startswith("["):
        return f"array[{typ}]"
    if form.startswith("{"):
        return f"dict[text, {typ}]"
    return typ


def _assert_every_order(
    tmp_path: Path, operands: Sequence[str], expected: str, forms: Sequence[str] = _FORMS
) -> None:
    found: dict[str, str] = {}
    for index, form in enumerate(forms):
        for order, operand_order in enumerate(sorted(set(permutations(operands)))):
            expression = form.format(*operand_order)
            typ = _joined(tmp_path / f"{index}-{order}", expression)
            if typ != _wrap(form, expected):
                found[expression] = typ
    assert not found, f"expected {expected}: {found}"


@pytest.mark.parametrize(
    ("operands", "expected"),
    [
        pytest.param(("p", "p", "p"), "P", id="same"),
        pytest.param(("p", "r", "r"), "text", id="siblings"),
        pytest.param(("p", "pp", "pp"), "P", id="chain"),
        pytest.param(("pp", "p", "r"), "text", id="chain-sibling"),
        pytest.param(("pp", "ip", "p"), "P", id="parameterized"),
        pytest.param(("p", "t", "pp"), "text", id="underlying"),
        pytest.param(("span", "span", "span"), "Span", id="numeric-same"),
        pytest.param(("span", "span", "n"), "decimal", id="int-aliased-decimal"),
        pytest.param(("span", "cost", "span"), "decimal", id="numeric-siblings"),
        pytest.param(("count", "span", "n"), "decimal", id="numeric-mixed"),
        pytest.param(("count", "count", "n"), "int", id="int-chain"),
        pytest.param(("n", "d", "span"), "decimal", id="widening"),
    ],
)
def test_scalar_joins(tmp_path: Path, operands: tuple[str, ...], expected: str) -> None:
    forms = _FORMS
    if len({operand in ("n", "count") for operand in operands}) > 1:
        forms = tuple(form for form in _FORMS if not form.startswith("pick"))
    _assert_every_order(tmp_path, operands, expected, forms)


@pytest.mark.parametrize(
    ("operands", "expected"),
    [
        pytest.param(("[p]", "[r]", "[pp]"), "array[text]", id="arrays"),
        pytest.param(("[p]", "[pp]", "[ip]"), "array[P]", id="arrays-chain"),
        pytest.param(("[]", "[p]", "[r]"), "array[text]", id="flexible-arrays"),
        pytest.param(("[]", "[pp]", "[p]"), "array[P]", id="flexible-chain"),
        pytest.param(("none()", "[r]", "[p]"), "array[text]", id="flexible-result"),
        pytest.param(("[[]]", "[[p]]", "[[r]]"), "array[array[text]]", id="nested-flexible"),
        pytest.param(("Box(p)", "Box(r)", "Box(pp)"), "Box[text]", id="constructors"),
        pytest.param(("Box(pp)", "Box(p)", "Box(ip)"), "Box[P]", id="constructors-chain"),
        pytest.param(("Box([])", "Box([p])", "Box([r])"), "Box[array[text]]", id="partial"),
        pytest.param(("[p]", "one([r])", "[one(pp)]"), "array[text]", id="nested-calls"),
        pytest.param(
            ("(fn(x: P) => x)", "(fn(x: R) => x)", "(fn(x: PP) => x)"),
            "text -> text",
            id="functions",
        ),
    ],
)
def test_structured_joins(tmp_path: Path, operands: tuple[str, ...], expected: str) -> None:
    _assert_every_order(tmp_path, operands, expected)


@pytest.mark.parametrize(
    ("operands", "expected"),
    [
        pytest.param(("(p, [])", "(r, [p])", "(pp, [r])"), "text, array[text]", id="two-slots"),
        pytest.param(("(p, [])", "(pp, [p])", "(ip, [pp])"), "P, array[P]", id="two-chains"),
    ],
)
def test_two_parameter_records_join_each_slot(
    tmp_path: Path, operands: tuple[str, ...], expected: str
) -> None:
    pair = "record Pair[A, B]\n  first: A\n  second: B\n"
    for order, chosen in enumerate(permutations(operands)):
        expression = "[" + ", ".join(f"Pair{operand}" for operand in chosen) + "]"
        typ = _joined(tmp_path / str(order), expression, pair)
        assert typ == f"array[Pair[{expected}]]", expression


@pytest.mark.parametrize(
    ("operands", "expected"),
    [
        pytest.param(("Opt::One(p)", "Opt::One(r)", "Opt::One(pp)"), "Opt[text]", id="siblings"),
        pytest.param(("Opt::One(pp)", "Opt::One(p)", "Opt::Zero"), "Opt[P]", id="members"),
    ],
)
def test_enum_members_join_their_arguments(
    tmp_path: Path, operands: tuple[str, ...], expected: str
) -> None:
    consume = "def consume[A](x: Opt[A], y: Opt[A], z: Opt[A]) -> Opt[A] = x\n"
    for order, chosen in enumerate(permutations(operands)):
        expression = "consume({0}, {1}, {2})".format(*chosen)
        assert _joined(tmp_path / str(order), expression, consume) == expected, expression


@pytest.mark.parametrize(
    ("operands", "expected"),
    [
        pytest.param(("p", "r", "pp"), "text", id="siblings"),
        pytest.param(("p", "pp", "ip"), "P", id="chain"),
    ],
)
def test_argument_joins_do_not_depend_on_where_the_type_comes_from(
    tmp_path: Path, operands: tuple[str, ...], expected: str
) -> None:
    forms = (
        "pick(one({0}), one({1}), {2})",
        "pick(Box({0}), Box({1}), Box({2})).value",
        "pick-with({0}, fn(x) => x, pick({1}, {2}, {2}))",
        "keep(Box(pick({0}, {1}, {1})), {2})",
    )
    for index, form in enumerate(forms):
        for order, chosen in enumerate(permutations(operands)):
            expression = form.format(*chosen)
            assert _joined(tmp_path / f"{index}-{order}", expression) == expected, expression


def _outcome(tmp_path: Path, expression: str) -> str | None:
    """:func:`_joined`, or ``None`` if *expression* is rejected."""
    try:
        return _joined(tmp_path, expression)
    except AglTypeError:
        return None


@pytest.mark.parametrize(
    ("operands", "written", "expected"),
    [
        pytest.param(("p", "p", "pp"), "P", {None, "P"}, id="alias-of-an-argument"),
        pytest.param(("p", "pp", "ip"), "P", {None, "P"}, id="chain"),
        pytest.param(("p", "r", "pp"), "text", {None}, id="siblings"),
    ],
)
def test_an_inferred_argument_is_checked_like_a_written_one(
    tmp_path: Path, operands: tuple[str, ...], written: str, expected: set[str | None]
) -> None:
    outcomes = set()
    for order, chosen in enumerate(permutations(operands)):
        inferred = _outcome(tmp_path / f"{order}", "wrapped({0}, {1}, {2})".format(*chosen))
        explicit = "wrapped::[{3}]({0}, {1}, {2})".format(*chosen, written)
        assert inferred == _outcome(tmp_path / f"{order}-written", explicit), explicit
        outcomes.add(inferred)
    assert outcomes == expected


def test_generic_arguments_in_every_pair(tmp_path: Path) -> None:
    pool = {"p": ("P",), "r": ("R",), "pp": ("PP", "P"), "t": (), "ip": ("Id[P]", "P")}
    expected = {}
    for operands in combinations_with_replacement(pool, 3):
        chains = [pool[operand] for operand in operands]
        common: tuple[str, ...] = chains[0]
        for chain in chains[1:]:
            while common and chain[-len(common) :] != common:
                common = common[1:]
        for order in permutations(operands):
            expected[f"pick({', '.join(order)})"] = common[0] if common else "text"
    typed = _let_types(tmp_path, _probe("", list(expected)))
    assert dict(zip(expected, typed, strict=True)) == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        pytest.param("tagged(tag-p, p)", "P", id="same"),
        pytest.param("tagged(tag-r, p)", "text", id="sibling"),
        pytest.param("tagged(t, p)", "P", id="unaliased-tag"),
    ],
)
def test_phantom_alias_arguments_take_part(tmp_path: Path, expression: str, expected: str) -> None:
    assert _joined(tmp_path, expression) == expected


@pytest.mark.parametrize(
    ("expression", "offender"),
    [
        pytest.param("pick(p, r, 1)", "1", id="mismatch"),
        pytest.param("[Box(p), Box(1)]", "[Box(p), Box(1)]", id="constructor-mismatch"),
        pytest.param("pick([t], [n], [t])", "[n]", id="element-mismatch"),
    ],
)
def test_mismatches_remain_errors(tmp_path: Path, expression: str, offender: str) -> None:
    assert _rejected_at(tmp_path, _probe("", [expression])) == offender


def test_a_branch_that_fits_no_sibling_alias_is_rejected_itself(tmp_path: Path) -> None:
    declarations = """
def turn(f: P -> P) -> R -> P = raise Abort(message = "")
def given[A, B](value: B, f: A -> A) -> B = value
def same[A](value: A) -> A = value
"""
    call = "given(1, if true => turn | else => same(turn))"
    source = _probe(declarations, [call])
    with pytest.raises(AglTypeError) as raised:
        check_agl_program(tmp_path, {"entry": source})

    assert raised.value.span is not None
    assert raised.value.span.start_offset == source.index("same(turn)") + len("same(")


_HELPERS = """
def choose[A](a: A, f: A -> A, b: A) -> A = a
def extend[A](items: array[A], item: A) -> array[A] = items
def recur(n: int, a: P, b: R) = if n == 0 => a | n == 1 => b | else => recur(n - 1, a, b)
def recur-fold(n: int, a: P, b: R) =
  if n == 0 => b
  else =>
    let x = recur-fold(n - 1, a, b)
    pick(x, a, b)
"""


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        pytest.param("choose(p, fn(x) => x, r)", "text", id="lambda-siblings"),
        pytest.param("choose(r, fn(x) => x, p)", "text", id="lambda-siblings-swapped"),
        pytest.param("choose(p, fn(x) => x, p)", "P", id="lambda-same"),
        pytest.param("choose(p, fn(x) => r, p)", "text", id="lambda-sibling-result"),
        pytest.param("choose(r, fn(x) => p, r)", "text", id="lambda-sibling-result-swapped"),
        pytest.param("choose([p], fn(x) => [r], [])", "array[text]", id="lambda-container"),
        pytest.param("extend([p], r)", "array[text]", id="element-raises-container"),
        pytest.param("extend([p], t)", "array[text]", id="element-underlying"),
        pytest.param("extend([], r)", "array[R]", id="empty-container"),
        pytest.param("[none(), [p], [r]]", "array[array[text]]", id="flexible-first"),
        pytest.param('pick({"a": p}, {}, {"b": r})', "dict[text, text]", id="empty-dict"),
        pytest.param(
            "pick(if true => [] | else => [p], [r], [])", "array[text]", id="flexible-branches"
        ),
        pytest.param("recur(2, p, r)", "text", id="recursive-result"),
        pytest.param("recur-fold(2, p, r)", "text", id="recursive-result-in-argument"),
        pytest.param("pick(Box(span), Box(1), Box(cost))", "Box[decimal]", id="widened-argument"),
    ],
)
def test_joins_in_context(tmp_path: Path, expression: str, expected: str) -> None:
    assert _joined(tmp_path, expression, _HELPERS) == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        pytest.param("none()", "array[P]", id="element"),
        pytest.param("blank()", "Tag[P]", id="phantom"),
        pytest.param("[blank()]", "array[Tag[P]]", id="phantom-element"),
        pytest.param("pick(named(), named(), named())", "Id[P]", id="aliased-results"),
    ],
)
def test_a_context_gives_its_aliases_to_an_unknown_argument(
    tmp_path: Path, expression: str, expected: str
) -> None:
    source = (
        f'{_DECLARATIONS}def blank[A]() -> Tag[A] = ""\n'
        "def named[A]() -> Id[A] = named()\n"
        f"def probe() -> unit =\n  let v: {expected} = {expression}\n  ()\n()\n"
    )
    assert _let_types(tmp_path, source) == [expected]


def test_an_enum_member_takes_the_type_arguments_its_context_states(tmp_path: Path) -> None:
    source = (
        f"{_DECLARATIONS}enum Meal[T]\n  | Eater(eat: T -> unit)\n  | Nothing\n"
        "def eat(x: P) -> unit = ()\n"
        "def probe() -> unit =\n  let v: Meal[text] = Eater(eat)\n  ()\n()\n"
    )
    assert _let_types(tmp_path, source) == ["Meal::Eater[text]"]


_SOLVER_CASES = """
record Left[T]
  value: T
enum Narrow[T]
  | ::Left[T]
enum Wide[T]
  | ::Left[T]
  | Right
def wider[A](x: Wide[A], y: A) -> A = y
def keyed[A](x: dict[P, A]) -> A = x["a"]
def numbered[A](x: dict[Tag[int], A]) -> A = x["a"]
"""


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        pytest.param("wider(Left(value = r) as Narrow[R], p)", "text", id="enum-subset"),
        pytest.param('pick(p, raise Abort(message = "no"), r)', "text", id="divergence"),
        pytest.param('numbered({"a": p} as dict[Tag[int], P])', "P", id="concrete-phantoms"),
    ],
)
def test_solver_joins(tmp_path: Path, expression: str, expected: str) -> None:
    assert _joined(tmp_path, expression, _SOLVER_CASES) == expected


def test_a_stated_alias_in_a_generic_slot_is_checked(tmp_path: Path) -> None:
    source = _probe(_SOLVER_CASES, ['keyed({"a": 1} as dict[R, int])'])
    assert _rejected_at(tmp_path, source) == '{"a": 1} as dict[R, int]'


_PROBES = """
enum Fixed[T]
  | ::Left[P]
  | Other(value: T)
record Left[T]
  value: T
record GBox[T]
  item: T
record Pair[A, B]
  first: A
  second: B
def single[V](v: V) -> array[V] = [v]
def gid[V](v: V) -> V = v
def tag-of[V](v: V) -> Tag[V] = "x"
def tag-p-of(v: P) -> Tag[P] = "x"
def tag-r-of(v: R) -> Tag[R] = "x"
def tag-n-of(v: int) -> Tag[int] = "x"
"""

_HOLDERS = (
    "op: Opt[P], oq: Opt[R], sp: Opt::One[P], sr: Opt::One[R], lp: array[P], "
    "maybe: Option[P], nested: Opt[array[P]], fixed: Fixed[int]"
)


def _typed(tmp_path: Path, declarations: str, expressions: Sequence[str]) -> list[str]:
    """The types of *expressions*, checked in one program."""
    return _let_types(tmp_path, _held_probe(declarations, expressions))


def _held_probe(declarations: str, expressions: Sequence[str]) -> str:
    """A ``probe`` that also takes the declared holders."""
    return _probe(_PROBES + declarations, expressions, f"{_PARAMETERS}, {_HOLDERS}")


def _assert_every_parameter_order(
    tmp_path: Path,
    type_params: str,
    result: str,
    arguments: Sequence[tuple[str, str]],
    expected: str,
    declarations: str = "",
) -> None:
    """Call a generic function with each (parameter type, argument) pair in every position."""
    definitions: list[str] = []
    calls: list[str] = []
    for index, order in enumerate(permutations(arguments)):
        params = ", ".join(f"x{i}: {typ}" for i, (typ, _) in enumerate(order))
        definitions.append(
            f'def f{index}[{type_params}]({params}) -> {result} = raise Abort(message = "no")\n'
        )
        calls.append(f"f{index}({', '.join(argument for _, argument in order)})")
    found = _typed(tmp_path, declarations + "".join(definitions), calls)
    assert found == [expected] * len(calls), dict(zip(calls, found, strict=True))


@pytest.mark.parametrize(
    ("type_params", "result", "arguments", "expected"),
    [
        pytest.param(
            "A", "Opt[A]", (("Opt[A]", "op"), ("Opt[A]", "sr")), "Opt[text]", id="solved-member"
        ),
        pytest.param(
            "A", "Opt[A]", (("Opt[A]", "oq"), ("Opt[A]", "sp")), "Opt[text]", id="swapped-roles"
        ),
        pytest.param(
            "A",
            "Opt[A]",
            (("Opt[A]", "op"), ("Opt[A]", "Opt::Zero"), ("Opt[A]", "Opt::One(r)")),
            "Opt[text]",
            id="built-members",
        ),
        pytest.param(
            "A",
            "Option[A]",
            (("Option[A]", "maybe"), ("Option[A]", "None"), ("Option[A]", "Some(r)")),
            "std/option::Option[text]",
            id="option",
        ),
        pytest.param(
            "A",
            "Opt[A]",
            (("Opt[A]", "nested"), ("Opt[A]", "Opt::One([r])")),
            "Opt[array[text]]",
            id="nested",
        ),
        pytest.param(
            "B",
            "Opt[B]",
            (("() -> Opt[B]", "fn() => Opt::One(p)"), ("B", "r")),
            "Opt[text]",
            id="member-lambda",
        ),
        pytest.param(
            "B",
            "Opt[B]",
            (("() -> Opt[B]", "fn() => Opt::One(p)"), ("() -> Opt[B]", "fn() => Opt::One(r)")),
            "Opt[text]",
            id="member-lambdas",
        ),
        pytest.param(
            "U, V",
            "V",
            (("U", "p"), ("U -> V", "single"), ("U", "r")),
            "array[text]",
            id="function",
        ),
        pytest.param(
            "U, V",
            "V",
            (("U", "p"), ("U -> V", "GBox"), ("U", "r")),
            "GBox[text]",
            id="constructor",
        ),
        pytest.param(
            "U, V",
            "V",
            (("U", "p"), ("array[U -> V]", "[single]"), ("U", "r")),
            "array[text]",
            id="reference-in-array",
        ),
        pytest.param(
            "U, V",
            "V",
            (("U", "p"), ("dict[text, U -> V]", '{"k": GBox}'), ("U", "r")),
            "GBox[text]",
            id="reference-in-dictionary",
        ),
        pytest.param(
            "U, V",
            "V",
            (("U", "p"), ("U -> U", "fn(x) => r"), ("U -> V", "single")),
            "array[text]",
            id="reference-and-lambda",
        ),
        pytest.param(
            "A",
            "A",
            (("A", "span"), ("(A, A) -> A", "(+)"), ("A", "cost")),
            "decimal",
            id="operator",
        ),
        pytest.param(
            "A", "A", (("Tag[A]", "tag-p"), ("Tag[A]", "tag-r"), ("A", "p")), "text", id="phantom"
        ),
    ],
)
def test_generic_calls_in_every_parameter_order(
    tmp_path: Path,
    type_params: str,
    result: str,
    arguments: tuple[tuple[str, str], ...],
    expected: str,
) -> None:
    _assert_every_parameter_order(tmp_path, type_params, result, arguments, expected)


def test_a_solved_enum_takes_a_sibling_member(tmp_path: Path) -> None:
    same = "def same[A](a: A, b: A) -> A = a\n"
    found = _typed(tmp_path, same, ["same(op, sr)", "same(oq, sp)", "same(op, Opt::One(r))"])
    assert found == ["Opt[text]"] * 3


@pytest.mark.parametrize(
    ("taken", "rejected"),
    [
        pytest.param("fixed", "Left(value = r)", id="declared-member-argument"),
        pytest.param("op", "Opt::One(1)", id="other-type"),
    ],
)
def test_a_solved_enum_rejects_a_member_it_cannot_take(
    tmp_path: Path, taken: str, rejected: str
) -> None:
    same = "def same[A](a: A, b: A) -> A = a\n"
    source = _held_probe(same, [f"same({taken}, {rejected})"])
    assert _rejected_at(tmp_path, source) == rejected


def _judged_in_every_order(
    tmp_path: Path, definitions: str, callee: str, operands: tuple[str, ...]
) -> set[bool]:
    """Whether the call of *callee* is accepted, over all orders of *operands*."""
    outcomes: set[bool] = set()
    for index, order in enumerate(permutations(operands)):
        try:
            _typed(tmp_path / str(index), definitions, [f"{callee}({', '.join(order)})"])
        except AglTypeError:
            outcomes.add(False)
        else:
            outcomes.add(True)
    return outcomes


@pytest.mark.parametrize(
    ("functions", "accepted"),
    [
        pytest.param(("tag-of", "tag-r-of"), True, id="generic-and-concrete"),
        pytest.param(("gid", "tag-p-of"), True, id="identity-and-concrete"),
        pytest.param(("tag-of", "tag-p-of"), True, id="same"),
        pytest.param(("gid", "tag-of"), True, id="identity-and-generic"),
        pytest.param(("tag-p-of", "tag-r-of"), True, id="siblings"),
        pytest.param(("tag-p-of", "tag-n-of"), False, id="unrelated"),
    ],
)
def test_phantom_aliases_are_judged_the_same_in_every_order(
    tmp_path: Path, functions: tuple[str, ...], accepted: bool
) -> None:
    take = "def take[A](f: A -> Tag[A], g: A -> Tag[A]) -> unit = ()\n"
    assert _judged_in_every_order(tmp_path, take, "take", functions) == {accepted}


@pytest.mark.parametrize(
    ("operands", "accepted"),
    [
        pytest.param(("tag-p", "mk()", "tag-r"), True, id="siblings"),
        pytest.param(('"a" as Tag[int]', "mk()", '"b" as Tag[text]'), False, id="unrelated"),
    ],
)
def test_phantom_values_are_judged_the_same_in_every_order(
    tmp_path: Path, operands: tuple[str, ...], accepted: bool
) -> None:
    three = (
        'def three[A](a: Tag[A], b: Tag[A], c: Tag[A]) -> Tag[A] = a\ndef mk[A]() -> Tag[A] = "m"\n'
    )
    assert _judged_in_every_order(tmp_path, three, "three", operands) == {accepted}


_ARMS = ("n == 0", "n == 1")


def _recursive(name: str, branches: Sequence[str], last: str) -> str:
    arms = " | ".join(f"{test} => {branch}" for test, branch in zip(_ARMS, branches, strict=False))
    return f"def {name}(n: int, a: P, b: R) = if {arms} | else => {last}\n"


@pytest.mark.parametrize(
    "functions",
    [
        pytest.param(
            (_recursive("rq", ["pick(rq(n - 1, a, b), a, a)"], "pick(rq(n - 1, a, b), b, b)"),),
            id="own-result-first-a",
        ),
        pytest.param(
            (_recursive("rq", ["pick(rq(n - 1, a, b), b, b)"], "pick(rq(n - 1, a, b), a, a)"),),
            id="own-result-first-b",
        ),
        pytest.param((_recursive("rq", ["a", "b"], "rq(n - 1, a, b)"),), id="plain"),
        pytest.param((_recursive("rq", ["b", "a"], "rq(n - 1, a, b)"),), id="plain-swapped"),
        pytest.param(
            (
                "def rq(n: int, a: P, b: R) =\n"
                "  if n == 0 => b\n"
                "  else =>\n"
                "    let y = [rq(n - 1, a, b), a]\n"
                "    y[0]\n",
            ),
            id="result-in-array",
        ),
        pytest.param(
            (
                _recursive("rq", ["a"], "mg(n - 1, a, b)"),
                _recursive("mg", ["b"], "rq(n - 1, a, b)"),
            ),
            id="mutual",
        ),
        pytest.param(
            (
                _recursive("rq", ["a"], "pick(mg(n - 1, a, b), a, a)"),
                _recursive("mg", ["b"], "pick(rq(n - 1, a, b), b, b)"),
            ),
            id="mutual-joining",
        ),
        pytest.param(
            (
                _recursive("rq", ["a"], "mg(n - 1, a, b)"),
                _recursive("mg", ["a"], "mh(n - 1, a, b)"),
                _recursive("mh", ["b"], "rq(n - 1, a, b)"),
            ),
            id="three",
        ),
    ],
)
def test_recursive_results_join_in_every_declaration_order(
    tmp_path: Path, functions: tuple[str, ...]
) -> None:
    calls = [f"{function.split()[1].split('(')[0]}(2, p, r)" for function in functions]
    for order, chosen in enumerate(permutations(functions)):
        found = _typed(tmp_path / str(order), "".join(chosen), calls)
        assert found == ["text"] * len(calls), "".join(chosen)


def test_mutually_recursive_generic_siblings_are_rejected_in_every_order(tmp_path: Path) -> None:
    functions = (
        "def mf[T](n: int, x: T, a: P, b: R) = if n == 0 => a | else => mg(n - 1, x, a, b)\n",
        "def mg[T](n: int, x: T, a: P, b: R) = if n == 0 => b | else => mf(n - 1, x, a, b)\n",
    )
    for order, chosen in enumerate(permutations(functions)):
        with pytest.raises(AglTypeError):
            _typed(tmp_path / str(order), "".join(chosen), ["mf(2, 1, p, r)"])


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        pytest.param("par(ip)", "P", id="parameter"),
        pytest.param("res(ip)", "Id[Id[P]]", id="result"),
        pytest.param("par(res(p))", "P", id="round-trip"),
        pytest.param("fun(echo, p)", "P", id="function-type"),
        pytest.param('deep([{"a": ip}])', "P", id="containers"),
        pytest.param("both(ip, fn(x) => ())", "array[P]", id="lambda"),
        pytest.param("held(Box(ip))", "P", id="nominal-argument"),
    ],
)
def test_inference_strips_a_shared_alias(tmp_path: Path, expression: str, expected: str) -> None:
    declarations = """
def par[T](x: Id[T]) -> T = x
def res[T](x: T) -> Id[T] = x
def fun[T](f: Id[T] -> Id[T], x: T) -> T = x
def echo(x: Id[P]) -> Id[P] = x
def deep[T](x: array[dict[text, Id[T]]]) -> T = x[0]["a"]
def both[T](x: Id[T], f: T -> unit) -> array[T] = [x]
def held[T](x: Box[Id[T]]) -> T = x.value
"""
    assert _typed(tmp_path, declarations, [expression]) == [expected]


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        pytest.param("lp.concat([t])", "array[P]", id="receiver-kept"),
        pytest.param("lp.concat([pp])", "array[P]", id="descendant-argument"),
        pytest.param("[t].concat(lp)", "array[text]", id="underlying-receiver"),
        pytest.param("[pp].concat(lp)", "array[PP]", id="descendant-receiver"),
    ],
)
def test_concatenation_keeps_the_receiver_type(
    tmp_path: Path, expression: str, expected: str
) -> None:
    assert _typed(tmp_path, "", [expression]) == [expected]


def test_a_shared_alias_is_stripped_in_a_function_typed_field(tmp_path: Path) -> None:
    declarations = """
type Name = text
trait Picker[A]
  def pick(self, other: A) -> A
type IdPicker[T] = Picker[Id[T]]
def use(picker: IdPicker[Name]) -> Name = picker.pick("a", "b")
"""
    call = "use(IdPicker(pick = fn(self: Name, other: Name) => other))"
    assert _joined(tmp_path, call, declarations) == "Name"


_UNSOLVED = """
def both[A](a: Opt[A], b: Opt[A]) -> Opt[A] = a
def wrap[B](value: B) -> Opt[B] = Opt::One(value)
def empty[C]() -> C = raise Abort(message = "no")
def res[T](x: T) -> Id[T] = x
def par[T](x: Id[T]) -> T = x
def kv[V](x: V, y: V) -> V = y
def kv3[V](x: V, y: V, z: V) -> V = y
"""


@pytest.mark.parametrize(
    ("function", "operands", "expected"),
    [
        pytest.param("both", ("wrap(p)", "Opt::One(r)"), "Opt[text]", id="unsolved-enum"),
        pytest.param("kv", ("res(empty())", "p"), "P", id="alias-of-unsolved"),
        pytest.param("kv", ("res(empty())", "r"), "R", id="alias-of-unsolved-sibling"),
        pytest.param("kv3", ("res(empty())", "p", "res(r)"), "text", id="alias-then-siblings"),
        pytest.param("kv", ("res(empty())", "res(p)"), "Id[P]", id="both-aliases"),
        pytest.param("kv3", ("res(empty())", "res(empty())", "p"), "P", id="never-solved-twice"),
        pytest.param("kv", ("par(empty())", "p"), "P", id="unsolved-under-alias"),
    ],
)
def test_aliases_of_unsolved_types_join_in_every_order(
    tmp_path: Path, function: str, operands: tuple[str, ...], expected: str
) -> None:
    calls = [f"{function}({', '.join(order)})" for order in permutations(operands)]
    assert _typed(tmp_path, _UNSOLVED, calls) == [expected] * len(calls), calls


def test_a_solved_enum_widens_repeatedly(tmp_path: Path) -> None:
    assert _typed(tmp_path, "", ["pick(op, sr, sr)"]) == ["Opt[text]"]


def test_widening_preserves_distinct_aliases_of_equal_argument_types(tmp_path: Path) -> None:
    declarations = """
record Both[A, B]
  first: A
  second: B
enum Duo[A, B]
  | ::Both[A, B]
  | Neither
"""
    expression = (
        "pick(Both(first = p, second = r) as Duo[P, R], "
        "Both(first = p, second = r), Both(first = p, second = r))"
    )
    assert _typed(tmp_path, declarations, [expression]) == ["Duo[P, R]"]


def test_a_join_drops_an_alias_with_distinct_trait_arguments(tmp_path: Path) -> None:
    declarations = """
trait Tr[A]
  def get(self) -> A
"""
    left = '"a" as Tag[Tr[P]]'
    right = '"b" as Tag[Tr[R]]'
    assert _joined(tmp_path / "array", f"[{left}, {right}]", declarations) == "array[text]"
    assert _joined(tmp_path / "call", f"pick({left}, {right}, {right})", declarations) == "text"
