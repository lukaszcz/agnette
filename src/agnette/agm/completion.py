"""CLI completion helpers for Typer parameters."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
from collections.abc import Callable, Iterable, Sequence
from copy import copy
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, ParamSpec, Protocol, TypeVar, cast

import click
import typer
from click.shell_completion import CompletionItem
from typer.core import TyperCommand, TyperOption
from typer.main import get_command

import agnette.vcs.git as git_helpers
from agnette.agm.project.dependency_checkout import main_dep_repo
from agnette.config.context import current_config_context
from agnette.config.general import load_run_config
from agnette.core.parse import duration_candidates
from agnette.core.path import path_candidates

if TYPE_CHECKING:
    from agnette.agl.ir.static_keys import HostParamKey
    from agnette.agl.modules.roots import RootSet
    from agnette.agl.runtime.types import HostParamInfo, ProgramDeclInfo, ProgramParamInfo
    from agnette.agm.cli_dispatch import RegisteredCommandResolution
    from agnette.agm.cli_support.program_discovery import (
        ExecProgramDiscovery,
        ProgramDiscoveryArtifacts,
    )
    from agnette.agm.cli_support.program_options import ExecTail, OptionValueMap, ProgramCommand
    from agnette.config.context import ConfigContext
    from agnette.packages.activation import ActivationIndex

from agnette.agm.project.layout import (
    current_workspace_or_project_root,
    default_worktrees_dir,
    discover_current_project_dir,
    project_deps_dir,
    project_repo_dir,
    project_workspaces,
)

_P = ParamSpec("_P")
_CandidateT = TypeVar("_CandidateT")


# An instance owns the slot even when it fails or gives no matches.
_INSTANCE_COMPLETION_META_KEY = "instance_completion"

# Completes, for a prefix, the parameter of that key with the program's own code.
type _InstanceCompleter = Callable[[HostParamKey, str], list[str]]


@dataclass(frozen=True, slots=True)
class _ProgramSlots:
    """The command a selected program projects and the completer of its own instances."""

    command: ProgramCommand | None = None
    instances: _InstanceCompleter | None = None


class _ContextWithMetadata(Protocol):
    """The Click context fields AgM uses beyond Typer's narrow stub."""

    meta: dict[str, object]


def _advisory[T](compute: Callable[[], T], fallback: T) -> T:
    """Return ``compute()``, or *fallback* when it fails.

    Completion runs inside the user's shell while they are typing and executes
    config, git, and user AgL, so a project that cannot be read, a command that
    exits, or any other failure has to leave the prompt alone rather than print
    over it. Under the test-gated self-validation switch a failure other than
    ``SystemExit`` is re-raised, so a completion bug fails the suite.
    """
    try:
        # A command that exits reports why on stderr first.
        with contextlib.redirect_stderr(io.StringIO()):
            return compute()
    except (Exception, SystemExit) as error:
        from agnette.core.process import TerminationExit

        if isinstance(error, TerminationExit):
            raise
        from agnette.agl.self_validation import self_validation_enabled

        if not isinstance(error, SystemExit) and self_validation_enabled():
            raise
        return fallback


def _completes_quietly(
    complete: Callable[_P, list[_CandidateT]],
) -> Callable[_P, list[_CandidateT]]:
    """Return *complete* with every failure answered as no candidates (see :func:`_advisory`)."""

    @wraps(complete)
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> list[_CandidateT]:
        return _advisory(lambda: complete(*args, **kwargs), [])

    return guarded


_COMMON_PANE_COUNTS = ["1", "2", "3", "4", "6", "8", "12", "16"]

_HELP_TREE: dict[tuple[str, ...], list[str]] = {
    (): [
        "open",
        "close",
        "init",
        "workspace",
        "wsp",
        "sync",
        "config",
        "wt",
        "worktree",
        "dep",
        "pkg",
        "dev",
        "exec",
        "repl",
        "check",
        "test",
        "run",
        "tmux",
        "help",
    ],
    ("config",): ["cp", "copy", "env", "update"],
    ("workspace",): ["open", "close", "setup", "list", "shell-regen"],
    ("wsp",): ["open", "close", "setup", "list", "shell-regen"],
    ("sync",): ["fetch", "pull"],
    ("wt",): ["new", "rm", "remove"],
    ("worktree",): ["new", "rm", "remove"],
    ("dep",): ["list", "new", "switch", "rm", "remove"],
    ("pkg",): [
        "init",
        "check",
        "create",
        "install",
        "uninstall",
        "switch",
        "list",
        "info",
        "sync",
    ],
    ("tmux",): ["open", "close", "layout"],
    ("dev",): ["definition", "highlight"],
}


