"""Which files and settings the help of registered commands derives from, for the help cache.

The cache (:mod:`agnette.agm.help_cache`) serves a page while its sources are unchanged, so these
lists follow what command dispatch, package selection and program discovery read, including the
absent files whose appearance would change a result.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, cast

import click
import semver

from agnette.agl.modules.roots import root_path
from agnette.agm import help_cache
from agnette.agm.help_cache import Sources
from agnette.config.context import ConfigContext, current_config_context
from agnette.config.general import config_file_candidates
from agnette.config.home import agm_home_dir, agm_path_candidates
from agnette.config.module_roots import load_module_roots, resolve_lib_root
from agnette.core.toml import load_toml_file
from agnette.packages.activation import select_active_packages
from agnette.packages.layout import (
    MODULE_TREE_DIRNAME,
    TEST_TREE_DIRNAME,
    activation_index_path,
)
from agnette.packages.model import STD_PACKAGE_NAME, PackageInfo
from agnette.packages.store import context_layers, global_store
from agnette.stdlib_locator import shipped_stdlib_root
from agnette.util.env_refs import referenced_variables
from agnette.version import AGM_VERSION

if TYPE_CHECKING:
    from agnette.agm.cli_support.program_discovery import ProgramDiscoveryArtifacts

_MANIFEST = "package.toml"


def keep_registry_page(page: str, artifacts: ProgramDiscoveryArtifacts | None = None) -> None:
    """Keep *page*, all that this run printed, for later runs of the same command line.

    It lists registered commands, or is the help of the program that *artifacts* describe.
    """
    with suppress(OSError, ValueError):
        help_cache.keep(page, _sources(current_config_context(), artifacts))


def prepare_registered_commands() -> None:
    """Compile the programs of the registered commands and keep their help, ahead of any use.

    Kept are the compiled programs, and the pages that ``-h``, ``--help`` and ``agm help`` print
    for each command and command group at the current help width, both in the current directory
    and in any directory outside a project and a git repository. A command whose program cannot
    be described there is left out, to report its errors when it is used. Prints nothing.
    """
    from typer.main import get_command

    from agnette.agm.cli import app
    from agnette.agm.cli_dispatch import command_page, load_command_index, run_options_of
    from agnette.agm.cli_support.command_tree import for_command_line

    run_options = run_options_of(cast(click.Group, get_command(for_command_line(app, ["exec"]))))
    here = current_config_context()
    outside = current_config_context(cwd=Path(here.cwd.anchor))
    home = str(agm_home_dir(home=here.home))
    same = help_cache.same_surroundings(str(here.cwd), str(outside.cwd), home)
    # What an installation has just written must not look written during the rendering.
    time.sleep(help_cache.CLOCK_GRANULARITY_NS / 1e9)
    for context in (outside,) if same else (outside, here):
        with suppress(OSError, ValueError, SystemExit):
            registered = load_command_index(
                home=context.home, proj_dir=context.proj_dir, cwd=context.cwd
            ).commands
            words = [tuple(command.split()) for command in registered]
            for path in sorted({path[:end] for path in words for end in range(1, len(path) + 1)}):
                started_ns = time.time_ns()
                found = command_page(path, registered, run_options, context=context)
                if found is None or not found.complete:
                    continue
                help_cache.keep_for(
                    _command_lines(path, group=found.artifacts is None),
                    found.text,
                    _sources(context, found.artifacts),
                    cwd=str(context.cwd),
                    started_ns=started_ns,
                )


def _command_lines(path: tuple[str, ...], *, group: bool) -> list[Sequence[str]]:
    """The command lines that ask for the help of *path*."""
    lines: list[Sequence[str]] = [(*path, "-h"), (*path, "--help"), ("help", *path)]
    return [path, *lines] if group else lines


def _sources(context: ConfigContext, artifacts: ProgramDiscoveryArtifacts | None) -> Sources:
    """What the registered commands of *context* derive from, and the program of *artifacts*."""
    home, proj_dir, cwd = context.home, context.proj_dir, context.cwd
    configs = config_file_candidates(home=home, proj_dir=proj_dir, cwd=cwd)
    layers = context_layers(home=home, proj_dir=proj_dir)
    packages = select_active_packages(home=home, proj_dir=proj_dir, cwd=cwd)
    # An index beneath the installation prefix makes that prefix the AgM home.
    homes = agm_path_candidates(home=home, relative_path=Path())
    files = [*configs, *map(activation_index_path, homes)]
    files += [store.index_path for store in layers.stores]
    files += [package.root / _MANIFEST for package in packages]
    files += [
        package.store.provenance_path(package.manifest.name, package.manifest.version)
        for package in packages
        if package.store is not None
    ]
    # A pin selects the most specific store that has its version.
    names = [package.manifest.name for package in packages]
    directories = [store.root / name for store in layers.stores for name in names]
    # Live source registers its own commands.
    trees = [tree for package in packages if not package.installed for tree in _trees(package.root)]
    if artifacts is not None:
        program_files, program_trees = _program_sources(context, artifacts)
        files += program_files
        trees += program_trees
    return Sources(
        files=files,
        directories=directories,
        trees=trees,
        variables=_variables(configs),
        agm_home=agm_home_dir(home=home),
    )


def _program_sources(
    context: ConfigContext, artifacts: ProgramDiscoveryArtifacts
) -> tuple[list[Path], list[Path]]:
    """The files and trees that resolving and checking the program of *artifacts* reads.

    Those are the trees of every package it can import from and wherever a module root could hold
    a module of the same path, which would make an import ambiguous.
    """
    packages = _importable(artifacts)
    # Any difference between the shipped library and its installed copy selects the shipped one.
    installed = global_store(home=context.home).package_path(
        STD_PACKAGE_NAME, semver.Version.parse(AGM_VERSION)
    )
    libraries = [*artifacts.roots.stdlib_roots, shipped_stdlib_root(), installed]
    roots = [package.root for package in packages]
    files = [root / _MANIFEST for root in (*roots, *libraries)]
    # A path dependency is mounted once it is there.
    files += [
        package.root / dependency.path / _MANIFEST
        for package in packages
        for dependency in package.manifest.dependencies.values()
        if dependency.path is not None
    ]
    trees = [tree for root in (*roots, *libraries) for tree in _trees(root)]
    module_roots = load_module_roots(home=context.home, proj_dir=context.proj_dir, cwd=context.cwd)
    loose = [resolve_lib_root(module_roots, home=context.home)]
    loose += [root_path(raw, origin) for raw, origin in module_roots.extra]
    for name in (STD_PACKAGE_NAME, *(package.manifest.name for package in packages)):
        trees += [root / name for root in loose]
        files += [root / f"{name}.agl" for root in loose]
    return files, trees


def _importable(artifacts: ProgramDiscoveryArtifacts) -> list[PackageInfo]:
    """The package of the program of *artifacts* and all that it depends on, bar ``std``."""
    mounted = {package.manifest.name: package for package in artifacts.roots.packages}
    assert artifacts.entry_path is not None
    owner = artifacts.roots.owning_package(artifacts.entry_path)
    assert owner is not None
    found = [owner]
    for package in found:
        found += [
            mounted[name]
            for name in package.manifest.dependencies
            if name in mounted and mounted[name] not in found
        ]
    return found


def _trees(root: Path) -> tuple[Path, Path]:
    return root / MODULE_TREE_DIRNAME, root / TEST_TREE_DIRNAME


def _variables(configs: Iterable[Path]) -> set[str]:
    """The environment variables that the files *configs* refer to."""
    return {
        name
        for path in configs
        if path.is_file()
        for name in referenced_variables(str(load_toml_file(path)))
    }
