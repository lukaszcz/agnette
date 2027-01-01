"""Lazy fallback dispatch for commands registered by active packages."""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, TypedDict, cast

import click
from click.shell_completion import CompletionItem
from typer.core import TyperCommand, TyperGroup, TyperOption
from typer.models import Context as TyperContext

from agnette.agm.cli_support.args import ExecArgs
from agnette.agm.parser import exit_with_usage_error, unknown_command_message
from agnette.command_catalog import has_subcommands, is_subcommand_path
from agnette.config.context import ConfigContext, current_config_context
from agnette.core import dry_run
from agnette.util.text import first_paragraph, keep_indented_paragraphs

if TYPE_CHECKING:
    from agnette.agl.runtime.types import ProgramDeclInfo
    from agnette.agm.cli_support.program_discovery import ProgramDiscoveryArtifacts
    from agnette.agm.cli_support.program_options import ProgramCommand
    from agnette.packages.activation import ActivationIndex, CommandRegistration


@dataclass(frozen=True, slots=True)
class RegisteredCommandResolution:
    """An indexed command registration and the arguments left after its path."""

    registration: CommandRegistration
    trailing_args: tuple[str, ...]


def load_command_index(*, home: Path, proj_dir: Path | None, cwd: Path) -> ActivationIndex:
    """Load the command index for the project-selected packages.

    Dispatch is a read of activation state: an editable package's source
    failing discovery falls back to its manifest's own commands rather than
    breaking every ``agm`` command.
    """

    from agnette.packages import activation

    return activation.effective_command_index(home=home, proj_dir=proj_dir, cwd=cwd)


def set_dry_run(ctx: object, param: object, value: bool) -> None:
    """Set invocation-wide dry-run state from any command level."""
    del param
    # Click shares one ``meta`` among the contexts of an invocation.
    meta = cast(dict[str, bool], cast(click.Context, ctx).meta)
    enabled = value or bool(meta.get("dry_run"))
    meta["dry_run"] = enabled
    dry_run.set_enabled(enabled)


def is_click_error(error: BaseException, kind: str = "ClickException") -> bool:
    """Whether *error* is a Click exception of class *kind*, by class and package name.

    Typer vendors its own copy of Click (``typer._click``) from 0.26 onward, so the
    errors its parser raises are *different classes* from ``click``'s whenever AgM is
    installed against such a Typer; an ``isinstance`` check alone silently stops
    recognizing them there.
    """

    return any(
        cls.__name__ == kind and cls.__module__.partition(".")[0] in {"click", "typer"}
        for cls in type(error).__mro__
    )


def _path_length(item: tuple[str, CommandRegistration]) -> int:
    return len(item[0].split())


def registered_run_options(ctx: click.Context | TyperContext) -> tuple[TyperOption, ...]:
    """Return ``agm exec``'s run-time options, which a registered command parses too.

    They are ``agm exec``'s own option objects, taken from the ``agm`` group at
    the root of *ctx*, so both commands spell, parse, complete, and document
    them identically.
    """
    return run_options_of(cast(click.Group, ctx.find_root().command))


def run_options_of(agm: click.Group) -> tuple[TyperOption, ...]:
    """Return :func:`registered_run_options` of the ``agm`` group itself."""
    from agnette.agm.cli_support.program_options import REGISTERED_RUN_FLAGS

    exec_command = agm.commands["exec"]
    return tuple(
        param
        for param in exec_command.params
        if isinstance(param, TyperOption)
        and {*param.opts, *param.secondary_opts} <= REGISTERED_RUN_FLAGS
    )


class _RunOptionValues(TypedDict):
    """The ``ExecArgs`` fields :func:`registered_run_options` fill, keyed by option name."""

    echo: bool | None
    max_call_depth: int | None


def _command_summary(path: str, command: CommandRegistration) -> str:
    """Return the one-line summary a group listing shows for one descendant."""
    if command.doc:
        return first_paragraph(command.doc)
    return f"Run the {path} workflow." if command.program else "Browse subcommands."


