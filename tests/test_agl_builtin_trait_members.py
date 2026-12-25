"""Builtin traits that declare members: ``Show`` and ``Complete``, which every type has, and
``Parse``."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.diagnostics import AglError
from agnette.agl.modules.roots import RootSet
from agnette.agl.navigation import definitions
from agnette.agl.parser.errors import AglSyntaxError
from agnette.agl.parser.parser import parse_program
from agnette.agl.repl.entry import EntryResult
from agnette.agl.repl.session import ReplSession
from agnette.agl.scope.symbols import AglScopeError
from agnette.agl.semantics.type_table import ConstraintSpec
from agnette.agl.semantics.types import IntType, TextType, TraitType, TypeVarType
from agnette.agl.semantics.values import ArrayValue, TextValue
from agnette.agl.typecheck import builtin_contracts
from agnette.agl.typecheck.env import AglTypeError, FunctionSignature, ParamSpec
from agnette.agl.zones import ParamZone
from agnette.util.text import matching_candidates
from tests._agl_helpers import REPO_STDLIB_ROOT, run_inline_code
from tests.agl.ir_harness import evaluate_ir_with_externs
from tests.agl.module_graph import resolve_and_check_inline_program_ast

_SHOW_CONTRACT = FunctionSignature(
    params=(ParamSpec("self", TypeVarType("A"), ParamZone.POSITIONAL_ONLY, False),),
    result=TextType(),
    type_params=("A",),
    constraints=(ConstraintSpec(TraitType("Show", (TypeVarType("A"),))),),
)


@pytest.fixture
def stdlib(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RootSet]:
    """Roots with a standard library of their own, to edit, and a cache of their own."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "stdlib"
    shutil.copytree(REPO_STDLIB_ROOT, root, ignore=shutil.ignore_patterns("__pycache__"))
    clear_retained_artifacts()
    yield RootSet(roots=frozenset({tmp_path}), stdlib_roots=frozenset({root}))
    clear_retained_artifacts()


@dataclass
class _Run:
    roots: RootSet
    capsys: pytest.CaptureFixture[str]

    def __call__(self, source: str) -> str:
        runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
        result = run_inline_code(runtime, source, roots=self.roots)
        assert result.ok, result.diagnostics
        return self.capsys.readouterr().out


@pytest.fixture
def run(stdlib: RootSet, capsys: pytest.CaptureFixture[str]) -> _Run:
    return _Run(stdlib, capsys)


_BOX = """\
record Box
  x: int

instance Show[Box]
  def show(self) = "box %{self.x}"

"""


@pytest.mark.parametrize(
    "call",
    [
        "show(Box(1))",
        "Box(1).show()",
        "Show::show(Box(1))",
    ],
)
def test_member_is_called_by_trait_function_and_by_dot(run: _Run, call: str) -> None:
    assert run(_BOX + f"print({call})\n") == "box 1\n"


def test_member_is_a_function_value_and_a_bound_method(run: _Run) -> None:
    source = _BOX + (
        "let f: (Box) -> text = show\nlet box = Box(2)\nlet g = box.show\nprint(f(Box(1)) ++ g())\n"
    )
    assert run(source) == "box 1box 2\n"


def test_a_constraint_on_the_trait_passes_the_instance(run: _Run) -> None:
    source = _BOX + (
        "record Pair[T]\n"
        "  x: T\n"
        "  y: T\n"
        "\n"
        "instance[T]{Show[T]} Show[Pair[T]]\n"
        '  def show(self) = self.x.show() ++ " & " ++ self.y.show()\n'
        "\n"
        "def both[T]{Show[T]}(a: T) -> text = show(a)\n"
        "def named[T]{d: Show[T]}(a: T) -> text = d.show(a)\n"
        "print(both(Pair(Box(1), Box(2))))\n"
        "print(named(Box(3)))\n"
    )
    assert run(source) == "box 1 & box 2\nbox 3\n"


