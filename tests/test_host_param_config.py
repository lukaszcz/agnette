"""Tests for module-parameter config routing without a command host."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agnette.agl.attributes import ProgramOptionSpec
from agnette.agl.ir.static_keys import FunctionParamKey, HostParamKey, static_binding_key
from agnette.agl.modules.ids import ENTRY_ID, STD_CONFIG_ID, ModuleId
from agnette.agl.runtime.arguments import OptionSome, option_none_raw
from agnette.agl.runtime.engine_config import (
    engine_setting_params,
    split_engine_values,
)
from agnette.agl.runtime.types import HostParamInfo, ProgramDeclInfo, ProgramParamInfo
from agnette.agl.semantics.types import BoolType, DictType, IntType, TextType, Type
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.zones import ParamZone
from agnette.agm.cli_support.program_options import EXEC_RESERVED_FLAGS
from agnette.config.claims import QualifiedConfigLookupError
from agnette.config.general import GeneralConfig, PathAnchor
from agnette.core.origin import HostValue, ValueOrigin
from agnette.core.toml import TomlDict, toml_dict
from agnette.host_params.config import (
    DeclaredProgram,
    ManifestDefaults,
    ParamValueTiers,
    resolve_declaration_route_values,
    resolve_param_values,
)
from agnette.host_params.surface import ParamSurface, build_param_surface
from tests._agl_helpers import EMPTY_REACHABLE, host_values, raw_values
from tests._config_helpers import MEMORY_ANCHOR
from tests._config_helpers import memory_config as _config

_SPAN = SourceSpan(1, 1, 1, 2, 0, 1)


def _option(name: str) -> ProgramOptionSpec:
    return ProgramOptionSpec(name=name, short=None, env=None, metavar=None, hidden=False, doc=None)


def _binding(
    module: str | ModuleId,
    name: str,
    type_: Type = BoolType(),
    *,
    external: str | None = None,
    scope_path: tuple[str, ...] = (),
    is_path: bool = False,
) -> HostParamInfo:
    return HostParamInfo.module_param(
        ModuleId.from_path(module) if isinstance(module, str) else module,
        scope_path,
        name,
        type_,
        _option(name if external is None else external),
        is_path=is_path,
    )


def _function_binding(
    module: str,
    function: str,
    name: str,
    type_: Type = BoolType(),
    *,
    scope_path: tuple[str, ...] = (),
) -> HostParamInfo:
    return HostParamInfo.function_param(
        ModuleId.from_path(module), scope_path, function, name, type_, _option(name)
    )


def _argument(
    name: str,
    kind: ParamZone = ParamZone.NAMED_ONLY,
    type_: Type = BoolType(),
    *,
    has_default: bool = True,
    is_path: bool = False,
) -> ProgramParamInfo:
    return ProgramParamInfo(
        name=name,
        kind=kind,
        type=type_,
        has_default=has_default,
        span=_SPAN,
        cli=_option(name),
        is_path=is_path,
    )


def _program(
    *,
    module: str | ModuleId = "app/main",
    name: str = "run",
    closure: tuple[ModuleId, ...] = (),
    parameters: tuple[ProgramParamInfo, ...] = (),
    scope_path: tuple[str, ...] = (),
) -> ProgramDeclInfo:
    module_id = ModuleId.from_path(module) if isinstance(module, str) else module
    return ProgramDeclInfo(
        module=module_id,
        scope_path=scope_path,
        name=name,
        node_id=1,
        span=_SPAN,
        parameters=parameters,
        is_entry=module_id.is_entry,
        doc=None,
        reachable=EMPTY_REACHABLE,
        closure=closure or (module_id,),
    )


def _surface(
    program: ProgramDeclInfo,
    bindings: tuple[HostParamInfo, ...],
    reserved: frozenset[str] = frozenset(),
) -> ParamSurface:
    return build_param_surface(reserved, program, (*bindings, *engine_setting_params()))


def _declared(
    program: ProgramDeclInfo,
    reached: tuple[HostParamInfo, ...] = (),
    unreached: tuple[HostParamInfo, ...] = (),
) -> DeclaredProgram:
    """Return *program* as another program's closure declares it."""
    return DeclaredProgram(program, _surface(program, reached), (*reached, *unreached))


def _resolve(
    config: GeneralConfig,
    program: ProgramDeclInfo,
    bindings: tuple[HostParamInfo, ...],
    params: Mapping[tuple[ModuleId, tuple[str, ...], str], object] = {},
    reserved: frozenset[str] = frozenset(),
) -> dict[tuple[ModuleId, tuple[str, ...], str], object]:
    tiers = resolve_param_values(
        config,
        program,
        host_values(params),
        entry_segments=("workflow",),
        command_paths=(),
        surface=_surface(program, bindings, reserved),
        declared_params=bindings,
    )
    return raw_values({**tiers.lower, **tiers.upper})


def test_resolves_a_module_route() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(_config({"A": {"logging": {"verbose": True}}}), program, (binding,))

    assert values == {binding.key: True}


def test_resolves_a_scope_region_table() -> None:
    binding = _binding("A/logging", "trace", scope_path=("debug",))
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(_config({"A": {"logging": {"debug": {"trace": True}}}}), program, (binding,))

    assert values == {binding.key: True}


def test_program_route_overrides_a_module_route_from_any_layer() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(
        _config(
            {"A": {"logging": {"verbose": False}}},
            {"workflow": {"run": {"verbose": True}}},
        ),
        program,
        (binding,),
    )

    assert values == {binding.key: True}


def test_a_lower_layer_program_route_overrides_a_higher_layer_module_route() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(
        _config(
            {"workflow": {"run": {"verbose": True}}},
            {"A": {"logging": {"verbose": False}}},
        ),
        program,
        (binding,),
    )

    assert values == {binding.key: True}


def test_rejects_a_leaf_shared_by_a_module_and_program_route() -> None:
    imported = _binding("workflow/main", "verbose")
    own = _binding(ENTRY_ID, "verbose")
    program = _program(module=ENTRY_ID, name="main", closure=(ENTRY_ID, imported.module))

    with pytest.raises(QualifiedConfigLookupError) as exc_info:
        _resolve(_config({"workflow": {"main": {"verbose": True}}}), program, (imported, own))

    assert imported.declaration_path in str(exc_info.value)
    assert own.declaration_path in str(exc_info.value)


def test_distinct_module_and_program_tables_do_not_collide() -> None:
    imported = _binding("A/logging", "verbose")
    own = _binding(ENTRY_ID, "verbose")
    program = _program(module=ENTRY_ID, closure=(ENTRY_ID, imported.module))

    values = _resolve(_config({"A": {"logging": {"verbose": False}}}), program, (imported, own))

    assert values == {imported.key: False}


def test_option_name_is_used_for_module_and_program_routes_but_keeps_the_declared_key() -> None:
    binding = _binding("A/logging", "verbose", external="chatty")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(
        _config(
            {"A": {"logging": {"chatty": False}}},
            {"workflow": {"run": {"chatty": True}}},
        ),
        program,
        (binding,),
    )

    assert values == {binding.key: True}


def test_resolves_a_quoted_module_anchor() -> None:
    binding = _binding("A/logging", "trace", scope_path=("debug",))
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(_config({"A/logging": {"debug": {"trace": True}}}), program, (binding,))

    assert values == {binding.key: True}


def test_rejects_an_ambiguous_program_table_leaf_when_configured() -> None:
    first = _binding("first/logging", "verbose")
    second = _binding("second/logging", "verbose")
    program = _program(
        closure=(ModuleId.from_path("app/main"), first.module, second.module),
    )

    with pytest.raises(QualifiedConfigLookupError) as exc_info:
        _resolve(_config({"workflow": {"run": {"verbose": True}}}), program, (first, second))

    assert first.declaration_path in str(exc_info.value)
    assert second.declaration_path in str(exc_info.value)


def test_duplicate_external_names_at_distinct_module_scopes_remain_independent() -> None:
    root = _binding("A/logging", "verbose", external="level")
    scoped = _binding("A/logging", "detail", external="level", scope_path=("debug",))
    program = _program(closure=(ModuleId.from_path("app/main"), root.module))

    values = _resolve(
        _config({"A": {"logging": {"level": True, "debug": {"level": False}}}}),
        program,
        (root, scoped),
    )

    assert values == {root.key: True, scoped.key: False}


def test_an_inactive_ambiguous_program_leaf_does_not_prevent_resolution() -> None:
    first = _binding("first/logging", "verbose")
    second = _binding("second/logging", "verbose")
    program = _program(
        closure=(ModuleId.from_path("app/main"), first.module, second.module),
    )

    values = _resolve(_config(), program, (first, second))

    assert values == {}


def test_program_route_accepts_a_qualified_leaf() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(
        _config({"workflow": {"run": {"logging.verbose": True}}}), program, (binding,)
    )

    assert values == {binding.key: True}


def test_program_route_accepts_the_longest_qualified_leaf() -> None:
    binding = _binding("A/logging", "trace", scope_path=("debug",))
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(
        _config({"workflow": {"run": {"A.logging.debug.trace": True}}}), program, (binding,)
    )

    assert values == {binding.key: True}


def test_a_qualified_leaf_reaches_a_param_whose_bare_name_a_signature_claims() -> None:
    binding = _binding("A/logging", "verbose")
    signature = _argument("verbose", has_default=False)
    program = _program(
        closure=(ModuleId.from_path("app/main"), binding.module),
        parameters=(signature,),
    )

    values = _resolve(
        _config({"workflow": {"run": {"logging.verbose": True}}}), program, (binding,)
    )

    assert values == {binding.key: True}


def test_a_qualified_leaf_reaches_a_param_named_after_an_engine_key() -> None:
    binding = _binding("A/logging", "timeout", TextType())
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(
        _config({"workflow": {"run": {"logging.timeout": "30s"}}}),
        program,
        (binding,),
        reserved=EXEC_RESERVED_FLAGS,
    )

    assert values == {binding.key: "30s"}


