"""Contract tests for the built-in AgL attribute catalog.

The catalog is pure data: it names every built-in attribute, the declaration
kinds each one may sit on, the shape of its arguments, whether it may repeat,
and which attributes it excludes. Recognition itself lives in the scope pass,
so these tests pin the data rather than any validation behaviour.
"""

from __future__ import annotations

import dataclasses
import operator

import pytest

from agnette.agl.attributes import (
    BUILTIN_ATTRIBUTES,
    CONFIG_ATTRIBUTE,
    INHERIT_ATTRIBUTE,
    PARAM_ATTRIBUTE,
    AttributeArguments,
    AttributeSpec,
    AttributeTarget,
)
from agnette.agl.warnings import EXEMPTABLE_WARNINGS, WARNING_CATALOG

ZONE_ATTRIBUTES = ("arg-pos", "arg-std", "arg-named")
OPTION_ATTRIBUTES = ("opt-short", "opt-name", "opt-env", "opt-metavar", "opt-hidden")
COMMAND_ATTRIBUTE = "command"


class TestCatalogContents:
    def test_every_builtin_attribute_is_listed(self) -> None:
        assert set(BUILTIN_ATTRIBUTES) == {
            *ZONE_ATTRIBUTES,
            *OPTION_ATTRIBUTES,
            COMMAND_ATTRIBUTE,
            "extern-name",
            PARAM_ATTRIBUTE,
            CONFIG_ATTRIBUTE,
            "doc",
            "name",
            "json-name",
            "allow",
            "exempts",
            "inherit",
            "shell-quoted",
            "opaque",
        }

    def test_opaque_sits_on_records_without_arguments(self) -> None:
        spec = BUILTIN_ATTRIBUTES["opaque"]
        assert spec.targets == {AttributeTarget.RECORD}
        assert spec.arguments is AttributeArguments.NONE

    @pytest.mark.parametrize("name", ["name", "json-name"])
    def test_external_name_attributes_sit_on_fields_members_and_records(self, name: str) -> None:
        spec = BUILTIN_ATTRIBUTES[name]
        assert spec.targets == {
            AttributeTarget.FIELD,
            AttributeTarget.ENUM_MEMBER,
            AttributeTarget.RECORD,
        }
        expected = AttributeArguments.TEXT_LIST if name == "name" else AttributeArguments.ONE_TEXT
        assert spec.arguments is expected

    def test_specs_are_keyed_by_their_own_name(self) -> None:
        assert all(name == spec.name for name, spec in BUILTIN_ATTRIBUTES.items())

    def test_specs_are_frozen_and_hashable(self) -> None:
        spec = BUILTIN_ATTRIBUTES["doc"]
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(spec, "name", "other")
        assert hash(spec) == hash(BUILTIN_ATTRIBUTES["doc"])

    def test_the_catalog_is_read_only(self) -> None:
        with pytest.raises(TypeError):
            operator.setitem(BUILTIN_ATTRIBUTES, "doc", BUILTIN_ATTRIBUTES["arg-pos"])


class TestZoneAttributes:
    @pytest.mark.parametrize("name", ZONE_ATTRIBUTES)
    def test_zone_attributes_take_no_arguments(self, name: str) -> None:
        assert BUILTIN_ATTRIBUTES[name].arguments is AttributeArguments.NONE

    @pytest.mark.parametrize("name", ZONE_ATTRIBUTES)
    def test_zone_attributes_sit_on_entries_and_their_owners(self, name: str) -> None:
        assert BUILTIN_ATTRIBUTES[name].targets == frozenset(
            {
                AttributeTarget.PARAMETER,
                AttributeTarget.PROGRAM_PARAMETER,
                AttributeTarget.PARAM_PARAMETER,
                AttributeTarget.FIELD,
                AttributeTarget.FUNCTION,
                AttributeTarget.PROGRAM,
                AttributeTarget.EXTERN,
                AttributeTarget.BUILTIN_FUNCTION,
                AttributeTarget.RECORD,
                AttributeTarget.EXCEPTION,
                AttributeTarget.ENUM_MEMBER,
                AttributeTarget.TRAIT_MEMBER,
            }
        )

    @pytest.mark.parametrize("name", ZONE_ATTRIBUTES)
    def test_each_zone_attribute_excludes_the_other_two(self, name: str) -> None:
        assert set(BUILTIN_ATTRIBUTES[name].conflicts) == {
            other for other in ZONE_ATTRIBUTES if other != name
        }


class TestExternAndOptionAttributes:
    def test_extern_name_takes_one_text_on_externs_only(self) -> None:
        spec = BUILTIN_ATTRIBUTES["extern-name"]
        assert spec.targets == frozenset({AttributeTarget.EXTERN})
        assert spec.arguments is AttributeArguments.ONE_TEXT

    @pytest.mark.parametrize("name", OPTION_ATTRIBUTES)
    def test_option_attributes_sit_on_host_facing_parameters(self, name: str) -> None:
        assert BUILTIN_ATTRIBUTES[name].targets == frozenset(
            {
                AttributeTarget.PROGRAM_PARAMETER,
                AttributeTarget.PARAM_BINDING,
                AttributeTarget.PARAM_PARAMETER,
            }
        )

    @pytest.mark.parametrize("name", ("opt-short", "opt-name", "opt-env", "opt-metavar"))
    def test_valued_option_attributes_take_one_text(self, name: str) -> None:
        expected = (
            AttributeArguments.ONE_TEXT if name == "opt-metavar" else AttributeArguments.TEXT_LIST
        )
        assert BUILTIN_ATTRIBUTES[name].arguments is expected

    def test_opt_hidden_is_a_bare_marker(self) -> None:
        assert BUILTIN_ATTRIBUTES["opt-hidden"].arguments is AttributeArguments.NONE

    def test_no_builtin_attribute_conflicts_outside_the_zone_family(self) -> None:
        for name, spec in BUILTIN_ATTRIBUTES.items():
            if name not in ZONE_ATTRIBUTES:
                assert spec.conflicts == ()