def test_instance_values_are_trait_values(run: _Run) -> None:
    source = _BOX + (
        "record Tag\n"
        "  n: int\n"
        "\n"
        'instance def loud: Show[Tag] = Show(show = fn(t) => "%{t.n}!")\n'
        'let quiet: Show[Tag] = Show(show = fn(t) => "...")\n'
        "def use[T]{d: Show[T]}(a: T) -> text = d.show(a)\n"
        "print(loud.show(Tag(1)))\n"
        "print(quiet.show(Tag(1)))\n"
        "print(use::{quiet}(Tag(2)))\n"
        "print(use::{loud}(Tag(2)))\n"
    )
    assert run(source) == "1!\n...\n...\n2!\n"


def test_a_derived_method_of_the_trait_is_called(run: _Run) -> None:
    source = _BOX + (
        "def Show::twice(self) -> text = self.show() ++ self.show()\nprint(Box(1).twice())\n"
    )
    assert run(source) == "box 1box 1\n"


def test_cached_module_keeps_members_and_instances(run: _Run, tmp_path: Path) -> None:
    (tmp_path / "lib.agl").write_text(_BOX + "def shown() -> text = show(Box(1))\n")
    source = "import lib::*\nprint(shown())\nprint(Box(2).show())\n"
    assert run(source) == "box 1\nbox 2\n"
    assert run(source) == "box 1\nbox 2\n"
    clear_retained_artifacts()  # drop memory only; the disk cache persists
    assert run(source) == "box 1\nbox 2\n"


def test_go_to_definition_reaches_the_trait_member(stdlib: RootSet, tmp_path: Path) -> None:
    source = _BOX + "program def main() -> unit =\n  print(show(Box(1)))\n  print(Box(1).show())\n"
    entry = tmp_path / "entry.agl"
    entry.write_text(source)
    parsed = PipelineDriver.parse_entry(source, entry_path=entry)
    prepared = PipelineDriver.prepare_parsed_entry(parsed, roots=stdlib)
    assert prepared.resolved is not None, prepared.diagnostics
    checked = PipelineDriver.typecheck_resolved(prepared.resolved)
    for offset in (
        source.index("def show") + 4,  # the instance member
        source.rindex("show(Box"),  # the trait function
        source.rindex(".show") + 1,  # the method
    ):
        found = definitions(prepared.resolved, checked, source, offset)
        assert [(x.path.name, "def show(self) -> text" in x.text) for x in found] == [
            ("value.agl", True)
        ]


def test_an_instance_is_declared_with_its_trait_or_head_type(run: _Run, stdlib: RootSet) -> None:
    value = next(iter(stdlib.stdlib_roots)) / "src" / "value.agl"
    instance = '\ninstance Show[int]\n  def show(self) = "int"\n'
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    elsewhere = run_inline_code(runtime, instance + "print(1.show())\n", roots=stdlib)

    assert not elsewhere.ok
    assert any("Show[int]" in d.message for d in elsewhere.diagnostics)
    value.write_text(value.read_text() + instance)
    clear_retained_artifacts()
    assert run("print(show(1))\n") == "int\n"


def test_repl_a_later_instance_replaces_an_earlier_one() -> None:
    session = _session()
    assert session.eval_entry(_REPL_BOX).ok
    assert session.eval_entry('instance Show[Box]\n  def show(self) = "new"').ok
    failed = session.eval_entry(
        'let kept = 1\nlet stop: int = raise Abort(message = "stop")\n'
        'instance Show[Box]\n  def show(self) = "lost"'
    )
    assert not failed.ok

    result = session.eval_entry("Box(1).show()")

    assert result.ok, result.diagnostics
    assert result.value == TextValue("new")


_DECLARATION = "builtin trait Show[A]\n  def show(self) -> text\n"

_REPL_BOX = _DECLARATION + 'record Box\n  x: int\n\ninstance Show[Box]\n  def show(self) = "box"'


def _session() -> ReplSession:
    session = ReplSession(default_stdlib=False)
    session.open()
    return session


def _check(source: str) -> None:
    resolve_and_check_inline_program_ast(parse_program(source))


@pytest.mark.parametrize(
    "source",
    [
        _DECLARATION,
        "builtin trait Show[A]\n  def show(self: A) -> text\n",
    ],
)
def test_matching_declaration_is_accepted(source: str) -> None:
    _check(source + "()\n")


