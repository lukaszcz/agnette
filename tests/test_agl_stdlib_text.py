"""Visibility and typing of the ``std/text`` standard-library module."""

from __future__ import annotations

import pytest

from agnette.agl.scope.symbols import AglScopeError
from agnette.agl.typecheck.env import AglTypeError
from tests.agl.module_graph import resolve_and_check_inline_entry


def test_text_methods_are_ambient_but_interp_requires_an_import() -> None:
    resolve_and_check_inline_entry('"value".trim()\n')

    with pytest.raises(AglScopeError):
        resolve_and_check_inline_entry('interp("value", {})\n')

    resolve_and_check_inline_entry('import std/text\ntext::interp("value", {})\n')
    resolve_and_check_inline_entry('import std/text\ntext::join(["a", "b"], ",")\n')

    with pytest.raises(AglTypeError):
        resolve_and_check_inline_entry('var value = "x"\nvalue[0] := "y"\n')
