"""Visibility of the ``std/dict`` standard-library module."""

from __future__ import annotations

import pytest

from agnette.agl.scope.symbols import AglScopeError
from tests.agl.module_graph import resolve_and_check_inline_entry


def test_dict_methods_are_ambient_but_from_entries_requires_an_import() -> None:
    resolve_and_check_inline_entry(
        'let values = {"one": 1}\nvalues.get("one")\n',
    )

    with pytest.raises(AglScopeError):
        resolve_and_check_inline_entry("from-entries([])\n")

    resolve_and_check_inline_entry(
        'import std/dict\ndict::from-entries([Pair(first = "one", second = 1)])\n',
    )
