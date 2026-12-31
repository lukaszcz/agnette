"""Behavioral coverage for expression qualifier-chain syntax."""

from __future__ import annotations

from pathlib import Path
from typing import TypeVar

import pytest

from agnette.agl.diagnostics import AglTypeError, HiddenMemberError
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.parser.parser import parse_program
from agnette.agl.scope import ModuleResolution
from agnette.agl.scope.program import resolve_program
from agnette.agl.scope.symbols import (
    AglScopeError,
    AmbiguousQualificationError,
    MissRepair,
    TypeArgumentsError,
    UnknownMemberError,
    UnknownQualifierError,
)
from agnette.agl.semantics.values import BoolValue, IntValue
from agnette.agl.syntax import (
    Block,
    Call,
    Case,
    FuncDef,
    IsTest,
    ScopeRegion,
    VarRef,
)
from agnette.agl.syntax.nodes import ConstructorPattern
from agnette.agl.syntax.qualifiers import enclosing_scope_bases
from agnette.agl.syntax.visitor import SyntaxNode, walk
from tests.agl.ir_harness import evaluate_ir_graph, make_graph_from_files
from tests.agl.module_graph import resolve_inline_entry
from tests.agl.qualifier_support import inline_verdict, span_text

_NodeT = TypeVar("_NodeT")


def _find_nodes(program: SyntaxNode, node_type: type[_NodeT]) -> list[_NodeT]:
    """Collect every node of *node_type* in *program*, in tree order."""
    found: list[_NodeT] = []
    walk(program, lambda node: found.append(node) if isinstance(node, node_type) else None)
    return found


def _entry_resolution(tmp_path: Path, modules: dict[str, str]) -> ModuleResolution:
    """Resolve a multi-module program and return the entry module's resolution."""
    resolved = resolve_program(make_graph_from_files(tmp_path, modules))
    return resolved.modules[resolved.entry_id].resolved


def test_generic_enum_constructor_resolves_through_a_reexport_facade(tmp_path: Path) -> None:
    resolved = _entry_resolution(
        tmp_path,
        {
            "entry": "import facade\nfacade::Option[int]::some(value = 1)",
            "facade": "export lib::{Option}",
            "lib": "enum Option[T]\n  | some(value: T)",
        },
    )

    (call,) = _find_nodes(resolved.program, Call)
    constructor = resolved.constructor_refs[call.callee.node_id]
    assert constructor.owner_module_id == ModuleId.from_path("lib")
    assert (constructor.owner_path, constructor.owner_name) == (("Option",), "some")


@pytest.mark.parametrize(
    "source",
    (
        "let value: First::Second::Third::member = null",
        "let value = 1\ncase value of | First::Second::Third::member => 1",
        "let value = 1\nvalue is First::Second::Third::member",
    ),
)
def test_long_qualifier_chain_with_an_unknown_leading_segment_is_an_unknown_qualifier(
    source: str,
) -> None:
    """A chain's length is never itself a rejection reason: ``First`` names
    nothing, so the whole chain is an unknown qualifier at any depth."""
    with pytest.raises(UnknownQualifierError) as exc_info:
        resolve_inline_entry(source)

    assert span_text(source, exc_info.value.span) == "First::Second::Third::member"


def test_long_qualifier_chain_with_a_resolved_owner_reports_unknown_member() -> None:
    """An applied owner that does resolve (stdlib's ``Option``) still validates its
    member, so a long chain's shape is never itself the reason for rejection --
    an actually unknown member is."""
    source = "let value: Option[int]::Result = null"
    with pytest.raises(UnknownMemberError) as exc_info:
        resolve_inline_entry(source)

    assert span_text(source, exc_info.value.span) == "Option[int]::Result"


@pytest.mark.parametrize(
    "source",
    (
        "::/foo::Baz",
        "::foo/bar::Baz",
        "foo::/bar::Baz",
        "foo::bar/baz::Baz",
    ),
)
def test_nonleading_anchor_and_route_segments_report_route_errors(source: str) -> None:
    with pytest.raises(AglScopeError) as exc_info:
        resolve_inline_entry(source)

    assert type(exc_info.value) is AglScopeError
    assert span_text(source, exc_info.value.span) == source


