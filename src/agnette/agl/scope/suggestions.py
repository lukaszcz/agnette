"""What to write for a spelling that selects nothing: the advice of an unresolved name's error.

Advice reads every declaration of the program, so it is worked out only for an error that is
final (:meth:`~agnette.agl.diagnostics.AglError.advised`). A spelling is offered only once the
real lookup at the error's site selects something of the wanted kind by it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Protocol

from agnette.agl.diagnostics import (
    OFFERED_SPELLINGS,
    close_name_hint,
    dollar_spacing_hint,
    name_hint,
    spelled_hint,
    string_prefix_hint,
)
from agnette.agl.scope.hiding import unremoved
from agnette.agl.scope.imports import contribution_routes
from agnette.agl.scope.lookup import (
    LookupKind,
    QualifiedTarget,
    lookup_qualified,
    lookup_reached_origins,
)
from agnette.agl.scope.sources import ModuleSources
from agnette.agl.scope.symbols import ScopePath, to_bare_path
from agnette.agl.syntax.nodes import QualifierAnchor, QualifierChain, QualifierSegment
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.syntax.types import render_qualified_name
from agnette.util.text import close_names, one_of, quoted

#: Spellings of other languages, each with what AgL writes instead.
_FOREIGN_VALUES: dict[str, str] = {
    "&&": "Write 'and'.",
    "||": "Write 'or'.",
    "!": "Write 'not'.",
    "<>": "Write '!='.",
    "===": "Write '=='.",
    "True": "Write 'true'.",
    "False": "Write 'false'.",
    "throw": "Write 'raise'.",
    **dict.fromkeys(("str", "string", "String"), "Write 'x as text' to convert a value to text."),
    "println": "Write 'print'.",
    "unit": "Its value is written '()'.",
    "pass": "Write '()' for an expression that does nothing.",
    **dict.fromkeys(("len", "length"), "Write 'x.size()' for the size of a text or collection."),
    "//": "A comment starts with '#'.",
    "--": "A comment starts with '#'.",
    "“": "Write a string in straight quotes, '\"...\"'.",
    "**": "Write 'x.pow(n)', which 'import std/math' provides.",
    "??": "Write 'x.unwrap-or(y)' for the value of an 'Option' or else 'y'.",
    **{f"{op}=": f"Assign with ':=', as in 'x := x {op} 1'." for op in "+-*"},
}
_FOREIGN_TYPES: dict[str, str] = {
    **dict.fromkeys(("str", "string", "String"), "text"),
    **dict.fromkeys(("float", "double", "number"), "decimal"),
    **dict.fromkeys(("integer", "long"), "int"),
    **dict.fromkeys(("list", "List", "vector", "Vec"), "array"),
    **dict.fromkeys(("map", "Map", "HashMap"), "dict"),
    **dict.fromkeys(("void", "None"), "unit"),
    "boolean": "bool",
}

#: A name an infix operator runs through, as ``n-1`` is, and the operator.
_OPERATOR_IN_NAME = re.compile(r"(?<=.)(\+\+|[<>=!]=|[-+*<>])(?=.)")


class Importable(Protocol):
    """The modules the one an error is in could import."""

    def exporting(self, name: str, kind: LookupKind | None) -> tuple[str, ...]:
        """Those exporting *name* at their root as *kind* takes it; ``None`` is a qualifier."""
        ...

    def module(self, route: tuple[str, ...]) -> str | None:
        """The one *route* names, by its whole path or that of a standard-library module."""
        ...


@dataclass(frozen=True, slots=True)
class Suggestions:
    """What is spelled at *site* in the module *sources* reads, which could import *importable*."""

    sources: ModuleSources
    site: ScopePath
    span: SourceSpan
    importable: Importable

    def bare(
        self, name: str, kind: LookupKind, selects: Callable[[str], bool], names: Iterable[str]
    ) -> str:
        """The advice for bare *name* of *kind*.

        *selects* tells whether a bare name selects something of *kind* there; *names* are
        ones that may, besides those the program declares.
        """
        if dollar_spacing_hint(name):
            # The message says to write it apart from the literal.
            return ""
        if prefixed := string_prefix_hint((name,)):
            return prefixed
        foreign = (
            f"Write '{_FOREIGN_TYPES[name]}'."
            if kind is LookupKind.TYPE and name in _FOREIGN_TYPES
            else _FOREIGN_VALUES.get(name)
            if kind is LookupKind.VALUE
            else None
        )
        if foreign is not None:
            return f" {foreign}"
        written = (
            _bracketed(name, self._declared_names())
            if kind is LookupKind.TYPE
            else _spaced_operands(name, selects)
        )
        if written:
            return written
        qualified = tuple(self._qualified(name, kind))
        if qualified:
            return spelled_hint(qualified)
        return (
            self._import_of(name, kind)
            or self.close(name, selects, names)
            or self._close_qualified(name, kind)
        )

    def close(self, name: str, selects: Callable[[str], bool], names: Iterable[str]) -> str:
        """The advice offering the names spelled like bare *name*, as :meth:`bare` finds them."""
        return close_name_hint(name, filter(selects, {*names, *self._declared_names()}))

    def _close_qualified(self, name: str, kind: LookupKind) -> str:
        """The advice offering the closest name to *name* reached only qualified, so spelled."""
        for close in close_names(name, self._declared_names()):
            for spelled in self._qualified(close, kind):
                return close_name_hint(spelled, (spelled,))
        return ""

    def member(self, chain: QualifierChain, *kinds: LookupKind | None) -> str:
        """The advice for *chain*, whose qualifier names something its member is none of.

        The member's own path beneath the qualifier when it lies deeper, else the members
        spelled like it, else them all, but for the module's own: those of *kinds*, ``None``
        being a qualifier.
        """

        def selects(path: ScopePath) -> bool:
            spelled = _beneath(chain, path)
            return any(
                self._qualifies(spelled)
                if kind is None
                else self._target(spelled, kind) is not None
                for kind in kinds
            )

        deeper = {
            path[start:]
            for _module, path in self.sources.declared_paths()
            if path[-1] == chain.member
            for start in range(len(path) - 1)
            if selects(path[start:])
        }
        if deeper:
            spelled = sorted(
                render_qualified_name(found := _beneath(chain, path), found.member)
                for path in deeper
            )
            return spelled_hint(spelled)
        members = sorted(name for name in self._declared_names() if selects((name,)))
        if not chain.segments:
            return close_name_hint(chain.member, members)
        return name_hint(chain.member, members, "known members")

    def qualifier(self, chain: QualifierChain) -> str:
        """The advice for *chain*, which names nothing that qualifies.

        None when its first segment does: the rest is what is wrong.
        """
        name = chain.segments[0].name if chain.segments else chain.member
        route = tuple(name.split("/"))
        if not chain.anchored and self._qualifies(replace(chain, segments=(), member=name)):
            return ""
        if chain.anchor is not QualifierAnchor.CURRENT_MODULE:
            if (route, chain.anchored) in self._imported_routes():
                return ""
            module = self.importable.module(route)
            if module is not None:
                return f" Module '{module}' exists but is not imported here; add 'import {module}'."
        routes = {"/".join(route) for route in self.sources.imported_routes()}
        declared = {
            name for name in self._declared_names() if self._qualifies(self._chain((), name))
        }
        return self._import_of(name, None) or close_name_hint(name, routes | declared)

    def _imported_routes(self) -> set[tuple[ScopePath, bool]]:
        """The routes naming a module imported here, each with whether it is anchored."""
        return {
            route
            for contribution in self.sources.contributions()
            for route in contribution_routes(contribution)
        }

    def _declared_names(self) -> set[str]:
        """The names of the program's declarations and of the scopes holding them."""
        return {name for _module, path in self.sources.declared_paths() for name in path}

    def _target(self, chain: QualifierChain, kind: LookupKind) -> QualifiedTarget | None:
        found = lookup_qualified(self.sources, chain, self.site, kind, span=self.span)
        return found if isinstance(found, QualifiedTarget) else None

    def _qualifies(self, chain: QualifierChain) -> bool:
        """Whether *chain*'s full path names a scope or type here."""
        reached = lookup_reached_origins(self.sources, chain, self.site)
        return bool(unremoved(reached, self.sources))

    def _qualified(self, name: str, kind: LookupKind) -> Iterator[str]:
        """The shortest qualified spelling of each declaration *name* here, shortest first."""
        offered: set[object] = set()
        for qualifier in sorted(self._qualifiers(name), key=_spelling_order):
            target = self._target(self._chain(qualifier, name), kind)
            if target is not None and target.key not in offered:
                offered.add(target.key)
                yield "::".join((*qualifier, name))

    def _qualifiers(self, name: str) -> set[ScopePath]:
        """The qualifiers that may select a declaration *name*."""
        qualifiers = {
            path[:-1]
            for _module, path in self.sources.declared_paths()
            if len(path) > 1 and path[-1] == name
        }
        for contribution in self.sources.contributions():
            for atom in contribution.members:
                path = to_bare_path(atom)
                if path[-1] == name:
                    qualifiers.update(
                        ("/".join(route), *path[:-1])
                        for route, _anchored in contribution_routes(contribution)
                    )
        return qualifiers

    def _chain(self, qualifier: ScopePath, member: str) -> QualifierChain:
        segments = tuple(QualifierSegment(name, None, self.span, 0) for name in qualifier)
        return QualifierChain(None, segments, member, self.span, 0)

    def _import_of(self, name: str, kind: LookupKind | None) -> str:
        """The advice to import *name*, which modules not imported here export."""
        modules = self.importable.exporting(name, kind)[:OFFERED_SPELLINGS]
        if not modules:
            return ""
        example = "" if len(modules) == 1 else "for example "
        return (
            f" It is declared in module {one_of(map(quoted, modules))}; "
            f"add {example}'import {modules[0]}::{{{name}}}'."
        )


