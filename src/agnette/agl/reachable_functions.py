"""Removal of the functions nothing in a linked program can call.

Linking keeps every function of every loaded module, most of them the standard library's. A
compiled entry serves fixed programs, so what none of them reaches is only loaded and
installed, never run.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from enum import Enum
from operator import attrgetter
from typing import cast

from agnette.agl.ir.ids import FunctionId, Location, SymbolId
from agnette.agl.ir.program import ExecutableProgram, installed_function
from agnette.util.reflection import field_names

__all__ = ["without_unreachable_functions"]

_LEAVES = (str, int, bytes, Enum, Location)

type _Reader = Callable[[object], Iterable[object]]
_READERS: dict[type[object], _Reader | None] = {}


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
        cls = type(part)
        if cls not in _READERS:
            _READERS[cls] = _reader(part)
        parts = _READERS[cls]
        if parts is None:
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
            pending += parts(part)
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


def _reader(value: object) -> _Reader | None:
    """What reads the direct parts of any piece of IR or table of the type of *value*.

    ``None`` if it is a leaf.
    """
    if isinstance(value, Mapping):
        return _entries
    if isinstance(value, tuple | frozenset):
        return cast(_Reader, iter)
    names = field_names(value)
    if not names or isinstance(value, _LEAVES):
        return None
    read = cast("Callable[[object], object]", attrgetter(*names))
    # Of one name, it reads the bare part.
    return cast(_Reader, read) if len(names) > 1 else lambda value: (read(value),)


def _entries(value: object) -> Iterable[object]:
    table = cast("Mapping[object, object]", value)
    return (*table.keys(), *table.values())