def _match(candidates: set[str] | list[str], incomplete: str) -> list[str]:
    return sorted(candidate for candidate in candidates if candidate.startswith(incomplete))


def complete_highlight_target(ctx: click.Context, incomplete: str) -> list[str]:
    """Complete registry names without constructing the AgL grammar."""
    del ctx
    from agnette.agl.highlight.targets import TARGETS

    return _match(list(TARGETS), incomplete)


def complete_warning(incomplete: str) -> list[str]:
    """Complete ``--warning`` with whole ``NAME=LEVEL`` pairs.

    Pairs, not bare names, so a single match is a finished value rather than one
    the shell would stall on after appending a space.
    """
    from agnette.agl.warnings import WARNING_CATALOG, WARNING_LEVELS

    return _match(
        [f"{name}={level}" for name in WARNING_CATALOG for level in WARNING_LEVELS], incomplete
    )


def _resolve_project_repo_dir() -> Path | None:
    project_dir = discover_current_project_dir()
    return None if project_dir is None else project_repo_dir(project_dir)


def _resolve_project_deps_dir() -> Path | None:
    project_dir = discover_current_project_dir()
    return None if project_dir is None else project_deps_dir(project_dir)


def _branch_candidates(repo_dir: Path) -> set[str]:
    candidates: set[str] = set()

    try:
        branch = git_helpers.current_branch(repo_dir)
    except SystemExit:
        pass
    else:
        # A detached checkout reports ``HEAD``, which names no branch.
        if branch != "HEAD":
            candidates.add(branch)

    try:
        for worktree in git_helpers.worktree_list(repo_dir):
            if worktree.branch is not None:
                candidates.add(worktree.branch)
    except SystemExit:
        pass

    # Full refnames: a short name can be disambiguated (``heads/x``, ``remotes/origin/x``).
    for namespace in ("refs/heads/", "refs/remotes/origin/"):
        returncode, stdout, _ = git_helpers.fetch_output(
            ["git", "-C", str(repo_dir), "for-each-ref", "--format=%(refname)", namespace]
        )
        if returncode != 0:
            continue
        candidates.update(
            refname.removeprefix(namespace)
            for refname in stdout.splitlines()
            if refname != "refs/remotes/origin/HEAD"
        )
    return candidates


def _worktree_branch_candidates(repo_dir: Path) -> set[str]:
    try:
        repo_branch = git_helpers.current_branch(repo_dir)
    except SystemExit:
        return set()

    project_dir = current_workspace_or_project_root(repo_dir)
    worktrees_dir = default_worktrees_dir(project_dir)
    branches: set[str] = set()
    try:
        for worktree in git_helpers.worktree_list(repo_dir):
            branch = worktree.branch
            if branch is None:
                try:
                    relative_path = worktree.path.relative_to(worktrees_dir)
                except ValueError:
                    continue
                branch = relative_path.as_posix()
            if branch and branch != repo_branch:
                branches.add(branch)
    except SystemExit:
        return set()
    return branches


def _resolve_dep_repo(dep_name: str) -> Path | None:
    deps_dir = _resolve_project_deps_dir()
    if deps_dir is None:
        return None
    dep_dir = deps_dir / dep_name
    if not dep_dir.is_dir():
        return None
    try:
        return main_dep_repo(dep_dir)
    except SystemExit:
        return None


@_completes_quietly
def complete_help_path(ctx: click.Context, incomplete: str) -> list[str]:
    params = cast(dict[str, object], ctx.params)
    help_command = tuple(_string_list(params.get("help_command")))
    static = _match(_HELP_TREE.get(help_command, []), incomplete)
    registered = complete_registered_commands(help_command, incomplete, ctx)
    return sorted(set(static) | set(registered))


_COMMAND_INDEX_META_KEY = "registered_command_index"


def _registered_index(ctx: click.Context) -> "tuple[ConfigContext, ActivationIndex]":
    """Return the active configuration context and its registered-command index.

    Loading the index reads every active package's manifest, and one TAB asks
    for it twice — once for the path segments, once for the selected
    program's own flags — so *ctx*'s metadata keeps the single load for the
    whole completion.
    """
    from agnette.agm.cli_dispatch import load_command_index

    meta = cast(_ContextWithMetadata, ctx).meta
    cached = meta.get(_COMMAND_INDEX_META_KEY)
    if cached is not None:
        return cast("tuple[ConfigContext, ActivationIndex]", cached)
    context = current_config_context()
    loaded = (
        context,
        load_command_index(home=context.home, proj_dir=context.proj_dir, cwd=context.cwd),
    )
    meta[_COMMAND_INDEX_META_KEY] = loaded
    return loaded