@pytest.mark.parametrize(
    "declaration",
    [
        "builtin trait Show[A]\n",
        "builtin trait Show[B]\n  def show(self) -> text\n",
        "builtin trait Show[A]\n  def render(self) -> text\n",
        "builtin trait Show[A]\n  def show(self) -> int\n",
        "builtin trait Show[A]\n  def show(self, width: int) -> text\n",
        "builtin trait Show[A]\n  def show[B](self) -> text\n",
        'builtin trait Show[A]\n  def show(self) -> text = "x"\n',
        "builtin trait Show[A]\n  def show(self) -> text\n  def other(self) -> text\n",
    ],
)
def test_declaration_must_match_the_contract(declaration: str) -> None:
    with pytest.raises(AglTypeError, match="must be declared as"):
        _check(declaration + "()\n")


def test_the_required_declaration_names_parameter_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    width = ParamSpec("width", IntType(), ParamZone.STANDARD, True)
    monkeypatch.setitem(
        builtin_contracts.BUILTIN_TRAIT_MEMBERS,
        BuiltinTrait.SHOW,
        {"show": replace(_SHOW_CONTRACT, params=(*_SHOW_CONTRACT.params, width))},
    )
    with pytest.raises(AglTypeError, match="default for 'width'"):
        _check(_DECLARATION + "()\n")


@pytest.mark.parametrize(
    "member",
    [
        "def parse(source: text) -> A",
        "def parse(source: text, origin: ParseOrigin) -> A",
        "def parse(source: int, origin: ParseOrigin = Program) -> A",
        "def parse(input: text, origin: ParseOrigin = Program) -> A",
        "def parse(source: text, origin: ParseOrigin = Program) -> text",
    ],
)
def test_a_parse_declaration_must_match_the_contract(member: str, run: _Run) -> None:
    [root] = run.roots.stdlib_roots
    module = root / "src" / "value.agl"
    declared = "def parse(source: text, origin: ParseOrigin = Program) -> A"
    module.write_text(module.read_text().replace(declared, member))
    with pytest.raises(AssertionError, match="must be declared as"):
        run("()\n")


def test_members_of_a_memberless_builtin_trait_are_rejected() -> None:
    with pytest.raises(AglSyntaxError):
        parse_program("builtin trait Eq[A]\n  def show(x: A) -> text\n")


def test_instances_of_a_memberless_builtin_trait_are_rejected() -> None:
    with pytest.raises(AglTypeError, match="Eq"):
        _check("builtin trait Eq[A]\nrecord R\n\ninstance Eq[R]\n  def eq(x, y) = true\n\n()\n")


def test_repl_keeps_members_across_entries_and_rewinds() -> None:
    session = _session()
    declared = session.eval_entry(_REPL_BOX)
    assert declared.ok, declared.diagnostics
    # The record would take the trait's name; unpromoted, it gives the name back.
    failed = session.eval_entry(
        'let kept = 1\nlet stop: int = raise Abort(message = "stop")\nrecord Show\n  x: int'
    )
    assert not failed.ok

    result = session.eval_entry("Show::show(Box(1))")

    assert result.ok, result.diagnostics
    assert result.value == TextValue("box")


def test_a_builtin_trait_is_declared_once_wherever() -> None:
    with pytest.raises(AglTypeError, match="more than once"):
        _check("builtin trait Eq[A]\n\nscope Kit\n  builtin trait Eq[A]\nend Kit\n\n()\n")


def test_a_builtin_trait_is_declared_once_across_repl_entries() -> None:
    session = _session()
    assert session.eval_entry("scope A\n  builtin trait Eq[A]\nend A").ok

    second = session.eval_entry("scope B\n  builtin trait Eq[A]\nend B")

    assert not second.ok
    assert any("more than once" in d.message for d in second.diagnostics)


@pytest.mark.parametrize(
    "successor",
    ["trait Show[A]\n  def show(self) -> text", "record Show\n  x: int"],
)
def test_repl_a_superseded_builtin_trait_supplies_no_method(successor: str) -> None:
    session = _session()
    assert session.eval_entry(_REPL_BOX).ok
    assert session.eval_entry(successor).ok

    assert not session.eval_entry("Box(1).show()").ok


