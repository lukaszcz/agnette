"""Acceptance tests for value-driven AgL ``AgentSandbox``/``Sandbox`` decoding."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agent.spec import PermissionMode
from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS, BuiltinNominals
from agnette.agl.runtime.sandbox_values import (
    Disabled,
    Native,
    Sandboxed,
    agent_sandbox_value,
    decode_agent_sandbox,
    decode_exec_sandbox,
    decode_sandbox_record,
    permission_mode_and_limits,
    sandbox_limits_value,
    sandbox_mode_from_permission,
)
from agnette.agl.semantics.values import BoolValue, RecordValue, TextValue
from agnette.sandbox.request import Default, SandboxLimits


def _member(nominals: BuiltinNominals, enum_name: str, member_name: str) -> RecordValue:
    return RecordValue(nominal=nominals.resolve_standard_member(enum_name, member_name), fields={})


def _optional_default(nominals: BuiltinNominals) -> RecordValue:
    return _member(nominals, "Optional", "Default")


def _option_none(nominals: BuiltinNominals) -> RecordValue:
    return _member(nominals, "Option", "None")


def _option_some_text(nominals: BuiltinNominals, value: str) -> RecordValue:
    return RecordValue(
        nominal=nominals.resolve_standard_member("Option", "Some"),
        fields={"value": TextValue(value)},
    )


def _sandbox_record(
    nominals: BuiltinNominals,
    *,
    memory: RecordValue,
    swap: RecordValue,
    settings: RecordValue,
    patch: bool,
) -> RecordValue:
    return RecordValue(
        nominal=nominals.resolve("Sandbox"),
        fields={"memory": memory, "swap": swap, "settings": settings, "patch": BoolValue(patch)},
    )


def _all_default_sandbox_record(nominals: BuiltinNominals) -> RecordValue:
    return _sandbox_record(
        nominals,
        memory=_optional_default(nominals),
        swap=_optional_default(nominals),
        settings=_option_none(nominals),
        patch=True,
    )


class TestDecodeAgentSandbox:
    def test_disabled_decodes_to_the_disabled_case(self) -> None:
        value = _member(NO_BUILTIN_DECLARATIONS, "AgentSandbox", "Disabled")

        mode = decode_agent_sandbox(value, NO_BUILTIN_DECLARATIONS)

        assert mode == Disabled()

    def test_native_decodes_to_the_native_case(self) -> None:
        value = _member(NO_BUILTIN_DECLARATIONS, "AgentSandbox", "Native")

        mode = decode_agent_sandbox(value, NO_BUILTIN_DECLARATIONS)

        assert mode == Native()

    def test_sandbox_member_decodes_to_the_sandboxed_case_with_its_limits(self) -> None:
        value = _all_default_sandbox_record(NO_BUILTIN_DECLARATIONS)

        mode = decode_agent_sandbox(value, NO_BUILTIN_DECLARATIONS)

        assert mode == Sandboxed(SandboxLimits())

    def test_member_resolution_is_by_nominal_identity_not_field_shape(self) -> None:
        """A record with the ``Sandbox`` record's exact field shape, but a
        different (fresh) identity, must not decode as the ``Sandbox`` member:
        member resolution goes through nominal identity, never by
        string/shape-matching the value itself."""
        from agnette.agl.ir.ids import NominalId

        impostor = RecordValue(
            nominal=NominalId(-999_999),
            fields={
                "memory": _optional_default(NO_BUILTIN_DECLARATIONS),
                "swap": _optional_default(NO_BUILTIN_DECLARATIONS),
                "settings": _option_none(NO_BUILTIN_DECLARATIONS),
                "patch": BoolValue(True),
            },
        )

        with pytest.raises(ValueError):
            decode_agent_sandbox(impostor, NO_BUILTIN_DECLARATIONS)


class TestDecodeSandboxRecord:
    def test_an_unrecognized_limit_member_is_rejected(self) -> None:
        """A ``memory``/``swap`` field carrying a record that is neither
        ``Default``, ``None``, nor ``Some`` cannot be decoded -- identity
        resolution, not field shape, drives every member match here too."""
        from agnette.agl.ir.ids import NominalId

        impostor = RecordValue(nominal=NominalId(-999_999), fields={})
        record = _sandbox_record(
            NO_BUILTIN_DECLARATIONS,
            memory=impostor,
            swap=_optional_default(NO_BUILTIN_DECLARATIONS),
            settings=_option_none(NO_BUILTIN_DECLARATIONS),
            patch=True,
        )

        with pytest.raises(ValueError):
            decode_sandbox_record(record, NO_BUILTIN_DECLARATIONS)

    def test_all_defaults_decode_to_the_all_defaults_limits(self) -> None:
        record = _all_default_sandbox_record(NO_BUILTIN_DECLARATIONS)

        limits = decode_sandbox_record(record, NO_BUILTIN_DECLARATIONS)

        assert limits == SandboxLimits(memory=Default, swap=Default, settings_file=None, patch=True)

    def test_explicit_memory_and_swap_text_decode_verbatim(self) -> None:
        record = _sandbox_record(
            NO_BUILTIN_DECLARATIONS,
            memory=RecordValue(
                nominal=NO_BUILTIN_DECLARATIONS.resolve_standard_member("Optional", "Some"),
                fields={"value": TextValue("8G")},
            ),
            swap=RecordValue(
                nominal=NO_BUILTIN_DECLARATIONS.resolve_standard_member("Optional", "Some"),
                fields={"value": TextValue("1G")},
            ),
            settings=_option_none(NO_BUILTIN_DECLARATIONS),
            patch=True,
        )

        limits = decode_sandbox_record(record, NO_BUILTIN_DECLARATIONS)

        assert limits.memory == "8G"
        assert limits.swap == "1G"

    def test_none_memory_and_swap_decode_to_unlimited(self) -> None:
        record = _sandbox_record(
            NO_BUILTIN_DECLARATIONS,
            memory=RecordValue(
                nominal=NO_BUILTIN_DECLARATIONS.resolve_standard_member("Optional", "None"),
                fields={},
            ),
            swap=RecordValue(
                nominal=NO_BUILTIN_DECLARATIONS.resolve_standard_member("Optional", "None"),
                fields={},
            ),
            settings=_option_none(NO_BUILTIN_DECLARATIONS),
            patch=True,
        )

        limits = decode_sandbox_record(record, NO_BUILTIN_DECLARATIONS)

        assert limits.memory is None
        assert limits.swap is None

    def test_settings_file_some_decodes_to_a_path(self) -> None:
        record = _sandbox_record(
            NO_BUILTIN_DECLARATIONS,
            memory=_optional_default(NO_BUILTIN_DECLARATIONS),
            swap=_optional_default(NO_BUILTIN_DECLARATIONS),
            settings=_option_some_text(NO_BUILTIN_DECLARATIONS, "/etc/sandbox.toml"),
            patch=False,
        )

        limits = decode_sandbox_record(record, NO_BUILTIN_DECLARATIONS)

        assert limits.settings_file == Path("/etc/sandbox.toml")
        assert limits.patch is False


class TestDecodeExecSandbox:
    def test_option_none_runs_without_a_sandbox(self) -> None:
        assert (
            decode_exec_sandbox(_option_none(NO_BUILTIN_DECLARATIONS), NO_BUILTIN_DECLARATIONS)
            is None
        )

    def test_option_some_decodes_its_sandbox_record(self) -> None:
        record = _sandbox_record(
            NO_BUILTIN_DECLARATIONS,
            memory=_optional_default(NO_BUILTIN_DECLARATIONS),
            swap=_member(NO_BUILTIN_DECLARATIONS, "Optional", "None"),
            settings=_option_none(NO_BUILTIN_DECLARATIONS),
            patch=False,
        )
        some = RecordValue(
            nominal=NO_BUILTIN_DECLARATIONS.resolve_standard_member("Option", "Some"),
            fields={"value": record},
        )

        limits = decode_exec_sandbox(some, NO_BUILTIN_DECLARATIONS)

        assert limits == SandboxLimits(memory=Default, swap=None, settings_file=None, patch=False)


class TestPermissionModeAndLimits:
    """The union -> host-pair conversion: the one shared boundary helper."""

    def test_disabled_has_no_permission_mode_and_no_limits(self) -> None:
        assert permission_mode_and_limits(Disabled()) == (PermissionMode.NONE, None)

    def test_native_has_native_permission_mode_and_no_limits(self) -> None:
        assert permission_mode_and_limits(Native()) == (PermissionMode.NATIVE, None)

    def test_sandboxed_has_unrestricted_permission_mode_and_its_limits(self) -> None:
        limits = SandboxLimits(memory="8G")
        assert permission_mode_and_limits(Sandboxed(limits)) == (
            PermissionMode.UNRESTRICTED,
            limits,
        )


class TestSandboxModeFromPermission:
    """The host-pair -> union reconstruction used to read a session's mode back."""

    def test_none_permission_mode_rebuilds_disabled(self) -> None:
        assert sandbox_mode_from_permission(PermissionMode.NONE, None) == Disabled()

    def test_native_permission_mode_rebuilds_native(self) -> None:
        assert sandbox_mode_from_permission(PermissionMode.NATIVE, None) == Native()

    def test_unrestricted_permission_mode_rebuilds_sandboxed_with_its_limits(self) -> None:
        limits = SandboxLimits(swap="1G")
        assert sandbox_mode_from_permission(PermissionMode.UNRESTRICTED, limits) == Sandboxed(
            limits
        )

    def test_unrestricted_permission_mode_without_limits_is_rejected(self) -> None:
        """A pair this module never produces (``UNRESTRICTED`` with no limits)
        is rejected rather than silently patched with fabricated limits."""
        with pytest.raises(ValueError):
            sandbox_mode_from_permission(PermissionMode.UNRESTRICTED, None)


