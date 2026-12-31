"""Store selection shared by the ``agm pkg`` commands."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import NoReturn

import semver

from agnette.config.context import ConfigContext
from agnette.core import dry_run
from agnette.packages.activation import (
    ActivePackage,
    active_package_version,
    effective_command_index,
    effective_selections,
    load_activation_index,
)
from agnette.packages.errors import PackageInstallError, error_detail
from agnette.packages.manifest import ManifestError
from agnette.packages.store import PackageStore, StoreLayers, context_layers


def fail(exc: BaseException, *, doing: str | None = None) -> NoReturn:
    """Report *exc* as a ``pkg`` command's error and exit with status 1.

    *doing* states the failed operation when *exc* does not, as for a bare ``OSError``.
    """

    detail = error_detail(exc)
    print(f"error: {detail}" if doing is None else f"error: {doing}: {detail}", file=sys.stderr)
    raise SystemExit(1) from exc


def pkg_target(context: ConfigContext, *, project: bool) -> StoreLayers:
    """Return a ``pkg`` command's layers in *context*: project over global store, or global alone.

    Raises :class:`PackageInstallError` when *project* is requested outside a project, or in
    one whose store is the global store (the AgM home is the project).
    """

    layers = context_layers(home=context.home, proj_dir=context.proj_dir)
    if not project:
        return StoreLayers(layers.global_store)
    if layers.project is None:
        if context.proj_dir is not None:
            raise PackageInstallError("this project's store is the global store; omit --project")
        raise PackageInstallError(
            "--project requires a current project; run inside an AgM project or omit --project"
        )
    return layers


def pkg_selections(
    context: ConfigContext,
) -> tuple[StoreLayers, dict[str, tuple[PackageStore, ActivePackage]]]:
    """Return the stores a read-only ``pkg`` command in *context* shows, and their selection.

    The stores are the project's over the global one; the selection is
    :func:`~agnette.packages.activation.effective_selections`.
    Raises :class:`PackageActivationError` for unreadable activation state or pins.
    """

    layers = context_layers(home=context.home, proj_dir=context.proj_dir)
    selections = effective_selections(
        layers, home=context.home, proj_dir=context.proj_dir, cwd=context.cwd
    )
    return layers, selections


def replaced_entries(
    store: PackageStore, chosen: Mapping[str, tuple[PackageStore, ActivePackage]]
) -> list[tuple[str, ActivePackage]]:
    """Return *store*'s index entries that the effective selection *chosen* replaces."""

    return [
        (name, entry)
        for name, entry in load_activation_index(store).packages.items()
        if not _is_chosen(chosen[name], store, entry)
    ]


def replaced_version(entry: ActivePackage) -> semver.Version:
    """The version to display for an index *entry* the effective selection replaces.

    Display only: an editable entry whose source can no longer be read shows the
    version its index recorded.
    """

    try:
        return active_package_version(entry)
    except ManifestError:
        return entry.version


def _is_chosen(
    chosen: tuple[PackageStore, ActivePackage], store: PackageStore, entry: ActivePackage
) -> bool:
    """Whether the effective selection of a name is *entry* of *store*."""

    owner, selected = chosen
    return owner == store and (selected.version, selected.editable) == (
        entry.version,
        entry.editable,
    )


def warn_if_project_selection_broken(context: ConfigContext, *, project: bool) -> None:
    """Warn when a global operation left the current project's effective selection invalid.

    Global operations never see project stores, so they succeed regardless;
    only the layered view can show that a project package lost a dependency, or
    that a pinned version now conflicts with a command registered since.
    Nothing changed in a dry run, and a ``--project`` operation validates its
    own result.
    """

    if project or context.proj_dir is None or dry_run.enabled():
        return
    try:
        effective_command_index(home=context.home, proj_dir=context.proj_dir, cwd=context.cwd)
    except (OSError, ValueError) as exc:
        print(
            "warning: the package selection of the current project is no longer valid: "
            f"{error_detail(exc)}",
            file=sys.stderr,
        )


def prepare_commands() -> None:
    """Prepare every registered command for its first use, unless this is a dry run.

    See :func:`~agnette.agm.cli_support.help_pages.prepare_registered_commands`.
    """

    if not dry_run.enabled():
        from agnette.agm.cli_support.help_pages import prepare_registered_commands

        prepare_registered_commands()