def test_repl_a_successor_trait_alone_supplies_the_method() -> None:
    session = _session()
    assert session.eval_entry(_REPL_BOX).ok
    assert session.eval_entry("trait Show[A]\n  def show(self) -> text").ok
    assert session.eval_entry('instance Show[Box]\n  def show(self) = "new"').ok

    result = session.eval_entry("Box(1).show()")

    assert result.ok, result.diagnostics
    assert result.value == TextValue("new")


def test_a_builtin_trait_is_declared_once_across_modules(tmp_path: Path) -> None:
    (tmp_path / "lib.agl").write_text("scope Kit\n  builtin trait Eq[A]\nend Kit\n")
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    roots = RootSet(roots=frozenset({tmp_path}), stdlib_roots=frozenset({REPO_STDLIB_ROOT}))
    result = run_inline_code(runtime, "import lib\nprint(1)\n", roots=roots)
    assert any("more than once" in d.message for d in result.diagnostics)


def test_an_unknown_builtin_trait_with_members_is_reported_as_unknown() -> None:
    with pytest.raises(AglError, match="Unknown builtin trait"):
        _check("builtin trait Mystery[A]\n  def show(x: A) -> text\n()\n")


def test_extern_def_accepts_builtin_but_not_user_traits(tmp_path: Path) -> None:
    source = "extern def f[T]{Eq[T]}(a: T) -> text\n"
    (tmp_path / "entry.py").write_text("def f(a):\n    return str(a)\n")
    parsed = PipelineDriver.parse_entry(source, entry_path=tmp_path / "entry.agl")
    roots = RootSet(roots=frozenset({tmp_path}), stdlib_roots=frozenset({REPO_STDLIB_ROOT}))
    prepared = PipelineDriver.prepare_parsed_entry(parsed, roots=roots)
    assert prepared.resolved is not None, prepared.diagnostics
    with pytest.raises(AglScopeError, match="may constrain only builtin traits"):
        _check("trait Own[A]\n  def o(x: A) -> text\nextern def f[T]{Own[T]}(a: T) -> text\n()\n")


def test_without_the_standard_library_a_program_declares_the_trait_itself() -> None:
    source = (
        "builtin trait Show[A]\n"
        "  def show(self) -> text\n"
        "\n"
        "record Box\n"
        "\n"
        "instance Show[Box]\n"
        '  def show(self) = "box"\n'
        "\n"
        "def use[T]{Show[T]}(a: T) -> text = a.show()\n"
        'let shown = "%{use(Box)}%{show(1)}%{2.show()}"\n'
    )
    result = run_inline_code(
        PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None),
        source,
        default_stdlib=False,
    )
    assert result.ok, result.diagnostics
    assert result.bindings["shown"] == TextValue("box12")


def test_without_the_standard_library_the_trait_has_no_members_to_call() -> None:
    with pytest.raises(AglScopeError):
        _check("let s = show(1)\n()\n")


def test_only_an_implied_trait_restricts_instance_contexts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = (
        "builtin trait Show[A]\n"
        "  def show(self) -> text\n"
        "trait Named[A]\n"
        "record Box[T]\n"
        "  x: T\n"
        "instance[T]{Named[T]} Show[Box[T]]\n"
        '  def show(self) = "box"\n'
        "()\n"
    )
    with pytest.raises(AglTypeError, match="every type has"):
        _check(source)
    monkeypatch.setattr(BuiltinTrait, "implied", property(lambda kind: False))
    _check(source)


_COLORS = """\
enum Color | Red | @name("lime") Green | Blue(shade: int) | Black(shade: int = 0)

"""


@pytest.mark.parametrize(
    ("typ", "prefix", "expected"),
    [
        ("bool", "", ["true", "false"]),
        ("bool", "f", ["false"]),
        ("Color", "", ["Red", "lime", "Black"]),
        ("Color", "l", ["lime"]),
        ("Option[bool]", "", ["true", "false"]),
        ("Optional[Color]", "", ["Red", "lime", "Black", "default"]),
        ("Optional[Color]", "d", ["default"]),
        ("Option[Option[bool]]", "", []),
        ("Optional[Option[bool]]", "", []),
        ("int", "", []),
        ("array[bool]", "", []),
    ],
)
def test_derived_completions(run: _Run, typ: str, prefix: str, expected: list[str]) -> None:
    printed = run(_COLORS + f'print(completions::[{typ}]("{prefix}"))\n')

    assert json.loads(printed) == expected


