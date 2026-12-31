"""Recognition of the attributes a module's declarations carry.

The parser keeps every attribute exactly as written. This step is where an
attribute acquires meaning: one walk over a module's declarations checks each
one against :mod:`agnette.agl.attributes` — the name exists, the declaration is an
admitted target, the arguments match the declared schema, the attribute is not
repeated or contradicted — and turns the surviving attributes into typed
side-table entries.

The facts built are those of :class:`~agnette.agl.scope.symbols.AttributeFacts`: a
parameter's zone, from the ``@arg-*`` attribute an entry or its owning declaration
carries; an ``extern def``'s Python companion name, from ``@extern-name`` — the walk
sees every extern of a module, so it is also where their companion names are held apart;
host-facing parameters' presentation, from ``@param`` and the ``@opt-*`` attributes, and
the addresses they inherit from, from ``@inherit``; a declaration's documentation text,
from ``@doc``; a field, inline enum member, or record declaration's external spellings,
from ``@name``/``@json-name``; the records only a companion or host may construct, from
``@opaque``; a ``program def``'s ``@config`` entries, filed raw for resolution and type
checking to give meaning to; the test functions, from ``@test``, with the case expression
``@cases`` gives them, filed raw likewise; the static warnings each declaration allows
within itself, from ``@allow``; and the warnings each function's call results are exempt
from, from ``@exempts`` — both validated against the warning catalog — and the functions
returning shell words, from ``@shell-quoted``; and the module's and each scope region's
documentation and allowed warnings, from their inner attributes (``@!doc``, ``@!allow``),
validated like any prefix. ``@command`` is validated but yields no fact:
package command discovery reads it through :func:`recognize_program_registration`. The
walk is the seam a further attribute meaning joins through — a new fact reads the
attributes the walk already hands it and fills a table of its own, so it costs one more
builder, never one more traversal.
"""

from __future__ import annotations

import keyword
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace

from agnette.agl.attributes import (
    ALLOW_ATTRIBUTE,
    BUILTIN_ATTRIBUTES,
    CASES_ATTRIBUTE,
    COMMAND_ATTRIBUTE,
    CONFIG_ATTRIBUTE,
    DOC_ATTRIBUTE,
    EXEMPTS_ATTRIBUTE,
    EXTERN_NAME_ATTRIBUTE,
    INHERIT_ATTRIBUTE,
    JSON_NAME_ATTRIBUTE,
    NAME_ADDRESSED_OPTION_ATTRIBUTES,
    NAME_ATTRIBUTE,
    OPAQUE_ATTRIBUTE,
    OPTION_ENV_ATTRIBUTE,
    OPTION_HIDDEN_ATTRIBUTE,
    OPTION_METAVAR_ATTRIBUTE,
    OPTION_NAME_ATTRIBUTE,
    OPTION_SHORT_ATTRIBUTE,
    PARAM_ATTRIBUTE,
    PARAM_RETARGETS,
    SHELL_COMMAND_ATTRIBUTE,
    SHELL_QUOTED_ATTRIBUTE,
    TEST_ATTRIBUTE,
    ZONE_ATTRIBUTES,
    AttributeArguments,
    AttributeSpec,
    AttributeTarget,
    ProgramOptionSpec,
    ProgramRegistration,
    invalid_external_name,
    invalid_json_name,
    invalid_program_command_path,
)
from agnette.agl.diagnostics import name_hint
from agnette.agl.modules.ids import spell_scope_path
from agnette.agl.operator_names import is_operator_name
from agnette.agl.scope.symbols import AglScopeError, AllowRegion, AttributeFacts
from agnette.agl.semantics.external_names import ExternalName
from agnette.agl.syntax.module_constants import FoldFailure, ModuleConstants
from agnette.agl.syntax.nodes import (
    Attribute,
    AttributeKeyedArg,
    BuiltinVarDecl,
    EnumDef,
    ExceptionDef,
    Expr,
    FuncDef,
    InstanceDef,
    InstanceValueDef,
    Item,
    Lambda,
    LetDecl,
    Param,
    Program,
    RecordDef,
    ScopeRegion,
    TraitDef,
    TypeAlias,
    VarDecl,
    VariantDef,
    VarRef,
    static_binding_name,
    static_binding_node_id,
    static_instance_items,
    static_items,
    static_trait_items,
)
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.syntax.visitor import walk
from agnette.agl.zones import ParamZone
from agnette.util.text import one_of, quoted

__all__ = [
    "module_allow_regions",
    "module_allowed_names",
    "recognize_attributes",
    "recognize_program_registration",
    "resolvable_case_expression",
]


@dataclass(frozen=True, slots=True)
class _Recognized:
    """One declaration's validated attribute prefix, ready for a fact builder.

    ``nodes`` locates every attribute the declaration carries by name — for a
    builder reporting one that may not sit where it does — ``texts`` the
    already-validated argument of every attribute whose schema takes one, and
    ``lists`` the arguments, in written order, of every attribute taking a list.
    """

    nodes: dict[str, Attribute]
    texts: dict[str, str]
    lists: dict[str, tuple[str, ...]]

    def text_of(self, name: str) -> str | None:
        return self.texts.get(name)


#: The order entries run in: positional-only, then standard, then named-only.
_ZONE_SEQUENCE: tuple[ParamZone, ...] = (
    ParamZone.POSITIONAL_ONLY,
    ParamZone.STANDARD,
    ParamZone.NAMED_ONLY,
)

#: Declarations carrying both their own attributes and an attributed field list.
_FIELD_OWNERS: Mapping[type[object], AttributeTarget] = {
    RecordDef: AttributeTarget.RECORD,
    ExceptionDef: AttributeTarget.EXCEPTION,
    VariantDef: AttributeTarget.ENUM_MEMBER,
}

#: Declarations whose attributes attach to the declaration and nothing else.
_PLAIN_TARGETS: Mapping[type[object], AttributeTarget] = {
    EnumDef: AttributeTarget.ENUM,
    TypeAlias: AttributeTarget.TYPE_ALIAS,
    TraitDef: AttributeTarget.TRAIT,
}