def test_a_bare_leaf_reaches_the_param_that_shadows_the_engine_setting() -> None:
    binding = _binding("A/logging", "timeout", TextType())
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    tiers = _tiers(_config({"workflow": {"run": {"timeout": "30s"}}}), program, (binding,))
    assert raw_values(tiers.upper) == {binding.key: "30s"}


def _config_origin(label: str | None) -> ValueOrigin:
    return ValueOrigin.config(label, MEMORY_ANCHOR.config_dir)


def _manifest(config: Mapping[str, object] | None) -> ManifestDefaults | None:
    """Return *config* as a package's manifest defaults."""
    return None if config is None else ManifestDefaults(dict(config), MEMORY_ANCHOR)


def _engine(values: Mapping[HostParamKey, HostValue]) -> dict[str, object]:
    """Return the engine settings among *values* by name, ``Option`` boxes unwrapped."""
    engine = split_engine_values(raw_values(values))[1]
    return {k[2]: v.value if isinstance(v, OptionSome) else v for k, v in engine.items()}


def _tiers(
    config: GeneralConfig,
    program: ProgramDeclInfo,
    bindings: tuple[HostParamInfo, ...],
    command_paths: tuple[tuple[str, ...], ...] = (),
    **kwargs: Any,
) -> ParamValueTiers:
    return resolve_param_values(
        config,
        program,
        {},
        entry_segments=("workflow",),
        command_paths=command_paths,
        surface=_surface(program, bindings),
        declared_params=bindings,
        **kwargs,
    )


def test_a_bare_leaf_reaches_the_engine_setting_when_no_param_claims_the_name() -> None:
    program = _program()

    tiers = _tiers(_config({"workflow": {"run": {"timeout": "30s", "debug": True}}}), program, ())

    assert _engine(tiers.upper) == {"timeout": "30s", "debug": True}
    assert split_engine_values(tiers.upper)[0] == {}


def test_a_qualified_leaf_always_reaches_the_engine_setting() -> None:
    binding = _binding("A/logging", "timeout", TextType())
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    tiers = _tiers(
        _config({"workflow": {"run": {"std.config.timeout": "30s", "logging.timeout": "9s"}}}),
        program,
        (binding,),
    )

    assert _engine(tiers.upper) == {"timeout": "30s"}
    assert raw_values(split_engine_values(tiers.upper)[0]) == {binding.key: "9s"}


def test_manifest_config_supplies_the_engine_settings_beneath_the_program_table() -> None:
    program = _program()

    tiers = _tiers(
        _config({"workflow": {"run": {"debug": True}}}),
        program,
        (),
        manifest=_manifest({"timeout": "5s", "debug": False}),
    )

    assert _engine(tiers.upper) == {"debug": True}
    assert _engine(tiers.lower) == {"timeout": "5s"}


def test_each_value_keeps_the_origin_of_the_source_that_won_it() -> None:
    program = _program()
    surface = _surface(program, ())
    debug, strict_json, timeout, trace = (
        static_binding_key(STD_CONFIG_ID, (), name)
        for name in ("debug", "strict-json", "timeout", "trace")
    )

    tiers = resolve_param_values(
        _config(
            {
                "exec": {"timeout": "1s", "debug": False, "strict-json": True, "trace": True},
                "workflow": {"run": {"std.config.debug": True, "trace": False}},
            }
        ),
        program,
        {trace: HostValue(True, ValueOrigin.argument("--std.config.trace"))},
        entry_segments=("workflow",),
        command_paths=(),
        surface=surface,
        declared_params=(),
        manifest=_manifest({"timeout": "5s"}),
    )

    file = MEMORY_ANCHOR.config_dir / "config.toml"
    manifest = MEMORY_ANCHOR.config_dir / "package.toml"
    values = {**tiers.lower, **tiers.upper}
    assert {key: item.origin for key, item in values.items()} == {
        debug: _config_origin(f"configuration key workflow.run.std.config.debug in {file}"),
        strict_json: _config_origin(f"configuration key exec.strict-json in {file}"),
        timeout: _config_origin(f"manifest configuration key config.timeout in {manifest}"),
        trace: ValueOrigin.argument("--std.config.trace"),
    }


def test_the_exec_table_is_the_declaration_route_of_the_engine_settings() -> None:
    program = _program()

    tiers = _tiers(_config({"exec": {"timeout": "30s", "debug": True, "echo": True}}), program, ())

    assert _engine(tiers.lower) == {"timeout": "30s", "debug": True}
    assert tiers.upper == {}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", option_none_raw()),
        ("  ", option_none_raw()),
        (0, option_none_raw()),
        (-3, option_none_raw()),
        (7, "7"),
        (0.5, "0.5s"),
        ("30s", "30s"),
    ],
)
def test_a_configured_option_text_setting_reads_blank_as_none(
    raw: object, expected: object
) -> None:
    tiers = _tiers(_config({"exec": {"timeout": raw}}), _program(), ())

    assert _engine(tiers.lower) == {"timeout": expected}


def test_a_blank_program_table_value_of_an_option_text_setting_is_an_explicit_none() -> None:
    tiers = _tiers(_config({"workflow": {"run": {"timeout": ""}}}), _program(), ())

    assert _engine(tiers.upper) == {"timeout": option_none_raw()}


def test_a_program_table_and_the_manifest_outrank_the_exec_table() -> None:
    program = _program()

    tiers = _tiers(
        _config(
            {
                "exec": {"timeout": "1s", "debug": False, "strict-json": True},
                "workflow": {"run": {"debug": True}},
            }
        ),
        program,
        (),
        manifest=_manifest({"timeout": "5s"}),
    )

    assert _engine(tiers.upper) == {"debug": True}
    assert _engine(tiers.lower) == {"timeout": "5s", "strict-json": True}


def test_the_exec_table_does_not_reach_a_param_named_after_an_engine_key() -> None:
    binding = _binding("A/logging", "timeout", TextType())
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    tiers = _tiers(_config({"exec": {"timeout": "30s"}}), program, (binding,))

    assert split_engine_values(tiers.lower)[0] == {}
    assert _engine(tiers.lower) == {"timeout": "30s"}


def test_rejects_two_spellings_of_one_param_in_one_program_table() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    with pytest.raises(QualifiedConfigLookupError) as exc_info:
        _resolve(
            _config({"workflow": {"run": {"verbose": True, "logging.verbose": False}}}),
            program,
            (binding,),
        )

    assert "verbose" in str(exc_info.value)
    assert "logging.verbose" in str(exc_info.value)


def test_a_later_layer_qualified_leaf_overrides_an_earlier_bare_leaf() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(
        _config(
            {"workflow": {"run": {"verbose": False}}},
            {"workflow": {"run": {"logging.verbose": True}}},
        ),
        program,
        (binding,),
    )

    assert values == {binding.key: True}


def test_a_qualified_program_leaf_beats_a_module_route() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(
        _config(
            {"workflow": {"run": {"logging.verbose": True}}},
            {"A": {"logging": {"verbose": False}}},
        ),
        program,
        (binding,),
    )

    assert values == {binding.key: True}


def test_a_qualified_program_leaf_is_declared_and_draws_no_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))
    config = _config({"workflow": {"run": {"logging.verbose": True}}})

    _resolve(config, program, (binding,))

    assert "logging.verbose" not in capsys.readouterr().err


def test_an_engine_key_in_the_std_config_module_table_is_undeclared(
    capsys: pytest.CaptureFixture[str],
) -> None:
    std_config = ModuleId.from_path("std/config")
    program = _program(closure=(ModuleId.from_path("app/main"), std_config))

    _resolve(_config({"std": {"config": {"timeout": "30s"}}}), program, ())

    assert capsys.readouterr().err.count("timeout") == 1


def test_non_engine_key_leaf_forms_a_program_route_for_a_param() -> None:
    binding = _binding("A/logging", "max-iters", IntType())
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(_config({"workflow": {"run": {"max-iters": 4}}}), program, (binding,))

    assert values == {binding.key: 4}


def test_anonymous_entry_params_do_not_read_a_module_route() -> None:
    binding = _binding(ENTRY_ID, "verbose")
    program = _program(module=ENTRY_ID)

    tiers = resolve_param_values(
        _config({"workflow": {"run": {"verbose": True}}}),
        program,
        {},
        entry_segments=(),
        command_paths=(),
        surface=_surface(program, (binding,)),
        declared_params=(binding,),
    )

    assert {**tiers.lower, **tiers.upper} == {}


def _loose_entry_tiers(
    config: GeneralConfig,
    bindings: tuple[HostParamInfo, ...] = (),
    declared_programs: tuple[DeclaredProgram, ...] = (),
    stem: str | None = "tool",
) -> ParamValueTiers:
    """Resolve for the program ``run`` of a loose entry file named *stem* (``None``: inline)."""
    program = _program(module=ENTRY_ID, closure=(ENTRY_ID, *(b.module for b in bindings)))
    return resolve_param_values(
        config,
        program,
        {},
        entry_segments=() if stem is None else (stem,),
        command_paths=(),
        surface=_surface(program, bindings),
        declared_params=bindings,
        declared_programs=declared_programs,
    )


def test_a_loose_entrys_stem_table_sets_nothing_and_warns_for_each_key(
    capsys: pytest.CaptureFixture[str],
) -> None:
    own = _binding(ENTRY_ID, "own", IntType())

    tiers = _loose_entry_tiers(
        _config({"tool": {"own": 11, "stray": 1, "refine": {"max-steps": 3}}}), (own,)
    )

    assert {**tiers.lower, **tiers.upper} == {}
    _assert_warned(capsys, ("own", "tool"), ("refine", "tool"), ("stray", "tool"))


def test_a_loose_entrys_program_tables_are_not_keys_of_its_stem_table(
    capsys: pytest.CaptureFixture[str],
) -> None:
    own = _binding(ENTRY_ID, "own", IntType())
    other = _program(module=ENTRY_ID, name="other")

    tiers = _loose_entry_tiers(
        _config({"tool": {"run": {"own": 11}, "other": {"own": 12, "timeout": "5s"}}}),
        (own,),
        (_declared(other, (own,)),),
    )

    assert raw_values(tiers.upper) == {own.key: 11}
    assert capsys.readouterr().err == ""