_COMPLETE = (
    _COLORS
    + """\
record Box[T]
  item: T

instance[T]{Complete[T]} Complete[Box[T]]
  def completions(prefix) = ["box", prefix].concat(completions::[T](prefix))

def given[T]{Complete[T]}(prefix: text) -> array[text] = completions::[T](prefix)
def bare[T](prefix: text) -> array[text] = completions::[T](prefix)
def optional[T]{Complete[T]}(prefix: text) -> array[text] = completions::[Optional[T]](prefix)
def unconstrained[T](prefix: text) -> array[text] = completions::[Option[T]](prefix)
def arrays[T]{Complete[T]}(prefix: text) -> array[text] = completions::[array[T]](prefix)

enum Keyword
  | @name("default")
    Plain
  | Other

"""
)


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ('completions::[Box[int]]("R")', ["box", "R"]),
        ('completions::[Box[Color]]("R")', ["box", "R", "Red"]),
        ('completions::[Box[Option[bool]]]("t")', ["box", "t", "true"]),
        ('completions::[Option[Box[bool]]]("t")', ["t", "true"]),
        ('completions::[Optional[Box[int]]]("d")', ["d", "default"]),
        ('completions::[Option[Option[Box[int]]]]("")', []),
        ('given::[Box[bool]]("t")', ["box", "t", "true"]),
        ('given::[Color]("R")', ["Red"]),
        ('bare::[Color]("R")', ["Red"]),
        ('optional::[Box[int]]("d")', ["d", "default"]),
        ('optional::[Color]("R")', ["Red"]),
        ('optional::[Option[Color]]("")', []),
        ('unconstrained::[Color]("R")', ["Red"]),
        ('arrays::[Box[int]]("")', []),
        ('completions::[Keyword]("")', ["default", "Other"]),
        ('completions::[Optional[Keyword]]("")', ["Other", "default"]),
        ('optional::[Keyword]("d")', ["default"]),
    ],
)
def test_completions_of_instances_and_in_generic_code(
    run: _Run, call: str, expected: list[str]
) -> None:
    assert json.loads(run(_COMPLETE + f"print({call})\n")) == expected


def test_optional_filters_custom_payload_candidates(run: _Run) -> None:
    source = (
        "record Label\ninstance Complete[Label]\n"
        '  def completions(prefix) = ["alpha", "beta", "al\\npha", "default"]\n'
        'print(completions::[Label]("al"))\n'
        'print(completions::[Option[Label]]("al"))\n'
        'print(completions::[Optional[Label]]("d"))\n'
    )

    lines = run(source).splitlines()
    assert json.loads(lines[0]) == ["alpha", "beta", "al\npha", "default"]
    assert json.loads(lines[1]) == ["alpha"]
    assert json.loads(lines[2]) == ["default"]


def test_completions_is_a_function_value_and_builds_trait_values(run: _Run) -> None:
    source = _COMPLETE + (
        "let derived: (text) -> array[text] = completions::[Color]\n"
        "let custom: (text) -> array[text] = Complete::completions::[Box[int]]\n"
        'print(derived("R"))\n'
        'print(custom("R"))\n'
    )

    assert run(source).splitlines() == ['["Red"]', '["box", "R"]']


def test_a_companion_receives_completions_for_a_written_constraint(tmp_path: Path) -> None:
    source = (
        "enum Color | Red | Green\n"
        "extern def offered[T]{Complete[T]}(prefix: text) -> array[text]\n"
        'let found = offered::[Color]("G")\n'
        "found"
    )

    bindings, _output = evaluate_ir_with_externs(
        source, "def offered(complete, p):\n    return complete(p)\n", tmp_path
    )

    assert bindings["found"] == ArrayValue([TextValue("Green")])


def test_repl_an_instance_of_complete_applies_to_later_entries() -> None:
    session = ReplSession()
    session.open()
    assert session.eval_entry("record Box\n  x: int").ok
    assert session.eval_entry('instance Complete[Box]\n  def completions(prefix) = ["box"]').ok

    result = session.eval_entry('completions::[Option[Box]]("")')

    assert result.ok, result.diagnostics
    assert result.value == ArrayValue([TextValue("box")])


