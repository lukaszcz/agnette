"""One resolver for the ``agm exec`` argument: inline source, on-disk file, or
installed ``PACKAGE/MODULE::PROGRAM`` reference.

Execution (``commands/exec.py`` and ``exec_program.run_registered``) and the
advisory ``--help``/shell-completion surfaces (``cli.py``, ``completion.py``)
must classify a bare ``agm exec`` positional argument identically: it names an
installed reference when no inline ``-c/--code`` source was given, the
argument contains ``::``, and no on-disk file exists at that path. This module
supplies that one classification rule (:func:`is_installed_reference`) plus
the installed-reference resolution (module path -> active package -> entry
file) shared by execution, help, and completion.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agnette.agl.modules.errors import AmbiguousModule
from agnette.agl.modules.ids import ModuleId
from agnette.packages.activation import select_active_packages
from agnette.packages.model import PackageInfo
from agnette.util.text import name_clause

NO_PROGRAM_SOURCE = "a program is required: FILE, PACKAGE/MODULE::PROGRAM or -c/--code SOURCE"


def is_installed_reference(file: str, *, code: str | None) -> bool:
    """Return whether *file* names an installed package program reference.

    True exactly when no inline ``-c/--code`` source was given, *file*
    contains ``::``, and no on-disk file exists at that path. This is
    the single classification rule shared by execution, ``--help``, and shell
    completion.
    """
    return code is None and "::" in file and not Path(file).is_file()


@dataclass(frozen=True, slots=True)
class InlineSource:
    """The exec argument is inline ``-c/--code`` source."""

    source: str


@dataclass(frozen=True, slots=True)
class FileEntry:
    """The exec argument names an on-disk file."""

    path: Path


@dataclass(frozen=True, slots=True)
class PackageProgramReference:
    """An installed reference resolved to its owning package and entry file."""

    package: PackageInfo
    packages: tuple[PackageInfo, ...]
    module_id: ModuleId
    entry_path: Path
    declaration_path: str


@dataclass(frozen=True, slots=True)
class ExecTargetError:
    """The exec argument failed classification or installed-reference resolution."""

    message: str


type ExecTarget = InlineSource | FileEntry | PackageProgramReference


def resolve_installed_reference(
    reference: str,
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path,
    package_name: str | None = None,
) -> PackageProgramReference | ExecTargetError:
    """Resolve an installed ``MODULE::DECLARATION`` reference to its entry file.

    *package_name* selects the active package explicitly instead of using the
    reference's own leading module segment; registered-command dispatch passes
    its cached package name so a stale registration is reported against the
    package it was cached against rather than whatever the reference happens
    to name.

    This is a read of activation state, not a mutation, so an editable
    package's source failing discovery falls back to its manifest's own
    commands rather than failing resolution.
    """
    module_path, separator, declaration_path = reference.partition("::")
    if not separator or not declaration_path:
        return ExecTargetError(
            f"invalid installed program reference {reference!r}: expected PACKAGE/MODULE::PROGRAM"
        )
    try:
        module_id = ModuleId.from_path(module_path)
    except ValueError as exc:
        return ExecTargetError(
            f"invalid installed program reference {reference!r}: {exc}; "
            f"to run a program of a file, use: agm exec FILE -p {declaration_path}"
        )
    try:
        packages = select_active_packages(home=home, proj_dir=proj_dir, cwd=cwd)
    except (OSError, ValueError) as exc:
        return ExecTargetError(f"cannot resolve active packages: {exc}")
    name = module_id.segments[0] if package_name is None else package_name
    package = next((candidate for candidate in packages if candidate.manifest.name == name), None)
    if package is None:
        active = sorted(candidate.manifest.name for candidate in packages)
        hint = name_clause(name, active, "active packages") or "no package is active"
        return ExecTargetError(
            f"installed program reference {reference!r}: "
            f"no active package is named {name!r}; {hint}"
        )
    try:
        entry_path = package.module_path(module_id.segments)
    except ValueError:
        return ExecTargetError(
            f"installed program reference {reference!r} names no module of package {name!r}, "
            f"whose modules are named {name}/MODULE"
        )
    except AmbiguousModule as exc:
        return ExecTargetError(f"installed program reference {reference!r}: {exc}")
    return PackageProgramReference(
        package=package,
        packages=packages,
        module_id=module_id,
        entry_path=entry_path,
        declaration_path=declaration_path,
    )


def resolve_exec_target(
    *,
    file: str | None,
    code: str | None,
    home: Path,
    proj_dir: Path | None,
    cwd: Path,
) -> ExecTarget | ExecTargetError:
    """Classify an ``agm exec`` argument and resolve it if it names an installed reference."""
    if code is not None:
        return InlineSource(code)
    if file is None:
        return ExecTargetError(NO_PROGRAM_SOURCE)
    if not is_installed_reference(file, code=code):
        return FileEntry(Path(file))
    return resolve_installed_reference(file, home=home, proj_dir=proj_dir, cwd=cwd)
