"""Aliases never depend on the order in which a call's constraints are met."""

from collections.abc import Sequence
from itertools import permutations
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.diagnostics import AglTypeError
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.syntax.nodes import Block, FuncDef, LetDecl
from tests._agl_helpers import check_agl_program, run_inline_code
from tests.agl.qualifier_support import span_text

_DECLARATIONS = """
type P = text
type R = text
type PP = P
type Count = int
type Id[T] = T
type Checked[T] = T
type Tag[T] = text
record Box[T]
  value: T
enum Opt[T]
  | One(value: T)
  | Zero
enum Bag[T]
  | ::Box[int]
  | Item(item: T)
trait Tr[A]
  def get(self) -> int
trait Nm[A]
  def nm(x: A) -> text

def check[T](x: T) -> Checked[T] = x
def id1[T](x: T) -> Id[T] = x
def gid[V](v: V) -> V = v
def pk[T](a: T, b: T) -> T = a
def wrap[V](x: V) -> Tr[V] = raise Abort(message = "")
def mk[V]() -> Tr[V] = raise Abort(message = "")
def mktag[V]() -> Tag[V] = "x"
def tagof[V](v: V) -> Tag[V] = "x"
def getv[V](t: Tr[V]) -> V = raise Abort(message = "")
def mkbox[V]() -> Box[V] = raise Abort(message = "")
def read[T](c: Nm[T]) -> T = raise Abort(message = "")
"""

_PARAMETERS = (
    "p: P, r: R, pp: PP, t: text, ip: Id[P], n: int, tp: Tr[P], tr: Tr[R], tt: Tr[text], "
    "np: Nm[P], nt: Nm[text], br: Box[Tr[R]], tag-n: Tag[int], tag-t: Tag[text], "
    "tag-r: Tag[R], tpp: Tr[PP], "
    "count: Count, checked: Checked[P], again: Checked[P]"
)


def _types(tmp_path: Path, definitions: str, body: str) -> str | None:
    """The type of the last ``let`` of *body*, or ``None`` if it is rejected."""
    source = f"{_DECLARATIONS}{definitions}\ndef probe({_PARAMETERS}) -> unit =\n{body}  ()\n()\n"
    try:
        checked = check_agl_program(tmp_path, {"entry": source})
    except AglTypeError:
        return None
    module = checked.modules[ENTRY_ID]
    probe = next(
        item
        for item in module.resolved.program.body.items
        if isinstance(item, FuncDef) and item.name == "probe"
    )
    assert isinstance(probe.body, Block)
    let = [item for item in probe.body.items if isinstance(item, LetDecl)][-1]
    return repr(module.node_types[let.value.node_id])


def _outcomes(
    tmp_path: Path,
    result: str,
    arguments: Sequence[tuple[str, str]],
    *,
    bound: bool,
    declarations: str = "",
) -> dict[tuple[str, ...], str | None]:
    """The outcome of a generic call for every order of its (parameter type, argument) pairs."""
    outcomes: dict[tuple[str, ...], str | None] = {}
    for index, order in enumerate(sorted(set(permutations(arguments)))):
        params = ", ".join(f"x{i}: {typ}" for i, (typ, _) in enumerate(order))
        definition = f'def call[U]({params}) -> {result} = raise Abort(message = "")\n'
        given = [argument for _, argument in order]
        lets = ""
        if bound:
            lets = "".join(f"  let a{i} = {argument}\n" for i, argument in enumerate(given))
            given = [f"a{i}" for i in range(len(given))]
        body = f"{lets}  let joined = call({', '.join(given)})\n"
        outcomes[tuple(argument for _, argument in order)] = _types(
            tmp_path / f"{int(bound)}-{index}", declarations + definition, body
        )
    return outcomes


def _values(*arguments: str) -> tuple[tuple[str, str], ...]:
    return tuple(("U", argument) for argument in arguments)


@pytest.mark.parametrize(
    ("result", "arguments", "expected"),
    [
        pytest.param("U", _values("p", "p"), "P", id="same"),
        pytest.param("U", _values("p", "r"), "text", id="siblings"),
        pytest.param("U", _values("p", "pp", "ip"), "P", id="chain"),
        pytest.param("U", _values("id1(p)", "r"), "text", id="generic-alias-result"),
        pytest.param(
            "array[U]",
            _values("check(p)", "check(r)"),
            "array[text]",
            id="alias-results-in-a-literal",
        ),
        pytest.param("U", _values("check(p)", "p"), "P", id="alias-and-underlying"),
        pytest.param("U", _values("gid(gid(p))", "gid(r)", "t"), "text", id="nested-calls"),
        pytest.param("U", _values("[p][0]", "r"), "text", id="literal"),
        pytest.param("U", _values("(if true => p | else => r)", "p"), "text", id="branches"),
        pytest.param("array[U]", _values("[p, r]", "[p]"), "array[array[text]]", id="arrays"),
        pytest.param(
            "U",
            (("U", "tag-n"), ("U", "mktag()"), ("U", "tag-t")),
            None,
            id="phantom-unknown",
        ),
        pytest.param("U", _values("wrap(p)", "tr"), None, id="trait-stated-sibling"),
        pytest.param("U", _values("tp", "tt"), None, id="trait-stated-disagree"),
        pytest.param("U", _values("gid(tp)", "tr"), None, id="trait-stated-travels"),
        pytest.param("array[U]", _values("[tp]", "[wrap(p)]"), "array[array[Tr[P]]]", id="held"),
        pytest.param("U", (("Tr[U]", "tp"), ("U", "r")), None, id="stated-slot-sibling"),
        pytest.param("U", (("Tr[U]", "gid(tp)"), ("U", "p"), ("U", "t")), "P", id="stated-slot"),
        pytest.param("U", (("Nm[U]", "np"), ("U", "r")), None, id="trait-argument-slot"),
        pytest.param(
            "U", (("Nm[U]", "gid(np)"), ("U", "r")), None, id="trait-argument-slot-through-a-call"
        ),
        pytest.param("U", (("U", "r"), ("U", "read(np)")), "text", id="result-of-a-trait-argument"),
        pytest.param("U", (("U", "np"), ("U", "nt")), None, id="trait-arguments-that-disagree"),
        pytest.param("U", _values("check(ip)", "check(ip)"), "Checked[Id[P]]", id="same-chain"),
        pytest.param("U", _values("checked", "again"), "Checked[P]", id="written-chain"),
        pytest.param(
            "array[U]",
            _values("check(p)", "check(r)", "check(pp)"),
            "array[text]",
            id="three-alias-arguments",
        ),
        pytest.param(
            "Bag[U]", (("Bag[U]", "Box(count)"), ("U", "p")), "Bag[P]", id="referenced-member"
        ),
        pytest.param(
            "Tr[U]",
            (("Tr[U]", "wrap(tp)"), ("Tr[U]", "getv(wrap(tp))")),
            None,
            id="stated-inside-unstated",
        ),
        pytest.param(
            "Box[U]",
            (("array[Tr[U]]", "[pk(tpp, tpp), tr]"), ("Box[U]", "br")),
            None,
            id="stated-elements",
        ),
        pytest.param(
            "Box[U]",
            (("U", "(if true => gid(t) | else => gid(p))"), ("Tr[U]", "tr")),
            "Box[R]",
            id="branches-under-stated-slot",
        ),
    ],
)
def test_every_argument_order_types_a_call_alike(
    tmp_path: Path,
    result: str,
    arguments: tuple[tuple[str, str], ...],
    expected: str | None,
) -> None:
    for bound in (False, True):
        outcomes = _outcomes(tmp_path, result, arguments, bound=bound)
        assert set(outcomes.values()) == {expected}, outcomes


