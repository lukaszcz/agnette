"""End-to-end tests that exercise commands through the ``agm`` CLI.

These tests create real git repos, invoke the checkout's ``agm`` command-line
entry point, and verify the resulting filesystem and git state.

The suite stages a temporary entry point using the test interpreter and this
checkout's source (see the ``_agm_install`` session fixture), without installing
dependencies or consulting a package cache. It runs with a fake ``HOME`` so no
real user files are touched.
Test setup uses only raw git/filesystem operations, never other scripts from
this repository.
"""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple, TypedDict, cast

import pytest

from agnette.agm.project.workspace_shell import workspace_shell_dir
from agnette.packages.record import write_record
from tests import _agm_zygote, _zygote
from tests._agl_helpers import (
    write_file_program,
    write_sandbox_home,
    write_transparent_sandbox_shims,
)
from tests._command_coverage import EVIDENCE_FD_ENV, dry_run_commands, invocation_evidence
from tests._dry_run_helpers import unplanned_lines
from tests._external_agent_clis import EXTERNAL_AGENT_CLIS
from tests._git_helpers import clone_with_fork_remote
from tests._help_helpers import assert_lists_execution_options, execution_options_is_last
from tests._http_helpers import loopback_server
from tests._package_helpers import write_installed_package, write_python_package
from tests._proc_helpers import wait_for_path, wait_until
from tests._timeouts import DEADLOCK_TIMEOUT, OUTLIVES_DEADLOCK
from tests.conftest import ProgramGuard


def _workspace_shell_path(env: dict[str, str], session_name: str) -> Path:
    """Return the per-session wrapper path the real agm writes under *env*.

    As ``agnette.agm.project.workspace_shell.workspace_shell_dir``, but resolves
    ``XDG_CACHE_HOME``/``HOME`` against *env* (the checkout CLI runs with
    this env), not the test process environment.
    """
    xdg = env.get("XDG_CACHE_HOME")
    if xdg:
        base = Path(xdg)
    else:
        base = Path(env["HOME"]) / ".cache"
    return base / "agm" / "shell" / workspace_shell_dir(session_name).name / "shell"


# A fake ``tmux`` binary used by tests for agm open, tmux.sh and
# tmux-apply-layout.sh.  It logs every invocation and returns canned
# responses so that the calling zsh scripts can complete without a real
# tmux server.
#
# Real tmux subcommands emulated and their actual behaviour:
#
#   new-session [-d] [-P] [-F FMT] [-c DIR] [-s NAME] [-e K=V …]
#     Creates a new session.  With -dP the real tmux creates the session
#     detached and prints the session info formatted by -F.  Our mock
#     prints the NAME supplied via -s (or "0" as default) — matching the
#     format string '#{session_name}' used by tmux.sh.
#
#   display-message -p [-t TARGET] FORMAT
#     Real tmux expands format variables and prints the result.  Our mock
#     returns hard-coded values for the three variables the scripts query:
#       #{window_id}     → @0   (tmux window-id format: @ + integer)
#       #{window_width}  → 200  (columns)
#       #{window_height} → 50   (rows)
#
#   split-window [-d] [-h|-v] [-t TARGET] [-c DIR]
#     Splits a pane.  The mock logs and exits 0.
#
#   select-layout [-t WINDOW] LAYOUT_STRING
#     Applies a custom layout string.  The mock logs and exits 0.
#
#   select-pane [-t TARGET]
#     Selects a pane.  The mock logs and exits 0.
#
#   switch-client [-t TARGET]
#     Switches the current client to another session.  The mock logs
#     and exits 0.
#
#   attach-session [-t TARGET]
#     Attaches the current client to another session. The mock logs and
#     exits 0.
#
#   send-keys [-t TARGET] KEYS... [C-m]
#     Sends keystrokes to a pane. The mock executes the command
#     asynchronously when Enter is present so tests can verify that setup
#     work is queued into the new session rather than run inline.
#
#   run-shell COMMAND
#     Real tmux executes COMMAND in a shell.  The mock also executes the
#     command so that tmux-apply-layout.sh (invoked via run-shell by
#     tmux.sh in non-detached mode) issues its own select-layout call
#     which is then captured in the log.
#
# Compound commands: when tmux.sh passes a compound command with ';'
# separators (non-detached path), the mock receives them as a single
# invocation.  It splits the argument list on ';' tokens and processes
# each subcommand individually, so that embedded run-shell commands are
# executed just like in the detached path.
_FAKE_TMUX_SCRIPT = r"""#!/bin/bash
log="${TMUX_LOG:?TMUX_LOG must be set}"
echo "CMD: $*" >> "$log"

# Split compound commands on ';' tokens and process each subcommand.
# When tmux.sh passes e.g.  new-session ... \; split-window ... \;
# run-shell ... \; select-pane ...  the ';' arguments separate distinct
# tmux subcommands within a single invocation.  We collect each group
# of arguments between ';' tokens and dispatch them with the same
# logic used for single-subcommand invocations.

_dispatch() {
  # $1 is the tmux subcommand, remaining args are its options.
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
      # The target may be given in tmux's exact-match form ("=name").
      target=""
      prev=""
      for arg in "$@"; do
        [[ "$prev" == "-t" ]] && target="${arg#=}"
        prev="$arg"
      done
      if ! grep -qxF "$target" "$log.sessions" 2>/dev/null; then
        _status=1
      fi
      ;;
    display-message)
      # Real tmux expands #{var} in the format argument.
      # We return the hard-coded value for the requested variable.
      for arg in "$@"; do
        case "$arg" in
          *window_id*)     echo "@0"; break ;;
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
      target=""
      prev=""
      for arg in "$@"; do
        [[ "$prev" == "-t" ]] && target="${arg#=}"
        prev="$arg"
      done
      if ! grep -qxF "$target" "$log.sessions" 2>/dev/null; then
        echo "can't find session: $target" >&2
        _status=1
      fi
      if [[ -f "$log.sessions" ]]; then
        grep -vxF "$target" "$log.sessions" > "$log.sessions.tmp" || true
        mv "$log.sessions.tmp" "$log.sessions"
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


class _SrtNetworkSettings(TypedDict):
    allowedDomains: list[str]
    deniedDomains: list[str]


class _SrtFilesystemSettings(TypedDict):
    denyRead: list[str]
    allowWrite: list[str]
    denyWrite: list[str]


class _SrtSettings(TypedDict, total=False):
    network: _SrtNetworkSettings
    filesystem: _SrtFilesystemSettings
    ignoreViolations: dict[str, list[str]]
    allowPty: bool
    enableWeakerNestedSandbox: bool


def _network_settings(*allowed_domains: str) -> _SrtNetworkSettings:
    return {"allowedDomains": list(allowed_domains), "deniedDomains": []}


def _filesystem_settings(*allow_write: str) -> _SrtFilesystemSettings:
    return {"denyRead": [], "allowWrite": list(allow_write), "denyWrite": []}


def _settings(
    *,
    network: _SrtNetworkSettings | None = None,
    filesystem: _SrtFilesystemSettings | None = None,
    ignore_violations: dict[str, list[str]] | None = None,
    allow_pty: bool | None = None,
    enable_weaker_nested_sandbox: bool | None = None,
) -> _SrtSettings:
    settings: _SrtSettings = {
        "network": network or _network_settings(),
        "filesystem": filesystem or _filesystem_settings(),
    }
    if ignore_violations is not None:
        settings["ignoreViolations"] = ignore_violations
    if allow_pty is not None:
        settings["allowPty"] = allow_pty
    if enable_weaker_nested_sandbox is not None:
        settings["enableWeakerNestedSandbox"] = enable_weaker_nested_sandbox
    return settings


def _install_fake_command(
    directory: Path,
    env: dict[str, str],
    *,
    command_name: str,
    script: str,
) -> Path:
    """Create a fake command binary that runs the provided shell script."""

    directory.mkdir(parents=True, exist_ok=True)
    command = directory / command_name
    command.write_text("#!/bin/bash\n" + script)
    command.chmod(command.stat().st_mode | stat.S_IEXEC)
    env["PATH"] = str(directory) + ":" + env["PATH"]
    return command


# ---------------------------------------------------------------------------
# Isolated entry point for the current repo's ``agm`` CLI
# ---------------------------------------------------------------------------

# Populated once per session (per xdist worker) by the ``_agm_install`` fixture.
# Keys: ``"bin_dir"`` (the temporary ``bin/`` directory), ``"bin"`` (the staged
# ``agm`` executable) and ``"guard_dir"`` (the guard-shim directory).  Tests
# invoke ``"bin"`` directly, so AgM resolves this temporary install prefix.
_AGM_INSTALL: dict[str, Path] = {}

# The preforking launcher this worker's invocations go through, or ``None``
# when ``AGM_TEST_NO_ZYGOTE`` asked for a cold process per invocation.
_AGM_LAUNCHER: _agm_zygote.Zygote | None = None

# The developer's pristine PATH captured at module import (before any test
# fixture mutates ``os.environ``).  ``_agm_env`` uses this to distinguish
# test-prepended directories (tmp dirs not in the original PATH) from the
# original system PATH, so the guard-shim directory can be placed *before*
# the original PATH — shadowing real ``claude``/``codex``/``srt``/… binaries
# that live on the developer's PATH.
_ORIGINAL_PATH: str = os.environ.get("PATH", "")

# The ``_agm_install`` fixture places a hard-failing shim for each of
# ``EXTERNAL_AGENT_CLIS`` in the guard directory (which ``_agm_env`` prepends to
# PATH).  A test that needs one of these installs a *fake* by prepending its own
# tmp dir to PATH first, which shadows the shim; a test that forgets to install a
# fake hits the shim and fails loudly instead of silently calling a real agent.


@pytest.fixture(scope="session", autouse=True)
def _agm_install(
    tmp_path_factory: pytest.TempPathFactory, isolated_compiler_cache: None
) -> Iterator[None]:
    """Stage a checkout CLI using the interpreter already running the tests.

    The temporary prefix preserves executable-based config discovery. Python's
    isolated mode excludes ambient PYTHONPATH and user packages; the explicit
    source path selects this checkout, while dependencies come from the test
    environment. No second Python installation, build backend or cached wheels
    are required.

    The staged entry point is what a command is *named* by, and a test that
    spawns it by hand still starts a cold interpreter. Invocations made through
    :func:`run_agm` go to the session's zygote instead — see
    :mod:`tests._agm_zygote` — which runs them from a process that has already
    imported AgM.
    """
    global _AGM_LAUNCHER
    repo_root = Path(__file__).resolve().parents[1]
    prefix = tmp_path_factory.mktemp("agm-install")
    bin_dir = prefix / "bin"
    bin_dir.mkdir()
    agm_bin = bin_dir / "agm"
    agm_bin.write_text(
        "#!/bin/sh\n"
        f"'''exec' {shlex.quote(sys.executable)} -I \"$0\" \"$@\"\n"
        "' '''\n"
        "import sys\n"
        f"sys.path[:0] = [{str(repo_root / 'src')!r}, {str(repo_root)!r}]\n"
        "from tests._command_coverage import install_dispatch_observer\n"
        f"sys.path.remove({str(repo_root)!r})\n"
        "install_dispatch_observer()\n"
        "from agnette.agm.cli import main\n"
        "sys.exit(main())\n",
        encoding="utf-8",
    )
    agm_bin.chmod(agm_bin.stat().st_mode | stat.S_IEXEC)
    # Install hard-failing guard shims for every external agent/sandbox CLI in
    # a dedicated directory.  ``_agm_env`` places this guard dir AFTER the test's
    # own fake-CLI dirs and the staged ``bin/`` but BEFORE the rest of PATH, so:
    #   - a test-installed fake (prepended first) shadows the guard shim → the
    #     fake is used (intended);
    #   - a bare ``agm`` that AgM itself spawns (the tmux ``agm workspace
    #     setup`` command, ``agm config env`` in a generated workspace rc)
    #     resolves to the staged ``agm``, never a developer's global install;
    #   - a forgotten fake resolves to the guard shim, which fails loudly
    #     instead of falling through to a *real* ``claude``/``codex``/``srt``/…
    #     elsewhere on PATH.
    guard_dir = tmp_path_factory.mktemp("agm-agent-guard")
    for cli in EXTERNAL_AGENT_CLIS:
        shim = guard_dir / cli
        shim.write_text(
            "#!/bin/bash\n"
            f'echo "agm e2e guard: {cli} is not faked in this test; refusing to '
            'invoke a real external agent CLI." >&2\n'
            "exit 127\n",
            encoding="utf-8",
        )
        shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    _AGM_INSTALL["bin_dir"] = bin_dir
    _AGM_INSTALL["bin"] = agm_bin
    _AGM_INSTALL["guard_dir"] = guard_dir

    if os.environ.get(_agm_zygote.DISABLE_ENV):
        yield
        return
    _AGM_LAUNCHER = _agm_zygote.start(
        repo_root / "src", tmp_path_factory.mktemp("agm-zygote-log") / "stderr.txt"
    )
    try:
        yield
    finally:
        _AGM_LAUNCHER.close()
        _AGM_LAUNCHER = None


def _agm_argv(args: list[str]) -> list[str]:
    """Build an argv list invoking the staged checkout CLI."""
    return [str(_AGM_INSTALL["bin"]), *args]


def _agm_env(env: dict[str, str]) -> dict[str, str]:
    """Return *env* with PATH ordered so real external agent CLIs are unreachable.

    The final PATH is::

        <test-prepended dirs> : <staged bin> : <guard shim dir> : <original PATH>

    where ``<original PATH>`` is the developer's pristine PATH
    (``_ORIGINAL_PATH``) minus the staged bin and guard dir.  Test-prepended
    directories (tmp dirs not present in the pristine PATH) are kept first so
    test-installed fakes shadow everything.  Ordering guarantees:

    - A bare ``agm`` resolves to the checkout entry point (in the temporary
      ``bin/``), so a command AgM spawns for itself can never reach a
      developer's global install.  Which prefix AgM resolves for *itself* is
      independent of PATH: it comes from the path the binary was invoked
      through (see :func:`_install_agm_at_prefix`).
    - A test-installed fake (in a prepended dir) shadows both the entry point and the
      guard shims for that CLI, so the genuine fake is used.
    - A *forgotten* fake resolves to the guard shim (placed ahead of the
      original PATH), which fails loudly instead of silently invoking a real
      ``claude``/``codex``/``opencode``/``pi``/``srt`` from the original PATH.
    """
    out = dict(env)
    guard = str(_AGM_INSTALL["guard_dir"])
    bin_dir = str(_AGM_INSTALL["bin_dir"])
    original_set = {e for e in _ORIGINAL_PATH.split(":") if e}
    raw = out.get("PATH", "")
    all_entries = [e for e in raw.split(":") if e and e != bin_dir and e != guard]
    test_entries = [e for e in all_entries if e not in original_set]
    orig_entries = [e for e in all_entries if e in original_set]
    out["PATH"] = ":".join([*test_entries, bin_dir, guard, *orig_entries])
    return out


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


def run_agm(
    args: list[str],
    *,
    env: dict[str, str],
    cwd: str | Path | None = None,
    check: bool = True,
    input: str | None = None,
    executable: Path | None = None,
    cold: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run an ``agm`` CLI command as a separate process, named by the checkout entry point.

    Pass *executable* — see :func:`_install_agm_at_prefix` — to invoke that same
    binary through another prefix's entry point, which is what selects the
    install prefix AgM resolves for itself.

    The process comes from the session's preforking launcher when there is one
    (:mod:`tests._agm_zygote`). Pass ``cold=True`` to exercise interpreter startup,
    including import-path isolation, rather than inheriting preloaded modules.

    Every invocation is recorded for the e2e command-coverage gate (see
    :mod:`tests._command_coverage`), which is why this must stay the single way
    e2e tests reach the binary.
    """
    argv = _agm_argv(args) if executable is None else [str(executable), *args]
    full_env = _agm_env(env)
    with invocation_evidence() as evidence:
        if cold or _AGM_LAUNCHER is None:
            full_env[EVIDENCE_FD_ENV] = str(evidence.fileno())
            # Files avoid waiting for descendants that inherit pipe write ends.
            with tempfile.TemporaryFile("w+") as out, tempfile.TemporaryFile("w+") as err:
                with subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE if input is not None else None,
                    stdout=out,
                    stderr=err,
                    text=True,
                    env=full_env,
                    cwd=cwd,
                    pass_fds=(evidence.fileno(),),
                    start_new_session=True,
                ) as child:
                    try:
                        child.communicate(input, timeout=DEADLOCK_TIMEOUT)
                    except subprocess.TimeoutExpired:
                        _zygote.kill_process_tree(child.pid)
                        child.communicate()
                        out.seek(0)
                        err.seek(0)
                        raise subprocess.TimeoutExpired(
                            argv, DEADLOCK_TIMEOUT, out.read(), err.read()
                        ) from None
                out.seek(0)
                err.seek(0)
                completed = subprocess.CompletedProcess(
                    argv, child.returncode, out.read(), err.read()
                )
        else:
            working_dir = str(cwd) if cwd is not None else os.getcwd()
            completed = _AGM_LAUNCHER.run(
                argv, full_env, working_dir, input, dispatch_fd=evidence.fileno()
            )
        if check:
            completed.check_returncode()
        return completed


def _install_agm_at_prefix(prefix: Path) -> Path:
    """Link the staged ``agm`` into *prefix*'s ``bin/`` and return that path.

    This mirrors how a tool installer places an entry point: a link in the
    prefix's ``bin`` directory pointing at the real console script elsewhere.
    Invoking the returned path makes *prefix* the resolved install prefix, so a
    test can populate ``<prefix>/.agm`` and have AgM read it.
    """
    bin_dir = prefix / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    entry_point = bin_dir / "agm"
    entry_point.symlink_to(_AGM_INSTALL["bin"])
    return entry_point


def _git(
    *args: str,
    cwd: str | Path,
    env: dict[str, str],
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a git command."""
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        check=check,
    )


def make_bare_repo(path: Path, env: dict[str, str], *, initial_branch: str = "main") -> Path:
    """Create a bare git repo with an initial commit on *initial_branch*."""
    tmp = path.parent / f"_tmpinit_{path.name}"
    tmp.mkdir(parents=True)
    _git("init", "-b", initial_branch, cwd=str(tmp), env=env)
    (tmp / "README.md").write_text("initial\n")
    _git("add", "README.md", cwd=str(tmp), env=env)
    _git("commit", "-m", "initial commit", cwd=str(tmp), env=env)
    path.mkdir(parents=True, exist_ok=True)
    _git("clone", "--bare", str(tmp), str(path), cwd=str(path.parent), env=env)
    shutil.rmtree(tmp)
    return path


def make_working_repo(path: Path, bare: Path, env: dict[str, str]) -> Path:
    """Clone *bare* into *path*."""
    _git("clone", str(bare), str(path), cwd=str(path.parent), env=env)
    return path


def _push_branch(
    work: Path,
    bare: Path,
    branch: str,
    filename: str,
    env: dict[str, str],
) -> None:
    """Create a branch with a file, push it, then go back to main."""
    _git("checkout", "-b", branch, cwd=str(work), env=env)
    (work / filename).write_text(filename)
    _git("add", ".", cwd=str(work), env=env)
    _git("commit", "-m", f"add {filename}", cwd=str(work), env=env)
    _git("push", "-u", "origin", branch, cwd=str(work), env=env)
    _git("checkout", "main", cwd=str(work), env=env)


def _install_fake_tmux(bin_dir: Path, log_path: Path, env: dict[str, str]) -> None:
    """Put a fake ``tmux`` on *PATH* that logs to *log_path*."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "tmux"
    fake.write_text(_FAKE_TMUX_SCRIPT)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    env["PATH"] = str(bin_dir) + ":" + env["PATH"]
    env["TMUX_LOG"] = str(log_path)


def _assert_pid_gone(pid: int) -> None:
    # Process killing is asynchronous: the kernel may need a moment to reap the child.
    deadline = time.monotonic() + DEADLOCK_TIMEOUT
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.025)
    # Fail on the observed leak; emergency cleanup cannot turn it into a pass.
    try:
        pytest.fail(f"Process {pid} survived CLI cleanup")
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _interrupt_agm_process(process: subprocess.Popen[str], *, child_pid: int) -> None:
    os.kill(process.pid, signal.SIGINT)
    stdout, stderr = process.communicate(timeout=DEADLOCK_TIMEOUT)

    assert process.returncode == 130
    assert "Interrupted" in stderr
    assert "Interrupted" not in stdout
    assert "Traceback" not in stderr
    _assert_pid_gone(child_pid)


def _make_project(
    tmp_path: Path,
    bare: Path,
    env: dict[str, str],
    name: str = "proj",
) -> Path:
    """Create a standard agm project layout with repo/ cloned from *bare*."""
    project = tmp_path / name
    project.mkdir()
    for d in ("worktrees", "deps", "config", "notes"):
        (project / d).mkdir()
    make_working_repo(project / "repo", bare, env)
    return project


def _make_workspace_project(
    tmp_path: Path,
    env: dict[str, str],
    name: str = "proj",
) -> Path:
    bare = make_bare_repo(tmp_path / f"{name}-origin.git", env)
    return _make_project(tmp_path, bare, env, name=name)


def _srt_settings(result: subprocess.CompletedProcess[str]) -> _SrtSettings:
    """Extract the JSON settings dict from fake srt stdout."""
    for line in result.stdout.splitlines():
        if line.startswith("SETTINGS:"):
            raw: object = json.loads(line[len("SETTINGS:") :])
            if not isinstance(raw, dict):
                raise ValueError(f"Expected JSON object in srt output:\n{result.stdout}")
            return cast(_SrtSettings, raw)
    raise ValueError(f"No SETTINGS line in srt output:\n{result.stdout}")


def _srt_command(result: subprocess.CompletedProcess[str]) -> str:
    """Extract the forwarded command string from fake srt stdout."""
    for line in result.stdout.splitlines():
        if line.startswith("COMMAND:"):
            return line[len("COMMAND:") :]
    return ""


def _systemd_run_command(result: subprocess.CompletedProcess[str]) -> str:
    """Extract the forwarded systemd-run argument string from stdout."""
    for line in result.stdout.splitlines():
        if line.startswith("SYSTEMD_RUN:"):
            return line[len("SYSTEMD_RUN:") :]
    return ""


def _assert_systemd_run_command(
    result: subprocess.CompletedProcess[str],
    *,
    memory_limit: str | None,
    swap_limit: str | None,
    inner_command: str,
) -> None:
    command = _systemd_run_command(result)
    assert re.search(r"--user --scope -q ", command), command
    if memory_limit is None:
        assert "MemoryMax=" not in command, command
    else:
        assert re.search(rf"-p MemoryMax={re.escape(memory_limit)} ", command), command
    if swap_limit is None:
        assert "MemorySwapMax=" not in command, command
    else:
        assert re.search(rf"-p MemorySwapMax={re.escape(swap_limit)} ", command), command
    assert "-p Delegate=yes " in command, command
    assert re.search(r"--unit agm-run-[0-9a-f]+\.scope -- bash -c ", command), command
    assert 'mkdir -p "${CG}/init"' in command, command
    assert 'echo $$ > "${CG}/init/cgroup.procs"' in command, command
    assert 'echo "+memory" > "${CG}/cgroup.subtree_control"' in command, command
    assert 'export SANDBOX_CGROUP="$CG"' in command, command
    assert command.endswith(f" -- {inner_command}"), command


# ── agm config cp ───────────────────────────────────────────────────────────


class TestCpConfig:
    """agm config cp: copy configuration files."""

    @pytest.mark.parametrize("embedded", [False, True], ids=["split", "embedded"])
    def test_nested_branch_cwd_copies_workspace_over_shared_config(
        self, tmp_path: Path, env: dict[str, str], embedded: bool
    ) -> None:
        if embedded:
            bare = make_bare_repo(tmp_path / "origin.git", env)
            repo = make_working_repo(tmp_path / "proj", bare, env)
            project = repo / ".agm"
        else:
            project = _make_workspace_project(tmp_path, env)
            repo = project / "repo"
        config = project / "config"
        config.mkdir(parents=True, exist_ok=True)
        worktree = project / "worktrees" / "feat/copy"
        run_agm(["wt", "new", "feat/copy"], env=env, cwd=repo)
        nested = worktree / "src" / "nested"
        nested.mkdir(parents=True)
        workspace_config = config / "worktrees" / "feat" / "copy"
        workspace_config.mkdir(parents=True, exist_ok=True)
        layers = {
            config / ".env": "VALUE=shared\nSHARED_ONLY=shared\nCHAIN=root\n",
            config / ".env.local": (
                "VALUE=shared-local\nBRANCH_WINS=shared-local\n"
                "SHARED_LOCAL_ONLY=shared-local\nCHAIN=${CHAIN}-shared-local\n"
            ),
            workspace_config / ".env": (
                "VALUE=branch\nBRANCH_WINS=branch\nBRANCH_ONLY=branch\nCHAIN=${CHAIN}-branch\n"
            ),
            workspace_config / ".env.local": (
                "VALUE=branch-local\nBRANCH_LOCAL_ONLY=branch-local\nCHAIN=${CHAIN}-branch-local\n"
            ),
            config / ".mcp.json": '{"scope":"shared"}\n',
            workspace_config / ".mcp.json": '{"scope":"branch"}\n',
            config / ".pi" / "settings.json": '{"scope":"shared"}\n',
            config / ".pi" / "shared.txt": "shared\n",
            workspace_config / ".pi" / "settings.json": '{"scope":"branch"}\n',
            workspace_config / ".pi" / "branch.txt": "branch\n",
            config / "not-dot.txt": "not copied\n",
            config / "worktrees" / "feat" / "other" / ".mcp.json": '{"scope":"other"}\n',
        }
        for path, content in layers.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        _git("init", "-b", "main", cwd=config, env=env)
        _git("add", ".", cwd=config, env=env)
        _git("commit", "-m", "config layers", cwd=config, env=env)
        config_head = _git("rev-parse", "HEAD", cwd=config, env=env).stdout
        (nested / ".mcp.json").write_text('{"scope":"cwd"}\n', encoding="utf-8")
        target = nested / "target"
        target.mkdir()
        (target / ".env.local").write_text("VALUE=stale\n", encoding="utf-8")
        env.pop("PROJ_DIR", None)
        env.pop("REPO_DIR", None)

        run_agm(["config", "copy", "target"], env=env, cwd=nested)

        expected = {
            "VALUE": "branch-local",
            "SHARED_ONLY": "shared",
            "SHARED_LOCAL_ONLY": "shared-local",
            "BRANCH_WINS": "branch",
            "BRANCH_ONLY": "branch",
            "BRANCH_LOCAL_ONLY": "branch-local",
            "CHAIN": "root-shared-local-branch-branch-local",
        }
        # Consume the copied dotenv files as a shell would, not their serialization.
        copied_env = subprocess.run(
            [
                "bash",
                "-c",
                "set -a; source .env; source .env.local; "
                + "; ".join(f'printf "%s=%s\\n" {key} "${{{key}}}"' for key in expected),
            ],
            cwd=target,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert dict(line.split("=", 1) for line in copied_env.stdout.splitlines()) == expected
        assert (target / ".env").read_text() == layers[config / ".env"]
        assert json.loads((target / ".mcp.json").read_text()) == {"scope": "branch"}
        assert json.loads((target / ".pi" / "settings.json").read_text()) == {"scope": "branch"}
        assert (target / ".pi" / "shared.txt").read_text() == "shared\n"
        assert (target / ".pi" / "branch.txt").read_text() == "branch\n"
        assert not (target / ".git").exists()
        assert not (target / "not-dot.txt").exists()
        assert not (target / "feat").exists()
        assert {path: path.read_text() for path in layers} == layers
        assert _git("rev-parse", "HEAD", cwd=config, env=env).stdout == config_head
        assert _git("status", "--porcelain", cwd=config, env=env).stdout == ""

    def test_ignores_files_from_current_dir(self, tmp_path: Path, env: dict[str, str]) -> None:
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / ".env").write_text("FROM_CONFIG=1")

        src = project / "repo"
        (src / ".env").write_text("FROM_CWD=1")
        (src / ".claude").mkdir()
        (src / ".claude" / "settings.json").write_text('{"cwd":true}')

        dest = tmp_path / "dest"
        dest.mkdir()

        run_agm(["config", "cp", str(dest)], env=env, cwd=str(src))

        assert (dest / ".env").read_text() == "FROM_CONFIG=1"
        assert not (dest / ".claude").exists()

    def test_copies_files_from_project_config_dir(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / ".env").write_text("FROM_CONFIG=1")

        dest = tmp_path / "dest"
        dest.mkdir()

        # Run from project/repo → project_dir() returns project/
        run_agm(["config", "cp", str(dest)], env=env, cwd=str(project / "repo"))

        assert (dest / ".env").read_text() == "FROM_CONFIG=1"

    def test_d_option_is_rejected(self, tmp_path: Path, env: dict[str, str]) -> None:
        custom = tmp_path / "custom"
        custom.mkdir()
        (custom / "config").mkdir()
        (custom / "config" / ".env").write_text("CUSTOM=1")

        src = tmp_path / "src"
        src.mkdir()
        dest = tmp_path / "dest"
        dest.mkdir()

        result = run_agm(
            ["config", "cp", "-d", str(custom), str(dest)],
            env=env,
            cwd=str(src),
            check=False,
        )
        assert result.returncode != 0

    def test_auto_detects_project_from_worktrees_subdir(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / ".env").write_text("FROM_WT=1")

        wt = project / "worktrees" / "feat-x"
        wt.mkdir()
        dest = tmp_path / "dest"
        dest.mkdir()

        run_agm(["config", "cp", str(dest)], env=env, cwd=str(wt))

        assert (dest / ".env").read_text() == "FROM_WT=1"

    def test_uses_proj_dir_from_custom_git_worktree_path(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        (project / "config" / ".env").write_text("FROM_CUSTOM_WT=1")

        custom_worktrees = tmp_path / "custom-worktrees"
        custom_worktrees.mkdir()
        run_agm(
            ["wt", "new", "-d", str(custom_worktrees), "feat/custom-copy"],
            env=env,
            cwd=str(project / "repo"),
        )

        wt = custom_worktrees / "feat/custom-copy"
        dest = tmp_path / "dest"
        dest.mkdir()

        env["PROJ_DIR"] = str(project)

        run_agm(["config", "cp", str(dest)], env=env, cwd=str(wt))

        assert (dest / ".env").read_text() == "FROM_CUSTOM_WT=1"

    def test_auto_detects_embedded_project_from_its_worktrees_subdir(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = make_working_repo(tmp_path / "proj", bare, env)
        (project / ".agm" / "config").mkdir(parents=True)
        (project / ".agm" / "config" / ".env").write_text("FROM_EMBEDDED=1")

        wt = project / ".agm" / "worktrees" / "feat-x"
        wt.mkdir(parents=True)
        dest = tmp_path / "dest"
        dest.mkdir()

        run_agm(["config", "cp", str(dest)], env=env, cwd=str(wt))

        assert (dest / ".env").read_text() == "FROM_EMBEDDED=1"

    def test_auto_detects_embedded_project_from_repo_subdir(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = make_working_repo(tmp_path / "proj", bare, env)
        src = project / "src"
        src.mkdir()
        (project / ".agm" / "config").mkdir(parents=True)
        (project / ".agm" / "config" / ".env").write_text("FROM_EMBEDDED_SUBDIR=1")

        dest = tmp_path / "dest"
        dest.mkdir()

        run_agm(["config", "cp", str(dest)], env=env, cwd=str(src))

        assert (dest / ".env").read_text() == "FROM_EMBEDDED_SUBDIR=1"

    def test_auto_detects_project_from_project_root(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / ".env").write_text("FROM_ROOT=1")

        dest = tmp_path / "dest"
        dest.mkdir()

        run_agm(["config", "cp", str(dest)], env=env, cwd=str(project))

        assert (dest / ".env").read_text() == "FROM_ROOT=1"

    def test_invalid_project_layout_is_rejected(self, tmp_path: Path, env: dict[str, str]) -> None:
        src = tmp_path / "src"
        src.mkdir()
        dest = tmp_path / "dest"
        dest.mkdir()

        result = run_agm(["config", "cp", str(dest)], env=env, cwd=str(src), check=False)

        assert result.returncode != 0
        assert "project" in result.stderr.lower()

    def test_requires_dirname_argument(self, tmp_path: Path, env: dict[str, str]) -> None:
        src = tmp_path / "src"
        src.mkdir()

        result = run_agm(["config", "cp"], env=env, cwd=str(src), check=False)
        assert result.returncode != 0
        assert "usage" in result.stderr.lower()

    def test_relative_dirname_resolved_to_cwd(self, tmp_path: Path, env: dict[str, str]) -> None:
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / ".env").write_text("REL=1")

        src = project / "repo"
        (src / "target").mkdir()

        run_agm(["config", "cp", "target"], env=env, cwd=str(src))

        assert (src / "target" / ".env").read_text() == "REL=1"

    def test_copies_all_recognized_file_types(self, tmp_path: Path, env: dict[str, str]) -> None:
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)

        src = project / "repo"
        dest = tmp_path / "dest"
        dest.mkdir()

        files = [
            ".setup.sh",
            ".env",
            ".env.local",
            ".mcp.json",
            ".agents",
            ".opencode",
            ".codex",
            ".pi",
        ]
        for f in files:
            (config / f).write_text(f"content of {f}")

        run_agm(["config", "cp", str(dest)], env=env, cwd=str(src))

        for f in files:
            assert (dest / f).read_text() == f"content of {f}"

    def test_config_copy_long_alias(self, tmp_path: Path, env: dict[str, str]) -> None:
        """The 'config copy' alias works identically to 'config cp'."""
        project = _make_workspace_project(tmp_path, env)
        (project / "config" / ".env").write_text("ALIAS=1")

        src = project / "repo"
        dest = tmp_path / "dest"
        dest.mkdir()

        run_agm(["config", "copy", str(dest)], env=env, cwd=str(src))

        assert (dest / ".env").read_text() == "ALIAS=1"


# ── agm config env ──────────────────────────────────────────────────────────


class TestConfigEnv:
    """agm config env: print shell statements for current workspace config."""

    def test_a_failing_env_script_is_named(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Regression: a script that failed without output made the command exit silently."""
        project = _make_workspace_project(tmp_path, env)
        (project / "config" / "env.sh").write_text("false\n", encoding="utf-8")

        result = run_agm(["config", "env"], env=env, cwd=str(project), check=False)

        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr.startswith("error: cannot source config/env.sh")

    def test_a_dotenv_line_that_is_not_a_statement_is_located(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        (project / "config" / ".env").write_text("VALUE=1\nnot a statement\n", encoding="utf-8")

        result = run_agm(["config", "env"], env=env, cwd=str(project))

        assert "export VALUE=1" in result.stdout
        assert result.stderr.startswith("warning: config/.env:2:")

    def test_eval_refreshes_current_shell_from_project_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        repo_dir = project / "repo"
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / ".env").write_text("VALUE=dotenv\n", encoding="utf-8")
        (config / ".env.local").write_text("VALUE=local\n", encoding="utf-8")
        (config / "env.sh").write_text(
            'export VALUE="$VALUE-env-sh"\nunset REMOVE_ME\n',
            encoding="utf-8",
        )
        env["REMOVE_ME"] = "remove"

        result = subprocess.run(
            [
                "bash",
                "-c",
                (
                    f'eval "$({shlex.quote(str(_AGM_INSTALL["bin"]))} config env)"; '
                    'printf "VALUE=%s\\nPROJ_DIR=%s\\nREPO_DIR=%s\\nREMOVE_ME=%s\\n" '
                    '"$VALUE" "$PROJ_DIR" "$REPO_DIR" "${REMOVE_ME-unset}"'
                ),
            ],
            capture_output=True,
            text=True,
            env=_agm_env(env),
            cwd=project,
            check=True,
        )

        assert result.stdout.splitlines() == [
            "VALUE=local-env-sh",
            f"PROJ_DIR={project}",
            f"REPO_DIR={repo_dir}",
            "REMOVE_ME=unset",
        ]

    def test_eval_refreshes_current_shell_from_workspace_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        config = project / "config"
        (config / ".env").write_text("VALUE=project\n", encoding="utf-8")
        workspace_config = config / "worktrees" / "feat" / "env"
        workspace_config.mkdir(parents=True)
        (workspace_config / ".env").write_text("VALUE=branch\n", encoding="utf-8")
        (workspace_config / "env.sh").write_text(
            'export VALUE="$VALUE-env-sh"\n',
            encoding="utf-8",
        )

        run_agm(["wt", "new", "feat/env"], env=env, cwd=project / "repo")
        worktree = project / "worktrees" / "feat" / "env"

        result = subprocess.run(
            [
                "bash",
                "-c",
                (
                    f'eval "$({shlex.quote(str(_AGM_INSTALL["bin"]))} config env)"; '
                    'printf "VALUE=%s\\nPROJ_DIR=%s\\nREPO_DIR=%s\\n" '
                    '"$VALUE" "$PROJ_DIR" "$REPO_DIR"'
                ),
            ],
            capture_output=True,
            text=True,
            env=_agm_env(env),
            cwd=worktree,
            check=True,
        )

        assert result.stdout.splitlines() == [
            "VALUE=branch-env-sh",
            f"PROJ_DIR={project}",
            f"REPO_DIR={worktree}",
        ]

    def test_toml_deps_set_dependency_env_before_env_sh(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / "config.toml").write_text(
            '[deps]\nmy-lib = "feat/app"\n',
            encoding="utf-8",
        )
        (config / "env.sh").write_text(
            'export DEP_SEEN_BY_ENV_SH="$MY_LIB_DIR/from-env-sh"\n',
            encoding="utf-8",
        )

        result = subprocess.run(
            [
                "bash",
                "-c",
                (
                    f'eval "$({shlex.quote(str(_AGM_INSTALL["bin"]))} config env)"; '
                    'printf "MY_LIB_DIR=%s\\nDEP_SEEN_BY_ENV_SH=%s\\n" '
                    '"$MY_LIB_DIR" "$DEP_SEEN_BY_ENV_SH"'
                ),
            ],
            capture_output=True,
            text=True,
            env=_agm_env(env),
            cwd=project,
            check=True,
        )

        expected_dep = project / "deps" / "my-lib" / "feat/app"
        assert result.stdout.splitlines() == [
            f"MY_LIB_DIR={expected_dep}",
            f"DEP_SEEN_BY_ENV_SH={expected_dep}/from-env-sh",
        ]

    def test_dotenv_overrides_toml_deps_before_env_sh(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / "config.toml").write_text(
            '[deps]\nmy-lib = "feat/app"\n',
            encoding="utf-8",
        )
        (config / ".env").write_text("MY_LIB_DIR=/custom/dep\n", encoding="utf-8")
        (config / "env.sh").write_text(
            'export DEP_SEEN_BY_ENV_SH="$MY_LIB_DIR/from-env-sh"\n',
            encoding="utf-8",
        )

        result = subprocess.run(
            [
                "bash",
                "-c",
                (
                    f'eval "$({shlex.quote(str(_AGM_INSTALL["bin"]))} config env)"; '
                    'printf "MY_LIB_DIR=%s\\nDEP_SEEN_BY_ENV_SH=%s\\n" '
                    '"$MY_LIB_DIR" "$DEP_SEEN_BY_ENV_SH"'
                ),
            ],
            capture_output=True,
            text=True,
            env=_agm_env(env),
            cwd=project,
            check=True,
        )

        assert result.stdout.splitlines() == [
            "MY_LIB_DIR=/custom/dep",
            "DEP_SEEN_BY_ENV_SH=/custom/dep/from-env-sh",
        ]

    def test_branch_toml_deps_override_project_toml_deps(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        config = project / "config"
        (config / "config.toml").write_text(
            '[deps]\nmy-lib = "main"\n',
            encoding="utf-8",
        )

        run_agm(["wt", "new", "feat/env"], env=env, cwd=project / "repo")
        worktree = project / "worktrees" / "feat" / "env"
        workspace_config = config / "worktrees" / "feat" / "env"
        workspace_config.mkdir(parents=True, exist_ok=True)
        (workspace_config / "config.toml").write_text(
            '[deps]\nmy-lib = "feat/app"\n',
            encoding="utf-8",
        )
        (workspace_config / "env.sh").write_text(
            'export DEP_SEEN_BY_ENV_SH="$MY_LIB_DIR/from-env-sh"\n',
            encoding="utf-8",
        )

        result = subprocess.run(
            [
                "bash",
                "-c",
                (
                    f'eval "$({shlex.quote(str(_AGM_INSTALL["bin"]))} config env)"; '
                    'printf "MY_LIB_DIR=%s\\nDEP_SEEN_BY_ENV_SH=%s\\n" '
                    '"$MY_LIB_DIR" "$DEP_SEEN_BY_ENV_SH"'
                ),
            ],
            capture_output=True,
            text=True,
            env=_agm_env(env),
            cwd=worktree,
            check=True,
        )

        expected_dep = project / "deps" / "my-lib" / "feat/app"
        assert result.stdout.splitlines() == [
            f"MY_LIB_DIR={expected_dep}",
            f"DEP_SEEN_BY_ENV_SH={expected_dep}/from-env-sh",
        ]

    def test_outputs_shell_statements_via_run_agm(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """run_agm(["config","env"]) exits 0 and outputs export statements."""
        project = _make_workspace_project(tmp_path, env)
        # PROJ_DIR is not set in the env fixture (clear_project_env strips it),
        # so config env always exports it — giving a stable behavioral assertion.
        result = run_agm(["config", "env"], env=env, cwd=str(project))

        assert result.returncode == 0
        assert any(line == f"export PROJ_DIR={project}" for line in result.stdout.splitlines()), (
            f"Expected 'export PROJ_DIR={project}' in output; got:\n{result.stdout}"
        )


# ── agm config update ───────────────────────────────────────────────────────


class TestConfigUpdate:
    """agm config update: create missing project TOML config files."""

    def test_creates_main_and_checked_out_branch_toml_configs(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        _git(
            "worktree",
            "add",
            "-b",
            "feat/simple",
            str(project / "worktrees" / "feat/simple"),
            cwd=project / "repo",
            env=env,
        )
        _git(
            "worktree",
            "add",
            "-b",
            "feat/nested/name",
            str(project / "worktrees" / "feat/nested/name"),
            cwd=project / "repo",
            env=env,
        )
        _git("branch", "feat/not-checked-out", cwd=project / "repo", env=env)

        run_agm(["config", "update"], env=env, cwd=str(project / "repo"))

        assert (project / "config" / "config.toml").is_file()
        assert (project / "config" / "worktrees" / "feat" / "simple" / "config.toml").is_file()
        assert (
            project / "config" / "worktrees" / "feat" / "nested" / "name" / "config.toml"
        ).is_file()
        assert not (
            project / "config" / "worktrees" / "feat" / "not-checked-out" / "config.toml"
        ).exists()

    def test_updates_dependency_configs_for_checked_out_branches(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        project = _make_project(tmp_path, bare_main, env)
        _git(
            "worktree",
            "add",
            "-b",
            "feat/app",
            str(project / "worktrees" / "feat/app"),
            cwd=project / "repo",
            env=env,
        )
        _git("branch", "feat/not-checked-out", cwd=project / "repo", env=env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))

        run_agm(["config", "update"], env=env, cwd=str(project / "repo"))

        with (project / "config" / "config.toml").open("rb") as handle:
            main_config = cast(dict[str, object], tomllib.load(handle))
        with (project / "config" / "worktrees" / "feat" / "app" / "config.toml").open(
            "rb"
        ) as handle:
            workspace_config = cast(dict[str, object], tomllib.load(handle))
        assert main_config.get("deps") == {"my-lib": "main"}
        assert workspace_config.get("deps") == {"my-lib": "main"}
        assert (project / "deps" / "my-lib" / "main").is_dir()
        assert not (
            project / "config" / "worktrees" / "feat" / "not-checked-out" / "config.toml"
        ).exists()

    def test_keeps_a_workspaces_dependency_out_of_the_other_configs(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Regression: the update declared every dependency on disk in every config."""
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        project = _make_project(tmp_path, bare_main, env)
        for branch in ("dep-owner", "unrelated"):
            _git(
                "worktree",
                "add",
                "-b",
                branch,
                str(project / "worktrees" / branch),
                cwd=project / "repo",
                env=env,
            )
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "worktrees/dep-owner"))

        run_agm(["config", "update"], env=env, cwd=str(project / "repo"))

        def deps(config_file: Path) -> object:
            with config_file.open("rb") as handle:
                return tomllib.load(handle).get("deps")

        config = project / "config"
        assert deps(config / "worktrees" / "dep-owner" / "config.toml") == {"my-lib": "main"}
        assert deps(config / "config.toml") is None
        assert deps(config / "worktrees" / "unrelated" / "config.toml") is None

    def test_commits_updated_configs_when_config_is_versioned(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        project = _make_project(tmp_path, bare_main, env)
        _git(
            "worktree",
            "add",
            "-b",
            "feat/app",
            str(project / "worktrees" / "feat/app"),
            cwd=project / "repo",
            env=env,
        )
        _git("init", "-b", "main", cwd=project / "config", env=env)
        (project / "config" / "README.md").write_text("config\n", encoding="utf-8")
        (project / "config" / "local.txt").write_text("keep unstaged\n", encoding="utf-8")
        _git("add", "README.md", cwd=project / "config", env=env)
        _git("commit", "-m", "initial config", cwd=project / "config", env=env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))

        # dep new auto-commits the config.toml change; verify it was committed.
        dep_new_commit = _git(
            "log", "-1", "--pretty=%s", cwd=project / "config", env=env
        ).stdout.strip()
        assert dep_new_commit == "chore: add dependency my-lib"
        dep_new_files = _git(
            "show", "--pretty=", "--name-only", "HEAD", cwd=project / "config", env=env
        ).stdout.splitlines()
        assert "config.toml" in dep_new_files

        run_agm(["config", "update"], env=env, cwd=str(project / "repo"))

        assert _git("status", "--short", cwd=project / "config", env=env).stdout == "?? local.txt\n"
        assert (
            _git("log", "-1", "--pretty=%s", cwd=project / "config", env=env).stdout.strip()
            == "chore: update config"
        )
        committed_files = _git(
            "show", "--pretty=", "--name-only", "HEAD", cwd=project / "config", env=env
        ).stdout.splitlines()
        assert committed_files == ["worktrees/feat/app/config.toml"]

    def test_dependency_configs_use_dependency_worktree_names(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        dep_clone = tmp_path / "dep-clone"
        _git("clone", str(bare_dep), str(dep_clone), cwd=str(tmp_path), env=env)
        _push_branch(dep_clone, bare_dep, "feat/app", "app.txt", env)
        _push_branch(dep_clone, bare_dep, "other/main", "main.txt", env)
        _push_branch(dep_clone, bare_dep, "other/feature", "feature.txt", env)
        project = _make_project(tmp_path, bare_main, env)
        branch = "feat/app"
        worktree = project / "worktrees" / branch
        _git(
            "worktree",
            "add",
            "-b",
            branch,
            str(worktree),
            cwd=project / "repo",
            env=env,
        )
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))
        run_agm(
            ["dep", "switch", "my-lib", branch],
            env=env,
            cwd=str(worktree),
        )
        _git("checkout", "other/main", cwd=project / "deps" / "my-lib" / "main", env=env)
        _git(
            "checkout",
            "other/feature",
            cwd=project / "deps" / "my-lib" / branch,
            env=env,
        )

        run_agm(["config", "update"], env=env, cwd=str(project / "repo"))

        with (project / "config" / "config.toml").open("rb") as handle:
            main_config = cast(dict[str, object], tomllib.load(handle))
        with (project / "config" / "worktrees" / branch / "config.toml").open("rb") as handle:
            workspace_config = cast(dict[str, object], tomllib.load(handle))
        assert main_config.get("deps") == {"my-lib": "main"}
        assert workspace_config.get("deps") == {"my-lib": branch}
        assert (project / "deps" / "my-lib" / "main").is_dir()
        assert (project / "deps" / "my-lib" / branch).is_dir()


# ── no-fetch workflows ──────────────────────────────────────────────────────


class TestNoFetch:
    """Checkout commands use cached refs unless fetching is explicitly requested."""

    @pytest.mark.parametrize("workflow", ["open", "worktree", "dependency"])
    @pytest.mark.parametrize("create_branch", [False, True], ids=["cached-branch", "new-branch"])
    @pytest.mark.parametrize(
        "flags", [[], ["--no-fetch"], ["--fetch"]], ids=["default", "offline", "fetch"]
    )
    def test_fetch_policy_and_explicit_sync(
        self,
        tmp_path: Path,
        env: dict[str, str],
        workflow: str,
        create_branch: bool,
        flags: list[str],
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        publisher = make_working_repo(tmp_path / "publisher", bare, env)
        _push_branch(publisher, bare, "feat/cached", "cached.txt", env)
        project = _make_project(tmp_path, bare, env)
        repo = project / "repo"
        if workflow == "dependency":
            repo = project / "deps" / "mylib" / "main"
            repo.parent.mkdir(parents=True)
            make_working_repo(repo, bare, env)
        cached = _git("rev-parse", "origin/feat/cached", cwd=repo, env=env).stdout.strip()
        main = _git("rev-parse", "HEAD", cwd=repo, env=env).stdout.strip()
        assert (
            _git(
                "show-ref", "--verify", "refs/heads/feat/cached", cwd=repo, env=env, check=False
            ).returncode
            != 0
        )

        _git("checkout", "feat/cached", cwd=publisher, env=env)
        (publisher / "remote-only.txt").write_text("new remote commit\n", encoding="utf-8")
        _git("add", ".", cwd=publisher, env=env)
        _git("commit", "-m", "advance remote branch", cwd=publisher, env=env)
        _git("push", cwd=publisher, env=env)
        advanced = _git("rev-parse", "HEAD", cwd=publisher, env=env).stdout.strip()
        assert advanced != cached

        branch = "feat/local" if create_branch else "feat/cached"
        if workflow == "dependency":
            command = ["dep", "switch", *flags]
            if create_branch:
                command.append("-b")
            command.extend(["mylib", branch])
            checkout = project / "deps" / "mylib" / branch
        else:
            command = ["open"] if workflow == "open" else ["worktree", "new"]
            command.extend([*flags, branch])
            checkout = project / "worktrees" / branch
            if workflow == "open":
                _install_fake_tmux(tmp_path / "bin", tmp_path / "tmux.log", env)

        run_agm(command, env=env, cwd=project / "repo")

        assert checkout.is_dir()
        assert _git("branch", "--show-current", cwd=checkout, env=env).stdout.strip() == branch
        remote_ref = advanced if "--fetch" in flags else cached
        expected = main if create_branch else remote_ref
        assert _git("rev-parse", "HEAD", cwd=checkout, env=env).stdout.strip() == expected
        assert (
            _git("rev-parse", "origin/feat/cached", cwd=repo, env=env).stdout.strip() == remote_ref
        )
        assert (checkout / "remote-only.txt").exists() is (not create_branch and "--fetch" in flags)
        if not create_branch:
            assert (checkout / "cached.txt").read_text() == "cached.txt"
            assert (
                _git(
                    "rev-parse", "--abbrev-ref", "@{upstream}", cwd=checkout, env=env
                ).stdout.strip()
                == "origin/feat/cached"
            )
        if workflow == "dependency":
            config = cast(
                dict[str, object],
                tomllib.loads((project / "config" / "config.toml").read_text(encoding="utf-8")),
            )
            assert config["deps"] == {"mylib": branch}
        if workflow == "open":
            assert f"-s proj/{branch}" in (tmp_path / "tmux.log").read_text()

        run_agm(["sync", "fetch"], env=env, cwd=project / "repo")
        assert _git("rev-parse", "origin/feat/cached", cwd=repo, env=env).stdout.strip() == advanced
        assert _git("rev-parse", "HEAD", cwd=checkout, env=env).stdout.strip() == expected


# ── agm wt new ───────────────────────────────────────────────────────────────


class TestMkWt:
    """agm wt new: create or check out git worktrees."""

    def test_low_level_new_works_on_plain_git_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        work = make_working_repo(tmp_path / "work", bare, env)
        wt_dir = tmp_path / "plain-worktrees"
        wt_dir.mkdir()

        run_agm(["wt", "new", "-d", str(wt_dir), "plain-branch"], env=env, cwd=str(work))

        assert (wt_dir / "plain-branch").is_dir()

    def test_new_checks_out_existing_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        _push_branch(work, bare, "feat/x", "x.txt", env)
        _git("branch", "-D", "feat/x", cwd=str(work), env=env)

        wt_dir = tmp_path / "worktrees"
        wt_dir.mkdir()

        run_agm(["wt", "new", "-d", str(wt_dir), "feat/x"], env=env, cwd=str(work))

        assert (wt_dir / "feat/x").is_dir()
        assert (wt_dir / "feat/x" / "x.txt").read_text() == "x.txt"
        # Verify the worktree is on the correct branch.
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt_dir / "feat/x"),
            env=env,
        ).stdout.strip()
        assert head == "feat/x"

    def test_create_new_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        wt_dir = tmp_path / "worktrees"
        wt_dir.mkdir()

        run_agm(
            ["wt", "new", "-d", str(wt_dir), "new-branch"],
            env=env,
            cwd=str(work),
        )

        assert (wt_dir / "new-branch").is_dir()
        branches = _git("branch", cwd=str(work), env=env).stdout
        assert "new-branch" in branches
        # Verify the worktree is on the new branch.
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt_dir / "new-branch"),
            env=env,
        ).stdout.strip()
        assert head == "new-branch"

    def test_existing_local_branch_checks_out_worktree(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        _git("checkout", "-b", "existing-local", cwd=str(work), env=env)
        (work / "local.txt").write_text("local\n")
        _git("add", "local.txt", cwd=str(work), env=env)
        _git("commit", "-m", "add local branch file", cwd=str(work), env=env)
        _git("checkout", "main", cwd=str(work), env=env)

        wt_dir = tmp_path / "worktrees"
        wt_dir.mkdir()

        run_agm(
            ["wt", "new", "-d", str(wt_dir), "existing-local"],
            env=env,
            cwd=str(work),
        )

        assert (wt_dir / "existing-local" / "local.txt").read_text() == "local\n"
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt_dir / "existing-local"),
            env=env,
        ).stdout.strip()
        assert head == "existing-local"

    def test_existing_remote_branch_checks_out_worktree(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        _push_branch(work, bare, "existing-remote", "remote.txt", env)
        _git("branch", "-D", "existing-remote", cwd=str(work), env=env)

        wt_dir = tmp_path / "worktrees"
        wt_dir.mkdir()

        run_agm(
            ["wt", "new", "-d", str(wt_dir), "existing-remote"],
            env=env,
            cwd=str(work),
        )

        assert (wt_dir / "existing-remote" / "remote.txt").read_text() == "remote.txt"
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt_dir / "existing-remote"),
            env=env,
        ).stdout.strip()
        assert head == "existing-remote"

    def test_new_branch_contains_same_files(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        wt_dir = tmp_path / "worktrees"
        wt_dir.mkdir()

        run_agm(
            ["wt", "new", "-d", str(wt_dir), "copy-branch"],
            env=env,
            cwd=str(work),
        )

        assert (wt_dir / "copy-branch" / "README.md").read_text() == "initial\n"

    def test_custom_worktrees_dir(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        custom = tmp_path / "my-worktrees"
        custom.mkdir()

        run_agm(
            ["wt", "new", "-d", str(custom), "test-branch"],
            env=env,
            cwd=str(work),
        )

        assert (custom / "test-branch").is_dir()

    def test_copies_config_files_to_worktree(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        (project / "config" / ".env").write_text("PROJ=1")

        run_agm(["wt", "new", "with-config"], env=env, cwd=str(project / "repo"))

        wt_path = project / "worktrees" / "with-config"
        assert wt_path.is_dir()
        assert (wt_path / ".env").read_text() == "PROJ=1"

    def test_wt_new_does_not_run_project_setup_script(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        setup = project / "config" / "setup.sh"
        setup.write_text('#!/bin/bash\ntouch "$PWD/.setup-ran"\n')
        setup.chmod(setup.stat().st_mode | stat.S_IEXEC)

        run_agm(["wt", "new", "setup-test"], env=env, cwd=str(project / "repo"))

        assert not (project / "worktrees" / "setup-test" / ".setup-ran").exists()

    def test_setup_runs_project_setup_script(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        setup = project / "config" / "setup.sh"
        setup.write_text('#!/bin/bash\ntouch "$PWD/.setup-ran"\n')
        setup.chmod(setup.stat().st_mode | stat.S_IEXEC)

        run_agm(["wt", "new", "setup-test"], env=env, cwd=str(project / "repo"))
        result = run_agm(
            ["workspace", "setup"],
            env=env,
            cwd=str(project / "worktrees" / "setup-test"),
        )

        assert (project / "worktrees" / "setup-test" / ".setup-ran").exists()
        assert "Running setup for" in result.stdout
        assert "Setup complete" in result.stdout
        assert "true" not in result.stdout

    def test_setup_runs_dot_setup_sh(self, tmp_path: Path, env: dict[str, str]) -> None:
        """A .setup.sh copied into the worktree should be executed."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        dot_setup = project / "config" / ".setup.sh"
        dot_setup.write_text('#!/bin/bash\ntouch "$PWD/.dot-setup-ran"\n')
        dot_setup.chmod(dot_setup.stat().st_mode | stat.S_IEXEC)

        run_agm(["wt", "new", "dotsetup"], env=env, cwd=str(project / "repo"))
        run_agm(["workspace", "setup"], env=env, cwd=str(project / "worktrees" / "dotsetup"))

        assert (project / "worktrees" / "dotsetup" / ".dot-setup-ran").exists()

    def test_setup_runs_dotconfig_setup_sh(self, tmp_path: Path, env: dict[str, str]) -> None:
        """A .config/setup.sh copied into the worktree should be executed."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        # cpconfig copies .config/ directory, then the setup script is run.
        config_dir = project / "config" / ".config"
        config_dir.mkdir(parents=True)
        setup = config_dir / "setup.sh"
        setup.write_text('#!/bin/bash\ntouch "$PWD/.dotconfig-setup-ran"\n')
        setup.chmod(setup.stat().st_mode | stat.S_IEXEC)

        run_agm(["wt", "new", "dc-setup"], env=env, cwd=str(project / "repo"))
        run_agm(["workspace", "setup"], env=env, cwd=str(project / "worktrees" / "dc-setup"))

        assert (project / "worktrees" / "dc-setup" / ".dotconfig-setup-ran").exists()

    def test_relative_worktrees_dir(self, tmp_path: Path, env: dict[str, str]) -> None:
        """A relative -d path should be resolved against CWD."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"
        (work / "relwt").mkdir()

        run_agm(
            ["wt", "new", "-d", "relwt", "rel-branch"],
            env=env,
            cwd=str(work),
        )

        assert (work / "relwt" / "rel-branch").is_dir()

    def test_error_when_not_git_repo(self, tmp_path: Path, env: dict[str, str]) -> None:
        not_git = tmp_path / "not-git"
        not_git.mkdir()

        result = run_agm(
            ["wt", "new", "test"],
            env=env,
            cwd=str(not_git),
            check=False,
        )
        assert result.returncode != 0
        assert "git repository" in result.stderr

    def test_from_project_root_with_repo_subdir(self, tmp_path: Path, env: dict[str, str]) -> None:
        """checkout_root() should find repo/ subdirectory automatically."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        wt_dir = tmp_path / "custom-wt"
        wt_dir.mkdir()

        run_agm(
            ["wt", "new", "-d", str(wt_dir), "from-root"],
            env=env,
            cwd=str(project),
        )

        assert (wt_dir / "from-root").is_dir()

    def test_default_worktrees_dir(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Without -d, uses <project>/worktrees/ if it exists."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        run_agm(["wt", "new", "auto-dir"], env=env, cwd=str(project / "repo"))

        assert (project / "worktrees" / "auto-dir").is_dir()

    def test_default_worktrees_dir_for_embedded_project(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = make_working_repo(tmp_path / "proj", bare, env)
        (project / ".agm").mkdir()

        run_agm(["wt", "new", "embedded-auto"], env=env, cwd=str(project))

        assert (project / ".agm" / "worktrees" / "embedded-auto").is_dir()

    def test_default_worktrees_dir_for_embedded_project_from_repo_subdir(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = make_working_repo(tmp_path / "proj", bare, env)
        (project / ".agm").mkdir()
        src = project / "src"
        src.mkdir()

        run_agm(["wt", "new", "embedded-subdir"], env=env, cwd=str(src))

        assert (project / ".agm" / "worktrees" / "embedded-subdir").is_dir()

    def test_rejects_repo_alias_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        result = run_agm(
            ["wt", "new", "repo"],
            env=env,
            cwd=str(project / "repo"),
            check=False,
        )

        assert result.returncode != 0
        assert "main workspace" in (result.stdout + result.stderr).lower()

    def test_rejects_main_repo_branch_name(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        result = run_agm(
            ["wt", "new", "main"],
            env=env,
            cwd=str(project / "repo"),
            check=False,
        )

        assert result.returncode != 0
        assert "main workspace" in (result.stdout + result.stderr).lower()

    def test_wt_new_checks_out_existing_remote_branch(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """``wt new`` checks out an existing remote branch into a worktree."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        _push_branch(work, bare, "feat/long", "long.txt", env)
        _git("branch", "-D", "feat/long", cwd=str(work), env=env)

        wt_dir = tmp_path / "worktrees"
        wt_dir.mkdir()

        run_agm(
            ["wt", "new", "-d", str(wt_dir), "feat/long"],
            env=env,
            cwd=str(work),
        )

        assert (wt_dir / "feat/long" / "long.txt").exists()
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt_dir / "feat/long"),
            env=env,
        ).stdout.strip()
        assert head == "feat/long"


# ── agm wt rm ───────────────────────────────────────────────────────────────


class TestRmWt:
    """agm wt rm: remove git worktrees."""

    def test_low_level_remove_works_on_plain_git_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        work = make_working_repo(tmp_path / "work", bare, env)
        wt_dir = tmp_path / "plain-worktrees"
        wt_dir.mkdir()
        _git(
            "worktree",
            "add",
            "-b",
            "plain-remove",
            str(wt_dir / "plain-remove"),
            cwd=work,
            env=env,
        )

        run_agm(["wt", "rm", "plain-remove"], env=env, cwd=str(work))

        assert not (wt_dir / "plain-remove").exists()

    def test_removes_worktree_and_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        wt_dir = tmp_path / "worktrees"
        wt_dir.mkdir()
        _git(
            "worktree",
            "add",
            "-b",
            "to-remove",
            str(wt_dir / "to-remove"),
            cwd=str(work),
            env=env,
        )
        assert (wt_dir / "to-remove").is_dir()

        run_agm(["wt", "rm", "to-remove"], env=env, cwd=str(work))

        assert not (wt_dir / "to-remove").exists()
        branches = _git("branch", cwd=str(work), env=env).stdout
        assert "to-remove" not in branches

    def test_force_removes_dirty_worktree(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        wt_dir = tmp_path / "worktrees"
        wt_dir.mkdir()
        _git(
            "worktree",
            "add",
            "-b",
            "dirty-branch",
            str(wt_dir / "dirty-branch"),
            cwd=str(work),
            env=env,
        )

        # Make worktree dirty with staged changes.
        (wt_dir / "dirty-branch" / "dirty.txt").write_text("uncommitted")
        _git("add", "dirty.txt", cwd=str(wt_dir / "dirty-branch"), env=env)

        # Normal removal should fail because worktree is dirty.
        result = run_agm(
            ["wt", "rm", "dirty-branch"],
            env=env,
            cwd=str(work),
            check=False,
        )
        assert result.returncode != 0
        assert "dirty" in result.stderr.lower() or "changes" in result.stderr.lower()
        # Worktree must still exist after the failed removal.
        assert (wt_dir / "dirty-branch").is_dir()

        # Force removal should succeed and delete the branch.
        run_agm(["wt", "rm", "-f", "dirty-branch"], env=env, cwd=str(work))
        assert not (wt_dir / "dirty-branch").exists()
        r = _git(
            "rev-parse",
            "--verify",
            "dirty-branch",
            cwd=str(work),
            env=env,
            check=False,
        )
        assert r.returncode != 0, "branch should be deleted"

    def test_error_for_nonexistent_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        result = run_agm(
            ["wt", "rm", "no-such-branch"],
            env=env,
            cwd=str(work),
            check=False,
        )
        assert result.returncode != 0
        assert result.stdout == ""
        assert result.stderr.startswith("error: ")
        assert "no-such-branch" in result.stderr

    def test_from_project_root_with_repo_subdir(self, tmp_path: Path, env: dict[str, str]) -> None:
        """agm wt rm should find repo/ when run from the project root."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        wt_dir = tmp_path / "wts"
        wt_dir.mkdir()
        _git(
            "worktree",
            "add",
            "-b",
            "removable",
            str(wt_dir / "removable"),
            cwd=str(project / "repo"),
            env=env,
        )

        run_agm(["wt", "rm", "removable"], env=env, cwd=str(project))

        assert not (wt_dir / "removable").exists()
        branches = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "removable" not in branches

    def test_requires_branch_argument(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        result = run_agm(["wt", "rm"], env=env, cwd=str(work), check=False)
        assert result.returncode != 0
        assert "usage" in result.stderr.lower()

    def test_worktree_remove_long_alias(self, tmp_path: Path, env: dict[str, str]) -> None:
        """'worktree remove' works identically to 'wt rm'."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        work = project / "repo"

        wt_dir = tmp_path / "worktrees"
        wt_dir.mkdir()
        _git(
            "worktree",
            "add",
            "-b",
            "long-rm",
            str(wt_dir / "long-rm"),
            cwd=str(work),
            env=env,
        )

        run_agm(["worktree", "remove", "long-rm"], env=env, cwd=str(work))

        assert not (wt_dir / "long-rm").exists()
        branches = _git("branch", cwd=str(work), env=env).stdout
        assert "long-rm" not in branches

    def test_rejects_removing_repo_alias_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        result = run_agm(["wt", "rm", "repo"], env=env, cwd=str(project), check=False)

        assert result.returncode != 0
        assert "main workspace" in (result.stdout + result.stderr).lower()

    def test_rejects_removing_main_repo_branch_name(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        result = run_agm(["wt", "rm", "main"], env=env, cwd=str(project), check=False)

        assert result.returncode != 0
        assert "main workspace" in (result.stdout + result.stderr).lower()


# ── agm close ────────────────────────────────────────────────────────────────


class TestWorkspaceShellRegen:
    """agm workspace shell-regen: regenerate the per-session shell wrapper."""

    def test_regenerates_rc_files_in_existing_dir(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        # Point the cache at a tmp dir so the checkout CLI writes there.
        env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
        shell_dir = _workspace_shell_path(env, "proj/regen").parent
        shell_dir.mkdir(parents=True)
        # Start empty: only the directory exists.
        assert not (shell_dir / "shell").exists()

        result = run_agm(["workspace", "shell-regen", str(shell_dir)], env=env, cwd=str(tmp_path))

        assert result.returncode == 0
        assert (shell_dir / "shell").is_file()
        assert (shell_dir / "zsh" / ".zshrc").is_file()
        assert (shell_dir / "bash" / "bashrc").is_file()
        assert (shell_dir / "sh" / "shrc").is_file()

    def test_errors_when_dir_missing(self, tmp_path: Path, env: dict[str, str]) -> None:
        env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
        shell_dir = _workspace_shell_path(env, "proj/missing").parent
        result = run_agm(
            ["workspace", "shell-regen", str(shell_dir)],
            env=env,
            cwd=str(tmp_path),
            check=False,
        )
        assert result.returncode != 0


@pytest.fixture
def unmerged_close_workspace(tmp_path: Path, env: dict[str, str]) -> Path:
    """An unmerged branch with tracked config and a running fake-tmux session."""
    project = _make_workspace_project(tmp_path, env)
    _install_fake_tmux(tmp_path / "bin", tmp_path / "tmux.log", env)
    run_agm(["open", "--no-fetch", "-d", "feat/unmerged"], env=env, cwd=project)
    worktree = project / "worktrees" / "feat/unmerged"
    (worktree / "README.md").write_text("branch-only commit\n", encoding="utf-8")
    _git("add", "README.md", cwd=worktree, env=env)
    _git("commit", "-m", "unmerged work", cwd=worktree, env=env)
    config = project / "config"
    workspace_config = config / "worktrees" / "feat" / "unmerged"
    workspace_config.mkdir(parents=True, exist_ok=True)
    (workspace_config / ".env").write_text("BRANCH_CONFIG=1\n", encoding="utf-8")
    (config / ".env").write_text("SHARED_CONFIG=1\n", encoding="utf-8")
    other_config = config / "worktrees" / "feat" / "other"
    other_config.mkdir(parents=True)
    (other_config / ".env").write_text("OTHER_CONFIG=1\n", encoding="utf-8")
    env["AGM_CLOSE_SIDE_EFFECT"] = str(tmp_path / "environment-loaded")
    (config / "env.sh").write_text('printf sourced > "$AGM_CLOSE_SIDE_EFFECT"\n', encoding="utf-8")
    _git("init", "-b", "main", cwd=config, env=env)
    _git("add", ".", cwd=config, env=env)
    _git("commit", "-m", "workspace config", cwd=config, env=env)
    return project


def _unmerged_close_state(project: Path, env: dict[str, str]) -> dict[str, str]:
    """Snapshot observable state that a rejected close must preserve."""
    repo = project / "repo"
    config = project / "config"
    worktree = project / "worktrees" / "feat/unmerged"
    state = {
        "branches": _git("show-ref", "--heads", cwd=repo, env=env).stdout,
        "worktrees": _git("worktree", "list", "--porcelain", cwd=repo, env=env).stdout,
        "dirty": _git("status", "--porcelain", cwd=worktree, env=env).stdout,
        "config_head": _git("rev-parse", "HEAD", cwd=config, env=env).stdout,
        "tmux": Path(env["TMUX_LOG"]).read_text(),
        "sessions": Path(env["TMUX_LOG"] + ".sessions").read_text(),
        "shell": _workspace_shell_path(env, "proj/feat/unmerged").read_text(),
    }
    for root in (worktree, config):
        for path in root.rglob("*"):
            if path.is_file() and ".git" not in path.relative_to(root).parts:
                state[str(path.relative_to(project))] = path.read_text()
    return state


def _assert_unmerged_workspace_closed(
    project: Path, env: dict[str, str], *, keep_branch: bool = False
) -> None:
    repo = project / "repo"
    worktree = project / "worktrees" / "feat/unmerged"
    assert not worktree.exists()
    registrations = _git("worktree", "list", "--porcelain", cwd=repo, env=env).stdout
    assert f"worktree {worktree}\n" not in registrations
    assert f"worktree {repo}\n" in registrations
    branch = _git(
        "show-ref", "--verify", "refs/heads/feat/unmerged", cwd=repo, env=env, check=False
    )
    assert (branch.returncode == 0) == keep_branch
    config = project / "config"
    assert not (config / "worktrees" / "feat" / "unmerged").exists()
    assert (config / ".env").read_text() == "SHARED_CONFIG=1\n"
    assert (config / "worktrees" / "feat" / "other" / ".env").read_text() == "OTHER_CONFIG=1\n"
    assert _git("status", "--porcelain", cwd=config, env=env).stdout == ""
    assert not _git("ls-tree", "-r", "HEAD", "feat/unmerged", cwd=config, env=env).stdout
    assert not _workspace_shell_path(env, "proj/feat/unmerged").parent.exists()
    assert "kill-session -t =proj/feat/unmerged" in Path(env["TMUX_LOG"]).read_text()
    assert "proj/feat/unmerged" not in Path(env["TMUX_LOG"] + ".sessions").read_text().splitlines()


class TestClose:
    """agm close: remove worktrees and stop matching tmux sessions."""

    def test_unmerged_branch_is_preserved_until_force_deleted(
        self, unmerged_close_workspace: Path, env: dict[str, str]
    ) -> None:
        project = unmerged_close_workspace
        before = _unmerged_close_state(project, env)

        rejected = run_agm(["close", "feat/unmerged"], env=env, cwd=project, check=False)

        assert rejected.returncode != 0
        assert _unmerged_close_state(project, env) == before
        assert not Path(env["AGM_CLOSE_SIDE_EFFECT"]).exists()

        run_agm(["close", "-D", "feat/unmerged"], env=env, cwd=project)

        _assert_unmerged_workspace_closed(project, env)
        assert (
            _git("rev-parse", "HEAD", cwd=project / "config", env=env).stdout
            != before["config_head"]
        )

    @pytest.mark.parametrize("force_flag", ["-f", "--force"])
    def test_force_removes_dirty_unmerged_workspace_but_D_does_not(
        self, unmerged_close_workspace: Path, env: dict[str, str], force_flag: str
    ) -> None:
        project = unmerged_close_workspace
        worktree = project / "worktrees" / "feat/unmerged"
        (worktree / "README.md").write_text("uncommitted edit\n", encoding="utf-8")
        (worktree / "staged.txt").write_text("staged work\n", encoding="utf-8")
        _git("add", "staged.txt", cwd=worktree, env=env)
        (worktree / "untracked.txt").write_text("untracked work\n", encoding="utf-8")
        before = _unmerged_close_state(project, env)

        rejected = run_agm(["close", "-D", "feat/unmerged"], env=env, cwd=project, check=False)

        assert rejected.returncode != 0
        assert _unmerged_close_state(project, env) == before
        assert not Path(env["AGM_CLOSE_SIDE_EFFECT"]).exists()

        run_agm(["close", force_flag, "feat/unmerged"], env=env, cwd=project)

        _assert_unmerged_workspace_closed(project, env)

    def test_keep_branch_preserves_unmerged_commit_for_reopening(
        self, unmerged_close_workspace: Path, env: dict[str, str]
    ) -> None:
        project = unmerged_close_workspace
        repo = project / "repo"
        revision = _git("rev-parse", "feat/unmerged", cwd=repo, env=env).stdout

        run_agm(["close", "--keep-branch", "feat/unmerged"], env=env, cwd=project)

        _assert_unmerged_workspace_closed(project, env, keep_branch=True)
        assert _git("rev-parse", "feat/unmerged", cwd=repo, env=env).stdout == revision
        run_agm(["open", "--no-fetch", "-d", "feat/unmerged"], env=env, cwd=project)
        worktree = project / "worktrees" / "feat/unmerged"
        assert _git("rev-parse", "HEAD", cwd=worktree, env=env).stdout == revision
        assert (worktree / "README.md").read_text() == "branch-only commit\n"
        assert _workspace_shell_path(env, "proj/feat/unmerged").is_file()

    @pytest.mark.parametrize("branch", ["repo", "main"])
    @pytest.mark.parametrize("flags", [["-D"], ["--force"], ["--force", "--keep-workspace"]])
    def test_destructive_flags_cannot_close_main_workspace(
        self, unmerged_close_workspace: Path, env: dict[str, str], branch: str, flags: list[str]
    ) -> None:
        project = unmerged_close_workspace
        before = _unmerged_close_state(project, env)
        repo_head = _git("rev-parse", "HEAD", cwd=project / "repo", env=env).stdout

        rejected = run_agm(["close", *flags, branch], env=env, cwd=project, check=False)

        assert rejected.returncode != 0
        assert _unmerged_close_state(project, env) == before
        assert _git("rev-parse", "HEAD", cwd=project / "repo", env=env).stdout == repo_head
        assert (project / "repo" / "README.md").read_text() == "initial\n"
        assert not Path(env["AGM_CLOSE_SIDE_EFFECT"]).exists()

    def test_close_dry_run_reports_only_its_plan(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Regression: the dry run claimed the worktree was removed and the session closed."""

        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        run_agm(["wt", "new", "feat/keep-me"], env=env, cwd=str(project / "repo"))

        result = run_agm(["close", "--dry-run", "feat/keep-me"], env=env, cwd=str(project))

        assert (project / "worktrees" / "feat/keep-me").is_dir()
        assert not tmux_log.exists()
        assert "worktree remove" in result.stdout
        assert unplanned_lines(result.stdout) == []

    def test_removes_worktree_and_kills_tmux_session(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["wt", "new", "feat/close-me"], env=env, cwd=str(project / "repo"))
        worktree = project / "worktrees" / "feat/close-me"
        workspace_config = project / "config" / "worktrees" / "feat" / "close-me"
        workspace_config.mkdir(parents=True)
        (workspace_config / ".env").write_text("WORKSPACE_CONFIG=1\n", encoding="utf-8")
        assert worktree.is_dir()
        # Open the workspace so a per-session shell wrapper is created in the cache.
        run_agm(["open", "-d", "feat/close-me"], env=env, cwd=str(project))
        wrapper = _workspace_shell_path(env, "proj/feat/close-me")
        assert wrapper.exists()

        result = run_agm(["close", "feat/close-me"], env=env, cwd=str(project))

        assert not worktree.exists()
        assert not workspace_config.exists()
        assert not wrapper.exists()
        branches = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "feat/close-me" not in branches
        assert "Closed session proj/feat/close-me" in result.stdout
        log = tmux_log.read_text()
        assert "kill-session -t =proj/feat/close-me" in log

    def test_worktree_remove_failure_happens_before_other_close_side_effects(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["wt", "new", "feat/dirty-close"], env=env, cwd=str(project / "repo"))
        worktree = project / "worktrees" / "feat/dirty-close"
        workspace_config = project / "config" / "worktrees" / "feat" / "dirty-close"
        workspace_config.mkdir(parents=True)
        (workspace_config / ".env").write_text("WORKSPACE_CONFIG=1\n", encoding="utf-8")

        side_effect = tmp_path / "close-env-sourced"
        env["AGM_CLOSE_SIDE_EFFECT"] = str(side_effect)
        (project / "config" / "env.sh").write_text(
            'printf sourced > "$AGM_CLOSE_SIDE_EFFECT"\n',
            encoding="utf-8",
        )
        (worktree / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        _git("add", "dirty.txt", cwd=worktree, env=env)

        result = run_agm(["close", "feat/dirty-close"], env=env, cwd=str(project), check=False)

        assert result.returncode != 0
        assert worktree.is_dir()
        assert workspace_config.is_dir()
        assert not side_effect.exists()
        assert not tmux_log.exists()

    def test_removes_workspace_config_and_commits_when_config_is_versioned(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["wt", "new", "feat/close-config"], env=env, cwd=str(project / "repo"))
        workspace_config = project / "config" / "worktrees" / "feat" / "close-config"
        workspace_config.mkdir(parents=True)
        (workspace_config / ".env").write_text("WORKSPACE_CONFIG=1\n", encoding="utf-8")
        _git("init", "-b", "main", cwd=project / "config", env=env)
        _git("add", ".", cwd=project / "config", env=env)
        _git("commit", "-m", "add workspace config", cwd=project / "config", env=env)

        run_agm(["close", "feat/close-config"], env=env, cwd=str(project))

        assert not workspace_config.exists()
        assert _git("status", "--short", cwd=project / "config", env=env).stdout == ""
        assert (
            _git("log", "-1", "--pretty=%s", cwd=project / "config", env=env).stdout.strip()
            == "chore: remove config for feat/close-config"
        )

    def test_requires_branch_argument(self, tmp_path: Path, env: dict[str, str]) -> None:
        result = run_agm(["close"], env=env, cwd=str(tmp_path), check=False)
        assert result.returncode != 0
        assert "usage" in result.stderr.lower()

    def test_keep_branch_removes_worktree_but_keeps_branch(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["wt", "new", "feat/keep-branch"], env=env, cwd=str(project / "repo"))
        worktree = project / "worktrees" / "feat/keep-branch"

        run_agm(["close", "--keep-branch", "feat/keep-branch"], env=env, cwd=str(project))

        assert not worktree.exists()
        branches = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "feat/keep-branch" in branches
        # The workspace never had a session: there is none to kill, and close succeeds.
        assert "kill-session" not in tmux_log.read_text()

    def test_keep_workspace_keeps_worktree_config_and_branch(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["wt", "new", "feat/keep-workspace"], env=env, cwd=str(project / "repo"))
        worktree = project / "worktrees" / "feat/keep-workspace"
        workspace_config = project / "config" / "worktrees" / "feat" / "keep-workspace"
        workspace_config.mkdir(parents=True)
        run_agm(["open", "-d", "feat/keep-workspace"], env=env, cwd=str(project))
        wrapper = _workspace_shell_path(env, "proj/feat/keep-workspace")

        run_agm(["close", "--keep-workspace", "feat/keep-workspace"], env=env, cwd=str(project))

        assert worktree.is_dir()
        assert workspace_config.is_dir()
        assert not wrapper.exists()
        branches = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "feat/keep-workspace" in branches
        assert "kill-session -t =proj/feat/keep-workspace" in tmux_log.read_text()

    def test_close_succeeds_when_workspace_config_not_tracked_by_git(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Regression: workspace config dir exists but is not tracked by git."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["wt", "new", "feat/untracked-config"], env=env, cwd=str(project / "repo"))
        # Versioned config/ repo but the branch subdir is not yet committed.
        _git("init", "-b", "main", cwd=project / "config", env=env)
        (project / "config" / "README.md").write_text("config\n", encoding="utf-8")
        _git("add", "README.md", cwd=project / "config", env=env)
        _git("commit", "-m", "init config", cwd=project / "config", env=env)
        workspace_config = project / "config" / "worktrees" / "feat" / "untracked-config"
        workspace_config.mkdir(parents=True)
        (workspace_config / ".env").write_text("UNTRACKED=1\n", encoding="utf-8")

        result = run_agm(
            ["close", "feat/untracked-config"],
            env=env,
            cwd=str(project),
        )

        assert result.returncode == 0
        assert not workspace_config.exists()
        assert "fatal" not in (result.stdout + result.stderr)

    def test_removes_embedded_project_worktree_from_repo_subdir(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = make_working_repo(tmp_path / "proj", bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        (project / ".agm").mkdir()

        run_agm(["wt", "new", "feat/close-embedded"], env=env, cwd=str(project))
        worktree = project / ".agm" / "worktrees" / "feat/close-embedded"
        src = project / "src"
        src.mkdir()

        result = run_agm(["close", "feat/close-embedded"], env=env, cwd=str(src))

        assert not worktree.exists()
        branches = _git("branch", cwd=str(project), env=env).stdout
        assert "feat/close-embedded" not in branches
        assert "Removed worktree for branch 'feat/close-embedded'" in result.stdout


# ── agm workspace open / agm workspace close ─────────────────────────────────


class TestWorkspaceOpenClose:
    """agm workspace open / agm workspace close: group-scoped open and close.

    These commands are distinct entry points from top-level ``agm open`` /
    ``agm close`` (same underlying implementation, different command path).
    Tests here exercise the ``workspace open`` / ``workspace close`` CLI paths
    end-to-end using the fake-tmux harness, mirroring ``TestOpen``/``TestClose``.
    """

    def test_workspace_open_creates_tmux_session(self, tmp_path: Path, env: dict[str, str]) -> None:
        """``agm workspace open BRANCH`` creates a detached tmux session."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="myproj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["workspace", "open", "repo"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        assert "new-session" in log
        assert "-s myproj" in log

    def test_workspace_close_removes_worktree_and_kills_session(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """``agm workspace close BRANCH`` removes the worktree and kills the session."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["wt", "new", "feat/wsp-close"], env=env, cwd=str(project / "repo"))
        worktree = project / "worktrees" / "feat/wsp-close"
        assert worktree.is_dir()
        # Open a detached session so a shell wrapper is created and can be torn down.
        run_agm(["open", "-d", "feat/wsp-close"], env=env, cwd=str(project))
        wrapper = _workspace_shell_path(env, "proj/feat/wsp-close")
        assert wrapper.exists()

        result = run_agm(["workspace", "close", "feat/wsp-close"], env=env, cwd=str(project))

        assert not worktree.exists()
        assert not wrapper.exists()
        assert "Closed session proj/feat/wsp-close" in result.stdout
        log = tmux_log.read_text()
        assert "kill-session -t =proj/feat/wsp-close" in log


# ── agm dep new ─────────────────────────────────────────────────────────────


class TestDepNew:
    """agm dep new: clone dependencies."""

    def test_clones_dependency(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = _make_workspace_project(tmp_path, env)

        run_agm(["dep", "new", str(bare)], env=env, cwd=str(project))

        dep = project / "deps" / "mylib"
        assert dep.is_dir()
        assert (dep / "main").is_dir()
        assert (dep / "main" / "README.md").exists()

    def test_preserves_main_env_file(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "my-lib.git", env)
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / ".env").write_text("EXISTING=1\n", encoding="utf-8")

        run_agm(["dep", "new", str(bare)], env=env, cwd=str(project))

        assert (config / ".env").read_text(encoding="utf-8") == "EXISTING=1\n"

    def test_updates_main_toml_deps_config(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "my-lib.git", env)
        project = _make_workspace_project(tmp_path, env)
        config = project / "config"
        config.mkdir(exist_ok=True)
        (config / "config.toml").write_text('[run]\nmemory = "1G"\n', encoding="utf-8")

        run_agm(["dep", "new", str(bare)], env=env, cwd=str(project))

        with (config / "config.toml").open("rb") as handle:
            parsed = cast(dict[str, object], tomllib.load(handle))
        assert parsed.get("run") == {"memory": "1G"}
        assert parsed.get("deps") == {"my-lib": "main"}

    def test_clones_with_specific_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "lib.git", env)

        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "v2", "v2.txt", env)

        project = _make_workspace_project(tmp_path, env)

        run_agm(
            ["dep", "new", "-b", "v2", str(bare)],
            env=env,
            cwd=str(project),
        )

        assert (project / "deps" / "lib" / "v2" / "v2.txt").exists()

    def test_error_when_dep_already_exists(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = _make_workspace_project(tmp_path, env)
        deps = project / "deps"
        (deps / "mylib").mkdir()

        result = run_agm(
            ["dep", "new", str(bare)],
            env=env,
            cwd=str(project),
            check=False,
        )
        assert result.returncode != 0
        assert "already exists" in result.stderr

    def test_derives_name_from_url(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "some-lib.git", env)
        project = _make_workspace_project(tmp_path, env)

        run_agm(["dep", "new", str(bare)], env=env, cwd=str(project))

        assert (project / "deps" / "some-lib").is_dir()

    def test_clones_dependency_from_repo_dir(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "mylib.git", env)
        project = _make_project(tmp_path, bare_main, env)

        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))

        dep = project / "deps" / "mylib" / "main"
        assert dep.is_dir()
        assert (dep / "README.md").exists()

    def test_no_subcommand_shows_help(self, tmp_path: Path, env: dict[str, str]) -> None:
        result = run_agm(
            ["dep"],
            env=env,
            cwd=str(tmp_path),
            check=False,
        )
        expected = run_agm(["help", "dep"], env=env, cwd=str(tmp_path))
        assert result.returncode == 0
        assert result.stderr == ""
        assert result.stdout == expected.stdout


# ── agm dep switch ──────────────────────────────────────────────────────────


class TestDepSwitch:
    """agm dep switch: switch dependency branches."""

    @staticmethod
    def _setup_dep(
        tmp_path: Path,
        bare: Path,
        env: dict[str, str],
    ) -> Path:
        """Create deps/mylib/main/ by cloning *bare* directly (no agm)."""
        project = _make_workspace_project(tmp_path, env)
        dep_main = project / "deps" / "mylib" / "main"
        dep_main.mkdir(parents=True)
        _git(
            "clone",
            "--branch",
            "main",
            str(bare),
            str(dep_main),
            cwd=str(tmp_path),
            env=env,
        )
        return project

    def test_switch_to_existing_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)

        # Push a feature branch.
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/new", "new.txt", env)

        project = self._setup_dep(tmp_path, bare, env)

        run_agm(
            ["dep", "switch", "mylib", "feat/new"],
            env=env,
            cwd=str(project),
        )

        switched_wt = project / "deps" / "mylib" / "feat/new"
        assert (switched_wt / "new.txt").exists()
        # Verify the worktree is on the correct branch.
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(switched_wt),
            env=env,
        ).stdout.strip()
        assert head == "feat/new"
        # Verify it's linked as a worktree of the original clone.
        wt_list = _git(
            "worktree",
            "list",
            "--porcelain",
            cwd=str(project / "deps" / "mylib" / "main"),
            env=env,
        ).stdout
        assert str(switched_wt) in wt_list

    def test_switch_updates_branch_toml_deps_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        dep_clone = tmp_path / "dep-clone"
        _git("clone", str(bare_dep), str(dep_clone), cwd=str(tmp_path), env=env)
        _push_branch(dep_clone, bare_dep, "feat/app", "app.txt", env)
        project = _make_project(tmp_path, bare_main, env)
        branch = "feat/app"
        worktree = project / "worktrees" / branch
        _git(
            "worktree",
            "add",
            "-b",
            branch,
            str(worktree),
            cwd=str(project / "repo"),
            env=env,
        )
        workspace_config = project / "config" / "worktrees" / branch
        workspace_config.mkdir(parents=True)
        (workspace_config / "config.toml").write_text(
            '[deps]\nmy-lib = "main"\nother = "stable"\n',
            encoding="utf-8",
        )

        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project))
        run_agm(
            ["dep", "switch", "my-lib", branch],
            env=env,
            cwd=str(worktree),
        )

        with (workspace_config / "config.toml").open("rb") as handle:
            parsed = cast(dict[str, object], tomllib.load(handle))
        assert parsed.get("deps") == {"my-lib": branch, "other": "stable"}

    def test_switch_accepts_existing_dependency_worktree_directory_name(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        dep_clone = tmp_path / "dep-clone"
        _git("clone", str(bare_dep), str(dep_clone), cwd=str(tmp_path), env=env)
        _push_branch(dep_clone, bare_dep, "feat/app", "app.txt", env)
        _push_branch(dep_clone, bare_dep, "other/feature", "feature.txt", env)
        project = _make_project(tmp_path, bare_main, env)
        branch = "feat/app"
        worktree = project / "worktrees" / branch
        _git(
            "worktree",
            "add",
            "-b",
            branch,
            str(worktree),
            cwd=project / "repo",
            env=env,
        )
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))
        run_agm(["dep", "switch", "my-lib", branch], env=env, cwd=str(worktree))
        _git(
            "checkout",
            "other/feature",
            cwd=project / "deps" / "my-lib" / branch,
            env=env,
        )

        run_agm(["dep", "switch", "my-lib", branch], env=env, cwd=str(worktree))

        with (project / "config" / "worktrees" / branch / "config.toml").open("rb") as handle:
            parsed = cast(dict[str, object], tomllib.load(handle))
        assert parsed.get("deps") == {"my-lib": branch}

    def test_switch_accepts_existing_dependency_worktree_branch_name(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        dep_clone = tmp_path / "dep-clone"
        _git("clone", str(bare_dep), str(dep_clone), cwd=str(tmp_path), env=env)
        _push_branch(dep_clone, bare_dep, "feat/app", "app.txt", env)
        _push_branch(dep_clone, bare_dep, "other/feature", "feature.txt", env)
        project = _make_project(tmp_path, bare_main, env)
        branch = "feat/app"
        worktree = project / "worktrees" / branch
        _git(
            "worktree",
            "add",
            "-b",
            branch,
            str(worktree),
            cwd=project / "repo",
            env=env,
        )
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))
        run_agm(["dep", "switch", "my-lib", branch], env=env, cwd=str(worktree))
        _git(
            "checkout",
            "other/feature",
            cwd=project / "deps" / "my-lib" / branch,
            env=env,
        )

        run_agm(
            ["dep", "switch", "my-lib", "other/feature"],
            env=env,
            cwd=str(worktree),
        )

        with (project / "config" / "worktrees" / branch / "config.toml").open("rb") as handle:
            parsed = cast(dict[str, object], tomllib.load(handle))
        assert parsed.get("deps") == {"my-lib": branch}

    def test_switch_create_new_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = self._setup_dep(tmp_path, bare, env)

        run_agm(
            ["dep", "switch", "-b", "mylib", "my-new-branch"],
            env=env,
            cwd=str(project),
        )

        new_wt = project / "deps" / "mylib" / "my-new-branch"
        assert new_wt.is_dir()
        assert (new_wt / "README.md").exists()
        # Verify the new branch exists and is checked out.
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(new_wt),
            env=env,
        ).stdout.strip()
        assert head == "my-new-branch"

    def test_switch_error_when_dep_missing(self, tmp_path: Path, env: dict[str, str]) -> None:
        project = _make_workspace_project(tmp_path, env)

        result = run_agm(
            ["dep", "switch", "nonexistent", "main"],
            env=env,
            cwd=str(project),
            check=False,
        )
        assert result.returncode != 0
        assert "'nonexistent'" in result.stderr

    def test_switch_selects_existing_dependency_checkout_name(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = self._setup_dep(tmp_path, bare, env)
        config = project / "config"
        config.mkdir(exist_ok=True)

        run_agm(
            ["dep", "switch", "mylib", "main"],
            env=env,
            cwd=str(project),
        )

        with (config / "config.toml").open("rb") as handle:
            parsed = cast(dict[str, object], tomllib.load(handle))
        assert parsed.get("deps") == {"mylib": "main"}

    def test_switch_with_slashed_branch_name(self, tmp_path: Path, env: dict[str, str]) -> None:
        """dep switch with slashed branch names creates nested dirs."""
        bare = make_bare_repo(tmp_path / "mylib.git", env)

        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/deep/name", "deep.txt", env)

        project = self._setup_dep(tmp_path, bare, env)

        run_agm(
            ["dep", "switch", "mylib", "feat/deep/name"],
            env=env,
            cwd=str(project),
        )

        switched = project / "deps" / "mylib" / "feat/deep/name"
        assert (switched / "deep.txt").exists()
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(switched),
            env=env,
        ).stdout.strip()
        assert head == "feat/deep/name"

    def test_switch_nonexistent_remote_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        """dep switch to a branch that doesn't exist fails."""
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = self._setup_dep(tmp_path, bare, env)

        result = run_agm(
            ["dep", "switch", "mylib", "no-such-branch"],
            env=env,
            cwd=str(project),
            check=False,
        )
        assert result.returncode != 0


class TestDepRemove:
    """agm dep rm: remove dependency worktrees and repositories."""

    def test_removes_dependency_worktree(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/remove", "remove.txt", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        run_agm(["dep", "switch", "mylib", "feat/remove"], env=env, cwd=str(project))

        run_agm(["dep", "rm", "mylib/feat/remove"], env=env, cwd=str(project))

        dep_dir = project / "deps" / "mylib"
        assert not (dep_dir / "feat/remove").exists()
        assert (dep_dir / "main").is_dir()
        branches = _git("branch", cwd=str(dep_dir / "main"), env=env).stdout
        assert "feat/remove" not in branches

    def test_dry_run_keeps_the_dependency_and_reports_only_its_plan(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Regression: the dry run claimed each dependency worktree was removed."""

        bare = make_bare_repo(tmp_path / "mylib.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/keep", "keep.txt", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        run_agm(["dep", "switch", "mylib", "feat/keep"], env=env, cwd=str(project))

        result = run_agm(["dep", "rm", "--all", "--dry-run", "mylib"], env=env, cwd=str(project))

        assert (project / "deps" / "mylib" / "feat/keep").is_dir()
        assert "worktree remove" in result.stdout
        assert unplanned_lines(result.stdout) == []

    def test_removes_dependency_worktree_by_directory_name(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/remove", "remove.txt", env)
        _push_branch(clone, bare, "other/remove", "other.txt", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        run_agm(["dep", "switch", "mylib", "feat/remove"], env=env, cwd=str(project))
        dep_worktree = project / "deps" / "mylib" / "feat/remove"
        _git("checkout", "other/remove", cwd=dep_worktree, env=env)

        run_agm(["dep", "rm", "mylib/feat/remove"], env=env, cwd=str(project))

        dep_dir = project / "deps" / "mylib"
        assert not dep_worktree.exists()
        branches = _git("branch", cwd=str(dep_dir / "main"), env=env).stdout
        assert "other/remove" not in branches

    def test_removes_dependency_worktree_by_branch_name(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/remove", "remove.txt", env)
        _push_branch(clone, bare, "other/remove", "other.txt", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        run_agm(["dep", "switch", "mylib", "feat/remove"], env=env, cwd=str(project))
        dep_worktree = project / "deps" / "mylib" / "feat/remove"
        _git("checkout", "other/remove", cwd=dep_worktree, env=env)

        run_agm(["dep", "rm", "mylib/other/remove"], env=env, cwd=str(project))

        assert not dep_worktree.exists()

    def test_removes_all_dependency_worktrees_and_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/remove", "remove.txt", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        run_agm(["dep", "switch", "mylib", "feat/remove"], env=env, cwd=str(project))

        run_agm(["dep", "rm", "--all", "mylib"], env=env, cwd=str(project))

        assert not (project / "deps" / "mylib").exists()

    @pytest.mark.parametrize(("remove_all", "target"), [(True, ".."), (False, "mylib/../other")])
    def test_rejects_unsafe_target_without_removing_project(
        self, tmp_path: Path, env: dict[str, str], remove_all: bool, target: str
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        repo_marker = project / "repo" / "README.md"
        dependency_marker = project / "deps" / "mylib" / "main" / "README.md"
        preserved_markers = [repo_marker, dependency_marker]
        if not remove_all:
            other_worktree = project / "deps" / "other"
            _git(
                "worktree",
                "add",
                "-b",
                "other",
                str(other_worktree),
                cwd=str(project / "deps" / "mylib" / "main"),
                env=env,
            )
            preserved_markers.append(other_worktree / "README.md")
        args = ["dep", "rm", *(["--all"] if remove_all else []), target]

        result = run_agm(args, env=env, cwd=str(project), check=False)

        assert result.returncode != 0
        assert all(marker.is_file() for marker in preserved_markers)

    def test_rejects_dependency_symlink_outside_deps(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        outside = tmp_path / "outside"
        outside_checkout = outside / "main"
        outside.mkdir()
        _git("clone", str(bare), str(outside_checkout), cwd=str(tmp_path), env=env)
        outside_worktree = outside / "feature"
        _git(
            "worktree",
            "add",
            "-b",
            "feature",
            str(outside_worktree),
            cwd=str(outside_checkout),
            env=env,
        )
        (project / "deps" / "escape").symlink_to(outside, target_is_directory=True)

        result = run_agm(["dep", "rm", "--all", "escape"], env=env, cwd=str(project), check=False)

        assert result.returncode != 0
        assert (outside_checkout / "README.md").is_file()
        assert (outside_worktree / "README.md").is_file()
        assert (project / "deps" / "mylib" / "main" / "README.md").is_file()

    def test_rejects_dependency_symlink_to_deps_root(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        deps_dir = project / "deps"
        (deps_dir / "escape").symlink_to(deps_dir, target_is_directory=True)

        result = run_agm(["dep", "rm", "--all", "escape"], env=env, cwd=str(project), check=False)

        assert result.returncode != 0
        assert (project / "repo" / "README.md").is_file()
        assert (deps_dir / "mylib" / "main" / "README.md").is_file()

    def test_remove_all_rejects_linked_worktree_outside_dependency(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        dep_main = project / "deps" / "mylib" / "main"
        outside_worktree = tmp_path / "outside-worktree"
        _git(
            "worktree",
            "add",
            "-b",
            "external",
            str(outside_worktree),
            cwd=str(dep_main),
            env=env,
        )

        result = run_agm(["dep", "rm", "--all", "mylib"], env=env, cwd=str(project), check=False)

        assert result.returncode != 0
        assert (dep_main / "README.md").is_file()
        assert (outside_worktree / "README.md").is_file()

    def test_removes_dependency_repo_via_repo_alias(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)

        run_agm(["dep", "rm", "mylib/repo"], env=env, cwd=str(project))

        assert not (project / "deps" / "mylib").exists()

    def test_removes_dependency_repo_via_main_branch_target(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)

        run_agm(["dep", "rm", "mylib/main"], env=env, cwd=str(project))

        assert not (project / "deps" / "mylib").exists()

    def test_dep_remove_long_alias(self, tmp_path: Path, env: dict[str, str]) -> None:
        """The 'dep remove' spelling works identically to 'dep rm'."""
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)

        run_agm(["dep", "remove", "mylib/repo"], env=env, cwd=str(project))

        assert not (project / "deps" / "mylib").exists()

    def test_repo_removal_fails_when_other_worktrees_exist(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "mylib.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/remove", "remove.txt", env)
        project = TestDepSwitch._setup_dep(tmp_path, bare, env)
        run_agm(["dep", "switch", "mylib", "feat/remove"], env=env, cwd=str(project))

        result = run_agm(["dep", "rm", "mylib/repo"], env=env, cwd=str(project), check=False)

        assert result.returncode != 0
        assert (project / "deps" / "mylib").is_dir()
        assert "feat/remove" in result.stderr


# ── agm sync fetch ───────────────────────────────────────────────────────────────


class TestFetch:
    """agm sync fetch: fetch repo and dependencies."""

    def test_fetches_main_repo(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        result = run_agm(["sync", "fetch"], env=env, cwd=str(project))
        assert result.returncode == 0
        assert "Fetching repo" in result.stdout

    def test_reports_an_origin_without_a_recorded_default_branch(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Regression: the command exited 1 without saying anything."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        _git("remote", "set-head", "origin", "--delete", cwd=str(project / "repo"), env=env)

        result = run_agm(["sync", "fetch"], env=env, cwd=str(project), check=False)

        assert result.returncode == 1
        assert "error: cannot determine the default branch" in result.stderr
        assert "remote set-head origin --auto" in result.stderr

    def test_fetches_dependencies(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "dep.git", env)

        project = _make_project(tmp_path, bare_main, env)

        dep_wt = project / "deps" / "mylib" / "main"
        dep_wt.mkdir(parents=True)
        make_working_repo(dep_wt, bare_dep, env)

        result = run_agm(["sync", "fetch"], env=env, cwd=str(project))
        assert result.returncode == 0
        assert "Fetching repo" in result.stdout
        assert "Fetching deps/" in result.stdout

    def test_fetch_from_repo_dir_uses_project_root(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "dep.git", env)

        project = _make_project(tmp_path, bare_main, env)
        dep_wt = project / "deps" / "mylib" / "main"
        dep_wt.mkdir(parents=True)
        make_working_repo(dep_wt, bare_dep, env)

        result = run_agm(["sync", "fetch"], env=env, cwd=str(project / "repo"))
        assert result.returncode == 0
        assert "Fetching ." in result.stdout
        assert f"Fetching {project / 'deps' / 'mylib' / 'main'}" in result.stdout

    def test_no_deps_dir_ok(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = tmp_path / "proj"
        project.mkdir()
        make_working_repo(project / "repo", bare, env)

        result = run_agm(["sync", "fetch"], env=env, cwd=str(project))
        assert result.returncode == 0
        assert "Fetching repo" in result.stdout

    def test_fetches_embedded_project_main_repo(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = make_working_repo(tmp_path / "proj", bare, env)
        (project / ".agm").mkdir()

        result = run_agm(["sync", "fetch"], env=env, cwd=str(project))

        assert result.returncode == 0
        assert "Fetching ." in result.stdout

    @pytest.mark.parametrize("command", ["fetch", "pull"])
    @pytest.mark.parametrize("repo_exists", [False, True])
    def test_error_when_repo_missing(
        self, tmp_path: Path, env: dict[str, str], command: str, repo_exists: bool
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        if repo_exists:
            (project / "repo").mkdir()

        result = run_agm(
            ["sync", command],
            env={**env, "PROJ_DIR": str(project)},
            cwd=str(project),
            check=False,
        )
        assert result.returncode != 0

    @pytest.mark.parametrize("command", ["fetch", "pull"])
    def test_prunes_deleted_main_and_dependency_worktrees(
        self, tmp_path: Path, env: dict[str, str], command: str
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        bare_dep = make_bare_repo(tmp_path / "mylib.git", env)
        project = _make_project(tmp_path, bare, env)
        run_agm(["wt", "new", "feat/deleted"], env=env, cwd=project / "repo")
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=project / "repo")
        dep_repo = project / "deps" / "mylib" / "main"
        dep_worktree = dep_repo.parent / "feat/deleted"
        _git("worktree", "add", "-b", "feat/deleted", str(dep_worktree), cwd=dep_repo, env=env)
        deleted = [
            (project / "repo", project / "worktrees" / "feat/deleted"),
            (dep_repo, dep_worktree),
        ]
        for repo, worktree in deleted:
            shutil.rmtree(worktree)
            registrations = _git("worktree", "list", "--porcelain", cwd=repo, env=env).stdout
            assert f"worktree {worktree}\n" in registrations

        run_agm(["sync", command], env=env, cwd=project / "repo")

        for repo, worktree in deleted:
            registrations = _git("worktree", "list", "--porcelain", cwd=repo, env=env).stdout
            assert f"worktree {worktree}\n" not in registrations
            assert f"worktree {repo}\n" in registrations
            assert not worktree.exists()
            _git("show-ref", "--verify", "refs/heads/feat/deleted", cwd=repo, env=env)
        # Pruning releases the branch for a replacement workspace without deleting it.
        run_agm(["wt", "new", "feat/deleted"], env=env, cwd=project / "repo")
        assert (project / "worktrees" / "feat/deleted" / "README.md").read_text() == "initial\n"

    def test_picks_up_new_remote_commits(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        # Push a new commit from a separate clone.
        other = make_working_repo(tmp_path / "other", bare, env)
        (other / "new.txt").write_text("new")
        _git("add", ".", cwd=str(other), env=env)
        _git("commit", "-m", "new commit", cwd=str(other), env=env)
        _git("push", cwd=str(other), env=env)

        run_agm(["sync", "fetch"], env=env, cwd=str(project))

        log = _git(
            "log",
            "--oneline",
            "origin/main",
            cwd=str(project / "repo"),
            env=env,
        ).stdout
        assert "new commit" in log

    def test_creates_tracking_branches_for_main_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        other = make_working_repo(tmp_path / "other", bare, env)
        _push_branch(other, bare, "feat/main-sync", "main-sync.txt", env)

        branches_before = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "feat/main-sync" not in branches_before

        run_agm(["sync", "fetch"], env=env, cwd=str(project))

        branches = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "feat/main-sync" in branches

    def test_creates_tracking_branches_using_remote_default_branch(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env, initial_branch="trunk")
        project = _make_project(tmp_path, bare, env)

        other = make_working_repo(tmp_path / "other", bare, env)
        _git("checkout", "-b", "feat/trunk-sync", cwd=str(other), env=env)
        (other / "trunk-sync.txt").write_text("trunk-sync.txt")
        _git("add", ".", cwd=str(other), env=env)
        _git("commit", "-m", "add trunk-sync.txt", cwd=str(other), env=env)
        _git("push", "-u", "origin", "feat/trunk-sync", cwd=str(other), env=env)
        _git("checkout", "trunk", cwd=str(other), env=env)

        branches_before = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "feat/trunk-sync" not in branches_before

        result = run_agm(["sync", "fetch"], env=env, cwd=str(project), check=False)

        assert result.returncode == 0
        branches = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "feat/trunk-sync" in branches

    def test_creates_tracking_branches_for_dependency_repos(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "dep.git", env)

        project = _make_project(tmp_path, bare_main, env)
        dep_wt = project / "deps" / "mylib" / "main"
        dep_wt.mkdir(parents=True)
        make_working_repo(dep_wt, bare_dep, env)

        other = make_working_repo(tmp_path / "dep-other", bare_dep, env)
        _push_branch(other, bare_dep, "feat/dep-sync", "dep-sync.txt", env)

        branches_before = _git("branch", cwd=str(dep_wt), env=env).stdout
        assert "feat/dep-sync" not in branches_before

        run_agm(["sync", "fetch"], env=env, cwd=str(project))

        branches = _git("branch", cwd=str(dep_wt), env=env).stdout
        assert "feat/dep-sync" in branches

    def test_fetches_multiple_dependencies(self, tmp_path: Path, env: dict[str, str]) -> None:
        """fetch picks up all dependencies under deps/."""
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep1 = make_bare_repo(tmp_path / "dep1.git", env)
        bare_dep2 = make_bare_repo(tmp_path / "dep2.git", env)

        project = _make_project(tmp_path, bare_main, env)
        (project / "deps" / "not-a-checkout").write_text("ignore this file\n")

        dep1_wt = project / "deps" / "dep1" / "main"
        dep1_wt.mkdir(parents=True)
        make_working_repo(dep1_wt, bare_dep1, env)

        dep2_wt = project / "deps" / "dep2" / "main"
        dep2_wt.mkdir(parents=True)
        make_working_repo(dep2_wt, bare_dep2, env)

        result = run_agm(["sync", "fetch"], env=env, cwd=str(project))
        assert result.returncode == 0
        assert "Fetching repo" in result.stdout
        assert "Fetching deps/dep1" in result.stdout
        assert "Fetching deps/dep2" in result.stdout

    def test_prunes_non_origin_remote_tracking_refs(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        bare_mirror = make_bare_repo(tmp_path / "mirror.git", env)
        project = _make_project(tmp_path, bare, env)
        repo_dir = project / "repo"

        _git("remote", "add", "mirror", str(bare_mirror), cwd=str(repo_dir), env=env)

        mirror_work = make_working_repo(tmp_path / "mirror-work", bare_mirror, env)
        _push_branch(mirror_work, bare_mirror, "feat/mirror-prune", "mirror.txt", env)

        _git("fetch", "mirror", cwd=str(repo_dir), env=env)
        assert (
            _git(
                "show-ref",
                "--verify",
                "--quiet",
                "refs/remotes/mirror/feat/mirror-prune",
                cwd=str(repo_dir),
                env=env,
                check=False,
            ).returncode
            == 0
        )

        _git(
            "push",
            "origin",
            "--delete",
            "feat/mirror-prune",
            cwd=str(mirror_work),
            env=env,
        )

        run_agm(["sync", "fetch"], env=env, cwd=str(project))

        assert (
            _git(
                "show-ref",
                "--verify",
                "--quiet",
                "refs/remotes/mirror/feat/mirror-prune",
                cwd=str(repo_dir),
                env=env,
                check=False,
            ).returncode
            != 0
        )


# ── agm sync pull ────────────────────────────────────────────────────────────────


class TestPull:
    """agm sync pull: fetch repo and dependencies, then merge every workspace."""

    def test_pulls_main_repo(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        other = make_working_repo(tmp_path / "other", bare, env)
        (other / "new.txt").write_text("new")
        _git("add", ".", cwd=str(other), env=env)
        _git("commit", "-m", "new commit", cwd=str(other), env=env)
        _git("push", cwd=str(other), env=env)

        result = run_agm(["sync", "pull"], env=env, cwd=str(project))

        assert result.returncode == 0
        assert "Fetching repo" in result.stdout
        assert "Merging repo" in result.stdout
        log = _git("log", "--oneline", cwd=str(project / "repo"), env=env).stdout
        assert "new commit" in log

    def test_pulls_main_worktrees(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        worktree = project / "worktrees" / "feat/app"
        _git(
            "worktree",
            "add",
            "-b",
            "feat/app",
            str(worktree),
            cwd=str(project / "repo"),
            env=env,
        )
        _git("push", "-u", "origin", "feat/app", cwd=str(worktree), env=env)

        other = make_working_repo(tmp_path / "other", bare, env)
        _git("checkout", "feat/app", cwd=str(other), env=env)
        (other / "remote-worktree.txt").write_text("remote worktree")
        _git("add", ".", cwd=str(other), env=env)
        _git("commit", "-m", "update worktree branch", cwd=str(other), env=env)
        _git("push", cwd=str(other), env=env)

        result = run_agm(["sync", "pull"], env=env, cwd=str(project))

        assert result.returncode == 0
        assert "Merging worktrees/feat/app" in result.stdout
        assert (worktree / "remote-worktree.txt").read_text() == "remote worktree"

    def test_pulls_dependencies_and_dependency_worktrees(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "dep.git", env)
        project = _make_project(tmp_path, bare_main, env)
        dep_repo = project / "deps" / "mylib" / "main"
        dep_repo.parent.mkdir(parents=True)
        make_working_repo(dep_repo, bare_dep, env)
        dep_worktree = project / "deps" / "mylib" / "feat/dep"
        _git(
            "worktree",
            "add",
            "-b",
            "feat/dep",
            str(dep_worktree),
            cwd=str(dep_repo),
            env=env,
        )
        _git("push", "-u", "origin", "feat/dep", cwd=str(dep_worktree), env=env)

        dep_other = make_working_repo(tmp_path / "dep-other", bare_dep, env)
        (dep_other / "main-remote.txt").write_text("main remote")
        _git("add", ".", cwd=str(dep_other), env=env)
        _git("commit", "-m", "update dependency main", cwd=str(dep_other), env=env)
        _git("push", cwd=str(dep_other), env=env)
        _git("checkout", "feat/dep", cwd=str(dep_other), env=env)
        (dep_other / "dep-worktree-remote.txt").write_text("dep worktree remote")
        _git("add", ".", cwd=str(dep_other), env=env)
        _git("commit", "-m", "update dependency worktree", cwd=str(dep_other), env=env)
        _git("push", cwd=str(dep_other), env=env)

        result = run_agm(["sync", "pull"], env=env, cwd=str(project))

        assert result.returncode == 0
        assert "Fetching deps/mylib/" in result.stdout
        assert "Merging deps/mylib/main" in result.stdout
        assert "Merging deps/mylib/feat/dep" in result.stdout
        assert (dep_repo / "main-remote.txt").read_text() == "main remote"
        assert (dep_worktree / "dep-worktree-remote.txt").read_text() == "dep worktree remote"

    @pytest.mark.parametrize("conflicting_checkout", [0, 2], ids=["main", "dependency"])
    def test_conflict_stops_later_merges_and_pull_resumes_after_resolution(
        self, tmp_path: Path, env: dict[str, str], conflicting_checkout: int
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        bare_dep = make_bare_repo(tmp_path / "mylib.git", env)
        project = _make_project(tmp_path, bare, env)
        repo = project / "repo"
        run_agm(["wt", "new", "feat/app"], env=env, cwd=repo)
        workspace = project / "worktrees" / "feat/app"
        _git("push", "-u", "origin", "feat/app", cwd=workspace, env=env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=repo)
        dep_repo = project / "deps" / "mylib" / "main"
        dep_workspace = dep_repo.parent / "feat/lib"
        _git("worktree", "add", "-b", "feat/lib", str(dep_workspace), cwd=dep_repo, env=env)
        _git("push", "-u", "origin", "feat/lib", cwd=dep_workspace, env=env)
        outside = tmp_path / "outside"
        _git("worktree", "add", "-b", "feat/outside", str(outside), cwd=repo, env=env)
        _git("push", "-u", "origin", "feat/outside", cwd=outside, env=env)
        other = make_working_repo(tmp_path / "other", bare, env)
        dep_other = make_working_repo(tmp_path / "dep-other", bare_dep, env)
        checkouts = [repo, workspace, dep_repo, dep_workspace]
        branches = ["main", "feat/app", "main", "feat/lib"]
        conflict = checkouts[conflicting_checkout]
        (conflict / "README.md").write_text("local edit\n")
        _git("add", "README.md", cwd=conflict, env=env)
        _git("commit", "-m", "local edit", cwd=conflict, env=env)
        original_heads = [_git("rev-parse", "HEAD", cwd=p, env=env).stdout for p in checkouts]
        outside_head = _git("rev-parse", "HEAD", cwd=outside, env=env).stdout
        remote_heads: list[str] = []
        for publisher, branch in [
            (other, "main"),
            (other, "feat/app"),
            (dep_other, "main"),
            (dep_other, "feat/lib"),
            (other, "feat/outside"),
        ]:
            _git("checkout", branch, cwd=publisher, env=env)
            (publisher / "README.md").write_text(f"remote edit on {branch}\n")
            _git("add", "README.md", cwd=publisher, env=env)
            _git("commit", "-m", "remote edit", cwd=publisher, env=env)
            _git("push", cwd=publisher, env=env)
            remote_heads.append(_git("rev-parse", "HEAD", cwd=publisher, env=env).stdout)

        result = run_agm(["sync", "pull"], env=env, cwd=repo, check=False)

        assert result.returncode != 0
        unmerged = _git("diff", "--name-only", "--diff-filter=U", cwd=conflict, env=env)
        assert unmerged.stdout.splitlines() == ["README.md"]
        assert (
            _git("rev-parse", "MERGE_HEAD", cwd=conflict, env=env).stdout
            == remote_heads[conflicting_checkout]
        )
        for index, checkout in enumerate(checkouts):
            # Fetch finishes for every repo even when an earlier merge will conflict.
            assert (
                _git("rev-parse", "@{upstream}", cwd=checkout, env=env).stdout
                == remote_heads[index]
            )
            expected = (
                remote_heads[index] if index < conflicting_checkout else original_heads[index]
            )
            assert _git("rev-parse", "HEAD", cwd=checkout, env=env).stdout == expected
        assert _git("rev-parse", "@{upstream}", cwd=outside, env=env).stdout == remote_heads[-1]
        assert _git("rev-parse", "HEAD", cwd=outside, env=env).stdout == outside_head

        (conflict / "README.md").write_text("resolved edit\n")
        _git("add", "README.md", cwd=conflict, env=env)
        _git("commit", "-m", "resolve conflict", cwd=conflict, env=env)
        run_agm(["sync", "pull"], env=env, cwd=repo)

        for index, checkout in enumerate(checkouts):
            assert not _git("status", "--porcelain", cwd=checkout, env=env).stdout
            _git(
                "merge-base",
                "--is-ancestor",
                remote_heads[index].strip(),
                "HEAD",
                cwd=checkout,
                env=env,
            )
            expected_content = (
                "resolved edit\n" if checkout == conflict else f"remote edit on {branches[index]}\n"
            )
            assert (checkout / "README.md").read_text() == expected_content
        assert _git("rev-parse", "HEAD", cwd=outside, env=env).stdout == outside_head
        assert (outside / "README.md").read_text() == "initial\n"


# ── agm init ────────────────────────────────────────────────────────────────


class TestInit:
    """agm init: initialise new projects."""

    def test_init_with_url_only(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "myproject.git", env)
        proj = tmp_path / "myproject"
        proj.mkdir()

        run_agm(["init", str(bare)], env=env, cwd=str(proj))

        assert proj.is_dir()
        assert (proj / "repo" / "README.md").exists()
        assert ".agent-files" in (proj / "repo" / ".gitignore").read_text().splitlines()
        assert not (proj / "myproject").exists()

    def test_init_clone_with_url_only_uses_derived_directory(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "myproject.git", env)

        run_agm(["init", "--clone", str(bare)], env=env, cwd=str(tmp_path))

        assert (tmp_path / "myproject" / "repo" / "README.md").exists()

    def test_init_with_name_and_url(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "repo.git", env)

        run_agm(
            ["init", "custom-name", str(bare)],
            env=env,
            cwd=str(tmp_path),
        )

        assert (tmp_path / "custom-name" / "repo" / "README.md").exists()

    def test_creates_directory_structure(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "proj.git", env)
        proj = tmp_path / "proj"
        proj.mkdir()

        run_agm(["init", str(bare)], env=env, cwd=str(proj))

        for d in ("repo", "deps", "worktrees", "notes", "config"):
            assert (proj / d).is_dir(), f"{d}/ should exist"

    def test_creates_config_templates(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "proj.git", env)
        proj = tmp_path / "proj"
        proj.mkdir()

        run_agm(["init", str(bare)], env=env, cwd=str(proj))

        assert (proj / "config" / "env.sh").exists()
        assert (proj / "config" / "setup.sh").exists()
        assert os.access(proj / "config" / "setup.sh", os.X_OK)

    def test_init_initializes_config_and_notes_git_repositories(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "proj.git", env)
        proj = tmp_path / "proj"
        proj.mkdir()

        run_agm(["init", str(bare)], env=env, cwd=str(proj))

        assert (proj / "config" / ".git").is_dir()
        assert (proj / "notes" / ".git").is_dir()

    def test_init_updates_existing_dependency_toml_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """A first init declares the dependencies already checked out for main."""
        project = tmp_path / "proj"
        dep_bare = make_bare_repo(tmp_path / "my-lib.git", env)
        dep = project / "deps" / "my-lib" / "main"
        dep.parent.mkdir(parents=True)
        _git("clone", str(dep_bare), str(dep), cwd=str(tmp_path), env=env)

        run_agm(["init", "proj"], env=env, cwd=str(tmp_path))

        with (project / "config" / "config.toml").open("rb") as handle:
            parsed = cast(dict[str, object], tomllib.load(handle))
        assert parsed.get("deps") == {"my-lib": "main"}

    def test_reinit_keeps_a_branch_workspaces_dependency_out_of_the_other_configs(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Regression: re-running init declared every dependency on disk for main."""
        bare = make_bare_repo(tmp_path / "proj.git", env)
        bare_dep = make_bare_repo(tmp_path / "lib.git", env)
        run_agm(["init", "proj", str(bare)], env=env, cwd=str(tmp_path))
        project = tmp_path / "proj"
        for branch in ("dep-owner", "unrelated"):
            run_agm(["wt", "new", branch], env=env, cwd=str(project / "repo"))
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "worktrees/dep-owner"))

        def configs() -> dict[Path, str]:
            return {
                path: path.read_text(encoding="utf-8")
                for path in (project / "config").rglob("config.toml")
            }

        before = configs()

        run_agm(["init", "proj"], env=env, cwd=str(tmp_path))

        assert configs() == before

    def test_init_with_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "proj.git", env)
        proj = tmp_path / "proj"
        proj.mkdir()

        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "dev", "dev.txt", env)

        run_agm(
            ["init", "-b", "dev", str(bare)],
            env=env,
            cwd=str(proj),
        )

        assert (proj / "repo" / "dev.txt").exists()
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(proj / "repo"),
            env=env,
        ).stdout.strip()
        assert head == "dev"

    def test_init_branch_without_repo_url_errors(self, tmp_path: Path, env: dict[str, str]) -> None:
        result = run_agm(
            ["init", "-b", "dev", "proj"],
            env=env,
            cwd=str(tmp_path),
            check=False,
        )

        assert result.returncode != 0
        assert "--branch" in result.stderr
        assert "REPO_URL" in result.stderr
        assert not (tmp_path / "proj").exists()

    def test_error_when_repo_not_empty(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "proj.git", env)

        proj = tmp_path / "proj"
        (proj / "repo").mkdir(parents=True)
        (proj / "repo" / "existing.txt").write_text("exists")

        result = run_agm(
            ["init", str(bare)],
            env=env,
            cwd=str(proj),
            check=False,
        )
        assert result.returncode != 0
        assert "already exists" in result.stderr

    def test_init_with_nonexistent_branch(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "proj.git", env)
        project = tmp_path / "proj"
        project.mkdir()

        result = run_agm(
            ["init", "-b", "no-such-branch", str(bare)],
            env=env,
            cwd=str(project),
            check=False,
        )
        assert result.returncode != 0
        assert "no-such-branch" in result.stderr.lower() or result.returncode == 128

    def test_init_without_url_initializes_split_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        run_agm(["init", "myproj"], env=env, cwd=str(tmp_path))

        proj = tmp_path / "myproj"
        for d in ("repo", "deps", "worktrees", "notes", "scripts", "config"):
            assert (proj / d).is_dir()
        assert (proj / "repo" / ".git").is_dir()
        assert ".agent-files" in (proj / "repo" / ".gitignore").read_text().splitlines()
        assert (proj / "config" / ".git").is_dir()
        assert (proj / "notes" / ".git").is_dir()
        assert (proj / "scripts" / ".git").is_dir()

    def test_init_no_scripts_git_skips_the_scripts_repository(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        run_agm(["init", "--no-scripts-git", "myproj"], env=env, cwd=str(tmp_path))

        proj = tmp_path / "myproj"
        assert (proj / "scripts").is_dir()
        assert not (proj / "scripts" / ".git").exists()
        assert (proj / "notes" / ".git").is_dir()

    def test_init_no_repo_git_skips_split_repo_git_init(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        run_agm(["init", "--no-repo-git", "myproj"], env=env, cwd=str(tmp_path))

        proj = tmp_path / "myproj"
        assert (proj / "repo").is_dir()
        assert not (proj / "repo" / ".git").exists()
        assert not (proj / "repo" / ".gitignore").exists()
        assert (proj / "config" / ".git").is_dir()
        assert (proj / "notes" / ".git").is_dir()

    def test_init_no_git_init_skips_all_init_created_git_repositories(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        run_agm(["init", "--no-git-init", "myproj"], env=env, cwd=str(tmp_path))

        proj = tmp_path / "myproj"
        assert (proj / "repo").is_dir()
        assert not (proj / "repo" / ".git").exists()
        assert not (proj / "config" / ".git").exists()
        assert not (proj / "notes" / ".git").exists()
        assert not (proj / "scripts" / ".git").exists()

    def test_init_initializes_current_directory_for_workspace_layout(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = tmp_path / "myproj"
        project.mkdir()

        run_agm(["init"], env=env, cwd=str(project))

        for dirname in ("repo", "deps", "worktrees", "notes", "config"):
            assert (project / dirname).is_dir()
        assert (project / "repo" / ".git").is_dir()
        assert not (project / "myproj").exists()

    def test_init_dry_run_prints_operations_without_creating_project(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = tmp_path / "sample"

        result = run_agm(["init", "sample", "--dry-run"], env=env, cwd=str(tmp_path))

        assert result.returncode == 0
        assert not project.exists()
        assert "dry-run: agm mkdir" in result.stdout
        assert "dry-run: agm write-file" in result.stdout
        assert "dry-run: agm chmod" in result.stdout
        assert unplanned_lines(result.stdout) == []

    def test_init_auto_detects_embedded_layout_for_existing_git_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "proj.git", env)
        project = make_working_repo(tmp_path / "proj", bare, env)

        result = run_agm(["init"], env=env, cwd=str(project))

        assert "git repo detected, choosing embedded layout" in result.stdout.lower()
        assert (project / ".agm" / "config").is_dir()
        assert (project / ".agm" / "deps").is_dir()
        assert (project / ".agm" / "notes").is_dir()
        assert (project / ".agm" / "worktrees").is_dir()
        assert not (project / "config").exists()
        assert not (project / "deps").exists()

    def test_init_commits_gitignore_in_unborn_embedded_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        _git("init", "-b", "main", cwd=project, env=env)

        result = run_agm(["init"], env=env, cwd=project)

        assert result.returncode == 0
        assert _git("status", "--porcelain", cwd=project, env=env).stdout == ""
        assert _git("rev-list", "--count", "HEAD", cwd=project, env=env).stdout.strip() == "1"
        committed_gitignore = _git("show", "HEAD:.gitignore", cwd=project, env=env).stdout
        assert committed_gitignore.splitlines() == [".agm", ".agent-files"]

    def test_init_workspace_overrides_existing_git_repo(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "proj.git", env)
        project = make_working_repo(tmp_path / "proj", bare, env)

        result = run_agm(["init", "--split"], env=env, cwd=str(project))

        assert "git repo detected" not in result.stdout.lower()
        assert (project / "repo").is_dir()
        assert (project / "config").is_dir()

    def test_init_embedded_with_url_only(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "embedded.git", env)
        proj = tmp_path / "embedded"
        proj.mkdir()

        run_agm(["init", "--embedded", str(bare)], env=env, cwd=str(proj))

        assert (proj / ".git").is_dir()
        assert (proj / ".agm").is_dir()
        assert (proj / ".agm" / "config").is_dir()
        assert (proj / ".agm" / "deps").is_dir()
        assert (proj / ".agm" / "notes").is_dir()
        assert (proj / ".agm" / "worktrees").is_dir()
        assert (proj / ".agm" / "config" / ".git").is_dir()
        assert (proj / ".agm" / "notes" / ".git").is_dir()
        assert (proj / ".agm" / "scripts" / ".git").is_dir()
        gitignore_lines = (proj / ".gitignore").read_text().splitlines()
        assert ".agm" in gitignore_lines
        assert ".agent-files" in gitignore_lines
        assert (proj / "README.md").exists()
        assert (proj / "config").exists() is False
        assert (proj / "deps").exists() is False

    def test_init_embedded_without_url_creates_structure_only(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        run_agm(["init", "--embedded", "myproj"], env=env, cwd=str(tmp_path))

        proj = tmp_path / "myproj"
        assert proj.is_dir()
        assert (proj / ".agm").is_dir()
        assert (proj / ".agm" / "deps").is_dir()
        assert (proj / ".agm" / "notes").is_dir()
        assert (proj / ".agm" / "config").is_dir()
        assert (proj / ".agm" / "worktrees").is_dir()
        assert (proj / ".agm" / "config" / ".git").is_dir()
        assert (proj / ".agm" / "notes" / ".git").is_dir()
        gitignore_lines = (proj / ".gitignore").read_text().splitlines()
        assert ".agm" in gitignore_lines
        assert ".agent-files" in gitignore_lines
        assert not (proj / "repo").exists()
        assert not (proj / "worktrees").exists()
        assert not (proj / "config").exists()

    def test_init_without_args_initializes_current_directory(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        run_agm(["init"], env=env, cwd=str(tmp_path))

        assert (tmp_path / "repo").is_dir()
        assert (tmp_path / "config" / ".git").is_dir()

    def test_config_templates_are_not_overwritten(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        run_agm(["init", "myproj"], env=env, cwd=str(tmp_path))

        proj = tmp_path / "myproj"
        (proj / "config" / "env.sh").write_text("CUSTOM=1")

        run_agm(["init", "myproj"], env=env, cwd=str(tmp_path))

        assert (proj / "config" / "env.sh").read_text() == "CUSTOM=1"


# ── agm run ─────────────────────────────────────────────────────────────────


class TestSandbox:
    """agm run: sandbox execution."""

    @staticmethod
    def _make_fake_srt(directory: Path, env: dict[str, str]) -> None:
        """Create a fake ``srt`` (Anthropic Sandbox Runtime) binary.

        Real srt interface::

            srt --settings FILE -- COMMAND [ARGS...]

        The real ``srt``:
          1. Reads the JSON settings file specified by ``--settings``.
          2. Creates a sandboxed environment per those settings (bwrap).
          3. Executes ``COMMAND [ARGS...]`` inside the sandbox.
          4. Exits with the command's exit code.

        This mock:
          1. Captures the ``--settings`` file path.
          2. Prints ``SETTINGS:<contents>`` so tests can verify settings
             merging/patching via :func:`_srt_settings`.
          3. Captures the command after the ``--`` separator.
          4. Prints ``COMMAND:<args>`` so tests can verify command
             forwarding via :func:`_srt_command`.
          5. Exits 0.
        """
        directory.mkdir(parents=True, exist_ok=True)
        TestSandbox._make_fake_systemd_run(directory, env)
        srt = directory / "srt"
        srt.write_text(
            "#!/bin/bash\n"
            "# Mock srt — see _make_fake_srt docstring for correspondence\n"
            "# to real srt behaviour.\n"
            'settings_file=""\n'
            "while [[ $# -gt 0 ]]; do\n"
            '  case "$1" in\n'
            "    --settings)\n"
            "      shift\n"
            '      settings_file="$1"\n'
            "      shift\n"
            "      ;;\n"
            "    --)\n"
            "      shift\n"
            "      break\n"
            "      ;;\n"
            "    *) shift ;;\n"
            "  esac\n"
            "done\n"
            'if [[ -n "$settings_file" && -f "$settings_file" ]]; then\n'
            '  echo "SETTINGS:$(cat "$settings_file")"\n'
            "fi\n"
            "if [[ $# -gt 0 ]]; then\n"
            '  echo "COMMAND:$*"\n'
            "fi\n"
            "exit 0\n"
        )
        srt.chmod(srt.stat().st_mode | stat.S_IEXEC)
        env["PATH"] = str(directory) + ":" + env["PATH"]

    @staticmethod
    def _make_fake_systemd_run(directory: Path, env: dict[str, str]) -> None:
        """Create a fake ``systemd-run`` that logs and forwards to the command."""
        directory.mkdir(parents=True, exist_ok=True)
        systemd_run = directory / "systemd-run"
        systemd_run.write_text(
            "#!/bin/bash\n"
            'echo "SYSTEMD_RUN:$*"\n'
            "while [[ $# -gt 0 ]]; do\n"
            '  case "$1" in\n'
            "    --user|--scope)\n"
            "      shift\n"
            "      ;;\n"
            "    -q)\n"
            "      shift\n"
            "      ;;\n"
            "    -p)\n"
            "      shift 2\n"
            "      ;;\n"
            "    --unit)\n"
            "      shift 2\n"
            "      ;;\n"
            "    *)\n"
            '      exec "$@"\n'
            "      ;;\n"
            "  esac\n"
            "done\n"
            "exit 0\n"
        )
        systemd_run.chmod(systemd_run.stat().st_mode | stat.S_IEXEC)
        env["PATH"] = str(directory) + ":" + env["PATH"]

    def test_sandboxed_run_without_fake_srt_fails_without_invoking_real_srt(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        # With no fake ``srt`` installed and no sandbox settings file, a
        # sandboxed ``agm run`` must fail.  The e2e install fixture installs a
        # hard-failing ``srt`` guard shim (see ``_agm_install``) that shadows
        # any *real* ``srt`` on the developer's PATH, so this can never reach a
        # real sandbox runtime: it fails at settings resolution instead.
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(
            ["run", "echo", "hi"],
            env=env,
            cwd=str(work),
            check=False,
        )
        assert result.returncode != 0
        # No real srt was invoked: either the guard shim intercepted it or, when
        # the shim passes the installed-check, settings resolution fails cleanly.
        assert (
            "srt is not installed" in result.stderr
            or "no sandbox settings file found" in result.stderr
        )
        assert "hi" not in result.stdout

    def test_help_when_command_missing(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        result = run_agm(
            ["run"],
            env=env,
            cwd=str(tmp_path),
            check=False,
        )
        assert result.returncode == 0
        assert result.stderr == ""
        assert "agm run" in result.stdout
        assert "COMMAND" in result.stdout

    def test_no_sandbox_runs_command_without_srt_or_settings(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(
            ["run", "--no-sandbox", "python3", "-c", 'print("hello")'],
            env=env,
            cwd=str(work),
        )
        assert result.returncode == 0
        assert result.stdout.strip() == "hello"
        assert result.stderr == ""

    def test_error_when_no_settings_file(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(
            ["run", "echo", "hi"],
            env=env,
            cwd=str(work),
            check=False,
        )
        assert result.returncode != 0
        assert "no sandbox settings file found" in result.stderr.lower()

    def test_uses_home_settings(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        sandbox_dir = home / ".agm" / "sandbox"
        sandbox_dir.mkdir(parents=True)
        settings = _settings(network=_network_settings("example.com"))
        (sandbox_dir / "echo.json").write_text(json.dumps(settings))

        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        parsed = _srt_settings(result)
        assert parsed["network"]["allowedDomains"] == ["example.com"]

    def test_uses_local_settings(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(
            json.dumps(_settings(filesystem=_filesystem_settings(".")))
        )

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        parsed = _srt_settings(result)
        assert parsed["filesystem"]["allowWrite"] == ["."]

    def test_falls_back_to_default_when_command_settings_missing(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "default.json").write_text(
            json.dumps(_settings(filesystem=_filesystem_settings(".")))
        )

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        parsed = _srt_settings(result)
        assert parsed["filesystem"]["allowWrite"] == ["."]

    def test_uses_proj_dir_sandbox_settings(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        proj_dir = tmp_path / "project"
        (proj_dir / "config" / "sandbox").mkdir(parents=True)
        (proj_dir / "config" / "sandbox" / "echo.json").write_text(
            json.dumps(_settings(network=_network_settings("proj.com")))
        )

        work = tmp_path / "work"
        work.mkdir()
        env["PROJ_DIR"] = str(proj_dir)

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        parsed = _srt_settings(result)
        assert parsed["network"]["allowedDomains"] == ["proj.com"]

    def test_merges_home_and_local_settings(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        home_sandbox = home / ".agm" / "sandbox"
        home_sandbox.mkdir(parents=True)
        (home_sandbox / "echo.json").write_text(
            json.dumps(
                _settings(
                    network=_network_settings("home.com"),
                    filesystem=_filesystem_settings("/home"),
                )
            )
        )

        work = tmp_path / "work"
        work.mkdir()
        local_sandbox = work / ".sandbox"
        local_sandbox.mkdir()
        (local_sandbox / "echo.json").write_text(
            json.dumps(_settings(network=_network_settings("local.com")))
        )

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0

        merged = _srt_settings(result)
        assert merged["network"]["allowedDomains"] == ["home.com", "local.com"]
        assert merged["filesystem"]["allowWrite"] == ["/home"]

    def test_merges_proj_dir_and_cwd_settings(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        proj_dir = tmp_path / "project"
        (proj_dir / "config" / "sandbox").mkdir(parents=True)
        (proj_dir / "config" / "sandbox" / "echo.json").write_text(
            json.dumps(
                _settings(
                    network=_network_settings("proj.com"),
                    filesystem=_filesystem_settings("/proj"),
                )
            )
        )

        work = tmp_path / "work"
        work.mkdir()
        local_sandbox = work / ".sandbox"
        local_sandbox.mkdir()
        (local_sandbox / "echo.json").write_text(
            json.dumps(_settings(network=_network_settings("local.com")))
        )
        env["PROJ_DIR"] = str(proj_dir)

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0

        merged = _srt_settings(result)
        assert merged["network"]["allowedDomains"] == ["proj.com", "local.com"]
        assert merged["filesystem"]["allowWrite"] == [
            "/proj",
            str(proj_dir / "notes"),
            str(proj_dir / "scripts"),
            str(proj_dir / "deps"),
            str(proj_dir / ".git"),
        ]

    def test_merge_overrides_ignore_violations(self, tmp_path: Path, env: dict[str, str]) -> None:
        """ignoreViolations in local should completely replace home's."""
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        home_sandbox = home / ".agm" / "sandbox"
        home_sandbox.mkdir(parents=True)
        (home_sandbox / "echo.json").write_text(
            json.dumps(
                _settings(
                    ignore_violations={"ruleA": ["/a"]},
                    network=_network_settings(),
                )
            )
        )

        work = tmp_path / "work"
        work.mkdir()
        local_sandbox = work / ".sandbox"
        local_sandbox.mkdir()
        (local_sandbox / "echo.json").write_text(
            json.dumps(_settings(ignore_violations={"ruleB": ["/b"]}))
        )

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        merged = _srt_settings(result)
        # Local ignoreViolations replaces (not merges with) home.
        assert merged["ignoreViolations"] == {"ruleB": ["/b"]}

    def test_merge_overrides_allow_pty_and_weaker_sandbox(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """allowPty and enableWeakerNestedSandbox can be overridden by local."""
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        home_sandbox = home / ".agm" / "sandbox"
        home_sandbox.mkdir(parents=True)
        (home_sandbox / "echo.json").write_text(
            json.dumps(
                _settings(
                    allow_pty=True,
                    enable_weaker_nested_sandbox=False,
                    network=_network_settings(),
                )
            )
        )

        work = tmp_path / "work"
        work.mkdir()
        local_sandbox = work / ".sandbox"
        local_sandbox.mkdir()
        (local_sandbox / "echo.json").write_text(
            json.dumps(
                _settings(
                    allow_pty=False,
                    enable_weaker_nested_sandbox=True,
                )
            )
        )

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        merged = _srt_settings(result)
        assert merged["allowPty"] is False
        assert merged["enableWeakerNestedSandbox"] is True

    def test_explicit_settings_file(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sf = work / "custom.json"
        sf.write_text(json.dumps(_settings(network=_network_settings("custom.com"))))

        result = run_agm(
            ["run", "-f", str(sf), "echo", "hi"],
            env=env,
            cwd=str(work),
        )
        assert result.returncode == 0
        merged = _srt_settings(result)
        assert merged["network"]["allowedDomains"] == ["custom.com"]

    def test_explicit_settings_file_not_found(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        result = run_agm(
            ["run", "-f", "/nonexistent.json", "echo"],
            env=env,
            cwd=str(tmp_path),
            check=False,
        )
        assert result.returncode != 0
        assert "not found" in result.stderr.lower()

    def test_proj_dir_patching(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        project = tmp_path / "project"
        (project / "repo").mkdir(parents=True)
        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(
            json.dumps(_settings(filesystem=_filesystem_settings(".")))
        )

        env["PROJ_DIR"] = str(project)

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        parsed = _srt_settings(result)
        assert str(project / "notes") in parsed["filesystem"]["allowWrite"]
        assert str(project / "deps") in parsed["filesystem"]["allowWrite"]
        assert str(project / "repo" / ".git") in parsed["filesystem"]["allowWrite"]
        assert str(project) not in parsed["filesystem"]["allowWrite"]

    def test_no_patch_flag(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        project = tmp_path / "project"
        (project / "repo").mkdir(parents=True)
        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(
            json.dumps(_settings(filesystem=_filesystem_settings(".")))
        )

        env["PROJ_DIR"] = str(project)

        result = run_agm(
            ["run", "--no-patch", "echo", "hi"],
            env=env,
            cwd=str(work),
        )
        assert result.returncode == 0
        parsed = _srt_settings(result)
        assert str(project) not in parsed["filesystem"]["allowWrite"]
        assert str(project / "notes") not in parsed["filesystem"]["allowWrite"]
        assert str(project / "deps") not in parsed["filesystem"]["allowWrite"]
        assert str(project / "repo" / ".git") not in parsed["filesystem"]["allowWrite"]

    def test_invalid_option(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        result = run_agm(
            ["run", "--bad-opt", "echo"],
            env=env,
            cwd=str(tmp_path),
            check=False,
        )
        assert result.returncode != 0
        assert "unrecognized" in result.stderr.lower() or "bad-opt" in result.stderr

    def test_f_and_no_patch_together(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sf = work / "custom.json"
        sf.write_text(json.dumps(_settings(filesystem=_filesystem_settings("/x"))))

        env["PROJ_DIR"] = "/proj"

        result = run_agm(
            ["run", "--no-patch", "-f", str(sf), "echo"],
            env=env,
            cwd=str(work),
        )
        assert result.returncode == 0
        parsed = _srt_settings(result)
        assert parsed["filesystem"]["allowWrite"] == ["/x"]
        assert "/proj/notes" not in parsed["filesystem"]["allowWrite"]
        assert "/proj/deps" not in parsed["filesystem"]["allowWrite"]

    def test_run_forwards_command_to_srt(self, tmp_path: Path, env: dict[str, str]) -> None:
        """The command after agm run options is forwarded to srt."""
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "npm.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(
            ["run", "--no-pty", "npm", "test", "--coverage"],
            env=env,
            cwd=str(work),
        )
        assert result.returncode == 0
        _assert_systemd_run_command(
            result,
            memory_limit="32G",
            swap_limit="0",
            inner_command=f"srt --settings {work / '.sandbox' / 'npm.json'} -- npm test --coverage",
        )
        assert _srt_command(result) == "npm test --coverage"

    @pytest.mark.parametrize("use_alias", [False, True])
    def test_sandboxed_codex_does_not_use_the_host_daemon(
        self, tmp_path: Path, env: dict[str, str], use_alias: bool
    ) -> None:
        self._make_fake_srt(tmp_path / "bin", env)
        home_config = Path(env["HOME"]) / ".agm"
        home_config.mkdir(parents=True)
        command = str(tmp_path / "bin" / "codex")
        if use_alias:
            (home_config / "config.toml").write_text('[run.coding]\nalias = "codex --yolo"\n')
            command = "coding"
        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(
            ["run", "--no-pty", "-f", str(settings), command, "resume", "session-id"],
            env=env,
            cwd=tmp_path,
        )

        forwarded = shlex.split(_srt_command(result))
        assert forwarded[1] == "--no-daemon"
        assert forwarded[-2:] == ["resume", "session-id"]
        assert ("--yolo" in forwarded) is use_alias

    def test_run_preserves_srt_command_arguments(self, tmp_path: Path, env: dict[str, str]) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        srt = bin_dir / "srt"
        # Like the real srt, it passes on each argument unchanged.
        srt.write_text('#!/bin/bash\nwhile [[ "$1" != "--" ]]; do shift; done\nshift\nexec "$@"\n')
        srt.chmod(0o755)
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps(_settings(allow_pty=True)))
        script = tmp_path / "args.py"
        script.write_text(
            "#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n"
        )
        script.chmod(0o755)
        arguments = ["AA BB CC", "", "it's $HOME; echo hi", "x*y", "--flag", "plain"]

        result = run_agm(
            [
                "run",
                "--no-memory-limit",
                "--no-swap-limit",
                "-f",
                str(settings),
                str(script),
                *arguments,
            ],
            env=env,
            cwd=str(tmp_path),
        )

        assert json.loads(result.stdout) == arguments

    def test_run_memory_flag_overrides_config(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text(
            '[run]\nmemory = "10G"\n[run.echo]\nmemory = "5G"\n'
        )

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(["run", "--pty", "--memory", "2G", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        _assert_systemd_run_command(
            result,
            memory_limit="2G",
            swap_limit="0",
            inner_command=f"srt --settings {work / '.sandbox' / 'echo.json'} -- echo hi",
        )

    def test_run_dry_run_summarizes_resolved_config_and_sandbox_settings(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text(
            '[run]\nmemory = "10G"\n[run.echo]\nalias = "printf"\nmemory = "5G"\n'
        )
        (home / ".agm" / "sandbox").mkdir(parents=True)
        (home / ".agm" / "sandbox" / "echo.json").write_text(
            json.dumps(_settings(network=_network_settings("home.com")))
        )

        proj_dir = tmp_path / "project"
        (proj_dir / "config" / "sandbox").mkdir(parents=True)
        (proj_dir / "config" / "sandbox" / "printf.json").write_text(
            json.dumps(_settings(filesystem=_filesystem_settings("/proj")))
        )

        work = tmp_path / "work"
        work.mkdir()
        (work / ".sandbox").mkdir()
        (work / ".sandbox" / "printf.json").write_text(json.dumps(_settings(allow_pty=True)))
        env["PROJ_DIR"] = str(proj_dir)

        result = run_agm(["run", "--dry-run", "echo", "hi"], env=env, cwd=str(work))

        assert result.returncode == 0
        assert "dry-run: run configuration" in result.stdout
        assert f"dry-run:   cwd: {work}" in result.stdout
        assert "dry-run:   sandbox: enabled" in result.stdout
        assert "dry-run:   patch proj dir: enabled" in result.stdout
        assert "dry-run:   command name: echo" in result.stdout
        assert "dry-run:   alias command: printf" in result.stdout
        assert "dry-run:   memory limit: 5G" in result.stdout
        assert "dry-run: sandbox configuration" in result.stdout
        assert "dry-run:   settings source: merged" in result.stdout
        assert f"{home / '.agm' / 'sandbox' / 'echo.json'}" in result.stdout
        assert f"{proj_dir / 'config' / 'sandbox' / 'printf.json'}" in result.stdout
        assert ".sandbox/printf.json" in result.stdout
        assert f"dry-run:   patch proj dir path: {proj_dir}" in result.stdout
        assert "dry-run: command [sandbox]:" in result.stdout
        assert unplanned_lines(result.stdout) == []
        assert "systemd-run --user --scope -q -p MemoryMax=5G" in result.stdout
        assert "srt --settings" in result.stdout
        assert "-- printf hi" in result.stdout

    def test_run_dry_run_no_sandbox_summarizes_resolved_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[run.echo]\nalias = "printf"\nmemory = "5G"\n')

        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(
            ["run", "--dry-run", "--no-sandbox", "echo", "hi"],
            env=env,
            cwd=str(work),
        )

        assert result.returncode == 0
        assert "dry-run: run configuration" in result.stdout
        assert "dry-run:   sandbox: disabled" in result.stdout
        assert "dry-run:   command name: echo" in result.stdout
        assert "dry-run:   alias command: printf" in result.stdout
        assert "dry-run:   memory limit: disabled" in result.stdout
        assert "dry-run: command [run]:" in result.stdout
        assert unplanned_lines(result.stdout) == []
        assert "(cd " in result.stdout
        assert "printf hi" in result.stdout

    def test_run_command_memory_overrides_run_default(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text(
            '[run]\nmemory = "10G"\n[run.echo]\nmemory = "5G"\n'
        )

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        _assert_systemd_run_command(
            result,
            memory_limit="5G",
            swap_limit="0",
            inner_command=f"srt --settings {work / '.sandbox' / 'echo.json'} -- echo hi",
        )

    def test_run_command_swap_override_from_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text(
            '[run]\nmemory = "10G"\nswap = "3G"\n[run.echo]\nmemory = "5G"\nswap = "1G"\n'
        )

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        _assert_systemd_run_command(
            result,
            memory_limit="5G",
            swap_limit="1G",
            inner_command=f"srt --settings {work / '.sandbox' / 'echo.json'} -- echo hi",
        )

    def test_run_wraps_with_zero_memory_limit(self, tmp_path: Path, env: dict[str, str]) -> None:
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[run]\nmemory = "0"\n')

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        _assert_systemd_run_command(
            result,
            memory_limit="0",
            swap_limit="0",
            inner_command=f"srt --settings {work / '.sandbox' / 'echo.json'} -- echo hi",
        )
        assert _srt_command(result) == "echo hi"

    def test_run_no_memory_limit_flag_omits_memory_max_but_keeps_swap_limit(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text(
            '[run]\nmemory = "10G"\n[run.echo]\nmemory = "5G"\n'
        )

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(["run", "--no-memory-limit", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        _assert_systemd_run_command(
            result,
            memory_limit=None,
            swap_limit="0",
            inner_command=f"srt --settings {work / '.sandbox' / 'echo.json'} -- echo hi",
        )
        assert _srt_command(result) == "echo hi"

    def test_run_no_memory_and_swap_limit_disable_wrapping(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text(
            '[run]\nmemory = "10G"\n[run.echo]\nmemory = "5G"\n'
        )

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(
            ["run", "--no-memory-limit", "--no-swap-limit", "echo", "hi"],
            env=env,
            cwd=str(work),
        )
        assert result.returncode == 0
        assert _systemd_run_command(result) == ""
        assert _srt_command(result) == "echo hi"

    def test_run_no_swap_limit_omits_memory_swap_max(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(["run", "--no-swap-limit", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        _assert_systemd_run_command(
            result,
            memory_limit="32G",
            swap_limit=None,
            inner_command=f"srt --settings {work / '.sandbox' / 'echo.json'} -- echo hi",
        )
        assert _srt_command(result) == "echo hi"

    def test_run_swap_unlimited_keeps_wrapper_and_sets_property(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_systemd_run(tmp_path / "bin", env)
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(["run", "--swap", "unlimited", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        _assert_systemd_run_command(
            result,
            memory_limit="32G",
            swap_limit="infinity",
            inner_command=f"srt --settings {work / '.sandbox' / 'echo.json'} -- echo hi",
        )
        assert _srt_command(result) == "echo hi"

    def test_run_with_double_dash_separator(self, tmp_path: Path, env: dict[str, str]) -> None:
        """agm run -- command works with an explicit separator."""
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(
            ["run", "--", "echo", "hello"],
            env=env,
            cwd=str(work),
        )
        assert result.returncode == 0
        assert _srt_command(result) == "echo hello"

    def test_prefers_command_settings_over_default_at_same_level(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "default.json").write_text(
            json.dumps(_settings(network=_network_settings("default.com")))
        )
        (sandbox_dir / "echo.json").write_text(
            json.dumps(_settings(network=_network_settings("echo.com")))
        )

        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(work))
        assert result.returncode == 0
        parsed = _srt_settings(result)
        assert parsed["network"]["allowedDomains"] == ["echo.com"]

    def test_uses_command_basename_for_settings_lookup(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(json.dumps(_settings(allow_pty=True)))

        result = run_agm(
            ["run", "/bin/echo", "hello"],
            env=env,
            cwd=str(work),
        )
        assert result.returncode == 0
        assert _srt_command(result) == "/bin/echo hello"

    def test_run_uses_global_alias_for_command_execution(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[run.echo]\nalias = "printf"\n')
        (home / ".agm" / "sandbox").mkdir(parents=True)
        (home / ".agm" / "sandbox" / "printf.json").write_text(
            json.dumps(_settings(network=_network_settings("printf.com")))
        )

        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(["run", "echo", "hello"], env=env, cwd=str(work))
        assert result.returncode == 0
        assert _srt_command(result) == "printf hello"
        assert _srt_settings(result)["network"]["allowedDomains"] == ["printf.com"]

    def test_local_run_config_overrides_global_alias(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[run.echo]\nalias = "printf"\n')
        (home / ".agm" / "sandbox").mkdir(parents=True)
        (home / ".agm" / "sandbox" / "printf.json").write_text(
            json.dumps(_settings(network=_network_settings("printf.com")))
        )

        proj_dir = tmp_path / "project"
        (proj_dir / "config").mkdir(parents=True)
        (proj_dir / "config" / "config.toml").write_text('[run.echo]\nalias = "cat"\n')
        (proj_dir / "config" / "sandbox").mkdir(parents=True)
        (proj_dir / "config" / "sandbox" / "cat.json").write_text(
            json.dumps(_settings(network=_network_settings("cat.com")))
        )

        work = tmp_path / "work"
        work.mkdir()
        env["PROJ_DIR"] = str(proj_dir)

        result = run_agm(["run", "echo", "hello"], env=env, cwd=str(work))
        assert result.returncode == 0
        assert _srt_command(result) == "cat hello"
        assert _srt_settings(result)["network"]["allowedDomains"] == ["cat.com"]

    def test_workspace_run_config_overrides_the_projects_in_its_workspace(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_srt(tmp_path / "bin", env)
        project = _make_workspace_project(tmp_path, env)
        run_agm(["wt", "new", "feat/x"], env=env, cwd=project / "repo")
        workspace_config = project / "config" / "worktrees" / "feat" / "x"
        workspace_config.mkdir(parents=True, exist_ok=True)
        for directory, alias in ((project / "config", "printf"), (workspace_config, "cat")):
            (directory / "config.toml").write_text(f'[run.echo]\nalias = "{alias}"\n')
        (project / "config" / "sandbox").mkdir()
        (project / "config" / "sandbox" / "default.json").write_text(json.dumps(_settings()))

        commands = [
            _srt_command(run_agm(["run", "echo", "hello"], env=env, cwd=cwd))
            for cwd in (project / "repo", project / "worktrees" / "feat" / "x")
        ]

        assert commands == ["printf hello", "cat hello"]

    def test_prefers_original_command_settings_before_alias_settings(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._make_fake_srt(tmp_path / "bin", env)

        home = Path(env["HOME"])
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[run.echo]\nalias = "printf"\n')

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        (sandbox_dir / "echo.json").write_text(
            json.dumps(_settings(network=_network_settings("echo.com")))
        )
        (sandbox_dir / "printf.json").write_text(
            json.dumps(_settings(network=_network_settings("printf.com")))
        )

        result = run_agm(["run", "echo", "hello"], env=env, cwd=str(work))
        assert result.returncode == 0
        assert _srt_command(result) == "printf hello"
        assert _srt_settings(result)["network"]["allowedDomains"] == ["echo.com"]

    def test_interrupt_kills_run_process_tree(
        self, tmp_path: Path, env: dict[str, str], default_sigint: None
    ) -> None:
        ready_file = tmp_path / "run.ready"
        child_pid_file = tmp_path / "run-child.pid"

        _install_fake_command(
            tmp_path / "bin",
            env,
            command_name="sleeper",
            script=(
                f'child_pid_file="{child_pid_file}"\n'
                f'ready_file="{ready_file}"\n'
                # A leaked child must not hold the CLI's output pipes open.
                f"sleep {OUTLIVES_DEADLOCK} >/dev/null 2>&1 &\n"
                'child_pid="$!"\n'
                'printf "%s\\n" "$child_pid" > "$child_pid_file"\n'
                'printf "ready\\n" > "$ready_file"\n'
                "while true; do\n"
                "  sleep 1\n"
                "done\n"
            ),
        )

        work = tmp_path / "work"
        work.mkdir()

        process = subprocess.Popen(
            _agm_argv(["run", "--no-sandbox", "sleeper"]),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_agm_env(env),
            cwd=work,
        )

        child_pid: int | None = None
        try:
            wait_for_path(ready_file)
            child_pid = int(child_pid_file.read_text().strip())
            _interrupt_agm_process(process, child_pid=child_pid)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=DEADLOCK_TIMEOUT)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_interrupt_kills_resource_limited_run_process_tree(
        self, tmp_path: Path, env: dict[str, str], default_sigint: None
    ) -> None:
        """The systemd-run command shape must preserve interrupt cleanup semantics."""
        ready_file = tmp_path / "wrapped-run.ready"
        child_pid_file = tmp_path / "wrapped-run-child.pid"

        self._make_fake_systemd_run(tmp_path / "bin", env)
        _install_fake_command(
            tmp_path / "bin",
            env,
            command_name="sleeper",
            script=(
                f'child_pid_file="{child_pid_file}"\n'
                f'ready_file="{ready_file}"\n'
                # A leaked child must not hold the CLI's output pipes open.
                f"sleep {OUTLIVES_DEADLOCK} >/dev/null 2>&1 &\n"
                'child_pid="$!"\n'
                'printf "%s\\n" "$child_pid" > "$child_pid_file"\n'
                'printf "ready\\n" > "$ready_file"\n'
                "while true; do\n"
                "  sleep 1\n"
                "done\n"
            ),
        )

        work = tmp_path / "work"
        work.mkdir()

        process = subprocess.Popen(
            _agm_argv(["run", "--no-sandbox", "--memory", "1G", "sleeper"]),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_agm_env(env),
            cwd=work,
        )

        child_pid: int | None = None
        try:
            wait_for_path(ready_file)
            child_pid = int(child_pid_file.read_text().strip())
            _interrupt_agm_process(process, child_pid=child_pid)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=DEADLOCK_TIMEOUT)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


# ── agm open ────────────────────────────────────────────────────────────────


class TestOpen:
    """agm open: workspace management."""

    def test_open_repo_target(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="myproj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["open", "repo"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        assert "new-session" in log
        assert "-s myproj" in log

    def test_open_default_branch_opens_repo_session(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="myproj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["open", "main"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        assert "new-session" in log
        assert "-s myproj" in log
        assert not (project / "worktrees" / "main").exists()

    def test_open_existing_branch_checks_out_worktree(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        setup = project / "config" / "setup.sh"
        setup.write_text('#!/bin/bash\ntouch "$PWD/.setup-ran"\n')
        setup.chmod(setup.stat().st_mode | stat.S_IEXEC)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/x", "x.txt", env)

        result = run_agm(["open", "--fetch", "feat/x"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        assert "new-session" in log
        assert "attach-session" in log
        assert "send-keys" in log
        assert "-s proj/feat/x" in log
        assert (project / "worktrees" / "feat/x" / "x.txt").exists()
        assert (project / "worktrees" / "feat/x").is_dir()
        wait_for_path(project / "worktrees" / "feat/x" / ".setup-ran")
        assert "Detached tmux session proj/feat/x created" in result.stdout
        assert "true" not in result.stdout

    def test_open_existing_worktree_in_embedded_project(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = make_working_repo(tmp_path / "proj", bare, env)
        (project / ".agm").mkdir()
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        wt = project / ".agm" / "worktrees" / "feat/x"
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git("worktree", "add", "-b", "feat/x", str(wt), cwd=str(project), env=env)

        run_agm(["open", "feat/x"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        assert "new-session" in log
        assert "-s proj/feat/x" in log
        assert wt.is_dir()

    def test_open_with_pane_count(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["open", "-n", "6", "repo"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        assert log.count("split-window") == 5  # 6 panes = 5 splits

    def test_open_missing_branch_creates_worktree_and_detached_session(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        setup = project / "config" / "setup.sh"
        setup.write_text('#!/bin/bash\ntouch "$PWD/.setup-ran"\n')
        setup.chmod(setup.stat().st_mode | stat.S_IEXEC)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(["open", "feat/test"], env=env, cwd=str(project))

        assert (project / "worktrees" / "feat/test").is_dir()
        assert (project / "worktrees" / "feat/test" / "README.md").exists()
        log = tmux_log.read_text()
        assert "-dP" in log
        assert "attach-session" in log
        assert "send-keys" in log
        wrapper = _workspace_shell_path(env, "proj/feat/test")
        assert str(wrapper) in log
        assert log.index(str(wrapper)) < log.index("agm workspace setup")
        assert ".agent-files" not in log
        assert "-s proj/feat/test" in log
        wait_for_path(project / "worktrees" / "feat/test" / ".setup-ran")
        assert "Detached tmux session proj/feat/test created" in result.stdout
        assert "true" not in result.stdout
        assert "cannot stat" not in result.stderr

    def test_open_missing_branch_copies_dependency_toml_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project))

        run_agm(["open", "feat/test"], env=env, cwd=str(project))

        workspace_config = project / "config" / "worktrees" / "feat/test" / "config.toml"
        with workspace_config.open("rb") as handle:
            parsed = cast(dict[str, object], tomllib.load(handle))
        assert parsed.get("deps") == {"my-lib": "main"}
        assert (project / "deps" / "my-lib" / "main").is_dir()

    def test_open_unrelated_branch_does_not_inherit_branch_only_dependency(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        run_agm(["open", "dep-owner"], env=env, cwd=str(project))
        run_agm(
            ["dep", "new", str(bare_dep)],
            env=env,
            cwd=str(project / "worktrees" / "dep-owner"),
        )

        run_agm(["open", "unrelated"], env=env, cwd=str(project))

        main_config = project / "config" / "config.toml"
        if main_config.exists():
            with main_config.open("rb") as handle:
                main_parsed = cast(dict[str, object], tomllib.load(handle))
        else:
            main_parsed = {}
        workspace_config = project / "config" / "worktrees" / "unrelated" / "config.toml"
        if workspace_config.exists():
            with workspace_config.open("rb") as handle:
                workspace_parsed = cast(dict[str, object], tomllib.load(handle))
        else:
            workspace_parsed = {}
        assert "deps" not in main_parsed
        assert "deps" not in workspace_parsed

    def test_open_missing_branch_uses_created_dependency_config_for_env(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project))

        run_agm(["open", "feat/test"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        expected_dep_path = project / "deps" / "my-lib" / "main"
        assert expected_dep_path.is_dir()
        assert f"-e MY_LIB_DIR={expected_dep_path}" not in log
        result = subprocess.run(
            [str(_workspace_shell_path(env, "proj/feat/test"))],
            input='printf "%s\\n" "$MY_LIB_DIR"\nexit\n',
            cwd=project / "worktrees" / "feat/test",
            env=_agm_env(env),
            capture_output=True,
            text=True,
            check=True,
            timeout=DEADLOCK_TIMEOUT,
        )
        assert str(expected_dep_path) in result.stdout

    def test_open_missing_branch_preserves_existing_dependency_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        bare_dep = make_bare_repo(tmp_path / "my-lib.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project))
        workspace_config = project / "config" / "worktrees" / "feat/test"
        workspace_config.mkdir(parents=True)
        (workspace_config / "config.toml").write_text(
            '[deps]\nmy-lib = "main"\n',
            encoding="utf-8",
        )

        run_agm(["open", "feat/test"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        expected_dep_path = project / "deps" / "my-lib" / "main"
        assert f"-e MY_LIB_DIR={expected_dep_path}" not in log
        result = subprocess.run(
            [str(_workspace_shell_path(env, "proj/feat/test"))],
            input='printf "%s\\n" "$MY_LIB_DIR"\nexit\n',
            cwd=project / "worktrees" / "feat/test",
            env=_agm_env(env),
            capture_output=True,
            text=True,
            check=True,
            timeout=DEADLOCK_TIMEOUT,
        )
        assert str(expected_dep_path) in result.stdout

    def test_open_dry_run_prints_planned_commands_without_side_effects(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(["open", "--dry-run", "feat/test"], env=env, cwd=str(project))

        assert result.returncode == 0
        assert not (project / "worktrees" / "feat/test").exists()
        assert not tmux_log.exists()
        assert "dry-run: agm mkdir" in result.stdout
        assert "git -C" in result.stdout
        assert "worktree add -b feat/test" in result.stdout
        assert "tmux new-session" in result.stdout
        assert "tmux send-keys" in result.stdout
        assert unplanned_lines(result.stdout) == []

    def test_open_missing_branch_detached_keeps_current_session(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        setup = project / "config" / "setup.sh"
        setup.write_text('#!/bin/bash\ntouch "$PWD/.setup-ran"\n')
        setup.chmod(setup.stat().st_mode | stat.S_IEXEC)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(["open", "-d", "feat/detached"], env=env, cwd=str(project))

        assert (project / "worktrees" / "feat/detached").is_dir()
        wait_for_path(project / "worktrees" / "feat/detached" / ".setup-ran")
        log = tmux_log.read_text()
        assert "-dP" in log
        assert "send-keys" in log
        assert "attach-session" not in log
        assert "switch-client" not in log
        assert "Detached tmux session proj/feat/detached created" in result.stdout

    def test_open_missing_branch_with_pane_count(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["open", "-n", "2", "feat/n"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        assert log.count("split-window") == 1  # 2 panes = 1 split

    def test_open_missing_branch_with_parent(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        _git(
            "worktree",
            "add",
            "-b",
            "develop",
            str(project / "worktrees" / "develop"),
            cwd=str(project / "repo"),
            env=env,
        )
        (project / "worktrees" / "develop" / "dev.txt").write_text("dev")
        _git("add", ".", cwd=str(project / "worktrees" / "develop"), env=env)
        _git("commit", "-m", "dev", cwd=str(project / "worktrees" / "develop"), env=env)

        run_agm(
            ["open", "-p", "develop", "feat/from-dev"],
            env=env,
            cwd=str(project),
        )

        wt = project / "worktrees" / "feat/from-dev"
        assert wt.is_dir()
        assert (wt / "dev.txt").exists()

    def test_open_missing_branch_with_missing_parent_errors(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(
            ["open", "-p", "missing-parent", "feat/from-missing"],
            env=env,
            cwd=str(project),
            check=False,
        )

        assert result.returncode != 0
        assert "parent branch" in result.stderr
        assert not (project / "worktrees" / "feat/from-missing").exists()

    def test_open_missing_branch_with_remote_only_parent_keeps_target_branch_name(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "cloud-native", "cloud.txt", env)

        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        missing_local_parent = _git(
            "show-ref",
            "--verify",
            "--quiet",
            "refs/heads/cloud-native",
            cwd=project / "repo",
            env=env,
            check=False,
        )
        assert missing_local_parent.returncode != 0

        run_agm(
            ["open", "-p", "cloud-native", "tool-history-cloud-backend"],
            env=env,
            cwd=str(project),
        )

        wt = project / "worktrees" / "tool-history-cloud-backend"
        upstream_remote = _git(
            "config",
            "--get",
            "branch.tool-history-cloud-backend.remote",
            cwd=project / "repo",
            env=env,
            check=False,
        )
        upstream_merge = _git(
            "config",
            "--get",
            "branch.tool-history-cloud-backend.merge",
            cwd=project / "repo",
            env=env,
            check=False,
        )

        assert _git("branch", "--show-current", cwd=wt, env=env).stdout.strip() == (
            "tool-history-cloud-backend"
        )
        assert (wt / "cloud.txt").exists()
        assert upstream_remote.returncode != 0
        assert upstream_merge.returncode != 0

    def test_open_existing_branch_with_pane_count(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/p", "p.txt", env)

        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(
            ["open", "-n", "3", "feat/p"],
            env=env,
            cwd=str(project),
        )

        log = tmux_log.read_text()
        assert log.count("split-window") == 2  # 3 panes

    def test_open_existing_branch_with_parent(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/q", "q.txt", env)

        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(
            ["open", "-p", "main", "feat/q"],
            env=env,
            cwd=str(project),
        )

        upstream_remote = _git(
            "config",
            "--get",
            "branch.feat/q.remote",
            cwd=project / "repo",
            env=env,
        )
        upstream_merge = _git(
            "config",
            "--get",
            "branch.feat/q.merge",
            cwd=project / "repo",
            env=env,
        )

        assert "warning" in result.stderr
        assert "--parent" in result.stderr
        assert (project / "worktrees" / "feat/q" / "q.txt").exists()
        assert upstream_remote.stdout.strip() == "origin"
        assert upstream_merge.stdout.strip() == "refs/heads/feat/q"

    def test_open_existing_workspace_with_parent_errors(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "feat/existing", "existing.txt", env)

        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        run_agm(["wt", "new", "feat/existing"], env=env, cwd=str(project))
        worktree = project / "worktrees" / "feat/existing"
        head_before = _git("rev-parse", "HEAD", cwd=worktree, env=env).stdout

        result = run_agm(
            ["open", "-p", "main", "feat/existing"],
            env=env,
            cwd=str(project),
            check=False,
        )

        assert result.returncode != 0
        assert "feat/existing" in result.stderr
        assert "--parent" in result.stderr
        assert _git("rev-parse", "HEAD", cwd=worktree, env=env).stdout == head_before
        assert (worktree / "existing.txt").is_file()
        assert "new-session" not in tmux_log.read_text()

    def test_error_open_without_target(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(
            ["open"],
            env=env,
            cwd=str(project),
            check=False,
        )
        assert result.returncode != 0
        assert "target" in result.stderr.lower() or "branch" in result.stderr.lower()

    def test_invalid_pane_count(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(
            ["open", "-n", "abc", "repo"],
            env=env,
            cwd=str(project),
            check=False,
        )
        assert result.returncode != 0
        assert "pane count" in result.stderr

    def test_no_subcommand_shows_help(self, tmp_path: Path, env: dict[str, str]) -> None:
        result = run_agm(
            [],
            env=env,
            cwd=str(tmp_path),
            check=False,
        )
        expected = run_agm(["help"], env=env, cwd=str(tmp_path))
        assert result.returncode == 0
        assert result.stderr == ""
        assert result.stdout == expected.stdout

    def test_sources_project_env_file(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        (project / "config" / "env.sh").write_text(f'touch "{project}/env-sourced"\n')

        run_agm(["open", "repo"], env=env, cwd=str(project))

        subprocess.run(
            [str(_workspace_shell_path(env, "proj"))],
            input="exit\n",
            cwd=project / "repo",
            env=_agm_env(env),
            capture_output=True,
            text=True,
            check=True,
            timeout=DEADLOCK_TIMEOUT,
        )
        assert (project / "env-sourced").exists()

    def test_open_uses_current_env_for_tmux_and_workspace_shell_refreshes_config_env(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        stale_bare = make_bare_repo(tmp_path / "stale-origin.git", env)
        stale_project = _make_project(tmp_path, stale_bare, env, name="stale")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        env["HOLDIR"] = "/before"
        env["PROJ_DIR"] = str(stale_project)

        (project / "config" / "env.sh").write_text(
            'export HOLDIR="$PROJ_DIR/hold"\n',
            encoding="utf-8",
        )

        run_agm(["open", "repo"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        assert " -e " not in log
        assert f"-e HOLDIR={project}/hold" not in log
        result = subprocess.run(
            [str(_workspace_shell_path(env, "proj"))],
            input='printf "%s\\n" "$HOLDIR"\nexit\n',
            cwd=project / "repo",
            env=_agm_env(env),
            capture_output=True,
            text=True,
            check=True,
            timeout=DEADLOCK_TIMEOUT,
        )
        assert f"{project}/hold" in result.stdout

    def test_sources_branch_env_file(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        branch_cfg = project / "config" / "worktrees" / "mybranch"
        branch_cfg.mkdir(parents=True)
        (branch_cfg / "env.sh").write_text(
            f'touch "{project}/branch-env-sourced"\nexport BRANCH_ENV=loaded\n'
        )

        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "mybranch", "branch.txt", env)

        run_agm(["open", "mybranch"], env=env, cwd=str(project))

        assert (project / "branch-env-sourced").exists()
        workspace = project / "worktrees" / "mybranch"
        stale_env = _agm_env(env)
        stale_env["PROJ_DIR"] = str(project)
        stale_env["REPO_DIR"] = str(project / "repo")
        result = subprocess.run(
            [str(_workspace_shell_path(env, "proj/mybranch"))],
            input='printf "branch:%s repo:%s\\n" "$BRANCH_ENV" "$REPO_DIR"\nexit\n',
            cwd=workspace,
            env=stale_env,
            capture_output=True,
            text=True,
            check=True,
            timeout=DEADLOCK_TIMEOUT,
        )
        assert f"branch:loaded repo:{workspace}" in result.stdout

    def test_dotenv_files_are_applied_before_env_sh_with_branch_precedence(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        config_dir = project / "config"
        (config_dir / ".env").write_text("VALUE=project\n", encoding="utf-8")
        (config_dir / ".env.local").write_text("VALUE=project-local\n", encoding="utf-8")
        (config_dir / "env.sh").write_text(
            'printf "%s\\n" "$VALUE" > "$PROJ_DIR/project-value"\n',
            encoding="utf-8",
        )

        branch_cfg = config_dir / "worktrees" / "mybranch"
        branch_cfg.mkdir(parents=True)
        (branch_cfg / ".env").write_text("VALUE=branch\n", encoding="utf-8")
        (branch_cfg / ".env.local").write_text("VALUE=branch-local\n", encoding="utf-8")
        (branch_cfg / "env.sh").write_text(
            'printf "%s\\n" "$VALUE" > "$PROJ_DIR/branch-before-env-sh"\n'
            "export VALUE=branch-env-sh\n",
            encoding="utf-8",
        )

        clone = tmp_path / "tmp-clone"
        _git("clone", str(bare), str(clone), cwd=str(tmp_path), env=env)
        _push_branch(clone, bare, "mybranch", "branch.txt", env)

        run_agm(["open", "mybranch"], env=env, cwd=str(project))

        assert (project / "project-value").read_text() == "project-local\n"
        assert (project / "branch-before-env-sh").read_text() == "branch-local\n"

    def test_init_then_open_lifecycle(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["init", "myproj", str(bare)], env=env, cwd=str(tmp_path))
        project = tmp_path / "myproj"

        run_agm(["open", "feat/lifecycle"], env=env, cwd=str(project))

        wt = project / "worktrees" / "feat/lifecycle"
        assert wt.is_dir()
        assert (wt / "README.md").exists()
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt),
            env=env,
        ).stdout.strip()
        assert head == "feat/lifecycle"
        log = tmux_log.read_text()
        assert "-dP" in log
        assert "myproj/feat/lifecycle" in log

    def test_open_branch_carried_only_by_a_fork_remote(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """A branch published only on a second remote is checked out from it."""
        project = tmp_path / "proj"
        for directory in ("worktrees", "deps", "config", "notes"):
            (project / directory).mkdir(parents=True)
        clone_with_fork_remote(
            tmp_path, env, branch="branch-x", repo_dir=project / "repo", marker="fork.txt"
        )
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["open", "-d", "branch-x"], env=env, cwd=str(project))

        workspace = project / "worktrees" / "branch-x"
        assert (workspace / "fork.txt").exists()
        upstream = _git(
            "rev-parse", "--abbrev-ref", "branch-x@{upstream}", cwd=str(project / "repo"), env=env
        ).stdout.strip()
        assert upstream == "fork/branch-x"

    def test_open_branch_carried_by_two_remotes_is_rejected(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = tmp_path / "proj"
        for directory in ("worktrees", "deps", "config", "notes"):
            (project / directory).mkdir(parents=True)
        clone_with_fork_remote(
            tmp_path, env, branch="branch-x", on_origin=True, repo_dir=project / "repo"
        )
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(["open", "-d", "branch-x"], env=env, cwd=str(project), check=False)

        assert result.returncode == 1
        assert "fork" in result.stderr
        assert "origin" in result.stderr
        assert not (project / "worktrees" / "branch-x").exists()

    def test_open_reports_an_already_running_session(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Reopening a workspace whose session runs reports it instead of duplicating it."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["open", "-d", "feat/reopen"], env=env, cwd=str(project))
        result = run_agm(["open", "-d", "feat/reopen"], env=env, cwd=str(project), check=False)

        assert result.returncode == 1
        assert "proj/feat/reopen" in result.stderr
        assert "duplicate session" not in result.stderr
        assert tmux_log.read_text().count("-s proj/feat/reopen") == 1

    def test_open_succeeds_again_after_the_session_is_closed(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env, name="proj")
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["open", "-d", "feat/cycle"], env=env, cwd=str(project))
        run_agm(["close", "--keep-workspace", "feat/cycle"], env=env, cwd=str(project))
        run_agm(["open", "-d", "feat/cycle"], env=env, cwd=str(project))

        assert tmux_log.read_text().count("-s proj/feat/cycle") == 2


# ── agm tmux open/close ─────────────────────────────────────────────────────


class TestTmuxOpenSession:
    """agm tmux open: create tmux sessions with tiled pane layout."""

    def test_creates_session_default_panes(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        work = tmp_path / "work"
        work.mkdir()

        run_agm(["tmux", "open"], env=env, cwd=str(work))

        log = tmux_log.read_text()
        assert "new-session" in log
        # Default is 4 panes → 3 splits.
        assert log.count("split-window") == 3

    def test_custom_pane_count(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        run_agm(["tmux", "open", "-n", "6"], env=env, cwd=str(work))

        log = tmux_log.read_text()
        assert log.count("split-window") == 5

    def test_single_pane(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        run_agm(["tmux", "open", "-n", "1"], env=env, cwd=str(work))

        log = tmux_log.read_text()
        assert "new-session" in log
        assert "split-window" not in log

    def test_detached_session(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(["tmux", "open", "-d", "my-session"], env=env, cwd=str(work))

        log = tmux_log.read_text()
        assert "-dP" in log
        assert "-s my-session" in log
        assert "Detached tmux session" in result.stdout

    def test_long_detach_flag(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(["tmux", "open", "--detach"], env=env, cwd=str(work))

        log = tmux_log.read_text()
        assert "-dP" in log
        assert "Detached" in result.stdout

    def test_session_name_from_argument(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        run_agm(["tmux", "open", "my-custom-name"], env=env, cwd=str(work))

        log = tmux_log.read_text()
        assert "-s my-custom-name" in log

    def test_non_detached_open_uses_user_facing_layout_interface(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        run_agm(["tmux", "open", "-n", "4"], env=env, cwd=str(work))

        log = tmux_log.read_text()
        assert "run-shell" in log
        assert "agnette.agm.cli tmux layout 4" in log
        # The non-detached path delegates layout to run-shell rather than
        # calling display-message directly.  The compound command line
        # (logged as a single CMD entry with ';' separators) must not
        # contain display-message as a direct subcommand.
        compound_lines = [
            line for line in log.splitlines() if line.startswith("CMD:") and ";" in line
        ]
        for line in compound_lines:
            assert "display-message" not in line, (
                f"display-message should not appear in compound command: {line}"
            )

    def test_detach_with_custom_pane_count_and_name(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(
            ["tmux", "open", "-d", "-n", "3", "sess"],
            env=env,
            cwd=str(work),
        )

        log = tmux_log.read_text()
        assert "-dP" in log
        assert "-s sess" in log
        assert log.count("split-window") == 2
        assert "Detached" in result.stdout


class TestTmuxCloseSession:
    """agm tmux close: kill tmux sessions by name."""

    def test_kills_named_session(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        run_agm(["tmux", "open", "-d", "my-session"], env=env, cwd=str(work))

        result = run_agm(["tmux", "close", "my-session"], env=env, cwd=str(work))

        assert "Closed session my-session" in result.stdout
        log = tmux_log.read_text()
        assert "kill-session -t =my-session" in log

    def test_reports_a_session_that_is_not_running(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        _install_fake_tmux(tmp_path / "bin", tmp_path / "tmux.log", env)

        result = run_agm(["tmux", "close", "absent"], env=env, cwd=str(tmp_path), check=False)

        assert result.returncode != 0
        assert "Closed session" not in result.stdout
        assert "error: cannot close tmux session 'absent'" in result.stderr


class TestTmuxOpenErrors:
    """agm tmux open: argument validation."""

    def test_invalid_pane_count(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(
            ["tmux", "open", "-n", "abc"],
            env=env,
            cwd=str(work),
            check=False,
        )
        assert result.returncode != 0
        assert "pane count" in result.stderr.lower()

    def test_too_many_positional_args(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(
            ["tmux", "open", "a", "b"],
            env=env,
            cwd=str(work),
            check=False,
        )
        assert result.returncode != 0
        assert "unexpected extra argument" in result.stderr.lower()


# ── agm tmux layout ────────────────────────────────────────────────────────


class TestTmuxLayout:
    """agm tmux layout: apply tiled pane layout."""

    @pytest.mark.parametrize("pane_count", ["x", "0"])
    def test_invalid_pane_count_is_a_usage_error(
        self, pane_count: str, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Regression: a non-number or zero ended in a Python traceback."""
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(["tmux", "layout", pane_count], env=env, cwd=str(tmp_path), check=False)

        assert result.returncode == 1
        assert result.stderr.startswith("error: invalid pane count")
        assert "usage: agm tmux layout" in result.stderr
        assert "Traceback" not in result.stderr
        assert not tmux_log.exists()

    def test_single_pane_layout(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(
            ["tmux", "layout", "1"],
            env=env,
            cwd=str(tmp_path),
        )

        log = tmux_log.read_text()
        assert "select-layout" in log
        assert "@0" in log
        # Single-pane layout body: WxH,0,0,0
        assert "200x50,0,0,0" in log

    def test_four_pane_layout(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(
            ["tmux", "layout", "4", "--window", "@1"],
            env=env,
            cwd=str(tmp_path),
        )

        log = tmux_log.read_text()
        assert "select-layout" in log
        assert "@1" in log
        # 4 panes → 2x2 grid; all 4 pane indices must appear.
        for idx in range(4):
            assert f",{idx}" in log

    def test_nine_pane_layout(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(
            ["tmux", "layout", "9"],
            env=env,
            cwd=str(tmp_path),
        )

        log = tmux_log.read_text()
        assert "select-layout" in log
        for idx in range(9):
            assert f",{idx}" in log

    def test_two_pane_layout(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(
            ["tmux", "layout", "2"],
            env=env,
            cwd=str(tmp_path),
        )

        log = tmux_log.read_text()
        assert "select-layout" in log
        # 2 panes → 1 row, 2 columns.
        assert ",0" in log
        assert ",1" in log

    def test_layout_has_checksum(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Layout string must start with a 4-hex-digit checksum."""
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(
            ["tmux", "layout", "4"],
            env=env,
            cwd=str(tmp_path),
        )

        log = tmux_log.read_text()
        # Extract layout argument (last arg after @0).
        match = re.search(r"select-layout -t @0 ([0-9a-f]{4},\S+)", log)
        assert match, f"expected checksum,layout in: {log}"

    def test_missing_args(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(
            ["tmux", "layout"],
            env=env,
            cwd=str(tmp_path),
            check=False,
        )
        assert result.returncode != 0
        assert "usage" in result.stderr.lower() or "argument" in result.stderr.lower()

    def test_five_pane_layout(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Non-square pane count: 5 panes → 2 rows (3+2)."""
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(
            ["tmux", "layout", "5"],
            env=env,
            cwd=str(tmp_path),
        )

        log = tmux_log.read_text()
        assert "select-layout" in log
        for idx in range(5):
            assert f",{idx}" in log

    def test_seven_pane_layout(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Non-square pane count: 7 panes → 2 rows (4+3)."""
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(
            ["tmux", "layout", "7"],
            env=env,
            cwd=str(tmp_path),
        )

        log = tmux_log.read_text()
        assert "select-layout" in log
        for idx in range(7):
            assert f",{idx}" in log

    def test_queries_current_window_dimensions(self, tmp_path: Path, env: dict[str, str]) -> None:
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(
            ["tmux", "layout", "4"],
            env=env,
            cwd=str(tmp_path),
        )

        log = tmux_log.read_text()
        assert "display-message -p #{window_id}" in log
        assert "display-message -p -t @0 #{window_width}" in log
        assert "display-message -p -t @0 #{window_height}" in log


# ── package validation ─────────────────────────────────────────────────────


def _write_store_test_package(root: Path, name: str, version: str) -> Path:
    root.mkdir()
    (root / "src").mkdir()
    (root / "package.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / "src" / "main.agl").write_text("program def main() -> unit = ()\n", encoding="utf-8")
    return root


_FAKE_UV = """\
import os, pathlib, re, sys

args = sys.argv[1:]
with open({log!r}, "a", encoding="utf-8") as log:
    log.write(" ".join(args) + "\\n")
target, specs, options = None, [], iter(args[2:])
for arg in options:
    if arg in ("--python", "-c"):
        next(options)
    elif arg == "--target":
        target = pathlib.Path(next(options))
    else:
        specs.append(arg)
status = int(os.environ.get("FAKE_UV_STATUS", "0"))
if target is not None and status == 0:
    for spec in specs:
        name = re.match(r"[A-Za-z0-9_.-]+", spec).group()
        info = target / (name.replace("-", "_") + "-1.0.dist-info")
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            "Metadata-Version: 2.1\\nName: " + name + "\\nVersion: 1.0\\n", encoding="utf-8"
        )
        (target / (name.replace("-", "_") + ".py")).write_text("VALUE = 'overlay'\\n")
sys.exit(status)
"""


def _install_fake_uv(directory: Path, env: dict[str, str]) -> Path:
    """Put a recording ``uv`` first on PATH; return its argv log.

    It exits with ``FAKE_UV_STATUS`` (default 0). It installs nothing, except into
    a ``--target``: each requirement becomes a distribution plus a module
    ``<name>.py`` defining ``VALUE``.
    """
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "uv.log"
    uv = directory / "uv"
    uv.write_text(
        f"#!{sys.executable}\n" + _FAKE_UV.format(log=str(log)),
        encoding="utf-8",
    )
    uv.chmod(uv.stat().st_mode | stat.S_IEXEC)
    env["PATH"] = str(directory) + ":" + env["PATH"]
    return log


def test_a_real_installer_is_unreachable_from_the_agm_subprocess_environment(
    env: dict[str, str], program_guard: ProgramGuard
) -> None:
    staged = _agm_env(env)

    assert shutil.which("uv", path=staged["PATH"]) == str(program_guard.bin_dir / "uv")
    assert shutil.which("pip", path=staged["PATH"]) == str(program_guard.bin_dir / "pip")
    assert (staged["UV_OFFLINE"], staged["PIP_NO_INDEX"]) == ("1", "1")


class TestAgmTest:
    def test_runs_a_package_a_file_and_one_case(self, tmp_path: Path, env: dict[str, str]) -> None:
        package = _write_store_test_package(tmp_path / "alpha", "alpha", "1.0.0")
        (package / "tests").mkdir()
        (package / "tests" / "sums.agl").write_text(
            "import std/test::*\n\n"
            "@test\n@cases([1, 2])\ndef positive(n: int) -> unit = assert(n > 0)\n\n"
            "@test\ndef adds() -> unit = assert-eq(1 + 1, 2)\n",
            encoding="utf-8",
        )

        whole = run_agm(["test"], env=env, cwd=package)
        file = run_agm(["test", "tests/sums.agl"], env=env, cwd=package)
        case = run_agm(["test", "tests/sums.agl::positive[2]"], env=env, cwd=package)

        assert [whole.returncode, file.returncode, case.returncode] == [0, 0, 0]
        assert "3 passed" in whole.stdout
        assert "3 passed" in file.stdout
        assert "1 passed" in case.stdout

    def test_reports_a_failing_run(self, tmp_path: Path, env: dict[str, str]) -> None:
        (tmp_path / "failing.agl").write_text(
            "import std/test::*\n@test\ndef breaks() -> unit = assert(false)\n", encoding="utf-8"
        )

        result = run_agm(["test", "failing.agl"], env=env, cwd=tmp_path, check=False)

        assert result.returncode == 1
        assert "1 failed" in result.stdout


class TestPackageInit:
    def test_initializes_a_package_that_checks_and_archives(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        package = tmp_path / "demo"
        package.mkdir()
        archive = tmp_path / "demo.agmpkg"

        initialized = run_agm(["pkg", "init"], env=env, cwd=package)
        checked = run_agm(["pkg", "check"], env=env, cwd=package)
        created = run_agm(["pkg", "create", "-o", str(archive)], env=env, cwd=package)

        assert initialized.returncode == 0
        assert checked.returncode == 0
        assert created.returncode == 0
        assert (package / "package.toml").is_file()
        assert (package / "src" / "main.agl").is_file()
        assert archive.is_file()

    def test_refuses_a_directory_that_is_already_a_package(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        package = _write_store_test_package(tmp_path / "alpha", "alpha", "1.0.0")

        result = run_agm(["pkg", "init"], env=env, cwd=package, check=False)

        assert result.returncode == 1
        assert result.stderr
        assert "Traceback" not in result.stderr
        assert 'version = "1.0.0"' in (package / "package.toml").read_text(encoding="utf-8")


class TestPackageCheck:
    def test_checks_explicit_and_current_package_directory(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        package = Path(__file__).parent / "agl" / "packages" / "valid"

        explicit = run_agm(["pkg", "check", str(package)], env=env, cwd=tmp_path)
        implicit = run_agm(["pkg", "check"], env=env, cwd=package)

        assert explicit.returncode == 0
        assert implicit.returncode == 0

    @pytest.mark.parametrize(
        "fixture",
        (
            "tree_mismatch",
            "reserved_name",
            "missing_program",
            "malformed_command",
            "reserved_command",
            "invalid_utf8_source",
        ),
    )
    def test_reports_each_package_discipline_violation(
        self, fixture: str, tmp_path: Path, env: dict[str, str]
    ) -> None:
        package = Path(__file__).parent / "agl" / "packages" / fixture

        result = run_agm(["pkg", "check", str(package)], env=env, cwd=tmp_path, check=False)

        assert result.returncode == 1
        assert result.stderr
        assert "Traceback" not in result.stderr

    @pytest.mark.parametrize(
        "manifest",
        (
            "[package\n",
            "[package]\nname = 'demo'\n",
            "[package]\nname = 'bad-name'\nversion = '1.0.0'\n",
            "[package]\nname = 'demo'\nversion = '1.0'\n",
            "[package]\nname = 'demo'\nversion = '1.0.0'\n\n[dependencies]\nstd = 1\n",
            (
                "[package]\nname = 'demo'\nversion = '1.0.0'\n\n[dependencies]\n"
                "std = { path = '../std' }\n"
            ),
            (
                "[package]\nname = 'demo'\nversion = '1.0.0'\n\n[dependencies]\n"
                "tools = { version = '1.0.0', url = 'https://example.test/tools.agmpkg' }\n"
            ),
            (
                "[package]\nname = 'demo'\nversion = '1.0.0'\n\n[dependencies]\n"
                "tools = { version = '1.0.0', hash = 'sha256:abc' }\n"
            ),
            (
                "[package]\nname = 'demo'\nversion = '1.0.0'\n\n[dependencies]\n"
                "tools = { version = '1.0.0', path = '../tools', "
                "url = 'https://example.test/tools.agmpkg', hash = 'sha256:abc' }\n"
            ),
            (
                "[package]\nname = 'demo'\nversion = '1.0.0'\n\n[commands]\n"
                "run = 'demo/main::main'\n"
            ),
            ("[package]\nname = 'demo'\nversion = '1.0.0'\n\n[commands]\nrun = { doc = 'Run' }\n"),
        ),
    )
    def test_reports_each_manifest_violation_at_the_command_boundary(
        self, manifest: str, tmp_path: Path, env: dict[str, str]
    ) -> None:
        package = tmp_path / "invalid-package"
        package.mkdir()
        (package / "package.toml").write_text(manifest, encoding="utf-8")

        result = run_agm(["pkg", "check", str(package)], env=env, cwd=tmp_path, check=False)

        assert result.returncode == 1
        assert result.stderr
        assert "Traceback" not in result.stderr

    def test_reports_missing_package_directory(self, tmp_path: Path, env: dict[str, str]) -> None:
        result = run_agm(
            ["pkg", "check", str(tmp_path / "missing")], env=env, cwd=tmp_path, check=False
        )

        assert result.returncode == 1
        assert result.stderr
        assert "Traceback" not in result.stderr

    def test_rejects_a_package_module_with_a_missing_resource(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        package = _write_store_test_package(tmp_path / "source", "alpha", "1.0.0")
        (package / "src" / "main.agl").write_text(
            'let prompt = resource("prompts/missing.md")\nprogram def main() -> unit = ()\n',
            encoding="utf-8",
        )

        result = run_agm(["pkg", "check", str(package)], env=env, cwd=tmp_path, check=False)

        assert result.returncode == 1
        assert result.stderr
        assert "Traceback" not in result.stderr

    def test_passes_a_package_whose_python_requirements_hold(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        log = _install_fake_uv(tmp_path / "bin", env)
        package = write_python_package(
            tmp_path / "alpha",
            "alpha",
            "packaging>=1",
            "agm-test-absent-inapplicable; python_version < '3'",
        )

        result = run_agm(["pkg", "check", str(package)], env=env, cwd=tmp_path)

        assert result.returncode == 0
        assert not log.exists()

    def test_reports_unsatisfied_python_requirements_without_installing(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        log = _install_fake_uv(tmp_path / "bin", env)
        package = write_python_package(
            tmp_path / "alpha",
            "alpha",
            "packaging>=1",
            "agm-test-absent-alpha>=1",
            "packaging<1",
        )

        result = run_agm(["pkg", "check", str(package)], env=env, cwd=tmp_path, check=False)

        assert result.returncode == 1
        assert "agm-test-absent-alpha>=1" in result.stderr
        assert "packaging<1" in result.stderr
        assert "packaging>=1" not in result.stderr
        assert "Traceback" not in result.stderr
        assert not log.exists()

    def test_group_and_command_help_are_available(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        group = run_agm(["pkg"], env=env, cwd=tmp_path)
        help_command = run_agm(["help", "pkg"], env=env, cwd=tmp_path)
        command_help = run_agm(["pkg", "check", "-h"], env=env, cwd=tmp_path)

        assert group.returncode == 0
        assert help_command.returncode == 0
        assert command_help.returncode == 0
        assert "check" in group.stdout
        assert "check" in help_command.stdout
        assert "DIR" in command_help.stdout


class TestPackageSync:
    def test_installs_the_active_union_when_a_requirement_is_unsatisfied(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        log = _install_fake_uv(tmp_path / "bin", env)
        alpha = write_python_package(
            tmp_path / "alpha", "alpha", "packaging>=1", "agm-test-absent-alpha>=1"
        )
        bravo = write_python_package(tmp_path / "bravo", "bravo", "agm-test-absent-b")
        run_agm(["pkg", "install", str(alpha)], env=env, cwd=tmp_path)
        run_agm(["pkg", "install", "--editable", str(bravo)], env=env, cwd=tmp_path)
        log.unlink()

        result = run_agm(["pkg", "sync"], env=env, cwd=tmp_path)

        runs = log.read_text(encoding="utf-8").splitlines()
        assert len(runs) == 1
        assert runs[0].startswith("pip install --python ")
        assert runs[0].split()[4:] == [
            "packaging>=1",
            "agm-test-absent-alpha>=1",
            "agm-test-absent-b",
        ]
        assert "agm-test-absent-alpha>=1" in result.stdout
        assert "agm-test-absent-b" in result.stdout

    def test_satisfied_requirements_run_no_installer(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        log = _install_fake_uv(tmp_path / "bin", env)
        empty = run_agm(["pkg", "sync"], env=env, cwd=tmp_path)
        alpha = write_python_package(tmp_path / "alpha", "alpha", "packaging>=1")
        run_agm(["pkg", "install", str(alpha)], env=env, cwd=tmp_path)

        result = run_agm(["pkg", "sync"], env=env, cwd=tmp_path)

        assert empty.returncode == 0
        assert result.returncode == 0
        assert result.stdout
        assert not log.exists()

    def test_dry_run_reports_the_installer_command_without_running_it(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        log = _install_fake_uv(tmp_path / "bin", env)
        alpha = write_python_package(tmp_path / "alpha", "alpha", "agm-test-absent-alpha>=1")
        run_agm(["pkg", "install", "--editable", str(alpha)], env=env, cwd=tmp_path)
        log.unlink()

        result = run_agm(["pkg", "sync", "--dry-run"], env=env, cwd=tmp_path)

        assert result.returncode == 0
        assert "dry-run:" in result.stdout
        assert "agm-test-absent-alpha>=1" in result.stdout
        assert unplanned_lines(result.stdout) == []
        assert not log.exists()

    def test_exec_of_a_companion_with_an_unsatisfied_requirement_points_to_sync(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        _install_fake_uv(tmp_path / "bin", env)
        alpha = write_python_package(tmp_path / "alpha", "alpha", "agm-test-absent-alpha>=1")
        (alpha / "src" / "twice.agl").write_text("extern def twice(x: int) -> int\n")
        (alpha / "src" / "twice.py").write_text("def twice(x):\n    return 2 * x\n")
        run_agm(["pkg", "install", str(alpha)], env=env, cwd=tmp_path)

        result = run_agm(
            ["exec", "-c", "import alpha/twice\nprint(alpha/twice::twice(2))"],
            env=env,
            cwd=tmp_path,
            check=False,
        )

        assert result.returncode != 0
        assert "agm-test-absent-alpha>=1" in result.stderr
        assert "agm pkg sync" in result.stderr
        assert "Traceback" not in result.stderr

    def test_installer_failure_exits_non_zero(self, tmp_path: Path, env: dict[str, str]) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        log = _install_fake_uv(tmp_path / "bin", env)
        alpha = write_python_package(tmp_path / "alpha", "alpha", "agm-test-absent-alpha>=1")
        run_agm(["pkg", "install", "--editable", str(alpha)], env=env, cwd=tmp_path)
        env["FAKE_UV_STATUS"] = "3"

        result = run_agm(["pkg", "sync"], env=env, cwd=tmp_path, check=False)

        assert result.returncode == 1
        assert result.stderr
        assert "Traceback" not in result.stderr
        assert len(log.read_text(encoding="utf-8").splitlines()) == 2


class TestPackageInstall:
    def test_reinstall_replaces_the_complete_existing_package_tree(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        package = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        (package / "obsolete.txt").write_text("old", encoding="utf-8")
        store = tmp_path / "agm-home" / "packages" / "alpha" / "1.0.0"

        initial = run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        (package / "obsolete.txt").unlink()
        (package / "replacement.txt").write_text("new", encoding="utf-8")
        (package / "src" / "main.agl").write_text(
            "program def main() -> unit = ()\nlet replacement = 1\n", encoding="utf-8"
        )
        refused = run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path, check=False)
        replaced = run_agm(["pkg", "install", "--reinstall", str(package)], env=env, cwd=tmp_path)

        assert initial.returncode == 0
        assert refused.returncode == 1
        assert "alpha" in refused.stderr and "1.0.0" in refused.stderr
        assert "--reinstall" in refused.stderr
        assert replaced.returncode == 0
        assert not (store / "obsolete.txt").exists()
        assert (store / "replacement.txt").read_text(encoding="utf-8") == "new"
        assert "let replacement" in (store / "src" / "main.agl").read_text(encoding="utf-8")

    def test_create_rejects_a_resource_excluded_from_the_portable_archive(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        package = _write_store_test_package(tmp_path / "source", "alpha", "1.0.0")
        (package / "prompts").mkdir()
        (package / "prompts" / "review.md").write_text("prompt", encoding="utf-8")
        (package / ".gitignore").write_text("prompts/review.md\n", encoding="utf-8")
        (package / "src" / "main.agl").write_text(
            'let prompt = resource("prompts/review.md")\nprogram def main() -> unit = ()\n',
            encoding="utf-8",
        )
        archive = tmp_path / "alpha.agmpkg"

        result = run_agm(
            ["pkg", "create", str(package), "-o", str(archive)],
            env=env,
            cwd=tmp_path,
            check=False,
        )

        assert result.returncode == 1
        assert not archive.exists()

    def test_create_rejects_an_excluded_resource_reached_through_a_dependency_reexport(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        dependency = _write_store_test_package(tmp_path / "helpers", "helpers", "1.0.0")
        (dependency / "src" / "assets.agl").write_text(
            "export std/prelude::{resource as asset}\n", encoding="utf-8"
        )
        package = _write_store_test_package(tmp_path / "source", "alpha", "1.0.0")
        (package / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "1.0.0"\n\n[dependencies]\nhelpers = "1"\n',
            encoding="utf-8",
        )
        (package / "prompts").mkdir()
        (package / "prompts" / "review.md").write_text("prompt", encoding="utf-8")
        (package / ".gitignore").write_text("prompts/review.md\n", encoding="utf-8")
        (package / "src" / "main.agl").write_text(
            "import helpers/assets::{asset}\n"
            'let prompt = asset("prompts/review.md")\n'
            "program def main() -> unit = ()\n",
            encoding="utf-8",
        )
        archive = tmp_path / "alpha.agmpkg"

        run_agm(["pkg", "install", str(dependency)], env=env, cwd=tmp_path)
        result = run_agm(
            ["pkg", "create", str(package), "-o", str(archive)],
            env=env,
            cwd=tmp_path,
            check=False,
        )

        assert result.returncode == 1
        assert not archive.exists()

    def test_package_with_a_python_companion_runs_and_uninstalls(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        store = tmp_path / "agm-home" / "packages" / "alpha" / "1.0.0"
        package = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        (package / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
            '[commands]\nshout = { program = "alpha/main::main" }\n',
            encoding="utf-8",
        )
        (package / "src" / "main.agl").write_text(
            "extern def shout(value: text) -> text\n"
            'program def main() -> unit = print(shout("hi"))\n',
            encoding="utf-8",
        )
        (package / "src" / "main.py").write_text(
            "def shout(value):\n    return value.upper()\n", encoding="utf-8"
        )

        install = run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        run = run_agm(["shout"], env=env, cwd=tmp_path)
        uninstall = run_agm(["pkg", "uninstall", "alpha"], env=env, cwd=tmp_path)

        assert install.returncode == 0
        assert run.stdout == "HI\n"
        # Running the companion must leave the immutable store exactly as its
        # RECORD describes it, or removal strands the package tree.
        assert uninstall.returncode == 0
        assert not store.exists()
        assert not (store.parent / ".uninstalling").exists()

    def test_install_import_uninstall_and_inspect_package(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        package = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        program = tmp_path / "program.agl"
        program.write_text("import alpha/main\nprogram def main() -> unit = ()\n", encoding="utf-8")

        install = run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        listing = run_agm(["pkg", "list"], env=env, cwd=tmp_path)
        info = run_agm(["pkg", "info", "alpha"], env=env, cwd=tmp_path)
        imported = run_agm(["exec", str(program)], env=env, cwd=tmp_path)
        uninstall = run_agm(["pkg", "uninstall", "alpha"], env=env, cwd=tmp_path)
        missing_import = run_agm(["exec", str(program)], env=env, cwd=tmp_path, check=False)
        unknown = run_agm(["pkg", "uninstall", "alpha"], env=env, cwd=tmp_path, check=False)

        assert install.returncode == 0
        assert "alpha" in listing.stdout
        assert "1.0.0" in info.stdout
        assert imported.returncode == 0
        assert uninstall.returncode == 0
        assert missing_import.returncode == 1
        assert unknown.returncode == 1

    def test_switch_and_uninstall_exact_package_versions(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        for version in ("1.0.1", "1.0.2"):
            source = _write_store_test_package(tmp_path / version, "alpha", version)
            manifest = source / "package.toml"
            manifest.write_text(
                manifest.read_text()
                + '\n[commands]\nalpha-version = { program = "alpha/main::main" }\n'
            )
            (source / "src" / "main.agl").write_text(
                f'program def main() -> unit = print("{version}")\n'
            )
            run_agm(["pkg", "install", str(source)], env=env, cwd=tmp_path)

        run_agm(["pkg", "switch", "alpha@1.0.1"], env=env, cwd=tmp_path)
        selected = run_agm(["alpha-version"], env=env, cwd=tmp_path)
        listing = run_agm(["pkg", "list"], env=env, cwd=tmp_path)
        run_agm(["pkg", "uninstall", "alpha@1.0.2"], env=env, cwd=tmp_path)
        final = run_agm(["pkg", "list"], env=env, cwd=tmp_path)

        assert "alpha 1.0.1 active" in listing.stdout
        assert "alpha 1.0.2 installed" in listing.stdout
        assert selected.stdout == "1.0.1\n"
        assert final.stdout.strip() == "alpha 1.0.1 active"

    def test_info_reports_python_requirements_and_whether_they_hold(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        package = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        header = '[package]\nname = "alpha"\nversion = "1.0.0"\n\n[python]\n'
        (package / "package.toml").write_text(
            header + "dependencies = ['packaging>=1', 'agm-e2e-absent; python_version < \"3\"']\n",
            encoding="utf-8",
        )

        run_agm(["pkg", "install", "--editable", str(package)], env=env, cwd=tmp_path)
        held = run_agm(["pkg", "info", "alpha"], env=env, cwd=tmp_path)
        (package / "package.toml").write_text(
            header + 'dependencies = ["packaging>=1", "agm-e2e-absent>=1"]\n', encoding="utf-8"
        )
        missing = run_agm(["pkg", "info", "alpha"], env=env, cwd=tmp_path)

        held_lines = held.stdout.splitlines()
        assert "installed" in next(line for line in held_lines if "packaging>=1" in line)
        assert "not applicable" in next(line for line in held_lines if "agm-e2e-absent" in line)
        assert "unsatisfied" not in held.stdout
        assert "missing" in next(
            line for line in missing.stdout.splitlines() if "agm-e2e-absent>=1" in line
        )

    def test_registered_commands_restore_the_remaining_active_owner(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        alpha = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        bravo = _write_store_test_package(tmp_path / "bravo-source", "bravo", "1.0.0")
        (alpha / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "alpha/main::main" }\n',
            encoding="utf-8",
        )
        (bravo / "package.toml").write_text(
            '[package]\nname = "bravo"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "bravo/main::main" }\n',
            encoding="utf-8",
        )
        (alpha / "src" / "main.agl").write_text(
            'program def main() -> unit = print "alpha"\n', encoding="utf-8"
        )
        (bravo / "src" / "main.agl").write_text(
            'program def main() -> unit = print "bravo"\n', encoding="utf-8"
        )

        installed_alpha = run_agm(["pkg", "install", str(alpha)], env=env, cwd=tmp_path)
        listed_alpha = run_agm(["pkg", "list"], env=env, cwd=tmp_path)
        refused = run_agm(["pkg", "install", str(bravo)], env=env, cwd=tmp_path, check=False)
        shadowed = run_agm(["pkg", "install", "--shadow", str(bravo)], env=env, cwd=tmp_path)
        listed_shadow = run_agm(["pkg", "list"], env=env, cwd=tmp_path)
        winner_dispatch = run_agm(["launch"], env=env, cwd=tmp_path)
        uninstalled = run_agm(["pkg", "uninstall", "bravo"], env=env, cwd=tmp_path)
        listed_uninstalled = run_agm(["pkg", "list"], env=env, cwd=tmp_path)
        restored_dispatch = run_agm(["launch"], env=env, cwd=tmp_path)

        assert installed_alpha.returncode == 0
        assert "alpha 1.0.0 active" in listed_alpha.stdout
        assert refused.returncode == 1
        assert shadowed.returncode == 0
        assert "shadowed command launch from alpha" in shadowed.stdout
        assert "bravo 1.0.0 active" in listed_shadow.stdout
        assert winner_dispatch.stdout == "bravo\n"
        assert uninstalled.returncode == 0
        assert "alpha 1.0.0 active" in listed_uninstalled.stdout
        assert restored_dispatch.stdout == "alpha\n"

    def _write_tools_command_package(self, tmp_path: Path, home: Path) -> Path:
        """Write a two-command ``tools`` package and the config its programs read."""
        package = _write_store_test_package(tmp_path / "tools-source", "tools", "1.0.0")
        (package / "package.toml").write_text(
            '[package]\nname = "tools"\nversion = "1.0.0"\n\n'
            "[commands]\n"
            'publish = { program = "tools/main::main" }\n'
            '"tools inspect" = { program = "tools/inspect::main" }\n',
            encoding="utf-8",
        )
        (package / "src" / "main.agl").write_text(
            "import std/config\n"
            'let noun = "subject"\n'
            '@doc("Publish a %{noun}")\n'
            "program def main(@arg-named subject: text) -> unit =\n"
            "  print subject\n"
            "  print std/config::strict-json\n"
            '  let _ = exec("true")\n',
            encoding="utf-8",
        )
        (package / "src" / "inspect.agl").write_text(
            "program def main(@arg-named subject: text) -> unit = print subject\n",
            encoding="utf-8",
        )
        home.mkdir()
        (home / "config.toml").write_text(
            '["tools/main".main]\nsubject = "configured"\nstrict-json = true\n',
            encoding="utf-8",
        )
        return package

    def test_registered_commands_expose_help_and_multiword_command_paths(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        home = tmp_path / "agm-home"
        env["AGM_HOME"] = str(home)
        package = self._write_tools_command_package(tmp_path, home)

        installed = run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        help_result = run_agm(["help"], env=env, cwd=tmp_path)
        command_help = run_agm(["publish", "--help"], env=env, cwd=tmp_path)
        inspected = run_agm(["tools", "inspect", "--subject", "trailing"], env=env, cwd=tmp_path)

        assert installed.returncode == 0
        assert "publish" in help_result.stdout
        assert "Publish a subject" in help_result.stdout
        assert "agm publish" in command_help.stdout
        assert "--subject" in command_help.stdout
        assert inspected.stdout == "trailing\n"

    def test_package_group_aliases_share_help_and_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        home = tmp_path / "agm-home"
        env["AGM_HOME"] = str(home)
        package = self._write_tools_command_package(tmp_path, home)
        manifest = package / "package.toml"
        with manifest.open("a") as stream:
            stream.write(
                'tools = { doc = "Choose a tools workflow." }\n'
                '[aliases]\nt = "tools"\ninspect = "tools inspect"\n'
            )
        (home / "config.toml").write_text('[inspect]\nsubject = "aliased"\n')
        run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        group = run_agm(["t"], env=env, cwd=tmp_path)
        assert "Choose a tools workflow." in group.stdout
        assert "inspect" in group.stdout
        for command in (["t", "inspect"], ["inspect"], ["tools", "inspect"]):
            result = run_agm(command, env=env, cwd=tmp_path)
            assert result.stdout == "aliased\n"

    def test_registered_commands_resolve_arguments_from_flags_config_and_engine_settings(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        home = tmp_path / "agm-home"
        env["AGM_HOME"] = str(home)
        package = self._write_tools_command_package(tmp_path, home)

        installed = run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        published = run_agm(["publish", "--subject", "flag"], env=env, cwd=tmp_path)
        configured = run_agm(["publish"], env=env, cwd=tmp_path)
        removed_dry_run = run_agm(["publish", "--dry-run"], env=env, cwd=tmp_path, check=False)
        uninstalled = run_agm(["pkg", "uninstall", "tools"], env=env, cwd=tmp_path)
        unknown = run_agm(["publish"], env=env, cwd=tmp_path, check=False)

        assert installed.returncode == 0
        assert published.stdout == "flag\ntrue\n"
        assert configured.stdout == "configured\ntrue\n"
        assert removed_dry_run.returncode != 0
        assert uninstalled.returncode == 0
        assert unknown.returncode != 0

    def test_registered_commands_accept_exec_run_time_options(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        home = tmp_path / "agm-home"
        env["AGM_HOME"] = str(home)
        package = self._write_tools_command_package(tmp_path, home)
        trace = tmp_path / "trace.jsonl"

        run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        overridden = run_agm(
            ["publish", "--no-strict-json", "--trace-file", str(trace), "--subject", "flag"],
            env=env,
            cwd=tmp_path,
        )
        timed = run_agm(
            ["publish", "--timeout", "5s", "--max-call-depth", "64", "--no-trace"],
            env=env,
            cwd=tmp_path,
        )
        conflicting = run_agm(
            ["publish", "--trace", "--no-trace"], env=env, cwd=tmp_path, check=False
        )

        assert overridden.stdout == "flag\nfalse\n"
        assert trace.stat().st_size > 0
        assert timed.stdout == "configured\ntrue\n"
        assert conflicting.returncode == 1
        assert conflicting.stdout == ""

    def test_registered_commands_honor_program_value_arguments_and_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """A registered command's own ``program def`` value parameters bind
        exactly like ``agm exec``'s: positional and option arguments, CLI
        overriding the program's qualified config table, and ``--help``/``-h``
        rendering the command's own help from the signature.
        """
        home = tmp_path / "agm-home"
        env["AGM_HOME"] = str(home)
        package = _write_store_test_package(tmp_path / "tools-source", "tools", "1.0.0")
        (package / "package.toml").write_text(
            '[package]\nname = "tools"\nversion = "1.0.0"\n\n'
            "[commands]\n"
            'greet = { program = "tools/main::main" }\n',
            encoding="utf-8",
        )
        (package / "src" / "main.agl").write_text(
            '@doc("Greet someone")\n'
            'program def main(@arg-pos name: text, @arg-std tag: text = "default") -> unit =\n'
            '  print(name ++ ":" ++ tag)\n',
            encoding="utf-8",
        )
        home.mkdir()
        (home / "config.toml").write_text(
            '["tools/main".main]\ntag = "configured"\n', encoding="utf-8"
        )

        installed = run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        command_help = run_agm(["greet", "--help"], env=env, cwd=tmp_path)
        short_help = run_agm(["greet", "-h"], env=env, cwd=tmp_path)
        configured = run_agm(["greet", "alice"], env=env, cwd=tmp_path)
        overridden = run_agm(["greet", "alice", "--tag", "cli"], env=env, cwd=tmp_path)

        assert installed.returncode == 0
        assert "<name>" in command_help.stdout
        assert "--tag" in command_help.stdout
        assert "Greet someone" in command_help.stdout
        assert_lists_execution_options(command_help.stdout)
        assert execution_options_is_last(command_help.stdout)
        assert short_help.returncode == 0
        assert "--tag" in short_help.stdout
        assert configured.stdout == "alice:configured\n"
        assert overridden.stdout == "alice:cli\n"

    def test_registered_commands_resolve_manifest_paths_in_the_package(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        package = _write_store_test_package(tmp_path / "tools-source", "tools", "1.0.0")
        (package / "package.toml").write_text(
            '[package]\nname = "tools"\nversion = "1.0.0"\n\n'
            '[commands]\nreport = { program = "tools/main::main" }\n\n'
            '[config]\ndata = "data.txt"\ntrace-file = "trace.jsonl"\n',
            encoding="utf-8",
        )
        (package / "src" / "main.agl").write_text(
            "program def main(data: path) -> unit = print(data)\n", encoding="utf-8"
        )
        for name in ("data.txt", "trace.jsonl"):
            (package / name).write_text("", encoding="utf-8")
        workdir = tmp_path / "work"
        workdir.mkdir()

        run_agm(["pkg", "install", "--editable", str(package)], env=env, cwd=tmp_path)
        report = run_agm(["report"], env=env, cwd=workdir)

        assert report.stdout == f"{package / 'data.txt'}\n"
        assert (package / "trace.jsonl").stat().st_size > 0
        assert list(workdir.iterdir()) == []

    def test_editable_registered_command_rereads_its_manifest_at_dispatch(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        package = _write_store_test_package(tmp_path / "tools-source", "tools", "1.0.0")
        (package / "package.toml").write_text(
            '[package]\nname = "tools"\nversion = "1.0.0"\n\n'
            '[commands]\nlive = { program = "tools/main::main" }\n',
            encoding="utf-8",
        )
        (package / "src" / "main.agl").write_text(
            'program def main() -> unit = print "old"\n', encoding="utf-8"
        )
        (package / "src" / "updated.agl").write_text(
            'program def main() -> unit = print "new"\n', encoding="utf-8"
        )

        installed = run_agm(["pkg", "install", "--editable", str(package)], env=env, cwd=tmp_path)
        before_edit = run_agm(["live"], env=env, cwd=tmp_path)
        (package / "package.toml").write_text(
            '[package]\nname = "tools"\nversion = "1.0.0"\n\n'
            '[commands]\nlive = { program = "tools/updated::main" }\n',
            encoding="utf-8",
        )
        after_edit = run_agm(["live"], env=env, cwd=tmp_path)

        assert installed.returncode == 0
        assert before_edit.stdout == "old\n"
        assert after_edit.stdout == "new\n"

    def test_registered_command_fallback_reports_a_malformed_activation_index_cleanly(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        index_path = tmp_path / "agm-home" / "packages" / "index.toml"
        index_path.parent.mkdir(parents=True)
        index_path.write_text("[commands\n", encoding="utf-8")

        result = run_agm(["unknown"], env=env, cwd=tmp_path, check=False)

        assert result.returncode != 0
        assert result.stderr
        assert "Traceback" not in result.stderr

    def test_registered_command_reconciles_a_stale_activation_index_entry(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        package = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        (package / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "alpha/main::main" }\n',
            encoding="utf-8",
        )
        (package / "src" / "main.agl").write_text(
            'program def main() -> unit = print "launched"\n', encoding="utf-8"
        )

        installed = run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        launched = run_agm(["launch"], env=env, cwd=tmp_path)
        index_path = tmp_path / "agm-home" / "packages" / "index.toml"
        index_path.write_text(
            index_path.read_text(encoding="utf-8").replace("alpha/main::main", "alpha/main::stale"),
            encoding="utf-8",
        )
        reconciled = run_agm(["launch"], env=env, cwd=tmp_path)

        assert installed.returncode == 0
        assert launched.stdout == "launched\n"
        assert reconciled.stdout == "launched\n"

    def test_create_archive_install_and_url_dependency_install_are_hermetic(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        bravo = _write_store_test_package(tmp_path / "bravo-source", "bravo", "1.0.0")
        archive = tmp_path / "bravo.agmpkg"
        created = run_agm(["pkg", "create", str(bravo), "-o", str(archive)], env=env, cwd=tmp_path)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        alpha = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        (alpha / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "1.0.0"\n\n[dependencies]\n'
            'bravo = { version = "1", url = "URL", hash = "sha256=' + digest + '" }\n',
            encoding="utf-8",
        )
        program = tmp_path / "program.agl"
        program.write_text("import alpha/main\nprogram def main() -> unit = ()\n", encoding="utf-8")

        direct = run_agm(["pkg", "install", str(archive)], env=env, cwd=tmp_path)
        run_agm(["pkg", "uninstall", "bravo"], env=env, cwd=tmp_path)
        with loopback_server(
            functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))
        ) as server:
            manifest = (alpha / "package.toml").read_text(encoding="utf-8")
            (alpha / "package.toml").write_text(
                manifest.replace("URL", f"{server}/bravo.agmpkg"), encoding="utf-8"
            )
            installed = run_agm(["pkg", "install", str(alpha)], env=env, cwd=tmp_path)

        executed = run_agm(["exec", str(program)], env=env, cwd=tmp_path)
        listing = run_agm(["pkg", "list"], env=env, cwd=tmp_path)

        assert created.returncode == direct.returncode == installed.returncode == 0
        assert executed.returncode == 0
        # bravo was uninstalled before alpha's install, so only the URL fetch restored it.
        assert listing.stdout.splitlines() == ["alpha 1.0.0 active", "bravo 1.0.0 active"]

    def test_url_dependency_refuses_a_wrong_declared_sha256(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        bravo = _write_store_test_package(tmp_path / "bravo-source", "bravo", "1.0.0")
        archive = tmp_path / "bravo.agmpkg"
        from agnette.packages.archive import write_archive

        write_archive(bravo, archive)
        alpha = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        with loopback_server(
            functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))
        ) as server:
            (alpha / "package.toml").write_text(
                '[package]\nname = "alpha"\nversion = "1.0.0"\n\n[dependencies]\n'
                f'bravo = {{ version = "1", url = "{server}/bravo.agmpkg", hash = "sha256='
                + "0" * 64
                + '" }\n',
                encoding="utf-8",
            )
            refused = run_agm(["pkg", "install", str(alpha)], env=env, cwd=tmp_path, check=False)

        assert refused.returncode == 1
        assert not (tmp_path / "agm-home" / "packages" / "alpha").exists()

    def test_create_and_archive_install_dry_runs_do_not_write_and_report_plans(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        source = _write_store_test_package(tmp_path / "source", "alpha", "1.0.0")
        archive = tmp_path / "alpha.agmpkg"

        created = run_agm(
            ["pkg", "create", str(source), "-o", str(archive), "--dry-run"],
            env=env,
            cwd=tmp_path,
        )
        assert created.returncode == 0
        assert "dry-run: agm create-package-archive" in created.stdout
        assert unplanned_lines(created.stdout) == []
        assert not archive.exists()
        assert not (tmp_path / "agm-home").exists()

        write_archive = run_agm(
            ["pkg", "create", str(source), "-o", str(archive)], env=env, cwd=tmp_path
        )
        assert write_archive.returncode == 0
        assert archive.is_file()
        archive_before = archive.read_bytes()
        installed = run_agm(["pkg", "install", str(archive), "--dry-run"], env=env, cwd=tmp_path)

        assert archive.read_bytes() == archive_before
        assert installed.returncode == 0
        assert "dry-run: agm install-package-archive" in installed.stdout
        assert unplanned_lines(installed.stdout) == []
        assert not (tmp_path / "agm-home").exists()

    def test_check_accepts_a_path_dependency_but_create_requires_a_portable_source(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        bravo = _write_store_test_package(tmp_path / "bravo", "bravo", "1.0.0")
        alpha = _write_store_test_package(tmp_path / "alpha", "alpha", "1.0.0")
        (alpha / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "1.0.0"\n\n[dependencies]\n'
            'bravo = { version = "1", path = "../bravo" }\n',
            encoding="utf-8",
        )

        checked = run_agm(["pkg", "check", str(alpha)], env=env, cwd=tmp_path)
        rejected = run_agm(["pkg", "create", str(alpha)], env=env, cwd=tmp_path, check=False)
        installed = run_agm(["pkg", "install", str(bravo)], env=env, cwd=tmp_path)
        created = run_agm(["pkg", "create", str(alpha)], env=env, cwd=tmp_path)

        assert checked.returncode == 0
        assert rejected.returncode == 1
        assert installed.returncode == 0
        assert created.returncode == 0

    def test_editable_package_reflects_live_edits_and_dry_run_does_not_install(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        package = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")

        dry_run = run_agm(["pkg", "install", str(package), "--dry-run"], env=env, cwd=tmp_path)
        assert dry_run.returncode == 0
        assert not (tmp_path / "agm-home").exists()

        editable = run_agm(["pkg", "install", "--editable", str(package)], env=env, cwd=tmp_path)
        program = tmp_path / "program.agl"
        program.write_text("import alpha/main\nprogram def main() -> unit = ()\n", encoding="utf-8")
        before_edit = run_agm(["exec", str(program)], env=env, cwd=tmp_path)
        (package / "src" / "main.agl").write_text("not valid AgL\n", encoding="utf-8")
        after_edit = run_agm(["exec", str(program)], env=env, cwd=tmp_path, check=False)
        listing = run_agm(["pkg", "list"], env=env, cwd=tmp_path)

        assert not (tmp_path / "agm-home" / "packages" / "alpha" / "1.0.0").exists()
        assert editable.returncode == 0
        assert before_edit.returncode == 0
        assert after_edit.returncode == 1
        assert "editable" in listing.stdout

    def test_dry_run_uninstall_keeps_an_active_package(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "isolated-agm-home")
        package = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        root = tmp_path / "isolated-agm-home" / "packages" / "alpha" / "1.0.0"

        installed = run_agm(["pkg", "install", str(package)], env=env, cwd=tmp_path)
        assert installed.returncode == 0
        assert root.is_dir()
        index = root.parent.parent / "index.toml"
        index_before = index.read_bytes()
        files_before = {
            path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()
        }

        dry_run = run_agm(["pkg", "uninstall", "alpha", "--dry-run"], env=env, cwd=tmp_path)
        assert dry_run.returncode == 0
        assert root.is_dir()
        assert index.read_bytes() == index_before
        assert {
            path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()
        } == files_before

        listing = run_agm(["pkg", "list"], env=env, cwd=tmp_path)
        assert "alpha" in listing.stdout

    def test_uninstall_refuses_an_unsatisfied_dependency_in_an_isolated_agm_home(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        agm_home = tmp_path / "isolated-agm-home"
        env["AGM_HOME"] = str(agm_home)
        bravo = _write_store_test_package(tmp_path / "bravo-source", "bravo", "1.0.0")
        alpha = _write_store_test_package(tmp_path / "alpha-source", "alpha", "1.0.0")
        (alpha / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
            '[dependencies]\nbravo = { version = "1.0", path = "../bravo-source" }\n',
            encoding="utf-8",
        )

        installed_bravo = run_agm(["pkg", "install", str(bravo)], env=env, cwd=tmp_path)
        installed_alpha = run_agm(["pkg", "install", str(alpha)], env=env, cwd=tmp_path)
        refused = run_agm(["pkg", "uninstall", "bravo"], env=env, cwd=tmp_path, check=False)

        assert installed_bravo.returncode == 0
        assert installed_alpha.returncode == 0
        assert refused.returncode == 1
        assert (agm_home / "packages" / "alpha" / "1.0.0").is_dir()
        assert (agm_home / "packages" / "bravo" / "1.0.0").is_dir()

    def test_store_keeps_versions_side_by_side_and_project_pin_overrides_active(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        one = _write_store_test_package(tmp_path / "alpha-one", "alpha", "1.0.0")
        two = _write_store_test_package(tmp_path / "alpha-two", "alpha", "2.0.0")
        # Name resolution is part of install-time package validation, so the
        # version that must not be selected fails later, when it is typechecked.
        (two / "src" / "main.agl").write_text(
            'let broken: int = "text"\nprogram def main() -> unit = ()\n', encoding="utf-8"
        )
        project = tmp_path / "project"
        config = project / "config"
        config.mkdir(parents=True)
        (config / "config.toml").write_text('[packages]\nalpha = "1.0.0"\n', encoding="utf-8")
        program = project / "program.agl"
        program.write_text("import alpha/main\nprogram def main() -> unit = ()\n", encoding="utf-8")

        run_agm(["pkg", "install", str(one)], env=env, cwd=tmp_path)
        run_agm(["pkg", "install", str(two)], env=env, cwd=tmp_path)
        listing = run_agm(["pkg", "list"], env=env, cwd=tmp_path)
        env["PROJ_DIR"] = str(project)
        pinned = run_agm(["exec", str(program)], env=env, cwd=project)
        pinned_listing = run_agm(["pkg", "list"], env=env, cwd=project)
        del env["PROJ_DIR"]
        unpinned = run_agm(["exec", str(program)], env=env, cwd=tmp_path, check=False)

        store = tmp_path / "agm-home" / "packages" / "alpha"
        assert (store / "1.0.0").is_dir()
        assert (store / "2.0.0").is_dir()
        assert "1.0.0" in listing.stdout
        assert "2.0.0" in listing.stdout
        assert pinned_listing.stdout.splitlines() == [
            "alpha 1.0.0 active global",
            "alpha 2.0.0 active global (shadowed)",
        ]
        assert pinned.returncode == 0
        assert unpinned.returncode == 1


def _write_marked_package(
    root: Path,
    name: str,
    version: str,
    output: str,
    *,
    manifest_tail: str = "",
    commands: tuple[str, ...] = (),
) -> Path:
    """Write a package whose ``main`` program prints *output*.

    *commands* register that program under each path; *manifest_tail* is appended to the manifest.
    """
    package = _write_store_test_package(root, name, version)
    manifest = package / "package.toml"
    registered = "\n[commands]\n" if commands else ""
    for path in commands:
        registered += f'{path} = {{ program = "{name}/main::main" }}\n'
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + manifest_tail + registered, encoding="utf-8"
    )
    (package / "src" / "main.agl").write_text(
        f'program def main() -> unit = print("{output}")\n', encoding="utf-8"
    )
    return package


class TestProjectPackages:
    """``agm pkg ... --project``: the project-local store layered over the global one."""

    @pytest.fixture
    def scene(
        self, tmp_path: Path, env: dict[str, str]
    ) -> tuple[Path, dict[str, str], dict[str, str]]:
        """A project directory plus the environments inside and outside it."""
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        project = tmp_path / "project"
        project.mkdir()
        inside = {**env, "PROJ_DIR": str(project)}
        return project, inside, env

    def test_a_project_package_is_visible_only_inside_the_project(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        source = _write_marked_package(tmp_path / "src", "alpha", "1.0.0", "project alpha")

        installed = run_agm(["pkg", "install", "--project", str(source)], env=inside, cwd=project)
        here = run_agm(["exec", "alpha/main::main"], env=inside, cwd=project)
        elsewhere = run_agm(["exec", "alpha/main::main"], env=outside, cwd=tmp_path, check=False)
        listing = run_agm(["pkg", "list"], env=outside, cwd=tmp_path)

        assert installed.returncode == 0
        assert (project / "packages" / "alpha" / "1.0.0" / "package.toml").is_file()
        assert not (tmp_path / "agm-home" / "packages" / "alpha").exists()
        assert here.stdout == "project alpha\n"
        assert elsewhere.returncode == 1
        assert "alpha" not in listing.stdout

    @pytest.mark.parametrize(
        "args",
        [
            ["install", "--project", "SRC"],
            ["uninstall", "--project", "alpha"],
            ["switch", "--project", "alpha@1.0.0"],
            ["sync", "--project"],
        ],
    )
    def test_project_flag_requires_a_current_project(
        self,
        tmp_path: Path,
        scene: tuple[Path, dict[str, str], dict[str, str]],
        args: list[str],
    ) -> None:
        _, _, outside = scene
        source = _write_marked_package(tmp_path / "src", "alpha", "1.0.0", "alpha")

        result = run_agm(
            ["pkg", *[str(source) if arg == "SRC" else arg for arg in args]],
            env=outside,
            cwd=tmp_path,
            check=False,
        )

        assert result.returncode == 1
        assert result.stderr
        assert not (tmp_path / "packages").exists()

    def test_project_requirements_go_to_the_project_overlay(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, _ = scene
        log = _install_fake_uv(tmp_path / "bin", inside)
        alpha = write_python_package(tmp_path / "alpha", "alpha", "agm-test-absent-alpha>=1")
        overlay = project / "packages" / ".python"

        installed = run_agm(["pkg", "install", "--project", str(alpha)], env=inside, cwd=project)
        runs = log.read_text(encoding="utf-8").splitlines()
        synced = run_agm(["pkg", "sync", "--project"], env=inside, cwd=project)
        rebuilt = log.read_text(encoding="utf-8").splitlines()
        built = (overlay / "agm_test_absent_alpha.py").is_file() and overlay.is_symlink()
        removed = run_agm(["pkg", "uninstall", "--project", "alpha"], env=inside, cwd=project)

        assert installed.returncode == 0
        assert len(runs) == 1
        assert "--target" in runs[0]
        assert "-c" in runs[0].split()
        assert runs[0].split()[-1] == "agm-test-absent-alpha>=1"
        assert synced.returncode == 0
        assert len(rebuilt) == 2
        assert built
        assert removed.returncode == 0
        assert not overlay.exists()
        assert len(log.read_text(encoding="utf-8").splitlines()) == 2

    @pytest.fixture
    def editable_alpha(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> Path:
        """An editable project package whose companion imports its overlay requirement."""
        project, inside, _ = scene
        _install_fake_uv(tmp_path / "bin", inside)
        alpha = write_python_package(tmp_path / "alpha", "alpha", "agm-test-absent-alpha>=1")
        (alpha / "src" / "main.agl").write_text(
            "extern def value() -> text\nprogram def main() -> unit = print(value())\n",
            encoding="utf-8",
        )
        (alpha / "src" / "main.py").write_text(
            "import agm_test_absent_alpha\n\n\ndef value():\n"
            "    return agm_test_absent_alpha.VALUE\n",
            encoding="utf-8",
        )
        run_agm(["pkg", "install", "--project", "--editable", str(alpha)], env=inside, cwd=project)
        return alpha

    def test_an_editable_project_package_runs_with_the_project_overlay(
        self, scene: tuple[Path, dict[str, str], dict[str, str]], editable_alpha: Path
    ) -> None:
        _, inside, _ = scene

        by_name = run_agm(["exec", "alpha/main::main"], env=inside, cwd=editable_alpha)

        assert by_name.stdout == "overlay\n"

    def test_check_in_an_active_editable_project_package_sees_its_overlay(
        self, scene: tuple[Path, dict[str, str], dict[str, str]], editable_alpha: Path
    ) -> None:
        _, inside, outside = scene

        inside_project = run_agm(["pkg", "check"], env=inside, cwd=editable_alpha)
        outside_project = run_agm(["pkg", "check"], env=outside, cwd=editable_alpha, check=False)

        assert inside_project.returncode == 0
        assert outside_project.returncode == 1

    def test_project_switch_uninstall_and_sync(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, _ = scene
        for version in ("1.0.0", "2.0.0"):
            source = _write_marked_package(tmp_path / version, "alpha", version, f"alpha {version}")
            run_agm(["pkg", "install", "--project", str(source)], env=inside, cwd=project)
        latest = run_agm(["exec", "alpha/main::main"], env=inside, cwd=project)

        switched = run_agm(["pkg", "switch", "--project", "alpha@1.0.0"], env=inside, cwd=project)
        earlier = run_agm(["exec", "alpha/main::main"], env=inside, cwd=project)
        synced = run_agm(["pkg", "sync", "--project"], env=inside, cwd=project)
        removed = run_agm(["pkg", "uninstall", "--project", "alpha@2.0.0"], env=inside, cwd=project)
        gone = run_agm(["pkg", "uninstall", "--project", "alpha"], env=inside, cwd=project)
        absent = run_agm(["exec", "alpha/main::main"], env=inside, cwd=project, check=False)

        assert latest.stdout == "alpha 2.0.0\n"
        assert switched.returncode == 0
        assert earlier.stdout == "alpha 1.0.0\n"
        assert synced.returncode == 0
        assert removed.returncode == 0
        assert not (project / "packages" / "alpha" / "2.0.0").exists()
        assert gone.returncode == 0
        assert not (project / "packages" / "alpha" / "1.0.0").exists()
        assert absent.returncode == 1

    def test_project_editable_archive_and_reinstall(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, _ = scene
        live = _write_marked_package(tmp_path / "live", "live", "1.0.0", "first")
        packed = _write_marked_package(tmp_path / "packed", "packed", "1.0.0", "packed")
        archive = tmp_path / "packed.agmpkg"
        run_agm(["pkg", "create", str(packed), "-o", str(archive)], env=inside, cwd=project)

        editable = run_agm(
            ["pkg", "install", "--project", "--editable", str(live)], env=inside, cwd=project
        )
        (live / "src" / "main.agl").write_text(
            'program def main() -> unit = print("second")\n', encoding="utf-8"
        )
        edited = run_agm(["exec", "live/main::main"], env=inside, cwd=project)
        from_archive = run_agm(
            ["pkg", "install", "--project", str(archive)], env=inside, cwd=project
        )
        (packed / "src" / "main.agl").write_text(
            'program def main() -> unit = print("repacked")\n', encoding="utf-8"
        )
        reinstalled = run_agm(
            ["pkg", "install", "--project", "--reinstall", str(packed)], env=inside, cwd=project
        )
        replaced = run_agm(["exec", "packed/main::main"], env=inside, cwd=project)

        assert editable.returncode == 0
        assert not (project / "packages" / "live" / "1.0.0").exists()
        assert edited.stdout == "second\n"
        assert from_archive.returncode == 0
        assert reinstalled.returncode == 0
        assert replaced.stdout == "repacked\n"

    def test_a_pin_resolves_the_project_store_before_the_global_one(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        for label, store_args, home_env in (
            ("global 1", [], outside),
            ("project 1", ["--project"], inside),
            ("project 2", ["--project"], inside),
        ):
            version = label[-1] + ".0.0"
            source = _write_marked_package(
                tmp_path / label.replace(" ", "-"), "alpha", version, label
            )
            run_agm(["pkg", "install", *store_args, str(source)], env=home_env, cwd=project)
        (project / "config").mkdir()
        (project / "config" / "config.toml").write_text(
            '[packages]\nalpha = "1.0.0"\n', encoding="utf-8"
        )
        pinned = run_agm(["exec", "alpha/main::main"], env=inside, cwd=project)
        (project / "config" / "config.toml").write_text(
            '[packages]\nalpha = "3.0.0"\n', encoding="utf-8"
        )
        missing = run_agm(["exec", "alpha/main::main"], env=inside, cwd=project, check=False)

        assert pinned.stdout == "project 1\n"
        assert missing.returncode == 1

    def test_a_pin_falls_back_to_the_global_store(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        old = _write_marked_package(tmp_path / "old", "alpha", "1.0.0", "global 1")
        new = _write_marked_package(tmp_path / "new", "alpha", "2.0.0", "project 2")
        run_agm(["pkg", "install", str(old)], env=outside, cwd=project)
        run_agm(["pkg", "install", "--project", str(new)], env=inside, cwd=project)
        (project / "config").mkdir()
        (project / "config" / "config.toml").write_text(
            '[packages]\nalpha = "1.0.0"\n', encoding="utf-8"
        )

        pinned = run_agm(["exec", "alpha/main::main"], env=inside, cwd=project)

        assert pinned.stdout == "global 1\n"

    def test_a_project_install_falls_back_to_a_global_dependency(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        base = _write_marked_package(tmp_path / "base", "base", "1.0.0", "base")
        app = _write_marked_package(
            tmp_path / "app",
            "papp",
            "1.0.0",
            "papp",
            manifest_tail='\n[dependencies]\nbase = "1.0"\n',
        )
        run_agm(["pkg", "install", str(base)], env=outside, cwd=project)

        installed = run_agm(["pkg", "install", "--project", str(app)], env=inside, cwd=project)
        ran = run_agm(["exec", "papp/main::main"], env=inside, cwd=project)

        assert installed.returncode == 0
        assert not (project / "packages" / "base").exists()
        assert ran.stdout == "papp\n"

    def test_a_global_install_never_sees_the_project_store(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        base = _write_marked_package(tmp_path / "base", "base", "1.0.0", "base")
        app = _write_marked_package(
            tmp_path / "app",
            "gapp",
            "1.0.0",
            "gapp",
            manifest_tail='\n[dependencies]\nbase = "1.0"\n',
        )
        run_agm(["pkg", "install", "--project", str(base)], env=inside, cwd=project)

        refused = run_agm(["pkg", "install", str(app)], env=inside, cwd=project, check=False)

        assert refused.returncode == 1
        assert not (tmp_path / "agm-home" / "packages" / "gapp").exists()

    @pytest.mark.parametrize("args", [["sync"], ["uninstall", "alpha"], ["switch", "alpha@1.0.0"]])
    def test_project_operations_do_not_create_an_absent_project_store(
        self,
        scene: tuple[Path, dict[str, str], dict[str, str]],
        args: list[str],
    ) -> None:
        project, inside, _ = scene

        result = run_agm(
            ["pkg", args[0], "--project", *args[1:]], env=inside, cwd=project, check=False
        )

        assert result.returncode == (0 if args[0] == "sync" else 1)
        assert not (project / "packages").exists()

    @pytest.mark.parametrize("command", ["check", "create"])
    def test_resolving_commands_work_when_the_project_is_the_agm_home(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]], command: str
    ) -> None:
        project, _, outside = scene
        as_home = {**outside, "AGM_HOME": str(project), "PROJ_DIR": str(project)}
        source = _write_marked_package(tmp_path / "src", "alpha", "1.0.0", "alpha")

        result = run_agm(["pkg", command, str(source)], env=as_home, cwd=project)

        assert result.returncode == 0
        assert (tmp_path / "alpha-1.0.0.agmpkg").is_file() == (command == "create")

    def test_a_global_change_that_breaks_the_project_selection_warns(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        base = _write_marked_package(tmp_path / "base", "base", "1.0.0", "base")
        app = _write_marked_package(
            tmp_path / "app",
            "papp",
            "1.0.0",
            "papp",
            manifest_tail='\n[dependencies]\nbase = "1.0"\n',
        )
        unrelated = _write_marked_package(tmp_path / "other", "other", "1.0.0", "other")
        run_agm(["pkg", "install", str(base)], env=outside, cwd=project)
        run_agm(["pkg", "install", "--project", str(app)], env=inside, cwd=project)

        harmless = run_agm(["pkg", "install", str(unrelated)], env=inside, cwd=project)
        removed = run_agm(["pkg", "uninstall", "base"], env=inside, cwd=project)

        assert harmless.stderr == ""
        assert removed.returncode == 0
        assert "papp" in removed.stderr

    def test_project_install_rejects_the_managed_std_package(
        self, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, _ = scene
        std = Path(__file__).resolve().parents[1] / "packages" / "stdlib"

        result = run_agm(
            ["pkg", "install", "--project", str(std)], env=inside, cwd=project, check=False
        )

        assert result.returncode == 1
        assert not (project / "packages" / "std").exists()

    def test_project_commands_are_visible_only_inside_the_project_and_shadow_global_ones(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        glob = _write_marked_package(
            tmp_path / "glob", "glob", "1.0.0", "global launch", commands=("launch",)
        )
        proj = _write_marked_package(
            tmp_path / "proj", "proj", "1.0.0", "project launch", commands=("launch", "only")
        )
        run_agm(["pkg", "install", str(glob)], env=outside, cwd=project)
        installed = run_agm(["pkg", "install", "--project", str(proj)], env=inside, cwd=project)

        shadowed = run_agm(["launch"], env=inside, cwd=project)
        only = run_agm(["only"], env=inside, cwd=project)
        global_view = run_agm(["launch"], env=outside, cwd=tmp_path)
        hidden = run_agm(["only"], env=outside, cwd=tmp_path, check=False)

        assert "shadowed command launch from glob" in installed.stdout
        assert shadowed.stdout == "project launch\n"
        assert only.stdout == "project launch\n"
        assert global_view.stdout == "global launch\n"
        assert hidden.returncode != 0

    def test_a_project_package_replacing_a_global_one_registers_its_own_commands(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        old = _write_marked_package(
            tmp_path / "old", "tools", "1.0.0", "global", commands=("alpha", "beta")
        )
        new = _write_marked_package(
            tmp_path / "new", "tools", "2.0.0", "project", commands=("alpha",)
        )
        run_agm(["pkg", "install", str(old)], env=outside, cwd=project)
        run_agm(["pkg", "install", "--project", str(new)], env=inside, cwd=project)

        replaced = run_agm(["alpha"], env=inside, cwd=project)
        dropped = run_agm(["beta"], env=inside, cwd=project, check=False)
        global_alpha = run_agm(["alpha"], env=outside, cwd=tmp_path)
        global_beta = run_agm(["beta"], env=outside, cwd=tmp_path)

        assert replaced.stdout == "project\n"
        assert dropped.returncode != 0
        assert global_alpha.stdout == global_beta.stdout == "global\n"

    def test_a_project_commands_manifest_config_applies_only_inside_the_project(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        for label, version, store in (
            ("global", "1.0.0", []),
            ("project", "2.0.0", ["--project"]),
        ):
            package = _write_marked_package(
                tmp_path / f"{label}-tools",
                "tools",
                version,
                "unused",
                manifest_tail=f'\n[config]\nsubject = "{label}"\n',
                commands=("say",),
            )
            (package / "src" / "main.agl").write_text(
                'program def main(@arg-named subject: text = "none") -> unit = print(subject)\n',
                encoding="utf-8",
            )
            run_agm(["pkg", "install", *store, str(package)], env=inside, cwd=project)

        here = run_agm(["say"], env=inside, cwd=project)
        elsewhere = run_agm(["say"], env=outside, cwd=tmp_path)

        assert here.stdout == "project\n"
        assert elsewhere.stdout == "global\n"

    def test_an_editable_project_command_rereads_its_manifest_at_dispatch(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, _ = scene
        live = _write_marked_package(tmp_path / "live", "live", "1.0.0", "old", commands=("go",))
        (live / "src" / "updated.agl").write_text(
            'program def main() -> unit = print("new")\n', encoding="utf-8"
        )
        run_agm(["pkg", "install", "--project", "--editable", str(live)], env=inside, cwd=project)
        before = run_agm(["go"], env=inside, cwd=project)
        manifest = live / "package.toml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace("live/main::main", "live/updated::main"),
            encoding="utf-8",
        )

        after = run_agm(["go"], env=inside, cwd=project)

        assert before.stdout == "old\n"
        assert after.stdout == "new\n"

    def test_completion_lists_project_commands_only_inside_the_project(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        proj = _write_marked_package(tmp_path / "proj", "proj", "1.0.0", "x", commands=("zonly",))
        run_agm(["pkg", "install", "--project", str(proj)], env=inside, cwd=project)

        def complete(env: dict[str, str], cwd: Path) -> str:
            request = {"_AGM_COMPLETE": "complete_zsh", "_TYPER_COMPLETE_ARGS": "agm zo"}
            return run_agm([], env={**env, **request}, cwd=cwd).stdout

        assert "zonly" in complete(inside, project)
        assert "zonly" not in complete(outside, tmp_path)

    def test_inherit_resolves_a_command_registered_in_both_stores_to_the_project_one(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        for label, store in (("glob", []), ("proj", ["--project"])):
            package = _write_marked_package(
                tmp_path / label,
                label,
                "1.0.0",
                "unused",
                manifest_tail=f'\n[config]\nwho = "{label}"\n',
                commands=("launch",),
            )
            (package / "src" / "main.agl").write_text(
                'program def main(@arg-named who: text = "none") -> unit = print(who)\n',
                encoding="utf-8",
            )
            run_agm(["pkg", "install", *store, str(package)], env=inside, cwd=project)
        script = tmp_path / "script.agl"
        script.write_text(
            'program def main(@inherit("launch.who") who: text = "none") -> unit = print(who)\n',
            encoding="utf-8",
        )

        here = run_agm(["exec", str(script)], env=inside, cwd=project)
        elsewhere = run_agm(["exec", str(script)], env=outside, cwd=tmp_path)

        assert here.stdout == "proj\n"
        assert elsewhere.stdout == "glob\n"

    def test_inherit_resolves_a_command_as_dispatch_does_inside_a_development_checkout(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, _ = scene
        packages = {}
        for label in ("glob", "dev"):
            packages[label] = _write_marked_package(
                tmp_path / label,
                label,
                "1.0.0",
                "unused",
                manifest_tail=f'\n[config]\nwho = "{label}"\n',
                commands=("launch",),
            )
            (packages[label] / "src" / "main.agl").write_text(
                'program def main(@arg-named who: text = "none") -> unit = print(who)\n',
                encoding="utf-8",
            )
        run_agm(["pkg", "install", str(packages["glob"])], env=inside, cwd=project)
        script = packages["dev"] / "src" / "script.agl"
        script.write_text(
            'program def main(@inherit("launch.who") who: text = "none") -> unit = print(who)\n',
            encoding="utf-8",
        )

        dispatched = run_agm(["launch"], env=inside, cwd=packages["dev"])
        inherited = run_agm(["exec", str(script)], env=inside, cwd=project)

        assert dispatched.stdout == inherited.stdout == "glob\n"

    def test_list_and_info_show_both_stores_and_mark_shadowed_packages(
        self, tmp_path: Path, scene: tuple[Path, dict[str, str], dict[str, str]]
    ) -> None:
        project, inside, outside = scene
        base = _write_marked_package(tmp_path / "base", "base", "1.0.0", "base")
        old = _write_marked_package(tmp_path / "old", "tools", "1.0.0", "old")
        new = _write_marked_package(
            tmp_path / "new",
            "tools",
            "2.0.0",
            "new",
            manifest_tail='\n[dependencies]\nbase = "1.0"\n',
        )
        for source in (base, old):
            run_agm(["pkg", "install", str(source)], env=outside, cwd=project)
        only = _write_marked_package(tmp_path / "only", "only", "1.0.0", "only")
        run_agm(["pkg", "install", "--project", str(new)], env=inside, cwd=project)
        run_agm(["pkg", "install", "--project", str(only)], env=inside, cwd=project)

        listed = run_agm(["pkg", "list"], env=inside, cwd=project).stdout.splitlines()
        plain = run_agm(["pkg", "list"], env=outside, cwd=tmp_path).stdout
        info = run_agm(["pkg", "info", "tools"], env=inside, cwd=project).stdout
        global_info = run_agm(["pkg", "info", "base"], env=inside, cwd=project).stdout
        plain_info = run_agm(["pkg", "info", "tools"], env=outside, cwd=tmp_path).stdout
        absent = run_agm(["pkg", "info", "only"], env=outside, cwd=tmp_path, check=False)
        store_line = next(line for line in info.splitlines() if line.startswith("store:"))

        assert "base 1.0.0 active global" in listed
        assert "tools 1.0.0 active global (shadowed)" in listed
        assert "tools 2.0.0 active project" in listed
        assert "tools 1.0.0 active" in plain.splitlines()
        assert "global" not in plain
        assert info.startswith("tools 2.0.0\n")
        assert "store: project" in store_line
        assert "1.0.0" in store_line
        assert "requires base >= 1.0.0: active 1.0.0" in info
        assert "store: global" in global_info
        assert plain_info.startswith("tools 1.0.0\n")
        assert "store:" not in plain_info
        assert absent.returncode != 0


# ── help system ────────────────────────────────────────────────────────────


class TestHelp:
    """agm help: overview and per-command help."""

    def test_overview_lists_all_commands(self, tmp_path: Path, env: dict[str, str]) -> None:
        result = run_agm(["help"], env=env, cwd=str(tmp_path))
        assert result.returncode == 0
        assert all(name in result.stdout for name in ("Agnette", "AgM", "AgL"))
        assert "Commands:" in result.stdout
        assert "--install-completion" in result.stdout
        assert "--show-completion" in result.stdout
        for cmd in (
            "open",
            "init",
            "close",
            "workspace",
            "sync",
            "config",
            "worktree",
            "dep",
            "run",
            "tmux",
            "help",
        ):
            assert cmd in result.stdout, f"'{cmd}' missing from overview"

    @pytest.mark.parametrize(
        "cmd",
        (
            "open",
            "init",
            "close",
            "workspace",
            "sync",
            "config",
            "worktree",
            "dep",
            "run",
            "tmux",
            "help",
        ),
    )
    def test_help_for_each_canonical_command(
        self, cmd: str, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Every canonical command has a detailed help entry."""
        result = run_agm(["help", cmd], env=env, cwd=str(tmp_path))
        assert result.returncode == 0, f"help {cmd} failed"
        assert f"agm {cmd}" in result.stdout, f"help {cmd} missing header"

    def test_help_overview_mentions_completion_options(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        result = run_agm(["help"], env=env, cwd=str(tmp_path))
        assert result.returncode == 0
        assert "--install-completion" in result.stdout
        assert "--show-completion" in result.stdout

    def test_run_help_describes_options_and_settings_merge(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        result = run_agm(["help", "run"], env=env, cwd=str(tmp_path))
        assert result.returncode == 0
        # Option names (stable CLI interface)
        assert "--memory" in result.stdout
        assert "--swap" in result.stdout
        assert "--no-swap-limit" in result.stdout
        assert "--no-patch" in result.stdout
        assert "--file" in result.stdout
        assert "-f" in result.stdout
        # Stable identifiers proving settings-merge, sandbox, and alias docs are present
        assert "config.toml" in result.stdout
        assert "sandbox" in result.stdout
        assert "filesystem.allowWrite" in result.stdout
        assert "MemoryMax" in result.stdout
        assert "alias" in result.stdout

    def test_init_help_shows_branch_only_for_repo_url_forms(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        result = run_agm(["help", "init"], env=env, cwd=str(tmp_path))

        assert "--embedded" in result.stdout
        assert "--split" in result.stdout
        assert "PROJECT_NAME" in result.stdout
        # The non-URL usage form (before the REPO_URL forms) must not show -b/--branch.
        non_url_form = result.stdout.partition("REPO_URL")[0].rpartition("\nagm init")[0]
        assert "[PROJECT_NAME]" in non_url_form
        assert "-b" not in non_url_form

    def test_help_aliases_resolve(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Aliases show help for the canonical command."""
        alias_map = {"wt": "worktree", "wsp": "workspace"}
        for alias, canonical in alias_map.items():
            result = run_agm(["help", alias], env=env, cwd=str(tmp_path))
            assert result.returncode == 0
            assert f"agm {canonical}" in result.stdout

    @pytest.mark.parametrize(
        ("argv", "help_argv", "expected_text"),
        [
            (["help", "wt", "new"], ["wt", "new", "-h"], "agm wt new"),
            (["help", "worktree", "remove"], ["worktree", "remove", "-h"], "agm worktree remove"),
            (["help", "workspace", "setup"], ["workspace", "setup", "-h"], "agm workspace setup"),
            (["help", "wsp", "list"], ["wsp", "list", "-h"], "agm wsp list"),
            (
                ["help", "workspace", "shell-regen"],
                ["workspace", "shell-regen", "-h"],
                "agm workspace shell-regen",
            ),
            (["help", "sync", "fetch"], ["sync", "fetch", "-h"], "agm sync fetch"),
            (["help", "sync", "pull"], ["sync", "pull", "-h"], "agm sync pull"),
            (["help", "config", "cp"], ["config", "cp", "-h"], "agm config cp"),
            (["help", "config", "env"], ["config", "env", "-h"], "agm config env"),
            (["help", "dep", "switch"], ["dep", "switch", "-h"], "agm dep switch"),
            (["help", "tmux", "layout"], ["tmux", "layout", "-h"], "agm tmux layout"),
        ],
    )
    def test_help_for_subcommands(
        self,
        argv: list[str],
        help_argv: list[str],
        expected_text: str,
        tmp_path: Path,
        env: dict[str, str],
    ) -> None:
        result = run_agm(argv, env=env, cwd=str(tmp_path))
        expected = run_agm(help_argv, env=env, cwd=str(tmp_path))

        assert result.returncode == 0
        assert expected_text in result.stdout
        assert result.stdout == expected.stdout
        assert result.stderr == expected.stderr

    @pytest.mark.parametrize(
        ("argv", "help_argv"),
        [
            (["-h"], ["help"]),
            (["help", "-h"], ["help", "help"]),
            (["open", "-h"], ["help", "open"]),
            (["close", "-h"], ["help", "close"]),
            (["init", "-h"], ["help", "init"]),
            (["workspace", "-h"], ["help", "workspace"]),
            (["workspace", "setup", "-h"], ["help", "workspace", "setup"]),
            (["wsp", "list", "-h"], ["help", "wsp", "list"]),
            (["sync", "-h"], ["help", "sync"]),
            (["sync", "fetch", "-h"], ["help", "sync", "fetch"]),
            (["sync", "pull", "-h"], ["help", "sync", "pull"]),
            (["config", "-h"], ["help", "config"]),
            (["config", "cp", "-h"], ["help", "config", "cp"]),
            (["config", "env", "-h"], ["help", "config", "env"]),
            (["wt", "-h"], ["help", "wt"]),
            (["wt", "new", "-h"], ["help", "wt", "new"]),
            (["worktree", "-h"], ["help", "worktree"]),
            (["worktree", "remove", "-h"], ["help", "worktree", "remove"]),
            (["dep", "-h"], ["help", "dep"]),
            (["dep", "switch", "-h"], ["help", "dep", "switch"]),
            (["run", "-h"], ["help", "run"]),
            (["tmux", "-h"], ["help", "tmux"]),
            (["tmux", "layout", "-h"], ["help", "tmux", "layout"]),
        ],
    )
    def test_help_flag_matches_help_command(
        self, argv: list[str], help_argv: list[str], tmp_path: Path, env: dict[str, str]
    ) -> None:
        result = run_agm(argv, env=env, cwd=str(tmp_path))
        expected = run_agm(help_argv, env=env, cwd=str(tmp_path))
        assert result.returncode == 0
        assert result.stdout == expected.stdout
        assert result.stderr == expected.stderr

    def test_help_unknown_command(self, tmp_path: Path, env: dict[str, str]) -> None:
        result = run_agm(
            ["help", "bogus"],
            env=env,
            cwd=str(tmp_path),
            check=False,
        )
        assert result.returncode == 1
        assert "bogus" in result.stderr

    @pytest.mark.parametrize(
        ("argv", "help_argv"),
        [
            (["config"], ["help", "config"]),
            (["run"], ["help", "run"]),
            (["run", "--"], ["help", "run"]),
            (["workspace"], ["help", "workspace"]),
            (["wsp"], ["help", "wsp"]),
            (["sync"], ["help", "sync"]),
            (["wt"], ["help", "wt"]),
            (["worktree"], ["help", "worktree"]),
            (["tmux"], ["help", "tmux"]),
        ],
    )
    def test_missing_subcommand_matches_help(
        self, argv: list[str], help_argv: list[str], tmp_path: Path, env: dict[str, str]
    ) -> None:
        result = run_agm(argv, env=env, cwd=str(tmp_path), check=False)
        expected = run_agm(help_argv, env=env, cwd=str(tmp_path))
        assert result.returncode == 0
        assert result.stderr == ""
        assert result.stdout == expected.stdout

    @pytest.mark.parametrize(
        ("argv", "help_argv", "error_text"),
        [
            (
                ["config", "cp"],
                ["config", "cp", "-h"],
                "required",
            ),
            (
                ["open", "-n", "abc", "repo"],
                ["open", "-h"],
                "pane count",
            ),
            (["tmux", "open", "-n", "abc"], ["tmux", "open", "-h"], "pane count"),
        ],
    )
    def test_incorrect_usage_shows_the_usage(
        self,
        argv: list[str],
        help_argv: list[str],
        error_text: str,
        tmp_path: Path,
        env: dict[str, str],
    ) -> None:
        result = run_agm(argv, env=env, cwd=str(tmp_path), check=False)
        expected = run_agm(help_argv, env=env, cwd=str(tmp_path))

        assert result.returncode != 0
        assert error_text in result.stderr.lower()
        assert expected.stdout.partition("\n\n")[0] in result.stderr


# ── edge cases ─────────────────────────────────────────────────────────────


class TestEdgeCases:
    """Edge cases across various commands."""

    def test_branch_name_with_slashes(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Branch names with nested slashes (feat/auth/login) work."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        run_agm(
            ["wt", "new", "feat/auth/login"],
            env=env,
            cwd=str(project / "repo"),
        )

        wt = project / "worktrees" / "feat/auth/login"
        assert wt.is_dir()
        assert (wt / "README.md").exists()
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt),
            env=env,
        ).stdout.strip()
        assert head == "feat/auth/login"

    def test_branch_name_with_dots(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Branch names with dots (release/v2.1.0) work."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        run_agm(
            ["wt", "new", "release/v2.1.0"],
            env=env,
            cwd=str(project / "repo"),
        )

        wt = project / "worktrees" / "release/v2.1.0"
        assert wt.is_dir()
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt),
            env=env,
        ).stdout.strip()
        assert head == "release/v2.1.0"

    def test_pane_count_zero(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Pane count of 0 should be rejected."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(
            ["open", "-n", "0", "repo"],
            env=env,
            cwd=str(project),
            check=False,
        )
        assert result.returncode != 0
        assert "pane count" in result.stderr
        # Regression: the rejection was reported twice.
        assert result.stderr.count("error:") == 1
        assert result.stderr.count("usage:") == 1

    def test_negative_pane_count(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Negative pane count should be rejected."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        result = run_agm(
            ["open", "-n", "-1", "repo"],
            env=env,
            cwd=str(project),
            check=False,
        )
        assert result.returncode != 0

    @pytest.mark.parametrize("explicit", [False, True], ids=["discovered", "explicit"])
    def test_malformed_json_settings(
        self, tmp_path: Path, env: dict[str, str], explicit: bool
    ) -> None:
        """Invalid settings fail cleanly before either sandbox or command execution."""
        srt_ran = tmp_path / "srt-ran"
        command_ran = tmp_path / "command-ran"
        for command, marker in (("srt", srt_ran), ("probe-command", command_ran)):
            _install_fake_command(
                tmp_path / "bin",
                env,
                command_name=command,
                script=f"touch {shlex.quote(str(marker))}\n",
            )

        work = tmp_path / "work"
        work.mkdir()
        sandbox_dir = work / ".sandbox"
        sandbox_dir.mkdir()
        settings = sandbox_dir / "probe-command.json"
        settings.write_text("{invalid json")
        flags = ["-f", str(settings)] if explicit else []

        result = run_agm(
            ["run", "--no-pty", *flags, "probe-command"],
            env=env,
            cwd=work,
            check=False,
        )

        assert result.returncode != 0
        assert result.stderr.strip()
        assert "Traceback" not in result.stdout + result.stderr
        assert not srt_ran.exists()
        assert not command_ran.exists()

    def test_worktree_already_exists(self, tmp_path: Path, env: dict[str, str]) -> None:
        """An existing branch workspace is reused by ``wt new``."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        run_agm(["wt", "new", "dupe-branch"], env=env, cwd=str(project / "repo"))
        assert (project / "worktrees" / "dupe-branch").is_dir()

        result = run_agm(
            ["wt", "new", "dupe-branch"],
            env=env,
            cwd=str(project / "repo"),
            check=False,
        )
        assert result.returncode == 0

    def test_config_copy_destination_does_not_exist(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Copying config to a non-existent destination is an error that creates nothing."""
        project = _make_workspace_project(tmp_path, env)
        src = project / "repo"
        (project / "config" / ".env").write_text("KEY=val")

        result = run_agm(
            ["config", "cp", str(tmp_path / "nonexistent")],
            env=env,
            cwd=str(src),
            check=False,
        )
        # Regression: nothing was copied, yet the command exited 0.
        assert result.returncode == 1
        assert result.stderr.startswith("error: ")
        assert "nonexistent" in result.stderr
        assert not (tmp_path / "nonexistent").exists()

    def test_init_derives_name_from_bare_url(self, tmp_path: Path, env: dict[str, str]) -> None:
        """--clone name derivation strips .git suffix from URLs."""
        bare = make_bare_repo(tmp_path / "my-cool-project.git", env)

        run_agm(["init", "--clone", str(bare)], env=env, cwd=str(tmp_path))

        assert (tmp_path / "my-cool-project" / "repo").is_dir()

    def test_large_pane_count(self, tmp_path: Path, env: dict[str, str]) -> None:
        """A larger pane count (16) should work without error."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["open", "-n", "16", "repo"], env=env, cwd=str(project))

        log = tmux_log.read_text()
        assert log.count("split-window") == 15


# ── multi-step workflows ───────────────────────────────────────────────────


class TestWorkflows:
    """Multi-step user workflows that combine several agm commands."""

    def test_full_branch_lifecycle(self, tmp_path: Path, env: dict[str, str]) -> None:
        """init → wt new → verify → wt rm → verify cleanup."""
        bare = make_bare_repo(tmp_path / "origin.git", env)

        # Step 1: init
        run_agm(["init", "proj", str(bare)], env=env, cwd=str(tmp_path))
        project = tmp_path / "proj"
        assert (project / "repo").is_dir()

        # Step 2: create a branch workspace
        run_agm(
            ["wt", "new", "feat/lifecycle"],
            env=env,
            cwd=str(project / "repo"),
        )
        wt = project / "worktrees" / "feat/lifecycle"
        assert wt.is_dir()
        assert (wt / "README.md").exists()

        # Step 3: remove the worktree
        run_agm(
            ["wt", "rm", "feat/lifecycle"],
            env=env,
            cwd=str(project / "repo"),
        )
        assert not wt.exists()
        branches = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "feat/lifecycle" not in branches

    def test_dep_workflow(self, tmp_path: Path, env: dict[str, str]) -> None:
        """init → dep new → dep switch → fetch verifies dependency management."""
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "mylib.git", env)

        # Push a feature branch to the dep.
        dep_clone = tmp_path / "dep-clone"
        _git("clone", str(bare_dep), str(dep_clone), cwd=str(tmp_path), env=env)
        _push_branch(dep_clone, bare_dep, "feat/dep-feature", "dep.txt", env)

        # Step 1: init
        run_agm(["init", "proj", str(bare_main)], env=env, cwd=str(tmp_path))
        project = tmp_path / "proj"

        # Step 2: add dependency
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project))
        assert (project / "deps" / "mylib" / "main" / "README.md").exists()

        # Step 3: switch dep to feature branch
        run_agm(
            ["dep", "switch", "mylib", "feat/dep-feature"],
            env=env,
            cwd=str(project),
        )
        assert (project / "deps" / "mylib" / "feat/dep-feature" / "dep.txt").exists()

        # Step 4: fetch should pick up both main repo and deps
        result = run_agm(["sync", "fetch"], env=env, cwd=str(project))
        assert "Fetching repo" in result.stdout
        assert "Fetching deps/" in result.stdout

    def test_config_copied_to_new_worktree(self, tmp_path: Path, env: dict[str, str]) -> None:
        """init → add config → wt new: config files are propagated."""
        bare = make_bare_repo(tmp_path / "origin.git", env)

        run_agm(["init", "proj", str(bare)], env=env, cwd=str(tmp_path))
        project = tmp_path / "proj"

        # Add project config files.
        (project / "config" / ".env").write_text("DB_HOST=localhost")
        (project / "config" / ".mcp.json").write_text('{"key": "value"}')

        # Create a new branch — config should be copied automatically.
        run_agm(
            ["wt", "new", "feat/with-config"],
            env=env,
            cwd=str(project / "repo"),
        )

        wt = project / "worktrees" / "feat/with-config"
        assert (wt / ".env").read_text() == "DB_HOST=localhost"
        assert (wt / ".mcp.json").read_text() == '{"key": "value"}'

    def test_init_then_open_then_new_sessions(self, tmp_path: Path, env: dict[str, str]) -> None:
        """init → open repo → open feature branch → verify both."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        # Step 1: init
        run_agm(["init", "proj", str(bare)], env=env, cwd=str(tmp_path))
        project = tmp_path / "proj"

        # Step 2: open main session
        run_agm(["open", "repo"], env=env, cwd=str(project))
        log = tmux_log.read_text()
        assert "-s proj" in log

        # Step 3: create a feature branch session
        run_agm(["open", "feat/work"], env=env, cwd=str(project))
        log = tmux_log.read_text()
        assert "-s proj/feat/work" in log
        assert (project / "worktrees" / "feat/work" / "README.md").exists()

    def test_multiple_worktrees_isolated(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Two worktrees from the same repo are independent."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        run_agm(["wt", "new", "branch-a"], env=env, cwd=str(project / "repo"))
        run_agm(["wt", "new", "branch-b"], env=env, cwd=str(project / "repo"))

        wt_a = project / "worktrees" / "branch-a"
        wt_b = project / "worktrees" / "branch-b"

        # Write a file in branch-a — it must not appear in branch-b.
        (wt_a / "only-in-a.txt").write_text("a")
        _git("add", ".", cwd=str(wt_a), env=env)
        _git("commit", "-m", "add to a", cwd=str(wt_a), env=env)

        assert (wt_a / "only-in-a.txt").exists()
        assert not (wt_b / "only-in-a.txt").exists()

        # Verify each is on its own branch.
        head_a = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt_a),
            env=env,
        ).stdout.strip()
        head_b = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt_b),
            env=env,
        ).stdout.strip()
        assert head_a == "branch-a"
        assert head_b == "branch-b"

    def test_fetch_then_checkout(self, tmp_path: Path, env: dict[str, str]) -> None:
        """fetch discovers remote branches, then wt new checks one out."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        # Push a branch from a separate clone.
        other = make_working_repo(tmp_path / "other", bare, env)
        _push_branch(other, bare, "feat/synced", "synced.txt", env)

        # Fetch to discover the remote branch.
        run_agm(["sync", "fetch"], env=env, cwd=str(project / "repo"))
        branches = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "feat/synced" in branches

        # Check out the synced branch into a worktree.
        run_agm(
            ["wt", "new", "feat/synced"],
            env=env,
            cwd=str(project / "repo"),
        )
        wt = project / "worktrees" / "feat/synced"
        assert (wt / "synced.txt").exists()
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(wt),
            env=env,
        ).stdout.strip()
        assert head == "feat/synced"

    def test_parallel_worktrees_remove_one(self, tmp_path: Path, env: dict[str, str]) -> None:
        """Create two worktrees, remove one, verify the other is unaffected."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        project = _make_project(tmp_path, bare, env)

        run_agm(["wt", "new", "branch-keep"], env=env, cwd=str(project / "repo"))
        run_agm(["wt", "new", "branch-rm"], env=env, cwd=str(project / "repo"))

        # Both exist.
        assert (project / "worktrees" / "branch-keep").is_dir()
        assert (project / "worktrees" / "branch-rm").is_dir()

        # Remove one.
        run_agm(["wt", "rm", "branch-rm"], env=env, cwd=str(project / "repo"))

        # Removed worktree is gone.
        assert not (project / "worktrees" / "branch-rm").exists()
        branches = _git("branch", cwd=str(project / "repo"), env=env).stdout
        assert "branch-rm" not in branches

        # Surviving worktree is still healthy.
        assert (project / "worktrees" / "branch-keep" / "README.md").exists()
        head = _git(
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            cwd=str(project / "worktrees" / "branch-keep"),
            env=env,
        ).stdout.strip()
        assert head == "branch-keep"


class TestAgentWorkflows:
    """Project workflows that combine workspace, sandbox, tmux, and AgL commands."""

    def test_sandboxed_run_from_a_worktree_sees_the_project_layout(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """init → wt new → run inside the worktree resolves the project's sandbox policy."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        TestSandbox._make_fake_srt(tmp_path / "bin", env)

        run_agm(["init", "proj", str(bare)], env=env, cwd=str(tmp_path))
        project = tmp_path / "proj"
        sandbox_dir = project / "config" / "sandbox"
        sandbox_dir.mkdir(parents=True)
        (sandbox_dir / "echo.json").write_text(
            json.dumps(
                _settings(
                    network=_network_settings("proj.example"),
                    filesystem=_filesystem_settings("."),
                )
            ),
            encoding="utf-8",
        )

        run_agm(["wt", "new", "feat/sandboxed"], env=env, cwd=str(project / "repo"))
        worktree = project / "worktrees" / "feat/sandboxed"

        # No PROJ_DIR: the project must be discovered from the worktree itself.
        result = run_agm(["run", "echo", "hi"], env=env, cwd=str(worktree))

        assert result.returncode == 0
        parsed = _srt_settings(result)
        assert parsed["network"]["allowedDomains"] == ["proj.example"]
        allow_write = parsed["filesystem"]["allowWrite"]
        # The worktree's git plumbing lives in the main repo's git directory.
        assert str(project / "repo" / ".git") in allow_write
        assert str(project / "notes") in allow_write
        assert str(project / "deps") in allow_write
        assert _srt_command(result) == "echo hi"

    def test_tmux_close_leaves_the_workspace_for_agm_close(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """init → open → tmux close ends only the session → close ends the workspace."""
        bare = make_bare_repo(tmp_path / "origin.git", env)
        tmux_log = tmp_path / "tmux.log"
        _install_fake_tmux(tmp_path / "bin", tmux_log, env)

        run_agm(["init", "proj", str(bare)], env=env, cwd=str(tmp_path))
        project = tmp_path / "proj"
        run_agm(["open", "-d", "feat/session"], env=env, cwd=str(project))
        worktree = project / "worktrees" / "feat/session"
        wrapper = _workspace_shell_path(env, "proj/feat/session")
        assert worktree.is_dir()
        assert wrapper.exists()

        run_agm(["tmux", "close", "proj/feat/session"], env=env, cwd=str(project))

        # Ending the session leaves the workspace the project commands created.
        assert "kill-session -t =proj/feat/session" in tmux_log.read_text()
        assert worktree.is_dir()
        assert wrapper.exists()
        listing = run_agm(["workspace", "list"], env=env, cwd=str(project / "repo"))
        assert "  feat/session" in listing.stdout.splitlines()

        run_agm(["close", "feat/session"], env=env, cwd=str(project))

        assert not worktree.exists()
        assert not wrapper.exists()
        listing = run_agm(["workspace", "list"], env=env, cwd=str(project / "repo"))
        assert listing.stdout.splitlines() == ["* main"]

    def test_checked_agl_program_runs_with_the_project_module_root(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """A project ``[modules]`` root feeds check and exec the same module."""
        project = _make_workspace_project(tmp_path, env)
        lib = project / "lib"
        lib.mkdir()
        (lib / "calc.agl").write_text("def double(n: int) -> int = n * 2\n", encoding="utf-8")
        (project / "config" / "config.toml").write_text(
            f"[modules]\nlib_root = {str(lib)!r}\n", encoding="utf-8"
        )
        program = project / "repo" / "main.agl"
        write_file_program(program, "import calc::*\nprint double(21)\n", encoding="utf-8")

        checked = run_agm(["check", str(program)], env=env, cwd=str(project / "repo"))

        assert checked.returncode == 0
        assert checked.stderr == ""

        executed = run_agm(["exec", str(program)], env=env, cwd=str(project / "repo"))

        # The program the checker accepted is the program that runs.
        assert executed.returncode == 0
        assert executed.stdout.strip() == "42"


# ---------------------------------------------------------------------------
# Command-surface coverage: every ``agm`` command exercised via the installed
# binary.  These tests cover commands not otherwise reached by the workflow
# tests above: ``list``, ``dep list``, ``exec``, and ``repl``. They drive real
# behavior with fake agent binaries on PATH and assert on filesystem output, invocations, and
# exit codes — not implementation details.
# ---------------------------------------------------------------------------


class TestListCommand:
    """agm workspace list: print workspaces with the main repo first."""

    def test_lists_main_only_when_no_branch_worktrees(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)

        result = run_agm(["workspace", "list"], env=env, cwd=str(project / "repo"))

        assert result.returncode == 0
        lines = result.stdout.splitlines()
        # The main repo is listed first, marked as current.
        assert lines[0] == "* main"
        # No branch workspaces exist yet.
        assert len(lines) == 1

    def test_lists_branch_worktrees_after_main_sorted(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        run_agm(["wt", "new", "feat/beta"], env=env, cwd=str(project / "repo"))
        run_agm(["wt", "new", "feat/alpha"], env=env, cwd=str(project / "repo"))

        result = run_agm(["workspace", "list"], env=env, cwd=str(project / "repo"))

        assert result.returncode == 0
        lines = result.stdout.splitlines()
        assert lines[0] == "* main"
        # Branch worktrees are sorted alphabetically after the main repo.
        assert lines[1:] == ["  feat/alpha", "  feat/beta"]

    def test_omits_git_worktrees_nested_inside_a_branch_workspace(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        run_agm(["wt", "new", "feat"], env=env, cwd=str(project / "repo"))
        nested = project / "worktrees" / "feat" / ".agent-files" / "task"
        _git("worktree", "add", "-b", "task", str(nested), cwd=str(project / "repo"), env=env)

        result = run_agm(["workspace", "list"], env=env, cwd=str(project / "repo"))

        assert result.stdout.splitlines() == ["* main", "  feat"]

    def test_verbose_includes_worktree_paths(self, tmp_path: Path, env: dict[str, str]) -> None:
        project = _make_workspace_project(tmp_path, env)
        run_agm(["wt", "new", "feat/x"], env=env, cwd=str(project / "repo"))

        result = run_agm(["workspace", "list", "-v"], env=env, cwd=str(project / "repo"))

        assert result.returncode == 0
        wt_path = project / "worktrees" / "feat/x"
        assert f"feat/x  {wt_path}" in result.stdout

    def test_marks_branch_worktree_as_current_when_run_from_it(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project = _make_workspace_project(tmp_path, env)
        run_agm(["wt", "new", "feat/here"], env=env, cwd=str(project / "repo"))

        result = run_agm(
            ["workspace", "list"],
            env=env,
            cwd=str(project / "worktrees" / "feat/here"),
        )

        assert result.returncode == 0
        lines = result.stdout.splitlines()
        # The branch workspace is now the current workspace (marked with '*').
        assert "* feat/here" in lines
        assert "  main" in lines


class TestDepListCommand:
    """agm dep list: print configured dependency checkouts."""

    @pytest.mark.parametrize("command", [["dep", "list"], ["run", "--no-sandbox", "true"]])
    def test_an_unparsable_project_config_is_one_error_line(
        self, command: list[str], tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Regression: a TOML syntax error in config.toml ended in a Python traceback."""
        project = _make_workspace_project(tmp_path, env)
        (project / "config" / "config.toml").write_text("deps = [", encoding="utf-8")

        result = run_agm(command, env=env, cwd=str(project), check=False)

        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr.startswith("error: ")
        assert "config/config.toml" in result.stderr
        assert result.stderr.count("\n") == 1

    def test_lists_configured_dependency_for_main_checkout(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "lib.git", env)
        project = _make_project(tmp_path, bare_main, env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))

        result = run_agm(["dep", "list"], env=env, cwd=str(project / "repo"))

        assert result.returncode == 0
        assert "lib/main" in result.stdout.splitlines()

    def test_verbose_includes_checkout_path(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "lib.git", env)
        project = _make_project(tmp_path, bare_main, env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))

        result = run_agm(["dep", "list", "-v"], env=env, cwd=str(project / "repo"))

        assert result.returncode == 0
        dep_path = project / "deps" / "lib" / "main"
        assert f"lib/main  {dep_path}" in result.stdout

    def test_all_lists_every_checkout_on_disk(self, tmp_path: Path, env: dict[str, str]) -> None:
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "lib.git", env)
        project = _make_project(tmp_path, bare_main, env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))
        # Add a branch checkout for the dependency.
        dep_clone = tmp_path / "dep-clone"
        _git("clone", str(bare_dep), str(dep_clone), cwd=str(tmp_path), env=env)
        _push_branch(dep_clone, bare_dep, "feat/api", "api.txt", env)
        run_agm(["dep", "switch", "--fetch", "lib", "feat/api"], env=env, cwd=str(project / "repo"))

        result = run_agm(["dep", "list", "--all"], env=env, cwd=str(project / "repo"))

        assert result.returncode == 0
        lines = result.stdout.splitlines()
        assert "lib/main" in lines
        assert "lib/feat/api" in lines

    def test_branch_workspace_agrees_with_its_environment_on_inherited_dependencies(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Regression: dep list showed only a branch workspace's own [deps] entries."""
        bare_main = make_bare_repo(tmp_path / "main.git", env)
        bare_dep = make_bare_repo(tmp_path / "lib.git", env)
        dep_clone = tmp_path / "dep-clone"
        _git("clone", str(bare_dep), str(dep_clone), cwd=str(tmp_path), env=env)
        _push_branch(dep_clone, bare_dep, "feat/api", "api.txt", env)
        project = _make_project(tmp_path, bare_main, env)
        workspace = project / "worktrees" / "feat"
        _git("worktree", "add", "-b", "feat", str(workspace), cwd=project / "repo", env=env)
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=str(project / "repo"))
        main_config = (project / "config" / "config.toml").read_text(encoding="utf-8")

        def listed() -> list[str]:
            return run_agm(["dep", "list"], env=env, cwd=str(workspace)).stdout.splitlines()

        def lib_dir() -> str:
            exports = run_agm(["config", "env"], env=env, cwd=str(workspace)).stdout
            return next(line for line in exports.splitlines() if "LIB_DIR=" in line)

        assert listed() == ["lib/main"]
        assert lib_dir().endswith(str(project / "deps" / "lib" / "main"))

        run_agm(["dep", "switch", "--fetch", "lib", "feat/api"], env=env, cwd=str(workspace))

        assert listed() == ["lib/feat/api"]
        assert lib_dir().endswith(str(project / "deps" / "lib" / "feat" / "api"))
        assert (project / "config" / "config.toml").read_text(encoding="utf-8") == main_config

        run_agm(["dep", "rm", "lib/feat/api"], env=env, cwd=str(workspace))

        assert listed() == ["lib/main"]
        assert lib_dir().endswith(str(project / "deps" / "lib" / "main"))

    def test_empty_project_prints_nothing(self, tmp_path: Path, env: dict[str, str]) -> None:
        project = _make_workspace_project(tmp_path, env)

        result = run_agm(["dep", "list"], env=env, cwd=str(project / "repo"))

        assert result.returncode == 0
        assert result.stdout == ""


def _write_pinned_package_project(parent: Path) -> tuple[Path, Path, Path]:
    """Create an isolated store with a project pin differing from its activation."""
    home = parent / "agm-home"
    for version, answer in (("1.0.0", 1), ("2.0.0", 2)):
        package = home / "packages" / "alpha" / version
        (package / "src").mkdir(parents=True)
        (package / "package.toml").write_text(
            f'[package]\nname = "alpha"\nversion = "{version}"\n', encoding="utf-8"
        )
        (package / "src" / "value.agl").write_text(f"def answer() -> int = {answer}\n")
        write_record(package)
    (home / "packages" / "index.toml").write_text(
        '[packages.alpha]\nversion = "1.0.0"\n', encoding="utf-8"
    )

    project = parent / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(
        '[packages]\nalpha = "2.0.0"\n', encoding="utf-8"
    )
    work = project / "work"
    work.mkdir()
    return home, project, work


def _write_development_package_pair(parent: Path) -> tuple[Path, Path]:
    """Create a package and a path-sourced dependency for AgL host tests."""
    bravo = parent / "bravo"
    (bravo / "src").mkdir(parents=True)
    (bravo / "package.toml").write_text('[package]\nname = "bravo"\nversion = "1.0.0"\n')
    (bravo / "src" / "shared.agl").write_text("def answer() -> int = 42\n")

    alpha = parent / "alpha"
    (alpha / "src").mkdir(parents=True)
    (alpha / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        "[dependencies]\n"
        'bravo = { version = "1", path = "../bravo" }\n'
    )
    module = alpha / "src" / "main.agl"
    module.write_text("import bravo/shared\ndef value() -> int = bravo/shared::answer()\n")
    return alpha, module


def _install_transparent_sandbox_shims(
    directory: Path, env: dict[str, str], *, log_dir: Path
) -> None:
    """Install the shared transparent sandbox shims and prepend *directory* to ``PATH``."""
    write_transparent_sandbox_shims(directory, log_dir=log_dir)
    env["PATH"] = f"{directory}:{env['PATH']}"


# ── forked processes (std/ps) under exec and repl ──────────────────────────

_PS_IMPORTS = ("import std/fs", "import std/ps", "import std/time")


def _ps_defs(root: Path) -> tuple[str, ...]:
    """AgL definitions of processes that hold until terminated, with files kept in *root*.

    A holder steps in short sleeps, so that no signal can land before a blocking call, and
    ends by itself well past any test deadline, so that a leaked one cannot outlive the run.
    It announces itself with ``<name>.ready``, and the parent records its pid in ``<name>.pid``.
    """
    return (
        f'def scratch(name: text) -> text = "{root}/" ++ name\n',
        """\
def await-file(path: text) -> unit =
  while not fs::exists(path) do
    time::sleep(0.01)
  done
""",
        f"""\
def hold(ready: text) -> unit =
  fs::write(ready, "")
  for _ in 1 to {OUTLIVES_DEADLOCK * 100} do
    time::sleep(0.01)
  done
""",
        """\
def launch(name: text) -> ps::Process[unit] =
  let p = ps::fork(fn() => hold(scratch(name ++ ".ready")))
  fs::write(scratch(name ++ ".pid"), "%{p.pid}\\n")
  p
""",
        """\
def spawn(name: text) -> unit =
  let _ = launch(name)
  ()
""",
        "def spawn-detached(name: text) -> unit = ps::detach(launch(name))\n",
        "def spawn-and-wait(name: text) -> unit = ps::wait(launch(name))\n",
    )


def _ps_program(root: Path, main: str, *definitions: str) -> str:
    """An exec program with the holders, *definitions* and a ``main`` whose body is *main*."""
    body = "".join(f"  {line}\n" for line in main.splitlines())
    return "\n".join(
        (*_PS_IMPORTS, *_ps_defs(root), *definitions, f"program def main() -> unit =\n{body}")
    )


def _wait_for_text(path: Path, text: str) -> None:
    """Wait until the file *path* contains *text*."""
    wait_until(lambda: path.exists() and text in path.read_text(), f"{text!r} is in {path}")


def _holder_pids(root: Path, names: list[str]) -> dict[str, int]:
    """Wait until holders *names* run and their pids are recorded, and return the pids."""
    pids: dict[str, int] = {}
    for name in names:
        wait_for_path(root / f"{name}.ready")
        pid_file = root / f"{name}.pid"
        # The pid is complete once its line is.
        _wait_for_text(pid_file, "\n")
        pids[name] = int(pid_file.read_text())
    return pids


def _kill_holders(root: Path, names: list[str]) -> None:
    """Kill the recorded holders *names*, which are expected to still run (never reaped ones)."""
    for name in names:
        try:
            os.kill(int((root / f"{name}.pid").read_text()), signal.SIGKILL)
        except (FileNotFoundError, ProcessLookupError, ValueError):
            pass


def _assert_pid_alive(pid: int) -> None:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        pytest.fail(f"Process {pid} is gone")


def _stop_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.kill()
    process.wait(timeout=DEADLOCK_TIMEOUT)


class TestExecCommand:
    """agm exec: run an AgL workflow program through the checkout CLI."""

    @pytest.mark.parametrize("agent", ["claude", "codex", "pi"])
    def test_chat_inherits_stdio_and_resumes_after_the_agent_exits(
        self, tmp_path: Path, env: dict[str, str], agent: str
    ) -> None:
        _install_fake_command(
            tmp_path / "bin",
            env,
            command_name=agent,
            script='printf "agent UI: %s\\n" "$*"\n'
            'read -r response\nprintf "input: %s\\n" "$response"\n',
        )
        program = tmp_path / "chat.agl"
        program.write_text(
            "program def main() -> unit =\n"
            '  chat("Help me debug this", sandbox = Disabled)\n'
            '  print "resumed"\n'
        )
        completed = subprocess.run(
            _agm_argv(["exec", "--no-trace", "--agent", agent, str(program)]),
            env=_agm_env(env),
            cwd=tmp_path,
            input="user reply\n",
            text=True,
            capture_output=True,
            timeout=DEADLOCK_TIMEOUT,
        )

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout == "agent UI: -- Help me debug this\ninput: user reply\nresumed\n"

    @pytest.mark.parametrize(("flags", "kept"), (([], 0), (["--debug"], 1)))
    def test_exec_removes_temp_paths_when_terminated_unless_debugging(
        self, tmp_path: Path, env: dict[str, str], flags: list[str], kept: int
    ) -> None:
        os_temp = tmp_path / "os-temp"
        os_temp.mkdir()
        env["TMPDIR"] = str(os_temp)
        ready = tmp_path / "ready"
        program = tmp_path / "main.agl"
        program.write_text(
            "import std/fs\n"
            "program def main() -> unit =\n"
            "  let dir = fs::temp-dir()\n"
            f'  fs::write("{ready}", dir)\n'
            f'  let _: text = exec("sleep {OUTLIVES_DEADLOCK}")\n'
        )

        process = subprocess.Popen(
            _agm_argv(["exec", "--no-trace", *flags, str(program)]),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_agm_env(env),
            cwd=tmp_path,
        )
        try:
            wait_for_path(ready)
            assert Path(ready.read_text()).is_dir()
            process.send_signal(signal.SIGTERM)
            _stdout, stderr = process.communicate(timeout=DEADLOCK_TIMEOUT)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=DEADLOCK_TIMEOUT)

        assert process.returncode == 128 + signal.SIGTERM
        assert "Traceback" not in stderr
        # A cold process may also leave the parser's own cache file there.
        assert len(list(os_temp.glob("agm-*"))) == kept

    @pytest.mark.parametrize(
        ("flags", "returncode", "stdout"),
        ((["--parse-error-retries", "2"], 0, "2"), (["--parse-error-retries", "-1"], 1, "")),
    )
    def test_exec_seeds_parse_error_retries_from_the_cli(
        self,
        tmp_path: Path,
        env: dict[str, str],
        flags: list[str],
        returncode: int,
        stdout: str,
    ) -> None:
        program = tmp_path / "main.agl"
        program.write_text(
            "import std/config\nprogram def main() -> unit = print(config::parse-error-retries)\n"
        )

        result = run_agm(
            ["exec", "--no-trace", *flags, str(program)], env=env, cwd=tmp_path, check=False
        )

        assert result.returncode == returncode
        assert result.stdout.strip() == stdout

    def test_exec_uses_checkout_with_ambient_python_package_and_stdlib(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        ambient = tmp_path / "ambient"
        package = ambient / "agnette"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text('raise RuntimeError("ambient Agnette imported")\n')
        env["PYTHONPATH"] = str(ambient)
        write_installed_package(Path(env["HOME"]), "std")
        program = tmp_path / "main.agl"
        program.write_text("import std/math\nprogram def main() -> unit =\n  print((2).pow(3))\n")

        result = run_agm(["exec", str(program)], env=env, cwd=tmp_path, cold=True)

        assert result.returncode == 0
        assert result.stdout.strip() == "8"
        assert "Traceback" not in result.stderr

    def test_executes_program_file_and_prints_output(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        program = work / "hello.agl"
        write_file_program(program, 'print "hello from agl"\n', encoding="utf-8")

        result = run_agm(["exec", str(program)], env=env, cwd=str(work))

        assert result.returncode == 0
        assert result.stdout.strip() == "hello from agl"

    def test_exec_treats_an_existing_path_with_a_reference_separator_as_a_file(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        program = tmp_path / "literal::path.agl"
        write_file_program(program, 'print "literal path"\n', encoding="utf-8")

        result = run_agm(["exec", str(program)], env=env, cwd=tmp_path)

        assert result.returncode == 0
        assert result.stdout == "literal path\n"

    def test_exec_uses_project_pin_from_an_isolated_package_store(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        home, project, work = _write_pinned_package_project(tmp_path)
        env["AGM_HOME"] = str(home)
        env["PROJ_DIR"] = str(project)
        program = work / "entry.agl"
        program.write_text(
            "import alpha/value\nprogram def main() -> unit =\n  print alpha/value::answer()\n"
        )

        result = run_agm(["exec", str(program)], env=env, cwd=work)

        assert result.returncode == 0
        assert result.stdout.strip() == "2"

    def test_exec_mounts_a_development_package_path_dependency(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        alpha, module = _write_development_package_pair(tmp_path)
        module.write_text(
            "import std/config\nimport bravo/shared\n"
            "program def main() -> unit =\n  print bravo/shared::answer()\n"
        )

        result = run_agm(["exec", str(module)], env=env, cwd=alpha)

        assert result.stdout == "42\n"

    def test_exec_and_check_multi_module_orphan_methods(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        (work / "geometry.agl").write_text("record Point\n  x: int\n  y: int\n", encoding="utf-8")
        (work / "metrics.agl").write_text(
            "import geometry::*\n"
            "def Point::shift(self, amount: int) -> Point = "
            "Point(x = self.x + amount, y = self.y)\n"
            "def Point::norm(self) -> int = self.x * self.x + self.y * self.y\n",
            encoding="utf-8",
        )
        program = work / "main.agl"
        program.write_text(
            "import geometry::*\n"
            "import metrics\n"
            "program def main() -> unit =\n"
            "  let p = Point(x = 2, y = 3)\n"
            "  let f = p.norm\n"
            "  let shift = p.shift(?)\n"
            "  let routed = metrics::Point::shift(?, 1)\n"
            "  print(f())\n"
            "  print(shift(1).norm())\n"
            "  print(routed(p).norm())\n",
            encoding="utf-8",
        )

        executed = run_agm(["exec", str(program)], env=env, cwd=work)
        checked = run_agm(["check", str(program)], env=env, cwd=work)

        assert executed.stdout.splitlines() == ["13", "18", "18"]
        assert checked.returncode == 0

        (work / "fastmath.agl").write_text(
            "import geometry::*\ndef Point::norm(self) -> int = self.x\n", encoding="utf-8"
        )
        ambiguous = work / "ambiguous.agl"
        ambiguous.write_text(
            "import geometry::*\nimport metrics\nimport fastmath\n"
            "program def main() -> unit = print(Point(x = 2, y = 3).norm())\n",
            encoding="utf-8",
        )

        rejected = run_agm(["check", str(ambiguous)], env=env, cwd=work, check=False)

        assert rejected.returncode != 0
        assert "norm" in rejected.stderr.lower()

    def test_exec_command_flag_runs_inline_program(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(["exec", "-c", 'print "inline ok"'], env=env, cwd=str(work))

        assert result.returncode == 0
        assert result.stdout.strip() == "inline ok"

    def test_exec_passes_named_argument_to_program(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        program = work / "greet.agl"
        program.write_text(
            'program def main(@arg-named name: text) -> unit =\n  print "hi "\n  print name\n',
            encoding="utf-8",
        )

        result = run_agm(["exec", str(program), "--name", "world"], env=env, cwd=str(work))

        assert result.returncode == 0
        assert result.stdout.splitlines() == ["hi ", "world"]

    @pytest.mark.parametrize(
        "tokens", [[], ["--count", "x"], ["--other", "1"]], ids=["missing", "invalid", "unknown"]
    )
    def test_exec_program_argument_errors_show_the_program_usage(
        self, tmp_path: Path, env: dict[str, str], tokens: list[str]
    ) -> None:
        program = tmp_path / "count.agl"
        program.write_text(
            "program def main(@arg-named count: int) -> unit = print count\n", encoding="utf-8"
        )

        result = run_agm(["exec", str(program), *tokens], env=env, cwd=tmp_path, check=False)

        assert result.returncode == 1
        assert result.stderr.startswith("error: ")
        assert "--count" in result.stderr.split("\n", 1)[1]

    def test_exec_missing_file_argument_errors(self, tmp_path: Path, env: dict[str, str]) -> None:
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(["exec"], env=env, cwd=str(work), check=False)

        assert result.returncode != 0
        assert "required" in result.stderr.lower()

    def test_exec_static_rejection_reports_diagnostic(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        program = work / "bad.agl"
        # ``let`` binding to an undefined name is a static scope error.
        write_file_program(program, "let x = undefined-name\nx\n", encoding="utf-8")

        result = run_agm(["exec", str(program)], env=env, cwd=str(work), check=False)

        assert result.returncode != 0
        assert "undefined" in result.stderr.lower()

    def test_exec_agent_call_dispatches_registered_runner(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        program = work / "ask.agl"
        write_file_program(
            program,
            'let reviewer = AgentCommand("claude -p \\%{SESSION_ID}")\n'
            'let r = reviewer.ask("ping", sandbox = AgentSandbox::Disabled)\n'
            "print r\n",
            encoding="utf-8",
        )
        # Install a fake runner named ``claude`` (the built-in default) that
        # echoes a fixed response, so the agent call resolves and returns.
        fake_claude = tmp_path / "bin" / "claude"
        fake_claude.parent.mkdir(parents=True)
        fake_claude.write_text("#!/bin/bash\nprintf 'pong'\n")
        fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IEXEC)
        env["PATH"] = f"{fake_claude.parent}:{env['PATH']}"

        result = run_agm(["exec", str(program)], env=env, cwd=str(work))

        assert result.returncode == 0
        assert result.stdout.strip() == "pong"

    def test_exec_default_sandboxed_agent_call_reaches_the_wrapped_agent_binary(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        # No ``sandbox =`` override on this ``ask``: it exercises the
        # ``sandbox`` engine setting, proving the whole wrapped
        # systemd-run/srt chain reaches the real agent binary -- not just
        # that sandboxed argv is constructed correctly, which the adapter
        # unit tests already cover.
        work = tmp_path / "work"
        work.mkdir()
        program = work / "ask.agl"
        write_file_program(
            program,
            'let r = AgentCommand("fake-sandboxed-agent").ask("hello")\nprint r\n',
            encoding="utf-8",
        )

        shim_log = tmp_path / "shim-log"
        _install_transparent_sandbox_shims(tmp_path / "shims", env, log_dir=shim_log)
        write_sandbox_home(Path(env["HOME"]))

        fake_agent = tmp_path / "bin" / "fake-sandboxed-agent"
        fake_agent.parent.mkdir(parents=True)
        env["FAKE_AGENT_LOG"] = str(tmp_path / "agent.log")
        fake_agent.write_text('#!/bin/bash\necho "$@" >> "$FAKE_AGENT_LOG"\nprintf \'pong\'\n')
        fake_agent.chmod(fake_agent.stat().st_mode | stat.S_IEXEC)
        env["PATH"] = f"{fake_agent.parent}:{env['PATH']}"

        trace_path = tmp_path / "trace.jsonl"
        result = run_agm(
            ["exec", "--trace-file", str(trace_path), str(program)], env=env, cwd=str(work)
        )

        assert result.returncode == 0
        assert result.stdout.strip() == "pong"
        # Both wrapper binaries actually ran, not just the final command.
        assert (shim_log / "systemd-run").exists()
        assert (shim_log / "srt").exists()
        assert Path(env["FAKE_AGENT_LOG"]).exists()

        records = [json.loads(line) for line in trace_path.read_text().splitlines()]
        responses = [record for record in records if record.get("kind") == "agent_response"]
        assert responses
        response = responses[-1]
        assert response["sandboxed"] is True
        assert response["argv"][0] == "systemd-run"
        assert response["argv"][-2] == "fake-sandboxed-agent"

    def test_exec_default_sandboxed_free_ask_reaches_the_wrapped_agent_binary(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        # A free ``ask(...)`` (no receiver, no explicit ``agent =``) routes
        # through the default session, opened lazily on first use: its
        # sandboxing is fixed at that open, from the same ``sandbox``
        # engine setting, and must reach the real agent binary exactly like an
        # explicit-agent call's ephemeral session does.
        work = tmp_path / "work"
        work.mkdir()
        program = work / "ask.agl"
        write_file_program(
            program,
            "import std/config\n"
            'std/config::agent := AgentCommand("fake-free-agent \\%{SESSION_ID}")\n'
            'let r = ask("hello")\n'
            "print r\n",
            encoding="utf-8",
        )

        shim_log = tmp_path / "shim-log"
        _install_transparent_sandbox_shims(tmp_path / "shims", env, log_dir=shim_log)
        write_sandbox_home(Path(env["HOME"]))

        fake_agent = tmp_path / "bin" / "fake-free-agent"
        fake_agent.parent.mkdir(parents=True)
        env["FAKE_AGENT_LOG"] = str(tmp_path / "agent.log")
        fake_agent.write_text('#!/bin/bash\necho "$@" >> "$FAKE_AGENT_LOG"\nprintf \'pong\'\n')
        fake_agent.chmod(fake_agent.stat().st_mode | stat.S_IEXEC)
        env["PATH"] = f"{fake_agent.parent}:{env['PATH']}"

        trace_path = tmp_path / "trace.jsonl"
        result = run_agm(
            ["exec", "--trace-file", str(trace_path), str(program)], env=env, cwd=str(work)
        )

        assert result.returncode == 0
        assert result.stdout.strip() == "pong"
        # Both wrapper binaries actually ran, not just the final command.
        assert (shim_log / "systemd-run").exists()
        assert (shim_log / "srt").exists()
        assert Path(env["FAKE_AGENT_LOG"]).exists()

        records = [json.loads(line) for line in trace_path.read_text().splitlines()]
        responses = [record for record in records if record.get("kind") == "agent_response"]
        assert responses
        response = responses[-1]
        assert response["sandboxed"] is True
        assert response["argv"][0] == "systemd-run"

    def test_exec_sandboxed_stdin_delivered_prompt_reaches_the_agent_binary_intact(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        # Codex is the only built-in spec that delivers its prompt on stdin
        # rather than a prompt file (``PromptDelivery.STDIN``): nothing else
        # composes that delivery mode with a sandbox-wrapped command. The
        # fake ``codex`` requires daemon isolation and can only reproduce the prompt by reading
        # it off stdin -- proof stdin reaches it intact through the full
        # ``systemd-run ... -- bash -c <bootstrap> -- srt --settings ... --
        # codex ... -`` wrapper chain.
        work = tmp_path / "work"
        work.mkdir()
        program = work / "ask.agl"
        write_file_program(
            program,
            'let r = AgentCodex("fake-model", "high").ask("stdin survives the sandbox wrap")\n'
            "print r\n",
            encoding="utf-8",
        )

        shim_log = tmp_path / "shim-log"
        _install_transparent_sandbox_shims(tmp_path / "shims", env, log_dir=shim_log)
        write_sandbox_home(Path(env["HOME"]))

        fake_codex = tmp_path / "bin" / "codex"
        fake_codex.parent.mkdir(parents=True)
        fake_codex.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if sys.argv[1] != '--no-daemon':\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 't'}))\n"
            "item = {'type': 'agent_message', 'text': sys.stdin.read()}\n"
            "print(json.dumps({'type': 'item.completed', 'item': item}))\n"
        )
        fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IEXEC)
        env["PATH"] = f"{fake_codex.parent}:{env['PATH']}"

        result = run_agm(["exec", str(program)], env=env, cwd=str(work))

        assert result.returncode == 0
        assert result.stdout.strip() == "stdin survives the sandbox wrap"
        # Both wrapper binaries actually ran, not just the final command.
        assert (shim_log / "systemd-run").exists()
        assert (shim_log / "srt").exists()

    def test_exec_runs_multi_agent_review_fix_workflow(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        program = work / "review_workflow.agl"
        program.write_text(
            "record Issue\n"
            "  description: text\n"
            "enum Review\n"
            "  | Pass\n"
            "  | Fail(issues: array[Issue])\n"
            "enum Fix\n"
            "  | Complete(output: text)\n"
            "\n"
            "program def main(@arg-named task: text) -> unit =\n"
            '  let impl = AgentCommand("impl-runner \\%{SESSION_ID}")\n'
            '  let reviewer = AgentCommand("review-runner \\%{SESSION_ID}")\n'
            "  var artifact: text = impl.ask(\n"
            '    "Implement %{task}", sandbox = AgentSandbox::Disabled\n'
            "  )\n"
            "  var review: Review = Pass\n"
            "  do[3]\n"
            '    review := reviewer.ask("Review %{artifact}", sandbox = AgentSandbox::Disabled)\n'
            "    case review of\n"
            "      | Pass() => ()\n"
            "      | Fail(issues) =>\n"
            "          let fix: Fix = impl.ask(\n"
            '            "Fix %{issues} in %{artifact}", sandbox = AgentSandbox::Disabled\n'
            "          )\n"
            "          case fix of\n"
            "            | Complete(output) =>\n"
            "                artifact := output\n"
            "  until review is Pass\n"
            "  print artifact\n",
            encoding="utf-8",
        )

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        impl_count = tmp_path / "impl-count"
        review_count = tmp_path / "review-count"
        impl_runner = bin_dir / "impl-runner"
        impl_runner.write_text(
            "#!/bin/bash\n"
            'count=$(cat "$IMPL_COUNT" 2>/dev/null || echo 0)\n'
            'count=$((count + 1)); echo "$count" > "$IMPL_COUNT"\n'
            "if [[ $count -eq 1 ]]; then printf 'v1'; "
            'else printf \'{"$case":"Complete","output":"v2"}\'; fi\n'
        )
        review_runner = bin_dir / "review-runner"
        review_runner.write_text(
            "#!/bin/bash\n"
            'count=$(cat "$REVIEW_COUNT" 2>/dev/null || echo 0)\n'
            'count=$((count + 1)); echo "$count" > "$REVIEW_COUNT"\n'
            "if [[ $count -eq 1 ]]; then "
            'printf \'{"$case":"Fail","issues":[{"description":"add tests"}]}\'; '
            'else printf \'{"$case":"Pass"}\'; fi\n'
        )
        for runner in (impl_runner, review_runner):
            runner.chmod(runner.stat().st_mode | stat.S_IEXEC)
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        env["IMPL_COUNT"] = str(impl_count)
        env["REVIEW_COUNT"] = str(review_count)

        result = run_agm(
            ["exec", str(program), "--task", "CSV parser", "--no-trace"],
            env=env,
            cwd=work,
        )

        assert result.returncode == 0
        assert result.stdout == "v2\n"
        assert impl_count.read_text().strip() == "2"
        assert review_count.read_text().strip() == "2"

    def test_exec_retries_invalid_agent_response_with_corrective_prompt(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        program = work / "retry.agl"
        write_file_program(
            program,
            "enum Review\n"
            "  | Pass\n"
            'let reviewer = AgentCommand("review-runner \\%{SESSION_ID}")\n'
            'let review: Review = reviewer.ask("Review now", '
            "parse-error-retries = 1, sandbox = AgentSandbox::Disabled)\n"
            "case review of\n"
            '  | Pass => print "accepted"\n',
            encoding="utf-8",
        )
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        count_file = tmp_path / "count"
        prompt_log = tmp_path / "prompts"
        runner = bin_dir / "review-runner"
        runner.write_text(
            "#!/bin/bash\n"
            'count=$(cat "$COUNT_FILE" 2>/dev/null || echo 0)\n'
            'count=$((count + 1)); echo "$count" > "$COUNT_FILE"\n'
            'for arg in "$@"; do [[ "$arg" == @* ]] && cat "${arg#@}" >> "$PROMPT_LOG"; done\n'
            "if [[ $count -eq 1 ]]; then printf 'not json'; "
            "else printf '\"Pass\"'; fi\n"
        )
        runner.chmod(runner.stat().st_mode | stat.S_IEXEC)
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        env["COUNT_FILE"] = str(count_file)
        env["PROMPT_LOG"] = str(prompt_log)

        result = run_agm(["exec", str(program), "--no-trace"], env=env, cwd=work)

        assert result.returncode == 0
        assert result.stdout == "accepted\n"
        assert count_file.read_text().strip() == "2"
        prompts = prompt_log.read_text()
        assert prompts.count("Review now") == 1
        assert "Validation errors:" in prompts
        assert "not json" not in prompts

    def test_exec_uncaught_language_exception_exits_two(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        program = work / "abort.agl"
        write_file_program(program, 'raise Abort(message = "stop now")\n', encoding="utf-8")

        result = run_agm(["exec", str(program)], env=env, cwd=work, check=False)

        assert result.returncode == 2
        assert "Abort" in result.stderr
        assert "stop now" in result.stderr

    def test_exec_interrupt_terminates_attached_children_and_spares_detached_ones(
        self, tmp_path: Path, env: dict[str, str], default_sigint: None
    ) -> None:
        root = tmp_path / "ps"
        root.mkdir()
        program = tmp_path / "main.agl"
        program.write_text(
            _ps_program(root, 'spawn("a")\nspawn-detached("d")\nspawn-and-wait("b")')
        )
        with (tmp_path / "out").open("w") as out:
            process = subprocess.Popen(
                _agm_argv(["exec", "--no-trace", str(program)]),
                stdout=out,
                stderr=subprocess.STDOUT,
                text=True,
                env=_agm_env(env),
                cwd=tmp_path,
            )
        try:
            pids = _holder_pids(root, ["a", "b", "d"])
            process.send_signal(signal.SIGINT)
            process.wait(timeout=DEADLOCK_TIMEOUT)
            assert process.returncode == 130
            _assert_pid_gone(pids["a"])
            _assert_pid_gone(pids["b"])
            _assert_pid_alive(pids["d"])
        finally:
            _stop_process(process)
            _kill_holders(root, ["d"])
        assert "Traceback" not in (tmp_path / "out").read_text()

    def test_exec_error_terminates_children(self, tmp_path: Path, env: dict[str, str]) -> None:
        root = tmp_path / "ps"
        root.mkdir()
        program = tmp_path / "main.agl"
        program.write_text(
            _ps_program(
                root, 'spawn("a")\nawait-file(scratch("a.ready"))\nraise Abort(message = "stop")'
            )
        )
        result = run_agm(["exec", "--no-trace", str(program)], env=env, check=False)
        assert result.returncode == 2
        _assert_pid_gone(_holder_pids(root, ["a"])["a"])

    def test_exec_waits_for_children_at_a_normal_end_and_warns_of_unconsumed_failures(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        root = tmp_path / "ps"
        root.mkdir()
        program = tmp_path / "main.agl"
        program.write_text(
            _ps_program(
                root,
                "let _ = ps::fork(finish)\nlet failed = ps::fork(fail)\n"
                'fs::write(scratch("failed.pid"), "%{failed.pid}\\n")\n'
                'fs::write(scratch("release"), "")\nprint "parent done"',
                "def finish() -> unit =\n"
                '  await-file(scratch("release"))\n'
                "  time::sleep(0.1)\n"
                '  fs::write(scratch("marker"), "done")\n',
                'def fail() -> unit = raise Abort(message = "child failure")\n',
            )
        )
        result = run_agm(["exec", "--no-trace", str(program)], env=env)
        assert result.stdout == "parent done\n"
        # The run ended only after the slow child did.
        assert (root / "marker").read_text() == "done"
        # The warning names the failed child's fork site, not its pid.
        lines = program.read_text().splitlines()
        fork_line = next(n for n, line in enumerate(lines, 1) if "ps::fork(fail)" in line)
        failed_pid = (root / "failed.pid").read_text().strip()
        assert f"main.agl:{fork_line}:" in result.stderr.partition("process forked at ")[2]
        assert f"process {failed_pid} " not in result.stderr
        assert "child failure" in result.stderr


class TestCheckCommand:
    """agm check: static AgL diagnostics without executing anything."""

    def test_a_program_saved_with_windows_line_endings(
        self, env: dict[str, str], tmp_path: Path
    ) -> None:
        """CRLF line endings neither reach a multi-line text nor shift a diagnostic."""
        program = tmp_path / "report.agl"
        source = (
            "program def main() -> unit =\r\n"
            "  let notes = $\r\n"
            "    first\r\n"
            "      second\r\n"
            '  if notes == "first\\n  second" =>\r\n'
            "    print notes\r\n"
        )
        program.write_bytes(source.encode())
        executed = run_agm(["exec", str(program)], env=env, cwd=tmp_path)
        assert executed.stdout == "first\n  second\n"

        program.write_bytes(source.replace("==", "== =").encode())
        checked = run_agm(["check", str(program)], env=env, cwd=tmp_path, check=False)
        assert checked.returncode == 1
        assert "report.agl:5:15" in checked.stderr

    def test_check_clean_file_exits_0_silently(self, tmp_path: Path, env: dict[str, str]) -> None:
        work = tmp_path / "work"
        work.mkdir()
        program = work / "hello.agl"
        write_file_program(program, 'print "hello from agl"\n', encoding="utf-8")

        result = run_agm(["check", str(program)], env=env, cwd=str(work))

        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    def test_check_library_module_without_program_def_succeeds(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Unlike `agm exec`, `agm check` accepts a file with no `program def`."""
        work = tmp_path / "work"
        work.mkdir()
        module = work / "lib.agl"
        module.write_text("def double(n: int) -> int = n * 2\n", encoding="utf-8")

        result = run_agm(["check", str(module)], env=env, cwd=str(work))

        assert result.returncode == 0
        assert result.stdout == ""

    def test_check_static_error_reports_diagnostic_and_exits_1(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        program = work / "bad.agl"
        write_file_program(program, "let x = undefined-name\nx\n", encoding="utf-8")

        result = run_agm(["check", str(program)], env=env, cwd=str(work), check=False)

        assert result.returncode == 1
        assert result.stderr
        assert "bad.agl" in result.stderr
        assert "error:" in result.stderr

    def test_check_multiple_files_all_reported_and_exit_1(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        clean = work / "clean.agl"
        clean.write_text("def value() -> int = 1\n", encoding="utf-8")
        bad = work / "bad.agl"
        bad.write_text("def bad() -> int = undeclared-name\n", encoding="utf-8")

        result = run_agm(["check", str(clean), str(bad)], env=env, cwd=str(work), check=False)

        assert result.returncode == 1
        assert "bad.agl" in result.stderr
        assert "clean.agl" not in result.stderr

    def test_check_no_stdlib_requires_explicit_core_import(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        module = work / "opt.agl"
        module.write_text("let x = Some(value = 1)\n", encoding="utf-8")

        result = run_agm(["check", "--no-stdlib", str(module)], env=env, cwd=str(work), check=False)

        assert result.returncode == 1

    def test_check_missing_file_argument_errors(self, tmp_path: Path, env: dict[str, str]) -> None:
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(["check"], env=env, cwd=str(work), check=False)

        assert result.returncode != 0
        assert result.stderr


class TestReplCommand:
    """agm repl: interactive AgL read-eval-print loop."""

    @pytest.mark.parametrize(("flags", "kept"), (([], 0), (["--debug"], 1)))
    def test_repl_removes_temp_paths_on_exit_unless_debugging(
        self, tmp_path: Path, env: dict[str, str], flags: list[str], kept: int
    ) -> None:
        os_temp = tmp_path / "os-temp"
        os_temp.mkdir()
        env["TMPDIR"] = str(os_temp)

        result = run_agm(
            ["repl", "--no-trace", *flags],
            env=env,
            cwd=tmp_path,
            input=(
                'import std/fs\nlet t = fs::temp-file()\nfs::append(t, "x")\nfs::read(t)\n:quit\n'
            ),
        )

        assert result.returncode == 0
        assert any(line.split()[-1:] == ['"x"'] for line in result.stdout.splitlines())
        # A cold process may also leave the parser's own cache file there.
        assert len(list(os_temp.glob("agm-*"))) == kept

    def test_repl_evaluates_entries_from_stdin_and_exits(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        # Feed an expression then quit.  Piped, non-tty stdin auto-selects the
        # plain line front end, which reads stdin line by line and prints each
        # result with no styling.
        result = run_agm(
            ["repl"],
            env=env,
            cwd=str(work),
            input="1 + 2\n:quit\n",
        )

        assert result.returncode == 0
        # The evaluated expression yields exactly 3 on a standalone output line.
        assert any(line.split()[-1:] == ["3"] for line in result.stdout.splitlines())

    def test_repl_uses_project_pin_from_an_isolated_package_store(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        home, project, work = _write_pinned_package_project(tmp_path)
        env["AGM_HOME"] = str(home)
        env["PROJ_DIR"] = str(project)

        result = run_agm(
            ["repl"],
            env=env,
            cwd=work,
            input="import alpha/value\nalpha/value::answer()\n:quit\n",
        )

        assert result.returncode == 0
        assert any(line.split()[-1:] == ["2"] for line in result.stdout.splitlines())

    def test_repl_mounts_a_development_package_path_dependency(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        alpha, _module = _write_development_package_pair(tmp_path)

        result = run_agm(
            ["repl", "--no-stdlib"],
            env=env,
            cwd=alpha,
            input="import alpha/main\nalpha/main::value()\n:quit\n",
        )

        assert result.returncode == 0
        assert any(line.split()[-1:] == ["42"] for line in result.stdout.splitlines())

    def test_repl_help_lists_meta_commands(self, tmp_path: Path, env: dict[str, str]) -> None:
        work = tmp_path / "work"
        work.mkdir()
        result = run_agm(["repl"], env=env, cwd=str(work), input=":help\n:quit\n")

        assert result.returncode == 0
        assert ":help" in result.stdout
        assert ":quit" in result.stdout
        assert ":type" in result.stdout

    def test_repl_bindings_persist_across_entries(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        result = run_agm(
            ["repl"],
            env=env,
            cwd=str(work),
            input="let n = 21\nn * 2\n:quit\n",
        )

        assert result.returncode == 0
        # The first binding evaluates to 21; the second expression evaluates to exactly 42.
        assert any(line.split()[-1:] == ["21"] for line in result.stdout.splitlines())
        assert any(line.split()[-1:] == ["42"] for line in result.stdout.splitlines())

    def test_repl_persistent_ir_supports_mutation_and_functions(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        result = run_agm(
            ["repl"],
            env=env,
            cwd=str(work),
            input=("var n = 1\nn := 5\ndef double(x: int) -> int = x * 2\ndouble(n)\n:quit\n"),
        )

        assert result.returncode == 0
        assert any(line.split()[-1:] == ["10"] for line in result.stdout.splitlines())

    def test_repl_no_stdlib_requires_explicit_core_import(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()

        result = run_agm(
            ["repl", "--no-stdlib"],
            env=env,
            cwd=str(work),
            input="Some(value = 1)\nimport std/prelude::*\nSome(value = 1)\n:quit\n",
        )

        assert result.returncode == 0
        # Only the second construction can render: it follows the explicit core
        # import, while the first must fail with the stdlib prelude disabled.
        assert result.stdout.count("Option::Some(") == 1

    def test_repl_with_configured_lib_root(self, tmp_path: Path, env: dict[str, str]) -> None:
        """A configured [modules] lib_root is resolved and used by the REPL."""
        home = Path(env["HOME"])
        agm_home = home / ".agm"
        agm_home.mkdir(parents=True, exist_ok=True)
        # Create a lib directory and a module inside it.
        lib_dir = tmp_path / "mylib"
        lib_dir.mkdir()
        (lib_dir / "math.agl").write_text("def double(n: int) -> int = n * 2\n")
        # Write a config.toml with a lib_root pointing to our lib dir.
        (agm_home / "config.toml").write_text(f"[modules]\nlib_root = {str(lib_dir)!r}\n")
        work = tmp_path / "work"
        work.mkdir()
        result = run_agm(
            ["repl"],
            env=env,
            cwd=str(work),
            input="import math::*\ndouble(21)\n:quit\n",
        )
        assert result.returncode == 0
        assert any(line.split()[-1:] == ["42"] for line in result.stdout.splitlines())

    @pytest.mark.parametrize("ending", [":quit\n", ""], ids=["quit", "eof"])
    def test_repl_interrupt_terminates_only_the_entrys_children_and_exit_the_rest(
        self, tmp_path: Path, env: dict[str, str], default_sigint: None, ending: str
    ) -> None:
        root = tmp_path / "ps"
        root.mkdir()
        entries = [
            *_PS_IMPORTS,
            *(f"{definition}\n" for definition in _ps_defs(root)),
            'spawn("earlier")',
            'spawn-detached("detached")',
            'spawn-and-wait("interrupted")',
        ]
        with (tmp_path / "out").open("w") as out:
            process = subprocess.Popen(
                _agm_argv(["repl", "--plain", "--no-trace"]),
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=subprocess.STDOUT,
                text=True,
                env=_agm_env(env),
                cwd=tmp_path,
            )
        assert process.stdin is not None
        try:
            process.stdin.write("\n".join(entries) + "\n")
            process.stdin.flush()
            pids = _holder_pids(root, ["earlier", "detached", "interrupted"])
            process.send_signal(signal.SIGINT)
            # The next entry runs only once the interrupt has cancelled its entry and
            # terminated that entry's children.
            process.stdin.write('print "still here"\n')
            process.stdin.flush()
            _wait_for_text(tmp_path / "out", "still here")
            _assert_pid_gone(pids["interrupted"])
            # The interrupt cancels the entry only: the session lives on with its other children.
            _assert_pid_alive(pids["earlier"])
            _assert_pid_alive(pids["detached"])
            process.stdin.write(ending)
            process.stdin.close()
            process.wait(timeout=DEADLOCK_TIMEOUT)
            assert process.returncode == 0
            _assert_pid_gone(pids["earlier"])
            _assert_pid_alive(pids["detached"])
        finally:
            _stop_process(process)
            _kill_holders(root, ["detached"])


class TestWarningLevels:
    """``--warning`` and ``[warnings]`` set static-warning levels for exec, check, repl."""

    _TAB_WARNING = "tab-indentation"
    _SOURCE = '# a comment carrying a TAB:\there\nprogram def main() -> unit = print "ran"\n'

    def _program(self, tmp_path: Path) -> Path:
        work = tmp_path / "work"
        work.mkdir(exist_ok=True)
        program = work / "tabby.agl"
        program.write_text(self._SOURCE, encoding="utf-8")
        return program

    def _configure(self, directory: Path, body: str) -> None:
        """Write the invocation-directory config layer of *directory*."""
        (directory / ".agm").mkdir(exist_ok=True)
        (directory / ".agm" / "config.toml").write_text(body, encoding="utf-8")

    def test_a_warning_is_reported_with_its_name_and_the_program_runs_by_default(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        program = self._program(tmp_path)

        result = run_agm(["exec", str(program)], env=env, cwd=program.parent)

        assert result.stdout == "ran\n"
        assert "warning:" in result.stderr
        assert f"[{self._TAB_WARNING}]" in result.stderr

    def test_exec_flag_denies_a_warning_and_runs_nothing(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        program = self._program(tmp_path)

        result = run_agm(
            ["exec", "--warning", f"{self._TAB_WARNING}=deny", str(program)],
            env=env,
            cwd=program.parent,
            check=False,
        )

        assert result.returncode == 1
        assert result.stdout == ""
        assert "error:" in result.stderr
        assert f"[{self._TAB_WARNING}]" in result.stderr

    def test_exec_flag_allows_a_warning(self, tmp_path: Path, env: dict[str, str]) -> None:
        program = self._program(tmp_path)

        result = run_agm(
            ["exec", "--warning", f"{self._TAB_WARNING}=allow", str(program)],
            env=env,
            cwd=program.parent,
        )

        assert result.stdout == "ran\n"
        assert result.stderr == ""

    def test_exec_flag_applies_to_inline_source(self, tmp_path: Path, env: dict[str, str]) -> None:
        result = run_agm(
            ["exec", f"--warning={self._TAB_WARNING}=deny", "-c", self._SOURCE],
            env=env,
            cwd=tmp_path,
            check=False,
        )

        assert result.returncode == 1
        assert result.stdout == ""

    def test_check_flag_denies_a_warning(self, tmp_path: Path, env: dict[str, str]) -> None:
        program = self._program(tmp_path)

        reported = run_agm(["check", str(program)], env=env, cwd=program.parent)
        denied = run_agm(
            ["check", "--warning", f"{self._TAB_WARNING}=deny", str(program)],
            env=env,
            cwd=program.parent,
            check=False,
        )
        allowed = run_agm(
            ["check", "--warning", f"{self._TAB_WARNING}=allow", str(program)],
            env=env,
            cwd=program.parent,
        )

        assert reported.returncode == 0
        assert f"[{self._TAB_WARNING}]" in reported.stderr
        assert denied.returncode == 1
        assert "error:" in denied.stderr
        assert allowed.stderr == ""

    def test_repository_packages_pass_with_exec_hole_warnings_denied(
        self, env: dict[str, str]
    ) -> None:
        root = Path(__file__).resolve().parents[1]
        # Only a source naming `exec` can hold an exec hole. An editor's lock file
        # (`.#name.agl`, a dangling symlink) is no source.
        sources = sorted(
            path
            for path in root.glob("packages/*/src/**/*.agl")
            if path.is_file() and "exec" in path.read_text(encoding="utf-8")
        )
        assert {"stdlib", "devel"} <= {part for path in sources for part in path.parts}

        # A local stdlib is not capped as an installed dependency, so its holes are reported.
        result = run_agm(
            [
                "check",
                "--warning",
                "unquoted-exec-hole=deny",
                "--warning",
                "shell-quoted-hole=deny",
                *map(str, sources),
            ],
            env={**env, "AGM_STDLIB": str(root / "packages" / "stdlib")},
            cwd=root,
        )

        assert result.stderr == ""

    def test_repl_flag_denies_an_entry_and_keeps_the_session_going(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        entries = 'print "ran" # a TAB:\there\n1 + 2\n:quit\n'

        reported = run_agm(["repl"], env=env, cwd=tmp_path, input=entries)
        denied = run_agm(
            ["repl", "--warning", f"{self._TAB_WARNING}=deny"],
            env=env,
            cwd=tmp_path,
            input=entries,
        )

        # The REPL prints diagnostics on its output stream.
        assert "warning: " in reported.stdout
        assert f"[{self._TAB_WARNING}]" in reported.stdout
        assert any(line.split()[-1:] == ["ran"] for line in reported.stdout.splitlines())
        assert denied.returncode == 0
        assert "error: " in denied.stdout
        assert f"[{self._TAB_WARNING}]" in denied.stdout
        assert not any(line.split()[-1:] == ["ran"] for line in denied.stdout.splitlines())
        assert any(line.split()[-1:] == ["3"] for line in denied.stdout.splitlines())

    def test_config_sets_levels_and_the_flag_overrides_it(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        program = self._program(tmp_path)
        self._configure(program.parent, f'[warnings]\n{self._TAB_WARNING} = "deny"\n')

        configured = run_agm(["exec", str(program)], env=env, cwd=program.parent, check=False)
        checked = run_agm(["check", str(program)], env=env, cwd=program.parent, check=False)
        overridden = run_agm(
            ["exec", "--warning", f"{self._TAB_WARNING}=warn", str(program)],
            env=env,
            cwd=program.parent,
        )

        assert configured.returncode == 1
        assert configured.stdout == ""
        assert checked.returncode == 1
        assert overridden.stdout == "ran\n"
        assert f"[{self._TAB_WARNING}]" in overridden.stderr

    def test_config_layers_merge_by_key_with_the_invocation_directory_winning(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        program = self._program(tmp_path)
        home_config = Path(env["HOME"]) / ".agm"
        home_config.mkdir(parents=True, exist_ok=True)
        (home_config / "config.toml").write_text(
            f'[warnings]\n{self._TAB_WARNING} = "deny"\nnoop-parse-retries = "allow"\n',
            encoding="utf-8",
        )

        from_home = run_agm(["exec", str(program)], env=env, cwd=program.parent, check=False)
        self._configure(program.parent, f'[warnings]\n{self._TAB_WARNING} = "allow"\n')
        from_cwd = run_agm(["exec", str(program)], env=env, cwd=program.parent)

        assert from_home.returncode == 1
        assert from_cwd.stdout == "ran\n"
        assert from_cwd.stderr == ""

    def _install_tab_command(
        self, tmp_path: Path, env: dict[str, str], *, editable: bool = True
    ) -> None:
        """Install a package whose command ``live`` runs a TAB-warning program."""
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        package = _write_store_test_package(tmp_path / "tools-source", "tools", "1.0.0")
        (package / "package.toml").write_text(
            '[package]\nname = "tools"\nversion = "1.0.0"\n\n'
            '[commands]\nlive = { program = "tools/main::main" }\n',
            encoding="utf-8",
        )
        (package / "src" / "main.agl").write_text(
            '# a comment carrying a TAB:\there\nprogram def main() -> unit = print "ran"\n',
            encoding="utf-8",
        )
        (package / "src" / "lib.agl").write_text(
            "# a comment carrying a TAB:\there\ndef one() -> int = 1\n", encoding="utf-8"
        )
        flags = ["--editable"] if editable else []
        run_agm(["pkg", "install", *flags, str(package)], env=env, cwd=tmp_path)

    def test_registered_commands_honor_the_configured_levels(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._install_tab_command(tmp_path, env)

        reported = run_agm(["live"], env=env, cwd=tmp_path)
        self._configure(tmp_path, f'[warnings]\n{self._TAB_WARNING} = "deny"\n')
        denied = run_agm(["live"], env=env, cwd=tmp_path, check=False)

        assert reported.stdout == "ran\n"
        assert f"[{self._TAB_WARNING}]" in reported.stderr
        assert denied.returncode == 1
        assert denied.stdout == ""

    _USE_LIB = "import tools/lib\nprint (tools/lib::one())"

    def test_an_installed_package_stays_capped_under_every_deny(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._install_tab_command(tmp_path, env, editable=False)
        self._configure(tmp_path, f'[warnings]\n{self._TAB_WARNING} = "deny"\n')

        command = run_agm(["live"], env=env, cwd=tmp_path)
        by_config = run_agm(["exec", "-c", self._USE_LIB], env=env, cwd=tmp_path)
        by_flag = run_agm(
            ["exec", "--warning", f"{self._TAB_WARNING}=deny", "-c", self._USE_LIB],
            env=env,
            cwd=tmp_path,
        )

        assert command.stdout == "ran\n"
        assert by_config.stdout == by_flag.stdout == "1\n"
        assert command.stderr == by_config.stderr == by_flag.stderr == ""

    def test_a_development_package_is_not_capped_under_deny(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._install_tab_command(tmp_path, env, editable=True)

        result = run_agm(
            ["exec", "--warning", f"{self._TAB_WARNING}=deny", "-c", self._USE_LIB],
            env=env,
            cwd=tmp_path,
            check=False,
        )

        assert result.returncode == 1
        assert f"[{self._TAB_WARNING}]" in result.stderr

    def test_registered_commands_reject_an_invalid_warnings_table(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        self._install_tab_command(tmp_path, env)
        self._configure(tmp_path, '[warnings]\nno-such-warning = "deny"\n')

        result = run_agm(["live"], env=env, cwd=tmp_path, check=False)

        assert result.returncode == 1
        assert result.stdout == ""
        assert "Traceback" not in result.stderr

    @pytest.mark.parametrize(
        ("flags", "body"),
        (
            (["--warning", "no-such-warning=deny"], ""),
            ([], '[warnings]\nno-such-warning = "deny"\n'),
            ([], "[warnings\nbroken"),
        ),
        ids=("invalid-flag", "invalid-table", "malformed-toml"),
    )
    @pytest.mark.parametrize("help_flag", ("--help", "-h"))
    def test_exec_help_survives_invalid_warning_settings(
        self, tmp_path: Path, env: dict[str, str], flags: list[str], body: str, help_flag: str
    ) -> None:
        program = self._program(tmp_path)
        self._configure(program.parent, body)

        result = run_agm(
            ["exec", *flags, str(program), help_flag], env=env, cwd=program.parent, check=False
        )

        assert result.returncode == 0
        assert "agm exec" in result.stdout
        assert "Traceback" not in result.stderr

    @pytest.mark.parametrize(
        "command",
        (["exec"], ["check"], ["repl"]),
        ids=("exec", "check", "repl"),
    )
    @pytest.mark.parametrize(
        "flags",
        (
            ["--warning", "no-such-warning=deny"],
            ["--warning", "tab-indentation=loud"],
            ["--warning", "tab-indentation"],
            ["--warning", "tab-indentation=deny", "--warning", "tab-indentation=allow"],
        ),
        ids=("unknown-name", "unknown-level", "no-level", "conflicting-levels"),
    )
    def test_invalid_flags_are_usage_errors(
        self, tmp_path: Path, env: dict[str, str], command: list[str], flags: list[str]
    ) -> None:
        program = self._program(tmp_path)
        target = [] if command == ["repl"] else [str(program)]

        result = run_agm(
            [*command, *flags, *target],
            env=env,
            cwd=program.parent,
            input=":quit\n",
            check=False,
        )

        assert result.returncode == 1
        assert result.stdout == ""
        assert "usage:" in result.stderr

    @pytest.mark.parametrize("command", (["exec"], ["check"], ["repl"]), ids=lambda c: c[0])
    @pytest.mark.parametrize(
        "body",
        (
            '[warnings]\nno-such-warning = "deny"\n',
            '[warnings]\ntab-indentation = "loud"\n',
            "[warnings]\ntab-indentation = true\n",
            "[warnings\nbroken",
        ),
        ids=("unknown-name", "unknown-level", "not-text", "malformed-toml"),
    )
    def test_invalid_configuration_is_a_host_error(
        self, tmp_path: Path, env: dict[str, str], command: list[str], body: str
    ) -> None:
        program = self._program(tmp_path)
        self._configure(program.parent, body)
        target = [] if command == ["repl"] else [str(program)]

        result = run_agm(
            [*command, *target], env=env, cwd=program.parent, input=":quit\n", check=False
        )

        assert result.returncode == 1
        assert result.stdout == ""
        assert "Traceback" not in result.stderr


class TestDevHighlight:
    def test_exports_emacs_inventory(self, tmp_path: Path, env: dict[str, str]) -> None:
        output = tmp_path / "generated" / "emacs" / "agl-inventory.el"
        result = run_agm(
            ["dev", "highlight", "emacs", "--output", str(output)], env=env, cwd=tmp_path
        )
        assert result.returncode == 0
        assert result.stdout == ""
        inventory = output.read_text(encoding="utf-8")
        assert "(provide 'agl-inventory)" in inventory
        assert "agl-keywords" in inventory


class TestDevDefinition:
    def test_jumps_from_a_use_to_its_imported_declaration(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        library = tmp_path / "lib.agl"
        library.write_text("def double(n: int) -> int = n * 2\n", encoding="utf-8")
        program = tmp_path / "main.agl"
        program.write_text("import lib::*\n\nlet x = double(1)\n", encoding="utf-8")

        result = run_agm(["dev", "definition", "main.agl", "3", "9"], env=env, cwd=tmp_path)

        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith(f"{library.resolve()}:1:5: def double")


# ── --dry-run ───────────────────────────────────────────────────────────────


class _DryRun(NamedTuple):
    """A dry run of *command* with *args*, in *cwd* below the test's directory.

    ``{tmp}`` in an argument stands for the test's directory.
    """

    command: str
    args: tuple[str, ...] = ()
    cwd: str = "."
    succeeds: bool = True


# Commands of a project "proj" with a setup script, the branch workspace "feat/a", and the
# dependency "mylib" with the checkouts "main" and "feat/keep"; in two halves, to keep each
# test cheap.
_WORKSPACE_DRY_RUNS = (
    _DryRun("open", ("feat/new",), "proj"),
    _DryRun("open", ("feat/a",), "proj"),
    _DryRun("close", ("feat/a",), "proj"),
    _DryRun("workspace open", ("feat/new",), "proj"),
    _DryRun("workspace close", ("feat/a",), "proj"),
    _DryRun("workspace setup", (), "proj/worktrees/feat/a"),
    _DryRun("workspace shell-regen", ("{tmp}/shell",), "proj"),
    _DryRun("config cp", ("{tmp}/target",), "proj/worktrees/feat/a"),
    _DryRun("config copy", ("{tmp}/target",), "proj/repo"),
    _DryRun("config update", (), "proj/repo"),
)
_REPOSITORY_DRY_RUNS = (
    _DryRun("worktree new", ("feat/b",), "proj/repo"),
    _DryRun("worktree rm", ("feat/a",), "proj/repo"),
    _DryRun("worktree rm", ("feat/none",), "proj/repo", succeeds=False),
    _DryRun("worktree remove", ("feat/a",), "proj/repo"),
    _DryRun("sync fetch", (), "proj/repo"),
    _DryRun("sync pull", (), "proj/repo"),
    _DryRun("dep new", ("{tmp}/otherlib.git",), "proj/repo"),
    _DryRun("dep switch", ("-b", "mylib", "feat/b"), "proj/repo"),
    _DryRun("dep rm", ("mylib/feat/keep",), "proj/repo"),
    _DryRun("dep remove", ("--all", "mylib"), "proj/repo"),
)

# Commands of a package store holding "alpha" 1.0.0 and 1.0.1, beside the package sources.
_PACKAGE_DRY_RUNS = (
    _DryRun("pkg init", (), "fresh"),
    _DryRun("pkg create", ("alpha", "-o", "alpha.agp")),
    _DryRun("pkg install", ("beta",)),
    _DryRun("pkg uninstall", ("alpha",)),
    _DryRun("pkg switch", ("alpha@1.0.0",)),
    _DryRun("pkg sync", ()),
)

# Commands that need no project: "bare" is one without setup scripts, "cloned" a git checkout.
_STANDALONE_DRY_RUNS = (
    _DryRun("init", ("sample",)),
    _DryRun("init", (), "cloned"),
    _DryRun("workspace setup", (), "bare/repo"),
    _DryRun("run", ("--no-sandbox", "echo", "hi")),
    _DryRun("tmux open", ("-d",)),
    _DryRun("tmux close", ("absent",)),
    _DryRun("tmux layout", ("4",)),
)


def _tree(root: Path) -> list[str]:
    """Every path below *root* outside git's own directories."""
    return sorted(str(path) for path in root.rglob("*") if ".git" not in path.parts)


class TestDryRun:
    """``--dry-run``: stdout holds the plan only, and nothing changes."""

    @staticmethod
    def _assert_only_plans(
        dry_runs: tuple[_DryRun, ...], tmp_path: Path, env: dict[str, str]
    ) -> None:
        before = _tree(tmp_path)
        for dry_run in dry_runs:
            args = [arg.replace("{tmp}", str(tmp_path)) for arg in dry_run.args]
            result = run_agm(
                [*dry_run.command.split(), "--dry-run", *args],
                env=env,
                cwd=tmp_path / dry_run.cwd,
                check=False,
            )
            assert (result.returncode == 0) == dry_run.succeeds, (dry_run, result.stderr)
            assert unplanned_lines(result.stdout) == [], dry_run
        assert _tree(tmp_path) == before

    def test_every_command_accepting_dry_run_is_run_dry(self) -> None:
        dry_runs = (
            *_WORKSPACE_DRY_RUNS,
            *_REPOSITORY_DRY_RUNS,
            *_PACKAGE_DRY_RUNS,
            *_STANDALONE_DRY_RUNS,
        )
        assert {tuple(dry_run.command.split()) for dry_run in dry_runs} == dry_run_commands()

    @pytest.mark.parametrize(
        "dry_runs", [_WORKSPACE_DRY_RUNS, _REPOSITORY_DRY_RUNS], ids=["workspace", "repository"]
    )
    def test_project_commands_report_only_their_plans(
        self, tmp_path: Path, env: dict[str, str], dry_runs: tuple[_DryRun, ...]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        bare_dep = make_bare_repo(tmp_path / "mylib.git", env)
        make_bare_repo(tmp_path / "otherlib.git", env)
        clone = make_working_repo(tmp_path / "mylib-clone", bare_dep, env)
        _push_branch(clone, bare_dep, "feat/keep", "keep.txt", env)
        project = _make_project(tmp_path, bare, env)
        _install_fake_tmux(tmp_path / "bin", tmp_path / "tmux.log", env)
        setup = project / "config" / "setup.sh"
        setup.write_text("#!/bin/sh\n", encoding="utf-8")
        setup.chmod(0o755)
        for name in ("shell", "target"):
            (tmp_path / name).mkdir()
        run_agm(["dep", "new", str(bare_dep)], env=env, cwd=project / "repo")
        run_agm(["dep", "switch", "mylib", "feat/keep"], env=env, cwd=project / "repo")
        run_agm(["worktree", "new", "feat/a"], env=env, cwd=project / "repo")
        # The fake tmux logs the queries a dry run makes; closing an absent session fails.
        run_agm(["tmux", "close", "absent"], env=env, cwd=project, check=False)

        self._assert_only_plans(dry_runs, tmp_path, env)

    def test_package_commands_report_only_their_plans(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        env["AGM_HOME"] = str(tmp_path / "agm-home")
        (tmp_path / "fresh").mkdir()
        _write_store_test_package(tmp_path / "beta", "beta", "1.0.0")
        _write_store_test_package(tmp_path / "alpha", "alpha", "1.0.0")
        run_agm(["pkg", "install", "alpha"], env=env, cwd=tmp_path)
        (tmp_path / "alpha" / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "1.0.1"\n', encoding="utf-8"
        )
        run_agm(["pkg", "install", "alpha"], env=env, cwd=tmp_path)

        self._assert_only_plans(_PACKAGE_DRY_RUNS, tmp_path, env)

    def test_standalone_commands_report_only_their_plans(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        bare = make_bare_repo(tmp_path / "origin.git", env)
        make_working_repo(tmp_path / "cloned", bare, env)
        _make_project(tmp_path, bare, env, name="bare")
        _install_fake_tmux(tmp_path / "bin", tmp_path / "tmux.log", env)
        run_agm(["tmux", "close", "absent"], env=env, cwd=tmp_path, check=False)

        self._assert_only_plans(_STANDALONE_DRY_RUNS, tmp_path, env)


class TestStdOsProcess:
    def test_exec_program_sees_its_own_process_and_exits_with_the_requested_code(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        program = tmp_path / "exit.agl"
        program.write_text(
            "import std/os\n"
            "program def main() -> unit =\n"
            "  print(os::pid())\n"
            '  print(exec::[text]("echo $PPID").trim())\n'
            "  print(os::cwd())\n"
            "  os::exit(255)\n",
            encoding="utf-8",
        )
        trace_path = tmp_path / "trace.jsonl"

        result = run_agm(
            ["exec", "--trace-file", str(trace_path), str(program)],
            env=env,
            cwd=tmp_path,
            check=False,
        )

        assert result.returncode == 255
        pid, shell_parent, cwd = result.stdout.splitlines()
        assert pid == shell_parent
        assert cwd == str(tmp_path)
        records = [json.loads(line) for line in trace_path.read_text().splitlines()]
        assert [records[0]["kind"], records[-1]["kind"]] == ["run_start", "run_end"]
        assert records[-1]["ok"] is False
        assert records[-1]["pid"] == int(pid)


# ── the e2e command-coverage gate ────────────────────────────────────────────
