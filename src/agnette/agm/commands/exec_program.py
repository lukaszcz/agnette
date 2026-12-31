"""Implementation of the ``agm exec FILE`` command.

Behaviour: read the ``.agl`` source — either from the inline ``-c/--code``
argument or from the source file (exit 1 if unreadable), load the
``[exec]`` configuration, construct a ``PipelineDriver`` with the resolved
settings and call ``runtime.run``. Print diagnostics to stderr, invoke a
selected ``program def`` after linked
initializers when the entry declares one, and exit per the exit-code contract.

Warnings (``result.warnings``) and error diagnostics (``result.diagnostics``)
are two separate channels: warnings are printed to stderr like errors but never
affect the exit code; only error-severity diagnostics yield exit 1 (a warning the
warning policy denies is one).  The
diagnostic severity is included in compiler-style output, e.g.
``path.agl:1:5: warning: message`` or ``1:5: error: message`` for inline
``-c/--code`` source.

Exit-code contract:
    0  success
    1  pre-execution failure (unreadable file, static errors, argument validation)
    2  program executed but ended with an uncaught AgL exception

Flag notes:
    - ``--echo`` echoes live agent progress and final output to stderr;
      ``--no-echo`` disables it. ``[exec] echo = true`` enables it by default.
    - The engine settings (``strict-json``, ``agent``, ``sandbox``,
      ``timeout``, ``trace``, ``trace-file``, ``debug``, ``parse-error-retries``) are
      host parameters of the selected program's surface, at its lowest claim level:
      the bare flag (``--strict-json``, ``--no-trace``, ``--trace-file PATH``, ...) and
      ``--std.config.NAME`` set one, unless a same-named program or module parameter
      shadows the bare spelling. A CLI value takes precedence over the qualified
      program table/``[exec]``; ``--trace``, ``--trace-file`` and ``--no-trace`` are
      mutually exclusive. Trace logging is OFF by default; ``[exec] trace = true``
      in config also enables it.
    - A sole entry-module ``program def`` runs after initializers; when several
      are declared, ``-p``/``--program`` selects one by declaration path. A file
      must declare at least one program; inline ``-c`` statements are wrapped in
      a synthetic ``program def main`` before scope resolution.
    - Every loaded entry and library module receives a ``std/prelude`` glob import
      by default (except ``std/prelude`` itself). An explicit import whose expansion
      includes ``std/prelude`` supplies the prelude contribution instead, so plain
      ``import std/prelude`` leaves prelude names qualified-only. ``--no-stdlib``
      disables the automatic import throughout the loaded program. Ordinary imports are
      qualified by default; tails and ``use`` declarations make names bare.
    - A program reads and writes the engine settings (``strict-json``,
      ``agent``, ``sandbox``, ``timeout``, ``trace``, ``trace-file``,
      ``debug``, ``parse-error-retries``) through the ``std/config`` module; a
      ``std/config::KEY := VALUE`` write takes effect from its program point onward
      and overrides the CLI value, which overrides the config-file layer.
      ``--max-call-depth`` remains a host/runtime recursion guard.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, assert_never

from agnette.agent.session.service import create_agl_session_host
from agnette.agent.spec_defaults import AgentConfig
from agnette.agl import ArgumentPreflightFailure, PipelineDriver
from agnette.agl.diagnostics import diagnostic_from_span, format_diagnostic
from agnette.agl.ir.static_keys import HostParamKey
from agnette.agl.modules.roots import RootSet
from agnette.agl.runtime.agents import value_driven_agent_factory
from agnette.agl.runtime.host_settings import HostSettingsPolicy
from agnette.agl.runtime.types import ProgramDeclInfo
from agnette.agl.syntax.nodes import FuncDef, scope_names, static_items
from agnette.agl.warning_policy import WarningPolicy
from agnette.agm.cli_support.agl_errors import (
    exit_for_agl_exception,
    exit_for_config_key_error,
    fail_with_diagnostics,
)
from agnette.agm.cli_support.args import ExecArgs
from agnette.agm.cli_support.engine_seeds import (
    engine_seed_values,
    host_agent_sandbox_resolver,
    host_agent_spec_resolver,
    reject_register_conflicts,
    resolve_strict_json,
    resolve_timeout,
    trace_decision,
)
from agnette.agm.cli_support.exec_roots import effective_exec_roots_or_none
from agnette.agm.cli_support.exec_target import (
    NO_PROGRAM_SOURCE,
    ExecTargetError,
    PackageProgramReference,
    resolve_installed_reference,
)
from agnette.agm.cli_support.program_discovery import (
    ProgramDiscoveryArtifacts,
    discover_program_artifacts_for_target,
    program_candidates,
    select_declared_program,
    select_entry_program,
    unmatched_program_message,
)
from agnette.agm.cli_support.program_options import (
    EXEC_RESERVED_FLAGS,
    REGISTERED_RESERVED_FLAGS,
    CommandUsageError,
    DuplicateOptionFlagError,
    ProgramCommand,
    ProgramHelpRequested,
    ProgramOptionError,
    ReservedFlagError,
    build_program_command,
)
from agnette.config.claims import QualifiedConfigLookupError
from agnette.config.context import ConfigContext, current_config_context
from agnette.config.general import (
    ConfigKeyError,
    exec_options_from_merged,
    load_general_config,
)
from agnette.core.cleanup import preserve_primary_error
from agnette.core.fs import read_text_arg
from agnette.core.log import LiveTracePathResolver, prepare_trace_log_from_decision
from agnette.core.origin import HostValue
from agnette.core.path import display_path
from agnette.core.process import terminating_signals_exit
from agnette.host_params.config import (
    DeclaredProgram,
    ManifestDefaults,
    ParamValueTiers,
    report_colliding_declarations,
    resolve_param_values,
)
from agnette.host_params.inherit import InheritScope
from agnette.host_params.surface import build_param_surface
from agnette.packages.activation import by_command_priority
from agnette.packages.command_registry import CommandRegistry, command_registry
from agnette.packages.manifest import (
    command_paths_for_program,
    expanded_commands,
    program_reference,
)
from agnette.packages.model import PackageInfo, owning_package
from agnette.sandbox.prepare import lazy_sandbox_context
from agnette.util.text import name_clause

if TYPE_CHECKING:
    from collections.abc import Sequence

    from agnette.agl.pipeline import ProgramDiscovery
    from agnette.agl.runtime.types import HostParamInfo
    from agnette.config.general import GeneralConfig


def _declared_programs(
    discovery: "ProgramDiscovery", selected: ProgramDeclInfo, reserved_flags: frozenset[str]
) -> tuple[DeclaredProgram, ...]:
    """Return the other programs *selected*'s closure declares, each as its own run sees it."""
    return tuple(
        DeclaredProgram(
            other,
            build_param_surface(reserved_flags, other, discovery.params_for(other)),
            discovery.declared_params_for(other),
        )
        for other in discovery.declared_programs_for(selected)
    )