def registered_command_completion(
    command_path: Sequence[str], incomplete: str, ctx: click.Context
) -> tuple[list[str], bool]:
    """Return next path segments and whether the path resolves to a registered command."""

    def complete() -> tuple[list[str], bool]:
        from agnette.agm.cli_dispatch import resolve_registered_command

        index = _registered_index(ctx)[1]
        prefix = tuple(command_path)
        candidates = {
            words[len(prefix)]
            for path_name in index.commands
            if (words := tuple(path_name.split()))[: len(prefix)] == prefix
            and len(words) > len(prefix)
        }
        return _match(candidates, incomplete), resolve_registered_command(
            command_path, index.commands
        ) is not None

    unresolved: tuple[list[str], bool] = ([], False)
    return _advisory(complete, unresolved)


_REGISTERED_PROGRAM_META_KEY = "registered_completion_program"


def _instance_completer(
    artifacts: ProgramDiscoveryArtifacts | None,
    program: ProgramDeclInfo | None,
    context: ConfigContext,
) -> _InstanceCompleter | None:
    """Return the completer of *program*, discovered as *artifacts*, run in *context*."""
    if artifacts is None or program is None:
        return None
    compiled = artifacts.discovery.compiled
    assert compiled is not None

    def complete(key: HostParamKey, prefix: str) -> list[str]:
        # Only a slot completed by the program's code pays for lowering and running it.
        from agnette.agl.completion import complete_value
        from agnette.sandbox.prepare import lazy_sandbox_context

        return complete_value(
            artifacts.prepared,
            compiled,
            program,
            key,
            prefix,
            warning_policy=artifacts.warning_policy,
            get_sandbox_context=lazy_sandbox_context(context),
        )

    return complete


def _registered_program(
    command_path: Sequence[str], ctx: click.Context
) -> tuple[RegisteredCommandResolution, _ProgramSlots] | None:
    """Resolve *command_path* to its registration and, for a program, its command.

    ``None`` when no registered command path starts *command_path*. Resolved
    once per completion: *ctx*'s metadata keeps the answer for its path.
    """
    from agnette.agm.cli_dispatch import resolve_registered_command
    from agnette.agm.cli_support.program_discovery import registered_program_command

    meta = cast(_ContextWithMetadata, ctx).meta
    key = tuple(command_path)
    cached = cast(
        "tuple[tuple[str, ...], tuple[RegisteredCommandResolution, _ProgramSlots] | None] | None",
        meta.get(_REGISTERED_PROGRAM_META_KEY),
    )
    if cached is not None and cached[0] == key:
        return cached[1]
    context, index = _registered_index(ctx)
    resolution = resolve_registered_command(command_path, index.commands)
    result: tuple[RegisteredCommandResolution, _ProgramSlots] | None = None
    if resolution is not None:
        slots = _ProgramSlots()
        if resolution.registration.program is not None:
            program, command, artifacts = registered_program_command(
                resolution.registration.program,
                resolution.registration.package,
                context=context,
            )
            slots = _ProgramSlots(command, _instance_completer(artifacts, program, context))
        result = (resolution, slots)
    meta[_REGISTERED_PROGRAM_META_KEY] = (key, result)
    return result


@_completes_quietly
def registered_command_value_options(
    command_path: Sequence[str], ctx: click.Context
) -> list[TyperOption]:
    """Return completion-only options for the registered program *command_path* runs.

    See :func:`program_value_completion_options`.
    """
    resolved = _registered_program(command_path, ctx)
    return (
        []
        if resolved is None
        else program_value_completion_options(resolved[1].command, resolved[1].instances)
    )


@_completes_quietly
def registered_command_positional_completion(
    command_path: Sequence[str], incomplete: str, ctx: click.Context
) -> list[CompletionItem[str]]:
    """Complete the positional slot of the registered program *command_path* runs.

    The tokens after the command path fill slots except where ``agm exec``'s
    run-time options or their values occupy them.
    """
    from agnette.agm.cli_dispatch import registered_run_options
    from agnette.agm.cli_support.program_options import option_value_map

    resolved = _registered_program(command_path, ctx)
    if resolved is None:
        return []
    resolution, slots = resolved
    if slots.command is None:
        return []
    host_options = option_value_map(registered_run_options(ctx))
    return [
        CompletionItem(candidate)
        for candidate in _positional_candidates(
            ctx, slots.command, resolution.trailing_args, incomplete, slots.instances, host_options
        )
    ]