def test_non_expression_chain_routes_reject_only_invalid_nonleading_routes() -> None:
    source = "let value = 1\ncase value of | module::owner/name::member => 1"
    with pytest.raises(AglScopeError) as exc_info:
        resolve_inline_entry(source)

    assert type(exc_info.value) is AglScopeError
    assert span_text(source, exc_info.value.span) == "module::owner/name::member"


def test_current_module_anchor_uses_root_binding_without_import_environment() -> None:
    resolution = resolve_inline_entry(
        "def root() -> int = 1\n\nscope Nested\n  def use(root: int) -> int = ::root()\nend Nested"
    )
    program = resolution.program
    nested = next(item for item in program.body.items if isinstance(item, ScopeRegion))
    nested_use = next(item for item in nested.items if isinstance(item, FuncDef))
    assert nested_use.name == "use"
    assert isinstance(nested_use.body, Call)
    assert isinstance(nested_use.body.callee, VarRef)
    assert resolution.resolution[nested_use.body.callee.node_id].kind.name == "function_binding"


def test_generic_constructor_ignores_unrelated_same_named_scope() -> None:
    resolve_inline_entry(
        "scope Other\n"
        "\n"
        "  scope A\n"
        "    def ignored() -> int = 0\n"
        "  end A\n"
        "end Other\n"
        "\n"
        "enum A[T]\n"
        "  | make(value: T)\n"
        "A[int]::make(value = 1)"
    )


def test_current_module_anchored_type_constructor_uses_the_chain_constructor_ref() -> None:
    resolution = resolve_inline_entry("enum Option\n  | some\n::Option::some")
    program = resolution.program
    assert isinstance(program.body, Block)
    expr = program.body.items[-1]
    assert isinstance(expr, VarRef)

    constructor = resolution.constructor_refs[expr.node_id]
    assert (constructor.owner_path, constructor.owner_name) == (("Option",), "some")


@pytest.mark.parametrize("source", ("::Unknown::On", "::Unknown[int]::On"))
def test_current_module_unknown_constructor_owner_reports_its_qualifier(source: str) -> None:
    program = parse_program(source)
    assert isinstance(program.body, Block)
    expr = program.body.items[-1]
    assert isinstance(expr, VarRef)
    assert expr.qualifier is not None

    with pytest.raises(UnknownQualifierError) as exc_info:
        resolve_inline_entry(source)

    assert exc_info.value.span == expr.qualifier.span


def test_scoped_enum_members_and_nested_type_members_run_through_the_full_pipeline() -> None:
    from tests.agl.ir_harness import evaluate_ir_output

    output = evaluate_ir_output(
        "enum Option[T] | none | some(value: T)\n"
        "\n"
        "scope Option\n"
        "  def is-empty(value: Option[int]) -> bool = value is Option[int]::none\n"
        "end Option\n"
        "\n"
        "scope A\n"
        "  enum T[U] | value\n"
        "end A\n"
        "\n"
        "let option: Option[int] = Option[int]::some(value = 1)\n"
        "case option of\n"
        "  | Option[int]::some(value) => print value\n"
        "  | Option[int]::none => print 0\n"
        "print(Option::is-empty(Option[int]::none))\n"
        "let nested: A::T[int] = A::T[int]::value\n"
        "print(nested is A::T[int]::value)"
    )

    assert output == "1\ntrue\ntrue\n"


def test_current_module_anchored_multi_segment_chain_reports_its_unknown_path() -> None:
    with pytest.raises(UnknownQualifierError):
        resolve_inline_entry("::A::B::C")


def test_bare_self_qualified_dollar_suffixed_name_is_an_unknown_member() -> None:
    """``::exec$`` (a zero-segment self-reference) names no member of the own module."""
    with pytest.raises(UnknownMemberError) as exc_info:
        resolve_inline_entry("::exec$")

    assert span_text("::exec$", exc_info.value.span) == "::exec$"