def _bind_host_inputs(
    *,
    tokens: "Sequence[str]",
    program: ProgramDeclInfo,
    params: "Sequence[HostParamInfo]",
    declared_params: "Sequence[HostParamInfo]",
    declared_programs: "Sequence[DeclaredProgram]",
    reserved_flags: frozenset[str],
    config: "GeneralConfig",
    entry_segments: tuple[str, ...],
    command_paths: tuple[tuple[str, ...], ...],
    package_command_paths: frozenset[tuple[str, ...]],
    manifest: ManifestDefaults | None = None,
    inherit_scope: InheritScope | None = None,
    source_name: str | None,
) -> tuple[ProgramCommand, tuple[HostValue, ...], ParamValueTiers]:
    """Bind one selected program's CLI, environment, and config host inputs.

    *params* are the host parameters the program reaches, engine settings
    included; *declared_params* and *declared_programs* additionally hold the
    module and function parameters and the other programs its closure merely
    declares, which only exempt their config keys from the undeclared-key warnings
    (a program's: the keys of its own table). *source_name* names an unlabeled
    entry source in a located diagnostic.

    This is the only execution-host path that combines the signature and
    host-parameter surfaces.  Registered commands reach it through
    :func:`run`, retaining their smaller reserved-flag inventory while sharing
    parsing, config precedence, warning reports, and preflight input shape.

    Returns the program's command, its positional values, and the
    :class:`ParamValueTiers` carrying every named value (program arguments included). They are
    handed to ``PipelineDriver.preflight_arguments`` unmerged: it, not this
    function, ranks the ``lower`` tier —
    the declaration route, with a package-owned program's manifest ``[config]``
    values already folded in above it — beneath the selected program's own
    ``@config`` values, which are only known once the program is lowered. Those
    rank beneath the ``inherited`` ``@inherit`` tier, which ranks beneath ``upper``.
    """
    if report_colliding_declarations(declared_params):
        raise SystemExit(1)
    command_result = build_program_command(program, reserved_flags, params)
    if not isinstance(command_result, ProgramCommand):
        diagnostic = diagnostic_from_span(
            _program_option_error_message(command_result), command_result.span
        )
        print(format_diagnostic(diagnostic, source_name=source_name), file=sys.stderr)
        raise SystemExit(1)
    program_command = command_result
    try:
        parsed_tail = program_command.parse(tokens)
        reject_register_conflicts(parsed_tail.params)
    except ProgramHelpRequested as exc:
        raise ProgramHelpRequested(exc.command, program) from exc
    except ValueError as exc:
        raise CommandUsageError(str(exc), program, program_command) from exc

    named: dict[HostParamKey, HostValue] = {
        program.param_key(name): raw for name, raw in parsed_tail.arguments.named.items()
    }
    try:
        param_tiers = resolve_param_values(
            config,
            program,
            {**parsed_tail.params, **named},
            entry_segments=entry_segments,
            command_paths=command_paths,
            surface=program_command.surface,
            package_command_paths=package_command_paths,
            manifest=manifest,
            inherit_scope=inherit_scope,
            declared_params=declared_params,
            declared_programs=declared_programs,
            positional=frozenset(
                program.param_key(name) for name in parsed_tail.positionally_filled
            ),
        )
    except QualifiedConfigLookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    return program_command, parsed_tail.arguments.positional, param_tiers


