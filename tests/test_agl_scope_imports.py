"""Import and ``use`` contributions: bare names, qualified routes, hiding, built-in names."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglError, HiddenMemberError
from agnette.agl.modules.ids import ModuleId
from agnette.agl.scope.program import resolve_program
from agnette.agl.scope.symbols import (
    AglScopeError,
    AmbiguousQualificationError,
    UnknownMemberError,
    UnknownQualifierError,
)
from agnette.agl.semantics.values import BoolValue, IntValue, TextValue
from tests.agl._scope_helpers import find_varref
from tests.agl.ir_harness import evaluate_ir_graph, make_inline_graph_from_files
from tests.agl.qualifier_support import span_text

_TEXT = "def trim() -> int = 1\ndef split() -> int = 2\ndef debug() -> int = 3"


def _rejection(tmp_path: Path, modules: dict[str, str]) -> tuple[type[AglError], str | None]:
    """The class of *modules*' rejection and the entry text its span covers."""
    with pytest.raises(AglError) as raised:
        resolve_program(make_inline_graph_from_files(tmp_path, modules, default_stdlib=False))
    return type(raised.value), span_text(modules["entry"], raised.value.span)


def _module_of(tmp_path: Path, modules: dict[str, str], name: str) -> ModuleId:
    """The module declaring the entry's last reference to *name*."""
    graph = make_inline_graph_from_files(tmp_path, modules, default_stdlib=False)
    entry = resolve_program(graph).modules[graph.entry_id].resolved
    return entry.resolution[find_varref(entry.program, name, -1).node_id].module_id


@pytest.mark.parametrize(
    ("entry", "name", "module"),
    [
        pytest.param("import tools/text\nlet x = text::split()", "split", "tools/text", id="plain"),
        pytest.param(
            "import tools/text::{trim}\nlet x = text::split()", "split", "tools/text", id="tail"
        ),
        pytest.param(
            "import tools/text::{trim as clean}\nlet x = trim() + clean()",
            "trim",
            "tools/text",
            id="renamed-tail-keeps-the-name",
        ),
        pytest.param(
            "import tools/text::{trim as clean}\nlet x = trim() + clean()",
            "clean",
            "tools/text",
            id="renamed-tail-adds-the-rename",
        ),
        pytest.param(
            "import tools/text as settings hiding debug\nlet x = settings::trim()",
            "trim",
            "tools/text",
            id="alias-keeps-unhidden-members",
        ),
        pytest.param(
            "import tools/text as settings hiding debug\nimport tools/text\nlet x = text::debug()",
            "debug",
            "tools/text",
            id="alias-hiding-stays-on-the-alias",
        ),
        pytest.param(
            "import tools/text hiding trim\nimport tools/text hiding split\nlet x = text::trim()",
            "trim",
            "tools/text",
            id="each-import-keeps-its-own-hiding",
        ),
        pytest.param(
            "import one/text hiding trim\nimport two/text\nlet x = text::trim()",
            "trim",
            "two/text",
            id="hiding-on-one-route-leaves-the-other",
        ),
        pytest.param(
            "scope A\n  import tools/text::{trim}\nend A\n\nlet x = text::split()",
            "split",
            "tools/text",
            id="regional-tail-keeps-the-module-route",
        ),
        pytest.param(
            "scope L\n  import one/text::{trim}\n  def f() -> int = trim()\nend L\n\n"
            "scope R\n  import two/text::{trim}\n  def g() -> int = trim()\nend R\n\n()",
            "trim",
            "two/text",
            id="regional-tails-stay-apart",
        ),
    ],
)
def test_import_reaches_the_selected_declaration(
    tmp_path: Path, entry: str, name: str, module: str
) -> None:
    modules = {"entry": entry, "tools/text": _TEXT, "one/text": _TEXT, "two/text": _TEXT}
    assert _module_of(tmp_path, modules, name) == ModuleId.from_path(module)