def test_current_module_dollar_suffixed_owner_is_an_unknown_qualifier() -> None:
    """``::exec$::bar`` names no own scope or type ``exec$``."""
    with pytest.raises(UnknownQualifierError) as exc_info:
        resolve_inline_entry("::exec$::bar")

    assert span_text("::exec$::bar", exc_info.value.span) == "::exec$::bar"


def test_module_anchored_constructor_chain_never_falls_back_to_a_local_type() -> None:
    with pytest.raises(UnknownQualifierError):
        resolve_inline_entry("enum A | value\n/A::value")


_TYPE_NAMES = (
    "enum Root\n  | A\n\n"
    "type Count = int\n\n"
    "scope S\n"
    "  enum Col\n    | Red\n\n"
    "  type C = Col\n\n"
    "  type T = int\n\n"
    "  scope N\n"
    "    enum Dir\n      | Up\n"
    "  end N\n"
    "end S\n\n"
)


@pytest.mark.parametrize(
    ("source", "spelling"),
    (
        (f"{_TYPE_NAMES}print(Root)", "Root"),
        (f"{_TYPE_NAMES}print(Count)", "Count"),
        (f"{_TYPE_NAMES}print(::Count)", "::Count"),
        (f"{_TYPE_NAMES}print(S::Col)", "S::Col"),
        (f"{_TYPE_NAMES}print(::S::Col)", "::S::Col"),
        (f"{_TYPE_NAMES}print(S::C)", "S::C"),
        (f"{_TYPE_NAMES}print(S::N::Dir)", "S::N::Dir"),
        (f"{_TYPE_NAMES}print(S::T)", "S::T"),
        (f"{_TYPE_NAMES}scope S\n  def f() -> unit = print(Col)\nend S", "Col"),
        (f"{_TYPE_NAMES}scope S\n  def f() -> unit = print(N::Dir)\nend S", "N::Dir"),
        ("type A::Count = int\nA::Count", "A::Count"),
    ),
)
def test_type_name_without_a_constructor_is_not_a_value_at_any_scope_depth(
    source: str, spelling: str
) -> None:
    """A scoped enum, enum alias, or structural alias is rejected, spelled as written."""
    with pytest.raises(AglTypeError) as exc_info:
        resolve_inline_entry(source)

    assert type(exc_info.value) is AglTypeError
    assert span_text(source, exc_info.value.span) == spelling


_TYPE_NAME_LIB = (
    "enum Col\n  | Red\n\ntype T = int\n\nscope S\n  enum E\n    | X\n\n  type U = int\nend S\n"
)


@pytest.mark.parametrize(
    ("use", "spelling"),
    (
        ("lib::Col", "lib::Col"),
        ("lib::T", "lib::T"),
        ("lib::S::E", "lib::S::E"),
        ("lib::S::U", "lib::S::U"),
        ("/lib::S::E", "/lib::S::E"),
    ),
)
def test_imported_type_name_without_a_constructor_is_not_a_value(
    tmp_path: Path, use: str, spelling: str
) -> None:
    """An imported enum or structural alias is rejected as a value, spelled as written."""
    modules = {"entry": f"import lib\nprint({use})\n", "lib": _TYPE_NAME_LIB}

    with pytest.raises(AglTypeError) as exc_info:
        _entry_resolution(tmp_path, modules)

    assert type(exc_info.value) is AglTypeError
    assert span_text(modules["entry"], exc_info.value.span) == spelling


def test_structural_alias_owner_has_no_member(tmp_path: Path) -> None:
    """A structural alias owns no member, local or imported, at any scope depth."""
    with pytest.raises(UnknownMemberError):
        resolve_inline_entry(f"{_TYPE_NAMES}print(S::T::Red)")
    with pytest.raises(UnknownMemberError):
        _entry_resolution(
            tmp_path, {"entry": "import lib\nprint(lib::S::U::X)\n", "lib": _TYPE_NAME_LIB}
        )