def _package_entry_segments(entry_path: Path | None, roots: RootSet) -> tuple[str, ...] | None:
    """Return a package entry's package-qualified module path.

    *roots* carries the mounted package selection it was assembled from, so a
    development checkout and an installed store tree route their configuration
    identically — and identically to the same program reached by its
    ``PACKAGE/MODULE::PROGRAM`` reference. The standard library is included: a
    directly executed ``std`` module routes under ``std/MODULE`` from whichever
    tree was selected as the standard library. This is the module identity the
    loader keys such an entry by, asked of the same root set.
    """
    if entry_path is None:
        return None
    module_id = roots.package_module_id_for(entry_path)
    return None if module_id is None else module_id.segments


@dataclass(frozen=True)
class _PackageProgramRoute:
    """One program's owning package, if any, plus its registered command paths.

    ``command_paths`` is this program's own registration, one more spelling
    of its configuration table. ``package`` is the owner itself, whose manifest
    ``[config]`` supplies this program's defaults.
    """

    package: PackageInfo | None
    command_paths: tuple[tuple[str, ...], ...]


def _with_completed_owner(
    packages: tuple[PackageInfo, ...], entry_path: Path | None
) -> tuple[PackageInfo, ...]:
    """Return *packages* with the entry's owning package's command table completed from source.

    Only the owner's: its table routes the selected program's configuration. Other
    development checkouts are completed only for ``@inherit`` (:func:`_inherit_registry`).
    """
    owner = None if entry_path is None else owning_package(entry_path, packages)
    if owner is None or owner.commands_complete:
        return packages
    # Lazy: builds the AgL parser, which activation.py also keeps out of
    # import-time paths.
    from agnette.packages.source_commands import package_with_source_commands_or_declared

    completed = package_with_source_commands_or_declared(owner)
    return tuple(completed if package is owner else package for package in packages)


def _inherit_registry(packages: tuple[PackageInfo, ...], ctx: ConfigContext) -> CommandRegistry:
    """Return the registry ``@inherit`` resolves in: every mounted package's commands.

    Command tables are completed from source, and owners are ranked as dispatch ranks them.
    """
    from agnette.packages.source_commands import complete_packages

    ranked = by_command_priority(
        complete_packages(packages), home=ctx.home, proj_dir=ctx.proj_dir, cwd=ctx.cwd
    )
    return command_registry(ranked)


