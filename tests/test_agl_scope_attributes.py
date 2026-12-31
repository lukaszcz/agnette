"""Tests for declaration-attribute recognition in the AgL scope pass.

Every attribute a declaration carries is validated against the built-in
attribute catalog while names are resolved, and the surviving attributes are
turned into the resolved program's fact tables: ``param_zones`` from the
``@arg-*`` attributes, ``program_options`` and ``params`` from the host-facing
parameter attributes, and ``docs`` from ``@doc``. These tests assert on those
tables' contents and pin the phase the rejections come from; the rejection fixtures under
``tests/agl/rejections/scope/`` cover the same diagnostics as whole programs.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.attributes import ProgramOptionSpec, ProgramRegistration
from agnette.agl.parser.parser import parse_program_seeded
from agnette.agl.scope import ModuleResolution, recognize_program_registration
from agnette.agl.scope.attributes import module_allow_regions, recognize_attributes
from agnette.agl.scope.symbols import AglScopeError
from agnette.agl.syntax.module_constants import ModuleConstants
from agnette.agl.syntax.nodes import (
    ArrayLit,
    Attribute,
    BuiltinVarDecl,
    Call,
    EnumDef,
    ExceptionDef,
    FuncDef,
    LetDecl,
    Param,
    RecordDef,
    ScopeRegion,
    TypeAlias,
    VarDecl,
    VariantDef,
    VarRef,
    static_function_items,
)
from agnette.agl.syntax.visitor import walk
from agnette.agl.zones import ParamZone
from tests.agl.module_graph import resolve_entry
from tests.agl.qualifier_support import span_text

POSITIONAL_ONLY = ParamZone.POSITIONAL_ONLY
STANDARD = ParamZone.STANDARD
NAMED_ONLY = ParamZone.NAMED_ONLY
AGL_FIXTURES = Path(__file__).parent / "agl"


def _entries(resolution: ModuleResolution, owner_name: str) -> tuple[Param, ...]:
    """Return the parameter or field list of the named declaration."""
    found: list[tuple[Param, ...]] = []

    def visit(node: object) -> None:
        if isinstance(node, FuncDef) and node.name == owner_name:
            found.append(node.params)
        elif isinstance(node, (RecordDef, ExceptionDef, VariantDef)) and node.name == owner_name:
            found.append(node.fields)

    walk(resolution.program, visit)
    assert len(found) == 1, f"expected exactly one declaration named {owner_name!r}"
    return found[0]


def _program(resolution: ModuleResolution, name: str) -> FuncDef:
    """Return the uniquely named function declaration of a resolved module."""
    found: list[FuncDef] = []

    def visit(node: object) -> None:
        if isinstance(node, FuncDef) and node.name == name:
            found.append(node)

    walk(resolution.program, visit)
    assert len(found) == 1, f"expected exactly one declaration named {name!r}"
    return found[0]


def _zones(resolution: ModuleResolution, owner_name: str) -> dict[str, ParamZone]:
    """Return the resolved zone of every entry of the named declaration."""
    return {
        entry.name: resolution.attributes.param_zones[entry.node_id]
        for entry in _entries(resolution, owner_name)
    }


def _option(resolution: ModuleResolution, owner_name: str, param_name: str) -> ProgramOptionSpec:
    """Return the option spec recognized for one program parameter."""
    entries = {entry.name: entry for entry in _entries(resolution, owner_name)}
    return resolution.attributes.program_options[entries[param_name].node_id]


def _static_binding(resolution: ModuleResolution, name: str) -> LetDecl | VarDecl:
    """Return the uniquely named static binding, including scope-region members."""
    found: list[LetDecl | VarDecl] = []

    def visit_items(items: tuple[object, ...]) -> None:
        for item in items:
            if isinstance(item, ScopeRegion):
                visit_items(item.items)
            elif isinstance(item, VarDecl) and item.name == name:
                found.append(item)
            elif isinstance(item, LetDecl):
                if item.name == name:
                    found.append(item)

    visit_items(resolution.program.body.items)
    assert len(found) == 1, f"expected exactly one static binding named {name!r}"
    return found[0]


def _rejected_span(source: str) -> str:
    """The source text the scope error rejecting *source* points at."""
    with pytest.raises(AglScopeError) as raised:
        resolve_entry(source)
    assert raised.value.span is not None
    return span_text(source, raised.value.span)


class TestParameterZones:
    """Per-entry ``@arg-*`` attributes and the form defaults they override."""

    def test_a_function_defaults_every_parameter_to_standard(self) -> None:
        resolution = resolve_entry("def f(a: int, b: int) -> int = a + b\n")

        assert _zones(resolution, "f") == {"a": STANDARD, "b": STANDARD}

    def test_a_parameter_attribute_sets_that_entrys_zone(self) -> None:
        resolution = resolve_entry(
            "def f(@arg-pos a: int, b: int, @arg-named c: int) -> int = a + b + c\n"
        )

        assert _zones(resolution, "f") == {
            "a": POSITIONAL_ONLY,
            "b": STANDARD,
            "c": NAMED_ONLY,
        }

    def test_a_declaration_attribute_sets_the_list_default(self) -> None:
        resolution = resolve_entry("@arg-named\ndef f(a: int, b: int) -> int = a + b\n")

        assert _zones(resolution, "f") == {"a": NAMED_ONLY, "b": NAMED_ONLY}

    def test_an_entry_attribute_overrides_the_declaration_default(self) -> None:
        resolution = resolve_entry("@arg-named\ndef f(@arg-pos a: int, b: int) -> int = a + b\n")

        assert _zones(resolution, "f") == {"a": POSITIONAL_ONLY, "b": NAMED_ONLY}

    def test_a_program_defaults_its_parameters_to_named_only(self) -> None:
        resolution = resolve_entry("program def main(a: int) -> unit = print a\n")

        assert _zones(resolution, "main") == {"a": NAMED_ONLY}

    def test_a_program_declaration_attribute_overrides_the_named_only_default(self) -> None:
        resolution = resolve_entry("@arg-pos\nprogram def main(a: int) -> unit = print a\n")

        assert _zones(resolution, "main") == {"a": POSITIONAL_ONLY}

    def test_a_receiver_is_positional_only(self) -> None:
        resolution = resolve_entry(
            "record Point\n  x: int\n\ndef Point::shifted(self, by: int) -> int = self.x + by\n"
        )

        assert _zones(resolution, "shifted") == {"self": POSITIONAL_ONLY, "by": STANDARD}

    def test_a_receiver_sits_ahead_of_a_positional_only_parameter(self) -> None:
        resolution = resolve_entry(
            "record Point\n"
            "  x: int\n"
            "\n"
            "def Point::shifted(self, @arg-pos by: int) -> int = self.x + by\n"
        )

        assert _zones(resolution, "shifted") == {
            "self": POSITIONAL_ONLY,
            "by": POSITIONAL_ONLY,
        }

    def test_a_zone_attribute_is_found_past_an_unrelated_one(self) -> None:
        resolution = resolve_entry('def f(@doc("a") @arg-named a: int) -> int = a\n')

        assert _zones(resolution, "f") == {"a": NAMED_ONLY}


class TestFieldZones:
    """Record, exception and enum-member field lists follow the same rules."""

    def test_record_fields_default_to_standard(self) -> None:
        resolution = resolve_entry("record R\n  x: int\n  y: int\n")

        assert _zones(resolution, "R") == {"x": STANDARD, "y": STANDARD}

    def test_a_record_attribute_sets_its_field_default(self) -> None:
        resolution = resolve_entry("@arg-named\nrecord R\n  @arg-std x: int\n  y: int\n")

        assert _zones(resolution, "R") == {"x": STANDARD, "y": NAMED_ONLY}

    def test_an_exception_attribute_sets_its_field_default(self) -> None:
        resolution = resolve_entry(
            "@arg-named\nexception Failure extends Exception\n  detail: text\n"
        )

        assert _zones(resolution, "Failure") == {"detail": NAMED_ONLY}

    def test_an_enum_member_attribute_sets_its_field_default(self) -> None:
        resolution = resolve_entry(
            "enum Shape =\n  | @arg-named Circle(radius: int)\n  | Square(side: int)\n"
        )

        assert _zones(resolution, "Circle") == {"radius": NAMED_ONLY}
        assert _zones(resolution, "Square") == {"side": STANDARD}


class TestAttributeDiagnostics:
    """Diagnostics that need no whole-program pipeline to observe."""

    def test_a_primed_parameter_name_is_quoted_like_any_other(self) -> None:
        with pytest.raises(AglScopeError) as exc_info:
            resolve_entry("def f(@param x': int) -> int = x'\n")
        assert "parameter 'x''" in str(exc_info.value)

    def test_a_qualified_keyed_argument_on_a_built_in_attribute_is_rejected(self) -> None:
        source = '@doc(a::b = "x")\ndef f() -> int = 1\n'
        assert _rejected_span(source) == '@doc(a::b = "x")'

    def test_an_enum_declaration_admits_a_doc_attribute(self) -> None:
        resolution = resolve_entry('@doc("shapes")\nenum Shape =\n  | Dot\n  | Dash\n')

        enums = [item for item in resolution.program.body.items if isinstance(item, EnumDef)]
        assert [enum.name for enum in enums] == ["Shape"]
        assert resolution.attributes.docs[enums[0].node_id] == "shapes"

    def test_a_doc_attribute_on_a_lambda_parameter_is_admitted(self) -> None:
        resolution = resolve_entry(
            'def f() -> int =\n  let g = fn(@doc("d") a: int) => a\n  g(1)\n'
        )

        assert "d" in resolution.attributes.docs.values()

    def test_a_zone_attribute_on_an_enum_declaration_is_rejected(self) -> None:
        assert _rejected_span("@arg-named\nenum Shape =\n  | Dot\n  | Dash\n") == "@arg-named"

    def test_a_binding_admits_a_doc_attribute(self) -> None:
        resolution = resolve_entry('@doc("the answer")\nlet answer = 42\n')

        lets = [item for item in resolution.program.body.items if isinstance(item, LetDecl)]
        assert len(lets) == 1
        assert resolution.attributes.docs[lets[0].node_id] == "the answer"

    def test_a_builtin_var_admits_a_doc_attribute(self) -> None:
        source = '@doc("the setting")\nbuiltin var setting: int = 1\n'
        program, _next_id = parse_program_seeded(source, start_id=0)
        declaration = program.body.items[0]
        assert isinstance(declaration, BuiltinVarDecl)

        facts = recognize_attributes(
            program, declares_receiver=lambda _node: False, source_text=source
        )

        assert facts.docs[declaration.node_id] == "the setting"

    @pytest.mark.parametrize(
        ("fixture", "attribute_name", "occurrence"),
        [
            ("rejections/scope/param_nested_binder.agl", "param", 0),
            ("rejections/scope/param_wildcard.agl", "param", 0),
            (
                "program_modules/param_on_builtin_var_stdlib/src/prelude.agl",
                "param",
                0,
            ),
            ("rejections/scope/opt_name_without_param.agl", "opt-name", 0),
            ("rejections/scope/param_duplicate_attribute.agl", "param", 1),
        ],
        ids=(
            "nested-binder",
            "wildcard",
            "builtin-var",
            "option-without-param",
            "duplicate-param",
        ),
    )
    def test_param_rejections_point_at_the_exact_attribute_span(
        self,
        fixture: str,
        attribute_name: str,
        occurrence: int,
    ) -> None:
        source = (AGL_FIXTURES / fixture).read_text(encoding="utf-8")
        program, _next_id = parse_program_seeded(source, start_id=0)
        attributes: list[Attribute] = []

        def collect(node: object) -> None:
            if isinstance(node, Attribute) and node.name == attribute_name:
                attributes.append(node)

        walk(program, collect)

        with pytest.raises(AglScopeError) as raised:
            recognize_attributes(program, declares_receiver=lambda _node: False, source_text=source)

        assert raised.value.span == attributes[occurrence].span

    def test_a_zone_attribute_on_a_binding_is_rejected(self) -> None:
        assert _rejected_span("@arg-pos\nlet answer = 42\n") == "@arg-pos"

    def test_a_type_alias_admits_a_doc_attribute(self) -> None:
        resolution = resolve_entry('@doc("a count")\ntype Count = int\n')

        aliases = [item for item in resolution.program.body.items if isinstance(item, TypeAlias)]
        assert len(aliases) == 1
        assert resolution.attributes.docs[aliases[0].node_id] == "a count"
        assert resolution.attributes.param_zones == {}

    def test_a_name_attribute_accepts_a_name_ending_in_dollar(self) -> None:
        """`exec$`/`ask$` are ordinary names, so `@name("exec$")` is a plain identifier."""
        resolution = resolve_entry('record R\n  @name("exec$")\n  x: int\n')

        record = next(item for item in resolution.program.body.items if isinstance(item, RecordDef))
        (field,) = record.fields
        assert resolution.attributes.external_names[field.node_id].name == "exec$"

    @pytest.mark.parametrize(
        ("names", "offence"),
        [('"ok", "if"', '@name("ok", "if")'), ('"ok", "ok"', '"ok"'), ("", "@name()")],
    )
    def test_invalid_multiple_names_are_rejected(self, names: str, offence: str) -> None:
        assert _rejected_span(f"record R\n  @name({names}) x: int\n") == offence


class TestProgramOptions:
    """The command-line presentation the ``@opt-*`` attributes describe."""

    def test_a_parameter_without_attributes_is_addressed_by_its_declared_name(self) -> None:
        resolution = resolve_entry("program def main(count: int = 0) -> unit = print count\n")

        assert _option(resolution, "main", "count") == ProgramOptionSpec(name="count")

    def test_every_option_attribute_reaches_the_spec(self) -> None:
        resolution = resolve_entry(
            "program def main(\n"
            '  @doc("how many runs")\n'
            '  @opt-name("total-runs")\n'
            '  @opt-short("r")\n'
            '  @opt-env("TOTAL_RUNS")\n'
            '  @opt-metavar("N")\n'
            "  @opt-hidden\n"
            "  runs: int = 0,\n"
            ") -> unit = print runs\n"
        )

        assert _option(resolution, "main", "runs") == ProgramOptionSpec(
            name="total-runs",
            short="r",
            env="TOTAL_RUNS",
            metavar="N",
            hidden=True,
            doc="how many runs",
        )

    def test_a_positional_only_parameter_admits_a_metavar_and_documentation(self) -> None:
        resolution = resolve_entry(
            "program def main(\n"
            '  @arg-pos @opt-metavar("N") @doc("how many runs") runs: int,\n'
            ") -> unit = print runs\n"
        )

        assert _option(resolution, "main", "runs") == ProgramOptionSpec(
            name="runs", metavar="N", doc="how many runs"
        )

    @pytest.mark.parametrize(
        "attribute",
        ['@opt-name("total")', '@opt-short("r")', '@opt-env("RUNS")', "@opt-hidden"],
    )
    def test_a_name_addressed_attribute_on_a_positional_only_parameter_is_rejected(
        self, attribute: str
    ) -> None:
        source = f"program def main(@arg-pos {attribute} runs: int) -> unit = print runs\n"
        assert _rejected_span(source) == attribute

    @pytest.mark.parametrize("short", ["", "rr", "1", "-", " "])
    def test_a_short_option_that_is_not_one_letter_is_rejected(self, short: str) -> None:
        source = f'program def main(@opt-short("{short}") runs: int = 0) -> unit = print runs\n'
        assert _rejected_span(source) == f'"{short}"'

    @pytest.mark.parametrize(
        "name",
        ["", "--runs", "-runs", "-", "total runs", "runs=1", "a.b", "runs-", "runs--", "to--tal"],
    )
    def test_an_option_name_that_is_not_a_flag_word_is_rejected(self, name: str) -> None:
        source = f'program def main(@opt-name("{name}") runs: int = 0) -> unit = print runs\n'
        assert _rejected_span(source) == f'"{name}"'

    @pytest.mark.parametrize("name", ["runs", "total-runs", "R", "2nd-run", "a-b-c"])
    def test_a_flag_word_of_letters_digits_and_hyphens_is_accepted(self, name: str) -> None:
        resolution = resolve_entry(
            f'program def main(@opt-name("{name}") runs: int = 0) -> unit = print runs\n'
        )

        assert _option(resolution, "main", "runs").name == name

    def test_only_program_parameters_have_option_specs(self) -> None:
        resolution = resolve_entry(
            "def f(a: int) -> int = a\n\nprogram def main() -> unit = print f(1)\n"
        )

        assert resolution.attributes.program_options == {}


class TestParamBindings:
    """Host presentation facts for static bindings carrying ``@param``."""

    def test_a_param_defaults_to_its_declared_name(self) -> None:
        resolution = resolve_entry("@param let count = 1\n")
        binding = _static_binding(resolution, "count")

        assert resolution.attributes.params[binding.node_id] == ProgramOptionSpec(name="count")

    def test_every_presentation_attribute_reaches_the_param_spec(self) -> None:
        resolution = resolve_entry(
            '@param @doc("how many runs") @opt-name("total-runs") '
            '@opt-short("r") @opt-env("TOTAL_RUNS") @opt-metavar("N") '
            "@opt-hidden let runs = 0\n"
        )
        binding = _static_binding(resolution, "runs")

        assert resolution.attributes.params[binding.node_id] == ProgramOptionSpec(
            name="total-runs",
            short="r",
            env="TOTAL_RUNS",
            metavar="N",
            hidden=True,
            doc="how many runs",
        )
        assert resolution.attributes.docs[binding.node_id] == "how many runs"

    def test_a_scope_region_param_is_recorded(self) -> None:
        resolution = resolve_entry(
            "scope logging\n"
            "\n"
            "  scope debug\n"
            "    @param let trace = false\n"
            "  end debug\n"
            "end logging\n"
        )
        binding = _static_binding(resolution, "trace")

        assert resolution.attributes.params[binding.node_id] == ProgramOptionSpec(name="trace")

    def test_a_var_param_is_recorded(self) -> None:
        resolution = resolve_entry("@param var level = 1\n")
        binding = _static_binding(resolution, "level")

        assert resolution.attributes.params[binding.node_id] == ProgramOptionSpec(name="level")

    def test_an_ordinary_binding_has_no_param_fact(self) -> None:
        resolution = resolve_entry("let count = 1\n")

        assert resolution.attributes.params == {}


def _function_params(resolution: ModuleResolution, owner_name: str) -> dict[str, ProgramOptionSpec]:
    """Return the host presentation of every ``@param`` parameter of the named declaration."""
    return {
        entry.name: resolution.attributes.params[entry.node_id]
        for entry in _entries(resolution, owner_name)
        if entry.node_id in resolution.attributes.params
    }


class TestFunctionParams:
    """Host presentation facts for ``def`` parameters carrying ``@param``."""

    def test_a_param_defaults_to_its_declared_name(self) -> None:
        resolution = resolve_entry("def f(@param count: int = 1) -> int = count\n")

        assert _function_params(resolution, "f") == {"count": ProgramOptionSpec(name="count")}

    def test_every_presentation_attribute_reaches_the_spec(self) -> None:
        resolution = resolve_entry(
            "def f(\n"
            '  @param @doc("how many") @opt-name("total") @opt-short("t") @opt-env("TOTAL")\n'
            '  @opt-metavar("N") @opt-hidden runs: int = 0\n'
            ") -> int = runs\n"
        )

        assert _function_params(resolution, "f") == {
            "runs": ProgramOptionSpec(
                name="total",
                short="t",
                env="TOTAL",
                metavar="N",
                hidden=True,
                doc="how many",
            )
        }
        entry = _entries(resolution, "f")[0]
        assert resolution.attributes.docs[entry.node_id] == "how many"

    def test_only_marked_parameters_have_a_fact(self) -> None:
        resolution = resolve_entry(
            "def f(a: int = 1, @param b: int = 2, @param c: int = 3) -> int = a + b + c\n"
        )

        assert list(_function_params(resolution, "f")) == ["b", "c"]

    def test_a_scope_region_and_a_method_parameter_are_recognized(self) -> None:
        resolution = resolve_entry(
            "record Box\n  value: int\n\n"
            "def Box::get(self, @param by: int = 1) -> int = self.value + by\n"
            "scope Review\n"
            "  def refine(@param steps: int = 4) -> int = steps\n"
            "end Review\n"
        )

        assert list(_function_params(resolution, "get")) == ["by"]
        assert list(_function_params(resolution, "refine")) == ["steps"]

    def test_a_program_parameter_is_recorded_as_both_kinds(self) -> None:
        resolution = resolve_entry(
            'program def main(@param @opt-name("depth") limit: int = 5) -> unit = ()\n'
        )

        assert _function_params(resolution, "main") == {"limit": ProgramOptionSpec(name="depth")}
        assert _option(resolution, "main", "limit").name == "depth"

    def test_a_zone_attribute_combines_with_param(self) -> None:
        resolution = resolve_entry("def f(@param @arg-named n: int = 1) -> int = n\n")

        assert _zones(resolution, "f") == {"n": NAMED_ONLY}

    def test_a_positional_only_ordinary_parameter_is_accepted(self) -> None:
        resolution = resolve_entry("def f(@param @arg-pos n: int = 1) -> int = n\n")

        assert list(_function_params(resolution, "f")) == ["n"]

    def test_an_unmarked_parameter_has_no_param_fact(self) -> None:
        resolution = resolve_entry("def f(n: int = 1) -> int = n\n")

        assert resolution.attributes.params == {}

    @pytest.mark.parametrize(
        "source",
        [
            "record Box\n  @param value: int\n",
            "@param def f() -> int = 1\n",
            "program def main(@param count: int) -> unit = ()\n",
        ],
        ids=["field", "function", "program-no-default"],
    )
    def test_a_misplaced_param_is_a_scope_error(self, source: str) -> None:
        assert _rejected_span(source) == "@param"

    @pytest.mark.parametrize("name", ["opt-name", "opt-short", "opt-env"])
    def test_an_option_attribute_without_param_is_still_rejected(self, name: str) -> None:
        assert _rejected_span(f'def f(@{name}("x") n: int = 1) -> int = n\n') == f'@{name}("x")'


class TestInherit:
    """``@inherit`` addresses, filed by the parameter or binding they sit on."""

    def test_a_program_parameter_files_its_addresses_in_written_order(self) -> None:
        resolution = resolve_entry(
            'program def main(@inherit("a.b.c", "x.y") n: int = 1) -> unit = ()\n'
        )

        (entry,) = _entries(resolution, "main")
        assert resolution.attributes.inherits == {entry.node_id: ("a.b.c", "x.y")}

    def test_a_param_binding_files_its_addresses(self) -> None:
        resolution = resolve_entry('@param @inherit("a.b") let count = 1\n')
        binding = _static_binding(resolution, "count")

        assert resolution.attributes.inherits == {binding.node_id: ("a.b",)}

    def test_a_param_def_parameter_files_its_addresses(self) -> None:
        resolution = resolve_entry('def f(@param @inherit("a.b") n: int = 1) -> int = n\n')

        (entry,) = _entries(resolution, "f")
        assert resolution.attributes.inherits == {entry.node_id: ("a.b",)}

    def test_an_address_folds_a_module_constant(self) -> None:
        resolution = resolve_entry(
            'let target = "a.b"\n\ndef f(@param @inherit(target) n: int = 1) -> int = n\n'
        )

        (entry,) = _entries(resolution, "f")
        assert resolution.attributes.inherits == {entry.node_id: ("a.b",)}

    def test_unmarked_sites_file_nothing(self) -> None:
        resolution = resolve_entry("def f(@param n: int = 1) -> int = n\n")

        assert resolution.attributes.inherits == {}

    @pytest.mark.parametrize(
        "source",
        [
            '@inherit("a.b") let count = 1\n',
            'def f(@inherit("a.b") n: int = 1) -> int = n\n',
            'record R\n  @inherit("a.b")\n  x: int\n',
            '@inherit("a.b")\nprogram def main() -> unit = ()\n',
            '@inherit("a.b")\ndef f() -> int = 1\n',
        ],
        ids=["binding", "def-parameter", "field", "program", "function"],
    )
    def test_misplaced_inherit_is_rejected(self, source: str) -> None:
        assert _rejected_span(source) == '@inherit("a.b")'

    @pytest.mark.parametrize(
        "address", ["a", "", "a.", ".a", "a..b", "a b.c", "a.b c", "a.-b", "a.b-", "é.b"]
    )
    def test_an_address_that_is_not_two_or_more_words_is_rejected(self, address: str) -> None:
        source = f'program def main(@inherit("{address}") n: int = 1) -> unit = ()\n'
        assert _rejected_span(source) == f'"{address}"'

    def test_inherit_needs_an_argument(self) -> None:
        source = "program def main(@inherit n: int = 1) -> unit = ()\n"
        assert _rejected_span(source) == "@inherit"


class TestDocumentationTexts:
    """``@doc`` text, keyed by the declaration that carries it."""

    def test_a_function_and_its_parameter_are_documented_independently(self) -> None:
        resolution = resolve_entry(
            '@doc("adds two numbers")\ndef add(@doc("the first") a: int, b: int) -> int = a + b\n'
        )

        functions = [item for item in resolution.program.body.items if isinstance(item, FuncDef)]
        entries = {entry.name: entry for entry in _entries(resolution, "add")}
        assert resolution.attributes.docs[functions[0].node_id] == "adds two numbers"
        assert resolution.attributes.docs[entries["a"].node_id] == "the first"
        assert entries["b"].node_id not in resolution.attributes.docs

    def test_a_constant_in_a_scope_region_is_the_regions_own(self) -> None:
        resolution = resolve_entry(
            'let note = "root"\n\n'
            "scope Tools\n"
            '  let note = "tools"\n\n'
            "  @doc(note)\n"
            "  def add(@doc(note) a: int, @doc(::note) b: int) -> int = a + b\n"
            "end Tools\n"
        )

        assert sorted(resolution.attributes.docs.values()) == ["root", "tools", "tools"]

    def test_a_record_field_is_documented(self) -> None:
        resolution = resolve_entry('record R\n  @doc("across")\n  x: int\n')

        entries = {entry.name: entry for entry in _entries(resolution, "R")}
        assert resolution.attributes.docs[entries["x"].node_id] == "across"

    def test_an_undocumented_program_has_no_entry(self) -> None:
        resolution = resolve_entry("program def main() -> unit = ()\n")

        assert resolution.attributes.docs == {}


class TestInnerAttributes:
    """``@!doc`` and ``@!allow`` on the module root and on scope regions."""

    def test_the_module_doc_is_recorded(self) -> None:
        resolution = resolve_entry('@!doc("Filesystem access.")\n\ndef f() -> int = 1\n')

        assert resolution.attributes.module_doc == "Filesystem access."
        assert resolution.attributes.region_docs == {}

    def test_a_module_without_inner_attributes_has_no_doc(self) -> None:
        assert resolve_entry("def f() -> int = 1\n").attributes.module_doc is None

    def test_module_doc_folds_constants_and_triple_quoted_text(self) -> None:
        resolution = resolve_entry('@!doc("""\n  About %{name}.\n""")\n\nlet name = "fs"\n')

        assert resolution.attributes.module_doc == "About fs."

    @pytest.mark.parametrize(
        "source",
        [
            '# lead\n\n@!doc("d")\n@!allow("tab-indentation")\n\nlet x = 1\n',
            '@!allow("tab-indentation")\n@!doc("d")\nlet x = 1\n',
            '@!doc("d")',
            '@!doc("d"); let x = 1\n',
        ],
    )
    def test_header_placements_are_accepted(self, source: str) -> None:
        assert resolve_entry(source).attributes.module_doc == "d"

    def test_region_docs_are_keyed_by_the_full_region_path(self) -> None:
        resolution = resolve_entry(
            "scope a::b\n"
            '  @!doc("inner")\n'
            "  def f() -> int = 1\n"
            "\n"
            "  scope c\n"
            '    @!doc("deepest")\n'
            "  end c\n"
            "end a::b\n"
            "\n"
            "scope plain\n"
            "  def g() -> int = 1\n"
            "end plain\n"
        )

        assert resolution.attributes.region_docs == {
            ("a", "b"): "inner",
            ("a", "b", "c"): "deepest",
        }
        assert resolution.attributes.module_doc is None

    @pytest.mark.parametrize(
        "source",
        [
            'scope s\n  @!doc("d")\nend s\n',
            'scope s\n  @!doc("d")\n  def f() -> int = 1\nend s\n',
        ],
    )
    def test_empty_and_indented_regions_accept_inner_attributes(self, source: str) -> None:
        assert resolve_entry(source).attributes.region_docs == {("s",): "d"}

    def test_a_same_level_region_accepts_inner_attributes(self) -> None:
        # Joined at run time: the layout style tool indents same-level region items.
        source = "\n".join(["scope s", '@!doc("d")', "def f() -> int = 1", "end s", ""])

        assert resolve_entry(source).attributes.region_docs == {("s",): "d"}

    def test_region_doc_resolves_holes_from_the_region(self) -> None:
        resolution = resolve_entry(
            'let n = 1\n\nscope s\n  @!doc("n is %{n}")\n  let n = 2\nend s\n'
        )

        assert resolution.attributes.region_docs == {("s",): "n is 2"}

    def test_a_reopened_region_keeps_the_doc_of_the_region_spelling_it(self) -> None:
        source = 'scope s\n  @!doc("a")\nend s\n\nscope s\n  @!allow("tab-indentation")\nend s\n'

        assert resolve_entry(source).attributes.region_docs == {("s",): "a"}

    def test_inner_docs_stay_out_of_declaration_docs(self) -> None:
        resolution = resolve_entry('@!doc("m")\n\nscope s\n  @!doc("r")\nend s\n')

        assert resolution.attributes.docs == {}

    def test_module_allow_covers_the_whole_source(self) -> None:
        source = '# lead\n@!allow("tab-indentation")\n\ndef f() -> int = 1\n'
        resolution = resolve_entry(source)

        (region,) = resolution.attributes.warning_allows
        assert region.names == {"tab-indentation"}
        assert (region.span.start_line, region.span.start_col) == (1, 1)
        assert (region.span.end_line, region.span.end_col) >= (4, 21)

    def test_region_allow_covers_that_region_only(self) -> None:
        resolution = resolve_entry(
            "def f() -> int = 1\n\nscope s\n"
            '  @!allow("tab-indentation")\n  def g() -> int = 1\nend s\n'
        )

        (region,) = resolution.attributes.warning_allows
        assert (region.span.start_line, region.span.end_line) == (3, 6)

    @pytest.mark.parametrize(
        "source",
        [
            "@!param\n",
            '@!extern-name("x")\n',
            "scope s\n  @!arg-pos\nend s\n",
            '@!doc("a")\n@!doc("b")\n',
            '@!allow("no-such-warning")\n',
            '@!allow("tab-indentation", "tab-indentation")\n',
            "@!doc(missing)\n",
        ],
    )
    def test_invalid_inner_attributes_are_rejected(self, source: str) -> None:
        with pytest.raises(AglScopeError):
            resolve_entry(source)

    @pytest.mark.parametrize("source", ["@!doc(1)\n", '@!allow("no-such-warning")\n'])
    def test_argument_diagnostics_spell_the_inner_attribute(self, source: str) -> None:
        name = source[2 : source.index("(")]
        with pytest.raises(AglScopeError) as raised:
            resolve_entry(source)
        assert f"@!{name}" in str(raised.value)
        assert f"'@{name}'" not in str(raised.value)


class TestWarningAttributes:
    """``@allow`` and ``@exempts``: validated names, filed per declaration."""

    def test_allow_files_a_region_for_every_declaration_kind_it_sits_on(self) -> None:
        resolution = resolve_entry(
            '@allow("tab-indentation")\n'
            "record R\n"
            '  @allow("shell-quoted-hole") x: int\n'
            "\n"
            '@allow("noop-parse-retries", "tab-indentation")\n'
            "def f(\n"
            '  @allow("tab-indentation") a: int,\n'
            ") -> int =\n"
            '  @allow("unquoted-exec-hole")\n'
            "  let y = a\n"
            "  y\n"
        )

        regions = {
            (r.span.start_line, r.span.start_col, r.span.end_line): r.names
            for r in resolution.attributes.warning_allows
        }
        assert regions == {
            (1, 1, 3): frozenset({"tab-indentation"}),
            (3, 1, 3): frozenset({"shell-quoted-hole"}),
            (5, 1, 11): frozenset({"noop-parse-retries", "tab-indentation"}),
            (7, 1, 7): frozenset({"tab-indentation"}),
            (9, 1, 10): frozenset({"unquoted-exec-hole"}),
        }
        assert len(resolution.attributes.warning_allows) == 5
        assert resolution.attributes.warning_exemptions == {}

    def test_exempts_files_its_names_on_functions_and_methods(self) -> None:
        resolution = resolve_entry(
            '@exempts("unquoted-exec-hole")\n'
            "def f(v: text) -> text = v\n"
            "\n"
            '@exempts("unquoted-exec-hole")\n'
            "def text::g(self) -> text = self\n"
            "\n"
            "def h() -> int = 1\n"
        )

        exemptions = resolution.attributes.warning_exemptions
        by_name = {name: _program(resolution, name) for name in ("f", "g", "h")}
        assert exemptions == {
            by_name["f"].node_id: frozenset({"unquoted-exec-hole"}),
            by_name["g"].node_id: frozenset({"unquoted-exec-hole"}),
        }
        assert resolution.attributes.warning_allows == []

    def test_exempts_sits_on_program_extern_and_builtin_declarations(self) -> None:
        source = (
            '@exempts("unquoted-exec-hole")\nprogram def p() -> unit = ()\n'
            '@exempts("unquoted-exec-hole")\nextern def e(v: text) -> text\n'
            '@exempts("unquoted-exec-hole")\nbuiltin def b(v: text) -> text\n'
        )
        program, _next_id = parse_program_seeded(source, start_id=0)

        facts = recognize_attributes(
            program, declares_receiver=lambda _node: False, source_text=source
        )

        assert list(facts.warning_exemptions.values()) == [frozenset({"unquoted-exec-hole"})] * 3

    def test_shell_quoted_marks_every_def_form(self) -> None:
        source = (
            "@shell-quoted\ndef f(v: text) -> text = v\n"
            "@shell-quoted\ndef text::g(self) -> text = self\n"
            "@shell-quoted\nprogram def p() -> unit = ()\n"
            "@shell-quoted\nextern def e(v: text) -> text\n"
            "@shell-quoted\nbuiltin def b(v: text) -> text\n"
            "def h(v: text) -> text = v\n"
        )
        program, _next_id = parse_program_seeded(source, start_id=0)

        facts = recognize_attributes(
            program, declares_receiver=lambda node: node.name == "g", source_text=source
        )

        marked = {item.name for item in program.body.items if item.node_id in facts.shell_quoted}
        assert marked == {"f", "g", "p", "e", "b"}
        assert facts.warning_exemptions == {}

    def test_names_are_folded_like_other_constant_arguments(self) -> None:
        resolution = resolve_entry(
            'let name = "tab-indentation"\n@allow(name, "noop-%{kind}")\ndef f() -> int = 1\n'
            'let kind = "parse-retries"\n'
        )

        assert [r.names for r in resolution.attributes.warning_allows] == [
            frozenset({"tab-indentation", "noop-parse-retries"})
        ]

    @pytest.mark.parametrize(
        ("attribute", "bad"),
        [
            ("allow", "no-such-warning"),
            ("exempts", "no-such-warning"),
            ("exempts", "shell-quoted-hole"),
            ("allow", "tab-indentation"),
        ],
    )
    def test_a_name_error_is_anchored_at_the_offending_argument(
        self, attribute: str, bad: str
    ) -> None:
        first = '"unquoted-exec-hole"' if attribute == "exempts" else '"noop-parse-retries"'
        repeated = bad == "tab-indentation"
        arguments = f'{first}, "{bad}", "{bad}"' if repeated else f'{first}, "{bad}"'
        source = f"@{attribute}({arguments})\ndef f() -> int = 1\n"

        with pytest.raises(AglScopeError) as raised:
            resolve_entry(source)

        span = raised.value.span
        assert span is not None
        offending = source.index(f'"{bad}"', source.index(first) + len(first))
        if repeated:
            offending = source.rindex(f'"{bad}"')
        assert (span.start_line, span.start_col) == (1, offending + 1)


class TestCommandRegistrations:
    """``@command`` validation, and a registered program's ``@doc``."""

    def test_a_registered_program_documents_itself_like_any_other(self) -> None:
        resolution = resolve_entry(
            '@command("audit")\n@doc("Change review")\nprogram def main() -> unit = ()\n'
        )

        program = _program(resolution, "main")
        assert resolution.attributes.docs[program.node_id] == "Change review"

    def test_a_malformed_path_in_a_scope_region_is_rejected(self) -> None:
        source = (
            "scope Tools\n"
            "\n"
            '  @command(" bad")\n'
            "  program def run() -> unit = ()\n"
            "end Tools\n"
            "\n"
            "program def main() -> unit = ()\n"
        )
        assert _rejected_span(source) == '@command(" bad")'

    @pytest.mark.parametrize("path", ("", "   ", "devel  review", "devel\treview"))
    def test_a_path_that_is_not_space_separated_words_is_rejected(self, path: str) -> None:
        source = f'@command("{path}")\nprogram def main() -> unit = ()\n'
        assert _rejected_span(source) == f'@command("{path}")'

    def test_a_rejected_path_spells_an_unprintable_character_by_code_point(self) -> None:
        with pytest.raises(AglScopeError) as exc_info:
            resolve_entry('@command("a\\tb")\nprogram def main() -> unit = ()\n')
        assert "'a<U+0009>b'" in str(exc_info.value)