@pytest.mark.parametrize(
    ("result", "arguments", "expected"),
    [
        pytest.param("U", (("U", "tag-n"), ("U", "mktag()")), "Tag[int]", id="phantom-argument"),
        pytest.param(
            "U",
            (("U", "check(ip)"), ("U -> U", "fn(x) => x")),
            "Checked[Id[P]]",
            id="value-and-its-function",
        ),
        pytest.param("U", _values("wrap(p)", "wrap(r)"), "Tr[text]", id="siblings"),
        pytest.param("U", _values("wrap(p)", "wrap(t)", "mk()"), "Tr[text]", id="unknown"),
        pytest.param("U", _values("wrap(p)", "tt"), "Tr[text]", id="converts-to-stated"),
        pytest.param("U", (("Tr[U]", "wrap(p)"), ("U", "r")), "text", id="slot"),
        pytest.param(
            "array[U]",
            (("array[Box[U]]", "[mkbox(), mkbox()]"), ("U", "r")),
            "array[R]",
            id="unknown-elements",
        ),
        pytest.param("U", (("Box[Tr[U]]", "br"), ("U -> U", "gid")), "R", id="function-value"),
    ],
)
def test_calls_with_no_let_form_and_results_that_state_nothing(
    tmp_path: Path,
    result: str,
    arguments: tuple[tuple[str, str], ...],
    expected: str,
) -> None:
    outcomes = _outcomes(tmp_path, result, arguments, bound=False)
    assert set(outcomes.values()) == {expected}, outcomes


@pytest.mark.parametrize(
    ("elements", "expected"),
    [
        pytest.param(("wrap(p)", "tt"), "Tr[text]", id="collected-joins-stated"),
        pytest.param(("wrap(p)", "wrap(t)", "mk()"), "Tr[text]", id="collected"),
        pytest.param(("tp", "wrap(p)", "mk()"), "Tr[P]", id="stated-same"),
        pytest.param(("tp", "tt"), None, id="stated-disagree"),
        pytest.param(("wrap(p)", "wrap(r)"), "Tr[text]", id="collected-siblings"),
        pytest.param(("read(gid(np))", "r"), "text", id="result-of-a-trait-argument"),
        pytest.param(("gid(tp)", "tt"), None, id="stated-through-calls"),
    ],
)
def test_every_element_order_types_a_common_type_alike(
    tmp_path: Path, elements: tuple[str, ...], expected: str | None
) -> None:
    for number, order in enumerate(permutations(elements)):
        branches = " | ".join(f"n == {i} => {element}" for i, element in enumerate(order[:-1]))
        forms = {
            "array": (f"[{', '.join(order)}]", expected and f"array[{expected}]"),
            "branches": (f"if {branches} | else => {order[-1]}", expected),
        }
        for form, (expression, typed) in forms.items():
            body = f"  let joined = {expression}\n"
            assert _types(tmp_path / f"{form}-{number}", "", body) == typed, expression


@pytest.mark.parametrize(
    "expression",
    [
        "check(" * 40 + "p" + ")" * 40,
        "check(Box(" * 30 + "p" + "))" * 30,
    ],
    ids=["generic-alias", "through-records"],
)
def test_deeply_nested_generic_alias_results_type_check(tmp_path: Path, expression: str) -> None:
    assert _types(tmp_path, "", f"  let joined = {expression}\n") is not None


_PROGRAM = """
type P = text
type R = text
type Id[T] = T
type Tok = text
instance Show[P]
  def show(self) = "P<" ++ (self as text) ++ ">"
instance Show[R]
  def show(self) = "R<" ++ (self as text) ++ ">"
instance Parse[Tok]
  def parse(source, origin) = "tok:" ++ source
trait Nm[A]
  def nm(x: A) -> text
instance Nm[P]
  def nm(x) = "Nm-P"
instance Nm[R]
  def nm(x) = "Nm-R"
instance Nm[text]
  def nm(x) = "Nm-text"

def nam[T]{Nm[T]}(x: T) -> T =
  print(nm(x))
  x
def shown[T](where: text, x: T) -> T =
  print "%{where}: %{x}"
  x
def pick[T](a: T, b: T) -> T = a
def pair[T](a: T, b: T) -> array[T] = [a, b]
def rd[T]{Parse[T]}(s: text, w: T) -> T = parse(s)

let p: P = "p"
let r: R = "r"
let t: text = "t"
let tk: Tok = "q"
"""


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            'let a = pick(shown("first", p), r)\nlet b = pick(r, shown("second", p))\n',
            "first: P<p>\nsecond: P<p>\n",
            id="inner-call-keeps-its-type",
        ),
        pytest.param(
            "let a = pick(nam(p), r)\nlet b = pick(r, nam(p))\nlet c = [nam(p), r]\n"
            "let d = [r, nam(p)]\nlet e = if true => nam(p) | else => r\n",
            "Nm-P\n" * 5,
            id="inner-instance",
        ),
        pytest.param(
            "let a: text = nam(p)\nlet b: P = nam(t)\n",
            "Nm-P\nNm-text\n",
            id="expected-type",
        ),
        pytest.param(
            'print(pair(rd("x", tk), p))\nprint(pair(p, rd("x", tk)))\n',
            '["tok:x", "p"]\n["p", "tok:x"]\n',
            id="inner-parse",
        ),
    ],
)
def test_the_instances_of_inner_calls_do_not_depend_on_argument_order(
    body: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, _PROGRAM + body)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == expected


