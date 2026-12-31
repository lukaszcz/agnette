"""Static validation of resource builtin calls."""

from __future__ import annotations

from agnette.agl.syntax.nodes import CallArg, CallFields, StringLit
from agnette.agl.syntax.resource_targets import ResourceError as ResourceError
from agnette.agl.syntax.resource_targets import resolve_resource as resolve_resource
from agnette.core.path import is_portable_relative_path


def resource_path[A: CallArg](call: CallFields[A], *, is_directory: bool) -> str | None:
    """Validate *call* syntax and return its relative path, if it has one."""
    if is_directory:
        if call.type_args or call.evidence or call.args or call.named_args:
            raise ResourceError("'resource-dir()' accepts no arguments.")
        return None
    if (
        call.type_args
        or call.evidence
        or len(call.args) != 1
        or call.named_args
        or not isinstance(call.args[0], StringLit)
    ):
        raise ResourceError("'resource()' requires exactly one text literal argument.")
    path = call.args[0].value
    _validate_relative_path(path)
    return path


def _validate_relative_path(path: str) -> None:
    if not is_portable_relative_path(path):
        raise ResourceError("'resource()' path must be a relative forward-slash path without '..'.")
