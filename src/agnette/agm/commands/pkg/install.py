"""Install a directory package into AgM's versioned store."""

from __future__ import annotations

from pathlib import Path

from agnette.agm.cli_support.args import PkgInstallArgs
from agnette.agm.cli_support.pkg_store import (
    fail,
    pkg_target,
    prepare_commands,
    warn_if_project_selection_broken,
)
from agnette.config.context import current_config_context
from agnette.core import dry_run
from agnette.packages.install import (
    PackageInstallError,
    install_archive_with_plan,
    install_directory_with_plan,
)


def run(args: PkgInstallArgs) -> None:
    """Install the selected package directory or archive."""

    context = current_config_context()
    try:
        if args.editable and args.reinstall:
            raise PackageInstallError("--reinstall cannot be used with --editable")
        source = Path(args.source)
        if not source.exists():
            raise PackageInstallError(
                f"cannot install package from {args.source}: it does not exist; "
                "expected a package directory or an .agmpkg archive"
            )
        layers = pkg_target(context, project=args.project)
        if source.is_file() and not args.editable:
            plan = install_archive_with_plan(
                layers, source, shadow=args.shadow, reinstall=args.reinstall
            )
        else:
            plan = install_directory_with_plan(
                layers,
                source,
                editable=args.editable,
                shadow=args.shadow,
                reinstall=args.reinstall,
            )
    # A user-supplied source path can fail at the operating-system boundary
    # before any package rule applies; report it like every other bad source.
    except (OSError, PackageInstallError) as exc:
        fail(exc)
    warn_if_project_selection_broken(context, project=args.project)
    manifest = plan.package.manifest
    identity = f"{manifest.name} {manifest.version}"
    kind = "editable" if args.editable else "installed"
    dry_run.print_result(f"{kind} {identity}", f"would install {identity}")
    for shadow in plan.command_shadows:
        command = f"command {shadow.path_name} from {', '.join(shadow.displaced_packages)}"
        dry_run.print_result(f"shadowed {command}", f"would shadow {command}")
    if args.shadow and not plan.command_shadows:
        dry_run.print_result(
            "shadow requested; no active package commands were displaced",
            "shadow requested; no active package commands would be displaced",
        )
    prepare_commands()