@_completes_quietly
def registered_command_param_completion(
    command_path: Sequence[str], incomplete: str, ctx: click.Context
) -> list[CompletionItem[str]]:
    """Complete parameters for an already resolved registered command.

    *ctx* is a context under the ``agm`` group. Combines ``agm exec``'s
    run-time options with the
    referenced program's own value-parameter option flags (and their ``--no-``
    forms), the same mechanism ``registered_command_help`` renders.
    """
    from agnette.agm.cli_dispatch import registered_run_options

    resolved = _registered_program(command_path, ctx)
    if resolved is None:
        return []
    resolution, slots = resolved
    program_command = slots.command
    if resolution.registration.program is None:
        return [CompletionItem("--help")] if "--help".startswith(incomplete) else []
    flags = (
        *(
            flag
            for option in registered_run_options(ctx)
            for flag in (*option.opts, *option.secondary_opts)
        ),
        *(() if program_command is None else program_command.option_spellings()),
    )
    return [CompletionItem(flag) for flag in flags if flag.startswith(incomplete)]


def complete_registered_commands(
    command_path: Sequence[str], incomplete: str, ctx: click.Context
) -> list[str]:
    """Complete the next active registered-command path segment."""
    return registered_command_completion(command_path, incomplete, ctx)[0]


@_completes_quietly
def complete_open_target(incomplete: str) -> list[str]:
    repo_dir = _resolve_project_repo_dir()
    if repo_dir is None:
        return []
    candidates = _branch_candidates(repo_dir)
    candidates.add("repo")
    return _match(candidates, incomplete)


@_completes_quietly
def complete_close_branch(incomplete: str) -> list[str]:
    project_dir = discover_current_project_dir()
    if project_dir is None:
        return []
    names = {ws.name for ws in project_workspaces(project_dir) if not ws.main}
    return _match(names, incomplete)


@_completes_quietly
def complete_worktree_branch(incomplete: str) -> list[str]:
    repo_dir = _resolve_project_repo_dir()
    if repo_dir is None:
        return []
    return _match(_branch_candidates(repo_dir), incomplete)


@_completes_quietly
def complete_dep_name(incomplete: str) -> list[str]:
    deps_dir = _resolve_project_deps_dir()
    if deps_dir is None or not deps_dir.is_dir():
        return []
    names = {path.name for path in deps_dir.iterdir() if path.is_dir()}
    return _match(names, incomplete)


@_completes_quietly
def complete_dep_branch(ctx: click.Context, incomplete: str) -> list[str]:
    params = cast(dict[str, object], ctx.params)
    raw_dep = params.get("dep")
    dep_name = raw_dep if isinstance(raw_dep, str) else ""
    if not dep_name:
        return []
    repo_dir = _resolve_dep_repo(dep_name)
    if repo_dir is None:
        return []
    return _match(_branch_candidates(repo_dir), incomplete)


@_completes_quietly
def complete_dep_target(incomplete: str) -> list[str]:
    deps_dir = _resolve_project_deps_dir()
    if deps_dir is None or not deps_dir.is_dir():
        return []

    candidates: set[str] = set()
    for dep_dir in (path for path in deps_dir.iterdir() if path.is_dir()):
        dep_name = dep_dir.name
        candidates.add(dep_name)
        repo_dir = _resolve_dep_repo(dep_name)
        if repo_dir is None:
            continue
        candidates.add(f"{dep_name}/repo")
        for branch in _worktree_branch_candidates(repo_dir):
            candidates.add(f"{dep_name}/{branch}")
    return _match(candidates, incomplete)


@_completes_quietly
def complete_run_command(ctx: click.Context, incomplete: str) -> list[str]:
    params = cast(dict[str, object], ctx.params)
    raw_cmd = params.get("run_command_args")
    cmd_args = raw_cmd if isinstance(raw_cmd, (list, tuple)) else ()
    if cmd_args:
        return path_candidates(incomplete)

    candidates: set[str] = set()
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        path = Path(directory)
        if not path.is_dir():
            continue
        for candidate in path.iterdir():
            if (
                candidate.is_file()
                and os.access(candidate, os.X_OK)
                and candidate.name.startswith(incomplete)
            ):
                candidates.add(candidate.name)

    try:
        context = current_config_context()
        run_config = load_run_config(
            home=context.home,
            proj_dir=context.proj_dir,
            cwd=context.cwd,
        )
    except (OSError, SystemExit, ValueError):
        # An unreadable or malformed config file contributes no aliases.
        run_config = None
    if run_config is not None:
        candidates.update(
            command_name
            for command_name in run_config.alias.overrides
            if command_name.startswith(incomplete)
        )
    return sorted(candidates)