#: How each zone is named in a diagnostic.
_ZONE_LABEL: Mapping[ParamZone, str] = {
    ParamZone.POSITIONAL_ONLY: "positional-only",
    ParamZone.STANDARD: "standard",
    ParamZone.NAMED_ONLY: "named-only",
}

#: Why a builtin or operator-named ``def``'s parameters cannot be ``@param``.
_BUILTIN_PARAM_REJECTION = "cannot be attached to a parameter of a builtin def"
_OPERATOR_PARAM_REJECTION = "cannot be attached to a parameter of an operator-named def"
_TRAIT_MEMBER_PARAM_REJECTION = "cannot be attached to a parameter of a trait member"
_TEST_PARAM_REJECTION = "cannot be attached to a parameter of a test"


def _article(label: str) -> str:
    """*label* preceded by its indefinite article."""
    return f"{'an' if label[0] in 'aeiou' else 'a'} {label}"


#: How each target kind is named in a diagnostic.
_TARGET_LABEL: Mapping[AttributeTarget, str] = {
    AttributeTarget.FUNCTION: "function declaration",
    AttributeTarget.PROGRAM: "program declaration",
    AttributeTarget.EXTERN: "extern declaration",
    AttributeTarget.BUILTIN_FUNCTION: "builtin function declaration",
    AttributeTarget.RECORD: "record declaration",
    AttributeTarget.ENUM: "enum declaration",
    AttributeTarget.ENUM_MEMBER: "enum member",
    AttributeTarget.EXCEPTION: "exception declaration",
    AttributeTarget.TYPE_ALIAS: "type alias",
    AttributeTarget.TRAIT: "trait declaration",
    AttributeTarget.TRAIT_MEMBER: "trait member",
    AttributeTarget.INSTANCE: "instance declaration",
    AttributeTarget.INSTANCE_MEMBER: "instance member",
    AttributeTarget.BINDING: "binding",
    AttributeTarget.PARAM_BINDING: "'@param' binding",
    AttributeTarget.PARAM_PARAMETER: "'@param' parameter",
    AttributeTarget.BUILTIN_VAR: "builtin var",
    AttributeTarget.PARAMETER: "parameter",
    AttributeTarget.LAMBDA_PARAMETER: "lambda parameter",
    AttributeTarget.INSTANCE_MEMBER_PARAMETER: "instance member parameter",
    AttributeTarget.FIELD: "field",
    AttributeTarget.PROGRAM_PARAMETER: "program parameter",
    AttributeTarget.MODULE: "module",
    AttributeTarget.SCOPE_REGION: "scope region",
}


def _unknown_attribute(attribute: Attribute, target: AttributeTarget) -> str:
    """Why *attribute*, on *target*, is none, and those that can sit there."""
    targets = {target, PARAM_RETARGETS.get(target, target)}
    here = [
        f"{attribute.sigil}{name}"
        for name, spec in BUILTIN_ATTRIBUTES.items()
        if spec.targets & targets
    ]
    label = f"{_article(_TARGET_LABEL[target])} takes"
    return f"Unknown attribute '{attribute.spelling}'.{name_hint(attribute.spelling, here, label)}"


def _target_mismatch(attribute: Attribute, spec: AttributeSpec, target: AttributeTarget) -> str:
    """Why *attribute* cannot sit on *target*, and where it can.

    A site ``@param`` would retarget to an admitted target lacks only that marker.
    """
    rejection = (
        f"Attribute '{attribute.spelling}' cannot be attached to {_article(_TARGET_LABEL[target])}"
    )
    if PARAM_RETARGETS.get(target) in spec.targets:
        return f"{rejection} without '@{PARAM_ATTRIBUTE}'."
    admitted = (_article(_TARGET_LABEL[item]) for item in AttributeTarget if item in spec.targets)
    return f"{rejection}; it applies to {one_of(admitted)}."


def _function_target(node: FuncDef) -> AttributeTarget:
    if node.is_program:
        return AttributeTarget.PROGRAM
    if node.is_extern:
        return AttributeTarget.EXTERN
    if node.is_builtin:
        return AttributeTarget.BUILTIN_FUNCTION
    return AttributeTarget.FUNCTION


def recognize_program_registration(
    node: FuncDef, constants: ModuleConstants
) -> ProgramRegistration:
    """Return what a ``program def``'s attribute prefix says about hosting it.

    Validates *node*'s attribute prefix against the catalog exactly as the
    scope walk does — this is the one place both share, so a parse-only
    caller (package command discovery) and the full scope pass raise the
    same diagnostics for the same source. *constants* folds the module's own
    constants into any attribute argument that interpolates or names one, and
    is likewise the one the scope walk uses. The caller is responsible for
    passing a ``program def``; this function trusts that and does not check it.
    """
    recognized = _validate_attribute_prefix(
        node.attributes,
        AttributeTarget.PROGRAM,
        constants,
        constants.static_scope_path_of(node.node_id) or (),
    )
    paths = _program_command_paths(recognized)
    return ProgramRegistration(
        doc=recognized.text_of(DOC_ATTRIBUTE),
        command=paths[0] if paths else None,
        command_aliases=paths[1:],
    )


def resolvable_case_expression(node: FuncDef) -> Expr | None:
    """Return the ``@cases`` expression of *node* for scope to resolve, if it has one.

    ``None`` unless *node* is a ``def`` form ``@cases`` admits, carries
    ``@test``, and carries ``@cases`` once with exactly one positional argument.
    Whether *node* is a method, which also rules a test out, is the caller's to
    say. A ``@cases`` this rejects is left for recognition to report, ahead of
    anything wrong with the names in it.
    """
    if _function_target(node) not in BUILTIN_ATTRIBUTES[CASES_ATTRIBUTE].targets:
        return None
    if all(attribute.name != TEST_ATTRIBUTE for attribute in node.attributes):
        return None
    match [attribute for attribute in node.attributes if attribute.name == CASES_ATTRIBUTE]:
        case [Attribute(args=(expression,), keyed_args=())]:
            return expression
        case _:
            return None


