"""A fake ``tmux`` that logs every invocation, for tests that drive tmux sessions."""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from pathlib import Path

import pytest

FAKE_TMUX_SCRIPT = r"""#!/bin/bash
log="${TMUX_LOG:?TMUX_LOG must be set}"
echo "CMD: $*" >> "$log"

# Set _session to the running session that the -t option names, and fail if there
# is none.  Like real tmux, a target without a leading "=" also matches a prefix.
_find_session() {
  local arg prev="" name target=""
  _session=""
  for arg in "$@"; do
    [[ "$prev" == "-t" ]] && target="$arg"
    prev="$arg"
  done
  while IFS= read -r name; do
    if [[ "$name" == "${target#=}" || ( "$target" != =* && "$name" == "$target"* ) ]]; then
      _session="$name"
      return 0
    fi
  done < <(cat "$log.sessions" 2>/dev/null)
  return 1
}

# Split compound commands on ';' tokens and process each subcommand.
# When tmux.sh passes e.g.  new-session ... \; split-window ... \;
# run-shell ... \; select-pane ...  the ';' arguments separate distinct
# tmux subcommands within a single invocation.  We collect each group
# of arguments between ';' tokens and dispatch them with the same
# logic used for single-subcommand invocations.

_dispatch() {
  # $1 is the tmux subcommand, remaining args are its options.
  if [[ "$1" == "${TMUX_FAIL:-}" ]]; then
    echo tmux-out
    echo tmux-err >&2
    _status=3
    return
  fi
  case "$1" in
    new-session)
      # With -dP (detach + print), real tmux prints the session name
      # formatted by -F '#{session_name}'.  We return the -s argument.
      has_P=false
      session_name="0"
      prev=""
      for arg in "$@"; do
        case "$arg" in -dP|-Pd|-P) has_P=true ;; esac
        [[ "$prev" == "-s" ]] && session_name="$arg"
        prev="$arg"
      done
      if $has_P; then echo "$session_name"; fi
      # Record the session so has-session can report it as running, the way a
      # real tmux server keeps its sessions.
      echo "$session_name" >> "$log.sessions"
      ;;
    has-session)
      # Real tmux exits 0 when the session exists and non-zero otherwise.
      _find_session "$@" || _status=1
      ;;
    list-sessions)
      cat "$log.sessions" 2>/dev/null || _status=1
      ;;
    list-windows)
      printf '@0\n@1\n'
      ;;
    display-message)
      # Real tmux expands #{var} in the format argument.
      # We return the hard-coded value for the requested variable.
      for arg in "$@"; do
        case "$arg" in
          *window_id*)     echo "@0"; break ;;
          *pane_id*)       echo "%17"; break ;;
          *window_width*)  echo "200"; break ;;
          *window_height*) echo "50"; break ;;
        esac
      done
      ;;
    run-shell)
      # Real tmux executes the argument in a shell.  We do the same so
      # that tmux-apply-layout.sh can issue its own tmux select-layout.
      shift
      eval "$*"
      ;;
    send-keys)
      shift
      if [[ "${1:-}" == "-t" ]]; then
        shift 2
      fi
      command=""
      for arg in "$@"; do
        if [[ "$arg" == "C-m" ]]; then
          break
        fi
        command="$arg"
      done
      if [[ -n "$command" ]]; then
        ( eval "$command" ) >/dev/null 2>&1 &
      fi
      ;;
    kill-session)
      # Drop the session from the registry so a later open can recreate it.
      # Like real tmux, killing a session that is not running fails.
      if _find_session "$@"; then
        grep -vxF "$_session" "$log.sessions" > "$log.sessions.tmp" || true
        mv "$log.sessions.tmp" "$log.sessions"
      else
        echo "can't find session" >&2
        _status=1
      fi
      ;;
    split-window|select-layout|select-pane|switch-client|attach-session)
      # These subcommands only need to be logged; the mock accepts and exits 0.
      ;;
  esac
}

# Use a temp file to safely pass each subcommand group to _dispatch.
# Writing each group as null-delimited arguments avoids eval-expansion
# issues with special characters in command arguments.
#
# The files live in a private per-invocation directory so cleanup removes a
# known path (rm -rf "$_dispatch_dir") instead of globbing a shared
# world-writable directory.  A glob such as "$tmpdir/fake_tmux_$$".* forces the
# shell to scan every entry of $tmpdir; on a polluted /tmp (millions of stale
# files) each scan costs hundreds of milliseconds, which — multiplied across
# the ~8 tmux invocations per "agm open" — is what makes these e2e tests slow.
_dispatch_dir="$(mktemp -d)"
_dispatch_tmp="$_dispatch_dir/g"

# Build subcommand groups by splitting on ';' tokens.
group_idx=0
arg_idx=0
for arg in "$@"; do
  if [[ "$arg" == ";" ]]; then
    group_idx=$((group_idx + 1))
    arg_idx=0
  else
    printf '%s\0' "$arg" >> "$_dispatch_tmp.$group_idx"
    arg_idx=$((arg_idx + 1))
  fi
done

# Dispatch each subcommand group.
for i in $(seq 0 $group_idx); do
  if [[ -f "$_dispatch_tmp.$i" ]]; then
    # Read null-delimited args back into positional parameters.
    args=()
    while IFS= read -r -d '' arg; do
      args+=("$arg")
    done < "$_dispatch_tmp.$i"
    _dispatch "${args[@]}"
  fi
done

rm -rf "$_dispatch_dir"
exit "${_status:-0}"
"""


def install_fake_tmux(bin_dir: Path, log_path: Path, env: dict[str, str]) -> None:
    """Put a fake ``tmux`` on *PATH* that logs to *log_path*."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "tmux"
    fake.write_text(FAKE_TMUX_SCRIPT)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    env["PATH"] = str(bin_dir) + ":" + env["PATH"]
    env["TMUX_LOG"] = str(log_path)


def use_fake_tmux(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    running: Sequence[str] = (),
    failing: str | None = None,
) -> Path:
    """Put the fake ``tmux`` on this process's *PATH* and return its log.

    The sessions named in *running* already exist. The *failing* subcommand, if any,
    prints ``tmux-out`` and ``tmux-err`` to the respective streams and exits 3.
    """
    log_path = tmp_path / "tmux.log"
    fake_env = {"PATH": os.environ["PATH"]}
    install_fake_tmux(tmp_path / "bin", log_path, fake_env)
    if failing is not None:
        fake_env["TMUX_FAIL"] = failing
    for name, value in fake_env.items():
        monkeypatch.setenv(name, value)
    Path(f"{log_path}.sessions").write_text("".join(f"{name}\n" for name in running))
    return log_path


def running_tmux_sessions(log_path: Path) -> list[str]:
    """Return the names of the sessions that the fake ``tmux`` logging to *log_path* keeps."""
    return Path(f"{log_path}.sessions").read_text().splitlines()


def logged_tmux_commands(log_path: Path) -> list[str]:
    """Return the logged tmux argument lines, without the ``CMD: `` prefix; none without a log."""
    if not log_path.exists():
        return []
    return [line.removeprefix("CMD: ") for line in log_path.read_text().splitlines()]
