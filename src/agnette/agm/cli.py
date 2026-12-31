"""AgM (Agnette Manager) command-line interface implemented with Typer."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, Protocol, cast

import typer
from typer.core import TyperCommand

from agnette.agm import completion, help_cache, shell_completion
from agnette.agm.cli_dispatch import RegisteredCommandGroup, set_dry_run
from agnette.agm.cli_support.args import (
    CheckArgs,
    CloseArgs,
    ConfigCopyArgs,
    ConfigEnvArgs,
    ConfigUpdateArgs,
    DepNewArgs,
    DepRemoveArgs,
    DepSwitchArgs,
    DevDefinitionArgs,
    DevHighlightArgs,
    ExecArgs,
    InitArgs,
    OpenArgs,
    PkgCheckArgs,
    PkgCreateArgs,
    PkgInfoArgs,
    PkgInitArgs,
    PkgInstallArgs,
    PkgListArgs,
    PkgSwitchArgs,
    PkgSyncArgs,
    PkgUninstallArgs,
    ReplArgs,
    RunArgs,
    TestArgs,
    TmuxCloseArgs,
    TmuxLayoutArgs,
    TmuxOpenArgs,
    WorktreeNewArgs,
    WorktreeRemoveArgs,
)
from agnette.agm.cli_support.execution_options import execution_option_spec
from agnette.agm.main import completing
from agnette.agm.parser import (
    command_path_named_by,
    error_clause,
    exit_with_usage_error,
    help_page_for,
    overview_page,
)
from agnette.core.parse import (
    DEFAULT_TEST_TIMEOUT,
    InvalidTimeoutError,
    parse_positive_timeout,
)
from agnette.util.text import name_clause

if TYPE_CHECKING:
    from agnette.agl.runtime.types import ProgramDeclInfo
    from agnette.agm.cli_support.program_discovery import ExecProgramDiscovery

shell_completion.install_script()

_BASE_CONTEXT_SETTINGS: dict[str, bool | list[str]] = {"help_option_names": []}
# Lets the engine-setting flags, which the command parses itself, through Click.
_ENGINE_FLAGS_CONTEXT_SETTINGS: dict[str, bool | list[str]] = {
    "allow_extra_args": True,
    "ignore_unknown_options": True,
}
_RUN_CONTEXT_SETTINGS: dict[str, bool | list[str]] = {
    "help_option_names": [],
    "allow_extra_args": True,
    "ignore_unknown_options": True,
}


class _ContextWithMetadata(Protocol):
    """The Click context metadata AgM stores for one invocation."""

    meta: dict[str, object]


def _command_path_from_context(ctx: typer.Context) -> list[str]:
    names: list[str | None] = []
    current: typer.Context | None = ctx
    while current is not None and current.parent is not None:
        names.append(current.info_name)
        current = current.parent
    return [name for name in reversed(names) if name is not None]


def _print_command_help(command_path: Sequence[str]) -> None:
    """Print a built-in command's help page, or the overview for the empty path, as all output.

    Raises ``ValueError`` for a path that names no built-in command.
    """
    if command_path:
        page = help_page_for(command_path)
        print(page, end="")
        help_cache.keep(page)
        return
    page, complete = overview_page()
    print(page, end="")
    if complete:
        from agnette.agm.cli_support.help_pages import keep_registry_page

        keep_registry_page(page)


def _print_context_help(ctx: typer.Context, param: object, value: bool) -> None:
    del param
    if not value or ctx.resilient_parsing:
        return
    _print_command_help(_command_path_from_context(ctx))
    raise typer.Exit()


def _print_versions(ctx: typer.Context, param: object, value: bool) -> None:
    del param
    if not value or ctx.resilient_parsing:
        return
    from agnette.packages.manifest import load_manifest
    from agnette.stdlib_locator import shipped_stdlib_root
    from agnette.version import AGM_VERSION

    manifest = shipped_stdlib_root() / "package.toml"
    page = (
        f"AgM (Agnette Manager) version: {AGM_VERSION}\n"
        f"AgL (Agnette Language) stdlib version: {load_manifest(manifest).version}\n"
    )
    print(page, end="")
    help_cache.keep(page, help_cache.Sources(files=[manifest]))
    raise typer.Exit()


def _group_help(ctx: typer.Context, *command_path: str) -> None:
    """Print a command group's own help when it is invoked with no subcommand.

    The root group has no command path of its own and prints the overview.
    """
    if ctx.invoked_subcommand is None:
        _print_command_help(command_path)
        raise typer.Exit()


def _help_option() -> bool:
    return typer.Option(
        False,
        "-h",
        "--help",
        callback=_print_context_help,
        expose_value=False,
        is_eager=True,
    )


def _version_option() -> bool:
    return typer.Option(
        False,
        "--version",
        callback=_print_versions,
        expose_value=False,
        is_eager=True,
        help="Show the AgM and AgL standard-library versions.",
    )


def _dry_run_option() -> bool:
    return typer.Option(
        False,
        "--dry-run",
        callback=set_dry_run,
        expose_value=False,
        is_eager=True,
        help="Print planned actions instead of performing them.",
    )


def _no_fetch_option() -> bool:
    return typer.Option(
        True,
        "--no-fetch/--fetch",
        help="Use local Git refs (default); --fetch refreshes remote refs first.",
    )


def _echo_option() -> bool | None:
    option = execution_option_spec("echo")
    return typer.Option(
        None,
        *option.declarations,
        metavar=option.metavar,
        help="Echo agent turn output to stderr.",
    )


def _max_call_depth_option() -> int | None:
    option = execution_option_spec("max_call_depth")
    return typer.Option(
        None,
        *option.declarations,
        min=1,
        metavar=option.metavar,
        help="Maximum call depth.",
    )


def _module_path_option() -> list[str]:
    return typer.Option(
        [],
        "-I",
        "--module-path",
        metavar="DIR",
        help="Add a module search root, an existing directory (repeatable).",
        autocompletion=completion.complete_dir_argument,
    )


def _no_stdlib_option() -> bool:
    return typer.Option(False, "--no-stdlib", help="Disable the automatic import std/prelude::*.")


def _warning_option() -> list[str]:
    return typer.Option(
        [],
        "--warning",
        metavar="NAME=LEVEL",
        help="Set a static warning's level: allow, warn, or deny (repeatable).",
        autocompletion=completion.complete_warning,
    )


def _missing_arguments(command_path: Sequence[str], arguments: dict[str, object]) -> NoReturn:
    """Exit with a usage error naming each of *arguments* (metavar to value) left out."""
    joined = ", ".join(name for name, value in arguments.items() if value is None)
    exit_with_usage_error(command_path, f"error: the following arguments are required: {joined}")


def _require_value(
    value: str | Path | None,
    *,
    command_path: Sequence[str],
    name: str,
) -> str:
    if value is None:
        _missing_arguments(command_path, {name: None})
    return str(value)


def _reject_option_conflict(
    command_path: Sequence[str], first: str, second: str, *, conflicting: bool
) -> None:
    """Reject a command line that gave two options which exclude each other."""
    if conflicting:
        exit_with_usage_error(command_path, f"error: {first} and {second} are mutually exclusive")


app = typer.Typer(
    cls=RegisteredCommandGroup,
    context_settings=_BASE_CONTEXT_SETTINGS,
    invoke_without_command=True,
)

config_app = typer.Typer(context_settings=_BASE_CONTEXT_SETTINGS, invoke_without_command=True)
worktree_app = typer.Typer(context_settings=_BASE_CONTEXT_SETTINGS, invoke_without_command=True)
workspace_app = typer.Typer(context_settings=_BASE_CONTEXT_SETTINGS, invoke_without_command=True)
sync_app = typer.Typer(context_settings=_BASE_CONTEXT_SETTINGS, invoke_without_command=True)
dep_app = typer.Typer(context_settings=_BASE_CONTEXT_SETTINGS, invoke_without_command=True)
pkg_app = typer.Typer(context_settings=_BASE_CONTEXT_SETTINGS, invoke_without_command=True)
dev_app = typer.Typer(context_settings=_BASE_CONTEXT_SETTINGS, invoke_without_command=True)
tmux_app = typer.Typer(context_settings=_BASE_CONTEXT_SETTINGS, invoke_without_command=True)


@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    _help: bool = _help_option(),
    _version: bool = _version_option(),
) -> None:
    del _help
    del _version
    _group_help(ctx)


@app.command()
def help(
    ctx: typer.Context,
    help_command: list[str] | None = typer.Argument(
        None,
        metavar="command",
        autocompletion=completion.complete_help_path,
    ),
    _help: bool = _help_option(),
) -> None:
    del _help
    try:
        _print_command_help(help_command or ())
    except ValueError:
        from agnette.agm.cli_dispatch import print_registered_command_help

        print_registered_command_help(help_command or (), ctx)
    raise typer.Exit()


def _run_workspace_open(
    *,
    command_path: Sequence[str],
    target: str | None,
    detached: bool,
    pane_count: str | None,
    parent: str | None,
    no_fetch: bool,
) -> None:
    import agnette.agm.commands.workspace.open as workspace_open_command

    workspace_open_command.run(
        OpenArgs(
            detached=detached,
            pane_count=pane_count,
            parent=parent,
            branch=_require_value(target, command_path=command_path, name="TARGET"),
            no_fetch=no_fetch,
        )
    )


def _run_workspace_close(
    *,
    command_path: Sequence[str],
    branch: str | None,
    force: bool,
    force_delete: bool,
    keep_branch: bool,
    keep_workspace: bool,
) -> None:
    import agnette.agm.commands.workspace.close as workspace_close_command

    workspace_close_command.run(
        CloseArgs(
            branch=_require_value(
                branch,
                command_path=command_path,
                name="BRANCH",
            ),
            force=force,
            force_delete=force_delete,
            keep_branch=keep_branch,
            keep_workspace=keep_workspace,
        )
    )


@app.command()
def open(
    target: str | None = typer.Argument(
        None,
        metavar="TARGET",
        autocompletion=completion.complete_open_target,
    ),
    detached: bool = typer.Option(
        False, "-d", "--detach", "--detached", help="Open the session detached."
    ),
    pane_count: str | None = typer.Option(
        None,
        "-n",
        "--num-panes",
        help="Create the session with this many panes.",
        autocompletion=completion.complete_pane_count,
    ),
    parent: str | None = typer.Option(
        None,
        "-p",
        "--parent",
        help="Base a new branch on this workspace.",
        autocompletion=completion.complete_worktree_branch,
    ),
    no_fetch: bool = _no_fetch_option(),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    _run_workspace_open(
        command_path=["open"],
        target=target,
        detached=detached,
        pane_count=pane_count,
        parent=parent,
        no_fetch=no_fetch,
    )


@app.command()
def close(
    branch: str | None = typer.Argument(
        None,
        metavar="BRANCH",
        autocompletion=completion.complete_close_branch,
    ),
    force: bool = typer.Option(
        False,
        "-f",
        "--force",
        help=(
            "Force remove the branch workspace's Git worktree (even with untracked files) "
            "and force delete the branch (git branch -D)."
        ),
    ),
    force_delete: bool = typer.Option(
        False,
        "-D",
        help="Force delete the branch (git branch -D) instead of safe delete (git branch -d).",
    ),
    keep_branch: bool = typer.Option(
        False,
        "--keep-branch",
        help="Remove the branch workspace's Git worktree but keep the local branch.",
    ),
    keep_workspace: bool = typer.Option(
        False,
        "--keep-workspace",
        help="Keep the branch workspace and local branch; only close the workspace session.",
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    _run_workspace_close(
        command_path=["close"],
        branch=branch,
        force=force,
        force_delete=force_delete,
        keep_branch=keep_branch,
        keep_workspace=keep_workspace,
    )


@config_app.callback(invoke_without_command=True)
def config_callback(
    ctx: typer.Context,
    _help: bool = _help_option(),
) -> None:
    del _help
    _group_help(ctx, "config")


@config_app.command(name="cp")
def config_cp(
    dirname: Path | None = typer.Argument(
        None,
        metavar="DIRNAME",
        autocompletion=completion.complete_path_argument,
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.config.copy as config_copy_command

    del _help
    del _dry_run
    config_copy_command.run(
        ConfigCopyArgs(
            dirname=_require_value(dirname, command_path=["config", "cp"], name="DIRNAME"),
        )
    )


@config_app.command(name="copy")
def config_copy(
    dirname: Path | None = typer.Argument(
        None,
        metavar="DIRNAME",
        autocompletion=completion.complete_path_argument,
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.config.copy as config_copy_command

    del _help
    del _dry_run
    config_copy_command.run(
        ConfigCopyArgs(
            dirname=_require_value(dirname, command_path=["config", "copy"], name="DIRNAME"),
        )
    )


@config_app.command(name="env")
def config_env(
    _help: bool = _help_option(),
) -> None:
    import agnette.agm.commands.config.env as config_env_command

    del _help
    config_env_command.run(ConfigEnvArgs())


@config_app.command(name="update")
def config_update(
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.config.update as config_update_command

    del _help
    del _dry_run
    config_update_command.run(ConfigUpdateArgs())


@workspace_app.callback(invoke_without_command=True)
def workspace_callback(
    ctx: typer.Context,
    _help: bool = _help_option(),
) -> None:
    del _help
    _group_help(ctx, ctx.info_name or "workspace")


@workspace_app.command(name="open")
def workspace_open(
    target: str | None = typer.Argument(
        None,
        metavar="TARGET",
        autocompletion=completion.complete_open_target,
    ),
    detached: bool = typer.Option(
        False, "-d", "--detach", "--detached", help="Open the session detached."
    ),
    pane_count: str | None = typer.Option(
        None,
        "-n",
        "--num-panes",
        help="Create the session with this many panes.",
        autocompletion=completion.complete_pane_count,
    ),
    parent: str | None = typer.Option(
        None,
        "-p",
        "--parent",
        help="Base a new branch on this workspace.",
        autocompletion=completion.complete_worktree_branch,
    ),
    no_fetch: bool = _no_fetch_option(),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    _run_workspace_open(
        command_path=["workspace", "open"],
        target=target,
        detached=detached,
        pane_count=pane_count,
        parent=parent,
        no_fetch=no_fetch,
    )


@workspace_app.command(name="close")
def workspace_close(
    branch: str | None = typer.Argument(
        None,
        metavar="BRANCH",
        autocompletion=completion.complete_close_branch,
    ),
    force: bool = typer.Option(
        False,
        "-f",
        "--force",
        help=(
            "Force remove the branch workspace's Git worktree (even with untracked files) "
            "and force delete the branch (git branch -D)."
        ),
    ),
    force_delete: bool = typer.Option(
        False,
        "-D",
        help="Force delete the branch (git branch -D) instead of safe delete (git branch -d).",
    ),
    keep_branch: bool = typer.Option(
        False,
        "--keep-branch",
        help="Remove the branch workspace's Git worktree but keep the local branch.",
    ),
    keep_workspace: bool = typer.Option(
        False,
        "--keep-workspace",
        help="Keep the branch workspace and local branch; only close the workspace session.",
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    _run_workspace_close(
        command_path=["workspace", "close"],
        branch=branch,
        force=force,
        force_delete=force_delete,
        keep_branch=keep_branch,
        keep_workspace=keep_workspace,
    )


@workspace_app.command(name="setup")
def workspace_setup(
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.workspace.setup as workspace_setup_command

    del _help
    del _dry_run
    workspace_setup_command.run()


@workspace_app.command(name="list")
def workspace_list(
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Show workspace directories."),
    _help: bool = _help_option(),
) -> None:
    import agnette.agm.commands.workspace.list as workspace_list_command

    del _help
    workspace_list_command.run(verbose=verbose)


@workspace_app.command(name="shell-regen")
def workspace_shell_regen(
    shell_dir: str | None = typer.Argument(
        None, metavar="SHELL_DIR", help="Per-session shell directory to regenerate."
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.workspace.shell_regen as workspace_shell_regen_command

    del _help
    del _dry_run
    workspace_shell_regen_command.run(
        shell_dir=_require_value(
            shell_dir, command_path=["workspace", "shell-regen"], name="SHELL_DIR"
        )
    )


@worktree_app.callback(invoke_without_command=True)
def worktree_callback(
    ctx: typer.Context,
    _help: bool = _help_option(),
) -> None:
    del _help
    _group_help(ctx, ctx.info_name or "worktree")


@worktree_app.command()
def new(
    branch: str | None = typer.Argument(
        None,
        metavar="BRANCH",
        autocompletion=completion.complete_worktree_branch,
    ),
    worktrees_dir: Path | None = typer.Option(
        None,
        "-d",
        "--dir",
        help="Create the worktree under DIR.",
        autocompletion=completion.complete_path_argument,
    ),
    no_fetch: bool = _no_fetch_option(),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.worktree.new as worktree_new_command

    del _help
    del _dry_run
    worktree_new_command.run(
        WorktreeNewArgs(
            worktrees_dir=str(worktrees_dir) if worktrees_dir is not None else None,
            branch=_require_value(branch, command_path=["worktree", "new"], name="BRANCH"),
            no_fetch=no_fetch,
        )
    )


def _print_program_candidates(entry_programs: "tuple[ProgramDeclInfo, ...]") -> None:
    """List the entry programs a reader can select with ``-p``.

    Printed instead of one program's own help when the source declares
    several and none was selected: no single command stands for the
    invocation, so the reader is shown what to select.
    """
    if len(entry_programs) < 2:
        return
    print()
    print("Declared programs (select one with -p to see its own options):")
    for candidate in entry_programs:
        print(f"  {candidate.declaration_path}")


def _exec_print_help(
    discovery: "ExecProgramDiscovery",
    *,
    tokens: "Sequence[str]",
    file: str | None,
    code: str | None,
    program: str | None = None,
) -> bool:
    """Print the help *tokens* request, if they request any; report whether they did.

    The selected program's own command owns ``-h``/``--help``, so Click reads
    the tokens and decides: a ``-h`` supplied as a value-taking option's own
    value is that value, not a help request, and this invocation runs
    normally. When it is a help request, the program's own command help is
    what a reader gets — its usage line, its ``@doc``, and one entry per
    visible parameter. Without a program to build a command from (no source
    selector, a source that does not compile, several entry programs and none
    selected, or a colliding flag projection) ``agm exec``'s own help is
    printed instead, followed by the selectable programs when several were
    discovered.
    """
    from agnette.agm.cli_support.program_discovery import unmatched_program_message
    from agnette.agm.cli_support.program_options import (
        contains_help_flag,
        exec_program_help,
        program_help_requested,
    )

    if not contains_help_flag(tokens):
        return False
    if file is None and code is None:
        _print_command_help(["exec"])
        return True
    selection = discovery.selection(file)
    program_command = discovery.command_for_file(file)
    if not program_help_requested(tokens, program_command):
        return False
    if program_command is None:
        if selection.requested_unmatched:
            # The reader named a program that does not exist. Help and
            # execution agree on that: there is no command to describe, so the
            # request fails exactly as running it would.
            print(
                unmatched_program_message(selection.requested, selection.entry_programs),
                file=sys.stderr,
            )
            raise SystemExit(1)
        print(help_page_for(["exec"]), end="")
        _print_program_candidates(selection.entry_programs)
        return True
    print(
        exec_program_help(program_command, file=file, program=program),
        end="",
    )
    return True


@app.command(name="exec", context_settings=_RUN_CONTEXT_SETTINGS, cls=completion.ExecCommand)
def exec_cmd(
    ctx: typer.Context,
    tail: list[str] | None = typer.Argument(
        None,
        metavar="FILE",
        autocompletion=completion.complete_exec_tail,
    ),
    code: str | None = typer.Option(
        None,
        "-c",
        "--code",
        metavar="SOURCE",
        help="AgL program source.",
    ),
    program: str | None = typer.Option(
        None,
        "-p",
        "--program",
        metavar="PATH",
        help="Select a program def by declaration path.",
    ),
    echo: bool | None = _echo_option(),
    max_call_depth: int | None = _max_call_depth_option(),
    module_paths: list[str] = _module_path_option(),
    no_stdlib: bool = _no_stdlib_option(),
    warning: list[str] = _warning_option(),
) -> None:
    # ``_RUN_CONTEXT_SETTINGS`` disables Click's built-in ``--help`` interception
    # (``help_option_names: []``) and lets unknown options through, so the whole
    # tail — the FILE argument, the program's own option tokens, and the help
    # flags — arrives here as one catch-all.  ``split_exec_tail`` is the single
    # place that says which token is the FILE and which the program reads.
    from agnette.agm.cli_support.exec_target import NO_PROGRAM_SOURCE
    from agnette.agm.cli_support.program_discovery import ExecProgramDiscovery
    from agnette.agm.cli_support.program_options import split_exec_tail
    from agnette.agm.cli_support.warning_levels import (
        advisory_warning_policy,
        command_warning_policy,
    )

    # One discovery for the whole invocation: the tail split probes candidate
    # FILE tokens with it, and the help surface below then asks about the
    # token it settled on, without paying for a second static pipeline pass.
    metadata = cast(_ContextWithMetadata, ctx).meta
    cached_discovery = metadata.pop("exec_program_discovery", None)
    discovery = (
        cached_discovery
        if isinstance(cached_discovery, ExecProgramDiscovery)
        else ExecProgramDiscovery(
            code=code,
            requested_program=program,
            module_paths=module_paths,
            no_stdlib=no_stdlib,
            warning_policy=advisory_warning_policy(warning),
        )
    )
    selected = split_exec_tail(
        tail or (),
        program_command_for_file=None if code is not None else discovery.command_for_file,
    )
    file = selected.file
    argument_tokens = list(selected.tokens)
    if _exec_print_help(
        discovery,
        tokens=argument_tokens,
        file=file,
        code=code,
        program=program,
    ):
        raise SystemExit(0)
    if code is not None and file is not None:
        exit_with_usage_error(
            ["exec"],
            f"error: positional argument '{file}' is not allowed with -c/--code, which takes "
            "program arguments only as options",
        )
    if code is None and file is None:
        exit_with_usage_error(["exec"], f"error: {NO_PROGRAM_SOURCE}")
    exec_args = ExecArgs(
        file=file,
        code=code,
        program=program,
        argument_tokens=argument_tokens,
        echo=echo,
        max_call_depth=max_call_depth,
        module_paths=module_paths,
        no_stdlib=no_stdlib,
        pipeline_cache=discovery.cached_artifacts(file),
    )
    # Resolved once after help, so a bad flag or table never blocks help; the
    # discovery above was governed by the same policy, so the run reuses it.
    warning_policy = command_warning_policy(["exec"], warning)
    # Imported lazily: pulls in the AgL DSL (runtime, codec, jsonschema), which
    # would otherwise slow every non-AgL ``agm`` invocation's startup.
    import agnette.agm.commands.exec as exec_command

    exec_command.run(exec_args, warning_policy=warning_policy)


@app.command(
    name="repl", context_settings=_ENGINE_FLAGS_CONTEXT_SETTINGS, cls=completion.ReplCommand
)
def repl_cmd(
    tokens: list[str] | None = typer.Argument(
        None,
        metavar="[ENGINE-SETTING-OPTION]...",
        help="Engine setting options (--timeout 30s, --no-trace, ...).",
    ),
    echo: bool | None = _echo_option(),
    max_call_depth: int | None = _max_call_depth_option(),
    quiet: bool = typer.Option(
        False,
        "--quiet",
        help="Do not echo entry results.",
    ),
    no_stdlib: bool = _no_stdlib_option(),
    warning: list[str] = _warning_option(),
    plain: bool = typer.Option(
        False,
        "--plain",
        help="Use the plain line front end even on a terminal.",
    ),
    _help: bool = _help_option(),
) -> None:
    del _help
    repl_args = ReplArgs(
        echo=echo,
        max_call_depth=max_call_depth,
        quiet=quiet,
        no_stdlib=no_stdlib,
        tokens=list(tokens or ()),
        plain=plain,
    )
    # Imported lazily: pulls in the AgL DSL (runtime, repl console), which would
    # otherwise slow every non-AgL ``agm`` invocation's startup.
    import agnette.agm.commands.repl as repl_command
    from agnette.agm.cli_support.warning_levels import command_warning_policy

    repl_command.run(repl_args, warning_policy=command_warning_policy(["repl"], warning))


@app.command(name="check")
def check_cmd(
    file: list[str] | None = typer.Argument(
        None,
        metavar="FILE...",
        autocompletion=completion.complete_agl_file,
    ),
    module_paths: list[str] = _module_path_option(),
    no_stdlib: bool = _no_stdlib_option(),
    warning: list[str] = _warning_option(),
    _help: bool = _help_option(),
) -> None:
    del _help
    if not file:
        _missing_arguments(["check"], {"FILE": None})
    # Imported lazily: pulls in the AgL DSL (runtime, jsonschema), which would
    # otherwise slow every non-AgL ``agm`` invocation's startup.
    import agnette.agm.commands.check as check_command
    from agnette.agm.cli_support.warning_levels import command_warning_policy

    check_command.run(
        CheckArgs(
            files=file,
            module_paths=module_paths,
            no_stdlib=no_stdlib,
        ),
        warning_policy=command_warning_policy(["check"], warning),
    )


@app.command(name="test")
def test_cmd(
    target: list[str] | None = typer.Argument(
        None,
        metavar="TARGET...",
        autocompletion=completion.complete_agl_file,
    ),
    module_paths: list[str] = _module_path_option(),
    no_stdlib: bool = _no_stdlib_option(),
    warning: list[str] = _warning_option(),
    jobs: int | None = typer.Option(
        None, "--jobs", metavar="N", min=1, help="Run N tests at a time."
    ),
    timeout: str = typer.Option(
        f"{DEFAULT_TEST_TIMEOUT:g}",
        "--timeout",
        metavar="DURATION",
        help="Limit each test's wall-clock time.",
    ),
    fail_fast: bool = typer.Option(False, "--fail-fast", help="Stop after the first failure."),
    show_output: bool = typer.Option(
        False, "--show-output", help="Show the output of passing tests too."
    ),
    quiet: bool = typer.Option(
        False, "--quiet", help="Show progress as one character per test; name only failures."
    ),
    list_only: bool = typer.Option(False, "--list", help="List the selected tests."),
    _help: bool = _help_option(),
) -> None:
    del _help
    try:
        seconds = parse_positive_timeout(timeout)
    except InvalidTimeoutError as exc:
        exit_with_usage_error(["test"], f"error: invalid --timeout {exc.value!r}: {exc.problem}")
    # Imported lazily: pulls in the AgL DSL and the test runner.
    import agnette.agm.commands.test as test_command
    from agnette.agm.cli_support.warning_levels import flag_warning_policy

    test_command.run(
        TestArgs(
            targets=list(target or ()),
            module_paths=module_paths,
            no_stdlib=no_stdlib,
            jobs=jobs,
            timeout=seconds,
            fail_fast=fail_fast,
            show_output=show_output,
            quiet=quiet,
            list_only=list_only,
        ),
        warning_policy=flag_warning_policy(["test"], warning),
    )


@worktree_app.command(name="rm")
def worktree_rm(
    branch: str | None = typer.Argument(
        None,
        metavar="BRANCH",
        autocompletion=completion.complete_close_branch,
    ),
    force: bool = typer.Option(
        False, "-f", "--force", help="Force removal of locked or dirty worktrees."
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.worktree.remove as worktree_remove_command

    del _help
    del _dry_run
    worktree_remove_command.run(
        WorktreeRemoveArgs(
            force=force,
            branch=_require_value(branch, command_path=["wt", "rm"], name="BRANCH"),
        )
    )


@worktree_app.command(name="remove")
def worktree_remove(
    branch: str | None = typer.Argument(
        None,
        metavar="BRANCH",
        autocompletion=completion.complete_close_branch,
    ),
    force: bool = typer.Option(
        False, "-f", "--force", help="Force removal of locked or dirty worktrees."
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.worktree.remove as worktree_remove_command

    del _help
    del _dry_run
    worktree_remove_command.run(
        WorktreeRemoveArgs(
            force=force,
            branch=_require_value(branch, command_path=["worktree", "remove"], name="BRANCH"),
        )
    )


@dep_app.callback(invoke_without_command=True)
def dep_callback(
    ctx: typer.Context,
    _help: bool = _help_option(),
) -> None:
    del _help
    _group_help(ctx, "dep")


@dep_app.command(name="list")
def dep_list(
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Show checkout paths."),
    list_all: bool = typer.Option(False, "--all", help="List all dependency checkouts on disk."),
    _help: bool = _help_option(),
) -> None:
    import agnette.agm.commands.dep.list as dep_list_command

    del _help
    dep_list_command.run(verbose=verbose, all_checkouts=list_all)


@dep_app.command(name="new")
def new_dep(
    repo_url: str | None = typer.Argument(None, metavar="REPO_URL"),
    branch: str | None = typer.Option(
        None, "-b", "--branch", help="Clone BRANCH instead of the default branch."
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.dep.new as dep_new_command

    del _help
    del _dry_run
    dep_new_command.run(
        DepNewArgs(
            branch=branch,
            repo_url=_require_value(
                repo_url,
                command_path=["dep", "new"],
                name="REPO_URL",
            ),
        )
    )


@dep_app.command(name="switch")
def dep_switch(
    dep: str | None = typer.Argument(
        None,
        metavar="DEP",
        autocompletion=completion.complete_dep_name,
    ),
    branch: str | None = typer.Argument(
        None,
        metavar="BRANCH",
        autocompletion=completion.complete_dep_branch,
    ),
    create_branch: bool = typer.Option(
        False,
        "-b",
        "--branch",
        help="Create DEP's BRANCH from the dependency's default branch before adding it.",
    ),
    no_fetch: bool = _no_fetch_option(),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.dep.switch as dep_switch_command

    del _help
    del _dry_run
    if dep is None or branch is None:
        _missing_arguments(["dep", "switch"], {"DEP": dep, "BRANCH": branch})
    dep_switch_command.run(
        DepSwitchArgs(
            dep=dep,
            branch=branch,
            create_branch=create_branch,
            no_fetch=no_fetch,
        )
    )


@dep_app.command(name="rm")
def dep_rm(
    target: str | None = typer.Argument(
        None,
        metavar="TARGET",
        autocompletion=completion.complete_dep_target,
    ),
    all: bool = typer.Option(False, "--all", help="Remove the entire dependency directory."),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    _run_dep_remove(command_path=["dep", "rm"], target=target, all=all)


@dep_app.command(name="remove")
def dep_remove(
    target: str | None = typer.Argument(
        None,
        metavar="TARGET",
        autocompletion=completion.complete_dep_target,
    ),
    all: bool = typer.Option(False, "--all", help="Remove the entire dependency directory."),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    _run_dep_remove(command_path=["dep", "remove"], target=target, all=all)


def _run_dep_remove(*, command_path: list[str], target: str | None, all: bool) -> None:
    import agnette.agm.commands.dep.remove as dep_remove_command

    dep_remove_command.run(
        DepRemoveArgs(
            all=all,
            target=_require_value(
                target,
                command_path=command_path,
                name="DEP/NAME_OR_BRANCH",
            ),
        )
    )


@dev_app.callback(invoke_without_command=True)
def dev_callback(
    ctx: typer.Context,
    _help: bool = _help_option(),
) -> None:
    del _help
    _group_help(ctx, "dev")


@dev_app.command(name="definition")
def dev_definition(
    file: str | None = typer.Argument(
        None,
        metavar="FILE",
        autocompletion=completion.complete_agl_file,
    ),
    line: int | None = typer.Argument(None, metavar="LINE"),
    column: int | None = typer.Argument(None, metavar="COLUMN"),
    module_paths: list[str] = _module_path_option(),
    no_stdlib: bool = _no_stdlib_option(),
    stdin: bool = typer.Option(False, "--stdin"),
    _help: bool = _help_option(),
) -> None:
    del _help
    if file is None or line is None or column is None:
        _missing_arguments(["dev", "definition"], {"FILE": file, "LINE": line, "COLUMN": column})
    import agnette.agm.commands.dev.definition as definition_command

    definition_command.run(
        DevDefinitionArgs(
            file=file,
            line=line,
            column=column,
            module_paths=module_paths,
            no_stdlib=no_stdlib,
            stdin=stdin,
        )
    )


@dev_app.command(name="highlight")
def dev_highlight(
    target: str | None = typer.Argument(
        None,
        metavar="TARGET",
        autocompletion=completion.complete_highlight_target,
    ),
    output: str | None = typer.Option(
        None,
        "--output",
        metavar="PATH",
        autocompletion=completion.complete_path_argument,
    ),
    _help: bool = _help_option(),
) -> None:
    del _help
    from agnette.agl.highlight.targets import TARGETS

    command_path = ["dev", "highlight"]
    selected = _require_value(target, command_path=command_path, name="TARGET")
    if selected not in TARGETS:
        hint = name_clause(selected, TARGETS, "targets")
        exit_with_usage_error(command_path, f"error: no such target '{selected}'; {hint}")

    import agnette.agm.commands.dev.highlight as highlight_command

    highlight_command.run(DevHighlightArgs(target=selected, output=output))


@pkg_app.callback(invoke_without_command=True)
def pkg_callback(
    ctx: typer.Context,
    _help: bool = _help_option(),
) -> None:
    del _help
    _group_help(ctx, "pkg")


@pkg_app.command(name="check")
def pkg_check(
    directory: str | None = typer.Argument(
        None,
        metavar="DIR",
        autocompletion=completion.complete_dir_argument,
    ),
    _help: bool = _help_option(),
) -> None:
    del _help
    import agnette.agm.commands.pkg.check as pkg_check_command

    pkg_check_command.run(PkgCheckArgs(directory=directory))


@pkg_app.command(name="init")
def pkg_init(
    directory: str | None = typer.Argument(
        None,
        metavar="DIR",
        autocompletion=completion.complete_dir_argument,
    ),
    name: str | None = typer.Option(None, "--name", metavar="NAME"),
    version: str = typer.Option("0.1.0", "--version", metavar="VERSION"),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    import agnette.agm.commands.pkg.init as pkg_init_command

    pkg_init_command.run(PkgInitArgs(directory=directory, name=name, version=version))


@pkg_app.command(name="create")
def pkg_create(
    directory: str | None = typer.Argument(
        None,
        metavar="DIR",
        autocompletion=completion.complete_dir_argument,
    ),
    output: str | None = typer.Option(None, "-o", "--output", metavar="FILE"),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    import agnette.agm.commands.pkg.create as pkg_create_command

    pkg_create_command.run(PkgCreateArgs(directory=directory, output=output))


@pkg_app.command(name="install")
def pkg_install(
    source: str | None = typer.Argument(
        None, metavar="SRC", autocompletion=completion.complete_package_source
    ),
    editable: bool = typer.Option(False, "--editable", help="Activate a live package directory."),
    shadow: bool = typer.Option(False, "--shadow", help="Replace conflicting package commands."),
    reinstall: bool = typer.Option(
        False, "--reinstall", help="Replace the installed package with this name and version."
    ),
    project: bool = typer.Option(False, "--project", help="Use the current project's store."),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    import agnette.agm.commands.pkg.install as pkg_install_command

    pkg_install_command.run(
        PkgInstallArgs(
            source=_require_value(source, command_path=["pkg", "install"], name="SRC"),
            editable=editable,
            shadow=shadow,
            reinstall=reinstall,
            project=project,
        )
    )


@pkg_app.command(name="uninstall")
def pkg_uninstall(
    name: str | None = typer.Argument(None, metavar="NAME"),
    project: bool = typer.Option(False, "--project", help="Use the current project's store."),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    import agnette.agm.commands.pkg.uninstall as pkg_uninstall_command

    pkg_uninstall_command.run(
        PkgUninstallArgs(
            name=_require_value(name, command_path=["pkg", "uninstall"], name="NAME"),
            project=project,
        )
    )


@pkg_app.command(name="switch")
def pkg_switch(
    target: str | None = typer.Argument(None, metavar="NAME@VERSION"),
    project: bool = typer.Option(False, "--project", help="Use the current project's store."),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    import agnette.agm.commands.pkg.switch as pkg_switch_command

    pkg_switch_command.run(
        PkgSwitchArgs(
            target=_require_value(target, command_path=["pkg", "switch"], name="NAME@VERSION"),
            project=project,
        )
    )


@pkg_app.command(name="list")
def pkg_list(
    _help: bool = _help_option(),
) -> None:
    del _help
    import agnette.agm.commands.pkg.list as pkg_list_command

    pkg_list_command.run(PkgListArgs())


@pkg_app.command(name="info")
def pkg_info(
    name: str | None = typer.Argument(None, metavar="NAME"),
    _help: bool = _help_option(),
) -> None:
    del _help
    import agnette.agm.commands.pkg.info as pkg_info_command

    pkg_info_command.run(
        PkgInfoArgs(name=_require_value(name, command_path=["pkg", "info"], name="NAME"))
    )


@pkg_app.command(name="sync")
def pkg_sync(
    project: bool = typer.Option(False, "--project", help="Use the current project's store."),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    del _help
    del _dry_run
    import agnette.agm.commands.pkg.sync as pkg_sync_command

    pkg_sync_command.run(PkgSyncArgs(project=project))


@sync_app.callback(invoke_without_command=True)
def sync_callback(
    ctx: typer.Context,
    _help: bool = _help_option(),
) -> None:
    del _help
    _group_help(ctx, "sync")


@sync_app.command(name="fetch")
def sync_fetch(_help: bool = _help_option(), _dry_run: bool = _dry_run_option()) -> None:
    import agnette.agm.commands.sync.fetch as sync_fetch_command

    del _help
    del _dry_run
    sync_fetch_command.run(object())


@sync_app.command(name="pull")
def sync_pull(_help: bool = _help_option(), _dry_run: bool = _dry_run_option()) -> None:
    import agnette.agm.commands.sync.pull as sync_pull_command

    del _help
    del _dry_run
    sync_pull_command.run(object())


@app.command()
def init(
    arg1: str | None = typer.Argument(None, metavar="arg"),
    arg2: str | None = typer.Argument(None, metavar="arg"),
    embedded: bool = typer.Option(False, "--embedded", help="Force the embedded layout."),
    split: bool = typer.Option(False, "--split", help="Force the split layout."),
    clone: bool = typer.Option(
        False,
        "--clone",
        help="Initialize a new project directory derived from the repository URL.",
    ),
    branch: str | None = typer.Option(
        None, "-b", "--branch", help="Clone this branch when a repository URL is provided."
    ),
    no_config_git: bool = typer.Option(
        False,
        "--no-config-git",
        help="Do not create a git repository in the config/ directory.",
    ),
    no_notes_git: bool = typer.Option(
        False,
        "--no-notes-git",
        help="Do not create a git repository in the notes/ directory.",
    ),
    no_scripts_git: bool = typer.Option(
        False,
        "--no-scripts-git",
        help="Do not create a git repository in the scripts/ directory.",
    ),
    no_repo_git: bool = typer.Option(
        False,
        "--no-repo-git",
        help="Do not create a git repository in the repo/ directory.",
    ),
    no_git_init: bool = typer.Option(
        False,
        "--no-git-init",
        help="Do not create git repositories in repo/, config/, notes/, and scripts/.",
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.init as init_command

    del _help
    del _dry_run
    _reject_option_conflict(["init"], "--embedded", "--split", conflicting=embedded and split)
    positional: list[str] = [] if arg1 is None else [arg1] if arg2 is None else [arg1, arg2]
    init_command.run(
        InitArgs(
            positional=positional,
            branch=branch,
            embedded=embedded,
            split=split,
            clone=clone,
            no_repo_git=no_repo_git,
            no_config_git=no_config_git,
            no_notes_git=no_notes_git,
            no_scripts_git=no_scripts_git,
            no_git_init=no_git_init,
        )
    )


@app.command(context_settings=_RUN_CONTEXT_SETTINGS)
def run(
    ctx: typer.Context,
    run_command_args: list[str] | None = typer.Argument(
        None,
        metavar="CMD",
        autocompletion=completion.complete_run_command,
    ),
    no_sandbox: bool = typer.Option(
        False, "--no-sandbox", help="Run the command directly without srt sandboxing."
    ),
    no_patch: bool = typer.Option(False, "--no-patch", help="Skip filesystem allowWrite patching."),
    pty: bool | None = typer.Option(
        None,
        "--pty/--no-pty",
        help="Allocate a controlling terminal for interactive commands.",
    ),
    settings_file: Path | None = typer.Option(
        None,
        "-f",
        "--file",
        help="Use this settings file directly.",
        autocompletion=completion.complete_path_argument,
    ),
    memory: str | None = typer.Option(
        None,
        "--memory",
        help=(
            "Set MemoryMax inside delegated systemd-run; use 0 for a zero limit or "
            "unlimited for no memory cap."
        ),
    ),
    swap: str | None = typer.Option(
        None,
        "--swap",
        help=(
            "Set MemorySwapMax inside delegated systemd-run; default is 0 in sandbox mode, "
            "or use unlimited for no swap cap."
        ),
    ),
    no_memory_limit: bool = typer.Option(
        False,
        "--no-memory-limit",
        help="Do not set MemoryMax.",
    ),
    no_swap_limit: bool = typer.Option(
        False,
        "--no-swap-limit",
        help="Do not set MemorySwapMax.",
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.run as run_command

    del _help
    del _dry_run
    command = [] if run_command_args is None else list(run_command_args)
    if command and command[0].startswith("-") and command[0] != "--":
        params = cast(TyperCommand, ctx.command).params
        names = [name for param in params for name in (*param.opts, *param.secondary_opts)]
        options = [name for name in names if name.startswith("-")]
        hint = name_clause(command[0], options, "options")
        exit_with_usage_error(["run"], f"error: no such option '{command[0]}'; {hint}")
    typed_args = RunArgs(
        run_command=command,
        no_sandbox=no_sandbox,
        no_patch=no_patch,
        pty=pty,
        memory=memory,
        swap=swap,
        no_memory_limit=no_memory_limit,
        no_swap_limit=no_swap_limit,
        settings_file=str(settings_file) if settings_file is not None else None,
    )
    if not run_command.normalize_run_command(list(typed_args.run_command)):
        _print_command_help(["run"])
        raise typer.Exit()
    run_command.run(typed_args)


@tmux_app.callback(invoke_without_command=True)
def tmux_callback(
    ctx: typer.Context,
    _help: bool = _help_option(),
) -> None:
    del _help
    _group_help(ctx, "tmux")


@tmux_app.command(name="open")
def tmux_open(
    session_name: str | None = typer.Argument(
        None,
        metavar="SESSION",
        autocompletion=completion.complete_tmux_session,
    ),
    detach: bool = typer.Option(False, "-d", "--detach", help="Create the session detached."),
    pane_count: str | None = typer.Option(
        None,
        "-n",
        "--num-panes",
        help="Create the session with this many panes.",
        autocompletion=completion.complete_pane_count,
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.tmux.open as tmux_open_command

    del _help
    del _dry_run
    tmux_open_command.run(
        TmuxOpenArgs(detach=detach, pane_count=pane_count, session_name=session_name)
    )


@tmux_app.command(name="close")
def tmux_close(
    session_name: str | None = typer.Argument(
        None,
        metavar="SESSION",
        autocompletion=completion.complete_tmux_session,
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.tmux.close as tmux_close_command

    del _help
    del _dry_run
    tmux_close_command.run(
        TmuxCloseArgs(
            session_name=_require_value(
                session_name,
                command_path=["tmux", "close"],
                name="SESSION",
            )
        )
    )


@tmux_app.command(name="layout")
def tmux_layout(
    pane_count: str | None = typer.Argument(
        None,
        metavar="PANES",
        autocompletion=completion.complete_pane_count,
    ),
    window_id: str | None = typer.Option(
        None,
        "-w",
        "--window",
        help="Target a specific tmux window id.",
        autocompletion=completion.complete_tmux_window,
    ),
    _help: bool = _help_option(),
    _dry_run: bool = _dry_run_option(),
) -> None:
    import agnette.agm.commands.tmux.layout as tmux_layout_command

    del _help
    del _dry_run
    tmux_layout_command.run(
        TmuxLayoutArgs(
            pane_count=_require_value(pane_count, command_path=["tmux", "layout"], name="PANES"),
            window_id=window_id,
        )
    )


app.add_typer(config_app, name="config")
app.add_typer(workspace_app, name="workspace")
app.add_typer(workspace_app, name="wsp")
app.add_typer(worktree_app, name="wt")
app.add_typer(worktree_app, name="worktree")
app.add_typer(sync_app, name="sync")
app.add_typer(dep_app, name="dep")
app.add_typer(pkg_app, name="pkg")
app.add_typer(dev_app, name="dev")
app.add_typer(tmux_app, name="tmux")


class _ClickError(Protocol):
    """The parts of a Click exception AgM renders itself."""

    ctx: typer.Context | None

    def format_message(self) -> str: ...


def _exit_for_click_error(error: _ClickError, *, usage: bool) -> NoReturn:
    """Report a Click error in AgM's own shape and exit with a failure status.

    Click's sentence becomes an ``error:`` line; a usage error adds the usage lines of the
    command it was raised in and exits with that command's usage status, any other error
    with 1. Click's option parser raises without a context, so the
    command is then the one the command line names.
    """
    # Click calls a bounded integer an "int range".
    sentence = error.format_message().replace("not a valid int range", "not a valid integer")
    message = f"error: {error_clause(sentence)}"
    if not usage:
        print(message, file=sys.stderr)
        raise SystemExit(1)
    command_path = (
        command_path_named_by(sys.argv[1:])
        if error.ctx is None
        else _command_path_from_context(error.ctx)
    )
    exit_with_usage_error(command_path, message)


def _exit_for_cli_error(error: BaseException) -> None:
    """Report a usage or environment failure as an ``error:`` line and exit, else return.

    Covers what a command line or its surroundings can cause -- bad arguments, an
    unparsable TOML file, a failed filesystem or process operation -- so that only a
    defect in AgM itself still ends in a traceback. A usage error exits with the status of
    its command (see :func:`~agnette.agm.parser.exit_with_usage_error`), the rest with 1.
    """
    from agnette.agm.cli_dispatch import is_click_error
    from agnette.core.fs import os_error_text
    from agnette.core.path import display_path
    from agnette.core.toml import TomlFileError

    if is_click_error(error):
        _exit_for_click_error(cast(_ClickError, error), usage=is_click_error(error, "UsageError"))
    if is_click_error(error, "Abort"):
        # Click aborts when a prompt reads end of input.
        message = "unexpected end of input" if isinstance(error.__cause__, EOFError) else "aborted"
    elif isinstance(error, TomlFileError):
        message = f"cannot load {display_path(error.path)}: {error}"
    elif isinstance(error, OSError):
        message = os_error_text(error)
    else:
        return
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1) from None


def main() -> None:
    """Run the CLI, exiting with the command's status.

    Click runs non-standalone so its usage errors reach :func:`_exit_for_cli_error`
    rather than Click's own renderer; the status it returns is then the exit code.
    """
    from agnette.agm.cli_support.command_tree import for_command_line

    try:
        status = for_command_line(app, sys.argv[1:])(standalone_mode=False)
    except (Exception, KeyboardInterrupt) as exc:
        if isinstance(exc, KeyboardInterrupt) and completing():
            raise
        from agnette.agm.cli_support.agl_errors import exit_for_agl_exception

        exit_for_agl_exception(exc)
        _exit_for_cli_error(exc)
        raise
    raise SystemExit(status if isinstance(status, int) else 0)


if __name__ == "__main__":
    main()
