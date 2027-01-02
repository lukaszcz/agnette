"""Aliases never depend on the order in which a call's constraints are met."""

import re
from collections.abc import Iterable, Mapping, Sequence
from itertools import permutations
from pathlib import Path
from textwrap import indent

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.diagnostics import AglTypeError
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.syntax.nodes import Block, FuncDef, Item, LetDecl, ScopeRegion
from agnette.agl.typecheck.env import CheckedModule
from tests._agl_helpers import check_agl_program, run_inline_code
from tests.agl.qualifier_support import span_text

# The definitions and the body of a probed function.
type _Probe = tuple[str, str]

_END = "-- end --"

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


def _probe(definitions: str, body: str) -> str:
    return f"{definitions}\ndef probe({_PARAMETERS}) -> unit =\n{body}  ()\n"


def _last_let_type(module: CheckedModule, items: Iterable[Item]) -> str:
    """The type of the last ``let`` of the function ``probe`` among *items*."""
    probe = next(item for item in items if isinstance(item, FuncDef) and item.name == "probe")
    assert isinstance(probe.body, Block)
    let = [item for item in probe.body.items if isinstance(item, LetDecl)][-1]
    return repr(module.node_types[let.value.node_id])


def _types(tmp_path: Path, definitions: str, body: str) -> str | None:
    """The type of the last ``let`` of *body*, or ``None`` if it is rejected."""
    source = f"{_DECLARATIONS}{_probe(definitions, body)}()\n"
    try:
        checked = check_agl_program(tmp_path, {"entry": source})
    except AglTypeError:
        return None
    module = checked.modules[ENTRY_ID]
    return _last_let_type(module, module.resolved.program.body.items)


def _accepted_types(tmp_path: Path, shared: str, probes: Iterable[_Probe]) -> list[str]:
    """The type of the last ``let`` of each probe's body, each in a scope of one program."""
    scopes = "".join(
        f"scope Probe{index}\n{indent(_probe(definitions, body), '  ')}end Probe{index}\n"
        for index, (definitions, body) in enumerate(probes)
    )
    source = f"{_DECLARATIONS}{shared}{scopes}()\n"
    module = check_agl_program(tmp_path, {"entry": source}).modules[ENTRY_ID]
    return [
        re.sub(r"\bProbe\d+::", "", _last_let_type(module, region.items))
        for region in module.resolved.program.body.items
        if isinstance(region, ScopeRegion)
    ]


def _assert_outcomes(
    tmp_path: Path, expected: Mapping[_Probe, str | None], shared: str = ""
) -> None:
    """Assert the type of the last ``let`` of each probe's body, or that it is rejected (``None``).

    Every probe sees the *shared* definitions.
    """
    accepted = [probe for probe, typ in expected.items() if typ is not None]
    outcomes: dict[_Probe, str | None] = {}
    if accepted:
        found = _accepted_types(tmp_path / "accepted", shared, accepted)
        outcomes |= zip(accepted, found, strict=True)
    for index, probe in enumerate(probe for probe, typ in expected.items() if typ is None):
        definitions, body = probe
        outcomes[probe] = _types(tmp_path / str(index), shared + definitions, body)
    assert outcomes == dict(expected)


def _assert_types(
    tmp_path: Path, expected: Mapping[str, str | None], definitions: str = "", before: str = ""
) -> None:
    """Assert the type of each expression after the lines *before*, or ``None`` if rejected."""
    _assert_outcomes(
        tmp_path,
        {("", f"{before}  let joined = {value}\n"): typ for value, typ in expected.items()},
        definitions,
    )


def _ordered_calls(
    result: str, arguments: Sequence[tuple[str, str]], *, bound: bool = False, body: str = ""
) -> list[_Probe]:
    """A call of a generic function for every order of its (parameter type, argument) pairs."""
    probes: list[_Probe] = []
    spelled = " ".join((result, *(typ for typ, _ in arguments)))
    variables = "U, V" if re.search(r"\bV\b", spelled) else "U"
    for order in sorted(set(permutations(arguments))):
        params = ", ".join(f"x{i}: {typ}" for i, (typ, _) in enumerate(order))
        definition = f'def call[{variables}]({params}) -> {result} = raise Abort(message = "")\n'
        given = [argument for _, argument in order]
        lets = body
        if bound:
            lets += "".join(f"  let a{i} = {argument}\n" for i, argument in enumerate(given))
            given = [f"a{i}" for i in range(len(given))]
        probes.append((definition, f"{lets}  let joined = call({', '.join(given)})\n"))
    return probes


def _values(*arguments: str) -> tuple[tuple[str, str], ...]:
    return tuple(("U", argument) for argument in arguments)


