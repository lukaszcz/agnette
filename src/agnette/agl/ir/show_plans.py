"""Show plans: how a value renders where custom ``Show`` instances lie within its type.

A plan mirrors the static type of the rendered value. A node of ``None`` renders the derived
way, so does everything a plan does not mention. Nominal types that may recur are
*definitions* over their own type parameters, whose arguments a :class:`ShowRef` binds.
An exception's fields are not part of any plan: they follow its runtime type.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "ShowArray",
    "ShowCustom",
    "ShowDict",
    "ShowEvidence",
    "ShowFields",
    "ShowGiven",
    "ShowMarker",
    "ShowNode",
    "ShowParam",
    "ShowPlan",
    "ShowRef",
    "ShowVariants",
]


@dataclass(frozen=True, slots=True)
class ShowCustom:
    """Render by ``instances[instance]`` of the plan.

    A contextual instance (*is_function*) is first applied to the evidence *context*
    stands for: ``Show`` values, and for other constraints :class:`ShowEvidence`.
    """

    instance: int
    context: tuple["ShowNode | None", ...] = ()
    is_function: bool = False


@dataclass(frozen=True, slots=True)
class ShowArray:
    """An array whose elements render by *element*."""

    element: "ShowNode | None"


@dataclass(frozen=True, slots=True)
class ShowDict:
    """A dict whose keys render by *key* and values by *value*."""

    key: "ShowNode | None"
    value: "ShowNode | None"


@dataclass(frozen=True, slots=True)
class ShowFields:
    """A record whose named fields render by their nodes."""

    fields: tuple[tuple[str, "ShowNode | None"], ...]


@dataclass(frozen=True, slots=True)
class ShowVariants:
    """An enum whose members, by name, render their fields as given."""

    variants: tuple[tuple[str, ShowFields], ...]


@dataclass(frozen=True, slots=True)
class ShowRef:
    """The plan's definition *definition*, with its parameters bound to *args*."""

    definition: int
    args: tuple["ShowNode | None", ...] = ()


@dataclass(frozen=True, slots=True)
class ShowParam:
    """The argument bound to parameter *slot* of the enclosing definition.

    A negative slot is bound to nothing; no finished plan holds one.
    """

    slot: int


@dataclass(frozen=True, slots=True)
class ShowGiven:
    """Render by the given ``Show`` value *index*: that of the type variable of the same index
    among those of the static type, in :func:`~agnette.agl.semantics.traits.type_var_leaves`
    order.
    """

    index: int


@dataclass(frozen=True, slots=True)
class ShowEvidence:
    """The evidence value *index* of the plan's givens, other than a ``Show``.

    Occurs only in a :class:`ShowCustom` context.
    """

    index: int


@dataclass(frozen=True, slots=True)
class ShowMarker:
    """Render as *text*: the type has no finite plan."""

    text: str


ShowNode = (
    ShowCustom
    | ShowArray
    | ShowDict
    | ShowFields
    | ShowVariants
    | ShowRef
    | ShowParam
    | ShowGiven
    | ShowEvidence
    | ShowMarker
)


@dataclass(frozen=True, slots=True)
class ShowPlan:
    """The plan rooted at *root*; *instances* are declarations :class:`ShowCustom` indexes."""

    root: ShowNode | None
    definitions: tuple[ShowNode | None, ...]
    instances: tuple[int, ...]