def _package_program_route(
    entry_path: Path,
    packages: tuple[PackageInfo, ...],
    module_segments: tuple[str, ...],
    program_path: tuple[str, ...],
) -> _PackageProgramRoute:
    """Resolve the entry's owning package, for every package-derived config route.

    Read whether the program was reached as a registered command, by
    installed reference, or by file path — the owning package's manifest is
    the authority dispatch itself checks, so a program no package owns has no
    command table and no manifest defaults. *packages* are the mounted
    packages, the owner's command table completed (:func:`_with_completed_owner`).
    """
    package = owning_package(entry_path, packages)
    if package is None:
        return _PackageProgramRoute(None, ())
    reference = program_reference(module_segments, program_path)
    return _PackageProgramRoute(package, command_paths_for_program(package.manifest, reference))


def _registered_command_mismatch(command_path: str, package: str) -> NoReturn:
    """Report a command whose registration, just looked up, differs in its active package."""
    print(
        f"error: the registration of command {command_path!r} in package {package!r} changed "
        "while the command was starting; run it again",
        file=sys.stderr,
    )
    raise SystemExit(1)


def _other_spelling(flag: str, subject: str) -> str:
    """Return the advice to respell *subject*'s option, which now is *flag*."""
    long = flag.startswith("--")
    return (
        f"give {subject} another "
        f"{'option name' if long else 'letter'} with '{'@opt-name' if long else '@opt-short'}'"
    )


def _program_option_error_message(error: ProgramOptionError) -> str:
    """Render one program-parameter CLI-flag collision as a host diagnostic message."""
    match error:
        case ReservedFlagError(parameter=parameter, flag=flag):
            return (
                f"Program parameter {parameter!r} cannot take the option {flag!r}: "
                f"the command reserves it; {_other_spelling(flag, 'the parameter')}."
            )
        case DuplicateOptionFlagError(first_parameter=first, second_parameter=second, flag=flag):
            return (
                f"Program parameters {first!r} and {second!r} both take the option {flag!r}; "
                f"{_other_spelling(flag, 'one of them')}."
            )
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def _resolve_registered_program_target(
    program: str, package_name: str, *, context: ConfigContext
) -> PackageProgramReference | None:
    """Resolve a registered program's installed reference, verifying its owning package.

    Returns ``None`` (rather than raising) on any resolution failure or a
    package mismatch, so program-declaration discovery below can degrade to
    an empty inventory instead of surfacing a resolution error from an
    advisory help/completion path.
    """
    target = resolve_installed_reference(
        program, home=context.home, proj_dir=context.proj_dir, cwd=context.cwd
    )
    if not isinstance(target, PackageProgramReference):
        return None
    if target.module_id.segments[0] != package_name:
        return None
    return target


def registered_program_declaration(
    program: str,
    package_name: str,
    *,
    artifact_sink: list[ProgramDiscoveryArtifacts],
    context: ConfigContext | None = None,
    warning_policy: WarningPolicy | None = None,
) -> ProgramDeclInfo | None:
    """Discover the referenced program's own ``program def`` declaration.

    Returns ``None`` when the reference resolves to no program of
    *package_name* (including unreadable or invalid package state) or its
    source fails discovery, so help and completion describe the command
    without its program's parameters. The discovery's reusable artifacts are
    appended to *artifact_sink*, governed by *warning_policy* so a run under the
    same policy reuses them.

    A registered command names exactly one ``program def`` declaration — the
    one selected here by matching the installed reference's own declaration
    path among the entry module's own candidates, via
    :func:`~agnette.agm.cli_support.program_discovery.select_entry_program`, which
    matches a requested name against entry-module declarations. An imported
    module's same-named declaration never shadows it.
    """
    if context is None:
        context = current_config_context()
    target = _resolve_registered_program_target(program, package_name, context=context)
    if target is None:
        return None
    artifacts = discover_program_artifacts_for_target(
        file=program,
        code=None,
        module_paths=None,
        no_stdlib=False,
        context=context,
        resolved_target=target,
        warning_policy=warning_policy,
    )
    if artifacts is None:
        return None
    artifact_sink.append(artifacts)
    return select_entry_program(
        artifacts.discovery.programs, requested=target.declaration_path
    ).selected