class TestParamAttribute:
    def test_param_is_a_bare_marker_on_bindings_and_def_parameters(self) -> None:
        spec = BUILTIN_ATTRIBUTES[PARAM_ATTRIBUTE]

        assert spec.targets == frozenset(
            {AttributeTarget.PARAM_BINDING, AttributeTarget.PARAM_PARAMETER}
        )
        assert spec.arguments is AttributeArguments.NONE


class TestInheritAttribute:
    def test_inherit_takes_a_text_list_on_host_facing_parameters(self) -> None:
        spec = BUILTIN_ATTRIBUTES[INHERIT_ATTRIBUTE]

        assert spec.targets == frozenset(
            {
                AttributeTarget.PROGRAM_PARAMETER,
                AttributeTarget.PARAM_BINDING,
                AttributeTarget.PARAM_PARAMETER,
            }
        )
        assert spec.arguments is AttributeArguments.TEXT_LIST
        assert spec.pattern is not None


class TestConfigAttribute:
    def test_config_takes_keyed_entries_on_programs_only(self) -> None:
        spec = BUILTIN_ATTRIBUTES[CONFIG_ATTRIBUTE]

        assert spec.targets == frozenset({AttributeTarget.PROGRAM})
        assert spec.arguments is AttributeArguments.KEYED_ENTRIES
        assert spec.conflicts == ()


class TestCommandAttribute:
    """The attribute registering a program as a package command."""

    def test_the_command_attribute_sits_on_programs_only(self) -> None:
        spec = BUILTIN_ATTRIBUTES[COMMAND_ATTRIBUTE]
        assert spec.targets == frozenset({AttributeTarget.PROGRAM})

    def test_the_command_attribute_takes_text_list(self) -> None:
        spec = BUILTIN_ATTRIBUTES[COMMAND_ATTRIBUTE]
        assert spec.arguments is AttributeArguments.TEXT_LIST


class TestDocAttribute:
    def test_doc_takes_one_text_on_every_target(self) -> None:
        spec = BUILTIN_ATTRIBUTES["doc"]
        assert spec.arguments is AttributeArguments.ONE_TEXT
        assert spec.targets == frozenset(AttributeTarget)

    @pytest.mark.parametrize("target", [AttributeTarget.MODULE, AttributeTarget.SCOPE_REGION])
    def test_only_doc_and_allow_admit_the_inner_targets(self, target: AttributeTarget) -> None:
        admitting = {name for name, spec in BUILTIN_ATTRIBUTES.items() if target in spec.targets}
        assert admitting == {"doc", "allow"}


class TestWarningAttributes:
    def test_allow_takes_a_text_list_on_every_target(self) -> None:
        spec = BUILTIN_ATTRIBUTES["allow"]
        assert spec.arguments is AttributeArguments.TEXT_LIST
        assert spec.targets == frozenset(AttributeTarget)

    def test_exempts_takes_a_text_list_on_every_def_form_and_trait_member(self) -> None:
        spec = BUILTIN_ATTRIBUTES["exempts"]
        assert spec.arguments is AttributeArguments.TEXT_LIST
        assert spec.targets == frozenset(
            {
                AttributeTarget.FUNCTION,
                AttributeTarget.PROGRAM,
                AttributeTarget.EXTERN,
                AttributeTarget.BUILTIN_FUNCTION,
                AttributeTarget.TRAIT_MEMBER,
            }
        )

    def test_shell_quoted_is_a_bare_marker_on_every_def_form_and_trait_member(self) -> None:
        spec = BUILTIN_ATTRIBUTES["shell-quoted"]
        assert spec.arguments is AttributeArguments.NONE
        assert spec.targets == BUILTIN_ATTRIBUTES["exempts"].targets

    def test_the_lists_name_warnings_from_the_catalog(self) -> None:
        allow, exempts = BUILTIN_ATTRIBUTES["allow"], BUILTIN_ATTRIBUTES["exempts"]
        assert allow.known == exempts.known == frozenset(WARNING_CATALOG)
        assert allow.admitted == frozenset(WARNING_CATALOG)
        assert exempts.admitted == EXEMPTABLE_WARNINGS
        assert allow.element == exempts.element == "warning"


class TestSpecDefaults:
    def test_a_spec_defaults_to_an_unconstrained_argument_without_conflicts(self) -> None:
        spec = AttributeSpec(
            name="example",
            targets=frozenset({AttributeTarget.RECORD}),
            arguments=AttributeArguments.NONE,
        )
        assert spec.conflicts == ()
        assert spec.pattern is None
        assert spec.expected is None
        assert (spec.element, spec.known, spec.admitted) == ("name", None, None)
