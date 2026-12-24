"""Ranking and decoding of the engine settings an AgL host seeds.

``resolve_host_params`` picks each setting's winning source, decodes only that value and
records its tier; ``trace_decision`` reads the derived ``trace`` setting off
those tiers.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from agnette.agl.diagnostics import Diagnostic, configured_diagnostics
from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS
from agnette.agl.ir.static_keys import StaticBindingKey, static_binding_key
from agnette.agl.modules.ids import STD_CONFIG_ID
from agnette.agl.modules.roots import RootSet
from agnette.agl.runtime.arguments import OptionSome, ParamTier, option_none_raw
from agnette.agl.runtime.engine_config import (
    EngineSettings,
    decode_engine_raw,
    engine_setting_decoder,
    split_engine_values,
    timeout_seconds,
    timeout_value,
    validate_engine_value,
)
from agnette.agl.runtime.option import none_value, some_value
from agnette.agl.runtime.param_resolution import resolve_host_params
from agnette.agl.semantics.values import BoolValue, DecimalValue, TextValue, Value
from agnette.agl.standard_decoders import StandardEngineDecoders
from agnette.agl.type_schema import engine_setting_decoders
from agnette.agm.cli_support.engine_seeds import (
    engine_seed_values,
    parse_engine_flags,
    trace_decision,
)
from agnette.config.engine_keys import ENGINE_KEY_NAMES
from agnette.core.log import TraceDecision
from agnette.core.origin import ValueOrigin
from agnette.host_params.config import programless_engine_values
from tests._agl_helpers import host_values, prepare_inline_code
from tests._config_helpers import MEMORY_ANCHOR, memory_config

_Tiers = list[tuple[ParamTier, dict[str, object]]]


def _key(name: str) -> StaticBindingKey:
    return static_binding_key(STD_CONFIG_ID, (), name)


def _resolve(tiers: _Tiers) -> tuple[EngineSettings, list[Diagnostic], list[Diagnostic]]:
    """Resolve raw values given by setting name; return the settings, then the configured and
    the usage failures."""
    decoded = resolve_host_params(
        {tier: host_values({_key(n): raw for n, raw in values.items()}) for tier, values in tiers},
        engine_setting_decoder(engine_setting_decoders({})),
    )
    return (
        decoded.engine,
        configured_diagnostics(decoded.diagnostics, decoded.usage_diagnostics),
        list(decoded.usage_diagnostics),
    )


class TestWinningTier:
    def test_each_setting_takes_its_highest_tier_and_reports_its_rank(self) -> None:
        settings, configured, usage = _resolve(
            [
                (ParamTier.DECLARED, {"strict-json": False, "trace": False}),
                (ParamTier.INHERITED, {"strict-json": True}),
                (ParamTier.CONFIGURED, {"trace": True}),
                (ParamTier.SUPPLIED, {"debug": True}),
            ]
        )

        assert settings.values == {
            "strict-json": BoolValue(True),
            "trace": BoolValue(True),
            "debug": BoolValue(True),
        }
        assert settings.ranks == {
            "strict-json": ParamTier.INHERITED,
            "trace": ParamTier.CONFIGURED,
            "debug": ParamTier.SUPPLIED,
        }
        assert usage == configured == []

    def test_a_setting_no_tier_sets_is_absent(self) -> None:
        settings, _, _ = _resolve([(ParamTier.DECLARED, {})])

        assert settings == EngineSettings({}, {})


class TestOptionTextSettings:
    def test_a_supplied_blank_value_is_a_usage_failure(self) -> None:
        settings, configured, usage = _resolve([(ParamTier.SUPPLIED, {"timeout": OptionSome("")})])

        assert settings == EngineSettings({}, {})
        assert len(usage) == 1
        assert configured == []

    def test_a_none_envelope_unsets_a_lower_tier(self) -> None:
        settings, configured, usage = _resolve(
            [
                (ParamTier.DECLARED, {"timeout": OptionSome("1s")}),
                (ParamTier.SUPPLIED, {"timeout": option_none_raw()}),
            ]
        )

        assert settings.ranks == {"timeout": ParamTier.SUPPLIED}
        assert usage == configured == []

    def test_a_configured_none_envelope_masks_a_lower_tier_and_records_its_rank(self) -> None:
        settings, configured, usage = _resolve(
            [
                (ParamTier.DECLARED, {"timeout": OptionSome("1s")}),
                (ParamTier.CONFIGURED, {"timeout": option_none_raw()}),
            ]
        )

        assert settings.ranks == {"timeout": ParamTier.CONFIGURED}
        assert usage == configured == []


class TestFailures:
    def test_failures_split_by_whether_the_command_line_supplied_the_value(self) -> None:
        settings, configured, usage = _resolve(
            [
                (ParamTier.DECLARED, {"timeout": OptionSome("forever")}),
                (ParamTier.SUPPLIED, {"strict-json": "maybe"}),
            ]
        )

        assert settings == EngineSettings({}, {})
        assert len(usage) == 1
        assert len(configured) == 1


class TestValidateEngineValue:
    @pytest.mark.parametrize("text", ["forever", "0s"])
    def test_an_invalid_timeout_is_rejected_by_its_reason_alone(self, text: str) -> None:
        """The caller names the setting, so the reason does not."""
        value = some_value(TextValue(text), nominals=NO_BUILTIN_DECLARATIONS)

        with pytest.raises(ValueError) as raised:
            validate_engine_value("timeout", value)

        assert "timeout" not in str(raised.value)
        assert repr(text) in str(raised.value)


class TestTimeoutSeconds:
    """The one reading of an ``Option[text]`` timeout value into seconds."""

    def test_an_absent_or_none_value_is_no_timeout(self) -> None:
        assert timeout_seconds(None) is None
        assert timeout_seconds(none_value(nominals=NO_BUILTIN_DECLARATIONS)) is None

    def test_a_duration_is_read_in_seconds(self) -> None:
        value = some_value(DecimalValue(Decimal("300")), nominals=NO_BUILTIN_DECLARATIONS)

        assert timeout_seconds(value) == 300.0

    def test_seconds_round_trip_through_the_setting_value(self) -> None:
        assert timeout_seconds(timeout_value(1.5)) == 1.5

    def test_seconds_that_are_no_positive_duration_are_rejected(self) -> None:
        value = some_value(DecimalValue(Decimal(0)), nominals=NO_BUILTIN_DECLARATIONS)

        with pytest.raises(ValueError):
            timeout_seconds(value)


class TestSplitEngineValues:
    def test_engine_values_are_separated_from_the_rest(self) -> None:
        from agnette.agl.ir.static_keys import FunctionParamKey
        from agnette.agl.modules.ids import ModuleId

        other = FunctionParamKey(ModuleId.from_path("m"), (), "f", "x")
        others, engine = split_engine_values({_key("timeout"): 1, other: 2})

        assert others == {other: 2}
        assert {key[2]: value for key, value in engine.items()} == {"timeout": 1}


def _settings(values: dict[str, Value], ranks: dict[str, ParamTier]) -> EngineSettings:
    return EngineSettings(values, ranks)


class TestTraceDecision:
    def test_unconfigured_tracing_is_off_and_seeds_nothing(self) -> None:
        settings = _settings({}, {})

        assert trace_decision(settings) == TraceDecision(enabled=False, explicit_path=None)
        assert "trace" not in engine_seed_values(settings)

    def test_debug_turns_tracing_on(self) -> None:
        settings = _settings({"debug": BoolValue(True)}, {"debug": ParamTier.DECLARED})

        assert trace_decision(settings).enabled
        assert engine_seed_values(settings)["trace"] == BoolValue(True)

    def test_a_supplied_trace_decides_alone(self) -> None:
        settings = _settings(
            {"trace": BoolValue(False), "debug": BoolValue(True)},
            {"trace": ParamTier.SUPPLIED, "debug": ParamTier.SUPPLIED},
        )

        assert not trace_decision(settings).enabled

    def test_a_supplied_trace_file_enables_tracing_over_a_configured_trace_false(self) -> None:
        settings, _, _ = _resolve(
            [
                (ParamTier.CONFIGURED, {"trace": False}),
                (ParamTier.SUPPLIED, {"trace-file": OptionSome("/logs/out.jsonl")}),
            ]
        )

        assert trace_decision(settings) == TraceDecision(
            enabled=True, explicit_path="/logs/out.jsonl"
        )

    def test_a_configured_trace_file_enables_tracing_beneath_a_trace_false(self) -> None:
        settings, _, _ = _resolve(
            [
                (ParamTier.DECLARED, {"trace-file": OptionSome("/logs/t.jsonl")}),
                (ParamTier.CONFIGURED, {"trace": False}),
            ]
        )

        assert trace_decision(settings) == TraceDecision(
            enabled=True, explicit_path="/logs/t.jsonl"
        )

    def test_a_configured_trace_false_alone_keeps_tracing_off(self) -> None:
        settings, _, _ = _resolve([(ParamTier.CONFIGURED, {"trace": False})])

        assert trace_decision(settings) == TraceDecision(enabled=False, explicit_path=None)

    def test_a_none_trace_file_counts_as_a_configured_trace_setting(self) -> None:
        settings, _, _ = _resolve(
            [
                (ParamTier.DECLARED, {"debug": True}),
                (ParamTier.CONFIGURED, {"trace-file": option_none_raw()}),
            ]
        )

        assert trace_decision(settings) == TraceDecision(enabled=False, explicit_path=None)


@pytest.mark.parametrize(
    "tiers",
    [
        [],
        [(ParamTier.DECLARED, {"debug": True})],
        [(ParamTier.DECLARED, {"trace": True})],
        [(ParamTier.CONFIGURED, {"trace": False}), (ParamTier.DECLARED, {"debug": True})],
        [(ParamTier.DECLARED, {"trace-file": OptionSome("/logs/t.jsonl")})],
        [(ParamTier.CONFIGURED, {"trace-file": option_none_raw()})],
        [
            (ParamTier.CONFIGURED, {"trace-file": OptionSome("/logs/t.jsonl")}),
            (ParamTier.SUPPLIED, {"trace": False}),
        ],
        [
            (ParamTier.DECLARED, {"trace": True}),
            (ParamTier.SUPPLIED, {"trace-file": option_none_raw()}),
        ],
    ],
)
def test_the_seeded_trace_always_agrees_with_the_trace_decision(tiers: _Tiers) -> None:
    settings, _, _ = _resolve(tiers)

    assert trace_decision(settings).enabled == (
        engine_seed_values(settings).get("trace") == BoolValue(True)
    )


def test_a_programless_host_pairs_the_exec_table_with_its_flags() -> None:
    config = memory_config({"exec": {"timeout": "30s"}})
    engine = programless_engine_values(config, parse_engine_flags(["--debug"]))

    settings, diagnostics, usage = engine.resolve(engine_setting_decoders({}), ENGINE_KEY_NAMES)

    assert (diagnostics, usage) == ((), ())
    assert settings.ranks == {"timeout": ParamTier.DECLARED, "debug": ParamTier.SUPPLIED}
    assert {item.origin for item in engine.declared.values()} == {
        ValueOrigin.config(
            f"configuration key exec.timeout in {MEMORY_ANCHOR.config_dir / 'config.toml'}",
            MEMORY_ANCHOR.config_dir,
        )
    }
    assert {item.origin for item in engine.supplied.values()} == {ValueOrigin.argument("--debug")}


def test_each_programs_engine_decoders_are_its_own() -> None:
    first = engine_setting_decoders({})
    name = next(iter(first))
    first.pop(name)

    assert name in engine_setting_decoders({})


class TestStandardEngineDecoders:
    def test_a_partial_standard_library_import_decodes_like_a_full_one(self) -> None:
        prepared = prepare_inline_code("import std/option\n()\n", default_stdlib=False)
        assert prepared.resolved is not None
        assert STD_CONFIG_ID not in prepared.resolved.modules
        decoders = StandardEngineDecoders(prepared.resolved.modules, prepared.roots)

        native = decode_engine_raw("sandbox", "native", decoders["sandbox"])

        assert native == decode_engine_raw("sandbox", "Native", decoders["sandbox"])

    def test_roots_without_a_standard_library_keep_the_seeded_names(self) -> None:
        decoders = StandardEngineDecoders({}, RootSet(roots=frozenset()))

        assert set(decoders) == ENGINE_KEY_NAMES
        assert len(decoders) == len(ENGINE_KEY_NAMES)
        decode_engine_raw("sandbox", "Native", decoders["sandbox"])
        decode_engine_raw("sandbox", "native", decoders["sandbox"])
