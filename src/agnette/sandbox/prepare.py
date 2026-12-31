"""Turn a sandbox request into a ready-to-run, cleanup-tracked command.

:func:`prepare` is the one place that combines resource limits, a pluggable
:class:`~agnette.sandbox.backend.SandboxBackend`, and an optional PTY wrapper into
a :class:`~agnette.sandbox.request.PreparedSandboxCommand`. It never prints or
exits: failures raise :class:`~agnette.sandbox.backend.SandboxUnavailableError` or
:class:`~agnette.sandbox.backend.SandboxSettingsError`, leaving presentation
(stderr messages, exit codes, ``--dry-run`` wiring) to callers such as
``agm run``, the agent runner, and ``exec``.
"""

from __future__ import annotations

import re
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from agnette.config.general import RunConfig
from agnette.core import dry_run
from agnette.sandbox.backend import (
    SandboxBackend,
    SandboxSettingsError,
    SandboxUnavailableError,
    default_backend,
)
from agnette.sandbox.profile import profile_name
from agnette.sandbox.request import (
    DefaultLimit,
    LimitSpec,
    PreparedSandboxCommand,
    SandboxLimits,
    SandboxRequest,
    SandboxSpec,
)

if TYPE_CHECKING:
    from agnette.config.context import ConfigContext

__all__ = [
    "ResolvedLimits",
    "SandboxContext",
    "SandboxRun",
    "lazy_sandbox_context",
    "prepare",
    "print_dry_run",
    "resolve_limits",
    "sandbox_run_for",
    "settings_source",
]

DEFAULT_MEMORY_LIMIT = "32G"
DEFAULT_SWAP_LIMIT = "0"


@dataclass(frozen=True, slots=True)
class SandboxContext:
    """Ambient inputs a `SandboxRequest` needs that a caller does not otherwise carry.

    Built once by a host from its own config context and reused across the
    sandboxed calls it makes (agent runs, `exec`). A `run_config` that is text is
    why the `[run]` configuration is invalid: every preparation fails with it.
    """

    home: Path
    proj_dir: Path | None
    cwd: Path
    run_config: RunConfig | str
    _warned: set[str] = field(default_factory=set, init=False, repr=False, compare=False)

    def prepare(
        self,
        command: list[str],
        spec: SandboxSpec,
        *,
        env: Mapping[str, str],
        cwd: Path | None = None,
        pty: bool = False,
    ) -> PreparedSandboxCommand:
        """Build a `SandboxRequest` from this context and prepare it.

        The one place a caller's `command`/`spec` maps onto this context's
        ambient fields and `run_config` threads through to `prepare()`, so a
        caller never hand-maps `SandboxRequest`'s fields itself. *cwd* is the
        working directory the command runs in (`exec`'s per-call `cwd` operand),
        but never the directory sandbox configuration resolves from: that
        stays this context's own `cwd` (`SandboxRequest.config_cwd`)
        regardless of *cwd*, so a per-call working directory can never supply
        the settings that confine the command running in it. ``None`` is the process working
        directory; if it has been removed, raises :class:`SandboxUnavailableError`.
        Prints each warning of a preparation to stderr, once per context.
        """
        if cwd is None:
            try:
                cwd = Path.cwd()
            except FileNotFoundError as exc:
                raise SandboxUnavailableError("the working directory has been removed") from exc
        request = SandboxRequest(
            command=command,
            cwd=cwd,
            config_cwd=self.cwd,
            env=dict(env),
            home=self.home,
            proj_dir=self.proj_dir,
            spec=spec,
            pty=pty,
        )
        if isinstance(self.run_config, str):
            raise SandboxSettingsError(self.run_config)
        prepared = prepare(request, run_config=self.run_config)
        for warning in prepared.warnings:
            if warning not in self._warned:
                self._warned.add(warning)
                print(f"warning: {warning}", file=sys.stderr)
        return prepared


@dataclass(frozen=True, slots=True)
class SandboxRun:
    """Profile-independent sandbox limits paired with the context that prepares them.

    Replaces two independently-optional parameters (limits and a context)
    with one value, so a caller cannot supply one without the other.
    ``limits`` carries no profile name yet -- it is bound later, from the
    final (post-interpolation) argv, by the agent runner and the Pi RPC session.
    """

    limits: SandboxLimits
    context: SandboxContext


def lazy_sandbox_context(context: "ConfigContext") -> Callable[[], SandboxContext]:
    """Return a callable that builds and caches one `SandboxContext` from *context*.

    Defers the config I/O (`load_run_config`, `[run.*]` sections) until the
    first sandboxed call actually needs it, so a caller that never dispatches
    a sandboxed call -- an agent-free program, or one whose every call runs
    unsandboxed -- never pays for it. Shared by every host that builds a
    `SandboxContext` from a `ConfigContext` (the value-driven agent dispatcher,
    the session host).
    """
    from agnette.config.claims import config_key_error_message
    from agnette.config.general import ConfigKeyError, load_run_config

    built: SandboxContext | None = None

    def get() -> SandboxContext:
        nonlocal built
        if built is None:
            try:
                run_config: RunConfig | str = load_run_config(
                    home=context.home, proj_dir=context.proj_dir, cwd=context.cwd
                )
            except ConfigKeyError as exc:
                run_config = config_key_error_message(exc)
            built = SandboxContext(
                home=context.home,
                proj_dir=context.proj_dir,
                cwd=context.cwd,
                run_config=run_config,
            )
        return built

    return get


