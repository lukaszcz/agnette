"""Builtin traits that declare members, under a contract lent to ``Decodable``.

No host trait declares members, so the fixtures give ``Decodable`` the contract
``def show(self) -> text``: in the host vocabulary and in a copy of the standard library.
"""

from __future__ import annotations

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
from agnette.agl.repl.session import ReplSession
from agnette.agl.scope.symbols import AglScopeError
from agnette.agl.semantics.type_table import ConstraintSpec
from agnette.agl.semantics.types import IntType, TextType, TraitType, TypeVarType
from agnette.agl.semantics.values import TextValue
from agnette.agl.typecheck import builtin_contracts
from agnette.agl.typecheck.env import AglTypeError, FunctionSignature, ParamSpec
from agnette.agl.zones import ParamZone
from tests._agl_helpers import REPO_STDLIB_ROOT, run_inline_code
from tests.agl.module_graph import resolve_and_check_inline_program_ast

_SHOW_CONTRACT = FunctionSignature(
    params=(ParamSpec("self", TypeVarType("A"), ParamZone.POSITIONAL_ONLY, False),),
    result=TextType(),
    type_params=("A",),
    constraints=(ConstraintSpec(TraitType("Decodable", (TypeVarType("A"),))),),
)


@pytest.fixture
def contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give ``Decodable`` members, instances and source evidence."""
    lent = property(lambda kind: kind is BuiltinTrait.DECODABLE)
    monkeypatch.setattr(BuiltinTrait, "has_members", lent)
    monkeypatch.setattr(BuiltinTrait, "accepts_instances", lent)
    monkeypatch.setitem(
        builtin_contracts.BUILTIN_TRAIT_MEMBERS, BuiltinTrait.DECODABLE, {"show": _SHOW_CONTRACT}
    )


@pytest.fixture
def stdlib(contract: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RootSet]:
    """Roots whose standard library declares ``Decodable``'s member."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "stdlib"
    shutil.copytree(REPO_STDLIB_ROOT, root, ignore=shutil.ignore_patterns("__pycache__"))
    value = root / "src" / "value.agl"
    declaration = "builtin trait Decodable[A]\n"
    assert declaration in value.read_text()
    value.write_text(
        value.read_text().replace(declaration, declaration + "  def show(self) -> text\n")
    )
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

instance Decodable[Box]
  def show(self) = "box %{self.x}"