_APPLIERS = """
record Fun[A, B]
  run: A -> B

def apply[A, B](x: A, f: A -> B) -> B = f(x)
def both[A, B](x: A, f: A -> B, y: B) -> B = y
def every[A, B](x: A, fs: array[A -> B]) -> B = fs[0](x)
def held[A, B](x: A, f: Fun[A, B]) -> B = raise Abort(message = "")
def twice[A, B](x: A, f: A -> A -> B) -> B = f(x)(x)
def back[A](x: A, k: (A -> unit) -> unit) -> A = x
def tagged[A](x: A, f: A -> Tag[A]) -> Tag[A] = f(x)
def compose[A, B, C](f: A -> B, g: B -> C) -> A -> C = fn(x) => g(f(x))
def ref(v: R) -> R = v
def fixed(v: P) -> P = v
def fixed2(v: P) -> P -> P = fn(w) => w
def take-fixed(k: P -> unit) -> unit = ()
def gid2[V](v: V) -> V -> V = fn(w) => w
"""


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        pytest.param("apply(r, gid)", "R", id="generic"),
        pytest.param("apply(p, gid)", "P", id="generic-other"),
        pytest.param("[r].map(gid)", "array[R]", id="method"),
        pytest.param("apply(p, Box)", "Box[P]", id="constructor"),
        pytest.param("[p].map(Box)", "array[Box[P]]", id="constructor-mapped"),
        pytest.param("apply(p, if true => gid | else => gid)", "P", id="through-branches"),
        pytest.param("every(r, [gid, gid])", "R", id="array-of-functions"),
        pytest.param("held(r, Fun(gid))", "R", id="record-of-functions"),
        pytest.param("twice(r, gid2)", "R", id="nested-function-type"),
        pytest.param("compose(fixed, gid)", "P -> P", id="composed-after"),
        pytest.param("compose(gid, fixed)", "P -> P", id="composed-before"),
        pytest.param("both(p, gid, r)", "text", id="result-collects-both"),
        pytest.param("tagged(r, gid)", "Tag[R]", id="aliased-result-slot"),
        pytest.param("tagged(r, if true => gid | else => gid)", "Tag[R]", id="aliased-branches"),
        pytest.param("back(r, take-fixed)", "text", id="parameter-of-a-parameter"),
        pytest.param("apply(t, fixed)", "P", id="underlying-into-alias"),
        pytest.param("apply(r, fixed)", None, id="concrete-sibling"),
        pytest.param("apply(r, if true => fixed | else => fixed)", None, id="concrete-branches"),
        pytest.param("every(r, [fixed])", None, id="concrete-in-array"),
        pytest.param("held(r, Fun(fixed))", None, id="concrete-in-record"),
        pytest.param("twice(r, fixed2)", None, id="concrete-nested"),
        pytest.param("compose(ref, fixed)", None, id="composed-siblings"),
    ],
)
def test_functions_passed_as_values_keep_the_aliases_they_are_applied_to(
    tmp_path: Path, expression: str, expected: str | None
) -> None:
    assert _types(tmp_path, _APPLIERS, f"  let joined = {expression}\n") == expected


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param((("array[U]", "[p]"), ("U", "apply(r, gid)")), id="applied"),
        pytest.param((("array[U]", "[p]"), ("U", "[r].map(gid)[0]")), id="mapped"),
        pytest.param((("U", "p"), ("U", "apply(r, if true => gid | else => gid)")), id="branches"),
        pytest.param(
            (("U", "[p].map(fn(x) => x)[0]"), ("U", "held(t, Fun(fn(x) => x))")),
            id="lambda-in-a-record",
        ),
    ],
)
def test_a_generic_function_value_does_not_make_arguments_depend_on_order(
    tmp_path: Path, arguments: tuple[tuple[str, str], ...]
) -> None:
    for bound in (False, True):
        outcomes = _outcomes(
            tmp_path / str(bound), "U", arguments, bound=bound, declarations=_APPLIERS
        )
        assert set(outcomes.values()) == {"text"}, outcomes


@pytest.mark.parametrize(
    "expression",
    [
        pytest.param("apply(r, lg)", id="applied"),
        pytest.param("[r].map(lg)", id="mapped"),
        pytest.param("apply(r, if true => lg | else => lg)", id="branches"),
        pytest.param("every(r, [lg, lg])", id="array"),
        pytest.param("apply-held(r, Fun(lg))", id="record"),
        pytest.param("compose(lg, gid)(r)", id="composed"),
        pytest.param("[r].map(if true => lg | else => Fun(lg).run)[0]", id="field-in-a-branch"),
        pytest.param("apply(r, [Fun(lg).run, lg][0])", id="field-in-a-literal"),
    ],
)
def test_a_generic_function_value_runs_the_instance_of_what_it_is_applied_to(
    expression: str, capsys: pytest.CaptureFixture[str]
) -> None:
    program = """
record Fun[A, B]
  run: A -> B

def apply[A, B](x: A, f: A -> B) -> B = f(x)
def every[A, B](x: A, fs: array[A -> B]) -> B = fs[0](x)
def apply-held[A, B](x: A, f: Fun[A, B]) -> B = (f.run)(x)
def compose[A, B, C](f: A -> B, g: B -> C) -> A -> C = fn(x) => g(f(x))
def gid[V](v: V) -> V = v
def lg[V](v: V) -> V =
  print "%{v}"
  v
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, _PROGRAM + program + f"let out = {expression}\n")
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "R<r>\n"


_APPLICATIONS = """
type Pw[X, Y] = X
record Two[A, B]
  a: A
  b: B

def mk1[V](v: V) -> Two[Pw[V, P], Pw[V, R]] = Two(v, v)
def mk2[V](v: V) -> Two[Pw[V, R], Pw[V, P]] = Two(v, v)
def same[U](x: Two[U, U]) -> U = x.a
"""


@pytest.mark.parametrize("make", ["mk1", "mk2"])
def test_two_applications_of_an_alias_are_both_met(tmp_path: Path, make: str) -> None:
    for number, body in enumerate(
        (
            f"  let joined = same({make}(t))\n",
            f"  let made = {make}(t)\n  let joined = same(made)\n",
        )
    ):
        assert _types(tmp_path / str(number), _APPLICATIONS, body) == "Pw[text, text]"


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param((("Tag[U]", "tagof(p)"), ("Tag[U]", "tag-r")), id="only-in-alias-arguments"),
        pytest.param((("Opt[Tag[U]]", "Opt::One(gid(tag-t))"), ("U", "r")), id="constructed-value"),
        pytest.param(
            (("Opt[Tag[U]]", "Opt::One(tagof(t))"), ("U", "(if true => gid(p) | else => p)")),
            id="constructed-call",
        ),
    ],
)
def test_parameters_met_in_alias_arguments_do_not_depend_on_argument_order(
    tmp_path: Path, arguments: tuple[tuple[str, str], ...]
) -> None:
    outcomes = _outcomes(tmp_path, "unit", arguments, bound=False)
    assert set(outcomes.values()) == {"unit"}, outcomes


@pytest.mark.parametrize(
    "annotation_of_value",
    [
        pytest.param("let joined: Tr[text] = gid(tp)\n", id="call"),
        pytest.param("let joined: Tr[text] = id1(tp)\n", id="aliased-result"),
        pytest.param("let joined: array[Tr[text]] = [gid(tp)]\n", id="element"),
        pytest.param("let joined: Tr[text] = pk(tp, wrap(p))\n", id="arguments"),
    ],
)
def test_a_result_that_does_not_fit_its_context_is_an_ordinary_mismatch(
    tmp_path: Path, annotation_of_value: str
) -> None:
    source = (
        f"{_DECLARATIONS}\ndef probe({_PARAMETERS}) -> unit =\n  {annotation_of_value}  ()\n()\n"
    )
    with pytest.raises(AglTypeError):
        check_agl_program(tmp_path, {"entry": source})


@pytest.mark.parametrize("wrapping", ["{}", "gid({})", "gid(gid({}))", "pk(gid({0}), gid({0}))"])
@pytest.mark.parametrize(
    ("value", "stated", "expected"),
    [
        ("tp", "Tr[P]", "Tr[text]"),
        ("held()", "array[Tr[P]]", "array[Tr[text]]"),
        ("held()", "array[Tr[P]]", "array[Tr[PP]]"),
        ("Box(tp)", "Box[Tr[P]]", "Box[Tr[text]]"),
        ("taker()", "Tr[P] -> unit", "Tr[R] -> unit"),
        ("eater()", "array[P] -> unit", "array[R] -> unit"),
    ],
)
def test_a_value_keeps_the_arguments_it_states_through_generic_calls(
    tmp_path: Path, wrapping: str, value: str, stated: str, expected: str
) -> None:
    definitions = """
