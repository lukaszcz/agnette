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
    assert len(set(outcomes.values())) == 1, outcomes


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


def test_a_value_of_unknown_alias_arguments_takes_the_others(tmp_path: Path) -> None:
    body = "  let joined = pk(pk(mktag(), tag-n), tag-n)\n"
    assert _types(tmp_path, "", body) == "Tag[int]"