"""


@pytest.mark.parametrize(
    "call",
    [
        "show(Box(1))",
        "Box(1).show()",
        "Decodable::show(Box(1))",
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
        "instance[T]{Decodable[T]} Decodable[Pair[T]]\n"
        '  def show(self) = self.x.show() ++ " & " ++ self.y.show()\n'
        "\n"
        "def both[T]{Decodable[T]}(a: T) -> text = show(a)\n"
        "def named[T]{d: Decodable[T]}(a: T) -> text = d.show(a)\n"
        "print(both(Pair(Box(1), Box(2))))\n"
        "print(named(Box(3)))\n"
    )
    assert run(source) == "box 1 & box 2\nbox 3\n"


def test_instance_values_are_trait_values(run: _Run) -> None:
    source = _BOX + (
        "record Tag\n"
        "  n: int\n"
        "\n"
        'instance def loud: Decodable[Tag] = Decodable(show = fn(t) => "%{t.n}!")\n'
        'let quiet: Decodable[Tag] = Decodable(show = fn(t) => "...")\n'
        "def use[T]{d: Decodable[T]}(a: T) -> text = d.show(a)\n"
        "print(loud.show(Tag(1)))\n"
        "print(quiet.show(Tag(1)))\n"
        "print(use::{quiet}(Tag(2)))\n"
        "print(use::{loud}(Tag(2)))\n"
    )
    assert run(source) == "1!\n...\n...\n2!\n"


def test_a_derived_method_of_the_trait_is_called(run: _Run) -> None:
    source = _BOX + (
        "def Decodable::twice(self) -> text = self.show() ++ self.show()\nprint(Box(1).twice())\n"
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


@pytest.mark.parametrize(
    "call",
    ["Decodable::show(value)", "value.show()", "show(value)", "use(value)"],
)
def test_missing_instance_is_reported(stdlib: RootSet, call: str) -> None:
    source = (
        "def use[T]{Decodable[T]}(a: T) -> text = show(a)\n"
        "record Opaque\n"
        "  f: (int) -> int\n"
        "let value = Opaque(fn(x) => x)\n"
        f"print({call})\n"
    )
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source, roots=stdlib)
    assert any("Opaque" in d.message for d in result.diagnostics), result.diagnostics


def test_an_instance_is_declared_with_its_trait_or_head_type(run: _Run, stdlib: RootSet) -> None:
    value = next(iter(stdlib.stdlib_roots)) / "src" / "value.agl"
    instance = '\ninstance Decodable[int]\n  def show(self) = "int"\n'
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    elsewhere = run_inline_code(runtime, instance + "print(1.show())\n", roots=stdlib)

    assert not elsewhere.ok
    assert any("Decodable[int]" in d.message for d in elsewhere.diagnostics)
    value.write_text(value.read_text() + instance)
    clear_retained_artifacts()
    assert run("print(show(1))\n") == "int\n"


def test_repl_a_later_instance_replaces_an_earlier_one(contract: None) -> None:
    session = _session()
    assert session.eval_entry(_REPL_BOX).ok
    assert session.eval_entry('instance Decodable[Box]\n  def show(self) = "new"').ok
    failed = session.eval_entry(
        'let kept = 1\nlet stop: int = raise Abort(message = "stop")\n'
        'instance Decodable[Box]\n  def show(self) = "lost"'
    )
    assert not failed.ok

    result = session.eval_entry("Box(1).show()")

    assert result.ok, result.diagnostics
    assert result.value == TextValue("new")


def test_an_instance_whose_context_fails_is_not_derived(stdlib: RootSet) -> None:
    source = (
        "record Box[T]\n"
        "  x: T\n"
        "\n"
        'instance[T]{Decodable[T]} Decodable[Box[T]]\n  def show(self) = "box"\n'
        "\n"
        "record Opaque\n"
        "  f: (int) -> int\n"
        "print(Box(Opaque(fn(x) => x)).show())\n"
    )
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source, roots=stdlib)
    [message] = [d.message for d in result.diagnostics]
    assert "through" in message and "Decodable[Opaque]" in message


_DECLARATION = "builtin trait Decodable[A]\n  def show(self) -> text\n"

_REPL_BOX = (
    _DECLARATION + 'record Box\n  x: int\n\ninstance Decodable[Box]\n  def show(self) = "box"'
)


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
        "builtin trait Decodable[A]\n  def show(self: A) -> text\n",
    ],
)
def test_matching_declaration_is_accepted(contract: None, source: str) -> None:
    _check(source + "()\n")


@pytest.mark.parametrize(
    "declaration",
    [
        "builtin trait Decodable[A]\n",
        "builtin trait Decodable[B]\n  def show(self) -> text\n",
        "builtin trait Decodable[A]\n  def render(self) -> text\n",
        "builtin trait Decodable[A]\n  def show(self) -> int\n",
        "builtin trait Decodable[A]\n  def show(self, width: int) -> text\n",
        "builtin trait Decodable[A]\n  def show[B](self) -> text\n",
        'builtin trait Decodable[A]\n  def show(self) -> text = "x"\n',
        "builtin trait Decodable[A]\n  def show(self) -> text\n  def other(self) -> text\n",
    ],
)
def test_declaration_must_match_the_contract(contract: None, declaration: str) -> None:
    with pytest.raises(AglTypeError, match="must be declared as"):
        _check(declaration + "()\n")


def test_the_required_declaration_names_parameter_defaults(
    contract: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    width = ParamSpec("width", IntType(), ParamZone.STANDARD, True)
    monkeypatch.setitem(
        builtin_contracts.BUILTIN_TRAIT_MEMBERS,
        BuiltinTrait.DECODABLE,
        {"show": replace(_SHOW_CONTRACT, params=(*_SHOW_CONTRACT.params, width))},
    )
    with pytest.raises(AglTypeError, match="default for 'width'"):
        _check(_DECLARATION + "()\n")


def test_members_of_a_memberless_builtin_trait_are_rejected() -> None:
    with pytest.raises(AglSyntaxError):
        parse_program("builtin trait Eq[A]\n  def show(x: A) -> text\n")


def test_instances_of_a_memberless_builtin_trait_are_rejected() -> None:
    with pytest.raises(AglTypeError, match="Eq"):
        _check("builtin trait Eq[A]\nrecord R\n\ninstance Eq[R]\n  def eq(x, y) = true\n\n()\n")


def test_a_type_without_an_instance_is_still_derived(run: _Run) -> None:
    source = _BOX + 'def need[T]{Decodable[T]}(a: T) -> text = "ok"\nprint(need(2))\n'
    assert run(source) == "ok\n"


def test_repl_keeps_members_across_entries_and_rewinds(contract: None) -> None:
    session = _session()
    declared = session.eval_entry(_REPL_BOX)
    assert declared.ok, declared.diagnostics
    # The record would take the trait's name; unpromoted, it gives the name back.
    failed = session.eval_entry(
        'let kept = 1\nlet stop: int = raise Abort(message = "stop")\nrecord Decodable\n  x: int'
    )
    assert not failed.ok

    result = session.eval_entry("Decodable::show(Box(1))")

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
    ["trait Decodable[A]\n  def show(self) -> text", "record Decodable\n  x: int"],
)
def test_repl_a_superseded_builtin_trait_supplies_no_method(contract: None, successor: str) -> None:
    session = _session()
    assert session.eval_entry(_REPL_BOX).ok
    assert session.eval_entry(successor).ok

    assert not session.eval_entry("Box(1).show()").ok


def test_repl_a_successor_trait_alone_supplies_the_method(contract: None) -> None:
    session = _session()
    assert session.eval_entry(_REPL_BOX).ok
    assert session.eval_entry("trait Decodable[A]\n  def show(self) -> text").ok
    assert session.eval_entry('instance Decodable[Box]\n  def show(self) = "new"').ok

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