@pytest.mark.parametrize(
    ("entry", "error", "selected"),
    [
        pytest.param("import tools/text\nlet x = trim()", AglScopeError, "trim", id="plain-bare"),
        pytest.param(
            "import tools/text::{trim}\nlet x = split()", AglScopeError, "split", id="unselected"
        ),
        pytest.param(
            "import tools/text as settings\nlet x = text::trim()",
            UnknownQualifierError,
            "text::trim",
            id="alias-replaces-the-module-route",
        ),
        pytest.param(
            "import tools/text as settings hiding debug\nlet x = settings::debug()",
            HiddenMemberError,
            "settings::debug",
            id="alias-hides-qualified",
        ),
        pytest.param(
            "import tools/text::* hiding debug\nlet x = debug()",
            HiddenMemberError,
            "debug",
            id="glob-hides-bare",
        ),
        pytest.param(
            "import tools/text::* hiding debug\nlet x = text::debug()",
            HiddenMemberError,
            "text::debug",
            id="glob-hides-qualified",
        ),
        pytest.param(
            "import one/text\nimport two/text\nlet x = text::trim()",
            AmbiguousQualificationError,
            "text::trim",
            id="two-routes",
        ),
        pytest.param(
            "scope A\n  import tools/text::{trim}\nend A\n\nlet x = trim()",
            AglScopeError,
            "trim",
            id="regional-tail-stays-regional",
        ),
        pytest.param(
            "import tools/text::{unknown}\n()",
            UnknownMemberError,
            "import tools/text::{unknown}",
            id="unknown-tail",
        ),
        pytest.param(
            "import tools/text hiding unknown\n()",
            UnknownMemberError,
            "import tools/text hiding unknown",
            id="unknown-hiding",
        ),
    ],
)
def test_import_rejects_what_it_does_not_reach(
    tmp_path: Path, entry: str, error: type[AglError], selected: str
) -> None:
    modules = {"entry": entry, "tools/text": _TEXT, "one/text": _TEXT, "two/text": _TEXT}
    assert _rejection(tmp_path, modules) == (error, selected)


def test_a_wildcard_tail_selects_its_member_from_every_matching_module(tmp_path: Path) -> None:
    modules = {
        "entry": "import pkg/*::{shared as api}\nlet x = api()",
        "pkg/left": "def shared() -> int = 1\ndef left() -> int = 1",
        "pkg/right": "def shared() -> int = 2",
    }
    assert _rejection(tmp_path, modules) == (AmbiguousQualificationError, "api")
    modules["entry"] = "import pkg/*::{shared as api}\nlet x = left()"
    assert _rejection(tmp_path, modules) == (AglScopeError, "left")


def test_a_wildcard_tail_member_missing_from_a_matching_module_is_rejected(
    tmp_path: Path,
) -> None:
    modules = {
        "entry": "import pkg/*::{shared}\n()",
        "pkg/left": "def shared() -> int = 1",
        "pkg/right": "def right() -> int = 2",
    }
    assert _rejection(tmp_path, modules) == (UnknownMemberError, "import pkg/*::{shared}")


def test_a_glob_exposes_a_scoped_member_beneath_its_bare_owner(tmp_path: Path) -> None:
    modules = {
        "entry": "import tools/geo::*\nlet p = Geo::Point(x = 1)",
        "tools/geo": "scope Geo\n  record Point\n    x: int\nend Geo",
    }
    graph = make_inline_graph_from_files(tmp_path, modules, default_stdlib=False)
    entry = resolve_program(graph).modules[graph.entry_id].resolved
    constructor = entry.constructor_refs[find_varref(entry.program, "Point").node_id]
    assert (constructor.owner_module_id, constructor.owner_path) == (
        ModuleId.from_path("tools/geo"),
        ("Geo",),
    )


_LIB = """\
def f() -> int = 1
def print() -> int = 2
let limit = 6
var count = 7
record Rec
  n: int

scope S
  def g() -> int = 3
  def print() -> int = 4

  scope Inner
    def h() -> int = 5
  end Inner

end S
"""

_TYPES_LIB = "type print = int\ntype Alias = int\nrecord Rec\n  n: int\n"
_CONSTRUCTING_ALIAS_LIB = "record Box\n  n: int\n\ntype print = Box\ntype P = Box\n"