_PALETTE_SCOPE = (
    "import palette\n\n"
    "scope palette\n  record Other\nend palette\n\n"
    "let c: palette::Color = palette::Color::Red\n"
)


@pytest.mark.parametrize(
    ("use", "identity"),
    (
        ("c is palette::Red", "bool"),
        ("case c of | palette::Red => 1 | _ => 2", "int"),
        ("case /palette::Pixel(x = 1) of | palette::Pixel(x) => x", "int"),
    ),
)
def test_same_named_module_route_supplies_what_a_local_scope_lacks(
    tmp_path: Path, use: str, identity: str
) -> None:
    """A pattern or ``is`` spelling the local scope does not declare is the route's."""
    modules = {
        "entry": f"{_PALETTE_SCOPE}{use}\n",
        "palette": "enum Color\n  | Red\n  | Blue\n\nrecord Pixel\n  x: int\n",
    }

    assert inline_verdict(tmp_path, modules) == ("accepted", type(None), None, identity)


@pytest.mark.parametrize(
    "source",
    (
        "scope Tools\n  def f() -> int = 0\nend Tools\n\nTools[int]::f()",
        (
            "scope Tools\n  def f() -> int = 0\nend Tools\n\nlet value = 1\n"
            "case value of | Tools[int]::f => 1"
        ),
        "scope Tools\n  def f() -> int = 0\nend Tools\n\nvalue is Tools[int]::f",
        "def Tools::f() -> int = 0\nTools[int]::f()",
    ),
)
def test_type_arguments_on_a_plain_scope_are_rejected_in_every_chain_position(
    source: str,
) -> None:
    with pytest.raises(TypeArgumentsError):
        resolve_inline_entry(source)


def test_an_unknown_member_beneath_an_applied_plain_scope_is_unknown() -> None:
    with pytest.raises(UnknownMemberError):
        resolve_inline_entry(
            "scope Tools\n  def f() -> int = 0\nend Tools\n\nlet value: Tools[int]::T = null"
        )


def test_long_expression_qualifier_chain_reports_the_unresolved_qualifier() -> None:
    with pytest.raises(UnknownQualifierError) as exc_info:
        resolve_inline_entry("First::Second::Third::member")

    assert exc_info.value.qualifier == "First::Second::Third"


def test_type_arguments_on_an_unresolved_leading_segment_are_an_unknown_qualifier() -> None:
    with pytest.raises(UnknownQualifierError):
        resolve_inline_entry("Type[int]::Second::member")


def test_imported_scoped_enum_owner_retains_its_scope_path_for_is_and_case(
    tmp_path: Path,
) -> None:
    """A pattern-qualified ``lib::A::Status::Good`` keeps ``lib``'s scoped owner."""
    resolution = _entry_resolution(
        tmp_path,
        {
            "entry": (
                "import lib\n"
                "let s: lib::A::Status = lib::A::Status::Good\n"
                "print(s is lib::A::Status::Good)\n"
                "print(case s of\n"
                '  | lib::A::Status::Good => "good"\n'
                '  | lib::A::Status::Bad => "bad")\n'
            ),
            "lib": "scope A\n  enum Status\n    | Good\n    | Bad\nend A\n",
        },
    )

    (is_test,) = _find_nodes(resolution.program, IsTest)
    is_cref = resolution.constructor_refs[is_test.node_id]
    assert (is_cref.owner_path, is_cref.owner_name) == (("A", "Status"), "Good")

    (case_node,) = _find_nodes(resolution.program, Case)
    good_pattern = case_node.branches[0].pattern
    assert isinstance(good_pattern, ConstructorPattern)
    case_cref = resolution.constructor_refs[good_pattern.node_id]
    assert (case_cref.owner_path, case_cref.owner_name) == (("A", "Status"), "Good")


