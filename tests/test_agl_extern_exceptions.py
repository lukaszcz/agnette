"""Exception behavior at the AgL/Python extern boundary."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.ir.ids import NominalId
from agnette.agl.runtime.boundary import AglException
from agnette.agl.semantics.values import ExceptionValue, TextValue
from tests.agl.ir_harness import evaluate_ir_raises_with_externs


def _problem() -> ExceptionValue:
    return ExceptionValue(
        NominalId(9_000_001),
        {"message": TextValue("callback"), "detail": TextValue("original")},
    )


@pytest.mark.parametrize(
    "value",
    ["not an exception", object(), [], {}, lambda: None],
)
def test_carrier_rejects_every_non_exception_python_value(value: object) -> None:
    with pytest.raises(TypeError):
        AglException(value)


def test_carrier_name_is_reserved_when_an_agl_exception_uses_it(tmp_path: Path) -> None:
    """``agl.AglException`` stays the carrier; the AgL type is reached by its module path."""
    exc = evaluate_ir_raises_with_externs(
        "exception AglException extends Exception\n"
        "extern def raise_named() -> int\n"
        "let _ = raise_named()\n"
        "()\n",
        "from agl import AglException, nominals\n"
        "def raise_named():\n"
        "    raise AglException(nominals.entry.AglException(message='companion'))\n",
        tmp_path,
    )

    assert exc.type_name == "AglException"
    assert exc.fields["message"] == "companion"


def test_str_of_agl_exception_is_the_message() -> None:
    """A companion's ``str(AglException(...))`` is the AgL exception's message."""
    problem = _problem()

    assert str(AglException(problem)) == "callback"