class TestAgentSandboxValue:
    """The union -> AgL value encoder: the exact inverse of ``decode_agent_sandbox``."""

    def test_disabled_encodes_to_the_disabled_member(self) -> None:
        value = agent_sandbox_value(Disabled(), NO_BUILTIN_DECLARATIONS)
        assert value.nominal == NO_BUILTIN_DECLARATIONS.resolve_standard_member(
            "AgentSandbox", "Disabled"
        )
        assert value.fields == {}

    def test_native_encodes_to_the_native_member(self) -> None:
        value = agent_sandbox_value(Native(), NO_BUILTIN_DECLARATIONS)
        assert value.nominal == NO_BUILTIN_DECLARATIONS.resolve_standard_member(
            "AgentSandbox", "Native"
        )
        assert value.fields == {}

    def test_sandboxed_encodes_to_a_sandbox_record_carrying_its_limits(self) -> None:
        limits = SandboxLimits(memory="8G", swap=None, settings_file=Path("/etc/s.toml"))
        value = agent_sandbox_value(Sandboxed(limits), NO_BUILTIN_DECLARATIONS)
        assert value.nominal == NO_BUILTIN_DECLARATIONS.resolve("Sandbox")
        assert decode_sandbox_record(value, NO_BUILTIN_DECLARATIONS) == limits

    def test_round_trips_every_decoded_case_back_to_an_equal_value(self) -> None:
        for value in (
            _member(NO_BUILTIN_DECLARATIONS, "AgentSandbox", "Disabled"),
            _member(NO_BUILTIN_DECLARATIONS, "AgentSandbox", "Native"),
            _all_default_sandbox_record(NO_BUILTIN_DECLARATIONS),
        ):
            mode = decode_agent_sandbox(value, NO_BUILTIN_DECLARATIONS)
            re_encoded = agent_sandbox_value(mode, NO_BUILTIN_DECLARATIONS)
            assert re_encoded.nominal == value.nominal
            assert re_encoded == value


