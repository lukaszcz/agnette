"""Resolution of resource paths to existing files, free of the syntax tree."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from agnette.agl.syntax.spans import SourceSpan
from agnette.core.path import display_path
from agnette.util.unicode import surrogate_index, visible_text


class ResourceError(ValueError):
    """Raised when a resource call cannot be safely resolved."""

    def __init__(self, message: str, *, span: SourceSpan | None = None) -> None:
        super().__init__(message)
        self.span = span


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