def _tmux_candidates(list_command: str, name_format: str, incomplete: str) -> list[str]:
    """Return the names one ``tmux list-*`` query reports, or none when it fails."""
    result = subprocess.run(
        ["tmux", list_command, "-F", name_format],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    return _match(set(result.stdout.splitlines()), incomplete)


@_completes_quietly
def complete_tmux_session(incomplete: str) -> list[str]:
    return _tmux_candidates("list-sessions", "#{session_name}", incomplete)


@_completes_quietly
def complete_tmux_window(incomplete: str) -> list[str]:
    return _tmux_candidates("list-windows", "#{window_id}", incomplete)


@_completes_quietly
def complete_pane_count(incomplete: str) -> list[str]:
    return _match(_COMMON_PANE_COUNTS, incomplete)


@_completes_quietly
def complete_path_argument(ctx: click.Context, args: list[str], incomplete: str) -> list[str]:
    del ctx, args
    return path_candidates(incomplete)


@_completes_quietly
def complete_dir_argument(ctx: click.Context, args: list[str], incomplete: str) -> list[str]:
    """Complete directory paths (directories only, for options like ``-I/--module-path``)."""
    del ctx, args
    return [c for c in path_candidates(incomplete) if c.endswith("/")]


@_completes_quietly
def complete_package_source(ctx: click.Context, args: list[str], incomplete: str) -> list[str]:
    """Complete package directories and portable package archives."""
    del ctx, args
    return [
        candidate
        for candidate in path_candidates(incomplete)
        if candidate.endswith("/") or candidate.endswith(".agmpkg")
    ]


@_completes_quietly
def complete_agl_file(ctx: click.Context, args: list[str], incomplete: str) -> list[str]:
    """Complete ``.agl`` file paths for the ``agm exec FILE`` argument."""
    del ctx, args
    candidates = path_candidates(incomplete)
    return [c for c in candidates if c.endswith(".agl") or c.endswith("/")]


def _program_argument_completion_items(
    program: "ProgramDeclInfo", incomplete: str, params: "Sequence[HostParamInfo]" = ()
) -> list[CompletionItem[str]]:
    """Return ``CompletionItem`` objects for *program*'s own value-parameter flags.

    *program* is the declaration the caller's shared discovery already
    selected, exactly as ``agm exec --help`` selects it
    (:meth:`~agnette.agm.cli_support.program_discovery.ExecProgramDiscovery.selection`),
    so completion never disagrees with help about which program's flags apply.
    Degrades silently to ``[]``.
    """
    from agnette.agm.cli_support.program_options import EXEC_RESERVED_FLAGS, program_command_for

    program_command = program_command_for(program, EXEC_RESERVED_FLAGS, params)
    if program_command is None:
        return []
    return [
        CompletionItem(flag)
        for flag in program_command.option_spellings()
        if flag.startswith(incomplete)
    ]


def _engine_setting_completion_items(incomplete: str) -> list[CompletionItem[str]]:
    """Return the engine-only surface's option spellings matching *incomplete*."""
    from agnette.agm.cli_support.program_options import engine_command

    return [
        CompletionItem(flag)
        for flag in engine_command().option_spellings()
        if flag.startswith(incomplete)
    ]


def _merged_completion_items(
    *groups: Iterable[CompletionItem[str]],
) -> list[CompletionItem[str]]:
    """Join *groups*, offering a value once: at its first place, as its last item."""

    return list({item.value: item for group in groups for item in group}.values())


def _program_value_completer(
    param: ProgramParamInfo | HostParamInfo, instances: _InstanceCompleter | None
) -> Callable[[click.Context, list[str], str], list[str]]:
    """Return the value completer for one program parameter's flag."""

    @_completes_quietly
    def complete(ctx: click.Context, args: list[str], incomplete: str) -> list[str]:
        del args
        roots = None
        if param.name == "sandbox" and isinstance(ctx.command, ExecCommand):
            discovery, tail = _exec_selection_inputs(ctx)
            artifacts = discovery.cached_artifacts(tail.file)
            roots = None if artifacts is None else artifacts.roots
        return _value_candidates(ctx, param, incomplete, instances, roots)

    return complete


def _value_candidates(
    ctx: click.Context,
    param: ProgramParamInfo | HostParamInfo,
    incomplete: str,
    instances: _InstanceCompleter | None,
    roots: RootSet | None = None,
) -> list[str]:
    """Complete *incomplete* as a value of *param*.

    By its custom ``Complete`` through *instances*, else, for an engine setting, paths or
    durations, else the candidates of its type.
    """
    from agnette.agl.runtime.types import HostParamInfo, HostParamKind
    from agnette.agl.semantics.types import is_duration_type, is_path_type
    from agnette.util.text import matching_candidates

    if param.completion_key is not None and instances is not None:
        cast(_ContextWithMetadata, ctx).meta[_INSTANCE_COMPLETION_META_KEY] = True
        found = instances(param.completion_key, incomplete)
        unique = {candidate: candidate for candidate in found}
        return list(matching_candidates(tuple(unique), incomplete))
    # Engine settings have no program to run their types' instances in.
    if isinstance(param, HostParamInfo) and param.kind is HostParamKind.ENGINE:
        if is_path_type(param.type):
            return path_candidates(incomplete)
        if is_duration_type(param.type):
            return duration_candidates(incomplete)
        if param.name == "sandbox":
            # Derive spellings from the selected stdlib, not the cached engine catalog.
            from agnette.agm.cli_support.program_discovery import (
                discover_program_artifacts_for_target,
            )

            artifacts = discover_program_artifacts_for_target(
                file=None,
                code=(
                    "import std/agent\n"
                    "program def main(value: std/agent::AgentSandbox) -> unit = ()\n"
                ),
                module_paths=None,
                no_stdlib=False,
                roots=roots,
            )
            programs = () if artifacts is None else artifacts.discovery.programs
            candidates = programs[0].parameters[0].candidates if programs else ()
            return list(matching_candidates(candidates, incomplete))
    return list(matching_candidates(param.candidates, incomplete))


def _value_option(
    spellings: Sequence[str], complete: Callable[[click.Context, list[str], str], list[str]]
) -> TyperOption:
    """Return a hidden option spelled *spellings* whose value *complete* completes.

    Typer builds it from a declaration, as what its constructor needs varies between releases.
    """
    app = typer.Typer(add_completion=False)

    @app.command()
    def declaring(
        _value: str | None = typer.Option(None, *spellings, hidden=True, autocompletion=complete),
    ) -> None:
        """Declare the option; never run."""

    (option,) = get_command(app).params
    assert isinstance(option, TyperOption)
    return option


def program_value_completion_options(
    program_command: ProgramCommand | None, instances: _InstanceCompleter | None = None
) -> list[TyperOption]:
    """Return hidden, completion-only options mirroring a program's value-taking flags.

    Click decides which parameter an incomplete value belongs to — after
    ``--flag``, ``-x``, or as ``--flag=`` — from the completing command's own
    parameters, so each program flag that takes a value is mirrored by one.
    *instances* is the selected program's completer; see :func:`_value_candidates`.
    """
    if program_command is None:
        return []
    return [
        _value_option(spellings, _program_value_completer(param, instances))
        for param, spellings in program_command.value_options()
    ]


def _positional_candidates(
    ctx: click.Context,
    program_command: ProgramCommand,
    tokens: Sequence[str],
    incomplete: str,
    instances: _InstanceCompleter | None,
    host_options: OptionValueMap = frozenset(),
) -> list[str]:
    """Complete the positional slot *incomplete* fills after the program's *tokens*.

    As :func:`_value_candidates` completes it through *instances*; nothing past the last
    slot, or when *incomplete* is an option's value.
    """
    slot = program_command.next_positional(tokens, incomplete, host_options=host_options)
    return _value_candidates(ctx, slot, incomplete, instances) if slot is not None else []


_EXEC_PROGRAM_META_KEY = "exec_completion_program"
_EXEC_SELECTION_META_KEY = "exec_completion_selection"


def _exec_discovery(params: dict[str, object]) -> ExecProgramDiscovery:
    """Return a discovery for ``agm exec``'s parsed options, governed by their warning policy."""
    from agnette.agm.cli_support.program_discovery import ExecProgramDiscovery
    from agnette.agm.cli_support.warning_levels import advisory_warning_policy

    raw_code = params.get("code")
    raw_program = params.get("program")
    return ExecProgramDiscovery(
        code=raw_code if isinstance(raw_code, str) else None,
        requested_program=raw_program if isinstance(raw_program, str) else None,
        module_paths=_string_list(params.get("module_paths")),
        no_stdlib=bool(params.get("no_stdlib")),
        warning_policy=advisory_warning_policy(_string_list(params.get("warning"))),
    )


def _exec_selection_inputs(ctx: click.Context) -> tuple[ExecProgramDiscovery, ExecTail]:
    """Return one discovery for ``agm exec``'s parsed options and the tail split it settles."""
    from agnette.agm.cli_support.program_options import split_exec_tail

    meta = cast(_ContextWithMetadata, ctx).meta
    cached = cast(
        "tuple[ExecProgramDiscovery, ExecTail] | None", meta.get(_EXEC_SELECTION_META_KEY)
    )
    if cached is not None:
        return cached
    params = cast(dict[str, object], ctx.params)
    raw_code = params.get("code")
    # One discovery for this completion: the FILE derivation below may
    # probe several candidate tokens with it, and the selection it settles
    # on is then read back without a second static pipeline pass.
    discovery = _exec_discovery(params)
    # The FILE selector comes from the same derivation execution uses, so
    # completion offers a program's own parameters for exactly the
    # invocations that would run it.
    tail = split_exec_tail(
        _string_list(params.get("tail")),
        program_command_for_file=(
            None if isinstance(raw_code, str) else discovery.command_for_file
        ),
    )
    meta[_EXEC_SELECTION_META_KEY] = (discovery, tail)
    return discovery, tail


def _exec_program_command(ctx: click.Context) -> tuple[ExecTail, _ProgramSlots]:
    """Return ``agm exec``'s split tail and its selected program's slots, once per completion."""
    meta = cast(_ContextWithMetadata, ctx).meta
    cached = cast("tuple[ExecTail, _ProgramSlots] | None", meta.get(_EXEC_PROGRAM_META_KEY))
    if cached is None:
        discovery, tail = _exec_selection_inputs(ctx)
        command = discovery.command_for_file(tail.file)
        instances = _instance_completer(
            discovery.cached_artifacts(tail.file),
            discovery.selection(tail.file).selected,
            current_config_context(),
        )
        cached = (tail, _ProgramSlots(command, instances))
        meta[_EXEC_PROGRAM_META_KEY] = cached
    return cached


@_completes_quietly
def _exec_value_options(ctx: click.Context) -> list[TyperOption]:
    """Return completion-only options for ``agm exec``'s selected program.

    With no usable program, those of the engine-only surface.
    """
    from agnette.agm.cli_support.program_options import engine_command

    slots = _exec_program_command(ctx)[1]
    return program_value_completion_options(slots.command or engine_command(), slots.instances)


@_completes_quietly
def complete_exec_tail(ctx: click.Context, args: list[str], incomplete: str) -> list[str]:
    """Complete ``agm exec``'s tail: the FILE, then the selected program's positional slots."""
    del args
    tail, slots = _exec_program_command(ctx)
    if tail.file is None and not isinstance(cast(dict[str, object], ctx.params).get("code"), str):
        return complete_agl_file(ctx, [], incomplete)
    if slots.command is None:
        return []
    return _positional_candidates(ctx, slots.command, tail.tokens, incomplete, slots.instances)


def _string_list(value: object) -> list[str]:
    """Return *value* as a list of strings, or empty when it is not one.

    Completion reads parameters out of a resiliently parsed context, where a
    value may be missing or of any shape, so every list-valued parameter is
    narrowed the same way.
    """
    if isinstance(value, (list, tuple)):
        values = cast(list[object] | tuple[object, ...], value)
        if all(isinstance(item, str) for item in values):
            return [cast(str, item) for item in values]
    return []


class ExecCommand(TyperCommand):
    """Typer Command subclass for ``agm exec`` that augments shell completion.

    When the incomplete token starts with ``--``, the standard completion (built-in
    exec options) gains the ``--<param>`` / ``--no-<param>`` items, engine settings
    included, discovered from the FILE or ``-c``/``--code`` source already parsed
    into ``ctx.params``; with no program selected it gains the engine-only surface's.
    Its completion-only parameters complete the selected program's option values
    (see :func:`program_value_completion_options`).
    Degrades to base completion on any error (unreadable file, parse failure, etc.).
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Parse *args*, preserving program values and the host marker in the tail.

        Click removes the marker as it parses, so it is doubled first: see
        ``program_options.retain_end_of_options``, whose counterpart
        ``split_exec_tail`` consumes the survivor only when it is what names
        the FILE, and otherwise forwards it to the program.
        """
        from agnette.agm.cli_support.program_options import (
            option_value_map,
            protect_host_option_values,
            protect_potential_program_values,
            retain_end_of_options,
            split_exec_tail,
        )

        preview = copy(self)
        preview.params = list(self.params)
        preview_ctx = click.Context(
            cast(click.Command, preview),
            info_name=ctx.info_name,
            parent=ctx.parent,
            allow_extra_args=True,
            ignore_unknown_options=True,
            help_option_names=[],
            resilient_parsing=True,
        )
        host_options = option_value_map(
            tuple(param for param in self.params if isinstance(param, TyperOption))
        )
        preview_args = protect_potential_program_values(args, host_options)
        TyperCommand.parse_args(
            preview,
            preview_ctx,
            retain_end_of_options(preview_args, host_options),
        )
        preview_params = cast(dict[str, object], preview_ctx.params)
        raw_code = preview_params.get("code")
        discovery = _exec_discovery(preview_params)
        selected = split_exec_tail(
            _string_list(preview_params.get("tail")),
            program_command_for_file=(
                None if isinstance(raw_code, str) else discovery.command_for_file
            ),
        )
        program_command = (
            discovery.command_for_file(selected.file) if preview_args != args else None
        )
        protected, replacements = protect_host_option_values(args, program_command, host_options)
        remaining = super().parse_args(ctx, retain_end_of_options(protected, host_options))
        ctx.args[:] = [replacements.get(token, token) for token in ctx.args]
        parsed_params = cast(dict[str, object], ctx.params)
        tail = _string_list(parsed_params.get("tail"))
        if tail:
            parsed_params["tail"] = tuple(replacements.get(token, token) for token in tail)
        cast(_ContextWithMetadata, ctx).meta["exec_program_discovery"] = discovery
        return [replacements.get(token, token) for token in remaining]

    def get_params(self, ctx: click.Context) -> list[click.Parameter]:
        """Return this command's parameters, plus completion-only program value options.

        Added only while completing an already parsed invocation; see
        :func:`program_value_completion_options`.
        """
        params = super().get_params(ctx)
        if not ctx.resilient_parsing or "exec_program_discovery" not in (
            cast(_ContextWithMetadata, ctx).meta
        ):
            return params
        return [*params, *_exec_value_options(ctx)]

    def shell_complete(self, ctx: click.Context, incomplete: str) -> list[CompletionItem[str]]:
        base = super().shell_complete(ctx, incomplete)
        if not incomplete.startswith("-"):
            return base
        discovery, tail = _exec_selection_inputs(ctx)
        engine_only = _merged_completion_items(base, _engine_setting_completion_items(incomplete))

        def complete() -> list[CompletionItem[str]]:
            selection = discovery.selection(tail.file)
            if selection.selected is None:
                return engine_only
            extra = _program_argument_completion_items(
                selection.selected,
                incomplete,
                discovery.params_for(tail.file, selection.selected),
            )
            return _merged_completion_items(base, extra)

        # A failure past the shared discovery (option-map projection, item
        # building) degrades to the engine-only surface.
        return _advisory(complete, engine_only)


class ReplCommand(TyperCommand):
    """Typer Command subclass for ``agm repl`` that completes its engine-setting flags.

    ``agm repl`` has no program: the tokens it does not declare itself are
    read over the engine-only surface (``program_options.engine_command``), whose
    option spellings complete here and whose value-taking options complete their
    values like any program's.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Preserve engine values while parsing the REPL's own options."""
        from agnette.agm.cli_support.program_options import (
            engine_command,
            option_value_map,
            protect_host_option_values,
        )

        host_options = option_value_map(
            tuple(param for param in self.params if isinstance(param, TyperOption))
        )
        protected, replacements = protect_host_option_values(args, engine_command(), host_options)
        remaining = super().parse_args(ctx, protected)
        ctx.args[:] = [replacements.get(token, token) for token in ctx.args]
        parsed_params = cast(dict[str, object], ctx.params)
        parsed_params["tokens"] = tuple(
            replacements.get(token, token) for token in _string_list(parsed_params.get("tokens"))
        )
        return [replacements.get(token, token) for token in remaining]

    def get_params(self, ctx: click.Context) -> list[click.Parameter]:
        """Return this command's parameters, plus completion-only engine value options."""
        from agnette.agm.cli_support.program_options import engine_command

        params = super().get_params(ctx)
        if not ctx.resilient_parsing:
            return params
        return [*params, *program_value_completion_options(engine_command())]

    def shell_complete(self, ctx: click.Context, incomplete: str) -> list[CompletionItem[str]]:
        base = super().shell_complete(ctx, incomplete)
        if not incomplete.startswith("-"):
            return base
        return _merged_completion_items(base, _engine_setting_completion_items(incomplete))