def test_explicit_module_route_use_is_not_masked_by_a_same_named_local_scope(
    tmp_path: Path,
) -> None:
    """``use /geo/shapes::Point::*`` reaches the routed scope over a same-named local one."""
    resolution = _entry_resolution(
        tmp_path,
        {
            "entry": (
                "import geo/shapes\n"
                "use /geo/shapes::Point::*\n"
                "\n"
                "scope Point\n"
                "  def area() -> int = 1\n"
                "end Point\n"
                "\n"
                "def foreign() -> text = describe()\n"
                "def local() -> int = Point::area()\n"
            ),
            "geo/shapes": 'scope Point\n  def describe() -> text = "point"\nend Point\n',
        },
    )

    var_refs = _find_nodes(resolution.program, VarRef)
    (describe_ref,) = [node for node in var_refs if node.name == "describe"]
    assert resolution.resolution[describe_ref.node_id].module_id != ENTRY_ID

    (area_ref,) = [node for node in var_refs if node.name == "area"]
    assert resolution.resolution[area_ref.node_id].module_id == ENTRY_ID


def test_use_resolves_aliases_suffixes_anchored_routes_and_nested_scopes(tmp_path: Path) -> None:
    bindings = evaluate_ir_graph(
        "import pkg/tools\n"
        "import pkg/tools as Alias\n"
        "use tools::{ping as probe, Nested}\n"
        "use Alias::Nested::*\n"
        "use /pkg/tools as P\n"
        "let selected = probe()\n"
        "let retained-path = Nested::child()\n"
        "let nested = child()\n"
        "let renamed-route = P::ping()\n",
        {
            "pkg/tools": (
                "def ping() -> int = 1\n\nscope Nested\n  def child() -> int = 2\nend Nested\n"
            ),
        },
        tmp_path,
    )

    assert (bindings["selected"], bindings["renamed-route"]) == (IntValue(1), IntValue(1))
    assert (bindings["retained-path"], bindings["nested"]) == (IntValue(2), IntValue(2))


def test_use_wildcard_alias_facade_combines_module_members(tmp_path: Path) -> None:
    bindings = evaluate_ir_graph(
        "import pkg/* as Facade\nuse Facade::*\nlet result = first() + second()\n",
        {"pkg/a": "def first() -> int = 1\n", "pkg/b": "def second() -> int = 2\n"},
        tmp_path,
    )

    assert bindings["result"] == IntValue(3)


def test_use_wildcard_alias_facade_preserves_member_ambiguity(tmp_path: Path) -> None:
    modules = {
        "entry": "import pkg/* as Facade\nuse Facade::*\ncommon()\n",
        "pkg/a": "def common() -> int = 1\n",
        "pkg/b": "def common() -> int = 2\n",
    }

    with pytest.raises(AmbiguousQualificationError):
        _entry_resolution(tmp_path, modules)


@pytest.mark.parametrize(
    ("target", "call", "resolves"),
    (
        ("Point", "local()", True),
        ("Point", "remote()", True),
        ("::Point", "local()", True),
        ("::Point", "remote()", False),
        ("/Point", "remote()", True),
        ("/Point", "local()", False),
    ),
)
def test_use_target_combines_a_local_scope_with_a_same_named_route(
    tmp_path: Path, target: str, call: str, *, resolves: bool
) -> None:
    """``use Point::*`` opens the own scope and the module; ``::``/``/`` anchor one of them."""
    modules = {
        "Point": "def remote() -> int = 1\n",
        "entry": (
            f"import Point\nuse {target}::*\n\nscope Point\n  def local() -> int = 2\nend Point\n"
            f"let r = {call}\n"
        ),
    }

    if resolves:
        _entry_resolution(tmp_path, modules)
    else:
        with pytest.raises(AglScopeError):
            _entry_resolution(tmp_path, modules)


@pytest.mark.parametrize(
    "use_decl",
    ("use lib as L", "use lib::* hiding Flag::Ready"),
)
def test_use_aliases_and_hiding_do_not_leak_enum_variants(tmp_path: Path, use_decl: str) -> None:
    with pytest.raises(AglScopeError if use_decl.endswith("as L") else HiddenMemberError):
        _entry_resolution(
            tmp_path,
            {
                "entry": f"import lib\n{use_decl}\ndef selected() -> lib::Flag = Ready",
                "lib": "enum Flag\n  | Ready\n  | Waiting",
            },
        )


