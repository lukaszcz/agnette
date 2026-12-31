"""Constants reached through a chain of bindings that doubles its references at every step.

Following every path of such a chain would never end.
"""

from __future__ import annotations

import pytest

from agnette.agl.typecheck.env import AglTypeError
from tests.agl.module_graph import resolve_and_check_entry
from tests.agl.qualifier_support import span_text

_DEPTH = 64


def _chain(first: str) -> str:
    """*first* declares ``a0``; each later binding reads the one before it twice."""
    return f"{first}\n" + "".join(
        f'let a{index} = "%{{a{index - 1}}}%{{a{index - 1}}}"\n' for index in range(1, _DEPTH + 1)
    )


@pytest.mark.parametrize(
    ("first", "fixed"),
    [('let a0 = ""', True), ('var a0 = ""', False), ('@param\nlet a0 = ""', False)],
    ids=["let", "var", "param"],
)
def test_a_shell_hole_is_fixed_if_every_binding_of_its_chain_is(first: str, fixed: bool) -> None:
    source = _chain(first) + f'program def main() -> unit =\n  exec "echo %{{a{_DEPTH}}}"\n'

    warnings = resolve_and_check_entry(source).warnings

    assert [warning.warning_name for warning in warnings] == (
        [] if fixed else ["unquoted-exec-hole"]
    )


@pytest.mark.parametrize(
    ("first", "key", "duplicate"),
    [
        ('let a0 = ""', '""', True),
        ('let a0 = ""', '"x"', False),
        ('var a0 = ""', '""', False),
    ],
    ids=["same-text", "other-text", "var"],
)
def test_a_dict_key_is_compared_by_the_text_its_chain_folds_to(
    first: str, key: str, duplicate: bool
) -> None:
    source = _chain(first) + f"let d = {{a{_DEPTH}: 1, {key}: 2}}\n"

    if not duplicate:
        resolve_and_check_entry(source)
        return
    with pytest.raises(AglTypeError) as caught:
        resolve_and_check_entry(source)
    assert span_text(source, caught.value.span) == f"{key}: 2"