def _assert_printed(
    capsys: pytest.CaptureFixture[str],
    program: str,
    runs: Iterable[tuple[str, str]],
    *,
    in_any_order: bool = False,
) -> None:
    """Assert what each body after *program* prints, every body in a block of one run."""
    runs = dict(runs)
    blocks = "".join(
        f"def run{index}() -> unit =\n{indent(body, '  ')}  ()\nrun{index}()\nprint({_END!r})\n"
        for index, body in enumerate(runs)
    ).replace("'", '"')
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, program + blocks)
    assert result.ok, result.diagnostics
    printed = capsys.readouterr().out.split(f"{_END}\n")[:-1]

    def shown(out: str) -> list[str]:
        lines = out.splitlines()
        return sorted(lines) if in_any_order else lines

    assert dict(zip(runs, map(shown, printed), strict=True)) == {
        body: shown(expected) for body, expected in runs.items()
    }


def test_every_argument_order_types_a_call_alike(tmp_path: Path) -> None:
    expected: dict[_Probe, str | None] = {}
    for result, arguments, typ in [
        (
            "U",
            _values("p", "p"),
            "P",
        ),
        (
            "U",
            _values("p", "r"),
            "text",
        ),
        (
            "U",
            _values("p", "pp", "ip"),
            "P",
        ),
        (
            "U",
            _values("id1(p)", "r"),
            "text",
        ),
        (
            "array[U]",
            _values("check(p)", "check(r)"),
            "array[text]",
        ),
        (
            "U",
            _values("check(p)", "p"),
            "P",
        ),
        (
            "U",
            _values("gid(gid(p))", "gid(r)", "t"),
            "text",
        ),
        (
            "U",
            _values("[p][0]", "r"),
            "text",
        ),
        (
            "U",
            _values("(if true => p | else => r)", "p"),
            "text",
        ),
        (
            "array[U]",
            _values("[p, r]", "[p]"),
            "array[array[text]]",
        ),
        (
            "U",
            (("U", "tag-n"), ("U", "mktag()"), ("U", "tag-t")),
            None,
        ),
        (
            "U",
            _values("wrap(p)", "tr"),
            None,
        ),
        (
            "U",
            _values("tp", "tt"),
            None,
        ),
        (
            "U",
            _values("gid(tp)", "tr"),
            None,
        ),
        (
            "array[U]",
            _values("[tp]", "[wrap(p)]"),
            "array[array[Tr[P]]]",
        ),
        (
            "U",
            (("Tr[U]", "tp"), ("U", "r")),
            None,
        ),
        (
            "U",
            (("Tr[U]", "gid(tp)"), ("U", "p"), ("U", "t")),
            "P",
        ),
        (
            "U",
            (("Nm[U]", "np"), ("U", "r")),
            None,
        ),
        (
            "U",
            (("Nm[U]", "gid(np)"), ("U", "r")),
            None,
        ),
        (
            "U",
            (("U", "r"), ("U", "read(np)")),
            "text",
        ),
        (
            "U",
            (("U", "np"), ("U", "nt")),
            None,
        ),
        (
            "U",
            _values("check(ip)", "check(ip)"),
            "Checked[Id[P]]",
        ),
        (
            "U",
            _values("checked", "again"),
            "Checked[P]",
        ),
        (
            "array[U]",
            _values("check(p)", "check(r)", "check(pp)"),
            "array[text]",
        ),
        (
            "Bag[U]",
            (("Bag[U]", "Box(count)"), ("U", "p")),
            "Bag[P]",
        ),
        (
            "Tr[U]",
            (("Tr[U]", "wrap(tp)"), ("Tr[U]", "getv(wrap(tp))")),
            None,
        ),
        (
            "Box[U]",
            (("array[Tr[U]]", "[pk(tpp, tpp), tr]"), ("Box[U]", "br")),
            None,
        ),
        (
            "Box[U]",
            (("U", "(if true => gid(t) | else => gid(p))"), ("Tr[U]", "tr")),
            "Box[R]",
        ),
    ]:
        for bound in (False, True):
            expected |= dict.fromkeys(_ordered_calls(result, arguments, bound=bound), typ)
    _assert_outcomes(tmp_path, expected)


def test_calls_with_no_let_form_and_results_that_state_nothing(tmp_path: Path) -> None:
    expected: dict[_Probe, str | None] = {}
    for result, arguments, typ in [
        (
            "U",
            (("U", "tag-n"), ("U", "mktag()")),
            "Tag[int]",
        ),
        (
            "U",
            (("U", "check(ip)"), ("U -> U", "fn(x) => x")),
            "Checked[Id[P]]",
        ),
        (
            "U",
            _values("wrap(p)", "wrap(r)"),
            "Tr[text]",
        ),
        (
            "U",
            _values("wrap(p)", "wrap(t)", "mk()"),
            "Tr[text]",
        ),
        (
            "U",
            _values("wrap(p)", "tt"),
            "Tr[text]",
        ),
        (
            "U",
            (("Tr[U]", "wrap(p)"), ("U", "r")),
            "text",
        ),
        (
            "array[U]",
            (("array[Box[U]]", "[mkbox(), mkbox()]"), ("U", "r")),
            "array[R]",
        ),
        (
            "U",
            (("Box[Tr[U]]", "br"), ("U -> U", "gid")),
            "R",
        ),
    ]:
        expected |= dict.fromkeys(_ordered_calls(result, arguments), typ)
    _assert_outcomes(tmp_path, expected)