def held() -> array[Tr[P]] = raise Abort(message = "")
def taker() -> Tr[P] -> unit = raise Abort(message = "")
def eater() -> array[P] -> unit = raise Abort(message = "")
"""
    call = wrapping.format(value)
    kept = _types(tmp_path / "kept", definitions, f"  let joined: {stated} = {call}\n")
    other = _types(tmp_path / "other", definitions, f"  let joined: {expected} = {call}\n")
    assert (kept, other) == (stated, None)


@pytest.mark.parametrize(
    "stated",
    ["Tr[Id[Box[P]]]", "Tr[Box[Id[Box[P]]]]", "int -> Tr[Id[Box[P]]]", "array[Tr[Id[array[int]]]]"],
)
def test_a_function_passed_along_takes_the_trait_arguments_of_its_value(
    tmp_path: Path, stated: str
) -> None:
    definitions = f"""
def stating() -> {stated} = raise Abort(message = "")
def passed[A](value: A, f: A -> A) -> A = f(value)
"""
    body = "  let joined = passed(stating(), gid)\n"
    assert _types(tmp_path, definitions, body) == stated


def test_values_stating_different_trait_arguments_disagree_through_generic_calls(
    tmp_path: Path,
) -> None:
    body = "  let joined = pk(gid([tp]), gid([tt]))\n"
    assert _types(tmp_path, "", body) is None


def test_a_value_of_unknown_alias_arguments_takes_the_others(tmp_path: Path) -> None:
    body = "  let joined = pk(pk(mktag(), tag-n), tag-n)\n"
    assert _types(tmp_path, "", body) == "Tag[int]"


@pytest.mark.parametrize(
    ("slot", "argument"),
    [
        pytest.param("Tag[U]", "mktag()", id="call"),
        pytest.param("array[Tag[U]]", "[mktag()]", id="element"),
        pytest.param("array[Tag[U]]", "gid([mktag()])", id="through-a-call"),
        pytest.param("Box[Tag[U]]", "Box(mktag())", id="constructed"),
        pytest.param("Opt[Tag[U]]", "Opt::One(mktag())", id="enum-member"),
        pytest.param("U -> Tag[U]", "fn(x) => mktag()", id="lambda-result"),
        pytest.param("array[Tag[U]]", "[mktag(), mktag()]", id="elements"),
        pytest.param("array[Tag[U]]", "pk([mktag()], [mktag()])", id="joined-calls"),
        pytest.param("Tag[U]", "(if true => mktag() | else => mktag())", id="branches"),
        pytest.param("Tag[U]", "(if true => mktag() | else => tagof(p))", id="known-branch"),
        pytest.param("array[Tag[array[U]]]", "[mktags(), mktags()]", id="part-of-an-argument"),
    ],
)
def test_an_unknown_argument_of_an_alias_is_inferred_from_the_slot(
    tmp_path: Path, slot: str, argument: str
) -> None:
    declarations = 'def mktags[V]() -> Tag[array[V]] = "x"\n'
    outcomes = _outcomes(
        tmp_path,
        "Tag[U]",
        ((slot, argument), ("U", "p")),
        bound=False,
        declarations=declarations,
    )
    assert set(outcomes.values()) == {"Tag[P]"}, outcomes


def test_a_call_leaving_an_alias_argument_unknown_is_reported_there(tmp_path: Path) -> None:
    source = (
        f"{_DECLARATIONS}def give[U](xs: array[Tag[U]]) -> Tag[U] = xs[0]\n"
        "let given = give([mktag()])\n"
    )
    with pytest.raises(AglTypeError) as raised:
        check_agl_program(tmp_path, {"entry": source})
    assert span_text(source, raised.value.span) == "give([mktag()])"


_CONSUMERS = """
type Name = text
type PP2 = P
def eat-name(x: Name) -> unit = ()
def eatp(x: P) -> unit = ()
def eatr(x: R) -> unit = ()
def eatt(x: text) -> unit = ()
def eat[V](x: V) -> unit = ()
def res[V](x: V) -> Id[V] = x
record Fun[A, B]
  run: A -> B
record Eat[A]
  eat: A -> unit
def fr(x: R) -> R = x
def fp(x: P) -> P = x
def pk2[T](a: T, b: T) -> T = a
def compose[A, B, C](f: A -> B, g: B -> C) -> A -> C = fn(x) => g(f(x))
def apply[A, B](x: A, f: A -> B) -> B = f(x)
"""


@pytest.mark.parametrize(
    ("result", "arguments", "expected"),
    [
        pytest.param("U", (("U", "r"), ("U", "t"), ("U -> unit", "eatp")), "text", id="sibling"),
        pytest.param("U", (("U", "r"), ("U", "p"), ("U -> unit", "eatp")), "text", id="siblings"),
        pytest.param("U", (("U", "p"), ("U", "p"), ("U -> unit", "eatr")), None, id="rejected"),
        pytest.param("U", (("U", "pp"), ("Eat[U]", "Eat(eatt)")), "PP", id="consumer-record"),
        pytest.param(
            "U",
            (("U", "(if true => pp | else => ip)"), ("Eat[U]", "Eat(eatt)")),
            "P",
            id="branches-consumer-record",
        ),
        pytest.param(
            "U",
            (("U", "(if true => pp | else => ip)"), ("U -> unit", "eatt")),
            "P",
            id="branches-consumer",
        ),
        pytest.param(
            "U", (("array[U]", "[pp, p]"), ("U -> unit", "eatp")), "P", id="literal-consumer"
        ),
        pytest.param(
            "array[U]",
            (("array[U]", "[]"), ("U -> unit", "eatt"), ("array[U]", "gid([p])")),
            "array[P]",
            id="empty-literal",
        ),
        pytest.param("U", (("U", "r"), ("U -> P", "fp"), ("P -> U", "fp")), "text", id="both-ways"),
        pytest.param(
            "U",
            (("array[U]", "[r]"), ("U", "p"), ("U -> P", "fp")),
            "text",
            id="array-and-function",
        ),
        pytest.param("U", (("U", "r"), ("U -> U", "compose(res, fp)")), "text", id="composed"),
        pytest.param(
            "U",
            (("U", "t"), ("U -> U", "pk2(fp, compose(res, fp))")),
            "text",
            id="composed-sibling",
        ),
        pytest.param(
            "V", (("U", "p"), ("U", "r"), ("U -> V", "Fun(res).run")), "Id[text]", id="field"
        ),
        pytest.param(
            "V", (("U", "p"), ("U", "t"), ("Fun[U, V]", "Fun(res)")), "Id[text]", id="record"
        ),
        pytest.param(
            "V", (("U", "p"), ("U", "t"), ("U -> V", "apply(res, gid)")), "Id[text]", id="applied"
        ),
        pytest.param(
            "V",
            (("U", "p"), ("U", "r"), ("U -> V", "(if true => res | else => res)")),
            "Id[text]",
            id="branches-of-functions",
        ),
    ],
)
def test_every_argument_order_types_a_call_with_function_arguments_alike(
    tmp_path: Path,
    result: str,
    arguments: tuple[tuple[str, str], ...],
    expected: str | None,
) -> None:
    for index, order in enumerate(sorted(set(permutations(arguments)))):
        params = ", ".join(f"x{i}: {typ}" for i, (typ, _) in enumerate(order))
        generics = "U, V" if result == "V" else "U"
        definition = f'def call[{generics}]({params}) -> {result} = raise Abort(message = "")\n'
        body = f"  let joined = call({', '.join(argument for _, argument in order)})\n"
        typed = _types(tmp_path / str(index), _CONSUMERS + definition, body)
        assert typed == expected, order


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        pytest.param((("U", "p"), ("U", "r"), ("U -> unit", "say")), "p\nr\n", id="generic"),
        pytest.param((("U", "r"), ("U -> P", "gid"), ("U -> unit", "say")), "R<r>\n", id="one"),
        pytest.param((("U", "p"), ("U", "r"), ("U -> V", "say")), "p\nr\n", id="result"),
        pytest.param((("U", "r"), ("Fun[U, V]", "Fun(say)")), "R<r>\n", id="record"),
        pytest.param((("U", "r"), ("U -> V", "[say, say][0]")), "R<r>\n", id="array-of-functions"),
    ],
)
def test_every_argument_order_runs_the_same_instance(
    arguments: tuple[tuple[str, str], ...], expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ran = set()
    for order in sorted(set(permutations(arguments))):
        params = ", ".join(f"x{i}: {typ}" for i, (typ, _) in enumerate(order))
        names = [f"x{i}" for i in range(len(order))]
        values = [name for name, (typ, _) in zip(names, order) if typ == "U"]
        last = next(name for name, (_, argument) in zip(names, order) if "say" in argument)
        applied = f"({last}.run)" if order[names.index(last)][0].startswith("Fun") else last
        applications = "".join(f"  let _ = {applied}({value})\n" for value in values)
        generics = "U, V" if any("V" in typ for typ, _ in order) else "U"
        program = f"""
