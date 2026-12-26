"""Static reachability of declarations over per-module reference summaries."""

from __future__ import annotations

from collections import deque

from agnette.agl.ir.static_keys import Reachable, StaticBindingKey
from agnette.agl.scope.symbols import DeclarationKey
from agnette.agl.typecheck.program import CheckedProgram
from agnette.agl.typecheck.references import FieldDefaultKey


def reachable_from(checked: CheckedProgram, *roots: DeclarationKey) -> Reachable:
    """Breadth-first walk of the reference summaries from *roots*.

    Follows callable bodies, parameter and field defaults, and static initializers.
    """
    functions = set(roots)
    params: set[StaticBindingKey] = set()
    bindings: set[StaticBindingKey] = set()
    field_defaults: set[FieldDefaultKey] = set()
    pending = deque(checked.modules[root[0]].declaration_references[root] for root in functions)
    while pending:
        refs = pending.popleft()
        for function in refs.functions - functions:
            functions.add(function)
            pending.append(checked.modules[function[0]].declaration_references[function])
        for param in refs.params - params:
            params.add(param)
            pending.append(checked.modules[param[0]].binding_references[param])
        for binding in refs.bindings - bindings:
            bindings.add(binding)
            pending.append(checked.modules[binding[0]].binding_references[binding])
        for key in refs.field_defaults - field_defaults:
            field_defaults.add(key)
            module = checked.modules.get(key[0])
            # Reserved nominals may have host-constant defaults with no source summary.
            if module is not None and (default := module.field_default_references.get(key)):
                pending.append(default)
    return Reachable(frozenset(functions), frozenset(params))