def recognize_attributes(
    program: Program, *, declares_receiver: Callable[[FuncDef], bool], source_text: str
) -> AttributeFacts:
    """Validate *program*'s declaration attributes and build their facts.

    *declares_receiver* reports scope's method classification for a ``def``:
    a classified method's first parameter is its ``self`` receiver, which is
    positional-only and admits no zone attribute of its own. *source_text* is
    the text *program* was parsed from, which places each ``@allow`` region.
    """
    recognizer = _recognizer(program, declares_receiver, source_text)
    walk(program, recognizer.visit)
    return AttributeFacts(
        module_doc=recognizer.module_doc,
        region_docs=recognizer.region_docs,
        param_zones=recognizer.param_zones,
        extern_names=recognizer.extern_names,
        program_options=recognizer.program_options,
        params=recognizer.params,
        inherits=recognizer.inherits,
        inherit_spans=recognizer.inherit_spans,
        docs=recognizer.docs,
        external_names=recognizer.external_names,
        program_configs=recognizer.program_configs,
        tests=recognizer.tests,
        warning_allows=recognizer.warning_allows,
        warning_exemptions=recognizer.warning_exemptions,
        shell_quoted=recognizer.shell_quoted,
        shell_commands=recognizer.shell_commands,
        opaque=recognizer.opaque,
    )


def _recognizer(
    program: Program, declares_receiver: Callable[[FuncDef], bool] | None, source_text: str
) -> "_Recognizer":
    """A recognizer for *program*; without *declares_receiver* it leaves parameter zones open."""
    static_binding_ids = frozenset(
        item.node_id
        for item in static_items(program.body.items)
        if isinstance(item, (LetDecl, VarDecl))
    )
    member_targets = {
        member.node_id: AttributeTarget.TRAIT_MEMBER
        for trait in static_trait_items(program.body.items)
        for member in trait.members
    } | {
        member.node_id: AttributeTarget.INSTANCE_MEMBER
        for instance in static_instance_items(program.body.items)
        if isinstance(instance, InstanceDef)
        for member in instance.members
    }
    return _Recognizer(
        declares_receiver,
        static_binding_ids,
        member_targets,
        ModuleConstants(program),
        source_text,
        dict(region_paths(program.body.items, ())),
    )


def module_allow_regions(
    program: Program, *, source_text: str, items: tuple[Item, ...] | None = None
) -> list[AllowRegion]:
    """The ``@allow`` and ``@!allow`` regions of *program*, parsed from *source_text*.

    Read off the parse alone, for a host that cannot resolve the module: the same
    regions scope files, as receiver classification changes none of them. Only the
    module's inner attributes and *items* (default: all of *program*'s) are recognized,
    for a host that already resolved the rest; *program* still supplies the module's
    constants. Parameter zones, which need that classification, are not validated. Raises
    ``AglScopeError`` when an attribute is invalid, as resolving the module would.
    """
    recognizer = _recognizer(program, None, source_text)
    recognizer.visit(program)
    for item in program.body.items if items is None else items:
        walk(item, recognizer.visit)
    return recognizer.warning_allows


def module_allowed_names(program: Program) -> frozenset[str]:
    """The warning names *program*'s module-level ``@!allow`` lists, validated.

    Empty when the module has none or its inner attributes are invalid (their
    validation error is reported where the module is resolved).
    """
    try:
        recognized = _validate_attribute_prefix(
            program.attributes, AttributeTarget.MODULE, ModuleConstants(program), ()
        )
    except AglScopeError:
        return frozenset()
    return frozenset(recognized.lists.get(ALLOW_ATTRIBUTE, ()))


