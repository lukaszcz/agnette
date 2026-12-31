"""Tmux session creation."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, overload

from agnette.agm.parser import exit_with_usage_error
from agnette.agm.tmux.layout import apply_layout
from agnette.core import dry_run
from agnette.core.env import clone_env, is_safe_shell_env_assignment_name
from agnette.core.process import (
    exit_for_command_failure,
    exit_for_spawn_error,
    run_capture,
    run_foreground,
)

# Terminal, SSH, D-Bus and XDG session variables are not pinned per session with `-e`; the new
# session takes them from the tmux server's environment.
SKIP_PREFIXES: tuple[str, ...] = ("TMUX_", "TERM_", "SSH_", "DBUS_", "XDG_")


def validate_pane_count(command_path: list[str], pane_count: str | None) -> int:
    """Return *pane_count* as a positive integer (default 4), or exit with a usage error."""
    if pane_count is None:
        return 4
    if not pane_count.isdecimal() or int(pane_count) < 1:
        exit_with_usage_error(
            command_path, f"error: invalid pane count '{pane_count}': expected a positive integer"
        )
    return int(pane_count)


def _tmux_capture(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None,
) -> tuple[int, str, str]:
    try:
        return run_capture(args, cwd=cwd, env=env)
    except OSError as error:
        exit_for_spawn_error(args, error)


def _tmux_foreground(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None,
) -> int:
    try:
        return run_foreground(args, cwd=cwd, env=env)
    except OSError as error:
        exit_for_spawn_error(args, error)


def _require_tmux(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None,
) -> None:
    """Run a tmux command in the foreground; exit, naming it, if it fails."""
    status = _tmux_foreground(args, cwd=cwd, env=env)
    if status != 0:
        exit_for_command_failure(args, status, cwd=cwd)


def _require_tmux_output(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None,
) -> str:
    """Run a tmux command and return its stripped stdout; exit, naming it, if it fails."""
    returncode, stdout, stderr = _tmux_capture(args, cwd=cwd, env=env)
    if returncode != 0:
        exit_for_command_failure(args, returncode, cwd=cwd, stdout=stdout, stderr=stderr)
    return stdout.strip()


def _tmux_interactive(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None,
) -> int:
    """Hand the controlling terminal to tmux and return its exit status.

    Direct subprocess call intentional: creating an attached session and
    attaching to or switching between sessions are interactive terminal
    takeovers that must inherit the real TTY, which the core/process
    capture/foreground helpers do not provide.
    """

    try:
        return subprocess.run(args, cwd=cwd, env=env, check=False).returncode
    except OSError as error:
        exit_for_spawn_error(args, error)


def _filter_env(env: dict[str, str]) -> list[tuple[str, str]]:
    filtered: list[tuple[str, str]] = []
    for name, value in env.items():
        if not is_safe_shell_env_assignment_name(name):
            continue
        if any(name.startswith(prefix) for prefix in SKIP_PREFIXES):
            continue
        filtered.append((name, value))
    return filtered


@overload
def create_tmux_session(
    *,
    detach: Literal[True],
    pane_count: str | None,
    session_name: str | None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    shell_command: str | None = None,
) -> str: ...


@overload
def create_tmux_session(
    *,
    detach: bool,
    pane_count: str | None,
    session_name: str | None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    shell_command: str | None = None,
) -> str | None: ...


def create_tmux_session(
    *,
    detach: bool,
    pane_count: str | None,
    session_name: str | None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    shell_command: str | None = None,
) -> str | None:
    """Create a tmux session with `pane_count` panes (default 4).

    Inside tmux, a non-detached request creates detached and switches the client.
    Only an explicit `env` is forwarded via `-e`. Returns the session name on the detached path
    (and the planned name under dry-run); otherwise the attached and switch paths end the
    process with `SystemExit`, except that the attached path returns `None` under dry-run.
    """

    current = Path.cwd() if cwd is None else cwd.resolve()
    if env is None:
        resolved_env: dict[str, str] | None = None
        process_env: Mapping[str, str] = os.environ
    else:
        resolved_env = dict(env)
        process_env = resolved_env
    pane_total = validate_pane_count(["tmux", "open"], pane_count)

    tmux_env_args: list[str] = []
    if resolved_env is not None:
        for name, value in _filter_env(resolved_env):
            tmux_env_args.extend(["-e", f"{name}={value}"])

    create_detached_session = detach
    switch_to_session = False
    if process_env.get("TMUX") and not detach:
        create_detached_session = True
        switch_to_session = True

    session_name_args: list[str] = []
    if session_name:
        session_name_args = ["-s", session_name]

    if create_detached_session:
        if dry_run.enabled():
            planned_session = session_name or "0"
            planned_window = f"{planned_session}:^"
            planned_pane = f"{planned_window}.{{top-left}}"
            dry_run.print_command(
                [
                    "tmux",
                    "new-session",
                    "-dP",
                    "-F",
                    "#{session_name}",
                    "-c",
                    str(current),
                    *tmux_env_args,
                    *session_name_args,
                    *([] if shell_command is None else [shell_command]),
                ],
                cwd=current,
            )
            for _ in range(1, pane_total):
                dry_run.print_command(
                    [
                        "tmux",
                        "split-window",
                        "-d",
                        "-h",
                        "-t",
                        planned_window,
                        "-c",
                        str(current),
                        *([] if shell_command is None else [shell_command]),
                    ],
                    cwd=current,
                )
            dry_run.print_operation("tmux-layout", f"{planned_window} {pane_total} panes")
            dry_run.print_command(
                ["tmux", "select-pane", "-t", planned_pane],
                cwd=current,
            )
            if switch_to_session:
                dry_run.print_command(
                    ["tmux", "switch-client", "-t", planned_session],
                    cwd=current,
                )
            return planned_session
        target_session = _require_tmux_output(
            [
                "tmux",
                "new-session",
                "-dP",
                "-F",
                "#{session_name}",
                "-c",
                str(current),
                *tmux_env_args,
                *session_name_args,
                *([] if shell_command is None else [shell_command]),
            ],
            cwd=current,
            env=resolved_env,
        )

        def _display(format_string: str, *, target: str = target_session) -> str:
            return _require_tmux_output(
                ["tmux", "display-message", "-p", "-t", target, format_string],
                cwd=current,
                env=resolved_env,
            )

        # Object IDs (and `^`/`{top-left}` elsewhere) keep targeting independent of the
        # user's base-index and pane-base-index.
        target_window = _display("#{window_id}")
        target_pane = _display("#{pane_id}", target=target_window)
        for _ in range(1, pane_total):
            _require_tmux(
                [
                    "tmux",
                    "split-window",
                    "-d",
                    "-h",
                    "-t",
                    target_window,
                    "-c",
                    str(current),
                    *([] if shell_command is None else [shell_command]),
                ],
                cwd=current,
                env=resolved_env,
            )

        apply_layout(
            pane_count=pane_total,
            window_id=target_window,
            width=int(_display("#{window_width}", target=target_window)),
            height=int(_display("#{window_height}", target=target_window)),
            cwd=current,
            env=resolved_env,
        )
        _require_tmux(["tmux", "select-pane", "-t", target_pane], cwd=current, env=resolved_env)
        if switch_to_session:
            raise SystemExit(
                focus_tmux_session(
                    session_name=target_session,
                    cwd=current,
                    env=resolved_env,
                )
            )
        print(f"Detached tmux session {target_session} created")
        return target_session

    layout_command = " ".join(
        [
            shlex.quote(sys.executable),
            "-m",
            "agnette.agm.cli",
            "tmux",
            "layout",
            str(pane_total),
        ],
    )

    args = ["tmux", "new-session", "-c", str(current), *tmux_env_args, *session_name_args]
    if shell_command is not None:
        args.append(shell_command)
    for _ in range(1, pane_total):
        args.extend([";", "split-window", "-d", "-h", "-c", str(current)])
        if shell_command is not None:
            args.append(shell_command)
    args.extend([";", "run-shell", layout_command])
    if dry_run.enabled():
        dry_run.print_command(args, cwd=current)
        return None
    raise SystemExit(_tmux_interactive(args, cwd=current, env=resolved_env))


def queue_shell_command_in_session(
    *,
    session_name: str,
    shell_command: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Queue a shell command in the first pane of a tmux session."""

    current = Path.cwd() if cwd is None else cwd.resolve()
    resolved_env = clone_env(env)
    # `^` and `{top-left}` avoid depending on base-index/pane-base-index.
    target = f"{session_name}:^.{{top-left}}"
    if dry_run.enabled():
        dry_run.print_command(
            ["tmux", "send-keys", "-t", target, shell_command, "C-m"],
            cwd=current,
        )
        return
    _require_tmux(
        ["tmux", "send-keys", "-t", target, shell_command, "C-m"],
        cwd=current,
        env=resolved_env,
    )


