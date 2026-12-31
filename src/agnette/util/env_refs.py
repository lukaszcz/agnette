"""``$NAME`` and ``${NAME}`` environment references in text."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final, cast

__all__ = ["escape_env_refs", "expand_env_refs", "referenced_variables"]

type _Groups = list[tuple[str, str, str, str]]

_NAME: Final[str] = r"[A-Za-z_][A-Za-z0-9_]*"
_REFERENCE: Final[re.Pattern[str]] = re.compile(rf"(\\?)(\$(?:({_NAME})|\{{({_NAME})\}}))")


def expand_env_refs(text: str, variables: Mapping[str, str]) -> str:
    r"""Replace each ``$NAME`` and ``${NAME}`` in *text* with its value in *variables*.

    A reference to an absent variable stays as written, ``\$NAME`` and ``\${NAME}``
    lose their backslash and are not expanded, and any other ``$`` is literal.
    Values are inserted verbatim, never expanded again.
    """

    def value(match: re.Match[str]) -> str:
        escape, reference, bare, braced = match.groups()
        return reference if escape else variables.get(bare or braced, reference)

    return _REFERENCE.sub(value, text)


def escape_env_refs(text: str) -> str:
    """Return the spelling that :func:`expand_env_refs` turns back into *text*."""
    return _REFERENCE.sub(r"\\\g<0>", text)


def referenced_variables(text: str) -> set[str]:
    """Return the variables that :func:`expand_env_refs` may look up for *text* or a part of it."""
    return {bare or braced for _, _, bare, braced in cast(_Groups, _REFERENCE.findall(text))}
