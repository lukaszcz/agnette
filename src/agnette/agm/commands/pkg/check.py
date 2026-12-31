"""Validate a package directory for ``agm pkg check``."""

from __future__ import annotations

import sys
from pathlib import Path

from agnette.agm.cli_support.args import PkgCheckArgs
from agnette.agm.cli_support.pkg_store import fail
from agnette.config.context import current_config_context
from agnette.packages.activation import PackageActivationError
from agnette.packages.dependencies import DependencyError, validate_dependencies
from agnette.packages.discipline import (
    DisciplineError,
    validate_package,
    validate_package_structure,
)
from agnette.packages.manifest import ManifestError
from agnette.packages.model import PackageInfo
from agnette.packages.python_deps import (
    module_python_requirements,
    overlay_for,
    python_requirement_failure,
)
from agnette.packages.source_commands import package_with_source_commands
from agnette.packages.store import context_layers


def run(args: PkgCheckArgs) -> None:
    """Validate the package at the selected directory and its Python requirements' status."""

    root = Path.cwd() if args.directory is None else Path(args.directory)
    try:
        package = PackageInfo.live_source(root)
        validate_package_structure(package)
        package = package_with_source_commands(package)
        context = current_config_context()
        layers = context_layers(home=context.home, proj_dir=context.proj_dir)
        dependencies = validate_dependencies(layers, package, include_tests=True)
        validate_package(package, dependency_packages=dependencies, include_tests=True)
        overlay = overlay_for(package)
        failures = [
            python_requirement_failure(package, specs, test=test, overlay=overlay)
            for test, specs in module_python_requirements(package, test_module=True)
        ]
    except (DependencyError, DisciplineError, ManifestError, PackageActivationError) as exc:
        fail(exc)
    for failure in filter(None, failures):
        print(f"error: {failure}", file=sys.stderr)
    if any(failures):
        raise SystemExit(1)
