"""Removal of the functions nothing in a linked program can call.

Linking keeps every function of every loaded module, most of them the standard library's. A
compiled entry serves fixed programs, so what none of them reaches is only loaded and
installed, never run.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from enum import Enum
from typing import cast

from agnette.agl.ir.ids import FunctionId, Location, SymbolId
from agnette.agl.ir.program import ExecutableProgram, installed_function
from agnette.util.reflection import field_names

__all__ = ["without_unreachable_functions"]

_LEAVES = (str, int, bytes, Enum, Location)


def without_unreachable_functions(program: ExecutableProgram) -> ExecutableProgram:
    """Return *program* without the functions, and their symbols, that nothing else names.

    Everything but a function is kept and may name one: initializers with effects or values,
    declared defaults, evidence, host parameters, and every program and test.
    """
    initializers = [node for module in program.modules.values() for node in module.initializers]
    bindings = {
        program.functions[function].function_symbol: node
        for node in initializers
        if (function := installed_function(program, node)) is not None
    }
    removable = ("functions", "symbols", "modules")
    pending: list[object] = [
        cast(object, getattr(program, name))
        for name in field_names(program)
        if name not in removable
    ]
    pending += (node for node in initializers if installed_function(program, node) is None)
    functions: set[FunctionId] = set()
    symbols: set[SymbolId] = set()
    # By identity: equal parts at different locations are distinct, and hashing them is deep.
    walked: set[int] = set()
    while pending:
        part = pending.pop()
        if isinstance(part, _LEAVES):
            continue
        if isinstance(part, FunctionId):
            if part not in functions:
                functions.add(part)
                pending.append(program.functions[part])
        elif isinstance(part, SymbolId):
            if part not in symbols:
                symbols.add(part)
                pending += (program.symbols[part], bindings.get(part))
        elif id(part) not in walked:
            walked.add(id(part))
            pending += _parts(part)
    kept = {None, *functions}
    return replace(
        program,
        functions={key: value for key, value in program.functions.items() if key in functions},
        symbols={key: value for key, value in program.symbols.items() if key in symbols},
        modules={
            key: replace(
                module,
                initializers=tuple(
                    node
                    for node in module.initializers
                    if installed_function(program, node) in kept
                ),
            )
            for key, module in program.modules.items()
        },
    )


def _parts(value: object) -> Iterable[object]:
    """The direct parts of a piece of IR or of a table."""
    if isinstance(value, Mapping):
        table = cast("Mapping[object, object]", value)
        return (*table.keys(), *table.values())
    if isinstance(value, tuple | frozenset):
        return cast("Iterable[object]", value)
    return (cast(object, getattr(value, name)) for name in field_names(value))
