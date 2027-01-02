"""A type written through an alias is named by the alias wherever a type is named."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.diagnostics import AglTypeError
from agnette.agl.ir.type_terms import render_term
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.repl import ReplSession
from agnette.agl.semantics.type_table import AliasDef, TypeTable
from agnette.agl.semantics.types import AliasRef, ExceptionType, RecordType, with_aliases
from agnette.agl.typecheck.builtin_contracts import contract_for_typedef
from tests._agl_helpers import (
    agl_roots,
    check_agl_program,
    eval_ok,
    record_type,
    repl_session,
    run_inline_code,
    type_table_for,
)
from tests.agl.ir_harness import (
    evaluate_ir_raises_with_externs,
    lower_modules,
)
from tests.agl.module_graph import resolve_and_check_repl_entry


def _rejection(tmp_path: Path, *, default_stdlib: bool = True, **modules: str) -> str:
    with pytest.raises(AglTypeError) as caught:
        check_agl_program(tmp_path, modules, default_stdlib=default_stdlib)
    return str(caught.value)


def test_a_mismatch_names_the_alias(tmp_path: Path) -> None:
    for index, (declarations, value, named) in enumerate(
        [
            (
                "type Count = int",
                "let v: Count = 1",
                "Count",
            ),
            (
                "type A = int\ntype B = A",
                "let v: B = 1",
                "B",
            ),
            (
                "type Items[T] = array[T]",
                "let v: Items[int] = []",
                "Items[int]",
            ),
            (
                "type Count = int",
                "let v: array[Count] = []",
                "array[Count]",
            ),
            (
                "type Count = int",
                "let v = fn(x: Count) -> Count => x",
                "Count -> Count",
            ),
            (
                "record Box[T]\n  value: T\ntype IntBox = Box[int]",
                "let v = IntBox(value = 1)",
                "IntBox",
            ),
            (
                "record Box[T]\n  value: T\ntype Crate[T] = Box[T]",
                "let v = Crate(value = 1)",
                "Crate[int]",
            ),
            (
                "record Tag[T]\n  name: text\ntype Named[T] = Tag[int]",
                'let v = Named(name = "a")',
                "Tag[int]",
            ),
            (
                "record Tag[T]\n  name: text\ntype Named[T] = Tag[int]",
                "let v = Named",
                "text -> Tag[int]",
            ),
            (
                "enum Choice\n  | Yes(n: int)\n  | No\ntype Pick = Choice",
                "let v = Pick::Yes(n = 1)",
                "Choice::Yes",
            ),
            (
                "",
                'let v: path = "a"',
                "path",
            ),
        ]
    ):
        source = (
            f"{declarations}\nprogram def main() -> unit =\n  {value}\n  let n: unit = v\n  ()\n"
        )
        message = _rejection(tmp_path / str(index), default_stdlib=False, entry=source)
        assert f"got '{named}'" in message, source


def test_an_open_remainder_of_a_match_names_the_alias(tmp_path: Path) -> None:
    source = (
        "type Count = int\n"
        "program def main() -> unit =\n"
        "  let c: Count = 1\n"
        "  case c of\n"
        "    | 1 => ()\n"
    )

    result = repl_session().eval_entry(
        source.replace("program def main() -> unit =", "def f() -> unit =")
    )

    assert not result.ok
    assert "'Count'" in result.diagnostics[0].message


def test_an_engine_setting_keeps_the_aliases_of_its_declared_type(tmp_path: Path) -> None:
    source = (
        "import std/config\n"
        "program def main() -> unit =\n"
        "  let n: unit = std/config::trace-file\n"
        "  ()\n"
    )

    assert "got 'Option[path]'" in _rejection(tmp_path, entry=source)


def test_a_builtin_nominal_re_pointed_at_the_live_declaration_keeps_its_alias() -> None:
    result = resolve_and_check_repl_entry(
        "scope A\n  builtin record SessionStats\n"
        "    input-tokens: int\n    output-tokens: int\n    cost: decimal\n"
        "    context-percent: decimal\nend A\n\n()\n"
    )
    table = result.type_env.type_table
    live = table.builtin_declaration("SessionStats")
    assert live is not None
    other = RecordType("SessionStats", decl_id=live.decl_node_id + 1)
    ref = AliasRef("Stats", ENTRY_ID, (), 1, ())

    moved = table.on_live_builtin(with_aliases(other, (ref,)))

    assert isinstance(moved, RecordType)
    assert moved.decl_id == live.decl_node_id
    assert moved.aliases == (ref,)


def test_a_builtin_contract_keeps_the_aliases_of_its_field_types() -> None:
    referenced, referenced_def = record_type("Other", {})
    aliased = with_aliases(referenced, (AliasRef("Named", ENTRY_ID, (), 1, ()),))
    _, typedef = record_type("Holder", {"other": aliased})

    contract = contract_for_typedef(
        typedef, type_table_for(referenced_def, typedef), base_type=None
    )

    field = contract.fields[0][1]
    assert isinstance(field, RecordType | ExceptionType)
    assert field.aliases == aliased.aliases


@pytest.mark.parametrize(
    ("declarations", "function", "default_stdlib", "named"),
    [
        pytest.param(
            "type Items[T] = array[T]",
            "def f[T](x: Items[T]) -> int = P::p(x)",
            True,
            "P[Items[T]]",
            id="declared-alias",
        ),
        pytest.param(
            "",
            "def f[T](x: dict[path, T]) -> int = P::p(x)",
            False,
            "P[dict[path, T]]",
            id="builtin-alias-no-module-declares",
        ),
    ],
)
def test_a_suggested_constraint_is_written_with_aliases(
    tmp_path: Path, declarations: str, function: str, default_stdlib: bool, named: str
) -> None:
    source = (
        f"trait P[A]\n  def p(x: A) -> int\n{declarations}\n{function}\n"
        "program def main() -> unit = ()\n"
    )

    with pytest.raises(AglTypeError) as caught:
        check_agl_program(tmp_path, {"entry": source}, default_stdlib=default_stdlib)

    assert f"'{{{named}}}'" in str(caught.value)


def test_a_non_data_type_is_named_by_its_alias(tmp_path: Path) -> None:
    source = (
        'type Step = int -> int\nprogram def main() -> unit =\n  let d = "1" as array[Step]\n  ()\n'
    )

    assert "'Step' has no JSON representation" in _rejection(tmp_path, entry=source)


def test_merging_type_tables_keeps_one_declaration_per_alias() -> None:
    alias = AliasDef("Count", ENTRY_ID, (), 1)
    first, second = TypeTable(), TypeTable()
    first.register_alias(alias)
    second.register_alias(alias)

    first.merge_from(second)

    assert list(first.alias_defs()) == [alias]
    assert first.is_current(alias)


def test_aliases_of_one_bare_name_are_qualified_in_a_mismatch(tmp_path: Path) -> None:
    message = _rejection(
        tmp_path,
        left="type Key = int\n",
        right="type Key = text\n",
        entry=(
            "import left\nimport right\n"
            "def f(x: left::Key) -> right::Key = x\n"
            "program def main() -> unit = ()\n"
        ),
    )

    assert "'left::Key'" in message
    assert "'right::Key'" in message


def test_a_scoped_generic_alias_leaves_the_top_level_alias_of_its_name(tmp_path: Path) -> None:
    check_agl_program(
        tmp_path,
        {
            "entry": (
                "type Items[T] = array[T]\n"
                "\n"
                "scope S\n  type Items[T] = dict[text, T]\nend S\n"
                "\n"
                "scope T\n  record R\n    v: Items[int]\nend T\n"
                "\n"
                "program def main() -> unit =\n"
                "  let r = T::R(v = [1])\n"
                "  let a: array[int] = r.v\n"
                "  ()\n"
            )
        },
    )


@pytest.mark.parametrize(
    ("declaration", "returned", "named"),
    [
        pytest.param("type Count = int", '"x"', "Count", id="scalar"),
        pytest.param("type Count = int", 'agl.array(["x"])', "array[Count]", id="element"),
        pytest.param("", "1", "path", id="builtin-alias"),
    ],
)
def test_an_extern_return_mismatch_names_the_alias(
    tmp_path: Path, declaration: str, returned: str, named: str
) -> None:
    source = f"{declaration}\nextern def make() -> {named}\nlet v = make()\nv\n"

    error = evaluate_ir_raises_with_externs(
        source, f"import agl\ndef make(): return {returned}\n", tmp_path
    )

    assert f"expected {named.removeprefix('array[').removesuffix(']')}" in str(error.fields)


_RETURN_LIB = """type Key = int
type Rows[T] = array[T]
type Table = dict[text, Key]
record Row
  n: Key