def _resolve(tmp_path: Path, entry: str, lib: str = _LIB, *, stdlib: bool = False) -> None:
    resolve_program(
        make_inline_graph_from_files(tmp_path, {"entry": entry, "lib": lib}, default_stdlib=stdlib)
    )


def _rejected_at_its_declaration(tmp_path: Path, entry: str, lib: str = _LIB) -> None:
    """Assert *entry* is rejected at its last declaration naming ``lib``."""
    declaration = [line.strip() for line in entry.splitlines() if "lib::" in line][-1]
    assert _rejection(tmp_path, {"entry": entry, "lib": lib}) == (AglScopeError, declaration)


@pytest.mark.parametrize(
    "entry",
    [
        "import lib::{f as exec}\n()",
        "import lib::f as print\n()",
        "import lib::{Rec as exec}\n()",
        "import lib::{limit as exec}\n()",
        "import lib::count as print\n()",
        "import lib::{S::g as render}\n()",
        "import lib::{print}\n()",
        "import lib::print\n()",
        "import lib::{Rec, print}\n()",
        "import lib\nuse lib::{f as exec}\n()",
        "import lib\nuse lib::f as exec\n()",
        "import lib\nuse lib::S::g as exec\n()",
        "import lib\nuse lib::S::{g as ask}\n()",
        "import lib\nuse lib::{Rec as copy}\n()",
        "import lib\nuse lib::{limit as exec}\n()",
        "import lib\nuse lib::count as print\n()",
        "import lib\nuse lib::{print}\n()",
        "import lib\nuse lib::print\n()",
        "import lib\nuse lib::S::{print}\n()",
        "import lib\n\nscope T\n  import lib::{f as exec}\n\nend T\n\n()",
    ],
)
def test_rename_or_selection_to_an_unreadable_built_in_name_is_rejected(
    tmp_path: Path, entry: str
) -> None:
    _rejected_at_its_declaration(tmp_path, entry)


@pytest.mark.parametrize(
    "entry",
    [
        "import lib::*\n()",
        "import lib\nuse lib::*\n()",
        "import lib::* hiding print\n()",
        "import lib as print\n()",
        "import lib\nuse lib as print\n()",
        "import lib::{S as print}\n()",
        "import lib::{S::print}\n()",
        "import lib::{f}\n()",
        "import lib\nuse lib::{S::print}\n()",
        "import lib\nuse lib::{f as g}\n()",
    ],
)
def test_built_in_name_uses_that_can_never_be_read_bare_stay_legal_when_none_is(
    tmp_path: Path, entry: str
) -> None:
    _resolve(tmp_path, entry)


@pytest.mark.parametrize(
    "entry",
    [
        "import lib::{print}\n()",
        "import lib::{Alias as exec}\n()",
        "import lib::{print as exec}\n()",
        "import lib\nuse lib::{print}\n()",
        "import lib\nuse lib::{Alias as print}\n()",
        "import lib\nuse lib::Alias as print\n()",
    ],
)
def test_type_only_members_may_take_built_in_names(tmp_path: Path, entry: str) -> None:
    _resolve(tmp_path, entry, _TYPES_LIB)


@pytest.mark.parametrize(
    "entry",
    [
        "import lib::{P as exec}\n()",
        "import lib::P as exec\n()",
        "import lib::{print}\n()",
        "import lib::print\n()",
        "import lib\nuse lib::{P as print}\n()",
        "import lib\nuse lib::P as print\n()",
        "import lib\nuse lib::{print}\n()",
        "import lib\nuse lib::print\n()",
    ],
)
def test_constructing_alias_may_not_take_a_built_in_name(tmp_path: Path, entry: str) -> None:
    _rejected_at_its_declaration(tmp_path, entry, _CONSTRUCTING_ALIAS_LIB)


_ALIASED_LIB = """\
record Base
  x: int

record Base::Rec
  y: int

type Geo = Base

def Base::f(a: int, b: int) -> int = a - b
"""


@pytest.mark.parametrize(
    "entry", ["import lib::{Geo::f as print}\n()", "import lib::{Geo::Rec as exec}\n()"]
)
def test_a_value_named_through_an_alias_may_not_take_a_built_in_name(
    tmp_path: Path, entry: str
) -> None:
    _rejected_at_its_declaration(tmp_path, entry, _ALIASED_LIB)