def test_every_element_order_types_a_common_type_alike(tmp_path: Path) -> None:
    expected: dict[str, str | None] = {}
    for elements, typ in [
        (
            ("wrap(p)", "tt"),
            "Tr[text]",
        ),
        (
            ("wrap(p)", "wrap(t)", "mk()"),
            "Tr[text]",
        ),
        (
            ("tp", "wrap(p)", "mk()"),
            "Tr[P]",
        ),
        (
            ("tp", "tt"),
            None,
        ),
        (
            ("wrap(p)", "wrap(r)"),
            "Tr[text]",
        ),
        (
            ("read(gid(np))", "r"),
            "text",
        ),
        (
            ("gid(tp)", "tt"),
            None,
        ),
    ]:
        for order in permutations(elements):
            expected |= _element_forms(order, typ)
    _assert_types(tmp_path, expected)


def _element_forms(order: Sequence[str], typ: str | None) -> dict[str, str | None]:
    """An array and a conditional of *order*, with their types when the common type is *typ*."""
    branches = " | ".join(f"n == {i} => {element}" for i, element in enumerate(order[:-1]))
    return {
        f"[{', '.join(order)}]": typ and f"array[{typ}]",
        f"(if {branches} | else => {order[-1]})": typ,
    }


def test_deeply_nested_generic_alias_results_type_check(tmp_path: Path) -> None:
    expressions = ("check(" * 40 + "p" + ")" * 40, "check(Box(" * 30 + "p" + "))" * 30)
    probes = [("", f"  let joined = {expression}\n") for expression in expressions]
    assert all(_accepted_types(tmp_path, "", probes))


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