record Cell[T]
  value: T
record Holder
  cells: array[Cell[Key]]
record Wrapper[T]
  value: Rows[T]
record Other
  x: int
type Hidden[X] = int
type Hiddens = array[Hidden[Other]]
type Twice[X] = Rows[Rows[X]]
record Tagged
  plain: Hidden[Key]
  inner: Hiddens
  twice: Twice[Key]
enum Item
  One(n: Key)
exception Bad
  n: Key
"""


def test_an_extern_return_mismatch_names_each_part_by_its_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    returns = [
        (
            "Rows[Key]",
            'agl.array(["x"])',
            "lib::Key",
        ),
        (
            "array[Rows[Key]]",
            'agl.array([agl.array(["x"])])',
            "lib::Key",
        ),
        (
            "Table",
            'agl.dict({"a": "x"})',
            "lib::Key",
        ),
        (
            "Row",
            'agl.Row(n="x")',
            "lib::Key",
        ),
        (
            "Row",
            "1",
            "lib::Row",
        ),
        (
            "Cell[Key]",
            'agl.Cell(value="x")',
            "lib::Key",
        ),
        (
            "Holder",
            'agl.Holder(cells=agl.array([agl.Cell(value="x")]))',
            "lib::Key",
        ),
        (
            "Wrapper[Key]",
            'agl.Wrapper(value="x")',
            "lib::Rows[lib::Key]",
        ),
        (
            "Wrapper[Key]",
            'agl.Wrapper(value=agl.array(["x"]))',
            "lib::Key",
        ),
        (
            "Tagged",
            'agl.Tagged(plain="x", inner=agl.array([]), twice=agl.array([]))',
            "lib::Hidden[lib::Key]",
        ),
        (
            "Tagged",
            'agl.Tagged(plain=1, inner=agl.array(["x"]), twice=agl.array([]))',
            "lib::Hidden[lib::Other]",
        ),
        (
            "Tagged",
            "agl.Tagged(plain=1, inner=agl.array([]), twice=agl.array([1]))",
            "lib::Rows[lib::Key]",
        ),
        (
            "Item",
            'agl.Item.One(n="x")',
            "lib::Key",
        ),
        (
            "Bad",
            'agl.Bad(message="m", n="x")',
            "lib::Key",
        ),
    ]
    externs = "".join(
        f"extern def bad{i}() -> {result}\n" for i, (result, _, _) in enumerate(returns)
    )
    companion = "".join(
        f"def bad{i}(): return {returned}\n" for i, (_, returned, _) in enumerate(returns)
    )
    (tmp_path / "lib.agl").write_text(_RETURN_LIB + externs)
    (tmp_path / "lib.py").write_text(f"import agl\n{companion}")
    calls = "".join(
        f'try\n  let _ = lib::bad{i}()\n  print("accepted")\n'
        "catch Exception as error => print(error.message)\n"
        for i in range(len(returns))
    )
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    ran = run_inline_code(runtime, f"import lib\n{calls}", roots=agl_roots(tmp_path))

    assert ran.ok, ran.error or ran.diagnostics
    messages = capsys.readouterr().out.splitlines()
    for (result, returned, expected), message in zip(returns, messages, strict=True):
        assert f"expected {expected}, " in message, (result, returned)


_DEPTH = 40
_DEEP = f"{'Rows[' * _DEPTH}int{']' * _DEPTH}"


def test_a_cast_through_nested_aliases_describes_each_alias_once(tmp_path: Path) -> None:
    program = lower_modules(
        f"type Rows[T] = array[T]\nlet j: json = 1\nlet w = j as {_DEEP}", {}, tmp_path
    )

    (descriptor,) = (
        d for d in program.type_descriptors.values() if render_term(d.display, {}) == _DEEP
    )

    # Each level adds a bounded amount: a shared target, not a copy of the levels beneath.
    assert len(repr(descriptor.display)) < 200 * _DEPTH


def test_an_extern_return_through_nested_aliases_names_an_element(tmp_path: Path) -> None:
    returned = f"{'agl.array([' * _DEPTH}'x'{'])' * _DEPTH}"

    error = evaluate_ir_raises_with_externs(
        f"type Key = int\ntype Rows[T] = array[T]\nextern def bad() -> "
        f"{_DEEP.replace('int', 'Key')}\nlet v = bad()\nv\n",
        f"import agl\ndef bad(): return {returned}\n",
        tmp_path,
    )

    assert "expected Key, " in str(error.fields)


@pytest.fixture
def session() -> Iterator[ReplSession]:
    yield repl_session(default_stdlib=False)


@pytest.mark.parametrize(
    ("declaration", "annotation", "value", "pattern", "remainder"),
    [
        pytest.param("record R\n  n: Count", "R", "R(n = 1)", "R(n = 1)", "'n' is", id="field"),
        pytest.param(
            "record R[T]\n  n: T", "R[Count]", "R(n = 1)", "R(n = 1)", "'n' is", id="generic"
        ),
        pytest.param(
            "record Box[T]\n  value: T\nrecord R\n  n: Box[Count]",
            "R",
            "R(n = Box(value = 1))",
            "R(n = Box(value = 1))",
            "'n.value' is",
            id="nested",
        ),
        pytest.param(
            "enum E[T] | One(n: T) | Two",
            "E[Count]",
            "E::One(n = 1)",
            "One(n = 1) => 1\n  | Two",
            "'n' is",
            id="member",
        ),
    ],
)
def test_a_match_remainder_on_a_field_names_the_fields_alias(
    session: ReplSession,
    declaration: str,
    annotation: str,
    value: str,
    pattern: str,
    remainder: str,
) -> None:
    eval_ok(session, "type Count = int")
    eval_ok(session, declaration)
    eval_ok(session, f"let named: {annotation} = {value}")
    eval_ok(session, f"let expanded: {annotation.replace('Count', 'int')} = {value}")
    # An earlier match of the type spelled without the alias shares its signature.
    eval_ok(session, f"case expanded of\n  | {pattern} => 1\n  | _ => 2")

    result = session.eval_entry(f"case named of\n  | {pattern} => 1")

    assert not result.ok
    assert f"{remainder} any 'Count' value" in result.diagnostics[0].message


def test_the_repl_echo_and_type_query_name_the_alias(session: ReplSession) -> None:
    eval_ok(session, "record Box[T]\n  value: T\ntype IntBox = Box[int]")

    echoed = eval_ok(session, "let b = IntBox(value = 1)\nb")

    assert echoed.value_type is not None
    assert repr(echoed.value_type) == "IntBox"
    assert session.type_of("b") == "IntBox"
    assert session.type_of("[b]") == "array[IntBox]"


def test_a_type_query_of_an_alias_shows_its_target_name(session: ReplSession) -> None:
    eval_ok(session, "type Count = int")
    eval_ok(session, "type Counts = array[Count]")
    eval_ok(session, "let c: Counts = []")

    assert session.type_of("c") == "Counts"


def test_a_bare_type_entry_shows_an_alias_declaration_by_its_target(session: ReplSession) -> None:
    eval_ok(session, "type Count = int")
    eval_ok(session, "type Chain = Count")

    shown = {"Count": "int", "Chain": "Count", "path": "text", "array[Count]": "array[Count]"}
    assert {entry: repr(eval_ok(session, entry).value_type) for entry in shown} == shown


def test_a_redefined_alias_names_the_earlier_one_apart(session: ReplSession) -> None:
    eval_ok(session, "type Key = int")
    eval_ok(session, "let old: Key = 1")
    eval_ok(session, "type Key = text")
    eval_ok(session, 'let new: Key = "a"')

    old, new = session.type_of("old"), session.type_of("new")

    assert new == "Key"
    assert old != new
    assert old.startswith("Key")


@pytest.mark.parametrize(
    ("declarations", "value", "shown"),
    [
        pytest.param(
            "record Box[T]\n  value: T\ntype Phantom[X] = int\ntype A[X] = Box[Phantom[X]]",
            "A(value = 1)",
            "Box[int]",
            id="argument",
        ),
        pytest.param(
            "record H[T]\n  value: T\ntype Two[A, B] = dict[A, int]\ntype HH[A, B] = H[Two[A, B]]",
            'HH(value = {"k": 1})',
            "H[dict[text, int]]",
            id="nested",
        ),
        pytest.param(
            "record Point\n  x: int\ntype Tagged[X] = Point",
            "Tagged(x = 1)",
            "Point",
            id="inferred",
        ),
        pytest.param(
            "record Point\n  x: int\ntype Tagged[X] = Point",
            "Tagged::[int](x = 1)",
            "Tagged[int]",
            id="applied-call",
        ),
        pytest.param(
            "record Point\n  x: int\ntype Tagged[X] = Point",
            "Tagged::[int]",
            "int -> Tagged[int]",
            id="applied-value",
        ),
    ],
)
def test_a_constructed_type_names_no_unwritten_alias_parameter(
    session: ReplSession, declarations: str, value: str, shown: str
) -> None:
    eval_ok(session, declarations)

    assert session.type_of(f"[{value}]") == f"array[{shown}]"


_RECORD = ("record P\n  x: int", "P(x = 1)")
_ALIAS = ("type P = int", None)
_TRAIT = ("trait P[A]\n  def show-p(x: A) -> text", 'P(show-p = fn(x: int) => "a")')
# A trait is declared even when its entry fails, unless it mentions what the failure dropped.
_DEPENDENT_TRAIT = "record Q\n  x: int\ntrait P[A]\n  def show-p(x: A) -> Q"


@pytest.mark.parametrize(
    ("declaration", "annotated", "replacement"),
    [
        pytest.param(_RECORD[0], "let k = P(x = 1)", _TRAIT[0], id="trait-over-record"),
        pytest.param(
            _TRAIT[0], 'let k = P(show-p = fn(x: int) => "a")', _RECORD[0], id="record-over-trait"
        ),
        pytest.param(_ALIAS[0], "let k: P = 1", _TRAIT[0], id="trait-over-alias"),
        pytest.param(_RECORD[0], "let k = P(x = 1)", _ALIAS[0], id="alias-over-record"),
    ],
)
def test_a_declaration_of_another_kind_supersedes_the_name(
    session: ReplSession, declaration: str, annotated: str, replacement: str
) -> None:
    eval_ok(session, declaration)
    eval_ok(session, annotated)
    assert "#" not in session.type_of("[k]")

    eval_ok(session, replacement)

    assert "#1" in session.type_of("[k]")


@pytest.mark.parametrize(
    ("kept", "value", "failed"),
    [
        pytest.param(_RECORD[0], "let k = P(x = 1)", _ALIAS[0], id="alias-over-record"),
        pytest.param(_ALIAS[0], "let k: P = 1", "type P = text", id="alias-over-alias"),
        pytest.param(
            _TRAIT[0], 'let k = P(show-p = fn(x: int) => "a")', _ALIAS[0], id="alias-over-trait"
        ),
        pytest.param(_ALIAS[0], "let k: P = 1", _DEPENDENT_TRAIT, id="trait-over-alias"),
        pytest.param(
            _TRAIT[0],
            'let k = P(show-p = fn(x: int) => "a")',
            _DEPENDENT_TRAIT,
            id="trait-over-trait",
        ),
        pytest.param(_RECORD[0], "let k = P(x = 1)", _DEPENDENT_TRAIT, id="trait-over-record"),
    ],
)
def test_a_failed_declaration_is_not_counted_among_the_earlier_ones(
    session: ReplSession, kept: str, value: str, failed: str
) -> None:
    eval_ok(session, kept)
    assert not session.eval_entry(f"let z = 1 / 0\n{failed}").ok
    eval_ok(session, kept)
    eval_ok(session, value)

    eval_ok(session, kept)

    assert "#2" in session.type_of("[k]")


def test_show_evidence_and_trait_values_name_the_alias() -> None:
    session = repl_session()
    for entry in (
        "type Count = int",
        "record P\n  n: Count",
        "type Pair = P",
        "def evidence[T]{s: Show[T]}(value: T) -> Show[T] = s",
        "let c: Count = 1",
        "let p: Pair = P(n = 1)",
        'let s = Show[Count]::Show(show = fn(x) => "a")',
    ):
        eval_ok(session, entry)

    shown = {
        "evidence(c)": "Show[Count]",
        "evidence([c])": "Show[array[Count]]",
        "evidence(p)": "Show[Pair]",
        "s": "Show[Count]",
        "evidence(c).show": "Count -> text",
    }
    assert {query: session.type_of(query) for query in shown} == shown