class _Recognizer:
    """One module's attribute walk, accumulating facts as it goes."""

    def __init__(
        self,
        declares_receiver: Callable[[FuncDef], bool] | None,
        static_binding_ids: frozenset[int],
        member_targets: Mapping[int, AttributeTarget],
        constants: ModuleConstants,
        source_text: str,
        region_paths: Mapping[int, tuple[str, ...]],
    ) -> None:
        self._declares_receiver = declares_receiver
        self._static_binding_ids = static_binding_ids
        self._member_targets = member_targets
        self._constants = constants
        self._source_text = source_text
        self._region_paths = region_paths
        self._scope_path: tuple[str, ...] = ()
        self.param_zones: dict[int, ParamZone] = {}
        self.extern_names: dict[int, str] = {}
        self.program_options: dict[int, ProgramOptionSpec] = {}
        self.params: dict[int, ProgramOptionSpec] = {}
        self.inherits: dict[int, tuple[str, ...]] = {}
        self.inherit_spans: dict[int, tuple[SourceSpan, ...]] = {}
        self.docs: dict[int, str] = {}
        self.external_names: dict[int, ExternalName] = {}
        self.program_configs: dict[int, tuple[AttributeKeyedArg, ...]] = {}
        self.tests: dict[int, Expr | None] = {}
        self.warning_allows: list[AllowRegion] = []
        self.warning_exemptions: dict[int, frozenset[str]] = {}
        self.shell_quoted: set[int] = set()
        self.shell_commands: dict[int, SourceSpan] = {}
        self.opaque: set[int] = set()
        self.module_doc: str | None = None
        self.region_docs: dict[tuple[str, ...], str] = {}
        self._companion_owners: dict[str, str] = {}
        self._module_param_names: dict[tuple[str, ...], dict[str, str]] = {}

    def visit(self, node: object) -> None:
        """Recognize the attributes of *node*, if it is a defining declaration.

        A static item sets the scope path its own attributes — and those of
        its parameters or fields — resolve a constant reference from; a
        declaration nested in a body keeps the enclosing item's path.
        """
        if isinstance(node, (Program, ScopeRegion)):
            self._inner(node)
        if isinstance(node, Item):
            declared_scope = self._constants.static_scope_path_of(node.node_id)
            if declared_scope is not None:
                self._scope_path = declared_scope
        if isinstance(node, FuncDef):
            member_target = self._member_targets.get(node.node_id)
            recognized = self._check(
                node.attributes,
                member_target or _function_target(node),
                node.node_id,
                node.span,
            )
            if node.is_extern:
                self._extern_name(node, recognized)
            if node.is_program:
                self._command_registration(recognized)
                self._program_config(node, recognized)
            self._test(node, recognized)
            self._entries(
                node.params,
                _zone_attribute(recognized),
                target=(
                    AttributeTarget.PROGRAM_PARAMETER
                    if node.is_program
                    else AttributeTarget.INSTANCE_MEMBER_PARAMETER
                    if member_target is AttributeTarget.INSTANCE_MEMBER
                    else AttributeTarget.PARAMETER
                ),
                form_default=(ParamZone.NAMED_ONLY if node.is_program else ParamZone.STANDARD),
                has_receiver=(
                    False if self._declares_receiver is None else self._declares_receiver(node)
                ),
                ordered=self._declares_receiver is not None,
                owner_name=node.name,
                param_rejection=(
                    _TRAIT_MEMBER_PARAM_REJECTION
                    if member_target is AttributeTarget.TRAIT_MEMBER
                    else _TEST_PARAM_REJECTION
                    if node.node_id in self.tests
                    else _def_param_rejection(node)
                ),
            )
        elif isinstance(node, Lambda):
            for param in node.params:
                self._check(
                    param.attributes, AttributeTarget.LAMBDA_PARAMETER, param.node_id, param.span
                )
        elif isinstance(node, (RecordDef, ExceptionDef, VariantDef)):
            recognized = self._check(
                node.attributes, _FIELD_OWNERS[type(node)], node.node_id, node.span
            )
            self._entries(node.fields, _zone_attribute(recognized), target=AttributeTarget.FIELD)
        elif isinstance(node, (LetDecl, VarDecl)):
            self._binding(node)
        elif isinstance(node, BuiltinVarDecl):
            self._check(node.attributes, AttributeTarget.BUILTIN_VAR, node.node_id, node.span)
        elif isinstance(node, (EnumDef, TypeAlias, TraitDef)):
            self._check(node.attributes, _PLAIN_TARGETS[type(node)], node.node_id, node.span)
        elif isinstance(node, (InstanceDef, InstanceValueDef)):
            self._check(node.attributes, AttributeTarget.INSTANCE, node.node_id, node.span)

    # ------------------------------------------------------------------
    # Catalog validation
    # ------------------------------------------------------------------

    def _check(
        self,
        attributes: tuple[Attribute, ...],
        target: AttributeTarget,
        node_id: int,
        span: SourceSpan,
        *,
        param_rejection: str | None = None,
    ) -> _Recognized:
        """Validate the whole attribute prefix of the declaration *node_id* spanning *span*.

        Delegates to :func:`_validate_attribute_prefix`, then files the facts
        that need no builder of their own: ``@doc`` text, the ``@name`` and
        ``@json-name`` spellings, the ``@opaque`` marker, and the
        ``@allow``/``@exempts`` warning names. *span* covers the declaration, its
        attribute prefix included. A ``@param`` on a binding or ``def`` parameter
        retargets the declaration to its host-parameter target, unless
        *param_rejection* says why this site cannot be one.
        """
        param = next((item for item in attributes if item.name == PARAM_ATTRIBUTE), None)
        if param is not None and target in PARAM_RETARGETS:
            if param_rejection is not None:
                raise AglScopeError(f"Attribute '@param' {param_rejection}.", span=param.span)
            target = PARAM_RETARGETS[target]
        recognized = _validate_attribute_prefix(
            attributes, target, self._constants, self._scope_path
        )
        documentation = recognized.text_of(DOC_ATTRIBUTE)
        if documentation is not None:
            self.docs[node_id] = documentation
        self._external_name(node_id, recognized)
        if OPAQUE_ATTRIBUTE in recognized.nodes:
            self.opaque.add(node_id)
        self._warning_names(node_id, span, recognized)
        inherited = recognized.lists.get(INHERIT_ATTRIBUTE)
        if inherited is not None:
            self.inherits[node_id] = inherited
            self.inherit_spans[node_id] = tuple(
                arg.span for arg in recognized.nodes[INHERIT_ATTRIBUTE].args
            )
        return recognized

    def _inner(self, node: Program | ScopeRegion) -> None:
        """Recognize the inner attributes of the module root or a scope region.

        Their arguments resolve from the module root or the region's scope; the
        ``@!doc`` text is filed as the module's or the region's, and ``@!allow``
        hides its warnings across the whole module or region. Regions sharing a
        full scope path share one ``@!doc``, which they may spell only once.
        """
        path: tuple[str, ...] = ()
        if isinstance(node, Program):
            target = AttributeTarget.MODULE
            span = _whole_source(node.span, self._source_text)
        else:
            target = AttributeTarget.SCOPE_REGION
            path = self._region_paths[node.node_id]
            span = _from_blank_line_start(node.span, self._source_text)
        recognized = _validate_attribute_prefix(node.attributes, target, self._constants, path)
        documentation = recognized.text_of(DOC_ATTRIBUTE)
        if documentation is not None:
            if target is AttributeTarget.MODULE:
                self.module_doc = documentation
            else:
                self._file_region_doc(path, documentation, recognized.nodes[DOC_ATTRIBUTE])
        self._warning_names(node.node_id, span, recognized)

    def _file_region_doc(
        self, path: tuple[str, ...], documentation: str, attribute: Attribute
    ) -> None:
        """File a scope path's ``@!doc`` text, rejecting a second one for the path."""
        if path in self.region_docs:
            raise AglScopeError(
                f"Attribute '{attribute.spelling}' cannot be repeated for scope "
                f"'{spell_scope_path(path)}': regions spelling one path share one doc.",
                span=attribute.span,
            )
        self.region_docs[path] = documentation

    # ------------------------------------------------------------------
    # Fact builder: static host parameters
    # ------------------------------------------------------------------

    def _binding(self, node: LetDecl | VarDecl) -> None:
        """Recognize one static or nested binding's attributes."""
        is_static = node.node_id in self._static_binding_ids
        recognized = self._check(
            node.attributes,
            AttributeTarget.BINDING,
            node.node_id,
            node.span,
            param_rejection=(
                None
                if is_static
                else "can only be attached to a static binding at module root or in a scope region"
            ),
        )
        marker = recognized.nodes.get(PARAM_ATTRIBUTE)
        if marker is None:
            return
        name = static_binding_name(node)
        if name == "_":
            raise AglScopeError(
                "Attribute '@param' requires a named binding, not '_'.",
                span=marker.span,
            )
        binding_node_id = static_binding_node_id(node)
        spec = _option_spec(name, recognized)
        claimed = self._module_param_names.setdefault(self._scope_path, {})
        _claim_param_name(claimed, name, spec, marker.span)
        self.params[binding_node_id] = spec

    # ------------------------------------------------------------------
    # Fact builder: field/member/record external spellings
    # ------------------------------------------------------------------

    def _external_name(self, node_id: int, recognized: _Recognized) -> None:
        """Record a field/enum-member/record's ``@name``/``@json-name`` spellings.

        Only these three target kinds admit either attribute (enforced by the
        catalog before *recognized* exists), so this runs unconditionally for
        every declaration :meth:`_check` sees and simply finds nothing to
        file for the rest.
        """
        names = recognized.lists.get(NAME_ATTRIBUTE, ())
        json_name = recognized.texts.get(JSON_NAME_ATTRIBUTE)
        for attribute, values, invalid_text in (
            (NAME_ATTRIBUTE, names, invalid_external_name),
            (JSON_NAME_ATTRIBUTE, (json_name,) if json_name is not None else (), invalid_json_name),
        ):
            for text in values:
                invalid = invalid_text(text)
                if invalid is not None:
                    raise AglScopeError(
                        f"Attribute '@{attribute}' argument {quoted(text)} {invalid}.",
                        span=recognized.nodes[attribute].span,
                    )
        if names or json_name is not None:
            self.external_names[node_id] = ExternalName(
                name=names[0] if names else None, json_name=json_name, extra_names=names[1:]
            )

    # ------------------------------------------------------------------
    # Fact builder: static warning names
    # ------------------------------------------------------------------

    def _warning_names(self, node_id: int, span: SourceSpan, recognized: _Recognized) -> None:
        """Record the warning facts ``@allow``, ``@exempts``, ``@shell-quoted`` and
        ``@shell-command`` state.

        The names were validated against the catalog with the rest of the
        prefix. ``@allow`` files a region (the declaration's *span*, reaching back
        to its line's start when only whitespace precedes it there, and the
        names) in walk order; ``@exempts`` files the names by the ``def`` it
        sits on, ``@shell-quoted`` that ``def``, and ``@shell-command`` the
        parameter, by the attribute's span. A declaration without these
        attributes files nothing.
        """
        allowed = recognized.lists.get(ALLOW_ATTRIBUTE)
        if allowed is not None:
            region_span = _from_blank_line_start(span, self._source_text)
            self.warning_allows.append(AllowRegion(region_span, frozenset(allowed)))
        exempted = recognized.lists.get(EXEMPTS_ATTRIBUTE)
        if exempted is not None:
            self.warning_exemptions[node_id] = frozenset(exempted)
        if SHELL_QUOTED_ATTRIBUTE in recognized.nodes:
            self.shell_quoted.add(node_id)
        if (command := recognized.nodes.get(SHELL_COMMAND_ATTRIBUTE)) is not None:
            self.shell_commands[node_id] = command.span

    # ------------------------------------------------------------------
    # Fact builder: extern companion names
    # ------------------------------------------------------------------

    def _extern_name(self, node: FuncDef, recognized: _Recognized) -> None:
        """Record the Python companion name one ``extern def`` resolves to.

        *recognized* is the declaration's validated attribute prefix; its
        ``@extern-name`` argument names the companion when it carries one, and
        without it the declared member name is the companion name verbatim.
        The companion module has to define a Python function spelled exactly
        this way, so the effective name must be a valid identifier that is not
        a hard Python keyword — soft keywords (``match``, ``type``, …) are
        legal Python ``def`` names and pass — and a module's externs, wherever
        they are declared, must each claim a different one of its companion's
        functions.
        """
        supplied = recognized.nodes.get(EXTERN_NAME_ATTRIBUTE)
        name = node.name if supplied is None else recognized.texts[EXTERN_NAME_ATTRIBUTE]
        span = node.span if supplied is None else supplied.span
        if not name.isidentifier() or keyword.iskeyword(name):
            remedy = (
                ""
                if supplied is not None
                else f" Supply one with '@{EXTERN_NAME_ATTRIBUTE}(\"python_name\")'."
            )
            raise AglScopeError(
                f"Extern companion name '{name}' must be a valid Python identifier and not a "
                "Python keyword, because the companion module must define a Python function "
                f"with exactly this name.{remedy}",
                span=span,
            )
        declared = spell_scope_path((*self._scope_path, node.name))
        owner = self._companion_owners.get(name)
        if owner is not None:
            raise AglScopeError(
                f"Extern declarations '{owner}' and '{declared}' both map to companion "
                f"function '{name}'; a module's externs need distinct companion names, "
                f"supplied with '@{EXTERN_NAME_ATTRIBUTE}'.",
                span=span,
            )
        self._companion_owners[name] = declared
        self.extern_names[node.node_id] = name

    # ------------------------------------------------------------------
    # Validation: package command paths
    # ------------------------------------------------------------------

    def _command_registration(self, recognized: _Recognized) -> None:
        """Validate the ``@command`` path, if any."""
        _program_command_paths(recognized)

    # ------------------------------------------------------------------
    # Fact builder: program config entries
    # ------------------------------------------------------------------

    def _program_config(self, node: FuncDef, recognized: _Recognized) -> None:
        """Record one ``program def``'s ``@config`` entries, if it carries one."""
        attribute = recognized.nodes.get(CONFIG_ATTRIBUTE)
        if attribute is not None:
            self.program_configs[node.node_id] = attribute.keyed_args

    # ------------------------------------------------------------------
    # Fact builder: tests
    # ------------------------------------------------------------------

    def _test(self, node: FuncDef, recognized: _Recognized) -> None:
        """Record a ``@test`` function and the case expression ``@cases`` gives it.

        The catalog admits both attributes on plain functions, a method among
        them, so a method is rejected here.
        """
        marker = recognized.nodes.get(TEST_ATTRIBUTE)
        cases = recognized.nodes.get(CASES_ATTRIBUTE)
        if marker is None:
            if cases is not None:
                raise AglScopeError(
                    f"Attribute '{cases.spelling}' requires '@{TEST_ATTRIBUTE}'.", span=cases.span
                )
            return
        if self._declares_receiver is not None and self._declares_receiver(node):
            raise AglScopeError(
                f"Attribute '{marker.spelling}' cannot be attached to a method; "
                "a test is a function without a 'self' parameter.",
                span=marker.span,
            )
        self.tests[node.node_id] = None if cases is None else cases.args[0]

    # ------------------------------------------------------------------
    # Fact builder: parameter zones
    # ------------------------------------------------------------------

    def _entries(
        self,
        entries: tuple[Param, ...],
        owner_zone: ParamZone | None,
        *,
        target: AttributeTarget,
        form_default: ParamZone = ParamZone.STANDARD,
        has_receiver: bool = False,
        ordered: bool = True,
        owner_name: str | None = None,
        param_rejection: str | None = None,
    ) -> None:
        """Validate and zone every entry of one parameter or field list.

        An entry's own ``@arg-*`` attribute wins; otherwise the owning
        declaration's sets the list default; otherwise *form_default* applies.
        A classified method's receiver is positional-only regardless. Entries
        then have to run positional-only, standard, named-only, unless not *ordered*:
        without receiver classification the first entry's zone is unknown.
        A ``@param`` entry needs a default; *param_rejection* or a receiver
        position can rule the site out. ``@param`` entries need distinct external names.
        """
        claimed: dict[str, str] = {}
        list_default = form_default if owner_zone is None else owner_zone
        highest = _ZONE_SEQUENCE[0]
        for index, entry in enumerate(entries):
            is_receiver = has_receiver and index == 0
            recognized = self._check(
                entry.attributes,
                target,
                entry.node_id,
                entry.span,
                param_rejection=(
                    f"cannot be attached to receiver {quoted(entry.name)}, which a host cannot set"
                    if is_receiver
                    else param_rejection
                ),
            )
            declared = _zone_attribute(recognized)
            if is_receiver:
                if declared is not None:
                    raise AglScopeError(
                        f"Receiver '{entry.name}' of '{owner_name}' is positional-only and "
                        "takes no '@arg-...' attribute.",
                        span=entry.span,
                    )
                zone = ParamZone.POSITIONAL_ONLY
            else:
                zone = list_default if declared is None else declared
            if ordered and _ZONE_SEQUENCE.index(zone) < _ZONE_SEQUENCE.index(highest):
                raise AglScopeError(
                    f"{quoted(entry.name)} is {_ZONE_LABEL[zone]} but follows a "
                    f"{_ZONE_LABEL[highest]} entry; entries are ordered "
                    "positional-only, then standard, then named-only.",
                    span=entry.span,
                )
            highest = zone
            self.param_zones[entry.node_id] = zone
            if target is AttributeTarget.PROGRAM_PARAMETER:
                self._program_option(
                    entry,
                    recognized,
                    zone,
                    cli_positional=(
                        declared is None
                        and owner_zone is None
                        and entry.default is None
                        and OPTION_NAME_ATTRIBUTE not in recognized.nodes
                        and OPTION_SHORT_ATTRIBUTE not in recognized.nodes
                    ),
                )
            if PARAM_ATTRIBUTE in recognized.nodes:
                self._function_param(entry, recognized, claimed)

    # ------------------------------------------------------------------
    # Fact builder: function host parameters
    # ------------------------------------------------------------------

    def _function_param(
        self, entry: Param, recognized: _Recognized, claimed: dict[str, str]
    ) -> None:
        """Record one ``@param`` ``def`` parameter's presentation.

        The parameter needs a single name and a default, and an external name
        no earlier ``@param`` of its function (*claimed*) has.
        """
        if entry.name == "_":
            raise AglScopeError(
                "Attribute '@param' requires a named parameter, not '_'.",
                span=recognized.nodes[PARAM_ATTRIBUTE].span,
            )
        if entry.default is None:
            raise AglScopeError(
                f"Attribute '@param' requires parameter {quoted(entry.name)} to have a default.",
                span=recognized.nodes[PARAM_ATTRIBUTE].span,
            )
        spec = _option_spec(entry.name, recognized)
        _claim_param_name(claimed, entry.name, spec, recognized.nodes[PARAM_ATTRIBUTE].span)
        self.params[entry.node_id] = spec

    # ------------------------------------------------------------------
    # Fact builder: program option presentation
    # ------------------------------------------------------------------

    def _program_option(
        self, entry: Param, recognized: _Recognized, zone: ParamZone, *, cli_positional: bool
    ) -> None:
        """Record how one ``program def`` parameter presents itself to a host.

        Every program parameter gets an entry: without any ``@opt-*``
        attribute it is addressed by its declared name and carries nothing
        else. A positional-only parameter is addressed by position alone, so
        the attributes that only mean something for a named one are rejected
        rather than silently ignored.

        (The ``@opt-short``/``@opt-name`` spellings are checked by the attribute
        catalog's patterns in ``_validate_attribute_prefix``.)
        """
        if zone is ParamZone.POSITIONAL_ONLY:
            for name in (PARAM_ATTRIBUTE, INHERIT_ATTRIBUTE, *NAME_ADDRESSED_OPTION_ATTRIBUTES):
                attribute = recognized.nodes.get(name)
                if attribute is not None:
                    raise AglScopeError(
                        f"Attribute '@{name}' cannot be attached to positional-only parameter "
                        f"{quoted(entry.name)}, which a host addresses by position and never by "
                        "name.",
                        span=attribute.span,
                    )
        self.program_options[entry.node_id] = _option_spec(
            entry.name, recognized, cli_positional=cli_positional
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _def_param_rejection(node: FuncDef) -> str | None:
    """Return why *node*'s parameters cannot be ``@param``, or None when they can."""
    if node.is_builtin:
        return _BUILTIN_PARAM_REJECTION
    return _OPERATOR_PARAM_REJECTION if is_operator_name(node.name) else None


def _validate_attribute_prefix(
    attributes: tuple[Attribute, ...],
    target: AttributeTarget,
    constants: ModuleConstants,
    scope_path: tuple[str, ...],
) -> _Recognized:
    """Validate one declaration's whole attribute prefix against the catalog.

    Checks that each attribute is known, admits *target*, is not repeated,
    conflicts with nothing else present, and carries an argument matching its
    schema. This is the one place both the full scope walk (:meth:`_Recognizer._check`)
    and a parse-only caller (:func:`recognize_program_registration`) validate an
    attribute prefix, so both raise the same diagnostics for the same source.
    """
    nodes: dict[str, Attribute] = {}
    texts: dict[str, str] = {}
    lists: dict[str, tuple[str, ...]] = {}
    for attribute in attributes:
        spec = BUILTIN_ATTRIBUTES.get(attribute.name)
        if spec is None:
            raise AglScopeError(_unknown_attribute(attribute, target), span=attribute.span)
        if target not in spec.targets:
            raise AglScopeError(_target_mismatch(attribute, spec, target), span=attribute.span)
        if attribute.name in nodes:
            raise AglScopeError(
                f"Attribute '{attribute.spelling}' cannot be repeated.", span=attribute.span
            )
        for other in spec.conflicts:
            if other in nodes:
                raise AglScopeError(
                    f"Attribute '{attribute.spelling}' conflicts with '{attribute.sigil}{other}'.",
                    span=attribute.span,
                )
        argument = _check_arguments(attribute, spec, constants, scope_path)
        if isinstance(argument, str):
            texts[attribute.name] = argument
        elif argument is not None:
            lists[attribute.name] = argument
        nodes[attribute.name] = attribute
    return _Recognized(nodes=nodes, texts=texts, lists=lists)


def _option_spec(
    name: str, recognized: _Recognized, *, cli_positional: bool = False
) -> ProgramOptionSpec:
    names = recognized.lists.get(OPTION_NAME_ATTRIBUTE, ())
    shorts = recognized.lists.get(OPTION_SHORT_ATTRIBUTE, ())
    envs = recognized.lists.get(OPTION_ENV_ATTRIBUTE, ())
    return ProgramOptionSpec(
        name=names[0] if names else name,
        short=shorts[0] if shorts else None,
        env=envs[0] if envs else None,
        name_aliases=names[1:],
        short_aliases=shorts[1:],
        env_aliases=envs[1:],
        metavar=recognized.text_of(OPTION_METAVAR_ATTRIBUTE),
        hidden=OPTION_HIDDEN_ATTRIBUTE in recognized.nodes,
        doc=recognized.text_of(DOC_ATTRIBUTE),
        cli_positional=cli_positional,
    )


def _claim_param_name(
    claimed: dict[str, str], declared: str, spec: ProgramOptionSpec, span: SourceSpan
) -> None:
    """Record *declared* as the owner of its external name in *claimed*, or reject a clash.

    *claimed* maps the external names of one function's or scope's parameters to
    their declared names; a host could never tell two parameters of one name apart.
    """
    for name in spec.names:
        owner = claimed.setdefault(name, declared)
        if owner != declared:
            raise AglScopeError(
                f"'@param' {quoted(declared)} has the external name {quoted(name)}, which "
                f"'@param' {quoted(owner)} beside it already has; give one of them another "
                f"with '@{OPTION_NAME_ATTRIBUTE}'.",
                span=span,
            )


def _program_command_paths(recognized: _Recognized) -> tuple[str, ...]:
    """Return validated command paths in declaration order."""
    paths = recognized.lists.get(COMMAND_ATTRIBUTE, ())
    for path in paths:
        invalid = invalid_program_command_path(path)
        if invalid is not None:
            raise AglScopeError(
                f"Command path {quoted(path)} {invalid}.",
                span=recognized.nodes[COMMAND_ATTRIBUTE].span,
            )
    return paths


def _check_text_pattern(
    attribute: Attribute, spec: AttributeSpec, text: str, span: SourceSpan
) -> None:
    """Reject *text* unless it has the shape *spec* requires of a text argument."""
    if spec.pattern is not None and spec.pattern.fullmatch(text) is None:
        raise AglScopeError(
            f"Attribute '{attribute.spelling}' {spec.expected} {quoted(text)}.", span=span
        )


def _check_list_elements(attribute: Attribute, spec: AttributeSpec, texts: tuple[str, ...]) -> None:
    """Reject a list argument with an ill-shaped, repeated, unknown or inadmissible element.

    Each error is anchored at the offending argument expression.
    """
    seen: set[str] = set()
    for text, argument in zip(texts, attribute.args, strict=True):
        _check_text_pattern(attribute, spec, text, argument.span)
        if text in seen:
            raise AglScopeError(
                f"Attribute '{attribute.spelling}' lists {spec.element} {quoted(text)} more than "
                "once; an element cannot be repeated.",
                span=argument.span,
            )
        seen.add(text)
        if spec.known is not None and text not in spec.known:
            expected = one_of(f"'{name}'" for name in sorted(spec.admitted or spec.known))
            raise AglScopeError(
                f"Attribute '{attribute.spelling}' names unknown {spec.element} {quoted(text)}; "
                f"expected {expected}.",
                span=argument.span,
            )
        if spec.admitted is not None and text not in spec.admitted:
            raise AglScopeError(
                f"Attribute '{attribute.spelling}' does not admit {spec.element} {quoted(text)}; "
                f"it admits only {', '.join(f"'{name}'" for name in sorted(spec.admitted))}.",
                span=argument.span,
            )


def _fold_text(
    attribute: Attribute,
    argument: Expr,
    constants: ModuleConstants,
    scope_path: tuple[str, ...],
    *,
    names_text: bool = False,
) -> str:
    """Fold one attribute argument to its constant text, or reject it.

    *names_text* marks an argument that spells a name as text, so an unqualified
    bare name that folds to nothing is shown as the text literal it likely meant.
    """
    folded = constants.fold_text(argument, scope_path=scope_path)
    if isinstance(folded, FoldFailure):
        hint = (
            f" Write the name as text: '\"{argument.name}\"'."
            if names_text and isinstance(argument, VarRef) and argument.qualifier is None
            else ""
        )
        raise AglScopeError(
            f"Attribute '{attribute.spelling}' requires a constant text argument: "
            f"{folded.message}.{hint}",
            span=folded.span,
        )
    return folded


def _check_arguments(
    attribute: Attribute,
    spec: AttributeSpec,
    constants: ModuleConstants,
    scope_path: tuple[str, ...],
) -> str | tuple[str, ...] | None:
    """Reject arguments a built-in attribute's constant schema does not admit.

    Returns the text of an attribute taking one text argument, the texts, in
    written order, of one taking a list, and ``None`` for an attribute whose
    schema takes none, keyed entries or one value. Each text argument is a constant
    expression: a literal, a template whose holes name the module's own
    constants, or a reference to one, folded here so everything downstream
    reads plain text. A schema narrowing that text to a spelling a host has to
    form (``AttributeSpec.pattern``) is enforced on the folded text, so a fact
    builder downstream reads an argument already known to be well shaped.
    """
    if spec.arguments is AttributeArguments.KEYED_ENTRIES:
        if attribute.args:
            raise AglScopeError(
                f"Attribute '{attribute.spelling}' takes only keyed arguments, "
                f"as in '{attribute.spelling}(name = value)'.",
                span=attribute.span,
            )
        if not attribute.keyed_args:
            raise AglScopeError(
                f"Attribute '{attribute.spelling}' requires at least one keyed argument, "
                f"as in '{attribute.spelling}(name = value)'.",
                span=attribute.span,
            )
        return None
    if attribute.keyed_args:
        raise AglScopeError(
            f"Attribute '{attribute.spelling}' takes no named argument.", span=attribute.span
        )
    if spec.arguments is AttributeArguments.NONE:
        if attribute.args:
            cases = (
                f"; give the test its arguments with '@{CASES_ATTRIBUTE}([...])'"
                if attribute.name == TEST_ATTRIBUTE
                else ""
            )
            raise AglScopeError(
                f"Attribute '{attribute.spelling}' takes no arguments{cases}.", span=attribute.span
            )
        return None
    if spec.arguments is AttributeArguments.TEXT_LIST:
        if not attribute.args:
            raise AglScopeError(
                f"Attribute '{attribute.spelling}' takes at least one text argument, "
                f"as in '{attribute.spelling}(\"...\")'.",
                span=attribute.span,
            )
        texts = tuple(
            _fold_text(attribute, arg, constants, scope_path, names_text=spec.known is not None)
            for arg in attribute.args
        )
        _check_list_elements(attribute, spec, texts)
        return texts
    takes_value = spec.arguments is AttributeArguments.ONE_VALUE
    if len(attribute.args) != 1:
        noun = (
            "argument" if takes_value else f"text argument, as in '{attribute.spelling}(\"...\")'"
        )
        raise AglScopeError(
            f"Attribute '{attribute.spelling}' takes exactly one {noun}.", span=attribute.span
        )
    if takes_value:
        return None
    folded = _fold_text(attribute, attribute.args[0], constants, scope_path)
    _check_text_pattern(attribute, spec, folded, attribute.span)
    return folded


def _zone_attribute(recognized: _Recognized) -> ParamZone | None:
    """Return the zone the recognized ``@arg-*`` attribute selects."""
    for name in recognized.nodes:
        zone = ZONE_ATTRIBUTES.get(name)
        if zone is not None:
            return zone
    return None


def region_paths(
    items: tuple[object, ...], prefix: tuple[str, ...]
) -> Iterator[tuple[int, tuple[str, ...]]]:
    """Yield ``(node_id, full path)`` for every scope region nested in *items*."""
    for item in items:
        if isinstance(item, ScopeRegion):
            path = (*prefix, item.segment.name)
            yield item.node_id, path
            yield from region_paths(item.items, path)


def _whole_source(span: SourceSpan, text: str) -> SourceSpan:
    """Return a span covering all of *text*, which *span* indexes, to the end of its last line.

    The exclusive end is the start of the line after the last, so no column on the last line
    lies past it.
    """
    return replace(
        span,
        start_line=1,
        start_col=1,
        start_offset=0,
        end_line=text.count("\n") + 2,
        end_col=1,
        end_offset=len(text),
    )


def _from_blank_line_start(span: SourceSpan, text: str) -> SourceSpan:
    """Return *span* starting at its line's first column when only blanks precede it there.

    A declaration sharing its first line with an earlier sibling keeps its own start. *text*
    must be the text *span* indexes.
    """
    line_start = text.rfind("\n", 0, span.start_offset) + 1
    if text[line_start : span.start_offset].strip():
        return span
    return replace(span, start_col=1, start_offset=line_start)