class TestParseOnlyCommandRecognition:
    """``recognize_program_registration`` validates a declaration header alone.

    Package command discovery (``agnette.packages.source_commands``) calls it on
    a parsed-but-unresolved program, so it must raise the exact diagnostics
    the full scope walk raises for the same source — the two share one
    implementation of the command-registration rules.
    """

    @staticmethod
    def _program(source: str, name: str = "main") -> tuple[FuncDef, ModuleConstants]:
        program, _next_id = parse_program_seeded(source, start_id=0)
        (function,) = (
            item for item in static_function_items(program.body.items) if item.name == name
        )
        return function, ModuleConstants(program)

    def test_recognizes_a_full_registration_without_resolving_the_program(self) -> None:
        function, constants = self._program(
            '@command("devel review")\n@doc("Review changes")\nprogram def main() -> unit = ()\n'
        )

        assert recognize_program_registration(function, constants) == ProgramRegistration(
            doc="Review changes",
            command="devel review",
        )

    def test_recognizes_the_documentation_of_an_unregistered_program(self) -> None:
        function, constants = self._program(
            '@doc("Review changes")\nprogram def main() -> unit = ()\n'
        )

        assert recognize_program_registration(function, constants) == ProgramRegistration(
            doc="Review changes"
        )

    def test_a_bare_program_registers_nothing_and_documents_nothing(self) -> None:
        function, constants = self._program("program def main() -> unit = ()\n")

        assert recognize_program_registration(function, constants) == ProgramRegistration()

    def test_rejects_a_malformed_path_like_full_scope_resolution(self) -> None:
        source = '@command(" bad")\nprogram def main() -> unit = ()\n'
        function, constants = self._program(source)

        with pytest.raises(AglScopeError) as raised:
            recognize_program_registration(function, constants)
        assert raised.value.span is not None
        assert span_text(source, raised.value.span) == '@command(" bad")'

    def test_a_program_carrying_config_is_still_recognized(self) -> None:
        function, constants = self._program(
            'import std/config\n\n@command("audit")\n@config(config::trace = true)\n'
            "program def main() -> unit = ()\n"
        )

        assert recognize_program_registration(function, constants) == ProgramRegistration(
            command="audit"
        )


