"""Reads the commands that a package's programs register, from the syntax of its modules."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from agnette.agl.attributes import ProgramRegistration
from agnette.agl.diagnostics import AglError
from agnette.agl.modules.errors import ModuleReadError
from agnette.agl.modules.ids import ModuleId
from agnette.agl.modules.loader import load_parsed_module
from agnette.agl.recursion import frontend_recursion_boundary
from agnette.agl.scope import recognize_program_registration
from agnette.agl.syntax.module_constants import ModuleConstants
from agnette.agl.syntax.nodes import FuncDef, Program, scope_names, static_function_items
from agnette.packages.discipline import located, package_module_files
from agnette.packages.errors import DisciplineError
from agnette.packages.manifest import CommandSpec, program_reference
from agnette.packages.model import PackageInfo

__all__ = ["scan_source_commands"]


def scan_source_commands(
    package: PackageInfo,
) -> tuple[dict[str, CommandSpec], dict[str, str], dict[str, str]]:
    """Return *package*'s source-registered commands, their aliases and its programs' prose.

    The documentation is keyed by ``MODULE::DECL`` reference, so a command the
    manifest declares for one of these programs takes its prose too. Raises
    :class:`DisciplineError` for a module that cannot be read or parsed, an invalid
    ``@command`` attribute, or a path or alias registered twice.
    """
    specs: dict[str, CommandSpec] = {}
    aliases: dict[str, str] = {}
    docs: dict[str, str] = {}
    for module_id, path in package_module_files(package).items():
        for reference, registration in _module_programs(module_id, path):
            if registration.doc is not None:
                docs[reference] = registration.doc
            if registration.command is None:
                continue
            owner = specs.get(registration.command)
            if owner is not None:
                raise DisciplineError(
                    f"command path {registration.command!r} is registered by both "
                    f"{owner.program!r} and {reference!r}"
                )
            specs[registration.command] = CommandSpec(program=reference, doc=registration.doc)
            for alias in registration.command_aliases:
                if alias in aliases:
                    raise DisciplineError(
                        f"command alias {alias!r} is registered for both "
                        f"{aliases[alias]!r} and {registration.command!r}"
                    )
                aliases[alias] = registration.command
    return specs, aliases, docs


def _module_programs(module_id: ModuleId, path: Path) -> Iterator[tuple[str, ProgramRegistration]]:
    """Yield ``(program reference, registration)`` for one module's programs."""
    program = _parse_module(module_id, path)
    constants = ModuleConstants(program)
    try:
        registrations = [
            (function, recognize_program_registration(function, constants))
            for function in static_function_items(program.body.items)
            if function.is_program
        ]
    except AglError as exc:
        raise DisciplineError(f"invalid attribute: {located(exc)}") from exc
    for function, registration in registrations:
        yield _declaration_reference(module_id, function), registration


def _parse_module(module_id: ModuleId, path: Path) -> Program:
    """Return one module's AST from the shared parsed-module cache.

    Discovery keys the same cache the module loader keys, so a module parsed
    for a command scan is the one a later graph load reuses, and a module the
    loader already parsed is never parsed again here.
    """
    try:
        with frontend_recursion_boundary():
            return load_parsed_module(module_id, path).program
    except ModuleReadError as exc:
        raise DisciplineError(str(exc)) from exc
    except AglError as exc:
        raise DisciplineError(
            f"cannot parse package module {module_id.path_str()}: {located(exc)}"
        ) from exc


def _declaration_reference(module_id: ModuleId, function: FuncDef) -> str:
    """Return the ``MODULE::DECL`` reference a manifest command names for *function*."""
    return program_reference(module_id.segments, (*scope_names(function.scope_path), function.name))
