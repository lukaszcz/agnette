"""Compiles an entry for a host, or serves the compilation kept from an earlier run."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from agnette.agl import entry_cache
from agnette.agl.warning_policy import WarningPolicy
from agnette.core import fs

if TYPE_CHECKING:
    from pathlib import Path

    from agnette.agl.compiled_entry import CompiledEntry
    from agnette.agl.diagnostics import Diagnostic
    from agnette.agl.modules.roots import RootSet
    from agnette.agl.scope.program import ResolvedProgram

__all__ = ["compile_entry", "compile_entry_file"]


def compile_entry(
    source: str,
    *,
    entry_path: "Path | None",
    roots: "RootSet",
    default_stdlib: bool = True,
    warning_policy: WarningPolicy | None = None,
    inline_code: bool = False,
) -> "CompiledEntry":
    """Compile the entry *source* with every module it loads from *roots*.

    An entry file's successful compilation is kept in the artifact cache, and served from
    there while a new one would read the same files. *entry_path* is ``None`` for a source
    without a file, which is always compiled; *inline_code* gives it the synthetic entry of
    ``agm exec -c``. Failures are the entry's diagnostics; nothing is raised for them.
    """
    policy = WarningPolicy() if warning_policy is None else warning_policy
    key = (
        None
        if entry_path is None
        else entry_cache.EntryKey(entry_path.resolve(), roots, default_stdlib, policy)
    )
    if key is not None:
        kept = entry_cache.load(key, source)
        if kept is not None:
            return kept
    from agnette.agl.pipeline import PipelineDriver

    driver = PipelineDriver(
        get_sandbox_context=None, resolve_agent_spec=None, warning_policy=policy
    )
    prepared = driver.prepare_parsed_entry(
        driver.parse_entry(source, entry_path=entry_path, inline_code=inline_code),
        roots=roots,
        default_stdlib=default_stdlib,
    )
    entry = driver.compile_entry(prepared)
    if key is not None and entry.linked is not None:
        entry_cache.store(key, entry, cast("ResolvedProgram", prepared.resolved).graph)
    return entry


def compile_entry_file(
    path: "Path",
    roots: "RootSet",
    *,
    default_stdlib: bool = True,
    warning_policy: WarningPolicy | None = None,
) -> "tuple[Diagnostic, ...]":
    """Compile the entry file *path* under *roots* ahead of its first run.

    Returns the errors that prevent running it, and none if it compiled and is kept for
    :func:`compile_entry`. Raises ``OSError`` or ``UnicodeDecodeError`` if *path* cannot be
    read.
    """
    entry = compile_entry(
        fs.read_text(path),
        entry_path=path,
        roots=roots,
        default_stdlib=default_stdlib,
        warning_policy=warning_policy,
    )
    return (*entry.diagnostics, *entry.lowering_failure)