class TestProgramConfigRecognition:
    """``@config``, filed raw into ``program_configs`` keyed by the program."""

    def test_every_entry_reaches_the_fact_table(self) -> None:
        resolution = resolve_entry(
            "import std/config\n\n"
            "@config(config::trace = true, config::timeout = None)\n"
            "program def main() -> unit = ()\n"
        )

        program = _program(resolution, "main")
        entries = resolution.attributes.program_configs[program.node_id]
        assert len(entries) == 2
        assert all(isinstance(entry.key, VarRef) for entry in entries)
        assert [entry.key.name for entry in entries] == ["trace", "timeout"]

    def test_a_program_without_config_has_no_entry(self) -> None:
        resolution = resolve_entry("program def main() -> unit = ()\n")

        assert resolution.attributes.program_configs == {}

    def test_a_program_in_a_scope_region_is_recorded(self) -> None:
        resolution = resolve_entry(
            "import std/config\n\n"
            "scope Tools\n"
            "\n"
            "  @config(config::trace = true)\n"
            "  program def run() -> unit = ()\n"
            "end Tools\n"
            "\n"
            "program def main() -> unit = ()\n"
        )

        program = _program(resolution, "run")
        assert program.node_id in resolution.attributes.program_configs

    def test_config_with_no_entries_is_rejected(self) -> None:
        with pytest.raises(AglScopeError):
            resolve_entry("import std/config\n\n@config()\nprogram def main() -> unit = ()\n")

    def test_a_positional_argument_is_rejected(self) -> None:
        with pytest.raises(AglScopeError):
            resolve_entry("import std/config\n\n@config(true)\nprogram def main() -> unit = ()\n")

    def test_repeated_config_is_rejected(self) -> None:
        with pytest.raises(AglScopeError):
            resolve_entry(
                "import std/config\n\n"
                "@config(config::trace = true)\n@config(config::trace = false)\n"
                "program def main() -> unit = ()\n"
            )

    def test_config_on_a_plain_function_is_rejected(self) -> None:
        with pytest.raises(AglScopeError):
            resolve_entry(
                "import std/config\n\n@config(config::trace = true)\ndef helper() -> unit = ()\n"
            )