def test_wildcard_use_of_a_facade_reaches_a_referenced_enum_member(tmp_path: Path) -> None:
    """A bare-exposed enum's referenced (``::Name``) member is as reachable
    through a facade's wildcard ``use`` as an inline member already is."""
    bindings = evaluate_ir_graph(
        "import lib\n"
        "use lib::*\n"
        "def selected() -> lib::Rec = Rec(1)\n"
        "let as-member: E = selected()\n"
        "let result = as-member is Rec\n",
        {"lib": "record Rec\n  x: int\n\nenum E = ::Rec | Other"},
        tmp_path,
    )

    assert bindings["result"] == BoolValue(True)


def test_import_hiding_does_not_reintroduce_bare_enum_variant(tmp_path: Path) -> None:
    with pytest.raises(HiddenMemberError):
        _entry_resolution(
            tmp_path,
            {
                "entry": "import lib::* hiding Flag::Ready\ndef selected() -> Flag = Ready",
                "lib": "enum Flag\n  | Ready\n  | Waiting",
            },
        )


def test_selective_import_does_not_expose_unselected_nested_scope_to_later_use(
    tmp_path: Path,
) -> None:
    with pytest.raises(UnknownQualifierError):
        _entry_resolution(
            tmp_path,
            {
                "entry": "import lib::{A::ok}\nuse A::*\nuse Secret::*",
                "lib": (
                    "scope A\n"
                    "  def ok() -> int = 1\n"
                    "\n"
                    "  scope Secret\n"
                    "    def hidden() -> int = 2\n"
                    "  end Secret\n"
                    "end A"
                ),
            },
        )


def test_selective_import_keeps_unselected_nested_scope_qualified_use_route(
    tmp_path: Path,
) -> None:
    bindings = evaluate_ir_graph(
        "import lib::{A::ok}\nuse A::*\nuse lib::A::Secret::*\nlet result = hidden()\n",
        {
            "lib": (
                "scope A\n"
                "  def ok() -> int = 1\n"
                "\n"
                "  scope Secret\n"
                "    def hidden() -> int = 2\n"
                "  end Secret\n"
                "end A"
            ),
        },
        tmp_path,
    )

    assert bindings["result"] == IntValue(2)


@pytest.mark.parametrize(
    "entry",
    (
        "import lib\nuse lib::f::*",
        "import lib::{f}\nuse f::*",
    ),
)
def test_use_rejects_ordinary_function_targets(tmp_path: Path, entry: str) -> None:
    with pytest.raises(AglScopeError):
        _entry_resolution(
            tmp_path,
            {
                "entry": entry,
                "lib": "def f() -> int = 1",
            },
        )


def test_use_accepts_one_facade_scope_with_multiple_defining_modules(tmp_path: Path) -> None:
    bindings = evaluate_ir_graph(
        "import facade::{Scope}\nuse Scope::*\nlet result = alpha() + beta()\n",
        {
            "facade": "export source/a::{Scope}\nexport source/b::{Scope}",
            "source/a": "scope Scope\n  def alpha() -> int = 1\nend Scope",
            "source/b": "scope Scope\n  def beta() -> int = 2\nend Scope",
        },
        tmp_path,
    )

    assert bindings["result"] == IntValue(3)


def test_use_keeps_distinct_targets_from_one_module_ambiguous(tmp_path: Path) -> None:
    with pytest.raises(AmbiguousQualificationError):
        _entry_resolution(
            tmp_path,
            {
                "entry": (
                    "import lib as Scope\n"
                    "import lib::{Scope}\n"
                    "use Scope::*\n"
                    "def selected() -> int = member()"
                ),
                "lib": (
                    "def member() -> int = 1\n\nscope Scope\n  def member() -> int = 2\nend Scope"
                ),
            },
        )