def registered_command_help(
    path_name: str,
    registration: CommandRegistration,
    *,
    program: "ProgramDeclInfo | None",
    command: "ProgramCommand | None",
    run_options: Sequence[click.Parameter],
) -> str:
    """Render help for one package-registered command.

    *program* is the caller's own discovery result for the referenced
    ``program def`` — a declaration, or ``None`` when discovery was attempted
    and found nothing (an unresolvable reference, a package mismatch, or a
    source that no longer compiles) — and *command* is that program's own
    built command, or ``None`` for the same reasons plus a colliding flag
    projection. Both are required rather than defaulted so that a ``None``
    here can never be mistaken for "not looked up yet" and trigger a second
    full compile, or a second build, of what the caller already holds.

    The help is the referenced program's own command help, spelled for the
    command the reader invokes rather than the ``program def`` behind it: its
    usage line names ``agm <path>`` and the program's positional slots, and
    its options are the program's own plus *run_options*. Its prose is the
    program's ``@doc`` in full, falling back to the summary the activation
    index cached when the program itself cannot be read.
    """
    from agnette.agm.cli_support.program_options import render_program_help

    description = (None if program is None else program.doc) or registration.doc
    return render_program_help(
        command,
        program_name=f"agm {path_name}",
        description=description or "Run the registered AgL program.",
        extra_options=run_options,
    )


@dataclass(frozen=True, slots=True)
class CommandPage:
    """The help page of a registered command or group.

    ``artifacts`` describe the program behind it, ``None`` for a group. ``complete`` is false when
    the program could not be described in full, so that the page leaves out its flags.
    """

    text: str
    artifacts: ProgramDiscoveryArtifacts | None = None
    complete: bool = True

    def show(self) -> None:
        """Print the page as all output of this run, and keep it for later runs if complete."""
        print(self.text, end="")
        if self.complete:
            from agnette.agm.cli_support.help_pages import keep_registry_page

            keep_registry_page(self.text, self.artifacts)


def group_page(path_name: str, commands: Mapping[str, CommandRegistration]) -> CommandPage:
    """Return the page of the group *path_name* of registered *commands*."""
    return CommandPage(registered_group_help(path_name, commands) + "\n")


def command_page(
    command_path: Sequence[str],
    commands: Mapping[str, CommandRegistration],
    run_options: Sequence[click.Parameter],
    *,
    context: ConfigContext | None = None,
) -> CommandPage | None:
    """Return the page of *command_path* among registered *commands*, ``None`` if it is not there.

    *run_options* are :func:`registered_run_options`; *context* defaults to the current one.
    """
    path_name = " ".join(command_path)
    registration = commands.get(path_name)
    if registration is None or registration.program is None:
        return group_page(path_name, commands) if has_subcommands(path_name, commands) else None
    from agnette.agm.cli_support.program_discovery import registered_program_command

    program, command, artifacts = registered_program_command(
        registration.program, registration.package, context=context
    )
    return CommandPage(
        registered_command_help(
            path_name, registration, program=program, command=command, run_options=run_options
        ),
        artifacts,
        complete=command is not None,
    )


def print_registered_command_help(command_path: Sequence[str], ctx: object) -> None:
    """Print the help of the registered command *command_path*, or exit if there is none."""
    commands: Mapping[str, CommandRegistration] = {}
    with contextlib.suppress(OSError, ValueError, SystemExit):
        context = current_config_context()
        commands = load_command_index(
            home=context.home, proj_dir=context.proj_dir, cwd=context.cwd
        ).commands
    page = command_page(
        command_path, commands, registered_run_options(cast(click.Context | TyperContext, ctx))
    )
    if page is None:
        exit_with_usage_error([], f"error: {unknown_command_message(command_path, commands)}")
    page.show()


def registered_group_help(path_name: str, commands: Mapping[str, CommandRegistration]) -> str:
    """Render group *path_name*'s own prose, if it states any, and a listing of its commands."""
    registration = commands.get(path_name)
    descendants = {
        path[len(path_name) + 1 :]: command
        for path, command in sorted(commands.items())
        if is_subcommand_path(path, path_name)
    }
    listed_commands = {
        path: click.Command(path, help=_command_summary(path, command))
        for path, command in descendants.items()
    }
    guidance = registration.doc if registration is not None and registration.doc else None
    group = click.Group(
        help=keep_indented_paragraphs(guidance or f"Commands available under {path_name}."),
        commands=listed_commands,
    )
    return group.get_help(click.Context(group, info_name=f"agm {path_name}"))