def sandbox_run_for(
    limits: SandboxLimits | None, get_context: Callable[[], SandboxContext]
) -> SandboxRun | None:
    """Bind optional profile-independent *limits* to a lazily built `SandboxContext`.

    Returns ``None`` without calling *get_context* when *limits* is ``None``, so
    a caller that dispatches no sandboxed call never builds the context it
    would need. The profile name is bound later, from the post-interpolation
    argv, never here.
    """
    if limits is None:
        return None
    return SandboxRun(limits=limits, context=get_context())


# The delegated cgroup lets a resource-limited scope's children join
# `systemd-run`'s scope cgroup so their memory/swap usage is accounted
# together, rather than each landing in its own leaf cgroup unmanaged.
_SYSTEMD_DELEGATED_CGROUP_BOOTSTRAP = (
    "CG=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup); "
    'mkdir -p "${CG}/init"; '
    'echo $$ > "${CG}/init/cgroup.procs"; '
    'echo "+memory" > "${CG}/cgroup.subtree_control"; '
    'export SANDBOX_CGROUP="$CG"; '
    'exec "$@"'
)

# One <number><suffix?> group: suffix is K/M/G/T/P/E (case-sensitive, powers
# of 1024) optionally followed by B, or a bare B.
_SIZE_GROUP_PATTERN = r"\d+(?:\.\d+)?(?:[KMGTPE]B?|B)?"
_SIZE_PATTERN = re.compile(rf"^{_SIZE_GROUP_PATTERN}(?:\s+{_SIZE_GROUP_PATTERN})*$")
_PERCENT_PATTERN = re.compile(r"^\d+(?:\.\d+)?%$")


def _normalize_systemd_limit(limit: str) -> str:
    """Trim *limit* and normalize a case-insensitive ``unlimited`` to ``infinity``."""

    trimmed = limit.strip()
    if trimmed.lower() == "unlimited":
        return "infinity"
    return trimmed


def _validate_limit(limit: str, *, resource: str) -> str:
    """Validate and normalize a systemd resource-limit value for *resource* (memory or swap).

    Accepts, per ``systemd.resource-control(5)`` and systemd's size parsing:
    the literal ``infinity`` (exact case), a case-insensitive ``unlimited``
    (normalized to ``infinity``), a percentage (``N%``/``N.N%``), or one or
    more whitespace-separated ``<number><suffix?>`` groups summed by systemd,
    where *suffix* is one of ``K M G T P E`` (case-sensitive, powers of 1024)
    optionally followed by ``B``, or a bare ``B``. Surrounding whitespace is
    trimmed. Raises :class:`~agnette.sandbox.backend.SandboxSettingsError` for
    anything else.
    """

    normalized = _normalize_systemd_limit(limit)
    if normalized == "infinity" or _PERCENT_PATTERN.match(normalized):
        return normalized
    if _SIZE_PATTERN.match(normalized):
        return normalized
    raise SandboxSettingsError(
        f"invalid {resource} limit '{limit}': "
        "expected a size such as 512M or 2G, a percentage such as 50%, or unlimited"
    )


def _resolve_raw_limit(value: LimitSpec, *, configured: str | None, default: str) -> str | None:
    """Resolve *value* against *configured*/*default* without validating or normalizing it.

    The `None`/`Default`/explicit-string sentinel chain, before `_validate_limit`
    normalizes the result (e.g. ``unlimited`` -> ``infinity``).
    """

    if value is None:
        return None
    if isinstance(value, DefaultLimit):
        return configured or default
    return value


@dataclass(frozen=True, slots=True)
class ResolvedLimits:
    """A sandbox spec's memory/swap limits, both raw and validated.

    ``memory_raw``/``swap_raw`` are the pre-validation values, for a caller
    that displays what is in effect (e.g. ``agm run --dry-run``).
    ``memory``/``swap`` are validated and normalized (e.g. ``unlimited`` ->
    ``infinity``), the values `prepare()` places in the argv.
    """

    memory_raw: str | None
    swap_raw: str | None
    memory: str | None
    swap: str | None


def resolve_limits(spec: SandboxSpec, run_config: RunConfig) -> ResolvedLimits:
    """Resolve *spec*'s memory/swap limits against *run_config*.

    The one place this resolution happens: `prepare()` calls it internally to
    build the argv, and a caller (`agm run --dry-run`) calls it directly to
    render the same values without duplicating the policy. Raises
    :class:`~agnette.sandbox.backend.SandboxSettingsError` for an invalid limit.
    """

    memory_raw = _resolve_raw_limit(
        spec.memory,
        configured=run_config.memory_limit_for(spec.profile_name),
        default=DEFAULT_MEMORY_LIMIT,
    )
    swap_raw = _resolve_raw_limit(
        spec.swap,
        configured=run_config.swap_limit_for(spec.profile_name),
        default=DEFAULT_SWAP_LIMIT,
    )
    return ResolvedLimits(
        memory_raw=memory_raw,
        swap_raw=swap_raw,
        memory=_validate_limit(memory_raw, resource="memory") if memory_raw is not None else None,
        swap=_validate_limit(swap_raw, resource="swap") if swap_raw is not None else None,
    )


