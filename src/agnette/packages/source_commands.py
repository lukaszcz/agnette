"""Discovery of the commands a package's own programs register.

A ``program def`` may register itself as a package command via ``@command``
(see :mod:`agnette.agl.attributes`), and every command's prose is the ``@doc`` of
the program behind it — the manifest authors none. Discovery reads only the
AST of every module in a package's own module tree — no scope resolution, no
dependency graph — so a source tree yields its command table, documentation
included, without paying for a full compile (:mod:`agnette.packages.source_scan`).
The table is kept in the artifact cache for as long as the module files and their
contents stay the same, so a repeated command of a development package loads no parser.

The result merges into the manifest before anything else (install, ``pkg
check``, archive creation) sees it, so every downstream consumer reads one
complete command table and an immutable store package is never rescanned.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import cast

from agnette.agl import artifact_serialization
from agnette.core import fs
from agnette.packages.errors import DisciplineError
from agnette.packages.manifest import CommandSpec, ManifestError, validate_command_set
from agnette.packages.model import PackageInfo

__all__ = [
    "complete_packages",
    "package_with_source_commands",
    "package_with_source_commands_or_declared",
]

_KIND = "commands"

# The digest of each module file, then the command programs, aliases and prose they give.
type _KeptScan = tuple[dict[str, bytes], dict[str, str], dict[str, str], dict[str, str]]


def package_with_source_commands(package: PackageInfo) -> PackageInfo:
    """Return *package* with its manifest's command table completed from its own source.

    Its programs' ``@command`` registrations merge in, and every command whose
    program lives in this package — registered in source or declared by the
    manifest — takes that program's ``@doc`` as its prose. A path a program
    discovers that the manifest's own ``[commands]`` table also declares is
    legal only when both name the same program; an installed manifest's baked
    table therefore merges back in unchanged and its content hash stays
    stable. Two programs claiming one path is still rejected. The merged
    manifest then runs :func:`agnette.packages.manifest.validate_command_set`
    unconditionally, even when no program registers anything, since a lenient
    :func:`agnette.packages.manifest.load_manifest` load defers that validation in
    every case — so a conflict with ``[aliases]`` or a now-unsatisfiable
    command group is caught here rather than by a downstream reader that can
    no longer report where the merge happened.

    Raises :class:`DisciplineError` for a module that cannot be read, decoded,
    or parsed, an invalid ``@command`` attribute, two programs claiming the
    same command path, a discovered path that conflicts with a different
    manifest registration, or a merged manifest that fails its own
    consistency rules. The returned package always carries
    ``commands_complete=True``.
    """
    discovered, source_aliases, docs = _source_commands(package)
    manifest = package.manifest
    conflicting = sorted(
        path
        for path in discovered.keys() & manifest.commands.keys()
        if manifest.commands[path].program != discovered[path].program
    )
    if conflicting:
        path = conflicting[0]
        raise DisciplineError(
            f"command path {path!r} is registered by both the package manifest and "
            f"program {discovered[path].program!r}"
        )
    commands = {
        path: _documented(spec, docs) for path, spec in {**manifest.commands, **discovered}.items()
    }
    aliases = dict(manifest.aliases)
    for alias, target in source_aliases.items():
        if alias in aliases and aliases[alias] != target:
            raise DisciplineError(
                f"command alias {alias!r} names {aliases[alias]!r} in the package manifest "
                f"but {target!r} in a program's @command"
            )
        aliases[alias] = target
    if commands != manifest.commands or aliases != manifest.aliases:
        manifest = replace(manifest, commands=commands, aliases=aliases)
    try:
        validate_command_set(manifest)
    except ManifestError as exc:
        raise DisciplineError(str(exc)) from exc
    if manifest is package.manifest and package.commands_complete:
        return package
    return replace(package, manifest=manifest, commands_complete=True)


def package_with_source_commands_or_declared(package: PackageInfo) -> PackageInfo:
    """Complete *package*'s command table from source, tolerating a failed scan.

    Live source may be mid-edit, so a :class:`DisciplineError` here falls back
    to *package*'s own declared commands instead of propagating — the right
    behavior for any read of live source (editable-package activation, or a
    command host completing the selected program's owning package) rather
    than an operation that persists a decision based on the command set,
    which must call :func:`package_with_source_commands` directly so a real
    discipline problem still stops it. Those declared
    commands stand only if they are consistent without the registrations that
    failed to arrive: a manifest group or alias whose leaves live only in
    source leaves the package with no commands at all, since half a command
    tree is worse than none.
    """
    try:
        return package_with_source_commands(package)
    except DisciplineError:
        pass
    try:
        validate_command_set(package.manifest)
    except ManifestError:
        declared = replace(package.manifest, commands={}, aliases={})
        return replace(package, manifest=declared, commands_complete=True)
    return replace(package, commands_complete=True)


def complete_packages(packages: Iterable[PackageInfo]) -> tuple[PackageInfo, ...]:
    """Return *packages*, each incomplete command table completed from source once.

    A failed scan falls back as :func:`package_with_source_commands_or_declared` does.
    """
    return tuple(
        package if package.commands_complete else package_with_source_commands_or_declared(package)
        for package in packages
    )


def _documented(spec: CommandSpec, docs: Mapping[str, str]) -> CommandSpec:
    """Return *spec* carrying the documentation of the program behind it.

    A command group, and a command naming a program outside this package,
    keep what they already carry.
    """
    if spec.program is None or spec.program not in docs:
        return spec
    return replace(spec, doc=docs[spec.program])


def _source_commands(
    package: PackageInfo,
) -> tuple[dict[str, CommandSpec], dict[str, str], dict[str, str]]:
    """Return what :func:`~agnette.packages.source_scan.scan_source_commands` does.

    Scans only if the module files differ from those of the scan kept from an earlier call.
    """
    key = repr(("source-commands", package.manifest.name, str(package.root))).encode()
    sources = _module_sources(package)
    kept = cast("_KeptScan | None", artifact_serialization.load(key, _KIND))
    if kept is not None and kept[0] == sources:
        _, programs, aliases, docs = kept
        commands = {
            path: CommandSpec(program=program, doc=docs.get(program))
            for path, program in programs.items()
        }
        return commands, aliases, docs
    from agnette.packages.source_scan import scan_source_commands

    commands, aliases, docs = scan_source_commands(package)
    # A module edited during the scan may have been read in either state.
    if sources is not None and _module_sources(package) == sources:
        programs = {
            path: spec.program for path, spec in commands.items() if spec.program is not None
        }
        artifact_serialization.save(key, _KIND, (sources, programs, aliases, docs))
    return commands, aliases, docs


def _module_sources(package: PackageInfo) -> dict[str, bytes] | None:
    """Digest every module file of *package* by path, or return ``None`` if one is unreadable."""
    try:
        return {
            str(path): hashlib.sha256(path.read_bytes()).digest()
            for path in fs.rglob(package.module_root, "*.agl")
            if fs.is_file(path)
        }
    except OSError:
        return None