record Fun[A, B]
  run: A -> B
def gid[V](v: V) -> V = v
def say[V](v: V) -> unit = print "%{{v}}"
def call[{generics}]({params}) -> unit =
{applications}  ()
call({", ".join(argument for _, argument in order)})
"""
        runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
        result = run_inline_code(runtime, _PROGRAM + program)
        assert result.ok, result.diagnostics
        ran.add("".join(sorted(capsys.readouterr().out.splitlines(keepends=True))))
    assert ran == {expected}


@pytest.mark.parametrize("arguments", list(permutations(('voice("t")', "gid(known)"))))
def test_a_trait_value_is_made_for_the_exact_argument_its_sibling_states(
    arguments: tuple[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    program = f"""
trait Voice[A]
  def speak() -> unit
def gid[V](v: V) -> V = v
def voice[V](v: V) -> Voice[V] = Voice(speak = fn() => print "%{{v}}")
def both[U](first: Voice[U], second: Voice[U]) -> unit =
  first.speak()
  second.speak()
let known: Voice[R] = voice("r")
both({", ".join(arguments)})
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, _PROGRAM + program)
    assert result.ok, result.diagnostics
    assert sorted(capsys.readouterr().out.splitlines()) == ["R<r>", "R<t>"]


_TAGGED = """
def tagged[A](x: A, f: A -> Tag[A]) -> Tag[A] = f(x)
def fixed(v: P) -> P = v
def ref(v: R) -> R = v
"""


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        pytest.param("first(p, Fun(check), r)", "Checked[text]", id="record-first"),
        pytest.param("last(p, r, Fun(check))", "Checked[text]", id="record-last"),
        pytest.param("first(p, Fun(pk2(check, check)), r)", "Checked[text]", id="joined"),
        pytest.param("apply(r, compose(check, fixed))", None, id="composed-rejected"),
        pytest.param("tagged(p, gid)", "Tag[P]", id="tagged-function"),
        pytest.param("boxed(p, Fun(gid))", "Tag[P]", id="tagged-record"),
        pytest.param("apply(p, pk2(fixed, ref))", "text", id="joined-parameters"),
        pytest.param("f", "text -> text", id="joined-parameters-bound"),
    ],
)
def test_function_values_in_records_and_joins_type_like_the_functions(
    tmp_path: Path, expression: str, expected: str | None
) -> None:
    definitions = """
def first[A, B](x: A, f: Fun[A, B], y: A) -> B = raise Abort(message = "")
def last[A, B](x: A, y: A, f: Fun[A, B]) -> B = raise Abort(message = "")
def boxed[A](x: A, f: Fun[A, Tag[A]]) -> Tag[A] = raise Abort(message = "")
"""
    body = f"  let f = pk2(fixed, ref)\n  let joined = {expression}\n"
    assert _types(tmp_path, _CONSUMERS + _TAGGED + definitions, body) == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        pytest.param("crowded(p, crowd())", "P", id="takes-through-an-array"),
        pytest.param("crowded(r, crowd())", None, id="takes-only-its-own"),
        pytest.param("stocked(r, stock())", "text", id="takes-and-gives"),
        pytest.param("settled(fn(x) => x, holder())", "Tr[P]", id="takes-a-trait-value"),
    ],
)
def test_a_type_argument_converts_by_where_the_fields_take_and_give_it(
    tmp_path: Path, expression: str, expected: str | None
) -> None:
    definitions = """
record Crowd[A]
  eaters: array[Eat[A]]
record Stock[A]
  first: Eat[A]
  second: Eat[A]
  stored: Box[A]
def crowd() -> Crowd[P] = raise Abort(message = "")
def stock() -> Stock[P] = raise Abort(message = "")
def holder() -> Eat[Tr[P]] = raise Abort(message = "")
def crowded[A](x: A, crowd: Crowd[A]) -> A = x
def stocked[A](x: A, stock: Stock[A]) -> A = x
def settled[A](f: A -> A, holder: Eat[A]) -> A = raise Abort(message = "")
"""
    body = f"  let joined = {expression}\n"
    assert _types(tmp_path, _CONSUMERS + definitions, body) == expected