def test_the_instances_of_inner_calls_do_not_depend_on_argument_order(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assert_printed(
        capsys,
        _PROGRAM,
        [
            (
                'let a = pick(shown("first", p), r)\nlet b = pick(r, shown("second", p))\n',
                "first: P<p>\nsecond: P<p>\n",
            ),
            (
                "let a = pick(nam(p), r)\nlet b = pick(r, nam(p))\nlet c = [nam(p), r]\n"
                "let d = [r, nam(p)]\nlet e = if true => nam(p) | else => r\n",
                "Nm-P\n" * 5,
            ),
            (
                "let a: text = nam(p)\nlet b: P = nam(t)\n",
                "Nm-P\nNm-text\n",
            ),
            (
                'print(pair(rd("x", tk), p))\nprint(pair(p, rd("x", tk)))\n',
                '["tok:x", "p"]\n["p", "tok:x"]\n',
            ),
        ],
    )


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


def test_functions_passed_as_values_keep_the_aliases_they_are_applied_to(tmp_path: Path) -> None:
    _assert_types(
        tmp_path,
        dict(
            [
                (
                    "apply(r, gid)",
                    "R",
                ),
                (
                    "apply(p, gid)",
                    "P",
                ),
                (
                    "[r].map(gid)",
                    "array[R]",
                ),
                (
                    "apply(p, Box)",
                    "Box[P]",
                ),
                (
                    "[p].map(Box)",
                    "array[Box[P]]",
                ),
                (
                    "apply(p, if true => gid | else => gid)",
                    "P",
                ),
                (
                    "every(r, [gid, gid])",
                    "R",
                ),
                (
                    "held(r, Fun(gid))",
                    "R",
                ),
                (
                    "twice(r, gid2)",
                    "R",
                ),
                (
                    "compose(fixed, gid)",
                    "P -> P",
                ),
                (
                    "compose(gid, fixed)",
                    "P -> P",
                ),
                (
                    "both(p, gid, r)",
                    "text",
                ),
                (
                    "tagged(r, gid)",
                    "Tag[R]",
                ),
                (
                    "tagged(r, if true => gid | else => gid)",
                    "Tag[R]",
                ),
                (
                    "back(r, take-fixed)",
                    "text",
                ),
                (
                    "apply(t, fixed)",
                    "P",
                ),
                (
                    "apply(r, fixed)",
                    None,
                ),
                (
                    "apply(r, if true => fixed | else => fixed)",
                    None,
                ),
                (
                    "every(r, [fixed])",
                    None,
                ),
                (
                    "held(r, Fun(fixed))",
                    None,
                ),
                (
                    "twice(r, fixed2)",
                    None,
                ),
                (
                    "compose(ref, fixed)",
                    None,
                ),
            ]
        ),
        _APPLIERS,
    )


def test_a_generic_function_value_does_not_make_arguments_depend_on_order(tmp_path: Path) -> None:
    probes = [
        probe
        for arguments in [
            (("array[U]", "[p]"), ("U", "apply(r, gid)")),
            (("array[U]", "[p]"), ("U", "[r].map(gid)[0]")),
            (("U", "p"), ("U", "apply(r, if true => gid | else => gid)")),
            (("U", "[p].map(fn(x) => x)[0]"), ("U", "held(t, Fun(fn(x) => x))")),
        ]
        for bound in (False, True)
        for probe in _ordered_calls("U", arguments, bound=bound)
    ]
    _assert_outcomes(tmp_path, dict.fromkeys(probes, "text"), _APPLIERS)


def test_a_generic_function_value_runs_the_instance_of_what_it_is_applied_to(
    capsys: pytest.CaptureFixture[str],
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
    expressions = [
        "apply(r, lg)",
        "[r].map(lg)",
        "apply(r, if true => lg | else => lg)",
        "every(r, [lg, lg])",
        "apply-held(r, Fun(lg))",
        "compose(lg, gid)(r)",
        "[r].map(if true => lg | else => Fun(lg).run)[0]",
        "apply(r, [Fun(lg).run, lg][0])",
    ]
    _assert_printed(
        capsys,
        _PROGRAM + program,
        [(f"let out = {expression}\n", "R<r>\n") for expression in expressions],
    )


_APPLICATIONS = """
type Pw[X, Y] = X
record Two[A, B]
  a: A
  b: B

def mk1[V](v: V) -> Two[Pw[V, P], Pw[V, R]] = Two(v, v)
def mk2[V](v: V) -> Two[Pw[V, R], Pw[V, P]] = Two(v, v)
def same[U](x: Two[U, U]) -> U = x.a
"""


def test_two_applications_of_an_alias_are_both_met(tmp_path: Path) -> None:
    bodies = [
        body
        for make in ("mk1", "mk2")
        for body in (
            f"  let joined = same({make}(t))\n",
            f"  let made = {make}(t)\n  let joined = same(made)\n",
        )
    ]
    expected = dict.fromkeys((("", body) for body in bodies), "Pw[text, text]")
    _assert_outcomes(tmp_path, expected, _APPLICATIONS)


def test_parameters_met_in_alias_arguments_do_not_depend_on_argument_order(tmp_path: Path) -> None:
    probes = [
        probe
        for arguments in [
            (("Tag[U]", "tagof(p)"), ("Tag[U]", "tag-r")),
            (("Opt[Tag[U]]", "Opt::One(gid(tag-t))"), ("U", "r")),
            (("Opt[Tag[U]]", "Opt::One(tagof(t))"), ("U", "(if true => gid(p) | else => p)")),
        ]
        for probe in _ordered_calls("unit", arguments)
    ]
    _assert_outcomes(tmp_path, dict.fromkeys(probes, "unit"))


def test_a_result_that_does_not_fit_its_context_is_an_ordinary_mismatch(tmp_path: Path) -> None:
    bodies = [
        "let joined: Tr[text] = gid(tp)\n",
        "let joined: Tr[text] = id1(tp)\n",
        "let joined: array[Tr[text]] = [gid(tp)]\n",
        "let joined: Tr[text] = pk(tp, wrap(p))\n",
    ]
    _assert_outcomes(tmp_path, {("", f"  {body}"): None for body in bodies})


def test_a_value_keeps_the_arguments_it_states_through_generic_calls(tmp_path: Path) -> None:
    definitions = """
def held() -> array[Tr[P]] = raise Abort(message = "")
def taker() -> Tr[P] -> unit = raise Abort(message = "")
def eater() -> array[P] -> unit = raise Abort(message = "")
"""
    values = [
        ("tp", "Tr[P]", "Tr[text]"),
        ("held()", "array[Tr[P]]", "array[Tr[text]]"),
        ("held()", "array[Tr[P]]", "array[Tr[PP]]"),
        ("Box(tp)", "Box[Tr[P]]", "Box[Tr[text]]"),
        ("taker()", "Tr[P] -> unit", "Tr[R] -> unit"),
        ("eater()", "array[P] -> unit", "array[R] -> unit"),
    ]
    expected: dict[_Probe, str | None] = {}
    for wrapping in [
        "{}",
        "gid({})",
        "gid(gid({}))",
        "pk(gid({0}), gid({0}))",
    ]:
        for value, stated, other in values:
            call = wrapping.format(value)
            expected["", f"  let joined: {stated} = {call}\n"] = stated
            expected["", f"  let joined: {other} = {call}\n"] = None
    _assert_outcomes(tmp_path, expected, definitions)


def test_a_function_passed_along_takes_the_trait_arguments_of_its_value(tmp_path: Path) -> None:
    types = [
        "Tr[Id[Box[P]]]",
        "Tr[Box[Id[Box[P]]]]",
        "int -> Tr[Id[Box[P]]]",
        "array[Tr[Id[array[int]]]]",
    ]
    expected: dict[_Probe, str | None] = {
        (
            f'def stating() -> {stated} = raise Abort(message = "")\n',
            "  let joined = passed(stating(), gid)\n",
        ): stated
        for stated in types
    }
    _assert_outcomes(tmp_path, expected, "def passed[A](value: A, f: A -> A) -> A = f(value)\n")


def test_values_stating_different_trait_arguments_disagree_through_generic_calls(
    tmp_path: Path,
) -> None:
    _assert_types(tmp_path, {"pk(gid([tp]), gid([tt]))": None})


def test_a_value_of_unknown_alias_arguments_takes_the_others(tmp_path: Path) -> None:
    _assert_types(tmp_path, {"pk(pk(mktag(), tag-n), tag-n)": "Tag[int]"})


def test_an_unknown_argument_of_an_alias_is_inferred_from_the_slot(tmp_path: Path) -> None:
    probes = [
        probe
        for slot, argument in [
            (
                "Tag[U]",
                "mktag()",
            ),
            (
                "array[Tag[U]]",
                "[mktag()]",
            ),
            (
                "array[Tag[U]]",
                "gid([mktag()])",
            ),
            (
                "Box[Tag[U]]",
                "Box(mktag())",
            ),
            (
                "Opt[Tag[U]]",
                "Opt::One(mktag())",
            ),
            (
                "U -> Tag[U]",
                "fn(x) => mktag()",
            ),
            (
                "array[Tag[U]]",
                "[mktag(), mktag()]",
            ),
            (
                "array[Tag[U]]",
                "pk([mktag()], [mktag()])",
            ),
            (
                "Tag[U]",
                "(if true => mktag() | else => mktag())",
            ),
            (
                "Tag[U]",
                "(if true => mktag() | else => tagof(p))",
            ),
            (
                "array[Tag[array[U]]]",
                "[mktags(), mktags()]",
            ),
        ]
        for probe in _ordered_calls("Tag[U]", ((slot, argument), ("U", "p")))
    ]
    declarations = 'def mktags[V]() -> Tag[array[V]] = "x"\n'
    _assert_outcomes(tmp_path, dict.fromkeys(probes, "Tag[P]"), declarations)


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


def test_every_argument_order_types_a_call_with_function_arguments_alike(tmp_path: Path) -> None:
    expected: dict[_Probe, str | None] = {}
    for result, arguments, typ in [
        (
            "U",
            (("U", "r"), ("U", "t"), ("U -> unit", "eatp")),
            "text",
        ),
        (
            "U",
            (("U", "r"), ("U", "p"), ("U -> unit", "eatp")),
            "text",
        ),
        (
            "U",
            (("U", "p"), ("U", "p"), ("U -> unit", "eatr")),
            None,
        ),
        (
            "U",
            (("U", "pp"), ("Eat[U]", "Eat(eatt)")),
            "PP",
        ),
        (
            "U",
            (("U", "(if true => pp | else => ip)"), ("Eat[U]", "Eat(eatt)")),
            "P",
        ),
        (
            "U",
            (("U", "(if true => pp | else => ip)"), ("U -> unit", "eatt")),
            "P",
        ),
        (
            "U",
            (("array[U]", "[pp, p]"), ("U -> unit", "eatp")),
            "P",
        ),
        (
            "array[U]",
            (("array[U]", "[]"), ("U -> unit", "eatt"), ("array[U]", "gid([p])")),
            "array[P]",
        ),
        (
            "U",
            (("U", "r"), ("U -> P", "fp"), ("P -> U", "fp")),
            "text",
        ),
        (
            "U",
            (("array[U]", "[r]"), ("U", "p"), ("U -> P", "fp")),
            "text",
        ),
        (
            "U",
            (("U", "r"), ("U -> U", "compose(res, fp)")),
            "text",
        ),
        (
            "U",
            (("U", "t"), ("U -> U", "pk2(fp, compose(res, fp))")),
            "text",
        ),
        (
            "V",
            (("U", "p"), ("U", "r"), ("U -> V", "Fun(res).run")),
            "Id[text]",
        ),
        (
            "V",
            (("U", "p"), ("U", "t"), ("Fun[U, V]", "Fun(res)")),
            "Id[text]",
        ),
        (
            "V",
            (("U", "p"), ("U", "t"), ("U -> V", "apply(res, gid)")),
            "Id[text]",
        ),
        (
            "V",
            (("U", "p"), ("U", "r"), ("U -> V", "(if true => res | else => res)")),
            "Id[text]",
        ),
    ]:
        expected |= dict.fromkeys(_ordered_calls(result, arguments), typ)
    _assert_outcomes(tmp_path, expected, _CONSUMERS)


def test_every_argument_order_runs_the_same_instance(capsys: pytest.CaptureFixture[str]) -> None:
    definitions: list[str] = []
    runs: list[tuple[str, str]] = []
    for arguments, expected in [
        (
            (("U", "p"), ("U", "r"), ("U -> unit", "say")),
            "p\nr\n",
        ),
        (
            (("U", "r"), ("U -> P", "gid"), ("U -> unit", "say")),
            "R<r>\n",
        ),
        (
            (("U", "p"), ("U", "r"), ("U -> V", "say")),
            "p\nr\n",
        ),
        (
            (("U", "r"), ("Fun[U, V]", "Fun(say)")),
            "R<r>\n",
        ),
        (
            (("U", "r"), ("U -> V", "[say, say][0]")),
            "R<r>\n",
        ),
    ]:
        for order in sorted(set(permutations(arguments))):
            params = ", ".join(f"x{i}: {typ}" for i, (typ, _) in enumerate(order))
            names = [f"x{i}" for i in range(len(order))]
            values = [name for name, (typ, _) in zip(names, order) if typ == "U"]
            last = next(name for name, (_, argument) in zip(names, order) if "say" in argument)
            applied = f"({last}.run)" if order[names.index(last)][0].startswith("Fun") else last
            applications = "".join(f"  let _ = {applied}({value})\n" for value in values)
            generics = "U, V" if any("V" in typ for typ, _ in order) else "U"
            name = f"call{len(definitions)}"
            definitions.append(f"def {name}[{generics}]({params}) -> unit =\n{applications}  ()\n")
            runs.append((f"{name}({', '.join(argument for _, argument in order)})\n", expected))
    program = """
record Fun[A, B]
  run: A -> B
def gid[V](v: V) -> V = v
def say[V](v: V) -> unit = print "%{v}"
"""
    _assert_printed(capsys, _PROGRAM + program + "".join(definitions), runs, in_any_order=True)


def test_a_trait_value_is_made_for_the_exact_argument_its_sibling_states(
    capsys: pytest.CaptureFixture[str],
) -> None:
    program = """
trait Voice[A]
  def speak() -> unit
def gid[V](v: V) -> V = v
def voice[V](v: V) -> Voice[V] = Voice(speak = fn() => print "%{v}")
def both[U](first: Voice[U], second: Voice[U]) -> unit =
  first.speak()
  second.speak()
let known: Voice[R] = voice("r")
"""
    runs = [
        ('both(voice("t"), gid(known))\n', "R<t>\nR<r>\n"),
        ('both(gid(known), voice("t"))\n', "R<r>\nR<t>\n"),
    ]
    _assert_printed(capsys, _PROGRAM + program, runs)


_TAGGED = """
def tagged[A](x: A, f: A -> Tag[A]) -> Tag[A] = f(x)
def fixed(v: P) -> P = v
def ref(v: R) -> R = v
"""


def test_function_values_in_records_and_joins_type_like_the_functions(tmp_path: Path) -> None:
    definitions = """
def first[A, B](x: A, f: Fun[A, B], y: A) -> B = raise Abort(message = "")
def last[A, B](x: A, y: A, f: Fun[A, B]) -> B = raise Abort(message = "")
def boxed[A](x: A, f: Fun[A, Tag[A]]) -> Tag[A] = raise Abort(message = "")
"""
    _assert_types(
        tmp_path,
        dict(
            [
                (
                    "first(p, Fun(check), r)",
                    "Checked[text]",
                ),
                (
                    "last(p, r, Fun(check))",
                    "Checked[text]",
                ),
                (
                    "first(p, Fun(pk2(check, check)), r)",
                    "Checked[text]",
                ),
                (
                    "apply(r, compose(check, fixed))",
                    None,
                ),
                (
                    "tagged(p, gid)",
                    "Tag[P]",
                ),
                (
                    "boxed(p, Fun(gid))",
                    "Tag[P]",
                ),
                (
                    "apply(p, pk2(fixed, ref))",
                    "text",
                ),
                (
                    "f",
                    "text -> text",
                ),
            ]
        ),
        _CONSUMERS + _TAGGED + definitions,
        before="  let f = pk2(fixed, ref)\n",
    )


def test_a_type_argument_converts_by_where_the_fields_take_and_give_it(tmp_path: Path) -> None:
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
    _assert_types(
        tmp_path,
        dict(
            [
                (
                    "crowded(p, crowd())",
                    "P",
                ),
                (
                    "crowded(r, crowd())",
                    None,
                ),
                (
                    "stocked(r, stock())",
                    "text",
                ),
                (
                    "settled(fn(x) => x, holder())",
                    "Tr[P]",
                ),
            ]
        ),
        _CONSUMERS + definitions,
    )


def test_a_function_value_in_a_record_runs_alike(capsys: pytest.CaptureFixture[str]) -> None:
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
    bodies = [
        "let out = first(t, Fun(check), r)",
        "let out = last(t, r, Fun(check))",
        "let out = first(t, Fun(pick(check, check)), r)",
        "let out = first(t, Fun(if true => check | else => check), r)",
        "let out = first(t, Fun(apply(check, gid)), r)",
    ]
    _assert_printed(capsys, _PROGRAM + program, [(f"{body}\n", "checked\n") for body in bodies])


def test_a_composed_function_joins_like_the_bound_one(tmp_path: Path) -> None:
    probes = []
    for value in [
        "compose(fr, res)",
        "compose(fr, id2)",
        "compose(if true => id2 | else => fr, id2)",
        "compose(res, fp)",
    ]:
        for argument in [
            "[{}, fp]",
            "[fp, {}]",
            "[{}, fr]",
        ]:
            literal = argument.format("x")
            written = argument.format(value)
            probes += [
                f"  let x = {value}\n  let joined = call({literal}, eatt)\n",
                f"  let joined = call({written}, eatt)\n",
                f"  let joined = call(k = eatt, a = {written})\n",
            ]
    definitions = _CONSUMERS + (
        "def id2[V](v: V) -> V = v\n"
        'def call[U](a: array[U -> U], k: U -> unit) -> array[U] = raise Abort(message = "")\n'
    )
    typed = _accepted_types(tmp_path, definitions, [("", body) for body in probes])
    for index in range(0, len(probes), 3):
        assert len(set(typed[index : index + 3])) == 1, probes[index : index + 3]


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


def test_functions_keep_their_parameters_and_arguments(tmp_path: Path) -> None:
    _assert_types(
        tmp_path,
        dict(
            [
                (
                    "two(mktag(), tag-r)",
                    "Tag[R]",
                ),
                (
                    "two(tag-r, mktag())",
                    "Tag[R]",
                ),
                (
                    "apply(r, gid(par))",
                    "R",
                ),
                (
                    "apply(p, [res, res][0])",
                    "Id[P]",
                ),
                (
                    "if true => compose(rr, gid) | else => fpp",
                    "text -> text",
                ),
                (
                    "apply(r, apply(rr, gid))",
                    "R",
                ),
                (
                    "apply(p, apply(rr, gid))",
                    None,
                ),
            ]
        ),
        _SIBLINGS,
    )


def test_branch_and_element_order_do_not_decide_a_common_type(tmp_path: Path) -> None:
    expected: dict[str, str | None] = {}
    for branches, typ in [
        (
            ("ptf", "gid"),
            "P -> text",
        ),
        (
            ("ptf", "par"),
            "P -> text",
        ),
        (
            ("Fun(tagof)", "mkf(fpt)"),
            "Fun[P, Tag[P]]",
        ),
        (
            ("Fun(tagof)", "Fun(fpt)", "mkf(gid)"),
            "Fun[P, text]",
        ),
    ]:
        for order in permutations(branches):
            expected |= _element_forms(order, typ)
    _assert_types(tmp_path, expected, _SIBLINGS)


def test_unannotated_lambdas_are_checked_from_left_to_right(tmp_path: Path) -> None:
    calls = {"both(fn(u) => 2.5, fn(u) => 1)": "decimal", "both(fn(u) => 1, fn(u) => 2.5)": None}
    _assert_types(tmp_path, calls, "def both[A](f: unit -> A, g: unit -> A) -> A = f(())\n")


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
    values = ("[Fun(gid), mkf(size-of)]", "[mkf(size-of), Fun(gid)]")
    definitions = _SIBLINGS + "def size-of(x: text) -> int = 1\n"
    _assert_types(tmp_path, dict.fromkeys(values), definitions)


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
    probes = [
        (
            f'def call[U, V]({parameters}) -> U = raise Abort(message = "")\n',
            f"  let joined = call({arguments})\n",
        )
        for parameters, arguments in signatures
    ]
    _assert_outcomes(tmp_path, dict.fromkeys(probes, "text"), _CONSUMERS)


def test_a_generic_result_lets_a_composed_parameter_be_known(tmp_path: Path) -> None:
    body = "  let f = compose(res, fp)\n  let joined = f(p)\n"
    assert _types(tmp_path, _CONSUMERS, body) == "P"


def test_the_order_of_constructed_arguments_does_not_decide_a_type(tmp_path: Path) -> None:
    declarations = "type Q = text\ntype QQ = Q\nenum Fo[A]\n  | Fa(f: A -> A)\n  | Fb(v: A)\n"
    arguments = (
        ("Opt[U]", "Opt::One((res(q) as P))"),
        ("Fo[U]", "Fo::Fa(res)"),
        ("Box[U -> U]", "Box(gid)"),
    )
    probes = _ordered_calls("array[U]", arguments, body='  let q: QQ = "q"\n')
    _assert_outcomes(tmp_path, dict.fromkeys(probes, "array[P]"), _CONSUMERS + declarations)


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
    arguments = (
        ("V", "p"),
        ("U -> V", "fpp"),
        ("Opt[U -> U]", "Opt::One(gid)"),
        ("U -> unit", "eatt"),
    )
    probes = _ordered_calls("U -> V", arguments, body="  let fpp: P -> P = fp\n")
    _assert_outcomes(tmp_path, dict.fromkeys(probes, "text -> P"), _CONSUMERS)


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


def _assert_every_order(
    tmp_path: Path, result: str, arguments: Sequence[tuple[str, str]], expected: str | None
) -> None:
    """Assert the type of a call over all orders of its (parameter type, argument) pairs."""
    probes = _ordered_calls(result, arguments)
    _assert_outcomes(tmp_path, dict.fromkeys(probes, expected), _SIBLING_TEXTS)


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
    arguments = (("U -> V", "up(res)"), ("U", "p"), ("V -> unit", "fn(k) => ()"))
    _assert_every_order(tmp_path, "Box[V]", arguments, "Box[Id[Id[P]]]")


def test_an_enum_of_several_members_is_typed_alike_in_every_order(tmp_path: Path) -> None:
    arguments = (("Fe[U, V]", "Fe::Mk(gid)"), ("V", "r"))
    _assert_every_order(tmp_path, "Box[U]", arguments, "Box[R]")


def test_a_member_widened_into_a_solved_enum_passes_on_to_its_function(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}record Two[A, B]
def mkfe[U, V](u: U, v: V) -> Fe[U, V] = raise Abort(message = "")
def pick[T](a: T, b: T) -> T = a
def inner[U, V](a: Fe[U, V], b: Fe[U, V], v: V) -> Two[U, V] = raise Abort(message = "")
def made() -> Fe::Mk[R, R] = raise Abort(message = "")
"""
    calls = (
        "inner(pick(mkfe(r, r), Fe::Mk(res)), mkfe(r, r), r)",
        "inner(made(), mkfe(r, r), r)",
        "inner(pick(mkfe(r, r), made()), mkfe(r, r), r)",
    )
    _assert_types(tmp_path, dict.fromkeys(calls, "Two[R, R]"), definitions)


def test_an_offer_waits_for_what_a_compound_parameter_takes(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}def first[V](v: array[V]) -> V = v[0]
def tagged-first[A](x: A, f: array[A] -> Tag[A]) -> Tag[A] = f([x])
"""
    assert _types(tmp_path, definitions, "  let joined = tagged-first(r, first)\n") == "Tag[R]"


def test_a_function_composed_of_the_slot_it_must_feed_is_read_to_an_end(tmp_path: Path) -> None:
    arguments = (("U -> Tag[U]", "gid"), ("V -> U", "cmpo(tagof, res)"))
    _assert_every_order(tmp_path, "Box[U]", arguments, "Box[text]")


def test_the_expected_type_fills_through_an_inner_call(tmp_path: Path) -> None:
    calls = [
        "run-on(same(check))",
        "need(pk2(res, gid))",
        "need(dn(res))",
        "need(cmpo(gid, res))",
        "need(cmpo(res, gid))",
        "show-key(same(key(name)))",
    ]
    probes = [("", f'  let name: Name = "n"\n  {call}\n  let joined = p\n') for call in calls]
    _assert_outcomes(tmp_path, dict.fromkeys(probes, "P"), _SIBLING_TEXTS)


def test_the_expected_type_solves_what_only_an_alias_mentions(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}type Wrapped[T] = Tag[T]
def tags[T]() -> array[Tag[Tr[T]]] = []
"""
    contexts = {"Tag[int]": "mktag()", "array[Wrapped[Tr[Name]]]": "tags()"}
    expected: dict[_Probe, str | None] = {
        (f"def fits(x: {typ}) -> {typ} = x\n", f"  let joined = fits({call})\n"): typ
        for typ, call in contexts.items()
    }
    _assert_outcomes(tmp_path, expected, definitions)


def test_a_stated_result_is_not_offered_to_a_sibling(tmp_path: Path) -> None:
    probes: dict[_Probe, str | None] = {}
    for argument, expected in {
        "gid": "Box[R]",
        "gid(frr)": None,
        "pk2(frr, frr)": None,
        "Fun(frr).run": None,
    }.items():
        calls = _ordered_calls("Box[U]", (("U -> P", argument), ("U", "r")))
        probes |= dict.fromkeys(calls, expected)
    _assert_outcomes(tmp_path, probes, _SIBLING_TEXTS)


def test_a_generic_function_is_hinted_alike_before_and_after_an_alias(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}def norm(n: Name) -> Name = n
def both[A, B](f: A -> B, g: A -> B) -> A -> B = f
"""
    probes = [
        ("", f"  let joined = both({operands})\n")
        for operands in ("norm, dn(same)", "dn(same), norm")
    ]
    typed = set(_accepted_types(tmp_path, definitions, probes))
    assert len(typed) == 1, typed


def test_an_unvalued_function_argument_is_checked_with_what_fills_it(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}def both[T](f: Checked[T] -> unit, g: T -> unit) -> text = "t"
def use-name(n: Name) -> unit = ()
def use-ref(r: Ref) -> unit = ()
"""
    calls = ("both(use-name, use-ref)", "both::[text](use-name, use-ref)")
    _assert_types(tmp_path, dict.fromkeys(calls), definitions)


def test_an_alias_argument_is_related_to_a_slot_solved_only_in_structure(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}def describe[T](k: Key[T], x: T) -> text = "t"
"""
    calls = ("describe(key(name), ref)", "describe(same(key(name)), ref)")
    before = '  let name: Name = "n"\n  let ref: Ref = "r"\n'
    _assert_types(tmp_path, dict.fromkeys(calls, "text"), definitions, before)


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
    typed = set(_accepted_types(tmp_path, declarations, _ordered_calls("Two[U, V]", arguments)))
    assert len(typed) == 1, typed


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


def test_alias_arguments_asked_by_two_functions_are_joined(tmp_path: Path) -> None:
    definitions = f"""{_SIBLING_TEXTS}def start[T](f: T -> unit, g: T -> unit) -> T -> unit = f
def use-name(x: Checked[Name]) -> unit = ()
def use-checked(x: Checked[Checked[Name]]) -> unit = ()
"""
    calls = ("start(use-checked, use-name)", "start(use-name, use-checked)")
    _assert_types(tmp_path, dict.fromkeys(calls, "Checked[Name] -> unit"), definitions)
