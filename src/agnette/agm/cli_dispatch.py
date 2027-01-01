"""Typer's root group, which falls back to the commands registered by active packages."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping, MutableMapping, Sequence
from typing import TYPE_CHECKING, cast

import click
from click.shell_completion import CompletionItem
from typer.core import TyperCommand, TyperGroup

from agnette.agm.cli_errors import is_click_error
from agnette.agm.parser import exit_with_usage_error, unknown_command_message
from agnette.agm.registered_commands import (
    RegisteredInvocation,
    active_commands,
    command_page,
    find_registered_command,
    load_command_index,
)
from agnette.config.context import current_config_context
from agnette.core import dry_run

if TYPE_CHECKING:
    from agnette.packages.activation import CommandRegistration


def set_dry_run(ctx: object, param: object, value: bool) -> None:
    """Set invocation-wide dry-run state from any command level."""
    del param
    # Click shares one ``meta`` among the contexts of an invocation.
    meta = cast(dict[str, bool], cast(click.Context, ctx).meta)
    enabled = value or bool(meta.get("dry_run"))
    meta["dry_run"] = enabled
    dry_run.set_enabled(enabled)


def print_registered_command_help(command_path: Sequence[str]) -> None:
    """Print the help of the registered command *command_path*, or exit if there is none."""
    commands: Mapping[str, CommandRegistration] = {}
    with contextlib.suppress(OSError, ValueError, SystemExit):
        context = current_config_context()
        commands = load_command_index(
            home=context.home, proj_dir=context.proj_dir, cwd=context.cwd
        ).commands
    page = command_page(command_path, commands)
    if page is None:
        exit_with_usage_error([], f"error: {unknown_command_message(command_path, commands)}")
    page.show()


def _command_path(ctx: click.Context) -> list[str]:
    """Return the words a group context left unparsed: a registered command path and its tail.

    Click splits a group's tail into ``_protected_args`` (the first word, the
    one a subcommand name would come from) and ``args`` (the rest), and
    exposes no undeprecated accessor for the pair: ``protected_args`` warns
    and is slated for removal, while ``args`` alone drops the very word that
    starts a registered command path. Click's own ``shell_completion`` reads
    the same attribute for the same reason.
    """
    return [*ctx._protected_args, *ctx.args]


class _HandedOver(TyperCommand):
    """A registered command run from Typer's root group, which parses none of its words."""

    def __init__(self, invocation: RegisteredInvocation) -> None:
        super().__init__(name=invocation.path_name)
        self._invocation = invocation

    def invoke(self, ctx: click.Context) -> None:
        del ctx
        self._invocation.run()


class RegisteredCommandGroup(TyperGroup):
    """Root group that falls back to package registrations after builtins miss."""

    def _main_shell_completion(
        self,
        ctx_args: MutableMapping[str, object],
        prog_name: str,
        complete_var: str | None = None,
    ) -> None:
        """Answer a completion request through AgM's shell protocols, if one was made."""
        variable = complete_var or f"_{prog_name}_COMPLETE".replace("-", "_").upper()
        if os.environ.get(variable):
            from agnette.agm import shell_completion

            shell_completion.register()
        super()._main_shell_completion(ctx_args, prog_name, complete_var)

    def get_params(self, ctx: click.Context) -> list[click.Parameter]:
        """Return the group's parameters, plus completion-only registered program value options.

        Completion leaves a registered command path unresolved on this
        group's context, so the options its program's flag values complete
        through are added here, and only while completing.
        """
        params = super().get_params(ctx)
        command_path = _command_path(ctx)
        if not ctx.resilient_parsing or not command_path:
            return params
        from agnette.agm.completion import registered_command_value_options

        return [*params, *registered_command_value_options(command_path, ctx)]

    def shell_complete(self, ctx: click.Context, incomplete: str) -> list[CompletionItem[str]]:
        """Extend root completion with the next registered-command path segment.

        Past a registered program's path, a non-option token completes that
        program's next positional slot.
        """
        from agnette.agm.completion import registered_command_completion

        command_path = _command_path(ctx)
        registered_segments, is_registered = registered_command_completion(
            command_path, incomplete, ctx
        )
        if command_path and is_registered:
            metadata = cast(dict[str, object], ctx.meta)
            if incomplete.startswith("-") and not metadata.get("completion_after_separator"):
                from agnette.agm.completion import registered_command_param_completion

                return registered_command_param_completion(command_path, incomplete, ctx)
            from agnette.agm.completion import registered_command_positional_completion

            return [
                *(CompletionItem(segment) for segment in registered_segments),
                *registered_command_positional_completion(command_path, incomplete, ctx),
            ]
        items_by_value: dict[str, CompletionItem[str]] = {
            item.value: item for item in super().shell_complete(ctx, incomplete)
        }
        for segment in registered_segments:
            items_by_value[segment] = CompletionItem(segment)
        return list(items_by_value.values())

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, TyperCommand | None, list[str]]:
        try:
            name, command, trailing_args = super().resolve_command(ctx, args)
            return name, command, trailing_args
        except Exception as exc:
            if not is_click_error(exc, "UsageError"):
                raise
            context = current_config_context()
            commands = active_commands(context, args[0])
            found = find_registered_command(args, commands, context)
            if found is None:
                ctx.fail(unknown_command_message(args[:1], commands))
            return found.path_name, _HandedOver(found), []