def _spelling_order(qualifier: ScopePath) -> tuple[int, int, ScopePath]:
    """Order qualifiers by fewest segments, then fewest characters."""
    return len(qualifier), len("".join(qualifier)), qualifier


def _beneath(chain: QualifierChain, path: ScopePath) -> QualifierChain:
    """*chain* with *path* for its member."""
    segments = tuple(QualifierSegment(name, None, chain.span, 0) for name in path[:-1])
    return replace(chain, segments=(*chain.segments, *segments), member=path[-1])


def _bracketed(name: str, declared: Iterable[str]) -> str:
    """The advice for a type written ``array<int>`` or ``int?``, or the ``T`` of a ``f<T>``."""
    head, opened, _arguments = name.partition("<")
    if head and opened:
        return f" Type arguments are written in brackets, as in '{head}[...]'."
    if len(name) > 1 and name.endswith("?"):
        return f" An optional type is written 'Option[{name[:-1]}]'."
    generic = next((item for item in declared if item.endswith(f"<{name}>")), None)
    if generic is not None:
        head = generic.removesuffix(f"<{name}>")
        return f" Type parameters are written in brackets, as in '{head}[{name}]'."
    return ""


def _spaced_operands(name: str, selects: Callable[[str], bool]) -> str:
    """The advice for an operation written without spaces, which reads as one name."""
    for operator in _OPERATOR_IN_NAME.finditer(name):
        left, right = name[: operator.start()], name[operator.end() :]
        if selects(left) and (right.isdecimal() or selects(right)):
            return (
                f" Write '{left} {operator[0]} {right}' with spaces: without them it is one name."
            )
    return ""