def test_use_target_suffix_routes_combine_and_a_module_anchor_selects_one(tmp_path: Path) -> None:
    modules = {
        "entry": (
            "import one/Target\nimport two/Target\nuse Target::*\nlet r = first() + second()\n"
        ),
        "one/Target": "def first() -> int = 1\n",
        "two/Target": "def second() -> int = 2\n",
    }

    _entry_resolution(tmp_path, modules)

    with pytest.raises(AglScopeError):
        _entry_resolution(
            tmp_path,
            {**modules, "entry": modules["entry"].replace("use Target::*", "use /one/Target::*")},
        )


def test_use_bare_contributions_narrow_to_their_scope_region(tmp_path: Path) -> None:
    modules = {
        "lib": "def value() -> int = 1\n",
        "entry": (
            "import lib\n\nscope A\n  use lib::*\n  def available() -> int = value()\nend A\n"
        ),
    }
    _entry_resolution(tmp_path, modules)

    with pytest.raises(AglScopeError):
        _entry_resolution(
            tmp_path,
            {**modules, "entry": modules["entry"] + "def unavailable() -> int = value()\n"},
        )


def test_use_selection_hiding_and_renames_are_additive(tmp_path: Path) -> None:
    verdict = inline_verdict(
        tmp_path,
        {
            "entry": (
                "use Local::* hiding hidden\n"
                "use Local::{Nested::member as renamed}\n"
                "use Local::shown\n"
                "use Local as L\n"
                "\n"
                "scope Local\n"
                "  def shown() -> int = 1\n"
                "  def hidden() -> int = 2\n"
                "\n"
                "  scope Nested\n"
                "    def member() -> int = 3\n"
                "  end Nested\n"
                "end Local\n"
                "\n"
                "Nested::member() + renamed() + shown() + L::shown()\n"
            )
        },
    )
    assert verdict == ("accepted", type(None), None, "int")

    with pytest.raises(UnknownMemberError):
        _entry_resolution(
            tmp_path,
            {
                "entry": (
                    "use Local::* hiding missing\n"
                    "\n"
                    "scope Local\n"
                    "  def shown() -> int = 1\n"
                    "end Local\n"
                )
            },
        )


def test_local_use_rename_collision_is_ambiguous_when_used(tmp_path: Path) -> None:
    with pytest.raises(AmbiguousQualificationError):
        _entry_resolution(
            tmp_path,
            {
                "entry": (
                    "use S::{first as chosen, second as chosen}\n"
                    "\n"
                    "scope S\n"
                    "  def first() -> int = 1\n"
                    "  def second() -> int = 2\n"
                    "end S\n"
                    "\n"
                    "def selected() -> int = chosen()"
                )
            },
        )


def test_region_tailed_import_keeps_routes_global_and_bare_names_regional(tmp_path: Path) -> None:
    modules = {
        "lib": "def value() -> int = 1\n",
        "entry": (
            "scope A\n"
            "  import lib::*\n"
            "  def bare() -> int = value()\n"
            "end A\n"
            "\n"
            "scope B\n"
            "  def routed() -> int = lib::value()\n"
            "end B\n"
        ),
    }
    _entry_resolution(tmp_path, modules)

    with pytest.raises(AglScopeError):
        _entry_resolution(
            tmp_path,
            {
                **modules,
                "entry": modules["entry"].replace(
                    "def routed() -> int = lib::value()", "def routed() -> int = value()"
                ),
            },
        )


@pytest.mark.parametrize(
    "modules",
    (
        {
            "entry": "import empty\nuse empty::*",
            "empty": "import dependency",
            "dependency": "def value() -> int = 1",
        },
        {
            "entry": "import lib\nuse lib::Empty::*",
            "lib": "record Empty\n  value: int",
        },
        {
            "entry": "import lib\nuse /lib::Empty::*",
            "lib": "scope Empty\nend Empty",
        },
        {
            "entry": "import lib::{Empty}\nuse Empty::*",
            "lib": "record Empty\n  value: int",
        },
        {
            "entry": "import lib hiding only\nuse lib::*",
            "lib": "def only() -> int = 1",
        },
    ),
)
def test_use_accepts_nameable_targets_with_no_visible_members(
    tmp_path: Path, modules: dict[str, str]
) -> None:
    _entry_resolution(tmp_path, modules)


