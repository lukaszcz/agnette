"""An entry module compiled with everything it loads, as data a host can run.

:class:`CompiledEntry` is the one product of the compiler that running, describing and
completing a program read. It serves every ``program def`` of the entry and holds no syntax
tree, resolution or checked module, so :mod:`agnette.agl.entry_cache` can keep it across
processes and a run served from there loads no compiler pass.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from agnette.agl.diagnostics import Diagnostic
from agnette.agl.ir.static_keys import FunctionParamKey
from agnette.agl.runtime.engine_config import engine_setting_params
from agnette.agl.runtime.types import HostParamInfo, ProgramDeclInfo
from agnette.util.graph import reachable_nodes

if TYPE_CHECKING:
    from pathlib import Path

    from agnette.agl.ir.contracts import ParamDecoder
    from agnette.agl.ir.program import ExecutableProgram
    from agnette.agl.ir.static_keys import HostParamKey
    from agnette.agl.modules.ids import ModuleId
    from agnette.agl.modules.roots import RootSet

__all__ = ["Companion", "CompiledEntry", "LinkedProgram", "ProgramInventory"]


@dataclass(frozen=True, slots=True)
class ProgramInventory:
    """The programs and host parameters of an entry's static compilation.

    Reports every ``program def`` declaration with its own typed
    value-parameter signature (``ProgramDeclInfo.parameters``), plus each
    checked module's static parameter inventory. :meth:`params_for` projects
    that inventory through one program's static reachability without another
    static pass. ``diagnostics`` are the errors that stopped the static passes,
    empty on success; ``warnings`` those the warning policy reports.
    """

    programs: tuple[ProgramDeclInfo, ...]
    diagnostics: tuple[Diagnostic, ...]
    warnings: tuple[Diagnostic, ...]
    # Per checked module: its module parameters, then its functions' parameters.
    host_params: Mapping["ModuleId", tuple[HostParamInfo, ...]] = field(default_factory=dict)

    def params_for(self, program: ProgramDeclInfo) -> tuple[HostParamInfo, ...]:
        """Return the host parameters of *program*.

        Its reached module and function parameters (closure modules first), then
        the engine settings. *program*'s own parameters are program arguments.
        """
        return (*self._params(program, include_closure=False), *engine_setting_params())

    def declared_params_for(self, program: ProgramDeclInfo) -> tuple[HostParamInfo, ...]:
        """Return the module and function parameters *program*'s closure declares or reaches.

        A superset of :meth:`params_for` for declaration-route diagnostics, which
        accept a key whether or not the program references the parameter.
        """
        return self._params(program, include_closure=True)

    def all_params(self) -> tuple[HostParamInfo, ...]:
        """Return every checked module's module and function parameters."""
        return tuple(param for params in self.host_params.values() for param in params)

    def declared_programs_for(self, program: ProgramDeclInfo) -> tuple[ProgramDeclInfo, ...]:
        """Return the other programs declared by *program*'s closure modules."""
        closure = frozenset(program.closure)
        return tuple(
            other for other in self.programs if other is not program and other.module in closure
        )

    def _params(
        self, program: ProgramDeclInfo, *, include_closure: bool
    ) -> tuple[HostParamInfo, ...]:
        """Select inventory entries the program reaches, or also every closure module declares.

        Closure modules come first, in order, then the others; a module's
        parameters precede its functions'.
        *program*'s own function parameters are skipped.
        """
        closure = frozenset(program.closure)
        own = program.declaration_key
        reachable = program.reachable
        selected: list[HostParamInfo] = []
        for module_id in (*program.closure, *(m for m in self.host_params if m not in closure)):
            declared = include_closure and module_id in closure
            for param in self.host_params.get(module_id, ()):
                function = (
                    param.key.declaration_key if isinstance(param.key, FunctionParamKey) else None
                )
                if function == own:
                    continue
                if function is None:
                    reached = param.key in reachable.params
                else:
                    reached = function in reachable.functions
                if declared or reached:
                    selected.append(param)
        return tuple(selected)


@dataclass(frozen=True, slots=True)
class Companion:
    """The Python companion of one module and the externs the module resolves in it.

    ``generation`` identifies the source version of the module, and ``externs``
    are the companion names of its ``extern def`` declarations, sorted.
    """

    module_id: "ModuleId"
    path: "Path"
    generation: int
    externs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LinkedProgram:
    """A lowered program and what a host needs to run its code.

    ``adjacency`` holds the module graph's dependency edges. ``companions`` are in
    module order. ``engine_decoders`` decodes each engine setting's host value.
    ``completion_modules`` gives, for each host parameter completed by a custom
    ``Complete``, the modules that instance can reach through imports. ``roots`` are the
    invocation's module roots.
    """

    executable: "ExecutableProgram"
    adjacency: Mapping["ModuleId", tuple["ModuleId", ...]]
    companions: tuple[Companion, ...]
    engine_decoders: Mapping[str, "ParamDecoder"]
    completion_modules: Mapping["HostParamKey", frozenset["ModuleId"]]
    roots: "RootSet"

    def select(self, program: ProgramDeclInfo) -> "LinkedProgram":
        """Return this program restricted to what running *program* reaches."""
        return replace(
            self, executable=select_program_inventory(self.executable, self.adjacency, program)
        )


@dataclass(frozen=True, slots=True)
class CompiledEntry(ProgramInventory):
    """An entry module's inventory and linked program.

    ``linked`` is ``None`` if a static pass or lowering failed. ``lowering_failure`` holds
    the diagnostics of a failed lowering, which leaves the inventory usable.
    """

    linked: LinkedProgram | None = None
    lowering_failure: tuple[Diagnostic, ...] = ()


def select_program_inventory(
    executable: "ExecutableProgram",
    adjacency: "Mapping[ModuleId, tuple[ModuleId, ...]]",
    program: ProgramDeclInfo,
) -> "ExecutableProgram":
    """Restrict an executable to *program*'s runtime-reachable modules and reachable params.

    *adjacency* holds the dependency edges of the program's modules.

    ``program_configs`` is left whole: it is already keyed by each program
    def's own linked symbol, so ``_evaluate_program_config`` selects the
    right entry (or none) by symbol without narrowing the table, and a
    forced re-lower of an already-selected executable would otherwise make
    a sibling program def's entry look newly narrowed away rather than
    simply absent.
    """
    runtime_reachable = frozenset(reachable_nodes(program.module, adjacency.__getitem__))
    params = program.reachable.params
    function_bindings = {
        key: slot
        for key, slot in executable.function_param_bindings.items()
        if key.declaration_key in program.reachable.functions
    }
    keys = params | function_bindings.keys()
    return replace(
        executable,
        entry_module=program.module,
        modules={
            mid: module for mid, module in executable.modules.items() if mid in runtime_reachable
        },
        param_bindings={
            key: symbol for key, symbol in executable.param_bindings.items() if key in params
        },
        function_param_bindings=function_bindings,
        param_decoders={
            key: decoder for key, decoder in executable.param_decoders.items() if key in keys
        },
        param_spans={key: span for key, span in executable.param_spans.items() if key in keys},
    )
