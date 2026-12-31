"""``as json`` needs a ``Show`` only for the ``raw`` of a cast that can fail."""

from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglTypeError
from agnette.agl.semantics.values import JsonValue, TextValue
from tests._agl_helpers import (
    check_agl_program,
    eval_ok,
    repl_session,
    repl_session_with_root,
)

_UNBOUNDED = """\
record Tag[T]
  item: T

instance[T]{Complete[T]} Show[Tag[T]]
  def show(self) = "tag"

record Pair[A]
  left: A
  right: A

record Sprouting[A]
  value: Tag[A]
  next: Option[Sprouting[Pair[A]]]

let sprouting = Sprouting(value = Tag(item = true), next = None)
"""


def test_a_value_without_a_show_is_encoded() -> None:
    session = repl_session()
    eval_ok(session, _UNBOUNDED)

    encoded = {"value": {"item": True}, "next": {"$case": "None"}}
    assert eval_ok(session, "sprouting as json").value == JsonValue(encoded)
    assert eval_ok(session, "(sprouting as? json).unwrap()").value == JsonValue(encoded)


def test_rendering_that_value_is_still_rejected(tmp_path: Path) -> None:
    with pytest.raises(AglTypeError):
        check_agl_program(tmp_path, {"entry": _UNBOUNDED + "print(sprouting as text)\n"})


def test_a_failed_encoding_reports_the_value_by_its_show(tmp_path: Path) -> None:
    # The library is compiled without knowing the entry's exceptions.
    (tmp_path / "lib.agl").write_text(
        "exception Base extends Exception\n"
        'instance Show[Base]\n  def show(self) = "a base"\n'
        "def encoded(value: Base) -> json = value as json\n"
    )
    session = repl_session_with_root(tmp_path)
    eval_ok(session, "import lib::*")
    eval_ok(session, "exception Holder extends Base\n  run: () -> int")
    eval_ok(session, 'let held = Holder(message = "m", run = fn() => 1)')

    raw = eval_ok(session, "try encoded(held) as text catch CastError as e => e.raw").value

    assert raw == TextValue("a base")
