"""Commands registered by active packages: finding one, its help, and running it.

The ``agm`` executable comes here directly when its first word names no built-in command;
the Typer application (:mod:`agnette.agm.cli_dispatch`) hands over whatever else reaches a
registered command. Everything is built with Click alone, so running a package's program
loads neither Typer nor the definitions of the built-in commands.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, TypedDict, cast

import click

from agnette.agm.cli_support.args import ExecArgs
from agnette.agm.cli_support.execution_options import execution_options
from agnette.command_catalog import RESERVED_COMMAND_NAMES, has_subcommands, is_subcommand_path
from agnette.config.context import ConfigContext, current_config_context
from agnette.util.text import first_paragraph, keep_indented_paragraphs

if TYPE_CHECKING:
    from agnette.agl.runtime.types import ProgramDeclInfo
    from agnette.agm.cli_support.program_discovery import ProgramDiscoveryArtifacts
    from agnette.agm.cli_support.program_options import ProgramCommand
    from agnette.packages.activation import ActivationIndex, CommandRegistration


# Leaves every word the command does not declare, help flags included, to its handler.
_CONTEXT_SETTINGS: dict[str, bool | list[str]] = {
    "allow_extra_args": True,
    "ignore_unknown_options": True,
    "help_option_names": [],
}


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


def _path_length(item: tuple[str, CommandRegistration]) -> int:
    return len(item[0].split())


class _RunOptionValues(TypedDict):
    """The ``ExecArgs`` fields that :func:`execution_options` fill, keyed by option name."""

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
    its options are the program's own plus the execution options. Its prose is the
    program's ``@doc`` in full, falling back to the summary the activation
    index cached when the program itself cannot be read.
    """
    from agnette.agm.cli_support.program_options import render_program_help

    description = (None if program is None else program.doc) or registration.doc
    return render_program_help(
        command,
        program_name=f"agm {path_name}",
        description=description or "Run the registered AgL program.",
        extra_options=execution_options(),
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
    *,
    context: ConfigContext | None = None,
) -> CommandPage | None:
    """Return the page of *command_path* among registered *commands*, ``None`` if it is not there.

    *context* defaults to the current one.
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
        registered_command_help(path_name, registration, program=program, command=command),
        artifacts,
        complete=command is not None,
    )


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


class RegisteredHelpCommand(click.Command):
    """The group *path_name* of registered *commands*, whose default action displays its help."""

    def __init__(self, path_name: str, commands: Mapping[str, CommandRegistration]) -> None:
        super().__init__(name="registered-group", context_settings=_CONTEXT_SETTINGS)
        self._path_name = path_name
        self._commands = commands

    def invoke(self, ctx: click.Context) -> None:
        unknown = next((arg for arg in ctx.args if arg not in ("--help", "-h")), None)
        if unknown is None:
            group_page(self._path_name, self._commands).show()
        elif ctx.args[0].startswith("-"):
            ctx.fail(f"unknown option or argument '{unknown}'")
        else:
            from agnette.agm.parser import unknown_command_message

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


class RegisteredProgramCommand(click.Command):
    """Runs one AgL program of the invocation's *context* with the execution options and arguments.

    The options are ``agm exec``'s, and the arguments the program's own.
    """

    def __init__(
        self,
        path_name: str,
        program: str,
        registration: CommandRegistration,
        context: ConfigContext,
    ) -> None:
        super().__init__(name="registered-program", context_settings=_CONTEXT_SETTINGS)
        self._options = execution_options()
        self.params.extend(self._options)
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

        host_options = option_value_map(self._options)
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
        )


@dataclass(frozen=True, slots=True)
class RegisteredInvocation:
    """The registered command that a command line names, and the words left for it."""

    path_name: str
    command: click.Command
    args: list[str]

    def run(self) -> None:
        """Run the command; its usage errors name it beneath ``agm``."""
        agm = click.Context(click.Command("agm"), info_name="agm")
        with self.command.make_context(self.path_name, self.args, parent=agm) as ctx:
            self.command.invoke(ctx)


def active_commands(context: ConfigContext, requested: str) -> Mapping[str, CommandRegistration]:
    """Return the commands registered in *context*, or exit: *requested* may be one of them."""
    try:
        return load_command_index(
            home=context.home, proj_dir=context.proj_dir, cwd=context.cwd
        ).commands
    except ValueError as error:
        print(
            f"error: AgM has no command '{requested}', and package commands cannot be "
            f"looked up: {error}",
            file=sys.stderr,
        )
        raise SystemExit(1) from error


def find_registered_command(
    args: Sequence[str], commands: Mapping[str, CommandRegistration], context: ConfigContext
) -> RegisteredInvocation | None:
    """Return the one of *commands*, registered in *context*, that *args* start with, if any."""
    resolution = resolve_registered_command(args, commands)
    if resolution is None:
        return None
    registration = resolution.registration
    trailing_args = list(resolution.trailing_args)
    path_name = " ".join(args[: len(args) - len(trailing_args)])
    command = (
        RegisteredHelpCommand(path_name, commands)
        if registration.program is None
        else RegisteredProgramCommand(path_name, registration.program, registration, context)
    )
    return RegisteredInvocation(path_name, command, trailing_args)


def run_registered_command(args: Sequence[str]) -> bool:
    """Run the registered command that the command line *args* starts with; whether there is one.

    A command line that starts with an option or a built-in command is left alone, without
    looking for registrations.
    """
    if not args or args[0].startswith("-") or args[0] in RESERVED_COMMAND_NAMES:
        return False
    context = current_config_context()
    found = find_registered_command(args, active_commands(context, args[0]), context)
    if found is None:
        return False
    found.run()
    return True