class TestSandboxLimitsValue:
    def test_all_defaults_round_trip(self) -> None:
        limits = SandboxLimits()
        value = sandbox_limits_value(limits, NO_BUILTIN_DECLARATIONS)
        assert decode_sandbox_record(value, NO_BUILTIN_DECLARATIONS) == limits

    def test_explicit_fields_round_trip(self) -> None:
        limits = SandboxLimits(
            memory="8G", swap=None, settings_file=Path("/etc/sandbox.toml"), patch=False
        )
        value = sandbox_limits_value(limits, NO_BUILTIN_DECLARATIONS)
        assert decode_sandbox_record(value, NO_BUILTIN_DECLARATIONS) == limits

    def test_a_non_canonical_settings_path_round_trips_to_its_normalized_spelling(self) -> None:
        """See ``_decode_settings_file``: normalizes rather than round-tripping verbatim."""
        for original, normalized in (("./conf/", "conf"), ("a/b/", "a/b")):
            record = _sandbox_record(
                NO_BUILTIN_DECLARATIONS,
                memory=_optional_default(NO_BUILTIN_DECLARATIONS),
                swap=_optional_default(NO_BUILTIN_DECLARATIONS),
                settings=_option_some_text(NO_BUILTIN_DECLARATIONS, original),
                patch=True,
            )

            limits = decode_sandbox_record(record, NO_BUILTIN_DECLARATIONS)
            assert limits.settings_file == Path(normalized)

            re_encoded = sandbox_limits_value(limits, NO_BUILTIN_DECLARATIONS)
            settings_field = re_encoded.fields["settings"]
            assert isinstance(settings_field, RecordValue)
            text_field = settings_field.fields["value"]
            assert isinstance(text_field, TextValue)
            assert text_field.value == normalized