@pytest.mark.parametrize(
    "body",
    [
        "let out = first(t, Fun(check), r)",
        "let out = last(t, r, Fun(check))",
        "let out = first(t, Fun(pick(check, check)), r)",
        "let out = first(t, Fun(if true => check | else => check), r)",
        "let out = first(t, Fun(apply(check, gid)), r)",
    ],
)
def test_a_function_value_in_a_record_runs_alike(
    body: str, capsys: pytest.CaptureFixture[str]
) -> None:
    program = """
type Checked[T] = T
record Fun[A, B]
  run: A -> B
def check[V](v: V) -> Checked[V] =
  print "checked"
  v
def gid[V](v: V) -> V = v
def apply[A, B](x: A, f: A -> B) -> B = f(x)
def first[A, B](x: A, f: Fun[A, B], y: A) -> B = (f.run)(x)
def last[A, B](x: A, y: A, f: Fun[A, B]) -> B = (f.run)(x)
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, _PROGRAM + program + body + "\n")
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "checked\n"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("compose(fr, res)", id="generic-after"),
        pytest.param("compose(fr, id2)", id="generic-both-ends"),
        pytest.param("compose(if true => id2 | else => fr, id2)", id="branches"),
        pytest.param("compose(res, fp)", id="generic-before"),
    ],
)
@pytest.mark.parametrize("argument", ["[{}, fp]", "[fp, {}]", "[{}, fr]"])
def test_a_composed_function_joins_like_the_bound_one(
    tmp_path: Path, value: str, argument: str
) -> None:
    definitions = _CONSUMERS + (
        "def id2[V](v: V) -> V = v\n"
        'def call[U](a: array[U -> U], k: U -> unit) -> array[U] = raise Abort(message = "")\n'
    )
    literal = argument.format("x")
    bound = _types(
        tmp_path / "bound",
        definitions,
        f"  let x = {value}\n  let joined = call({literal}, eatt)\n",
    )
    for index, body in enumerate(
        (
            f"call({argument.format(value)}, eatt)",
            f"call(k = eatt, a = {argument.format(value)})",
        )
    ):
        inline = _types(tmp_path / str(index), definitions, f"  let joined = {body}\n")
        assert inline == bound, body
        assert bound is not None


_SIBLINGS = """
type Q = text
def res[V](x: V) -> Id[V] = x
def par[T](x: Id[T]) -> T = x
def fpt(x: P) -> Tag[P] = "x"
def ptf(x: P) -> R = "x"
def rr(x: R) -> R = x
def fpp(x: P) -> P = x
record Fun[A, B]
  run: A -> B
def mkf[A, B](f: A -> B) -> Fun[A, B] = Fun(f)
def two[T](a: T, b: T) -> T = a
def compose[A, B, C](f: A -> B, g: B -> C) -> A -> C = fn(x) => g(f(x))
def apply[A, B](x: A, f: A -> B) -> B = f(x)
"""


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param("two(mktag(), tag-r)", "Tag[R]", id="unknown-argument"),
        pytest.param("two(tag-r, mktag())", "Tag[R]", id="unknown-argument-after"),
        pytest.param("apply(r, gid(par))", "R", id="argument-of-a-generic-value"),
        pytest.param("apply(p, [res, res][0])", "Id[P]", id="indexed-generic"),
        pytest.param("if true => compose(rr, gid) | else => fpp", "text -> text", id="composed"),
        pytest.param("apply(r, apply(rr, gid))", "R", id="function-through-a-generic-one-accepted"),
        pytest.param("apply(p, apply(rr, gid))", None, id="function-through-a-generic-one"),
    ],
)
def test_functions_keep_their_parameters_and_arguments(
    tmp_path: Path, body: str, expected: str | None
) -> None:
    assert _types(tmp_path, _SIBLINGS, f"  let joined = {body}\n") == expected


@pytest.mark.parametrize(
    ("branches", "expected"),
    [
        pytest.param(("ptf", "gid"), "P -> text", id="function-and-generic"),
        pytest.param(("ptf", "par"), "P -> text", id="function-and-parameter-generic"),
        pytest.param(("Fun(tagof)", "mkf(fpt)"), "Fun[P, Tag[P]]", id="records"),
        pytest.param(("Fun(tagof)", "Fun(fpt)", "mkf(gid)"), "Fun[P, text]", id="three-records"),
    ],
)
def test_branch_and_element_order_do_not_decide_a_common_type(
    tmp_path: Path, branches: tuple[str, ...], expected: str
) -> None:
    typed = set()
    for index, order in enumerate(permutations(branches)):
        cases = "".join(f" | n == {i} => {value}" for i, value in enumerate(order[:-1]))
        for form, body in enumerate(
            (f"(if{cases} | else => {order[-1]})", f"[{', '.join(order)}]")
        ):
            typed.add(
                (form, _types(tmp_path / f"{index}{form}", _SIBLINGS, f"  let joined = {body}\n"))
            )
    assert typed == {(0, expected), (1, f"array[{expected}]")}


def test_unannotated_lambdas_are_checked_from_left_to_right(tmp_path: Path) -> None:
    definitions = "def both[A](f: unit -> A, g: unit -> A) -> A = f(())\n"
    assert _types(tmp_path / "l", definitions, "  let joined = both(fn(u) => 2.5, fn(u) => 1)\n")
    assert not _types(
        tmp_path / "r", definitions, "  let joined = both(fn(u) => 1, fn(u) => 2.5)\n"
    )


def test_a_generic_function_converts_to_a_function_type_between_siblings(tmp_path: Path) -> None:
    definitions = _CONSUMERS + "def take(f: R -> Name) -> unit = ()\n"
    assert _types(tmp_path, definitions, "  take(gid)\n  let joined = p\n") == "P"


def test_a_generic_function_taking_what_it_returns_through_an_alias_is_checked(
    tmp_path: Path,
) -> None:
    definitions = _CONSUMERS + (
        'def call[U](a: () -> U -> U, b: Id[U]) -> array[U] = raise Abort(message = "")\n'
    )
    assert _types(tmp_path, definitions, "  let joined = call(fn() => res, p)\n") == "array[P]"


def test_values_of_one_shape_that_cannot_be_one_type_are_rejected(tmp_path: Path) -> None:
    definitions = _SIBLINGS + "def size-of(x: text) -> int = 1\n"
    for index, body in enumerate(("[Fun(gid), mkf(size-of)]", "[mkf(size-of), Fun(gid)]")):
        assert _types(tmp_path / str(index), definitions, f"  let joined = {body}\n") is None


def test_a_parameter_passed_to_functions_stating_different_alias_arguments(tmp_path: Path) -> None:
    definitions = (
        "def eat-int(x: Tag[int]) -> unit = ()\n"
        "def eat-text(x: Tag[text]) -> unit = ()\n"
        "def call[U](f: U -> unit, g: U -> unit) -> array[U -> unit] = [f, g]\n"
    )
    assert _types(tmp_path, definitions, "  let joined = call(eat-int, eat-text)\n") == (
        "array[text -> unit]"
    )


def test_parameter_order_does_not_type_a_nested_generic_function(tmp_path: Path) -> None:
    signatures = (
        ("k: U -> unit, v: V, f: Fun[V, U]", "eatt, p, gid(Fun(gid))"),
        ("f: Fun[V, U], k: U -> unit, v: V", "gid(Fun(gid)), eatt, p"),
    )
    typed = {
        _types(
            tmp_path / str(index),
            _CONSUMERS + f'def call[U, V]({parameters}) -> U = raise Abort(message = "")\n',
            f"  let joined = call({arguments})\n",
        )
        for index, (parameters, arguments) in enumerate(signatures)
    }
    assert typed == {"text"}


def test_a_generic_result_lets_a_composed_parameter_be_known(tmp_path: Path) -> None:
    body = "  let f = compose(res, fp)\n  let joined = f(p)\n"
    assert _types(tmp_path, _CONSUMERS, body) == "P"


def test_the_order_of_constructed_arguments_does_not_decide_a_type(tmp_path: Path) -> None:
    declarations = "type Q = text\ntype QQ = Q\nenum Fo[A]\n  | Fa(f: A -> A)\n  | Fb(v: A)\n"
    parameters = (
        ("a: Opt[U]", "Opt::One((res(q) as P))"),
        ("b: Fo[U]", "Fo::Fa(res)"),
        ("c: Box[U -> U]", "Box(gid)"),
    )
    typed = set()
    for index, order in enumerate(permutations(parameters)):
        signature = ", ".join(parameter for parameter, _ in order)
        definitions = (
            f"{_CONSUMERS}{declarations}"
            f'def call[U]({signature}) -> array[U] = raise Abort(message = "")\n'
        )
        arguments = ", ".join(argument for _, argument in order)
        body = f'  let q: QQ = "q"\n  let joined = call({arguments})\n'
        typed.add(_types(tmp_path / str(index), definitions, body))
    assert typed == {"array[P]"}


_NAMED = """
type Name = text
type Ref = text
def clean(x: Ref) -> Ref = x
def title(x: Name) -> Name = x
def same[T](x: T) -> T = x
def compose[A, B, C](f: A -> B, g: B -> C) -> A -> C = fn(x) => g(f(x))
def apply[A, B](x: A, f: A -> B) -> B = f(x)
"""


def test_a_composed_branch_joins_a_function_of_a_sibling_alias(tmp_path: Path) -> None:
    body = "  let joined = if true => compose(clean, same) | else => title\n"
    body += '  let used = joined("a")\n'
    assert _types(tmp_path, _NAMED, body) is not None


def test_a_call_inside_a_lambda_keeps_what_it_decides(tmp_path: Path) -> None:
    body = '  let n: Name = "n"\n  let joined = fn(x: text) => apply(n, apply(clean, same))\n'
    assert _types(tmp_path, _NAMED, body) is None


def test_a_hinted_constructor_of_a_generic_function_in_every_order(tmp_path: Path) -> None:
    parameters = (
        ("v: V", "p"),
        ("f: U -> V", "fpp"),
        ("o: Opt[U -> U]", "Opt::One(gid)"),
        ("k: U -> unit", "eatt"),
    )
    typed = set()
    for index, order in enumerate(permutations(parameters)):
        signature = ", ".join(parameter for parameter, _ in order)
        definitions = (
            f'{_CONSUMERS}def call[U, V]({signature}) -> U -> V = raise Abort(message = "")\n'
        )
        arguments = ", ".join(argument for _, argument in order)
        body = f"  let fpp: P -> P = fp\n  let joined = call({arguments})\n"
        typed.add(_types(tmp_path / str(index), definitions, body))
    assert typed == {"text -> P"}


_SIBLING_TEXTS = """
type Name = text
type Ref = text
type Key[T] = text
record Fun[A, B]
  run: A -> B