def test_unnameable_use_target_is_an_unknown_qualifier(tmp_path: Path) -> None:
    with pytest.raises(UnknownQualifierError) as caught:
        _entry_resolution(tmp_path, {"entry": "use Missing::*\n"})

    assert type(caught.value) is UnknownQualifierError
    assert caught.value.repair is MissRepair.IMPORT_MODULE


def test_unrelated_nested_scope_does_not_mask_a_root_import_route(tmp_path: Path) -> None:
    """A nested ``X::lib`` scope must not shadow an unrelated root import named ``lib``."""
    resolution = _entry_resolution(
        tmp_path,
        {
            "entry": (
                "import lib\n"
                "\n"
                "scope X\n"
                "\n"
                "  scope lib\n"
                "    def g() -> int = 1\n"
                "  end lib\n"
                "end X\n"
                "\n"
                "print(lib::A::f())\n"
            ),
            "lib": "scope A\n  def f() -> int = 7\nend A\n",
        },
    )

    (call_ref,) = [node for node in _find_nodes(resolution.program, VarRef) if node.name == "f"]
    assert resolution.resolution[call_ref.node_id].module_id != ENTRY_ID


@pytest.mark.parametrize(
    "entry_source",
    (
        "import lib\nprint(lib[int]::A::f())",
        "import lib\nprint(lib::A[int]::f())",
    ),
)
def test_type_arguments_are_rejected_on_imported_route_and_scope_segments(
    tmp_path: Path, entry_source: str
) -> None:
    with pytest.raises(TypeArgumentsError):
        resolve_program(
            make_graph_from_files(
                tmp_path, {"entry": entry_source, "lib": "scope A\n  def f() -> int = 7\nend A\n"}
            )
        )


def test_hidden_generic_does_not_validate_an_unrelated_plain_scope(tmp_path: Path) -> None:
    with pytest.raises(TypeArgumentsError):
        _entry_resolution(
            tmp_path,
            {
                "entry": (
                    "import one/shared\nimport two/shared hiding Box\nshared::Box[int]::describe()"
                ),
                "one/shared": "scope Box\n  def describe() -> int = 7\nend Box",
                "two/shared": "record Box[T]\n  value: T",
            },
        )


@pytest.mark.parametrize(
    "entry_source",
    ("import lib\nprint(lib::Box[int]::describe())", "import lib::*\nprint(Box[int]::describe())"),
)
def test_type_arguments_on_a_generic_type_never_reach_its_scope_functions(
    tmp_path: Path, entry_source: str
) -> None:
    """``Box[int]::describe()`` is rejected: ``describe`` is not an inline member of ``Box``."""
    with pytest.raises(TypeArgumentsError) as exc_info:
        _entry_resolution(
            tmp_path,
            {
                "entry": entry_source,
                "lib": 'record Box[T]\n  value: T\n\ndef Box::describe() -> text = "box"\n',
            },
        )
    span = exc_info.value.span
    assert span is not None
    assert entry_source[span.start_offset : span.end_offset] == "Box[int]"


def test_wildcard_import_tail_keeps_the_qualified_enum_owner_reachable(tmp_path: Path) -> None:
    """``import lib::*`` contributes bare owners without narrowing routes."""
    modules = {"entry": "import lib::*\nlib::Color::Red", "lib": "enum Color\n  | Red"}

    assert inline_verdict(tmp_path, modules) == (
        "accepted",
        type(None),
        None,
        "record lib::Color::Red",
    )


def test_unanchored_qualifier_searches_enclosing_scopes_innermost_first() -> None:
    assert enclosing_scope_bases(("outer", "inner")) == (("outer", "inner"), ("outer",), ())


def test_module_rooted_qualifier_searches_the_module_root_only() -> None:
    assert enclosing_scope_bases(("outer", "inner"), rooted=True) == ((),)
