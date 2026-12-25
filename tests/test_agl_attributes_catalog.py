"""Where each built-in attribute may sit and which arguments it takes.

Each case places an attribute in a standard-library module (so ``extern`` and
``builtin var`` targets are legal) and checks that name resolution accepts it
or rejects it at the attribute.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.modules.roots import RootSet

#: One declaration per attribute target; ``{a}`` is where the attribute goes.
_TARGETS = {
    "function": "{a}\ndef f() -> unit = ()\n",
    "program": "{a}\nprogram def main(x: int = 0) -> unit = ()\n",
    "extern": "{a}\nextern def f() -> unit\n",
    "builtin function": "{a}\nbuiltin def print[T](value: T) -> unit\n",
    "record": "{a}\nrecord R\n  x: int\n",
    "enum": "{a}\nenum E\n  | A\n",
    "enum member": "enum E\n  | {a} A(x: int)\n",
    "exception": "{a}\nexception Oops\n  x: int\n",
    "type alias": "{a}\ntype T = int\n",
    "trait": "{a}\ntrait Show[A]\n  def show(x: A) -> text\n",
    "trait member": "trait Show[A]\n  {a}\n  def show(x: A) -> text\n",
    "instance": (
        "trait Show[A]\n  def show(x: A) -> text\n"
        '{a}\ninstance Show[int]\n  def show(x: int) -> text = ""\n'
    ),
    "instance member": (
        "trait Show[A]\n  def show(x: A) -> text\n"
        'instance Show[int]\n  {a}\n  def show(x: int) -> text = ""\n'
    ),
    "instance member parameter": (
        "trait Show[A]\n  def show(x: A) -> text\n"
        'instance Show[int]\n  def show({a} x: int) -> text = ""\n'
    ),
    "binding": "{a}\nlet x: int = 1\n",
    "param binding": "{a}\n@param let x: int = 1\n",
    "param parameter": "def f({a} @param x: int = 1) -> unit = ()\n",
    "builtin var": "{a}\nbuiltin var setting: int = 1\n",
    "parameter": "def f({a} x: int) -> unit = ()\n",
    "text parameter": "def f({a} x: text) -> unit = ()\n",
    "lambda parameter": "let g = fn({a} x: int) => x\n",
    "field": "record R\n  {a} x: int\n",
    "method": "record R\n  x: int\n{a}\ndef R::get(self) -> int = self.x\n",
    "program parameter": "program def main({a} x: int) -> unit = ()\n",
    "text program parameter": "program def main({a} x: text) -> unit = ()\n",
    "text param parameter": 'def f({a} @param x: text = "") -> unit = ()\n',
    "module": "{a}\nlet x = 1\n",
    "scope region": "scope S\n  {a}\n  let x = 1\nend S\n",
}
_INNER_TARGETS = ("module", "scope region")

_DEF_FORMS = ("function", "program", "extern", "builtin function", "trait member")
_HOST_PARAMETERS = ("program parameter", "param binding", "param parameter")
_ZONED = (*_DEF_FORMS, "parameter", "program parameter", "param parameter", "field", "record")
_ZONED += ("exception", "enum member")
_NAMED = ("field", "enum member", "record")

#: Each attribute as written, the targets it sits on, and some it may not.
_PLACEMENTS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("arg-pos", _ZONED, ("enum", "lambda parameter", "binding", "builtin var", "module")),
    ("arg-std", _ZONED, ("type alias", "instance member parameter")),
    ("arg-named", _ZONED, ("trait", "instance member")),
    ('opt-short("x")', _HOST_PARAMETERS, ("parameter", "field")),
    ('opt-name("flag")', _HOST_PARAMETERS, ("parameter", "binding")),
    ('opt-env("FLAG")', _HOST_PARAMETERS, ("parameter",)),
    ('opt-metavar("N")', _HOST_PARAMETERS, ("parameter",)),
    ("opt-hidden", _HOST_PARAMETERS, ("parameter",)),
    ('inherit("a.b")', _HOST_PARAMETERS, ("parameter", "binding")),
    ('extern-name("g")', ("extern",), ("function", "builtin function")),
    ("param", ("binding",), ("record", "function", "scope region")),
    ("config(main::x = 1)", ("program",), ("function", "extern")),
    ('command("tool")', ("program",), ("function",)),
    (
        "test",
        ("function",),
        (
            "program",
            "extern",
            "builtin function",
            "method",
            "trait member",
            "instance member",
            "record",
            "binding",
            "module",
            "scope region",
        ),
    ),
    ("cases([1])", (), ("function", "program", "extern", "record", "binding")),
    ('doc("d")', tuple(_TARGETS), ()),
    ('allow("tab-indentation")', tuple(_TARGETS), ()),
    ('exempts("unquoted-exec-hole")', _DEF_FORMS, ("record", "instance member", "module")),
    ("shell-quoted", _DEF_FORMS, ("field", "binding")),
    (
        "shell-command",
        ("text parameter", "text program parameter", "text param parameter"),
        ("lambda parameter", "instance member parameter", "field", "function", "binding"),
    ),
    ('name("n")', _NAMED, ("enum", "function")),
    ('json-name("n")', _NAMED, ("enum", "type alias")),
    ("opaque", ("record",), ("enum", "exception")),
)


def _diagnostic_positions(tmp_path: Path, source: str) -> list[tuple[int, int]]:
    """Resolve *source* as standard-library module ``std/probe``; return its error positions."""
    module = tmp_path / "src" / "probe.agl"
    module.parent.mkdir(exist_ok=True)
    module.write_text(source, encoding="utf-8")
    module.with_suffix(".py").write_text("", encoding="utf-8")
    prepared = PipelineDriver.prepare_program(
        "import std/probe\n",
        roots=RootSet(roots=frozenset(), stdlib_roots=frozenset({tmp_path})),
        default_stdlib=False,
    )
    assert all(Path(d.source_label).name == "probe.agl" for d in prepared.diagnostics)
    return [(d.line, d.column) for d in prepared.diagnostics]


def _placed(attribute: str, target: str) -> tuple[str, tuple[int, int]]:
    """Return *target*'s declaration carrying *attribute* and the attribute's position."""
    template = _TARGETS[target]
    marker = "@!" if target in _INNER_TARGETS else "@"
    before = template[: template.index("{a}")]
    position = (before.count("\n") + 1, len(before) - before.rfind("\n"))
    return template.replace("{a}", marker + attribute), position


@pytest.mark.parametrize(
    ("attribute", "target"),
    [(attribute, target) for attribute, admitted, _ in _PLACEMENTS for target in admitted],
)
def test_an_attribute_is_accepted_on_its_targets(
    tmp_path: Path, attribute: str, target: str
) -> None:
    source, _ = _placed(attribute, target)

    assert _diagnostic_positions(tmp_path, source) == []


@pytest.mark.parametrize(
    ("attribute", "target"),
    [(attribute, target) for attribute, _, refused in _PLACEMENTS for target in refused],
)
def test_an_attribute_is_rejected_on_other_targets(
    tmp_path: Path, attribute: str, target: str
) -> None:
    source, position = _placed(attribute, target)

    assert _diagnostic_positions(tmp_path, source) == [position]


@pytest.mark.parametrize(
    ("attributes", "verdict"),
    (
        ("@opaque", []),
        ('@opaque("x")', [(1, 1)]),
        ('@doc("a", "b")', [(1, 1)]),
        ("@doc", [(1, 1)]),
        ('@name("a", "b")', []),
        ('@json-name("a", "b")', [(1, 1)]),
        ("@command", [(1, 1)]),
        ("@unknown-attribute", [(1, 1)]),
        ("@arg-pos @arg-std", [(1, 10)]),
        ("@arg-named @arg-pos", [(1, 12)]),
        ('@doc("a") @doc("b")', [(1, 11)]),
    ),
)
def test_argument_shapes_conflicts_and_repeats(
    tmp_path: Path, attributes: str, verdict: list[tuple[int, int]]
) -> None:
    source = f"{attributes}\nrecord R\n  x: int\n"

    assert _diagnostic_positions(tmp_path, source) == verdict


@pytest.mark.parametrize(
    ("attribute", "verdict"),
    (
        ('@allow("noop-parse-retries", "unused-module-doc")', []),
        ('@allow("no-such-warning")', [(1, 8)]),
        ('@exempts("unquoted-exec-hole")', []),
        ('@exempts("tab-indentation")', [(1, 10)]),
        ('@exempts("no-such-warning")', [(1, 10)]),
    ),
)
def test_warning_lists_name_catalog_warnings(
    tmp_path: Path, attribute: str, verdict: list[tuple[int, int]]
) -> None:
    source = f"{attribute}\ndef f() -> unit = ()\n"

    assert _diagnostic_positions(tmp_path, source) == verdict
