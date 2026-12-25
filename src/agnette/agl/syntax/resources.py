"""Static validation and link-time resolution of resource builtin paths."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from agnette.agl.syntax.nodes import CallArg, CallFields, StringLit
from agnette.agl.syntax.spans import SourceSpan
from agnette.core.path import display_path, is_portable_relative_path
from agnette.util.unicode import surrogate_index, visible_text


class ResourceError(ValueError):
    """Raised when a resource call cannot be safely resolved."""

    def __init__(self, message: str, *, span: SourceSpan | None = None) -> None:
        super().__init__(message)
        self.span = span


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


def resolve_resource(anchor: Path | None, relative_path: str | None) -> Path:
    """Resolve a checked resource under *anchor*, requiring an existing target."""
    if anchor is None:
        raise ResourceError(
            "'resource()' and 'resource-dir()' need a module file to anchor against; "
            "inline sources and REPL entries have none."
        )
    root = anchor.resolve()
    target = root if relative_path is None else (root / PurePosixPath(relative_path)).resolve()
    target_text = str(target)
    if surrogate_index(target_text) is not None:
        raise ResourceError(f"Resource target is not valid Unicode: {visible_text(target_text)}.")
    if not target.is_relative_to(root):
        raise ResourceError(f"Resource target '{relative_path}' escapes its anchor directory.")
    if not target.exists():
        raise ResourceError(f"Resource target does not exist: {display_path(target)}.")
    return target


def _validate_relative_path(path: str) -> None:
    if not is_portable_relative_path(path):
        raise ResourceError("'resource()' path must be a relative forward-slash path without '..'.")
