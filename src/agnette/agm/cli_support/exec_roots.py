"""Shared effective module-root assembly for the AgL commands."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from agnette.agl.modules.roots import RootSet, assemble_roots, root_path
from agnette.config.claims import config_key_error_message
from agnette.config.context import current_config_context
from agnette.config.general import ConfigKeyError
from agnette.config.module_roots import (
    StdlibResolutionError,
    load_module_roots,
    resolve_lib_root,
    select_stdlib_root,
)
from agnette.core.path import display_path
from agnette.packages.activation import select_package_roots
from agnette.packages.development import discover_development_packages
from agnette.packages.manifest import ManifestError, load_manifest
from agnette.packages.model import PackageInfo, is_std_package_name, owning_package
from agnette.packages.stdlib import StdlibSelection
from agnette.packages.store import context_layers

if TYPE_CHECKING:
    from agnette.agl.pipeline import PreparedProgram


@dataclass(frozen=True, slots=True)
class ExecRoots:
    """The assembled root set for an ``agm exec`` invocation.

    ``roots.packages`` is the mounted package selection the set was assembled
    from, so a caller can test entry ownership against exactly the packages
    that shaped the roots — a directly executed package file keeps its
    package-qualified config route whether its package is a development
    checkout or an installed store tree. The selected standard library joins
    that selection only when it owns the entry file, so every invocation that
    is not compiling a standard-library module sees the same packages it would
    have seen without the standard library's own mount. ``warnings`` report
    configured roots naming no directory.
    """

    roots: RootSet
    warnings: tuple[str, ...] = ()


class ModulePathError(ValueError):
    """A ``-I`` root that is no directory."""


def _check_module_paths(module_paths: list[str], cwd: Path) -> None:
    """Raise :class:`ModulePathError` for the first of *module_paths* naming no directory."""
    for raw in module_paths:
        path = root_path(raw, cwd)
        if not path.is_dir():
            problem = "is not a directory" if path.exists() else "does not exist"
            raise ModulePathError(f"module search root {display_path(path)} from -I {problem}")


def effective_exec_roots(
    *,
    entry_path: Path | None,
    module_paths: list[str],
    cwd: Path,
    home: Path,
    proj_dir: Path | None,
) -> ExecRoots:
    """Build exactly the root set an ``agm exec`` invocation uses.

    Development packages reachable from *entry_path* (or *cwd*) are discovered
    here and mounted alongside the selected store packages, so a caller supplies
    only the invocation's own paths. A *module_paths* entry naming no directory
    raises :class:`ModulePathError`; a wrong-typed ``[modules]`` value, ``ConfigKeyError``.
    """
    _check_module_paths(module_paths, cwd)
    anchor = entry_path if entry_path is not None else cwd
    stores = context_layers(home=home, proj_dir=proj_dir)
    development_packages = discover_development_packages(stores, anchor)
    module_config = load_module_roots(home=home, proj_dir=proj_dir, cwd=cwd)
    selected_packages = select_package_roots(
        home=home,
        proj_dir=proj_dir,
        cwd=cwd,
        development_packages=development_packages,
    )
    stdlib = select_stdlib_root(home=home, anchor=anchor)
    stdlib_package = _mounted_stdlib_package(entry_path, stdlib=stdlib)
    mounted_packages = (
        selected_packages if stdlib_package is None else (*selected_packages, stdlib_package)
    )
    package_entry = (
        entry_path is not None and owning_package(entry_path, mounted_packages) is not None
    )
    roots = assemble_roots(
        invocation_root=None
        if package_entry
        else entry_path.parent
        if entry_path is not None
        else cwd,
        stdlib_root=stdlib.root,
        stdlib_installed=stdlib.installed,
        lib_root=resolve_lib_root(module_config, home=home),
        configured=module_config.extra,
        cli=module_paths,
        cwd=cwd,
        package_roots=mounted_packages,
    )
    return ExecRoots(roots=roots, warnings=module_config.warnings)


def _mounted_stdlib_package(
    entry_path: Path | None, *, stdlib: StdlibSelection
) -> PackageInfo | None:
    """Return the selected standard library as a package, when it owns the entry.

    ``select_package_roots`` drops every discovered ``std`` package, because
    the standard library has exactly one mounting seam. Reading the manifest at
    the root that seam already chose — a development checkout, the immutable
    store tree, the shipped tree, or an ``AGM_STDLIB`` override that happens to
    point at a real ``std`` package — gives a directly executed standard-library
    file the same package ownership any other package file has: a
    package-qualified config route and package import visibility. (``resource``
    anchoring is unaffected: it already resolves standard-library modules to the
    stdlib root.) A root without a readable ``std`` manifest, such as a synthetic
    override tree, is not a package and is not mounted.

    Mounting is scoped to an entry inside the package's module or test tree, so an
    invocation that is not compiling a standard-library module keeps exactly
    the package selection it would have had. The root is already the stdlib
    root, so it stays a single root either way.
    """

    if entry_path is None:
        return None
    try:
        manifest = load_manifest(stdlib.root / "package.toml")
    except ManifestError:
        return None
    if not is_std_package_name(manifest.name):
        return None
    candidate = PackageInfo(stdlib.root, manifest, installed=stdlib.installed)
    return candidate if owning_package(entry_path, (candidate,)) is not None else None


def try_effective_exec_roots(
    *,
    entry_path: Path | None,
    module_paths: list[str],
    cwd: Path,
    home: Path,
    proj_dir: Path | None,
) -> ExecRoots | str:
    """Build the effective module roots, or say why the configuration is invalid.

    Same parameters as :func:`effective_exec_roots`. Returns, instead of raising,
    the message of a ``ConfigKeyError``, ``StdlibResolutionError`` or ``ValueError``
    (a config file, key, ``-I`` root, package, or standard-library failure, each
    naming its own cause). Reports nothing.
    """
    try:
        return effective_exec_roots(
            entry_path=entry_path,
            module_paths=module_paths,
            cwd=cwd,
            home=home,
            proj_dir=proj_dir,
        )
    except ConfigKeyError as exc:
        return config_key_error_message(exc)
    except (StdlibResolutionError, ValueError) as exc:
        return str(exc)


def effective_exec_roots_or_none(
    *,
    entry_path: Path | None,
    module_paths: list[str],
    cwd: Path,
    home: Path,
    proj_dir: Path | None,
) -> ExecRoots | None:
    """Build the effective module roots, reporting an invalid configuration.

    Same parameters as :func:`effective_exec_roots`. Prints each configured-root
    warning, or the failure of :func:`try_effective_exec_roots` as one ``error:``
    line to stderr, returning ``None`` — so every caller of this helper reports
    the same message the same way.
    """
    exec_roots = try_effective_exec_roots(
        entry_path=entry_path,
        module_paths=module_paths,
        cwd=cwd,
        home=home,
        proj_dir=proj_dir,
    )
    if isinstance(exec_roots, str):
        print(f"error: {exec_roots}", file=sys.stderr)
        return None
    print_warnings(exec_roots.warnings)
    return exec_roots


def print_warnings(warnings: tuple[str, ...]) -> None:
    """Report each configured-root warning on stderr."""
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)


def prepare_rooted_entry(
    entry_path: Path, source: str, *, roots: RootSet, no_stdlib: bool
) -> PreparedProgram:
    """Parse, load, and scope-resolve *source* as the entry *entry_path* under *roots*."""
    from agnette.agl import PipelineDriver

    parsed = PipelineDriver.parse_entry(source, entry_path=entry_path)
    return PipelineDriver.prepare_parsed_entry(parsed, roots=roots, default_stdlib=not no_stdlib)


def prepare_entry_file(
    entry_path: Path, source: str, *, module_paths: list[str], no_stdlib: bool
) -> PreparedProgram | None:
    """Parse, load, and scope-resolve *source* as the entry *entry_path*.

    Uses the effective module roots of the current invocation; returns ``None``
    after reporting an invalid roots configuration.
    """
    ctx = current_config_context()
    exec_roots = effective_exec_roots_or_none(
        entry_path=entry_path,
        module_paths=module_paths,
        cwd=ctx.cwd,
        home=ctx.home,
        proj_dir=ctx.proj_dir,
    )
    if exec_roots is None:
        return None
    return prepare_rooted_entry(entry_path, source, roots=exec_roots.roots, no_stdlib=no_stdlib)