@pytest.mark.parametrize(
    "declaration",
    [
        "builtin trait Complete[A]\n",
        "builtin trait Complete[A]\n  def completions(self) -> array[text]\n",
        "builtin trait Complete[A]\n  def completions(prefix: text) -> text\n",
    ],
)
def test_complete_declaration_must_match_the_contract(declaration: str) -> None:
    with pytest.raises(AglTypeError, match="must be declared as"):
        _check(declaration + "()\n")


def test_completion_candidates_match_the_prefix_and_hold_no_line_break() -> None:
    candidates = ("ab", "a\nb", "a\rb", "b", "ac")

    assert matching_candidates(candidates, "a") == ("ab", "ac")


_ALIASES = (
    _COLORS
    + """\
record Box[T]
  item: T

record Wrapper[T]
  item: T

type Branch = text
type Feature = Branch
type IntBox = Box[int]
type Shade = Color
type MaybeBranch = Option[Branch]

instance Complete[Branch]
  def completions(prefix) = ["main", prefix]

instance Complete[IntBox]
  def completions(prefix) = ["int box"]

instance Complete[Color]
  def completions(prefix) = ["color"]

instance Complete[Shade]
  def completions(prefix) = ["shade"]

def bare[T](prefix: text) -> array[text] = completions::[T](prefix)
def optional[T]{Complete[T]}(prefix: text) -> array[text] = completions::[Optional[T]](prefix)

"""
)


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ('completions::[Branch]("m")', ["main", "m"]),
        ('completions::[Feature]("m")', ["main", "m"]),
        ('completions::[text]("m")', []),
        ('completions::[IntBox]("")', ["int box"]),
        ('completions::[Box[int]]("")', []),
        ('completions::[Color]("")', ["color"]),
        ('completions::[Shade]("")', ["shade"]),
        ('completions::[Option[Branch]]("m")', ["main", "m"]),
        ('completions::[MaybeBranch]("m")', ["main", "m"]),
        ('completions::[Optional[Feature]]("d")', ["d", "default"]),
        ('completions::[Option[IntBox]]("")', ["int box"]),
        ('completions::[Option[Box[int]]]("")', []),
        ('completions::[Option[Shade]]("")', ["shade"]),
        ('bare::[Branch]("m")', ["main", "m"]),
        ('bare::[Option[Shade]]("")', ["shade"]),
        ('bare::[Color]("")', ["color"]),
        ('optional::[Feature]("d")', ["d", "default"]),
        ('optional::[text]("d")', ["default"]),
    ],
)
def test_completions_of_alias_instances(run: _Run, call: str, expected: list[str]) -> None:
    assert json.loads(run(_ALIASES + f"print({call})\n")) == expected


def _rejected(source: str) -> EntryResult:
    """Enter *source* over the standard library, expecting it to fail."""
    session = ReplSession()
    session.open()
    result = session.eval_entry(source)
    assert not result.ok
    return result


@pytest.mark.parametrize(
    "source",
    [
        "type Wrapped[T] = array[T]\ninstance Complete[Wrapped[int]]\n",
        "record Box[T]\n  x: T\ntype Id[T] = T\ninstance[T] Complete[Box[Id[T]]]\n",
        "instance Complete[text]\n",
        "record Tag\n  x: int\ninstance Complete[array[Tag]]\n",
    ],
    ids=["applied-alias", "nested-alias", "built-in", "built-in-constructor"],
)
def test_an_instance_of_complete_needs_a_declared_type_in_its_head(source: str) -> None:
    result = _rejected(source + '  def completions(prefix) = ["x"]\n')

    assert isinstance(result.failure, AglTypeError)


def test_completions_of_an_optional_reject_incomparable_constraints() -> None:
    source = (
        "record Triple[A, B, C]\n"
        "  a: A\n"
        "  b: B\n"
        "  c: C\n"
        "type Count = int\n"
        "def f[T]{Complete[Triple[Count, int, T]], Complete[Triple[int, Count, T]]}(x: T)"
        ' -> array[text] = completions::[Option[Triple[Count, Count, T]]]("")\n'
    )

    result = _rejected(source)

    assert isinstance(result.failure, AglTypeError)