class RegisteredHelpCommand(TyperCommand):
    """The group *path_name* of registered *commands*, whose default action displays its help."""

    def __init__(self, path_name: str, commands: Mapping[str, CommandRegistration]) -> None:
        super().__init__(
            name="registered-group",
            context_settings={
                "allow_extra_args": True,
                "ignore_unknown_options": True,
                "help_option_names": [],
            },
        )
        self._path_name = path_name
        self._commands = commands

    def invoke(self, ctx: click.Context) -> None:
        unknown = next((arg for arg in ctx.args if arg not in ("--help", "-h")), None)
        if unknown is None:
            group_page(self._path_name, self._commands).show()
        elif ctx.args[0].startswith("-"):
            ctx.fail(f"unknown option or argument '{unknown}'")
        else:
            ctx.fail(unknown_command_message([*self._path_name.split(), unknown], self._commands))


def resolve_registered_command(
    args: Sequence[str], commands: Mapping[str, CommandRegistration]
) -> RegisteredCommandResolution | None:
    """Resolve the longest registered command path at the start of *args*."""

    from agnette.packages.activation import CommandRegistration

    paths = dict(commands)
    for path, registration in commands.items():
        words = tuple(path.split())
        for length in range(1, len(words)):
            paths.setdefault(
                " ".join(words[:length]), CommandRegistration(registration.package, None)
            )
    for path_name, registration in sorted(paths.items(), key=_path_length, reverse=True):
        words = tuple(path_name.split())
        if tuple(args[: len(words)]) == words:
            return RegisteredCommandResolution(registration, tuple(args[len(words) :]))
    return None