def run(
    args: ExecArgs,
    *,
    entry_module_segments: tuple[str, ...] | None = None,
    reserved_flags: frozenset[str] = EXEC_RESERVED_FLAGS,
    invoked_command: str = "exec",
    warning_policy: WarningPolicy | None = None,
) -> None:
    """Run an AgL program selected by an exec argument container.

    *reserved_flags* is the invoking surface's flag inventory, which the
    selected program's parameters may not claim. *warning_policy* is the
    invocation's (``None``: the catalog defaults): the run's driver is built
    with it, and cached discovery products are reused only if governed by it.
    """
    warning_policy = WarningPolicy() if warning_policy is None else warning_policy
    # The program source comes either from an inline ``-c/--code`` argument
    # or from a file.  The CLI layer guarantees exactly one is provided; the
    # defensive ``else`` keeps ``run`` safe when called directly.
    if args.code is not None:
        source = args.code
        entry_path: Path | None = None
        diagnostic_source_name: str | None = None
    elif args.file is not None:
        source = read_text_arg(Path(args.file))
        entry_path = Path(args.file)
        diagnostic_source_name = args.file
    else:
        print(f"error: {NO_PROGRAM_SOURCE}", file=sys.stderr)
        raise SystemExit(1)

    ctx = current_config_context()
    # Module roots are assembled ONCE here, up front: this same root set is
    # reused below for scoping the graph, and its mounted packages classify a
    # directly executed package file so it keeps its package-qualified config
    # route.
    exec_roots = effective_exec_roots_or_none(
        entry_path=entry_path,
        module_paths=args.module_paths,
        cwd=ctx.cwd,
        home=ctx.home,
        proj_dir=ctx.proj_dir,
    )
    if exec_roots is None:
        raise SystemExit(1)

    entry_stem: str | None = Path(args.file).stem if args.file is not None else None
    package_entry_segments = _package_entry_segments(entry_path, exec_roots.roots)
    config_entry_segments: tuple[str, ...]
    if entry_module_segments is not None:
        config_entry_segments = entry_module_segments
    elif package_entry_segments is not None:
        config_entry_segments = package_entry_segments
    else:
        config_entry_segments = () if entry_stem is None else (entry_stem,)
    config_view = load_general_config(home=ctx.home, proj_dir=ctx.proj_dir, cwd=ctx.cwd)
    merged_config = config_view.merged

    # Inline source remains a statement-oriented host. Its entry parse wraps the
    # AST before scope resolution whenever it has no explicit program entry.
    cached_pipeline = (
        args.pipeline_cache
        if isinstance(args.pipeline_cache, ProgramDiscoveryArtifacts)
        and args.pipeline_cache.source == source
        and args.pipeline_cache.entry_path == entry_path
        and args.pipeline_cache.roots == exec_roots.roots
        and args.pipeline_cache.default_stdlib == (not args.no_stdlib)
        and args.pipeline_cache.warning_policy == warning_policy
        else None
    )
    parsed = (
        cached_pipeline.parsed
        if cached_pipeline is not None
        else PipelineDriver.parse_entry(
            source, entry_path=entry_path, inline_code=args.code is not None
        )
    )

    # Loose file entries address declarations under the file stem; package
    # entries retain their package-qualified route.
    parsed_items = (
        tuple(static_items(parsed.program.body.items)) if parsed.program is not None else ()
    )
    parsed_programs = tuple(
        item for item in parsed_items if isinstance(item, FuncDef) and item.is_program
    )
    # A program's owning package and command paths must be known before the
    # pipeline that discovers declarations can be built, so this
    # pre-pass applies ``select_declared_program``'s rule to the parsed AST.
    # ``select_entry_program`` still makes the authoritative selection below.
    selected_parsed_program = select_declared_program(
        parsed_programs,
        requested=args.program,
        declaration_path=lambda item: "::".join((*scope_names(item.scope_path), item.name)),
    )
    packages = _with_completed_owner(exec_roots.roots.packages, entry_path)
    package_command_paths = frozenset(
        tuple(path.split()) for package in packages for path in expanded_commands(package.manifest)
    )
    command_paths: tuple[tuple[str, ...], ...] = ()
    owning_package_info: PackageInfo | None = None
    if entry_path is not None and selected_parsed_program is not None:
        package_route = _package_program_route(
            entry_path,
            packages,
            config_entry_segments,
            scope_names(selected_parsed_program.scope_path) + (selected_parsed_program.name,),
        )
        owning_package_info = package_route.package
        command_paths = package_route.command_paths
    # ``echo`` and ``max-call-depth`` come from ``[exec]`` alone; the engine settings
    # are resolved with every other host parameter once the program is selected.
    try:
        options = exec_options_from_merged(merged_config)
    except ConfigKeyError as exc:
        exit_for_config_key_error(config_view.locate(exc))
    resolve_agent_spec = host_agent_spec_resolver(config_view)

    # Resolve max call depth: CLI > config.  ``None`` (nothing set at
    # any layer) lets the driver apply its canonical default.
    resolved_call_depth_limit = (
        options.max_call_depth if args.max_call_depth is None else args.max_call_depth
    )

    process_environment = dict(os.environ)

    # Load + scope the graph ONCE, against the module roots assembled above. A
    # source ``std/config::KEY := VALUE`` write takes effect at its program
    # point and overrides the CLI flag, which overrides the config-file layer.
    prepared = (
        cached_pipeline.prepared
        if cached_pipeline is not None
        else PipelineDriver.prepare_parsed_entry(
            parsed,
            roots=exec_roots.roots,
            default_stdlib=not args.no_stdlib,
        )
    )

    # Strict JSON and agent dispatch, sessions and timeout are wired in below, once the
    # selected program's own ``@config`` entries are known (see
    # ``configure_execution_services``); discovery and preflight never read them.
    #
    # One sandbox context serves every consumer of this invocation -- preflight's
    # parameter reading, the agent factory, the session host and the execution
    # services -- so they resolve alike and the ``[run.*]`` config loads at most once.
    get_sandbox_context = lazy_sandbox_context(ctx)
    runtime = PipelineDriver(
        default_call_depth_limit=resolved_call_depth_limit,
        get_sandbox_context=get_sandbox_context,
        resolve_agent_spec=None,
        warning_policy=warning_policy,
    )
    discovery = (
        cached_pipeline.discovery
        if cached_pipeline is not None
        else runtime.discover_programs(prepared)
    )
    for diag in discovery.warnings:
        print(format_diagnostic(diag, source_name=diagnostic_source_name), file=sys.stderr)
    checked = discovery.checked
    if checked is None or discovery.diagnostics:
        for diag in discovery.diagnostics:
            print(format_diagnostic(diag, source_name=diagnostic_source_name), file=sys.stderr)
        raise SystemExit(1)

    # ``select_entry_program`` matches a requested ``-p``/``--program`` name
    # against the entry module's own declarations, shared with
    # ``cli._exec_print_help``'s degraded help rendering, so the two surfaces
    # can never disagree about which program a given name selects.
    selection = select_entry_program(discovery.programs, requested=args.program)
    entry_programs = selection.entry_programs
    if not entry_programs:
        print(
            f"error: {args.file} declares no 'program def' to run; "
            "add one, such as: program def main() -> unit = ...",
            file=sys.stderr,
        )
        raise SystemExit(1)

    selected_program = selection.selected
    if selected_program is None:
        if selection.requested_unmatched:
            print(unmatched_program_message(args.program, entry_programs), file=sys.stderr)
        else:
            candidates = program_candidates(entry_programs)
            print(
                f"error: multiple programs declared; select one with -p: {candidates}",
                file=sys.stderr,
            )
        raise SystemExit(1)

    program_command, positional, param_tiers = _bind_host_inputs(
        tokens=args.argument_tokens,
        program=selected_program,
        params=discovery.params_for(selected_program),
        declared_params=discovery.declared_params_for(selected_program),
        declared_programs=_declared_programs(discovery, selected_program, reserved_flags),
        reserved_flags=reserved_flags,
        config=config_view,
        entry_segments=config_entry_segments,
        command_paths=command_paths,
        package_command_paths=package_command_paths,
        manifest=(
            ManifestDefaults(owning_package_info.config(), owning_package_info.root)
            if owning_package_info is not None
            else None
        ),
        inherit_scope=InheritScope(partial(_inherit_registry, packages, ctx)),
        source_name=diagnostic_source_name,
    )
    # Program arguments are validated against the lowered program, so this
    # preflight lowers the graph.  It must report a failure (exit 1) BEFORE
    # the trace file is prepared and the runner is built — hence a
    # check-only pass here rather than letting the run below surface it.
    # The lowered program it produces is handed to that run, so the graph
    # is lowered exactly once per invocation.  Engine settings resolve there
    # with every other host parameter: only settings explicitly controlled by a
    # source are seeded, so a declared ``builtin var`` initializer supplies the rest.
    # Reading parameters may run the program's own code, so a termination signal
    # unwinds through its cleanup.
    with terminating_signals_exit():
        argument_preflight = runtime.preflight_arguments(
            prepared,
            selected_program,
            positional=positional,
            compiled=discovery.compiled,
            param_values=param_tiers.upper,
            param_values_lower=param_tiers.lower,
            param_values_inherited=param_tiers.inherited,
            supplied=param_tiers.supplied,
            engine_seeds=engine_seed_values,
            process_environment=process_environment,
        )
    if isinstance(argument_preflight, ArgumentPreflightFailure):
        fail_with_diagnostics(
            argument_preflight.result.diagnostics,
            argument_preflight.usage_diagnostics,
            source_name=diagnostic_source_name,
            program=selected_program,
            command=program_command,
        )
    executable = argument_preflight.executable
    program_symbol = executable.program_symbols[selected_program.node_id]
    engine_seeds = engine_seed_values(argument_preflight.engine)

    resolved_strict_json = resolve_strict_json(engine_seeds)

    resolved_timeout = resolve_timeout(engine_seeds)

    # One resolution for both the readable ``trace`` seed above and the trace
    # file opened below.
    decision = trace_decision(argument_preflight.engine)

    agent_config = AgentConfig.from_merged(config_view.merged)
    factory = value_driven_agent_factory(
        idle_timeout=resolved_timeout,
        get_sandbox_context=get_sandbox_context,
        agent_config=agent_config,
    )
    session_host = create_agl_session_host(
        idle_timeout=resolved_timeout,
        get_sandbox_context=get_sandbox_context,
        agent_config=agent_config,
    )
    runtime.configure_execution_services(
        default_strict_json=resolved_strict_json,
        agent_dispatcher=factory,
        session_host=session_host,
        shell_exec_timeout=resolved_timeout,
        get_sandbox_context=get_sandbox_context,
        resolve_agent_spec=resolve_agent_spec,
        resolve_agent_sandbox=host_agent_sandbox_resolver(
            config_view,
            argument_preflight.engine,
            argument_preflight.engine_decoders,
            from_manifest=param_tiers.from_manifest,
        ),
    )

    # Resolve and validate the trace log file up front. A source
    # ``std/config::trace``/``trace-file`` write takes effect at runtime via the
    # host reconfigurer, not here.
    trace_file = prepare_trace_log_from_decision(decision, command_name="exec")

    policy = HostSettingsPolicy(
        resolve_trace_path=LiveTracePathResolver(command_name="exec", auto_path=trace_file),
    )

    # Keep result-to-exit handling inside the cleanup boundary: a failed result is a
    # primary program failure, just like an exception, and must not be replaced by a
    # secondary close failure. A termination signal exits through the same boundary,
    # so cleanup still runs.
    with (
        terminating_signals_exit(),
        preserve_primary_error(session_host.close_all, label="agent session cleanup"),
    ):
        try:
            result = runtime.run_prepared(
                prepared,
                echo_agent_output=options.echo if args.echo is None else args.echo,
                trace_file=trace_file,
                invoked_command=invoked_command,
                program_function=selected_program.declaration_path,
                program_span=selected_program.span,
                # Reused from discovery and preflight: nothing is re-checked or re-lowered.
                compiled=discovery.compiled,
                executable=executable,
                host_settings_policy=policy,
                builtin_host_settings=engine_seeds,
                process_environment=process_environment,
                program_symbol=program_symbol,
                arguments=argument_preflight.arguments,
                param_seeds=argument_preflight.param_seeds,
                function_param_seeds=argument_preflight.function_param_seeds,
            )
        except (Exception, KeyboardInterrupt) as exc:
            exit_for_agl_exception(exc)
            raise

        # The run's warnings are discovery's, already printed above.
        if result.ok:
            return

        # Pre-execution failure: print error diagnostics and exit 1.
        if result.error is None:
            for diag in result.diagnostics:
                print(format_diagnostic(diag, source_name=diagnostic_source_name), file=sys.stderr)
            raise SystemExit(1)

        # Uncaught AgL exception: print and exit 2.
        print(result.error.to_message(), file=sys.stderr)
        result.error.end_if_terminated()
        raise SystemExit(2)