def queue_command_in_session(
    *,
    session_name: str,
    command: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Queue a command in the first pane of a tmux session."""

    queue_shell_command_in_session(
        session_name=session_name,
        shell_command=" ".join(shlex.quote(part) for part in command),
        cwd=cwd,
        env=env,
    )


def _focus_command(session_name: str, env: dict[str, str]) -> list[str]:
    """Return the tmux command that brings *session_name* to the foreground."""

    if env.get("TMUX"):
        return ["tmux", "switch-client", "-t", session_name]
    return ["tmux", "attach-session", "-t", session_name]


def session_exists(
    session_name: str,
    *,
    env: dict[str, str],
    cwd: Path | None = None,
) -> bool:
    """Return whether a tmux session named *session_name* is running."""

    current = Path.cwd() if cwd is None else cwd.resolve()
    # `=` forbids tmux's prefix/pattern fallback when no session has exactly this name.
    returncode, _stdout, _stderr = _tmux_capture(
        ["tmux", "has-session", "-t", f"={session_name}"],
        cwd=current,
        env=env,
    )
    return returncode == 0


def session_running(session_name: str, *, env: dict[str, str], cwd: Path | None = None) -> bool:
    """:func:`session_exists`, answering no when tmux is not installed."""

    if shutil.which("tmux", path=env.get("PATH")) is None:
        return False
    return session_exists(session_name, env=env, cwd=cwd)


def require_session_absent(
    *,
    session_name: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Exit when a tmux session named *session_name* is already running.

    Creating a second session under an existing name is what tmux rejects as a
    duplicate, so callers stop here — before doing any work — and point at the
    running session instead.  A dry run plans without consulting tmux.
    """

    if dry_run.enabled():
        return
    resolved_env = clone_env(env)
    if not session_exists(session_name, cwd=cwd, env=resolved_env):
        return
    focus = " ".join(_focus_command(session_name, resolved_env))
    print(
        f"error: tmux session '{session_name}' is already open; focus it with '{focus}'",
        file=sys.stderr,
    )
    raise SystemExit(1)


def focus_tmux_session(
    *,
    session_name: str,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> int:
    current = cwd.resolve()
    resolved_env = clone_env(env)
    command = _focus_command(session_name, resolved_env)
    if dry_run.enabled():
        dry_run.print_command(command, cwd=current)
        return 0
    return _tmux_interactive(command, cwd=current, env=resolved_env)


def kill_tmux_session(
    *,
    session_name: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> int:
    """Kill an existing tmux session."""

    current = Path.cwd() if cwd is None else cwd.resolve()
    resolved_env = clone_env(env)
    # `=` forces an exact session-name match.
    if dry_run.enabled():
        dry_run.print_command(["tmux", "kill-session", "-t", f"={session_name}"], cwd=current)
        return 0
    return _tmux_foreground(
        ["tmux", "kill-session", "-t", f"={session_name}"],
        cwd=current,
        env=resolved_env,
    )


def close_tmux_session(
    *,
    session_name: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Kill an existing tmux session and report success."""

    status = kill_tmux_session(session_name=session_name, cwd=cwd, env=env)
    if status != 0:
        # tmux has already said why.
        print(
            f"error: cannot close tmux session '{session_name}': "
            f"tmux kill-session failed with exit status {status}",
            file=sys.stderr,
        )
        raise SystemExit(status)
    dry_run.print_result(f"Closed session {session_name}")