class RegisteredProgramCommand(TyperCommand):
    """Click command that runs one AgL program with *run_options* and its remaining arguments.

    *run_options* are :func:`registered_run_options`, *context* the invocation's.
    """

    def __init__(
        self,
        path_name: str,
        program: str,
        registration: CommandRegistration,
        run_options: Sequence[TyperOption],
        context: ConfigContext,
    ) -> None:
        context_settings: dict[str, bool | list[str]] = {
            "allow_extra_args": True,
            "ignore_unknown_options": True,
            "help_option_names": [],
        }
        super().__init__(name="registered-program", context_settings=context_settings)
        self.params.extend(run_options)
        self._run_options = tuple(run_options)
        self._path_name = path_name
        self._registration = registration
        self._program = program
        self._context = context

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Parse *args*, keeping the reader's end-of-options marker in the tail.

        Click removes the marker as it parses this command's own options, so
        it is doubled first (``program_options.retain_end_of_options``): Click
        removes the copy it would have removed anyway and the survivor stays
        in ``ctx.args`` for the program's own parser. A registered command
        names no FILE of its own, so every marker it is given belongs to the
        program — one ``--`` is the program's end-of-options marker, exactly
        as it is for ``agm exec``.
        """
        from agnette.agm.cli_support.program_discovery import registered_command_for
        from agnette.agm.cli_support.program_options import (
            option_value_map,
            protect_host_option_values,
            protect_potential_program_values,
            retain_end_of_options,
        )

        host_options = option_value_map(
            tuple(param for param in self.params if isinstance(param, TyperOption))
        )
        preview = protect_potential_program_values(args, host_options)
        program, pipeline_cache = (
            self._discover_program_with_artifacts() if preview != args else (None, None)
        )
        program_command = registered_command_for(program, pipeline_cache)
        protected, replacements = protect_host_option_values(args, program_command, host_options)
        remaining = super().parse_args(ctx, retain_end_of_options(protected, host_options))
        ctx.args[:] = [replacements.get(token, token) for token in ctx.args]
        if program is not None:
            cast(dict[str, object], ctx.meta)["registered_program"] = program
        if pipeline_cache is not None:
            cast(dict[str, object], ctx.meta)["registered_pipeline_cache"] = pipeline_cache
        return [replacements.get(token, token) for token in remaining]

    def _discover_program_with_artifacts(
        self,
    ) -> "tuple[ProgramDeclInfo | None, ProgramDiscoveryArtifacts | None]":
        """Discover the declaration and retain its reusable static artifacts."""
        from agnette.agm.cli_support.warning_levels import advisory_warning_policy
        from agnette.agm.commands.exec_program import registered_program_declaration

        artifacts: list[ProgramDiscoveryArtifacts] = []
        program = registered_program_declaration(
            self._program,
            self._registration.package,
            artifact_sink=artifacts,
            context=self._context,
            warning_policy=advisory_warning_policy(context=self._context),
        )
        return program, artifacts[0] if artifacts else None

    def invoke(self, ctx: click.Context) -> None:
        from agnette.agm.cli_support.program_discovery import registered_command_for
        from agnette.agm.cli_support.program_options import (
            CommandUsageError,
            ProgramHelpRequested,
            contains_help_flag,
            program_help_requested,
        )

        metadata = cast(dict[str, object], ctx.meta)
        cached_program = cast("ProgramDeclInfo | None", metadata.pop("registered_program", None))
        cached_pipeline = cast(
            "ProgramDiscoveryArtifacts | None", metadata.pop("registered_pipeline_cache", None)
        )
        discovered = cached_program is not None or cached_pipeline is not None

        def discover() -> "ProgramDeclInfo | None":
            nonlocal cached_program, cached_pipeline, discovered
            if not discovered:
                cached_program, cached_pipeline = self._discover_program_with_artifacts()
                discovered = True
            return cached_program

        def program_command() -> "tuple[ProgramDeclInfo | None, ProgramCommand | None]":
            declaration = discover()
            return declaration, registered_command_for(declaration, cached_pipeline)

        if contains_help_flag(ctx.args):
            # This is the first point at which an unknown command has been proven
            # to be registered, so AgL remains unloaded for all builtin commands.
            declaration, command = program_command()
            if program_help_requested(ctx.args, command):
                CommandPage(
                    self._help(program=declaration, command=command),
                    cached_pipeline,
                    complete=command is not None,
                ).show()
                return
        exec_args = ExecArgs(
            file=self._program,
            argument_tokens=list(ctx.args),
            pipeline_cache=cached_pipeline,
            **cast(_RunOptionValues, ctx.params),
        )
        from agnette.agm.cli_support.warning_levels import command_warning_policy
        from agnette.agm.commands.exec_program import run_registered

        # Registered commands take no ``--warning``: only ``[warnings]`` applies.
        warning_policy = command_warning_policy([self._path_name], context=self._context)
        try:
            run_registered(
                self._program,
                args=exec_args,
                package=self._registration.package,
                command_path=self._path_name,
                warning_policy=warning_policy,
                context=self._context,
            )
        except ProgramHelpRequested as exc:
            # A help request Click recognized only while parsing the program's
            # own command — a flag bundled into a short group of its own. The
            # request carries the very command it was parsing, so the help is
            # rendered from that rather than from a second build.
            print(self._help(program=exc.program, command=exc.command), end="")
        except CommandUsageError as exc:
            self._usage_error(exc.message, exc.program, exc.command)

    def _usage_error(
        self,
        message: str,
        program: "ProgramDeclInfo | None",
        command: "ProgramCommand | None" = None,
    ) -> NoReturn:
        """Report *message* with this command's help on stderr, and exit 1."""
        print(f"error: {message}\n", file=sys.stderr)
        print(self._help(program=program, command=command), end="", file=sys.stderr)
        raise SystemExit(1)

    def _help(self, *, program: "ProgramDeclInfo | None", command: "ProgramCommand | None") -> str:
        """Render this registered command's help for an already-discovered program."""
        return registered_command_help(
            self._path_name,
            self._registration,
            program=program,
            command=command,
            run_options=self._run_options,
        )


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
            try:
                index = load_command_index(
                    home=context.home, proj_dir=context.proj_dir, cwd=context.cwd
                )
            except ValueError as index_error:
                print(
                    f"error: AgM has no command '{args[0]}', and package commands cannot be "
                    f"looked up: {index_error}",
                    file=sys.stderr,
                )
                raise SystemExit(1) from index_error
            resolution = resolve_registered_command(args, index.commands)
            if resolution is None:
                ctx.fail(unknown_command_message(args[:1], index.commands))
            path_name = " ".join(args[: len(args) - len(resolution.trailing_args)])
            registration = resolution.registration
            command = (
                RegisteredHelpCommand(path_name, index.commands)
                if registration.program is None
                else RegisteredProgramCommand(
                    path_name,
                    registration.program,
                    registration,
                    registered_run_options(ctx),
                    context,
                )
            )
            return (
                path_name,
                command,
                list(resolution.trailing_args),
            )
