"""Remove an active package from AgM's store."""

from __future__ import annotations

import sys

from agnette.agm.cli_support.args import PkgUninstallArgs
from agnette.agm.cli_support.pkg_store import (
    fail,
    pkg_target,
    warn_if_project_selection_broken,
)
from agnette.config.context import current_config_context
from agnette.core import dry_run
from agnette.packages.install import PackageInstallError, uninstall_package


def run(args: PkgUninstallArgs) -> None:
    """Uninstall the named active package."""

    context = current_config_context()
    try:
        layers = pkg_target(context, project=args.project)
        warning = uninstall_package(layers, args.name)
    except PackageInstallError as exc:
        fail(exc)
    if warning is not None:
        print(f"warning: {warning}", file=sys.stderr)
    warn_if_project_selection_broken(context, project=args.project)
    dry_run.print_result(f"uninstalled {args.name}")