def _resolve_installed_reference_or_exit(
    program: str, *, context: ConfigContext, package_name: str | None = None
) -> PackageProgramReference:
    """Resolve an installed reference through the shared resolver, exiting on failure."""
    target = resolve_installed_reference(
        program,
        home=context.home,
        proj_dir=context.proj_dir,
        cwd=context.cwd,
        package_name=package_name,
    )
    if isinstance(target, ExecTargetError):
        print(f"error: {target.message}", file=sys.stderr)
        raise SystemExit(1)
    return target


def run_registered(
    program: str,
    *,
    args: ExecArgs,
    package: str | None = None,
    command_path: str | None = None,
    pipeline_cache: ProgramDiscoveryArtifacts | None = None,
    warning_policy: WarningPolicy | None = None,
) -> None:
    """Run an installed reference, verifying a registered command against its manifest.

    The activation index only locates a candidate command. Registered dispatch
    supplies its cached package and command path, which are checked against the
    active (and project-pinned) package manifest before execution. Direct
    ``agm exec PACKAGE/MODULE::PROGRAM`` references have no command-path
    restriction, but still require that their module is owned by the selected
    active package, and reserve ``agm exec``'s flags rather than a registered
    command's.
    """
    context = current_config_context()
    target = _resolve_installed_reference_or_exit(program, context=context, package_name=package)

    if package is not None and command_path is not None:
        command = expanded_commands(target.package.manifest).get(command_path)
        if command is None or command.program is None:
            _registered_command_mismatch(command_path, package)
        if command.program != program:
            # The index deliberately remains an install-time cache. Editable
            # packages are its one live exception: their manifest is reread
            # above with the active package selection, so follow a changed
            # registration while immutable cached entries stay fail-closed.
            if target.package.installed:
                _registered_command_mismatch(command_path, package)
            program = command.program
            target = _resolve_installed_reference_or_exit(
                program, context=context, package_name=package
            )

    if not target.entry_path.is_file():
        modules = sorted(
            "/".join(target.package.module_id_segments(file))
            for tree in target.package.module_trees
            for file in tree.root.rglob("*.agl")
        )
        hint = name_clause(target.module_id.path_str(), modules, "modules")
        print(
            f"error: installed program reference {program!r}: "
            f"module file {display_path(target.entry_path)} does not exist; {hint}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    owner = owning_package(target.entry_path, target.packages)
    if owner is not target.package:
        print(
            f"error: installed program reference {program!r}: "
            f"module file {display_path(target.entry_path)} belongs to "
            f"{'no active package' if owner is None else f'package {owner.manifest.name!r}'}, "
            f"not to {target.package.manifest.name!r}",
            file=sys.stderr,
        )
        raise SystemExit(1)

    run(
        replace(
            args,
            file=str(target.entry_path.resolve()),
            program=(target.declaration_path if args.program is None else args.program),
            pipeline_cache=(pipeline_cache if pipeline_cache is not None else args.pipeline_cache),
        ),
        entry_module_segments=target.module_id.segments,
        reserved_flags=(EXEC_RESERVED_FLAGS if command_path is None else REGISTERED_RESERVED_FLAGS),
        invoked_command="exec" if command_path is None else command_path,
        warning_policy=warning_policy,
    )