class TestAnotherProgramsTable:
    """Another declared program's table accepts what that program reads there, feeding nothing."""

    @staticmethod
    def _other(module: str | ModuleId) -> tuple[DeclaredProgram, HostParamInfo]:
        """Return ``other(depth, /, mode)`` of *module*, reaching ``own`` but not ``quiet``."""
        own = _binding(module, "own", IntType())
        other = _program(
            module=module,
            name="other",
            parameters=(_argument("depth", ParamZone.POSITIONAL_ONLY), _argument("mode")),
        )
        return _declared(other, (own,), (_binding(module, "quiet"),)), own

    _TABLE: TomlDict = toml_dict(
        {
            "timeout": "5s",
            "std.config.trace": False,
            "mode": True,
            "own": 3,
            "quiet": True,
            "depth": 2,
            "stray": 1,
        }
    )

    def test_a_package_modules_sibling_program(self, capsys: pytest.CaptureFixture[str]) -> None:
        other, own = self._other("app/main")
        program = _program()

        tiers = resolve_param_values(
            _config({"app": {"main": {"other": self._TABLE}}}),
            program,
            {},
            entry_segments=("app", "main"),
            command_paths=(),
            surface=_surface(program, (own,)),
            declared_params=(own,),
            declared_programs=(other,),
        )

        assert {**tiers.lower, **tiers.upper} == {}
        _assert_warned(capsys, ("depth", "app.main.other"), ("stray", "app.main.other"))

    def test_a_loose_entrys_sibling_program(self, capsys: pytest.CaptureFixture[str]) -> None:
        other, own = self._other(ENTRY_ID)

        tiers = _loose_entry_tiers(_config({"tool": {"other": self._TABLE}}), (own,), (other,))

        assert {**tiers.lower, **tiers.upper} == {}
        _assert_warned(capsys, ("depth", "tool.other"), ("stray", "tool.other"))

    def test_an_inline_entrys_program_has_no_table(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        other, own = self._other(ENTRY_ID)

        # No module component: not even an empty one names a table.
        tiers = _loose_entry_tiers(
            _config({"": {"other": self._TABLE}}), (own,), (other,), stem=None
        )

        assert {**tiers.lower, **tiers.upper} == {}
        assert capsys.readouterr().err == ""


def test_a_loose_entrys_stem_table_shared_with_a_module_route_warns_once_per_key(
    capsys: pytest.CaptureFixture[str],
) -> None:
    imported = _binding("lib/tool", "depth", IntType())

    tiers = _loose_entry_tiers(_config({"tool": {"depth": 7, "stray": 1}}), (imported,))

    assert raw_values(tiers.lower) == {imported.key: 7}
    _assert_warned(capsys, ("stray", "tool"))


def test_a_loose_entry_named_after_a_config_section_leaves_that_section_alone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _loose_entry_tiers(_config({"run": {"memory": "1G"}}), stem="run")

    assert capsys.readouterr().err == ""


class TestTablesEnclosingADeclaration:
    """A table between a module's root table and a declaration's is read: its keys set or warn."""

    def test_a_loose_entrys_scope_table_holding_its_program(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        program = _program(module=ENTRY_ID, scope_path=("s",))

        resolve_param_values(
            _config({"tool": {"s": {"stray": 1, "run": {"timeout": "5s"}}}}),
            program,
            {},
            entry_segments=("tool",),
            command_paths=(),
            surface=_surface(program, ()),
            declared_params=(),
        )

        _assert_warned(capsys, ("stray", "tool.s"))

    def test_a_scope_table_holding_only_another_program(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        other = _program(name="other", scope_path=("s",))
        program = _program()

        resolve_param_values(
            _config({"app": {"main": {"s": {"stray": 1, "other": {"timeout": "5s"}}}}}),
            program,
            {},
            entry_segments=("app", "main"),
            command_paths=(),
            surface=_surface(program, ()),
            declared_params=(),
            declared_programs=(_declared(other),),
        )

        _assert_warned(capsys, ("stray", "app.main.s"))

    def test_nested_scope_tables_holding_only_a_function(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        steps = _function_binding("app/lib", "f", "steps", IntType(), scope_path=("s", "t"))
        program = _program(closure=(ModuleId.from_path("app/main"), steps.module))

        tiers = _resolve_tiers(
            _config({"lib": {"s": {"outer": 1, "t": {"inner": 2, "f": {"steps": 3}}}}}),
            program,
            (steps,),
        )

        assert raw_values(tiers.lower) == {steps.key: 3}
        _assert_warned(capsys, ("outer", "lib.s"), ("inner", "lib.s.t"))

    def test_a_methods_receiver_table(self, capsys: pytest.CaptureFixture[str]) -> None:
        steps = _function_binding("devel/review", "review", "steps", scope_path=("Agent",))
        program = _program(closure=(ModuleId.from_path("app/main"), steps.module))

        tiers = _resolve_tiers(
            _config({"review": {"Agent": {"stray": 1, "review": {"steps": True}}}}),
            program,
            (steps,),
        )

        assert raw_values(tiers.lower) == {steps.key: True}
        _assert_warned(capsys, ("stray", "review.Agent"))

    def test_a_scopes_own_parameter_is_still_set_there(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        trace = _binding("app/lib", "trace", scope_path=("s",))
        steps = _function_binding("app/lib", "f", "steps", IntType(), scope_path=("s",))
        program = _program(closure=(ModuleId.from_path("app/main"), trace.module))

        tiers = _resolve_tiers(
            _config({"lib": {"s": {"trace": True, "stray": 1, "f": {"steps": 3}}}}),
            program,
            (trace, steps),
        )

        assert raw_values(tiers.lower) == {trace.key: True, steps.key: 3}
        _assert_warned(capsys, ("stray", "lib.s"))


@pytest.mark.parametrize("stem", ["dv", "tool"], ids=["stem-table", "module-table"])
def test_a_registered_command_group_table_is_left_alone_by_a_route_sharing_it(
    stem: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """``[dv]`` may hold defaults of the ``agm dv ...`` commands, whoever else reads it."""
    imported = _binding("lib/dv", "depth", IntType())
    program = _program(module=ENTRY_ID, closure=(ENTRY_ID, imported.module))

    tiers = resolve_param_values(
        _config({"dv": {"level": 1, "depth": 7}}),
        program,
        {},
        entry_segments=(stem,),
        command_paths=(),
        surface=_surface(program, (imported,)),
        declared_params=(imported,),
        package_command_paths=frozenset({("dv", "review")}),
    )

    assert raw_values(tiers.lower) == {imported.key: 7}
    assert capsys.readouterr().err == ""


def test_cli_or_environment_values_are_not_overwritten() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    values = _resolve(
        _config({"A": {"logging": {"verbose": False}}}),
        program,
        (binding,),
        {binding.key: True},
    )

    assert values == {binding.key: True}


def test_every_declared_leaf_of_each_module_and_program_route_draws_no_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A signature name, a module parameter's bare name and each of its
    qualified spellings, and every engine key are declared on the program
    route; each module route declares its own parameters."""
    own = _binding("app/main", "quiet")
    imported = _binding("A/logging", "verbose")
    signature = _argument("label", type_=TextType(), has_default=False)
    program = _program(closure=(own.module, imported.module), parameters=(signature,))

    # One spelling of a parameter per layer: two in one layer conflict.
    _resolve(
        _config(
            {"app": {"main": {"quiet": True}}},
            {"A": {"logging": {"verbose": True}}},
            {"workflow": {"run": {"label": "x", "quiet": True, "verbose": True, "timeout": "30s"}}},
            {"workflow": {"run": {"main.quiet": True, "logging.verbose": True}}},
            {"workflow": {"run": {"app.main.quiet": True, "A.logging.verbose": True}}},
        ),
        program,
        (own, imported),
    )

    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("module", "scope_path"),
    [("devel/review", ()), ("vendor/devel/review", ()), ("devel", ("review",))],
)
@pytest.mark.parametrize("leaf", ["agent", "timeout", "logging.verbose", "unknown", "input"])
def test_command_validation_takes_precedence_over_colliding_module_routes(
    capsys: pytest.CaptureFixture[str],
    module: str,
    scope_path: tuple[str, ...],
    leaf: str,
) -> None:
    colliding = _binding(module, "quiet", scope_path=scope_path)
    imported = _binding("A/logging", "verbose")
    parameters = tuple(
        _argument(name, kind, TextType())
        for name, kind in (("agent", ParamZone.NAMED_ONLY), ("input", ParamZone.POSITIONAL_ONLY))
    )
    program = _program(closure=(colliding.module, imported.module), parameters=parameters)

    resolve_param_values(
        _config({"devel": {"review": {leaf: True}}}),
        program,
        {},
        entry_segments=("app", "main"),
        command_paths=(("devel", "review"),),
        surface=_surface(program, (colliding, imported)),
        declared_params=(colliding, imported),
    )

    reported = capsys.readouterr().err
    if leaf in {"unknown", "input"}:
        assert reported.count(leaf) == 1
    else:
        assert reported == ""


def test_a_sibling_command_table_is_not_validated_as_a_module_route(
    capsys: pytest.CaptureFixture[str],
) -> None:
    program = _program(closure=(ModuleId.from_path("devel/review"),))

    resolve_param_values(
        _config({"devel": {"review": {"agent": "claude/opus"}}}),
        program,
        {},
        entry_segments=("app", "main"),
        command_paths=(("devel", "revise"),),
        package_command_paths=frozenset({("devel", "review"), ("devel", "revise")}),
        surface=_surface(program, ()),
        declared_params=(),
    )

    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("command_first", [True, False])
def test_a_command_table_does_not_hide_unknown_keys_on_a_module_table(
    capsys: pytest.CaptureFixture[str],
    command_first: bool,
) -> None:
    program = _program(closure=(ModuleId.from_path("devel/review"),))
    command_layer = {"devel": {"review": {"stray": True}}}
    module_layer = {"review": {"stray": True}}
    layers = (command_layer, module_layer) if command_first else (module_layer, command_layer)

    resolve_param_values(
        _config(*layers),
        program,
        {},
        entry_segments=("app", "main"),
        command_paths=(("devel", "revise"),),
        package_command_paths=frozenset({("devel", "review"), ("devel", "revise")}),
        surface=_surface(program, ()),
        declared_params=(),
    )

    reported = capsys.readouterr().err
    assert reported.count("stray") == 1
    assert "devel.review" not in reported


def test_a_module_root_is_reported_before_its_scope_routes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    scoped = _binding("A/logging", "trace", scope_path=("debug",))
    program = _program(closure=(ModuleId.from_path("app/main"), scoped.module))

    _resolve(
        _config({"A": {"logging": {"stray": True, "debug": {"trace": True, "typo": True}}}}),
        program,
        (scoped,),
    )

    reported = capsys.readouterr().err
    assert "trace" not in reported
    assert reported.index("stray") < reported.index("typo")


def test_a_positional_only_signature_leaf_gets_its_distinct_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    positional = _argument("input", ParamZone.POSITIONAL_ONLY, TextType(), has_default=False)
    program = _program(parameters=(positional,))

    _resolve(_config({"workflow": {"run": {"input": "value", "typo": 1}}}), program, ())

    positional_warning, undeclared_warning = capsys.readouterr().err.splitlines()
    assert "'input'" in positional_warning
    assert "'typo'" in undeclared_warning
    assert positional_warning.replace("'input'", "'_'") != undeclared_warning.replace(
        "'typo'", "'_'"
    )


def test_undeclared_key_reporting_uses_every_returned_route(
    capsys: pytest.CaptureFixture[str],
) -> None:
    own = _binding("app/main", "quiet")
    imported = _binding("A/logging", "verbose")
    program = _program(closure=(own.module, imported.module))
    config = _config(
        {"A": {"logging": {"verbose": True, "misspelled": True}}},
        {"workflow": {"run": {"unexpected": True}}},
    )

    _resolve(config, program, (own, imported))

    reported = capsys.readouterr().err
    assert "misspelled" in reported
    assert "unexpected" in reported


def test_a_bare_leaf_a_signature_claims_draws_no_undeclared_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    binding = _binding("A/logging", "verbose")
    signature = _argument("verbose", has_default=False)
    program = _program(
        closure=(ModuleId.from_path("app/main"), binding.module),
        parameters=(signature,),
    )
    config = _config({"workflow": {"run": {"verbose": True}}})

    _resolve(config, program, (binding,))

    assert capsys.readouterr().err == ""


def test_rejects_an_ambiguous_qualified_program_leaf_when_configured() -> None:
    first = _binding("first/logging", "verbose")
    second = _binding("second/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), first.module, second.module))

    with pytest.raises(QualifiedConfigLookupError) as exc_info:
        _resolve(
            _config({"workflow": {"run": {"logging.verbose": True}}}), program, (first, second)
        )

    assert first.declaration_path in str(exc_info.value)
    assert second.declaration_path in str(exc_info.value)


def test_reports_surface_modules_missing_from_the_recorded_closure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"),))

    _resolve(
        _config({"A": {"logging": {"verbose": True, "misspelled": True}}}), program, (binding,)
    )

    reported = capsys.readouterr().err
    assert "misspelled" in reported
    assert "'verbose'" not in reported


class TestDeclaredButUnreachableParams:
    """A closure-declared parameter the program does not reach has no value and no warning."""

    @staticmethod
    def _resolve(
        config: GeneralConfig, *, package_config: Mapping[str, object] | None = None
    ) -> ParamValueTiers:
        unreachable = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), unreachable.module))
        return resolve_param_values(
            config,
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(unreachable,),
            manifest=_manifest(package_config),
        )

    @pytest.mark.parametrize(
        "layer",
        [
            {"A": {"logging": {"verbose": True}}},
            {"workflow": {"run": {"verbose": True}}},
            {"workflow": {"run": {"logging.verbose": True}}},
            {"devel": {"review": {"A.logging.verbose": True}}},
        ],
    )
    def test_a_configured_key_draws_no_warning_and_supplies_no_value(
        self, layer: Mapping[str, object], capsys: pytest.CaptureFixture[str]
    ) -> None:
        tiers = self._resolve(_config(layer))

        assert capsys.readouterr().err == ""
        assert not tiers.upper
        assert not tiers.lower

    def test_a_manifest_key_draws_no_warning(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._resolve(_config(), package_config={"devel": {"review": {"logging.verbose": True}}})

        assert capsys.readouterr().err == ""

    def test_an_undeclared_key_still_draws_a_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._resolve(_config({"A": {"logging": {"misspelled": True}}}))

        assert "misspelled" in capsys.readouterr().err


class TestSpellingsLostByReachedParams:
    """A reached parameter's lost spelling is not declared just because it was a candidate."""

    @staticmethod
    def _resolve(
        config: GeneralConfig,
        *,
        reserved: frozenset[str] = frozenset(),
        signature: bool = False,
        package_config: Mapping[str, object] | None = None,
    ) -> None:
        binding = _binding("A/logging", "verbose")
        parameters = (_argument("verbose", has_default=False),) if signature else ()
        program = _program(
            closure=(ModuleId.from_path("app/main"), binding.module), parameters=parameters
        )
        resolve_param_values(
            config,
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (binding,), reserved),
            declared_params=(binding,),
            manifest=_manifest(package_config),
        )

    def test_a_manifest_leaf_lost_to_a_reserved_flag_warns(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._resolve(
            _config(),
            reserved=frozenset({"--verbose"}),
            package_config={"devel": {"review": {"verbose": True}}},
        )

        assert "verbose" in capsys.readouterr().err

    def test_a_program_table_leaf_lost_to_a_reserved_flag_warns(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._resolve(
            _config({"workflow": {"run": {"verbose": True}}}), reserved=frozenset({"--verbose"})
        )

        assert "verbose" in capsys.readouterr().err


def _resolve_tiers(
    config: GeneralConfig,
    program: ProgramDeclInfo,
    bindings: tuple[HostParamInfo, ...],
    params: Mapping[tuple[ModuleId, tuple[str, ...], str], object] = {},
) -> ParamValueTiers:
    return resolve_param_values(
        config,
        program,
        host_values(params),
        entry_segments=("workflow",),
        command_paths=(),
        surface=_surface(program, bindings),
        declared_params=bindings,
    )


def test_a_module_route_only_value_is_in_the_lower_tier() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    tiers = _resolve_tiers(_config({"A": {"logging": {"verbose": True}}}), program, (binding,))

    assert raw_values(tiers.lower) == {binding.key: True}
    assert tiers.upper == {}


def test_a_program_route_value_is_in_the_upper_tier_and_absent_from_lower() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    tiers = _resolve_tiers(
        _config({"workflow": {"run": {"logging.verbose": True}}}), program, (binding,)
    )

    assert raw_values(tiers.upper) == {binding.key: True}
    assert tiers.lower == {}


def test_a_program_route_value_shadows_a_configured_module_route_in_lower() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    tiers = _resolve_tiers(
        _config(
            {"workflow": {"run": {"logging.verbose": True}}},
            {"A": {"logging": {"verbose": False}}},
        ),
        program,
        (binding,),
    )

    assert raw_values(tiers.upper) == {binding.key: True}
    assert binding.key not in tiers.lower


def test_a_cli_supplied_value_is_in_the_upper_tier_and_shadows_a_module_route_in_lower() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    tiers = _resolve_tiers(
        _config({"A": {"logging": {"verbose": False}}}),
        program,
        (binding,),
        {binding.key: True},
    )

    assert raw_values(tiers.upper) == {binding.key: True}
    assert tiers.lower == {}


def test_supplied_and_program_route_tiers_combine_over_module_route() -> None:
    """``upper`` (program route) and ``lower`` (module route) partition disjoint
    keys here; the full precedence chain, including where ``@config`` ranks
    between them, is ``PipelineDriver.preflight_arguments``'s own merge."""
    module_only = _binding("A/logging", "verbose")
    program_routed = _binding("B/logging", "trace")
    program = _program(
        closure=(ModuleId.from_path("app/main"), module_only.module, program_routed.module)
    )

    tiers = _resolve_tiers(
        _config(
            {"A": {"logging": {"verbose": True}}},
            {"workflow": {"run": {"logging.trace": True}}},
        ),
        program,
        (module_only, program_routed),
    )

    assert raw_values(tiers.upper) == {program_routed.key: True}
    assert raw_values(tiers.lower) == {module_only.key: True}


def test_a_group_table_supplies_a_module_parameter_via_the_program_route() -> None:
    """``[devel]`` feeds a program registered under ``devel review``."""
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    tiers = resolve_param_values(
        _config({"devel": {"verbose": True}}),
        program,
        {},
        entry_segments=("workflow",),
        command_paths=(("devel", "review"),),
        surface=_surface(program, (binding,)),
        declared_params=(binding,),
    )

    assert raw_values(tiers.upper) == {binding.key: True}


def test_rejects_a_group_table_leaf_claimed_by_peer_parameters() -> None:
    """A config group table setting an ambiguous bare leaf errors, as a manifest one does."""
    first = _binding("first/logging", "verbose")
    second = _binding("second/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), first.module, second.module))

    with pytest.raises(QualifiedConfigLookupError) as exc_info:
        resolve_param_values(
            _config({"devel": {"verbose": True}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (first, second)),
            declared_params=(first, second),
        )

    assert first.declaration_path in str(exc_info.value)
    assert second.declaration_path in str(exc_info.value)


def test_a_nearer_command_table_beats_an_inherited_group_table() -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    tiers = resolve_param_values(
        _config({"devel": {"review": {"verbose": True}, "verbose": False}}),
        program,
        {},
        entry_segments=("workflow",),
        command_paths=(("devel", "review"),),
        surface=_surface(program, (binding,)),
        declared_params=(binding,),
    )

    assert raw_values(tiers.upper) == {binding.key: True}


def test_an_unconsumed_group_table_leaf_draws_no_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    binding = _binding("A/logging", "verbose")
    program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

    resolve_param_values(
        _config({"devel": {"unrelated": True}}),
        program,
        {},
        entry_segments=("workflow",),
        command_paths=(("devel", "review"),),
        surface=_surface(program, (binding,)),
        declared_params=(binding,),
    )

    assert capsys.readouterr().err == ""


def test_rejects_a_group_table_leaf_ambiguous_with_a_module_route() -> None:
    """A leaf an inherited table sets is ambiguous against a same-named module route."""
    own = _binding("app/main", "x")
    imported = _binding("devel", "x")
    program = _program(closure=(own.module, imported.module))

    with pytest.raises(QualifiedConfigLookupError) as exc_info:
        resolve_param_values(
            _config({"devel": {"x": True}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (own, imported)),
            declared_params=(own, imported),
        )

    assert own.declaration_path in str(exc_info.value)
    assert imported.declaration_path in str(exc_info.value)


@pytest.mark.parametrize(
    "layers",
    [
        ({"devel": {"x": True}}, {"devel": {"review": {"x": True}}}),
        ({"devel": {"review": {"x": True}}}, {"devel": {"x": True}}),
        ({"devel": {"x": True, "review": {"x": True}}},),
    ],
    ids=["inherited_then_exact", "exact_then_inherited", "both_in_one_layer"],
)
def test_rejects_a_group_table_ambiguity_regardless_of_layer_order(
    layers: tuple[Mapping[str, object], ...],
) -> None:
    """The exact route also setting the leaf must not hide the inherited-table ambiguity."""
    own = _binding("app/main", "x")
    imported = _binding("devel", "x")
    program = _program(closure=(own.module, imported.module))

    with pytest.raises(QualifiedConfigLookupError) as exc_info:
        resolve_param_values(
            _config(*layers),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (own, imported)),
            declared_params=(own, imported),
        )

    assert own.declaration_path in str(exc_info.value)
    assert imported.declaration_path in str(exc_info.value)


def _resolve_argument_routes(
    config: GeneralConfig,
    argument: str,
    bindings: tuple[HostParamInfo, ...],
    *,
    kind: ParamZone = ParamZone.NAMED_ONLY,
    argument_type: Type = BoolType(),
    command_paths: tuple[tuple[str, ...], ...] = (("devel", "review"),),
    package_config: TomlDict | None = None,
) -> ParamValueTiers:
    """Resolve a program with one named argument over *bindings*' declaration routes."""
    program = _program(
        closure=(ModuleId.from_path("app/main"), *(b.module for b in bindings)),
        parameters=(_argument(argument, kind, argument_type),),
    )
    return resolve_param_values(
        config,
        program,
        {},
        entry_segments=("workflow",),
        command_paths=command_paths,
        surface=_surface(program, bindings),
        declared_params=bindings,
        manifest=_manifest(package_config),
    )


class TestProgramArgumentsAgainstDeclarationRoutes:
    """One config leaf may address only one parameter, program arguments included."""

    @pytest.mark.parametrize(
        ("module", "table"),
        [
            ("devel/review", {"devel": {"review": {"agent": True}}}),
            ("devel", {"devel": {"agent": True}}),
            ("x/devel/review", {"devel": {"review": {"agent": True}}}),
        ],
        ids=["command_table", "group_table", "short_module_route"],
    )
    def test_rejects_a_leaf_feeding_a_program_argument_and_a_module_parameter(
        self, module: str, table: Mapping[str, object]
    ) -> None:
        binding = _binding(module, "agent")

        with pytest.raises(QualifiedConfigLookupError) as exc_info:
            _resolve_argument_routes(_config(table), "agent", (binding,))

        assert binding.declaration_path in str(exc_info.value)

    def test_rejects_a_leaf_feeding_a_program_argument_and_a_function_parameter(self) -> None:
        """``[devel.review.refine]`` is both a function route and a command table."""
        binding = _function_binding("devel/review", "refine", "agent")

        with pytest.raises(QualifiedConfigLookupError) as exc_info:
            _resolve_argument_routes(
                _config({"devel": {"review": {"refine": {"agent": True}}}}),
                "agent",
                (binding,),
                command_paths=(("devel", "review", "refine"),),
            )

        assert binding.declaration_path in str(exc_info.value)

    def test_a_function_route_leaf_supplies_only_the_function_parameter(self) -> None:
        binding = _function_binding("devel/review", "refine", "steps", IntType())

        tiers = _resolve_argument_routes(
            _config({"review": {"refine": {"steps": 3}}}), "agent", (binding,)
        )

        assert raw_values(tiers.lower) == {binding.key: 3}

    def test_rejects_the_dual_feed_set_in_several_layers(self) -> None:
        binding = _binding("devel/review", "agent")
        config = _config(
            {"devel": {"review": {"agent": True}}}, {"devel": {"review": {"agent": False}}}
        )

        with pytest.raises(QualifiedConfigLookupError):
            _resolve_argument_routes(config, "agent", (binding,))

    def test_a_leaf_addressing_only_the_module_parameter_applies(self) -> None:
        binding = _binding("devel/review", "agent")

        tiers = _resolve_argument_routes(
            _config({"devel": {"review": {"agent": True}}}), "other", (binding,)
        )

        assert raw_values(tiers.upper) == {binding.key: True}

    def test_a_leaf_in_a_table_the_program_does_not_read_feeds_only_the_module_parameter(
        self,
    ) -> None:
        binding = _binding("devel/review", "agent")

        tiers = _resolve_argument_routes(
            _config({"devel": {"review": {"agent": True}}}),
            "agent",
            (binding,),
            command_paths=(("dv", "run"),),
        )

        assert raw_values(tiers.lower) == {binding.key: True}

    def test_a_positional_only_argument_is_not_addressed_by_the_program_table(self) -> None:
        binding = _binding("devel/review", "agent")

        tiers = _resolve_argument_routes(
            _config({"devel": {"review": {"agent": True}}}),
            "agent",
            (binding,),
            kind=ParamZone.POSITIONAL_ONLY,
        )

        assert raw_values(tiers.lower) == {binding.key: True}

    def test_an_ambiguous_name_set_only_in_unread_tables_does_not_error(self) -> None:
        binding = _binding("devel/review", "agent")

        tiers = _resolve_argument_routes(
            _config({"workflow": {"run": {"agent": True}}, "unrelated": {"agent": False}}),
            "agent",
            (binding,),
        )

        assert tiers.lower == {}
        assert raw_values(tiers.upper) == {_program().param_key("agent"): True}

    def test_a_manifest_leaf_does_not_feed_a_shadowed_module_parameter(self) -> None:
        """The program argument wins the bare name, so a manifest leaf names no module parameter."""
        binding = _binding("devel/review", "agent")

        tiers = _resolve_argument_routes(
            _config(), "agent", (binding,), package_config={"devel": {"review": {"agent": True}}}
        )

        assert binding.key not in tiers.lower
        assert raw_values(tiers.lower) == {_program().param_key("agent"): True}


class TestManifestConfigMergesBelowConfigFileRoutes:
    """A package manifest ``[config]`` value ranks below file routes, above module route."""

    def test_a_manifest_command_table_supplies_a_module_parameter(self) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            _config(),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            manifest=_manifest({"devel": {"review": {"verbose": True}}}),
        )

        assert raw_values(tiers.lower) == {binding.key: True}
        assert tiers.upper == {}

    def test_a_manifest_group_table_supplies_a_module_parameter(self) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            _config(),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            manifest=_manifest({"devel": {"verbose": True}}),
        )

        assert raw_values(tiers.lower) == {binding.key: True}

    def test_a_manifest_root_leaf_supplies_a_module_parameter(self) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            _config(),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            manifest=_manifest({"verbose": True}),
        )

        assert raw_values(tiers.lower) == {binding.key: True}

    def test_manifest_wins_over_the_file_module_route(self) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            _config({"logging": {"verbose": False}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            manifest=_manifest({"devel": {"review": {"verbose": True}}}),
        )

        assert raw_values(tiers.lower) == {binding.key: True}

    def test_a_file_program_route_wins_over_the_manifest(self) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            _config({"workflow": {"run": {"verbose": False}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            manifest=_manifest({"devel": {"review": {"verbose": True}}}),
        )

        assert raw_values(tiers.upper) == {binding.key: False}
        assert tiers.lower == {}

    def test_a_file_group_table_wins_over_the_manifest(self) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            _config({"devel": {"verbose": False}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            manifest=_manifest({"devel": {"review": {"verbose": True}}}),
        )

        assert raw_values(tiers.upper) == {binding.key: False}
        assert tiers.lower == {}

    def test_no_manifest_leaves_leaves_the_module_route_default(self) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            _config({"logging": {"verbose": True}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            manifest=_manifest(None),
        )

        assert raw_values(tiers.lower) == {binding.key: True}

    def test_a_cli_supplied_value_wins_over_the_manifest(self) -> None:
        """A parsed CLI/environment value forms ``upper`` and beats a manifest leaf in ``lower``,
        exactly like a program-route config value does."""
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            _config(),
            program,
            host_values({binding.key: False}),
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            manifest=_manifest({"devel": {"review": {"verbose": True}}}),
        )

        assert raw_values(tiers.upper) == {binding.key: False}
        assert tiers.lower == {}

    def test_a_manifest_same_tier_conflicting_spelling_errors(self) -> None:
        own = _binding("A/logging", "x")
        program = _program(closure=(ModuleId.from_path("app/main"), own.module))

        with pytest.raises(QualifiedConfigLookupError):
            resolve_param_values(
                _config(),
                program,
                {},
                entry_segments=("workflow",),
                command_paths=(("devel", "review"),),
                surface=_surface(program, (own,)),
                declared_params=(own,),
                manifest=_manifest({"devel": {"review": {"x": True, "logging.x": False}}}),
            )

    def test_a_manifest_ambiguous_bare_leaf_errors_like_a_config_file_one(self) -> None:
        """A manifest table setting a bare leaf two peer parameters claim is rejected too."""
        first = _binding("first/logging", "verbose")
        second = _binding("second/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), first.module, second.module))

        with pytest.raises(QualifiedConfigLookupError) as exc_info:
            resolve_param_values(
                _config(),
                program,
                {},
                entry_segments=("workflow",),
                command_paths=(("devel", "review"),),
                surface=_surface(program, (first, second)),
                declared_params=(first, second),
                manifest=_manifest({"devel": {"review": {"verbose": True}}}),
            )

        assert first.declaration_path in str(exc_info.value)
        assert second.declaration_path in str(exc_info.value)

    def test_a_manifest_group_table_ambiguous_leaf_errors(self) -> None:
        """The ambiguity check also reaches an inherited manifest group table."""
        first = _binding("first/logging", "verbose")
        second = _binding("second/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), first.module, second.module))

        with pytest.raises(QualifiedConfigLookupError):
            resolve_param_values(
                _config(),
                program,
                {},
                entry_segments=("workflow",),
                command_paths=(("devel", "review"),),
                surface=_surface(program, (first, second)),
                declared_params=(first, second),
                manifest=_manifest({"devel": {"verbose": True}}),
            )

    def test_a_manifest_root_ambiguous_leaf_errors(self) -> None:
        """The ambiguity check also reaches the manifest root."""
        first = _binding("first/logging", "verbose")
        second = _binding("second/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), first.module, second.module))

        with pytest.raises(QualifiedConfigLookupError):
            resolve_param_values(
                _config(),
                program,
                {},
                entry_segments=("workflow",),
                command_paths=(),
                surface=_surface(program, (first, second)),
                declared_params=(first, second),
                manifest=_manifest({"verbose": True}),
            )


class TestUnusedManifestLeafWarnings:
    """A manifest command-table leaf the selected program does not consume is reported."""

    @staticmethod
    def _resolve(
        package_config: Mapping[str, object],
        *,
        package_command_paths: frozenset[tuple[str, ...]] = frozenset(),
        command_paths: tuple[tuple[str, ...], ...] = (("devel", "review"),),
    ) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))
        resolve_param_values(
            _config(),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=command_paths,
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            package_command_paths=package_command_paths,
            manifest=_manifest(package_config),
        )

    def test_warns_for_a_command_table_leaf_naming_no_reachable_parameter(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._resolve({"devel": {"review": {"other.level": 1}}})

        reported = capsys.readouterr().err
        assert "other.level" in reported
        assert "devel.review" in reported

    def test_warns_for_a_command_table_leaf_the_program_signature_shadows(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))
        resolve_param_values(
            _config(),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            manifest=_manifest({"devel": {"review": {"verbose": True}}}),
        )

        assert "verbose" in capsys.readouterr().err

    def test_a_positional_only_argument_leaf_draws_exactly_one_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        positional = _argument("input", ParamZone.POSITIONAL_ONLY, TextType(), has_default=False)
        program = _program(parameters=(positional,))

        resolve_param_values(
            _config(),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            manifest=_manifest({"devel": {"review": {"input": "value", "typo": 1}}}),
        )

        lines = [line for line in capsys.readouterr().err.splitlines() if "'input'" in line]
        assert len(lines) == 1

    def test_a_consumed_leaf_draws_no_warning(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._resolve({"devel": {"review": {"logging.verbose": True}}})

        assert capsys.readouterr().err == ""

    def test_an_engine_setting_leaf_draws_no_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._resolve({"devel": {"review": {"trace": True}}})

        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize(
        "package_config",
        [{"devel": {"unrelated": True}}, {"unrelated": True}],
        ids=["group", "root"],
    )
    def test_an_inherited_table_leaf_draws_no_warning(
        self, package_config: Mapping[str, object], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A sibling command may be the one that consumes an inherited default."""
        self._resolve(package_config)

        assert capsys.readouterr().err == ""

    def test_a_table_with_a_registered_descendant_draws_no_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._resolve(
            {"devel": {"review": {"unrelated": True}}},
            package_command_paths=frozenset({("devel", "review"), ("devel", "review", "deep")}),
        )

        assert capsys.readouterr().err == ""


class TestProgramArgumentsResolveThroughTheOneChain:
    """A program argument reads the same tiers as any host parameter."""

    @staticmethod
    def _resolve(
        *,
        config: GeneralConfig | None = None,
        params: Mapping[HostParamKey, object] | None = None,
        positional: frozenset[FunctionParamKey] = frozenset(),
        package_config: TomlDict | None = None,
        argument: str = "limit",
    ) -> tuple[ParamValueTiers, FunctionParamKey]:
        program = _program(parameters=(_argument(argument, type_=IntType()),))
        tiers = resolve_param_values(
            _config() if config is None else config,
            program,
            host_values({} if params is None else params),
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            manifest=_manifest(package_config),
            positional=positional,
        )
        return tiers, program.param_key(argument)

    def test_a_manifest_leaf_supplies_a_program_argument(self) -> None:
        tiers, key = self._resolve(package_config={"devel": {"review": {"limit": 5}}})

        assert raw_values(tiers.lower) == {key: 5}
        assert tiers.upper == {}

    def test_a_manifest_root_leaf_supplies_a_program_argument(self) -> None:
        tiers, key = self._resolve(package_config={"limit": 5})

        assert raw_values(tiers.lower) == {key: 5}

    def test_the_program_route_beats_the_manifest(self) -> None:
        tiers, key = self._resolve(
            config=_config({"workflow": {"run": {"limit": 7}}}),
            package_config={"devel": {"review": {"limit": 5}}},
        )

        assert raw_values(tiers.upper) == {key: 7}
        assert tiers.lower == {}

    def test_a_supplied_value_beats_the_program_route_and_the_manifest(self) -> None:
        program_key = _program().param_key("limit")

        tiers, key = self._resolve(
            config=_config({"workflow": {"run": {"limit": 7}}}),
            params={program_key: "9"},
            package_config={"devel": {"review": {"limit": 5}}},
        )

        assert raw_values(tiers.upper) == {key: "9"}
        assert tiers.lower == {}
        assert tiers.supplied == {key}

    def test_a_positionally_bound_argument_takes_no_configured_value(self) -> None:
        key = _program().param_key("limit")

        tiers, _ = self._resolve(
            config=_config({"workflow": {"run": {"limit": 7}}}),
            positional=frozenset({key}),
            package_config={"limit": 5},
        )

        assert tiers.upper == {}
        assert tiers.lower == {}
        assert tiers.supplied == {key}

    def test_a_manifest_leaf_naming_a_program_argument_draws_no_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._resolve(package_config={"devel": {"review": {"limit": 5}}})

        assert capsys.readouterr().err == ""

    def test_a_manifest_leaf_lost_to_a_program_argument_feeds_only_the_argument(self) -> None:
        """The argument wins the bare name, so the engine setting of that name is not fed."""
        tiers, key = self._resolve(
            package_config={"devel": {"review": {"agent": True}}}, argument="agent"
        )

        assert raw_values(tiers.lower) == {key: True}

    def test_a_program_argument_and_a_surface_entry_never_conflict_with_themselves(self) -> None:
        """One table is the program route and a module route; distinct parameters still apply."""
        binding = _binding("devel/review", "other")

        tiers = _resolve_argument_routes(
            _config({"devel": {"review": {"limit": 3, "other": 4}}}), "limit", (binding,)
        )

        assert raw_values(tiers.upper) == {
            _program().param_key("limit"): 3,
            binding.key: 4,
        }


class TestConfiguredPathValuesAnchorToTheirDefiningFile:
    """A config-sourced value of a path-typed parameter resolves like an engine path key."""

    @staticmethod
    def _dirs(tmp_path: Path) -> tuple[Path, Path]:
        config_dir = tmp_path / "cfg"
        cwd = tmp_path / "cwd"
        config_dir.mkdir()
        cwd.mkdir()
        (config_dir / "data.txt").write_text("", encoding="utf-8")
        return config_dir, cwd

    @staticmethod
    def _file_config(config_dir: Path, cwd: Path, layer: Mapping[str, object]) -> GeneralConfig:
        return GeneralConfig.from_layers([toml_dict(layer)], [PathAnchor(config_dir, cwd)])

    def test_a_program_route_argument_anchors_to_its_config_file(self, tmp_path: Path) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        program = _program(parameters=(_argument("data", type_=TextType(), is_path=True),))

        tiers = resolve_param_values(
            self._file_config(config_dir, cwd, {"workflow": {"run": {"data": "data.txt"}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(),
            surface=_surface(program, ()),
            declared_params=(),
        )

        assert raw_values(tiers.upper) == {program.param_key("data"): str(config_dir / "data.txt")}

    def test_origins_and_ignored_key_warnings_name_the_defining_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        program = _program(parameters=(_argument("data", type_=TextType()),))
        data = program.param_key("data")

        tiers = resolve_param_values(
            self._file_config(config_dir, cwd, {"workflow": {"run": {"data": "x", "typo": 1}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            manifest=ManifestDefaults(
                {"devel": {"review": {"stray": 1}}}, PathAnchor(config_dir, cwd)
            ),
        )

        assert tiers.upper[data].origin == ValueOrigin.config(
            f"configuration key workflow.run.data in {config_dir / 'config.toml'}", config_dir
        )
        stray, typo = sorted(capsys.readouterr().err.splitlines(), key=lambda line: "typo" in line)
        assert "typo" in typo and str(config_dir / "config.toml") in typo
        assert "stray" in stray and str(config_dir / "package.toml") in stray

    def test_each_value_keeps_the_directory_of_the_source_that_sets_it(
        self, tmp_path: Path
    ) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        root = tmp_path / "pkg"
        program = _program(
            parameters=(
                _argument("data", type_=TextType()),
                _argument("out", type_=TextType()),
            )
        )
        data, out = (program.param_key(name) for name in ("data", "out"))

        tiers = resolve_param_values(
            self._file_config(config_dir, cwd, {"workflow": {"run": {"data": "x"}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            manifest=ManifestDefaults({"devel": {"review": {"out": "y"}}}, PathAnchor(root, cwd)),
        )

        values = {**tiers.lower, **tiers.upper}
        assert {key: item.origin.config_dir for key, item in values.items()} == {
            data: config_dir,
            out: root,
        }

    def test_a_group_table_argument_anchors_to_its_config_file(self, tmp_path: Path) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        program = _program(parameters=(_argument("data", type_=TextType(), is_path=True),))

        tiers = resolve_param_values(
            self._file_config(config_dir, cwd, {"devel": {"data": "data.txt"}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
        )

        assert raw_values(tiers.upper) == {program.param_key("data"): str(config_dir / "data.txt")}

    def test_a_module_route_parameter_anchors_to_its_config_file(self, tmp_path: Path) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        binding = _binding("A/logging", "data", TextType(), is_path=True)
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            self._file_config(config_dir, cwd, {"A": {"logging": {"data": "data.txt"}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
        )

        assert raw_values(tiers.lower) == {binding.key: str(config_dir / "data.txt")}

    def test_a_path_missing_beside_the_config_file_falls_back_to_the_invocation_directory(
        self, tmp_path: Path
    ) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        program = _program(parameters=(_argument("data", type_=TextType(), is_path=True),))

        tiers = resolve_param_values(
            self._file_config(config_dir, cwd, {"workflow": {"run": {"data": "other.txt"}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(),
            surface=_surface(program, ()),
            declared_params=(),
        )

        assert raw_values(tiers.upper) == {program.param_key("data"): str(cwd / "other.txt")}

    def test_a_manifest_value_anchors_to_the_package_directory(self, tmp_path: Path) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        program = _program(parameters=(_argument("data", type_=TextType(), is_path=True),))

        tiers = resolve_param_values(
            self._file_config(config_dir, cwd, {}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            manifest=ManifestDefaults({"data": "data.txt"}, PathAnchor(config_dir, cwd)),
        )

        assert raw_values(tiers.lower) == {program.param_key("data"): str(config_dir / "data.txt")}

    def test_a_manifest_path_missing_in_the_package_falls_back_to_the_invocation_directory(
        self, tmp_path: Path
    ) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        program = _program(parameters=(_argument("data", type_=TextType(), is_path=True),))

        tiers = resolve_param_values(
            self._file_config(config_dir, cwd, {}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            manifest=ManifestDefaults({"data": "other.txt"}, PathAnchor(config_dir, cwd)),
        )

        assert raw_values(tiers.lower) == {program.param_key("data"): str(cwd / "other.txt")}

    def test_a_manifest_module_parameter_and_engine_path_anchor_to_the_package_directory(
        self, tmp_path: Path
    ) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        binding = _binding("A/logging", "data", TextType(), is_path=True)
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        tiers = resolve_param_values(
            self._file_config(config_dir, cwd, {}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (binding,)),
            declared_params=(binding,),
            manifest=ManifestDefaults(
                {"data": "data.txt", "trace-file": "data.txt"}, PathAnchor(config_dir, cwd)
            ),
        )

        assert raw_values(split_engine_values(tiers.lower)[0]) == {
            binding.key: str(config_dir / "data.txt")
        }
        assert _engine(tiers.lower) == {"trace-file": str(config_dir / "data.txt")}

    def test_a_text_parameter_and_a_supplied_value_stay_as_written(self, tmp_path: Path) -> None:
        config_dir, cwd = self._dirs(tmp_path)
        program = _program(
            parameters=(
                _argument("note", type_=TextType()),
                _argument("data", type_=TextType(), is_path=True),
            )
        )

        tiers = resolve_param_values(
            self._file_config(
                config_dir, cwd, {"workflow": {"run": {"note": "data.txt", "data": "data.txt"}}}
            ),
            program,
            host_values({program.param_key("data"): "data.txt"}),
            entry_segments=("workflow",),
            command_paths=(),
            surface=_surface(program, ()),
            declared_params=(),
        )

        assert raw_values(tiers.upper) == {
            program.param_key("note"): "data.txt",
            program.param_key("data"): "data.txt",
        }


class TestOverlappingRoutesWarnOnce:
    """A leaf one route consumes draws no warning from another route reading the same table."""

    def test_a_program_argument_leaf_in_another_programs_function_route_is_declared(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agent = _function_binding("devel/review", "review", "agent")
        reached = _program(
            module="devel/review",
            name="review",
            parameters=(_argument("agent"), _argument("other", type_=IntType())),
        )
        program = _program(closure=(ModuleId.from_path("app/main"), agent.module))

        resolve_param_values(
            _config({"devel": {"review": {"review": {"other": 5, "bogus": 1}}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "other"),),
            surface=_surface(program, ()),
            declared_params=(agent,),
            declared_programs=(_declared(reached),),
        )

        err = capsys.readouterr().err
        assert "bogus" in err
        assert "'other'" not in err

    def test_a_module_route_leaf_is_not_warned_by_a_function_route_on_the_same_table(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        module_param = _binding("q/rv/refine", "other", IntType())
        function_param = _function_binding("q/rv", "refine", "steps", IntType())
        program = _program(closure=(ModuleId.from_path("app/main"),))

        tiers = _resolve_tiers(
            _config({"q": {"rv": {"refine": {"other": 6, "steps": 2, "bogus": 1}}}}),
            program,
            (module_param, function_param),
        )

        err = capsys.readouterr().err
        assert raw_values(tiers.lower) == {module_param.key: 6, function_param.key: 2}
        assert "bogus" in err
        assert "'other'" not in err
        assert "'steps'" not in err

    def test_a_command_group_leaf_consumed_by_the_program_is_not_warned_by_a_module_route(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        refine = _function_binding("devel/review", "refine", "steps", IntType())
        program = _program(
            closure=(ModuleId.from_path("app/main"), refine.module),
            parameters=(_argument("steps", type_=IntType()),),
        )

        tiers = resolve_param_values(
            _config({"review": {"steps": 6, "bogus": 1}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("review", "refine"),),
            surface=_surface(program, (refine,)),
            declared_params=(refine,),
            package_command_paths=frozenset({("review", "refine")}),
        )

        err = capsys.readouterr().err
        assert raw_values(tiers.upper) == {program.param_key("steps"): 6}
        assert "bogus" in err
        assert "'steps'" not in err


class TestNestedRouteTablesAreNotLeafValues:
    """A table at a leaf position that is a known route table is a route, never a value."""

    _COMMANDS = frozenset({("devel", "review"), ("devel", "other")})

    def test_a_command_table_is_not_a_group_table_leaf_value(self) -> None:
        program = _program(parameters=(_argument("other", type_=IntType()),))

        tiers = resolve_param_values(
            _config({"devel": {"other": {"agent": "x"}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            package_command_paths=self._COMMANDS,
        )

        assert tiers.upper == {}

    def test_a_command_table_is_not_a_manifest_group_table_leaf_value(self) -> None:
        program = _program(parameters=(_argument("other", type_=IntType()),))

        tiers = resolve_param_values(
            _config(),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            package_command_paths=self._COMMANDS,
            manifest=_manifest({"devel": {"other": {"agent": "x"}}}),
        )

        assert tiers.lower == {}

    def test_a_function_route_table_is_not_a_program_argument_value(self) -> None:
        refine = _function_binding("devel/review", "refine", "steps", IntType())
        program = _program(
            closure=(ModuleId.from_path("app/main"), refine.module),
            parameters=(_argument("refine", type_=IntType()),),
        )

        tiers = resolve_param_values(
            _config({"devel": {"review": {"refine": {"steps": 6}}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (refine,)),
            declared_params=(refine,),
            package_command_paths=self._COMMANDS,
        )

        assert tiers.upper == {}
        assert raw_values(tiers.lower) == {refine.key: 6}

    def test_a_scope_region_table_is_not_a_module_parameter_value(self) -> None:
        outer = _binding("A/logging", "cfg", IntType())
        inner = _binding("A/logging", "x", IntType(), scope_path=("cfg",))
        program = _program(closure=(ModuleId.from_path("app/main"), outer.module))

        values = _resolve(_config({"A": {"logging": {"cfg": {"x": 1}}}}), program, (outer, inner))

        assert values == {inner.key: 1}

    def test_an_unrelated_table_stays_a_leaf_value(self) -> None:
        program = _program(parameters=(_argument("cfg", type_=TextType()),))

        tiers = resolve_param_values(
            _config({"devel": {"cfg": {"a": 1}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(("devel", "review"),),
            surface=_surface(program, ()),
            declared_params=(),
            package_command_paths=self._COMMANDS,
            manifest=_manifest({"devel": {"cfg": {"b": 2}}}),
        )

        assert raw_values(tiers.upper) == {program.param_key("cfg"): {"a": 1}}


class TestOneLeafRoutePredicate:
    """Candidate scans, warnings and value resolution agree on which tables are routes."""

    _OPTS = DictType(TextType(), IntType())

    def test_a_table_valued_leaf_feeding_an_argument_and_a_module_parameter_is_rejected(
        self,
    ) -> None:
        binding = _binding("devel/review", "opts", self._OPTS)

        with pytest.raises(QualifiedConfigLookupError):
            _resolve_argument_routes(
                _config({"devel": {"review": {"opts": {"a": 1}}}}),
                "opts",
                (binding,),
                argument_type=self._OPTS,
            )

    def test_an_undeclared_table_valued_leaf_draws_a_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        program = _program(parameters=(_argument("opts", type_=self._OPTS),))

        _resolve(_config({"workflow": {"run": {"bogus": {"a": 1}}}}), program, ())

        assert "bogus" in capsys.readouterr().err

    def test_an_entry_function_name_table_is_an_undeclared_leaf_not_a_route(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        parameter = replace(_function_binding("app/main", "f", "n", IntType()), module=ENTRY_ID)
        program = _program(module=ENTRY_ID)

        values = _resolve(_config({"workflow": {"run": {"f": {"n": 7}}}}), program, (parameter,))

        assert values == {}
        assert "'f'" in capsys.readouterr().err

    def test_an_entry_function_qualified_leaf_applies(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        parameter = replace(_function_binding("app/main", "f", "n", IntType()), module=ENTRY_ID)
        program = _program(module=ENTRY_ID)

        values = _resolve(_config({"workflow": {"run": {"f.n": 7}}}), program, (parameter,))

        assert values == {parameter.key: 7}
        assert capsys.readouterr().err == ""


def test_an_undeclared_key_of_a_declaration_route_is_not_called_a_program_argument(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refine = _function_binding("devel/review", "refine", "steps", IntType())
    program = _program(closure=(ModuleId.from_path("app/main"), refine.module))

    _resolve(_config({"devel": {"review": {"refine": {"bogus": 1}}}}), program, (refine,))

    reported = capsys.readouterr().err
    assert "'bogus'" in reported
    assert "program argument" not in reported


class TestUndeclaredKeyReports:
    """A configured leaf draws a warning unless a parameter of its route declares it."""

    def test_an_undeclared_function_route_key_warns_and_a_declared_one_does_not(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        refine = _function_binding("devel/review", "refine", "steps", IntType())
        program = _program(closure=(ModuleId.from_path("app/main"), refine.module))

        values = _resolve(
            _config({"devel": {"review": {"refine": {"steps": 3, "bogus": 1}}}}),
            program,
            (refine,),
        )

        err = capsys.readouterr().err
        assert values == {refine.key: 3}
        assert "'bogus'" in err
        assert "'steps'" not in err

    def test_an_unreached_function_parameter_is_declared_by_its_route(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        refine = _function_binding("devel/review", "refine", "steps", IntType())
        program = _program(closure=(ModuleId.from_path("app/main"), refine.module))

        resolve_param_values(
            _config({"devel": {"review": {"refine": {"steps": 3}}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(),
            surface=_surface(program, ()),
            declared_params=(refine,),
        )

        assert capsys.readouterr().err == ""

    def test_a_program_route_accepts_every_spelling_of_every_parameter_kind(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        module_param = _binding("devel/review", "verbose")
        function_param = _function_binding("devel/review", "refine", "steps", IntType())
        unreached = _function_binding("devel/review", "spare", "limit", IntType())
        program = _program(
            closure=(ModuleId.from_path("app/main"), module_param.module),
            parameters=(_argument("target", type_=TextType()),),
        )
        table = {
            "target": "x",
            "verbose": True,
            "devel.review.refine.steps": 4,
            "limit": 5,
            "trace": True,
            "std.config.timeout": "1h",
        }

        resolve_param_values(
            _config({"workflow": {"run": table}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(),
            surface=_surface(program, (module_param, function_param)),
            declared_params=(module_param, function_param, unreached),
        )

        assert capsys.readouterr().err == ""

    def test_a_module_route_rejects_a_function_parameter_leaf_of_another_route(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        module_param = _binding("devel/review", "verbose")
        function_param = _function_binding("devel/review", "refine", "steps", IntType())
        program = _program(closure=(ModuleId.from_path("app/main"), module_param.module))

        _resolve(
            _config({"devel": {"review": {"steps": 3}}}), program, (module_param, function_param)
        )

        assert "'steps'" in capsys.readouterr().err


def _assert_warned(capsys: pytest.CaptureFixture[str], *expected: tuple[str, str]) -> None:
    """Assert one ignored-key warning line per expected ``(leaf, table)``, in order."""
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == len(expected)
    for line, (leaf, table) in zip(lines, expected, strict=True):
        assert leaf in line
        assert table in line


class TestUndeclaredKeyWarningsPerRouteKind:
    """A set leaf that no claimant of its table declares draws one warning, per route kind."""

    def test_a_program_route_leaf_is_warned_with_its_table(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        _resolve(_config({"workflow": {"run": {"stray": 1, "verbose": True}}}), program, (binding,))

        _assert_warned(capsys, ("stray", "workflow.run"))

    def test_a_declaration_route_leaf_is_warned_with_its_table(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        _resolve(_config({"A": {"logging": {"stray": 1, "verbose": True}}}), program, (binding,))

        _assert_warned(capsys, ("stray", "A.logging"))

    def test_a_manifest_leaf_is_warned_with_its_table(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        _tiers(
            _config(),
            program,
            (binding,),
            (("devel", "review"),),
            manifest=_manifest({"devel": {"review": {"stray": 1, "logging.verbose": True}}}),
        )

        _assert_warned(capsys, ("stray", "config.devel.review"))

    def test_a_leaf_set_in_two_tables_of_one_route_is_warned_once_for_the_first_table(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        binding = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), binding.module))

        _resolve(
            _config({"logging": {"stray": 1}}, {"A": {"logging": {"stray": 2}}}),
            program,
            (binding,),
        )

        _assert_warned(capsys, ("stray", "logging"))

    def test_an_unreached_parameters_leaf_is_declared_on_its_route_and_the_program_route(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        unreached = _binding("A/logging", "verbose")
        program = _program(closure=(ModuleId.from_path("app/main"), unreached.module))

        resolve_param_values(
            _config({"A": {"logging": {"verbose": 1}}, "workflow": {"run": {"verbose": 2}}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(),
            surface=_surface(program, ()),
            declared_params=(unreached,),
        )

        _assert_warned(capsys)

    def test_parameters_of_one_scope_route_share_one_report(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        first = _binding("A/logging", "trace", scope_path=("debug",))
        second = _binding("A/logging", "level", IntType(), scope_path=("debug",))
        program = _program(closure=(ModuleId.from_path("app/main"), first.module))

        values = _resolve(
            _config({"A": {"logging": {"debug": {"trace": True, "level": 2, "stray": 1}}}}),
            program,
            (first, second),
        )

        assert values == {first.key: True, second.key: 2}
        _assert_warned(capsys, ("stray", "A.logging.debug"))

    def test_a_colliding_declaration_route_value_is_applied_and_not_warned(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``[devel.review]`` is the command's table, yet a consumed leaf is no stray."""
        colliding = _binding("devel/review", "quiet")
        program = _program(closure=(colliding.module,))

        tiers = resolve_param_values(
            _config({"devel": {"review": {"quiet": True}}}),
            program,
            {},
            entry_segments=("app", "main"),
            command_paths=(("devel", "review"),),
            surface=_surface(program, (colliding,), frozenset({"--quiet"})),
            declared_params=(colliding,),
        )

        assert raw_values(tiers.lower) == {colliding.key: True}
        _assert_warned(capsys)


class TestDeclarationRoutesSharingATable:
    """Parameters of distinct declaration routes reading one table are ambiguous when set."""

    @staticmethod
    def _params() -> tuple[HostParamInfo, HostParamInfo]:
        return _binding("a/x", "p"), _binding("b/x", "p")

    def test_a_leaf_set_in_the_shared_table_is_rejected(self) -> None:
        first, second = self._params()

        with pytest.raises(QualifiedConfigLookupError) as exc_info:
            resolve_declaration_route_values(_config({"x": {"p": 1}}), (first, second))

        assert first.declaration_path in str(exc_info.value)
        assert second.declaration_path in str(exc_info.value)

    def test_an_unset_leaf_and_a_leaf_of_one_parameter_resolve(self) -> None:
        first, _ = self._params()
        other = _binding("b/x", "q")

        assert resolve_declaration_route_values(_config(), (first, other)) == {}
        assert resolve_declaration_route_values(_config({"x": {"q": 2}}), (first, other)) == {
            other.key: HostValue(2, _config_origin(None))
        }

    def test_the_quoted_module_anchor_resolves_it(self) -> None:
        first, second = self._params()

        values = resolve_declaration_route_values(_config({"a/x": {"p": 1}}), (first, second))

        assert values == {first.key: HostValue(1, _config_origin(None))}

    def test_an_unreached_parameter_is_no_claimant(self) -> None:
        reached, unreached = self._params()
        program = _program(closure=(ModuleId.from_path("app/main"), reached.module))

        tiers = resolve_param_values(
            _config({"x": {"p": 1}}),
            program,
            {},
            entry_segments=("workflow",),
            command_paths=(),
            surface=_surface(program, (reached,)),
            declared_params=(reached, unreached),
        )

        assert raw_values(tiers.lower) == {reached.key: 1}


class TestEngineSettingsAgainstModuleParameters:
    """An engine setting claims its ``[exec]`` leaf and only the program spellings it won."""

    @staticmethod
    def _program_with(*bindings: HostParamInfo) -> ProgramDeclInfo:
        return _program(closure=(ModuleId.from_path("app/main"), *(b.module for b in bindings)))

    def test_peer_parameters_claiming_an_engine_key_name_are_ambiguous_only_when_set(
        self,
    ) -> None:
        first = _binding("first/logging", "timeout", TextType())
        second = _binding("second/logging", "timeout", TextType())
        program = self._program_with(first, second)

        unset = _tiers(_config(), program, (first, second))
        qualified = _tiers(
            _config({"workflow": {"run": {"std.config.timeout": "30s"}}}), program, (first, second)
        )
        with pytest.raises(QualifiedConfigLookupError) as exc_info:
            _tiers(_config({"workflow": {"run": {"timeout": "30s"}}}), program, (first, second))

        assert unset.upper == {}
        assert _engine(qualified.upper) == {"timeout": "30s"}
        assert first.declaration_path in str(exc_info.value)
        assert second.declaration_path in str(exc_info.value)

    def test_a_param_shadowing_an_engine_leaf_and_the_setting_each_take_their_own_table(
        self,
    ) -> None:
        binding = _binding("A/logging", "timeout", TextType())
        program = self._program_with(binding)

        declared = _tiers(
            _config({"exec": {"timeout": "30s"}, "A": {"logging": {"timeout": "9s"}}}),
            program,
            (binding,),
        )
        qualified = _tiers(
            _config(
                {
                    "A": {"logging": {"timeout": "9s"}},
                    "workflow": {"run": {"std.config.timeout": "30s"}},
                }
            ),
            program,
            (binding,),
        )

        assert declared.lower[binding.key].value == "9s"
        assert _engine(declared.lower) == {"timeout": "30s"}
        assert qualified.lower[binding.key].value == "9s"
        assert _engine(qualified.upper) == {"timeout": "30s"}
