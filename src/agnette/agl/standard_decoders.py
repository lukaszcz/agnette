"""Engine-setting decoders over the standard library's ``builtin`` declarations.

The declarations own the host spellings (``@name``) of the types the engine settings
have. ``std/config`` declares the settings, so its import closure declares every such
type: a program that loaded it supplies the spellings, and for any other program the host
reads the same closure from the module roots. One source serves both, so the accepted
spellings never depend on what a program imports.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from functools import cached_property
from typing import TYPE_CHECKING

from agnette.agl.modules.ids import STD_CONFIG_ID, ModuleId
from agnette.agl.semantics.engine_keys import ENGINE_KEY_TYPES
from agnette.config.engine_keys import DECLARATION_VALUED_ENGINE_KEYS

if TYPE_CHECKING:
    from agnette.agl.ir.contracts import ParamDecoder
    from agnette.agl.modules.roots import RootSet
    from agnette.agl.scope.program import ResolvedModule
    from agnette.agl.scope.symbols import ModuleResolution

__all__ = ["StandardEngineDecoders", "standard_engine_candidates"]


class StandardEngineDecoders(Mapping[str, "ParamDecoder"]):
    """Every engine setting's host-value decoder, by setting name.

    A setting whose values name ``builtin`` declarations' members
    (:data:`~agnette.config.engine_keys.DECLARATION_VALUED_ENGINE_KEYS`) decodes over
    the declarations of ``std/config``'s import closure: those among *loaded*, else the
    closure read from *roots* on first use. Any other setting decodes over *loaded* alone.
    """

    def __init__(self, loaded: Mapping[ModuleId, ResolvedModule], roots: RootSet) -> None:
        self._loaded = {module_id: module.resolved for module_id, module in loaded.items()}
        self._roots = roots

    def __getitem__(self, name: str) -> ParamDecoder:
        standard = name in DECLARATION_VALUED_ENGINE_KEYS and STD_CONFIG_ID not in self._loaded
        return (self._over_standard if standard else self._over_loaded)[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._over_loaded)

    def __len__(self) -> int:
        return len(self._over_loaded)

    @cached_property
    def _over_loaded(self) -> dict[str, ParamDecoder]:
        return _decoders(self._loaded)

    @cached_property
    def _over_standard(self) -> dict[str, ParamDecoder]:
        return _decoders({**_standard_config_closure(self._roots), **self._loaded})


def standard_engine_candidates(name: str, roots: RootSet) -> tuple[str, ...]:
    """Return engine setting *name*'s completion candidates, over *roots*' standard library."""
    from agnette.agl.semantics.completion import derived_candidates
    from agnette.agl.semantics.type_table import create_seeded_type_table
    from agnette.agl.typecheck.builtin_contracts import loaded_builtin_names

    table = create_seeded_type_table(loaded_builtin_names(_standard_config_closure(roots)))
    return derived_candidates(ENGINE_KEY_TYPES[name], table)


def _decoders(resolutions: Mapping[ModuleId, ModuleResolution]) -> dict[str, ParamDecoder]:
    from agnette.agl.type_schema import engine_setting_decoders
    from agnette.agl.typecheck.builtin_contracts import loaded_builtin_names

    return engine_setting_decoders(loaded_builtin_names(resolutions))


def _standard_config_closure(roots: RootSet) -> dict[ModuleId, ModuleResolution]:
    """Load and scope-resolve ``std/config``'s import closure from *roots*.

    Empty when it does not resolve there, which leaves the declared member names.
    """
    from agnette.agl.diagnostics import AglError
    from agnette.agl.modules.loader import build_repl_graph
    from agnette.agl.parser import parse_program_seeded
    from agnette.agl.scope.program import resolve_program

    program, next_id = parse_program_seeded(
        f"import {'/'.join(STD_CONFIG_ID.segments)}\n", start_id=0
    )
    try:
        graph, _next_id, _loaded = build_repl_graph(
            program,
            next_id,
            path=None,
            cached={},
            roots=roots,
            default_stdlib=False,
            source_text="",
        )
        resolved = resolve_program(graph)
    except AglError:
        return {}
    return {module_id: module.resolved for module_id, module in resolved.modules.items()}