def _systemd_run_prefix(*, memory_limit: str | None, swap_limit: str | None) -> list[str]:
    prefix = ["systemd-run", "--user", "--scope", "-q"]
    if memory_limit is not None:
        prefix.extend(["-p", f"MemoryMax={memory_limit}"])
    if swap_limit is not None:
        prefix.extend(["-p", f"MemorySwapMax={swap_limit}"])
    prefix.extend(["-p", "Delegate=yes"])
    return prefix


def _systemd_scope_name() -> str:
    return f"agm-run-{uuid4().hex}.scope"


def _resource_limit_run_context(
    env: dict[str, str], memory_limit: str | None, swap_limit: str | None
) -> tuple[list[str], list[str] | None]:
    if memory_limit is None and swap_limit is None:
        return [], None
    if shutil.which("systemd-run", path=env.get("PATH")) is None:
        raise SandboxUnavailableError(
            "systemd-run, which applies memory and swap limits, is not installed or not in PATH",
            detail="Run without limits with: agm run --no-memory-limit --no-swap-limit",
        )
    scope_name = _systemd_scope_name()
    return (
        [
            *_systemd_run_prefix(memory_limit=memory_limit, swap_limit=swap_limit),
            "--unit",
            scope_name,
            "--",
            "bash",
            "-c",
            _SYSTEMD_DELEGATED_CGROUP_BOOTSTRAP,
            "--",
        ],
        # --no-block: hand the teardown to systemd and return immediately, so
        # the stop job completes on its own even if this process is killed
        # before the scope's members have finished dying.
        ["systemctl", "--user", "--no-block", "stop", scope_name],
    )


def settings_source(spec: SandboxSpec) -> str:
    """Return ``"explicit"`` or ``"merged"``, mirroring `agm run --dry-run`'s label."""

    return "explicit" if spec.settings_file is not None else "merged"


def prepare(
    request: SandboxRequest,
    *,
    run_config: RunConfig,
    backend: SandboxBackend | None = None,
    resolve_settings: bool = True,
) -> PreparedSandboxCommand:
    """Prepare *request* for execution: resource limits, backend wrap, PTY.

    With ``resolve_settings=False`` (for a dry-run caller that has not
    confirmed it will actually run the command), the backend's settings are
    never read, merged, or written: no temp files, no tracked artifacts, and
    the wrapper argv carries `DRY_RUN_SETTINGS_PLACEHOLDER` instead of a real
    settings path.

    Raises :class:`~agnette.sandbox.backend.SandboxUnavailableError` or
    :class:`~agnette.sandbox.backend.SandboxSettingsError` on failure. Never
    prints or exits.
    """

    limits = resolve_limits(request.spec, run_config)
    process_prefix, interrupt_cleanup_cmd = _resource_limit_run_context(
        request.env, limits.memory, limits.swap
    )

    env = dict(request.env)
    wrapper: list[str] = []
    temp_files: list[Path] = []
    tracked_artifacts: list[Path] = []
    warnings: tuple[str, ...] = ()

    command = list(request.command)
    if request.sandboxed and profile_name(command[0]) == "codex":
        options = command[1 : command.index("--")] if "--" in command else command[1:]
        if "--no-daemon" not in options:
            # A shared host daemon executes outside this command's sandbox.
            command.insert(1, "--no-daemon")
    # Innermost (inside the resource-limit prefix and backend wrapper): the relay allocates a
    # fresh pseudo-terminal inside the sandbox and makes it the wrapped command's controlling
    # terminal.
    pty_wrapper = [sys.executable, "-m", "agnette.sandbox.pty", "--"] if request.pty else []
    command = [*pty_wrapper, *command]
    if request.sandboxed:
        active_backend = backend or default_backend()
        active_backend.require_available(env)
        if resolve_settings:
            resolved = active_backend.resolve_settings(request)
            temp_files.extend(resolved.temp_files)
            tracked_artifacts.extend(resolved.tracked_artifacts)
            warnings = resolved.warnings
            wrapper = active_backend.wrap(request, resolved)
        else:
            wrapper = active_backend.dry_run_wrap(request)
        command = active_backend.format_command(request, command)
        env = active_backend.prepare_env(request, env)

    argv = [*process_prefix, *wrapper, *command]

    return PreparedSandboxCommand(
        argv=argv,
        env=env,
        cwd=request.cwd,
        interrupt_cleanup_cmd=interrupt_cleanup_cmd,
        warnings=warnings,
        _temp_files=temp_files,
        _tracked_artifacts=tracked_artifacts,
    )


def print_dry_run(prepared: PreparedSandboxCommand, *, label: str) -> None:
    dry_run.print_labeled_command(label, prepared.argv, cwd=prepared.cwd)
