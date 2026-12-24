"""The catalog of built-in declaration attributes.

An AgL declaration may carry an attribute prefix (``@doc("…")``,
``@arg-named``), and the module root or a scope region inner attributes
(``@!doc("…")``). The AST keeps attributes raw; recognition happens later,
against this catalog: it says which attributes exist, which declaration kinds
each one may sit on, what arguments it takes, whether it may repeat, and which
other attributes it excludes. Everything here is data — the diagnostics for an
unknown, misplaced, malformed, duplicate, or conflicting attribute belong to
the pass that consults the catalog. The typed shapes an attribute's meaning
takes — :class:`ProgramOptionSpec`, the command-line presentation the
``@opt-*`` attributes describe, and :class:`ProgramRegistration`, the hosting
``@doc`` and ``@command`` describe — live here too, so a host reads one
without reaching into a pass.

It is a top-level leaf sitting on ``zones``, whose ``ParamZone`` the ``@arg-*``
attributes name, on the pure command catalog, whose command-path rule
``@command`` shares with a package manifest, on the keyword inventory,
whose plain-name predicate ``@name``'s argument rule shares, and on the warning
catalog, whose names ``@allow`` and ``@exempts`` list, and on nothing
else, so any layer may name an attribute without pulling a pass in with it.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

from agnette.agl.keywords import is_plain_name
from agnette.agl.warnings import EXEMPTABLE_WARNINGS, WARNING_CATALOG
from agnette.agl.zones import ParamZone
from agnette.command_catalog import invalid_command_path

__all__ = [
    "ALLOW_ATTRIBUTE",
    "BUILTIN_ATTRIBUTES",
    "CASES_ATTRIBUTE",
    "COMMAND_ATTRIBUTE",
    "CONFIG_ATTRIBUTE",
    "DOC_ATTRIBUTE",
    "EXEMPTS_ATTRIBUTE",
    "EXTERN_NAME_ATTRIBUTE",
    "INHERIT_ATTRIBUTE",
    "JSON_NAME_ATTRIBUTE",
    "NAME_ADDRESSED_OPTION_ATTRIBUTES",
    "NAME_ATTRIBUTE",
    "OPAQUE_ATTRIBUTE",
    "OPTION_ENV_ATTRIBUTE",
    "OPTION_HIDDEN_ATTRIBUTE",
    "OPTION_METAVAR_ATTRIBUTE",
    "OPTION_NAME_ATTRIBUTE",
    "OPTION_SHORT_ATTRIBUTE",
    "PARAM_ATTRIBUTE",
    "PARAM_RETARGETS",
    "SHELL_COMMAND_ATTRIBUTE",
    "SHELL_QUOTED_ATTRIBUTE",
    "TEST_ATTRIBUTE",
    "ZONE_ATTRIBUTES",
    "AttributeArguments",
    "AttributeSpec",
    "AttributeTarget",
    "ProgramOptionSpec",
    "ProgramRegistration",
    "invalid_external_name",
    "invalid_json_name",
    "invalid_program_command_path",
    "is_param_declaration",
]


class AttributeTarget(enum.Enum):
    """The kind of declaration, module root, or scope region an attribute is attached to.

    Values are stable strings for debuggability; no code should branch on
    the string values.
    """

    FUNCTION = "function"
    PROGRAM = "program"
    EXTERN = "extern"
    BUILTIN_FUNCTION = "builtin_function"
    RECORD = "record"
    ENUM = "enum"
    ENUM_MEMBER = "enum_member"
    EXCEPTION = "exception"
    TYPE_ALIAS = "type_alias"
    TRAIT = "trait"
    TRAIT_MEMBER = "trait_member"
    INSTANCE = "instance"
    INSTANCE_MEMBER = "instance_member"
    BINDING = "binding"
    PARAM_BINDING = "param_binding"
    PARAM_PARAMETER = "param_parameter"
    BUILTIN_VAR = "builtin_var"
    PARAMETER = "parameter"
    LAMBDA_PARAMETER = "lambda_parameter"
    INSTANCE_MEMBER_PARAMETER = "instance_member_parameter"
    FIELD = "field"
    PROGRAM_PARAMETER = "program_parameter"
    MODULE = "module"
    SCOPE_REGION = "scope_region"


class AttributeArguments(enum.Enum):
    """The argument shape a built-in attribute accepts.

    Most built-in attributes take literal constants only, in one of three
    shapes: nothing at all, a single text constant, or one or more positional
    text constants (``TEXT_LIST``). The others are resolved and type-checked
    downstream rather than validated as literals here: ``@config`` takes one or
    more ``key = value`` entries, and ``ONE_VALUE`` exactly one positional
    expression.
    """

    NONE = "none"
    ONE_TEXT = "one_text"
    TEXT_LIST = "text_list"
    KEYED_ENTRIES = "keyed_entries"
    ONE_VALUE = "one_value"


@dataclass(frozen=True, slots=True)
class AttributeSpec:
    """What one attribute name admits.

    ``targets`` are the declaration kinds it may sit on, ``arguments`` its
    argument shape, and ``conflicts`` the names it may not appear beside.
    ``pattern`` narrows a text argument (each element of a list) further — the
    spelling a host has to be able to form from it — and ``expected`` phrases
    that shape for the diagnostic an argument failing it raises. Both are absent for an
    attribute whose text is arbitrary prose.

    A ``TEXT_LIST`` attribute may restrict its elements: ``known`` is every
    value the list could ever name (anything else is unknown), ``admitted``
    the subset this attribute takes (a known value outside it is not admitted
    here), and ``element`` the noun diagnostics use for one element. Elements
    are never repeated.
    """

    name: str
    targets: frozenset[AttributeTarget]
    arguments: AttributeArguments
    conflicts: tuple[str, ...] = ()
    pattern: re.Pattern[str] | None = None
    expected: str | None = None
    element: str = "name"
    known: frozenset[str] | None = None
    admitted: frozenset[str] | None = None


#: Every declaration kind, the module root, and scope regions: ``@doc`` and
#: ``@allow`` may sit on all of them. The other attributes name their targets
#: explicitly, so none admits the module root or a region (written ``@!name``).
_EVERY_TARGET: frozenset[AttributeTarget] = frozenset(AttributeTarget)

#: Every ``def`` form, the declarations a call can resolve to.
_DEF_TARGETS: frozenset[AttributeTarget] = frozenset(
    {
        AttributeTarget.FUNCTION,
        AttributeTarget.PROGRAM,
        AttributeTarget.EXTERN,
        AttributeTarget.BUILTIN_FUNCTION,
    }
)

#: Every declaration with a function signature: a ``def`` form or a trait member.
_SIGNATURE_TARGETS: frozenset[AttributeTarget] = _DEF_TARGETS | {AttributeTarget.TRAIT_MEMBER}

#: A parameter or field, plus the declarations whose entry lists they form: a
#: zone attribute sets one entry's zone or the whole list's default.
_ZONED_TARGETS: frozenset[AttributeTarget] = _SIGNATURE_TARGETS | {
    AttributeTarget.PARAMETER,
    AttributeTarget.PROGRAM_PARAMETER,
    AttributeTarget.PARAM_PARAMETER,
    AttributeTarget.FIELD,
    AttributeTarget.RECORD,
    AttributeTarget.EXCEPTION,
    AttributeTarget.ENUM_MEMBER,
}

#: The zone each ``@arg-*`` attribute selects. This is the one place the zone
#: attributes are named: the catalog derives their mutual conflicts from these
#: keys, and recognition reads the zone an attribute stands for from here.
ZONE_ATTRIBUTES: Mapping[str, ParamZone] = MappingProxyType(
    {
        "arg-pos": ParamZone.POSITIONAL_ONLY,
        "arg-std": ParamZone.STANDARD,
        "arg-named": ParamZone.NAMED_ONLY,
    }
)

#: The attribute naming an extern's Python companion function. Named here so
#: the pass computing an extern's effective companion name, and the diagnostics
#: it raises to name the remedy, reach it through this constant.
EXTERN_NAME_ATTRIBUTE = "extern-name"

#: The attribute carrying human-readable prose for a declaration. Named here
#: because the pass that recognizes attributes files its text in a table of
#: its own, and every host surface showing documentation reads that table.
DOC_ATTRIBUTE = "doc"

#: The attribute registering a ``program def`` as a package command: the path
#: it names is the command a reader invokes. A command is a way to refer to a
#: program, so the registration carries no prose of its own — the program's
#: ``@doc`` describes it wherever it runs, its command listing included.
COMMAND_ATTRIBUTE = "command"

#: The attribute stating the module-parameter and engine-setting values a
#: ``program def`` selects in source.
CONFIG_ATTRIBUTE = "config"

#: The attribute marking a ``def`` as a test a host can run, and the one giving
#: the values its single parameter takes, one run each.
TEST_ATTRIBUTE = "test"
CASES_ATTRIBUTE = "cases"

#: The attributes naming static warnings (see :mod:`agnette.agl.warnings`):
#: ``@allow`` hides them inside a declaration, ``@exempts`` declares a
#: function's call results exempt from the exemptable ones.
ALLOW_ATTRIBUTE = "allow"
EXEMPTS_ATTRIBUTE = "exempts"

#: The marker declaring a function's call results complete shell words: exempt
#: from ``unquoted-exec-hole``, and subject to ``shell-quoted-hole``.
SHELL_QUOTED_ATTRIBUTE = "shell-quoted"

#: The marker declaring a ``text`` parameter a shell command: the argument a
#: direct call binds to it is checked for unquoted and quoted holes.
SHELL_COMMAND_ATTRIBUTE = "shell-command"

#: The marker declaring a record host-minted: its values are created by a
#: companion or the host, never by source, and are never data.
OPAQUE_ATTRIBUTE = "opaque"

#: The attributes shaping how a host-facing parameter is presented.
OPTION_NAME_ATTRIBUTE = "opt-name"
OPTION_SHORT_ATTRIBUTE = "opt-short"
OPTION_ENV_ATTRIBUTE = "opt-env"
OPTION_METAVAR_ATTRIBUTE = "opt-metavar"
OPTION_HIDDEN_ATTRIBUTE = "opt-hidden"


def _word_source(extra: str = "") -> str:
    """Return the regex source of a word of ASCII letters, digits, *extra* and interior hyphens."""
    word_chars = f"A-Za-z0-9{extra}"
    return rf"[{word_chars}](?:[{word_chars}]|-(?=[{word_chars}]))*"


#: The attribute giving a host parameter other commands' parameters' configured
#: values as defaults, by dotted address: a registered command path followed by a
#: parameter spelling (``devel.review.agent``).
INHERIT_ATTRIBUTE = "inherit"

#: The shape of an ``@inherit`` address: at least two dot-separated words of
#: ASCII letters, digits, underscores and interior hyphens. A command word of
#: any other spelling (a dot, say) cannot be addressed.
INHERIT_ADDRESS_PATTERN = re.compile(rf"{_word_source('_')}(?:\.{_word_source('_')})+")
_INHERIT_ADDRESS_EXPECTED = (
    "takes dot-separated words of ASCII letters, digits, underscores and interior hyphens "
    "(at least two), not"
)

#: The marker that exposes a static binding or a ``def`` parameter as a host-facing parameter.
PARAM_ATTRIBUTE = "param"


class _NamedAttribute(Protocol):
    """Structural shape shared by every parsed attribute occurrence."""

    @property
    def name(self) -> str: ...


def is_param_declaration(attributes: Iterable[_NamedAttribute]) -> bool:
    return any(attribute.name == PARAM_ATTRIBUTE for attribute in attributes)


#: The option attributes that address a parameter by name: they rename its
#: flag, give it a short spelling, name an environment fallback, or keep that
#: name out of help. A positional-only parameter is never addressed by name,
#: so carrying one of these is an error; ``@opt-metavar`` and ``@doc`` still
#: apply, since they describe the value and its meaning rather than the name
#: it is addressed by.
NAME_ADDRESSED_OPTION_ATTRIBUTES: tuple[str, ...] = (
    OPTION_NAME_ATTRIBUTE,
    OPTION_SHORT_ATTRIBUTE,
    OPTION_ENV_ATTRIBUTE,
    OPTION_HIDDEN_ATTRIBUTE,
)

#: The shape of an ``@opt-name`` argument: a flag word of ASCII letters,
#: digits and hyphens that begins with a letter or digit and follows every
#: hyphen with one, so a host can form both ``--<name>`` and the derived
#: ``--no-<name>`` from it. Anything else — a leading, trailing or doubled
#: hyphen, whitespace, ``=``, other punctuation, the empty text — is rejected.
OPTION_NAME_PATTERN = re.compile(_word_source())
_OPTION_NAME_EXPECTED = (
    "takes a flag word — ASCII letters, digits and hyphens, beginning with a letter or digit — not"
)

#: The shape of an ``@opt-short`` argument: exactly one ASCII letter, which a
#: host spells ``-<short>``.
OPTION_SHORT_PATTERN = re.compile(r"[A-Za-z]")
_OPTION_SHORT_EXPECTED = "takes exactly one ASCII letter, not"

_HOST_PARAMETER_TARGETS: frozenset[AttributeTarget] = frozenset(
    {
        AttributeTarget.PROGRAM_PARAMETER,
        AttributeTarget.PARAM_BINDING,
        AttributeTarget.PARAM_PARAMETER,
    }
)

#: The host-parameter target each ``@param`` site is retargeted to once it
#: carries the marker; the host-parameter targets admit the ``@opt-*`` attributes.
PARAM_RETARGETS: Mapping[AttributeTarget, AttributeTarget] = MappingProxyType(
    {
        AttributeTarget.BINDING: AttributeTarget.PARAM_BINDING,
        AttributeTarget.PARAMETER: AttributeTarget.PARAM_PARAMETER,
        AttributeTarget.PROGRAM_PARAMETER: AttributeTarget.PARAM_PARAMETER,
    }
)

#: The function parameters ``@shell-command`` may mark.
_COMMAND_TARGETS: frozenset[AttributeTarget] = frozenset(
    {
        AttributeTarget.PARAMETER,
        AttributeTarget.PROGRAM_PARAMETER,
        AttributeTarget.PARAM_PARAMETER,
    }
)

#: A field, an inline enum member, or a record declaration: the declarations
#: ``@name``/``@json-name`` may sit on.
_EXTERNAL_NAME_TARGETS: frozenset[AttributeTarget] = frozenset(
    {AttributeTarget.FIELD, AttributeTarget.ENUM_MEMBER, AttributeTarget.RECORD}
)

#: The attributes naming a field, enum member, or record's external spellings.
#: ``@name`` supplies value-syntax spellings, the first being the JSON default;
#: ``@json-name`` overrides the JSON spelling only.
NAME_ATTRIBUTE = "name"
JSON_NAME_ATTRIBUTE = "json-name"

#: The tag reserved for an enum member's JSON discriminator; no declaration
#: may claim it as its own effective JSON name.
_RESERVED_JSON_NAME = "$case"


@dataclass(frozen=True, slots=True)
class ProgramOptionSpec:
    """How one host-facing parameter presents itself to a host.

    ``name`` is the external spelling used for a flag (when present), its
    config key, and completion; it defaults to the declared name. ``name_aliases``
    adds long and config spellings; ``short_aliases`` adds short flags, and
    ``env_aliases`` adds ordered environment fallbacks. ``short``
    is a one-letter alternative spelling, ``env`` an environment variable
    read when no value is supplied,
    ``metavar`` the placeholder standing for the value in usage text,
    ``hidden`` whether the parameter's own name entry is kept out of help and
    completion, and ``doc`` its help prose. Presentation fields are absent
    unless an attribute supplies them. ``cli_positional`` marks an unzoned,
    required program parameter without ``@opt-name`` or ``@opt-short``, whose
    CLI default is positional-only even though its AgL call zone remains
    named-only. Scope recognition sets it from the declaration alone; the
    host-facing parameter info clears it for a type with a negative polarity.
    """

    name: str
    short: str | None = None
    env: str | None = None
    metavar: str | None = None
    hidden: bool = False
    doc: str | None = None
    cli_positional: bool = False
    name_aliases: tuple[str, ...] = ()
    short_aliases: tuple[str, ...] = ()
    env_aliases: tuple[str, ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name, *self.name_aliases)

    @property
    def shorts(self) -> tuple[str, ...]:
        return (() if self.short is None else (self.short,)) + self.short_aliases

    @property
    def envs(self) -> tuple[str, ...]:
        return (() if self.env is None else (self.env,)) + self.env_aliases


@dataclass(frozen=True, slots=True)
class ProgramRegistration:
    """How a ``program def``'s attribute prefix presents it to a package host.

    ``doc`` is the program's own documentation: the prose every surface naming
    the program shows, the listing of its registered command included, since a
    command is a way to refer to a program rather than a thing described on its
    own. ``command`` is the command path it registers as, in the
    space-separated spelling a package manifest uses, absent for a program that
    registers none. ``command_aliases`` holds its alternate paths.
    """

    doc: str | None = None
    command: str | None = None
    command_aliases: tuple[str, ...] = ()


def invalid_program_command_path(path: str) -> str | None:
    """Describe why *path* cannot name a registered command, or ``None``.

    A ``@command`` path extends the same command tree a package manifest
    registers into, so it answers to the same rule; this wrapper is the name
    the passes reach it by, so no pass imports the command catalog itself.
    """

    return invalid_command_path(path)


def invalid_external_name(text: str) -> str | None:
    """Describe why *text* cannot be a '@name' argument, or ``None``.

    A '@name' is an alternative value-syntax spelling, so it has to be a
    plain identifier: not a hard keyword — soft keywords are legal.
    """

    return None if is_plain_name(text) else "must be a plain identifier"


def invalid_json_name(text: str) -> str | None:
    """Describe why *text* cannot be a '@json-name' argument, or ``None``.

    A '@json-name' may be arbitrary non-empty text, except the reserved
    enum-discriminator tag.
    """

    if not text:
        return "must not be empty"
    if text == _RESERVED_JSON_NAME:
        return f"cannot be '{_RESERVED_JSON_NAME}', the reserved enum discriminator tag"
    return None


def _program_spec(name: str) -> AttributeSpec:
    return AttributeSpec(
        name=name,
        targets=frozenset({AttributeTarget.PROGRAM}),
        arguments=AttributeArguments.TEXT_LIST,
    )


def _zone_spec(name: str) -> AttributeSpec:
    return AttributeSpec(
        name=name,
        targets=_ZONED_TARGETS,
        arguments=AttributeArguments.NONE,
        conflicts=tuple(other for other in ZONE_ATTRIBUTES if other != name),
    )


def _option_spec(
    name: str,
    arguments: AttributeArguments,
    *,
    pattern: re.Pattern[str] | None = None,
    expected: str | None = None,
) -> AttributeSpec:
    return AttributeSpec(
        name=name,
        targets=_HOST_PARAMETER_TARGETS,
        arguments=arguments,
        pattern=pattern,
        expected=expected,
    )


_SPECS: tuple[AttributeSpec, ...] = (
    *(_zone_spec(name) for name in ZONE_ATTRIBUTES),
    AttributeSpec(
        name=EXTERN_NAME_ATTRIBUTE,
        targets=frozenset({AttributeTarget.EXTERN}),
        arguments=AttributeArguments.ONE_TEXT,
    ),
    AttributeSpec(
        name=PARAM_ATTRIBUTE,
        targets=frozenset(PARAM_RETARGETS.values()),
        arguments=AttributeArguments.NONE,
    ),
    _option_spec(
        OPTION_SHORT_ATTRIBUTE,
        AttributeArguments.TEXT_LIST,
        pattern=OPTION_SHORT_PATTERN,
        expected=_OPTION_SHORT_EXPECTED,
    ),
    _option_spec(
        OPTION_NAME_ATTRIBUTE,
        AttributeArguments.TEXT_LIST,
        pattern=OPTION_NAME_PATTERN,
        expected=_OPTION_NAME_EXPECTED,
    ),
    _option_spec(OPTION_ENV_ATTRIBUTE, AttributeArguments.TEXT_LIST),
    _option_spec(OPTION_METAVAR_ATTRIBUTE, AttributeArguments.ONE_TEXT),
    _option_spec(OPTION_HIDDEN_ATTRIBUTE, AttributeArguments.NONE),
    AttributeSpec(
        name=INHERIT_ATTRIBUTE,
        targets=_HOST_PARAMETER_TARGETS,
        arguments=AttributeArguments.TEXT_LIST,
        pattern=INHERIT_ADDRESS_PATTERN,
        expected=_INHERIT_ADDRESS_EXPECTED,
        element="address",
    ),
    _program_spec(COMMAND_ATTRIBUTE),
    AttributeSpec(
        name=CONFIG_ATTRIBUTE,
        targets=frozenset({AttributeTarget.PROGRAM}),
        arguments=AttributeArguments.KEYED_ENTRIES,
    ),
    AttributeSpec(
        name=TEST_ATTRIBUTE,
        targets=frozenset({AttributeTarget.FUNCTION}),
        arguments=AttributeArguments.NONE,
    ),
    AttributeSpec(
        name=CASES_ATTRIBUTE,
        targets=frozenset({AttributeTarget.FUNCTION}),
        arguments=AttributeArguments.ONE_VALUE,
    ),
    AttributeSpec(
        name=DOC_ATTRIBUTE,
        targets=_EVERY_TARGET,
        arguments=AttributeArguments.ONE_TEXT,
    ),
    AttributeSpec(
        name=ALLOW_ATTRIBUTE,
        targets=_EVERY_TARGET,
        arguments=AttributeArguments.TEXT_LIST,
        element="warning",
        known=frozenset(WARNING_CATALOG),
        admitted=frozenset(WARNING_CATALOG),
    ),
    AttributeSpec(
        name=EXEMPTS_ATTRIBUTE,
        targets=_SIGNATURE_TARGETS,
        arguments=AttributeArguments.TEXT_LIST,
        element="warning",
        known=frozenset(WARNING_CATALOG),
        admitted=EXEMPTABLE_WARNINGS,
    ),
    AttributeSpec(
        name=SHELL_COMMAND_ATTRIBUTE,
        targets=_COMMAND_TARGETS,
        arguments=AttributeArguments.NONE,
    ),
    AttributeSpec(
        name=SHELL_QUOTED_ATTRIBUTE,
        targets=_SIGNATURE_TARGETS,
        arguments=AttributeArguments.NONE,
    ),
    AttributeSpec(
        name=OPAQUE_ATTRIBUTE,
        targets=frozenset({AttributeTarget.RECORD}),
        arguments=AttributeArguments.NONE,
    ),
    AttributeSpec(
        name=NAME_ATTRIBUTE,
        targets=_EXTERNAL_NAME_TARGETS,
        arguments=AttributeArguments.TEXT_LIST,
    ),
    AttributeSpec(
        name=JSON_NAME_ATTRIBUTE,
        targets=_EXTERNAL_NAME_TARGETS,
        arguments=AttributeArguments.ONE_TEXT,
    ),
)

#: The built-in attributes, keyed by the name written after ``@``.
BUILTIN_ATTRIBUTES: Mapping[str, AttributeSpec] = MappingProxyType(
    {spec.name: spec for spec in _SPECS}
)