enum Fe[A, B]
  | Mk(f: A -> B)
  | Kn(g: B -> A)
  | Both(f: A -> B, g: B -> A)
def res[V](x: V) -> Id[V] = x
def frr(x: R) -> R = x
def fpp(x: P) -> P = x
def same[T](x: T) -> T = x
def pk2[T](a: T, b: T) -> T = a
def cmpo[A, B, C](f: A -> B, g: B -> C) -> A -> C = fn(x) => g(f(x))
def apply[A, B](x: A, f: A -> B) -> B = f(x)
def up[A, B](f: A -> B) -> A -> Id[B] = f
def dn[A, B](f: Id[A] -> B) -> A -> B = f
def tagged[A](x: A, f: A -> Tag[A]) -> Tag[A] = f(x)
def key[T](x: T) -> Key[T] = "k"
def show-key[T](k: Key[T]) -> unit = ()
def need(f: P -> P) -> unit = ()
def run-on(f: Name -> Name) -> unit = ()
def open-ref(x: Ref) -> unit = ()
def settle-on[A](value: A, repair: Checked[A] -> A) -> A = value
"""


def _in_both_orders(
    tmp_path: Path, result: str, arguments: Sequence[tuple[str, str]], body: str = ""
) -> set[str | None]:
    """The types of a call passing each (parameter type, argument), over all parameter orders."""
    typed = set()
    spelled = result + " ".join(slot for slot, _ in arguments)
    variables = ", ".join(name for name in ("U", "V") if name in spelled)
    for index, order in enumerate(permutations(arguments)):
        parameters = ", ".join(f"x{i}: {slot}" for i, (slot, _) in enumerate(order))
        definitions = (
            f"{_SIBLING_TEXTS}def call[{variables}]({parameters}) -> {result} = "
            'raise Abort(message = "")\n'
        )
        call = f"call({', '.join(argument for _, argument in order)})"
        typed.add(_types(tmp_path / str(index), definitions, f"{body}  let joined = {call}\n"))
    return typed


@pytest.mark.parametrize(
    "arguments", list(permutations((("Choice[U, V]", "Made(pk2(check, key))"), ("V -> U", "back"))))
)
def test_functions_feeding_each_other_aliases_of_their_own_results_are_accepted(
    tmp_path: Path, arguments: tuple[tuple[str, str], ...]
) -> None:
    params = ", ".join(f"x{i}: {typ}" for i, (typ, _) in enumerate(arguments))
    definitions = f"""
type Key[T] = text
enum Choice[A, B]
  | Made(run: A -> B)
  | Other
def key[T](x: T) -> Key[T] = "k"
def unwrapped[A, B](f: Id[A] -> B) -> A -> B = f
def call[U, V]({params}) -> array[U] = []
"""
    given = ", ".join(argument for _, argument in arguments).replace("back", "unwrapped(check)")

    typed = _types(tmp_path, _CONSUMERS + definitions, f"  let joined = call({given})\n")

    assert typed is not None and typed.startswith("array[")


def test_a_cycle_being_valued_does_not_take_the_alias_of_its_context(tmp_path: Path) -> None:
    body = '  let name: Name = "n"\n  let joined = apply(settle-on(check(name), same), open-ref)\n'
    assert _types(tmp_path, _SIBLING_TEXTS, body) is None


def test_the_order_does_not_decide_how_often_an_alias_wraps_a_result(tmp_path: Path) -> None:
    typed = _in_both_orders(
        tmp_path, "Box[V]", (("U -> V", "up(res)"), ("U", "p"), ("V -> unit", "fn(k) => ()"))
    )
    assert typed == {"Box[Id[Id[P]]]"}


def test_an_enum_of_several_members_is_typed_alike_in_every_order(tmp_path: Path) -> None:
    typed = _in_both_orders(tmp_path, "Box[U]", (("Fe[U, V]", "Fe::Mk(gid)"), ("V", "r")))
    assert typed == {"Box[R]"}


def test_a_member_widened_into_a_solved_enum_passes_on_to_its_function(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}record Two[A, B]
def mkfe[U, V](u: U, v: V) -> Fe[U, V] = raise Abort(message = "")
def pick[T](a: T, b: T) -> T = a
def inner[U, V](a: Fe[U, V], b: Fe[U, V], v: V) -> Two[U, V] = raise Abort(message = "")
"""
    body = "  let joined = inner(pick(mkfe(r, r), Fe::Mk(res)), mkfe(r, r), r)\n"
    assert _types(tmp_path / "solved", definitions, body) == "Two[R, R]"
    member = f'{definitions}def made() -> Fe::Mk[R, R] = raise Abort(message = "")\n'
    body = "  let joined = inner(made(), mkfe(r, r), r)\n"
    assert _types(tmp_path / "declared", member, body) == "Two[R, R]"
    body = "  let joined = inner(pick(mkfe(r, r), made()), mkfe(r, r), r)\n"
    assert _types(tmp_path / "declared-solved", member, body) == "Two[R, R]"