@pytest.mark.parametrize(("item", "value"), [("E", "print::One"), ("Num", "1")])
def test_a_type_named_through_an_alias_may_take_a_built_in_name(
    tmp_path: Path, item: str, value: str
) -> None:
    lib = """\
record Base

scope Base
  enum E
    | One

  type Num = int
end Base

type Geo = Base
"""
    entry = f"import lib::{{Geo::{item} as print}}\nlet x: print = {value}\nlet same = x == {value}"
    assert evaluate_ir_graph(entry, {"lib": lib}, tmp_path)["same"] == BoolValue(True)


def test_a_function_named_through_an_alias_may_take_an_operator_name(tmp_path: Path) -> None:
    entry = "import lib::{Geo::f as <+>}\nlet r = <+>(5, 3)"
    assert evaluate_ir_graph(entry, {"lib": _ALIASED_LIB}, tmp_path)["r"] == IntValue(2)


_OWN_RENDER = "def render(value: int) -> int = value"


@pytest.mark.parametrize(
    ("header", "lib"),
    [
        ("import std/prelude::{render}\n", _OWN_RENDER),
        ("import std/prelude\nuse std/prelude::*\n", _OWN_RENDER),
        ("import std/prelude\nuse std/prelude::render\n", _OWN_RENDER),
        ("import std/prelude::{render}\nimport lib::*\n", _OWN_RENDER),
        ("import std/prelude::{render}\nimport lib\nuse lib::*\n", _OWN_RENDER),
        ("import std/prelude\nimport lib::*\n", "export std/prelude::{render}"),
        ("import std/prelude\nimport lib\nuse lib::*\n", "export std/prelude::{render}"),
    ],
)
@pytest.mark.parametrize("region", [False, True])
def test_a_built_in_is_read_bare_wherever_a_tail_or_use_exposes_it(
    tmp_path: Path, header: str, lib: str, region: bool
) -> None:
    """A library's own function of its name, exposed beside it, does not compete."""
    body = f"{header}let shown = render(1)\n"
    entry = (
        f"scope S\n{textwrap.indent(body, '  ')}end S\n\nlet result = S::shown"
        if region
        else f"{body}let result = shown"
    )

    bindings = evaluate_ir_graph(entry, {"lib": lib}, tmp_path)

    assert bindings["result"] == TextValue("1")


@pytest.mark.parametrize(
    "header",
    [
        "import std/prelude\n",
        "import std/prelude\nuse std/prelude::{print}\n",
        "import std/prelude\nimport lib::*\n",
        "import std/prelude::{render}\nuse std/prelude::{print as render}\n",
        "import std/prelude\n\nscope S\n  use std/prelude::*\nend S\n\n",
        "import std/prelude\n\nscope S\n  import std/prelude::{render}\nend S\n\n",
    ],
)
def test_a_built_in_no_tail_or_use_exposes_is_not_defined(tmp_path: Path, header: str) -> None:
    entry = f"{header}render(1)"
    graph = make_inline_graph_from_files(tmp_path, {"entry": entry, "lib": _OWN_RENDER})

    with pytest.raises(AglScopeError) as raised:
        resolve_program(graph)

    assert span_text(entry, raised.value.span) == "render"


@pytest.mark.parametrize(
    "entry",
    [
        "import lib::{S as <&>}\n()",
        "import lib::{S::Inner as <&>}\n()",
        "import lib\nuse lib::{S as <&>}\n()",
        "import lib\nuse lib::S::{Inner as <&>}\n()",
    ],
)
def test_scope_may_not_be_renamed_to_an_operator(tmp_path: Path, entry: str) -> None:
    _rejected_at_its_declaration(tmp_path, entry)


@pytest.mark.parametrize(
    "entry",
    ["import lib::{f as <+>}\n()", "import lib\nuse lib::{Rec as <&>}\n()"],
)
def test_members_may_be_renamed_to_an_operator(tmp_path: Path, entry: str) -> None:
    _resolve(tmp_path, entry)
