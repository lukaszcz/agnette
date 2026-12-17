"""Imported type names exclude functions without changing hiding or alias views."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.diagnostics import HiddenMemberError
from agnette.agl.repl import ReplSession
from agnette.agl.scope.symbols import AglScopeError, UnknownMemberError
from agnette.agl.semantics.values import IntValue
from tests.agl.qualifier_support import inline_verdict, span_text

_TYPES = (
    "record Thing\n  value: int\n"
    "type Alias = Thing\n"
    "\n"
    "scope Nested\n  type Number = int\nend Nested\n"
    "\n"
    "def helper() -> int = 1\n"
)
_FUNCTIONS = "def Thing() -> int = 7\ndef Alias() -> int = 8\n"


_RECEIVERS = ("Thing", "Renamed", "Function")


def _receiver_verdicts(tmp_path: Path, modules: dict[str, str], entry: str) -> set[str]:
    """The *_RECEIVERS* a method ``self`` receiver may name after *entry*'s imports.

    Every other receiver is rejected at its ``self`` parameter.
    """
    accepted: set[str] = set()
    for name in _RECEIVERS:
        source = f"{entry}\ndef {name}::m(self) -> int = 1\n1"
        phase, error, span, identity = inline_verdict(
            tmp_path / name, {**modules, "entry": source}, stdlib=False
        )
        if phase == "accepted":
            assert (error, identity) == (type(None), "int"), name
            accepted.add(name)
        else:
            assert (phase, error, span_text(source, span)) == ("scope", AglScopeError, "self")
    return accepted


@pytest.mark.parametrize(
    ("imports", "expected"),
    [
        ("import functions::*", set()),
        ("import types::*", {"Thing"}),
        ("import functions::*\nimport types::*", {"Thing"}),
        ("import types::*\nimport functions::*", {"Thing"}),
        ("import types::* hiding Thing", set()),
        ("import types::* hiding Alias", set()),
        ("import types::* hiding Thing\nimport types::*", {"Thing"}),
        ("import types::{Thing as Renamed, helper as Function}", {"Thing", "Renamed"}),
        ("scope Local\n  import types::*\nend Local", set()),
        ("import facade::*", set()),
    ],
)
def test_root_import_tails_and_hiding_decide_which_imported_types_take_methods(
    tmp_path: Path, imports: str, expected: set[str]
) -> None:
    """Only a type a root import tail exposes, and no ``hiding`` withholds, takes a method."""
    modules = {
        "types": _TYPES,
        "functions": _FUNCTIONS,
        "facade": "import types\nexport types hiding Thing\n",
    }

    assert _receiver_verdicts(tmp_path, modules, imports) == expected


@pytest.mark.parametrize("function_first", [False, True])
def test_imported_functions_do_not_replace_a_same_named_type(
    tmp_path: Path, function_first: bool
) -> None:
    imports = ["import types::*", "import functions::*"]
    if function_first:
        imports.reverse()
    verdict = inline_verdict(
        tmp_path,
        {
            "types": _TYPES,
            "functions": _FUNCTIONS,
            "entry": "\n".join(imports) + "\nlet item: Alias = types::Thing(value = 3)\nitem.value",
        },
        stdlib=False,
    )
    phase, error, _span, identity = verdict
    assert (phase, error, identity) == ("accepted", type(None), "int")


@pytest.mark.parametrize("item", ["Alias::Missing", "Alias::Missing::member"])
def test_unused_imports_without_type_tails_still_validate_hiding_items(
    tmp_path: Path, item: str
) -> None:
    entry = f"import types hiding {item}\nimport types::helper\n1"
    phase, error, span, _identity = inline_verdict(
        tmp_path, {"types": _TYPES, "entry": entry}, stdlib=False
    )
    declaration = f"import types hiding {item}"
    assert (phase, error, span_text(entry, span)) == ("scope", UnknownMemberError, declaration)


def test_scoped_unhiding_does_not_change_the_root_type_view(tmp_path: Path) -> None:
    phase, error, _span, identity = inline_verdict(
        tmp_path,
        {
            "types": _TYPES,
            "entry": (
                "import types::* hiding Thing\n"
                "\n"
                "scope Local\n"
                "  import types::*\n"
                "  let item: Alias = Thing(value = 4)\n"
                "end Local\n\nLocal::item.value"
            ),
        },
        stdlib=False,
    )
    assert (phase, error, identity) == ("accepted", type(None), "int")


@pytest.mark.parametrize(
    ("library", "receiver", "accepted"),
    [
        ("record Selected\n  v: int\n", "Selected", True),
        ("def Selected() -> int = 2\n", "Selected", False),
        ("record Replacement\n  v: int\n", "Replacement", True),
    ],
)
def test_an_imported_type_name_takes_methods_until_the_dependency_drops_it(
    tmp_path: Path, library: str, receiver: str, *, accepted: bool
) -> None:
    entry = f"import library::*\ndef {receiver}::m(self) -> int = 1\n1"
    verdict = inline_verdict(tmp_path, {"library": library, "entry": entry}, stdlib=False)

    phase, error, span, _identity = verdict
    expected = ("accepted", type(None), None) if accepted else ("scope", AglScopeError, "self")
    assert (phase, error, span_text(entry, span)) == expected


def test_retained_aliases_track_current_import_hiding_and_keep_value_identity(
    tmp_path: Path,
) -> None:
    (tmp_path / "types.agl").write_text(
        _TYPES + "enum Thing::Color\n  | Red\n  | Green\n", encoding="utf-8"
    )
    session = ReplSession(cwd=tmp_path)
    for entry in (
        "import types::*",
        "type Saved = Alias",
        "let old: Saved = Saved(value = 5)",
    ):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics
    assert session.eval_entry("import types::* hiding Thing::Color::Red").ok
    assert isinstance(session.eval_entry("Saved::Color::Red").failure, HiddenMemberError)
    assert session.eval_entry("old.value").value == IntValue(5)
    assert session.eval_entry("import types::*").ok
    assert session.eval_entry("Saved::Color::Red").ok
    assert session.eval_entry("Saved(value = 6).value").value == IntValue(6)
    assert session.eval_entry("old.value").value == IntValue(5)