def test_an_offer_waits_for_what_a_compound_parameter_takes(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}def first[V](v: array[V]) -> V = v[0]
def tagged-first[A](x: A, f: array[A] -> Tag[A]) -> Tag[A] = f([x])
"""
    assert _types(tmp_path, definitions, "  let joined = tagged-first(r, first)\n") == "Tag[R]"


def test_a_function_composed_of_the_slot_it_must_feed_is_read_to_an_end(tmp_path: Path) -> None:
    typed = _in_both_orders(
        tmp_path, "Box[U]", (("U -> Tag[U]", "gid"), ("V -> U", "cmpo(tagof, res)"))
    )
    assert typed == {"Box[text]"}


@pytest.mark.parametrize(
    "call",
    [
        "run-on(same(check))",
        "need(pk2(res, gid))",
        "need(dn(res))",
        "need(cmpo(gid, res))",
        "need(cmpo(res, gid))",
        "show-key(same(key(name)))",
    ],
)
def test_the_expected_type_fills_through_an_inner_call(tmp_path: Path, call: str) -> None:
    body = f'  let name: Name = "n"\n  {call}\n  let joined = p\n'
    assert _types(tmp_path, _SIBLING_TEXTS, body) == "P"


@pytest.mark.parametrize(
    ("context", "call"),
    [
        pytest.param("Tag[int]", "mktag()", id="phantom"),
        pytest.param("array[Wrapped[Tr[Name]]]", "tags()", id="trait-argument"),
    ],
)
def test_the_expected_type_solves_what_only_an_alias_mentions(
    tmp_path: Path, context: str, call: str
) -> None:
    definitions = f"""{_SIBLING_TEXTS}type Wrapped[T] = Tag[T]
def tags[T]() -> array[Tag[Tr[T]]] = []
def fits(x: {context}) -> {context} = x
"""
    assert _types(tmp_path, definitions, f"  let joined = fits({call})\n") == context


@pytest.mark.parametrize(
    ("argument", "accepted"),
    [
        pytest.param("gid", True, id="generic"),
        pytest.param("gid(frr)", False, id="instantiated"),
        pytest.param("pk2(frr, frr)", False, id="joined"),
        pytest.param("Fun(frr).run", False, id="field"),
    ],
)
def test_a_stated_result_is_not_offered_to_a_sibling(
    tmp_path: Path, argument: str, accepted: bool
) -> None:
    typed = _in_both_orders(tmp_path, "Box[U]", (("U -> P", argument), ("U", "r")))
    assert typed == ({"Box[R]"} if accepted else {None})


def test_a_generic_function_is_hinted_alike_before_and_after_an_alias(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}def norm(n: Name) -> Name = n
def both[A, B](f: A -> B, g: A -> B) -> A -> B = f
"""
    typed = {
        _types(tmp_path / str(index), definitions, f"  let joined = both({operands})\n")
        for index, operands in enumerate(("norm, dn(same)", "dn(same), norm"))
    }
    assert len(typed) == 1, typed
    assert None not in typed


@pytest.mark.parametrize("call", ["both", "both::[text]"])
def test_an_unvalued_function_argument_is_checked_with_what_fills_it(
    tmp_path: Path, call: str
) -> None:
    definitions = f"""{_SIBLING_TEXTS}def both[T](f: Checked[T] -> unit, g: T -> unit) -> text = "t"
def use-name(n: Name) -> unit = ()
def use-ref(r: Ref) -> unit = ()
"""
    assert _types(tmp_path, definitions, f"  let joined = {call}(use-name, use-ref)\n") is None


@pytest.mark.parametrize("key", ["key(name)", "same(key(name))"])
def test_an_alias_argument_is_related_to_a_slot_solved_only_in_structure(
    tmp_path: Path, key: str
) -> None:
    definitions = f"""{_SIBLING_TEXTS}def describe[T](k: Key[T], x: T) -> text = "t"
"""
    body = f'  let name: Name = "n"\n  let ref: Ref = "r"\n  let joined = describe({key}, ref)\n'
    assert _types(tmp_path, definitions, body) == "text"


def test_a_call_over_functions_of_an_unknown_type_is_typed_alike_in_every_order(
    tmp_path: Path,
) -> None:
    declarations = f"""{_SIBLING_TEXTS}record Two[A, B]
enum Fo[A]
  | Fa(f: A -> A)
def unfo[A](f: Fo[A]) -> A -> A = raise Abort(message = "")
def ptf(x: P) -> R = "x"
def par[T](x: Id[T]) -> T = x
"""
    arguments = (
        ("V -> U", "unfo(Fo::Fa(gid))"),
        ("array[U -> U]", "[up(par), fn(x: P) => gid(x)]"),
        ("array[V -> U]", "[tagof, ptf]"),
    )
    typed = set()
    for index, order in enumerate(permutations(arguments)):
        parameters = ", ".join(f"x{i}: {slot}" for i, (slot, _) in enumerate(order))
        definitions = (
            f'{declarations}def call[U, V]({parameters}) -> Two[U, V] = raise Abort(message = "")\n'
        )
        call = f"call({', '.join(argument for _, argument in order)})"
        typed.add(_types(tmp_path / str(index), definitions, f"  let joined = {call}\n"))
    assert len(typed) == 1, typed
    assert None not in typed


def test_a_filled_chain_is_read_below_the_wrappers_around_it(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}def twice[T](x: T) -> Checked[Checked[T]] = x
def start[T](f: Checked[T] -> Checked[T], use: T -> unit) -> T -> unit = use
def use-name(n: Name) -> unit = ()
"""
    body = "  let joined = start(twice, use-name)\n"
    assert _types(tmp_path, definitions, body) == "Checked[Checked[Name]] -> unit"


def test_an_argument_beside_the_one_being_read_is_read_as_usual(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}type Marked[A, B] = A
def marked[T, U](x: T, u: U) -> Marked[Marked[T, U], U] = x
def start[T, U](f: (Marked[T, U], U) -> Marked[T, U], use: T -> unit, u: U) -> T -> unit = use
def use-name(n: Name) -> unit = ()
"""
    body = "  let joined = start(marked, use-name, r)\n"
    assert _types(tmp_path, definitions, body) == "Marked[Marked[Name, R], R] -> unit"


@pytest.mark.parametrize("uses", ["use-checked, use-name", "use-name, use-checked"])
def test_alias_arguments_asked_by_two_functions_are_joined(tmp_path: Path, uses: str) -> None:
    definitions = f"""{_SIBLING_TEXTS}def start[T](f: T -> unit, g: T -> unit) -> T -> unit = f
def use-name(x: Checked[Name]) -> unit = ()
def use-checked(x: Checked[Checked[Name]]) -> unit = ()
"""
    body = f"  let joined = start({uses})\n"
    assert _types(tmp_path, definitions, body) == "Checked[Name] -> unit"