class TestTestRecognition:
    """``@test`` and ``@cases``, filed into ``tests`` keyed by the function."""

    def test_a_test_maps_to_its_case_expression(self) -> None:
        resolution = resolve_entry(
            "@test\ndef plain() -> unit = ()\n\n"
            "@test\n@cases([1, 2])\ndef table(n: int) -> unit = ()\n\n"
            "def helper() -> unit = ()\n"
        )

        plain = _program(resolution, "plain")
        table = _program(resolution, "table")
        (cases,) = table.attributes[1].args
        assert resolution.attributes.tests == {plain.node_id: None, table.node_id: cases}

    def test_a_scoped_test_is_recorded_beside_other_attributes(self) -> None:
        resolution = resolve_entry(
            "scope Tools\n"
            "\n"
            '  @test\n  @doc("d")\n  @allow("tab-indentation")\n  @exempts("unquoted-exec-hole")\n'
            "  def check() -> unit = ()\n"
            "end Tools\n"
        )

        check = _program(resolution, "check")
        assert resolution.attributes.tests == {check.node_id: None}
        assert resolution.attributes.docs[check.node_id] == "d"

    def test_cases_read_the_names_of_the_declaring_scope(self) -> None:
        resolution = resolve_entry(
            "let outer = 1\n"
            "\n"
            "scope Tools\n"
            "  let inner = 2\n"
            "\n"
            "  @test\n  @cases([outer, inner])\n  def check(n: int) -> unit = ()\n"
            "end Tools\n"
        )

        check = _program(resolution, "check")
        cases = resolution.attributes.tests[check.node_id]
        assert cases is not None
        references: list[VarRef] = []
        walk(cases, lambda node: references.append(node) if isinstance(node, VarRef) else None)
        assert [resolution.resolution[ref.node_id].name for ref in references] == [
            "outer",
            "inner",
        ]

    @pytest.mark.parametrize("name", ["missing", "n"])
    def test_cases_cannot_read_an_undefined_name_or_the_parameters(self, name: str) -> None:
        with pytest.raises(AglScopeError) as raised:
            resolve_entry(f"@test\n@cases([{name}])\ndef check(n: int) -> unit = ()\n")

        assert raised.value.span is not None
        assert raised.value.span.start_line == 2

    def test_param_on_a_test_parameter_is_rejected_at_the_marker(self) -> None:
        source = "@test\n@cases([1])\ndef check(@param n: int = 1) -> unit = ()\n"

        with pytest.raises(AglScopeError) as raised:
            resolve_entry(source)

        assert raised.value.span is not None
        assert span_text(source, raised.value.span) == "@param"

    def test_allow_regions_of_a_module_with_tests_need_no_resolution(self) -> None:
        source = '@test\n@allow("tab-indentation")\ndef check() -> unit = ()\n'
        program, _ = parse_program_seeded(source, start_id=0)

        regions = module_allow_regions(program, source_text=source)

        assert [region.names for region in regions] == [frozenset({"tab-indentation"})]

    @pytest.mark.parametrize(
        ("prefix", "declaration", "rejected"),
        [
            ("@cases(missing)\n", "program def check() -> unit = ()\n", "@cases"),
            ("@cases(missing)\n", "def check(n: int) -> unit = ()\n", "@cases"),
            (
                "record Box\n  x: int\n\n@test\n@cases(missing)\n",
                "def Box::check(self) -> unit = ()\n",
                "@test",
            ),
            ("@test\n@cases([1], missing)\n", "def check(n: int) -> unit = ()\n", "@cases"),
        ],
        ids=["program", "without-test", "method", "two-arguments"],
    )
    def test_invalid_cases_are_reported_before_their_names(
        self, prefix: str, declaration: str, rejected: str
    ) -> None:
        source = prefix + declaration

        with pytest.raises(AglScopeError) as raised:
            resolve_entry(source)

        assert raised.value.span is not None
        assert source[raised.value.span.start_offset :].startswith(rejected)

    def test_cases_may_apply_the_operators_of_their_module(self) -> None:
        resolution = resolve_entry(
            "infixl <+> at 20\n\n"
            "def <+>(a: int, b: int) -> int = a\n\n"
            "@test\n@cases([1 <+> 2 <+> 3])\ndef check(n: int) -> unit = ()\n"
        )

        cases = resolution.attributes.tests[_program(resolution, "check").node_id]
        assert isinstance(cases, ArrayLit)
        (applied,) = cases.elements
        assert isinstance(applied, Call)
