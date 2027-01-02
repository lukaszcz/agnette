"""A preforking launcher for the staged ``agm`` CLI used by the e2e tests.

Every e2e invocation of the checkout CLI pays a fresh interpreter start and
the import of several hundred modules before the command under test runs any
AgM code at all — around 70 ms for a command that never touches AgL and around
340 ms for one that does, against roughly 620 invocations per suite run.

This module amortizes that. A *zygote* process (:mod:`tests._zygote`) imports the CLI
and the AgL stack once, then forks a child for each invocation. The child is an
ordinary OS process: it gets the invocation's own argv, environment, working
directory and standard file descriptors, and its exit status is the real one.
Two things it cannot re-prove: that a *cold* interpreter can import AgM in the
order a given command needs, and that a command survives a hash seed of its
own, since every child inherits the zygote's. :envvar:`AGM_TEST_NO_ZYGOTE`
turns the whole mechanism off and returns every invocation to a plain
``subprocess.run``, which is how the suite is run to settle either question.

:func:`serving` also writes an ``agm`` executable for whatever runs one by itself -- a shell,
or AgM -- which hands each invocation to the zygote, signals included.

The zygote never runs a command itself, so a child inherits only its imports,
immutable compiler caches, hash seed and interpreter-start environment.
"""

from __future__ import annotations

import contextlib
import importlib
import locale
import os
import shlex
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from tests import _command_coverage, _zygote
from tests._timeouts import DEADLOCK_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

# An invocation as it crosses the socket: argv, environment, working directory.
type Invocation = tuple[list[str], dict[str, str], str]

# Set to "1" to run every e2e invocation as its own cold process.
DISABLE_ENV = _zygote.DISABLE_ENV

# Names the function, as ``module:name``, that an invocation calls in place of the CLI.
ENTRY_ENV = "AGM_TEST_ENTRY"

# How long a client waits for a newly spawned zygote to start listening.
_STARTUP_TIMEOUT = DEADLOCK_TIMEOUT

_REPO_ROOT = Path(__file__).resolve().parents[1]

# Standard descriptors, in the order the client hands them over.
_STREAM_COUNT = 3


def _encoding() -> str:
    """Return the encoding ``subprocess.run(text=True)`` would use."""
    return locale.getencoding()


def _decode(data: bytes) -> str:
    """Decode captured output exactly as ``text=True`` does, newlines included."""
    return data.decode(_encoding()).replace("\r\n", "\n").replace("\r", "\n")


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


# What a cold ``agm`` run imports on its way to a command. Pre-importing the
# AgL stack is the point of the exercise; the CLI modules come along because
# they are what reaches it.
_PRELOADED = (
    "agnette.agm.cli",
    "agnette.agm.cli_dispatch",
    "agnette.agm.registered_commands",
    "agnette.agm.cli_support.program_options",
    "agnette.agm.commands.exec_program",
    "agnette.agl.pipeline",
    # Loaded only by a parse, which most commands reach; its Lark tables cost a cold build.
    "agnette.agl.parser",
    "agnette.agl.runtime",
    "agnette.agl.repl",
    "agnette.agl.eval.ir_interpreter",
    "agnette.packages.install",
)


def _preload() -> None:
    """Preload CLI imports and immutable standard-library compiler artifacts."""
    for name in _PRELOADED:
        importlib.import_module(name)
    _zygote.preload_stdlib()
    _share_command_tree()


def _share_command_tree() -> None:
    """Have every child use one whole command tree, which Typer builds slower than a run ends."""
    import typer.main

    from agnette.agm.cli import app
    from tests._cli_command import agm_command

    command, build = agm_command(), typer.main.get_command
    setattr(typer.main, "get_command", lambda of: command if of is app else build(of))


def run_cli(dispatch_fd: int | None = None) -> int:
    """Run the CLI on ``sys.argv``; return what the entry point hands to ``sys.exit``."""
    _command_coverage.install_dispatch_observer(dispatch_fd)
    if "_AGM_COMPLETE" in os.environ:
        from agnette.agl import completion

        # Completions must not depend on the machine's speed.
        setattr(completion, "TIME_LIMIT", DEADLOCK_TIMEOUT)
    module, _, name = os.environ.get(ENTRY_ENV, "agnette.agm.cli:main").partition(":")
    return _zygote.exit_status(getattr(importlib.import_module(module), name)())


def _child(request: Invocation, fds: list[int]) -> NoReturn:
    """Take over the standard descriptors, run the command, and exit."""

    def body() -> int:
        os.setsid()
        # A launcher of the suite may have set SIGINT to ignored.
        signal.signal(signal.SIGINT, signal.default_int_handler)
        streams = fds[:_STREAM_COUNT]
        for target, fd in enumerate(streams):
            os.dup2(fd, target)
        for fd in streams:
            if fd >= _STREAM_COUNT:
                os.close(fd)
        sys.argv, env, cwd = request
        _zygote.adopt(env, cwd)
        return run_cli(fds[_STREAM_COUNT] if len(fds) > _STREAM_COUNT else None)

    _zygote.run_child(body)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class Zygote(_zygote.Launcher):
    """A running ``agm`` zygote and the socket its clients invoke it through."""

    def run(
        self,
        argv: Sequence[str],
        env: dict[str, str],
        cwd: str,
        stdin_text: str | None,
        *,
        dispatch_fd: int | None = None,
        timeout: float = DEADLOCK_TIMEOUT,
    ) -> subprocess.CompletedProcess[str]:
        """Run *argv* in a forked child and collect it like ``subprocess.run`` would.

        Output goes to temporary files rather than pipes, so neither side can
        block on a full pipe buffer and no reader thread is needed.
        """
        with (
            tempfile.TemporaryFile() as stdin_file,
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            if stdin_text is not None:
                stdin_file.write(stdin_text.encode(_encoding()))
                stdin_file.seek(0)
            request: Invocation = (list(argv), env, cwd)
            fds = (stdin_file.fileno(), stdout_file.fileno(), stderr_file.fileno())
            if dispatch_fd is not None:
                fds = (*fds, dispatch_fd)
            reply = self.invoke(request, fds, timeout=timeout, kill=_zygote.kill_process_tree)
            stdout_file.seek(0)
            stderr_file.seek(0)
            stdout = _decode(stdout_file.read())
            stderr = _decode(stderr_file.read())
            if reply.timed_out:
                raise subprocess.TimeoutExpired(list(argv), timeout, stdout, stderr)
            return subprocess.CompletedProcess(
                list(argv), os.waitstatus_to_exitcode(reply.status), stdout, stderr
            )


# Run by the zygote's interpreter: place the checkout's source root and the repository
# root (for this module), then drop the latter again so the children cannot import
# ``tests``. ``-I`` ignores PYTHONPATH, which is why the paths travel as arguments.
_BOOTSTRAP = """\
import sys
repo, source, name = sys.argv[1:]
sys.path[:0] = [source, repo]
from tests import _agm_zygote
sys.path.remove(repo)
_agm_zygote.main(name)
"""


# The kind of zygote, and the command that starts one.
KIND = "agm-zygote"
COMMAND = (sys.executable, "-I", "-c", _BOOTSTRAP, str(_REPO_ROOT), str(_REPO_ROOT / "src"))

# An ``agm`` that has the zygote at *address* run its invocation, and ends as that did.
_CLIENT = """\
import os, pickle, signal, socket, sys
def receive():
    return pickle.loads(replies.read(int.from_bytes(replies.read(4), "big")))
request = pickle.dumps((sys.argv, dict(os.environ), os.getcwd()))
with socket.socket(socket.AF_UNIX) as zygote:
    zygote.connect({address!r})
    socket.send_fds(zygote, [len(request).to_bytes(4, "big") + request], [0, 1, 2])
    with zygote.makefile("rb") as replies:
        pid = receive()
        for number in (signal.SIGINT, signal.SIGTERM):
            signal.signal(number, lambda number, frame: os.kill(pid, number))
        code = os.waitstatus_to_exitcode(receive()[0])
os._exit(code if code >= 0 else 128 - code)
"""

# An ``agm`` that starts an interpreter of its own.
_COLD = """\
import sys
sys.path[:0] = [{source!r}, {repo!r}]
from tests._agm_zygote import run_cli
sys.path.remove({repo!r})
sys.exit(run_cli())
"""


def _write_executable(path: Path, flags: str, body: str) -> None:
    """Write *body* as the executable *path*, run by this interpreter wherever that is."""
    header = f"#!/bin/sh\n'''exec' {shlex.quote(sys.executable)} {flags} \"$0\" \"$@\"\n' '''\n"
    path.write_text(header + body, encoding="utf-8")
    path.chmod(0o755)


def write_cold(path: Path) -> None:
    """Write an ``agm`` executable *path* that runs this checkout in a cold interpreter.

    Python's isolated mode excludes ambient ``PYTHONPATH`` and user packages; the explicit
    source path selects the checkout, while dependencies come from the test environment.
    """
    _write_executable(
        path, "-I", _COLD.format(source=str(_REPO_ROOT / "src"), repo=str(_REPO_ROOT))
    )


@contextlib.contextmanager
def serving(agm: Path, log: Path) -> Iterator[Zygote | None]:
    """Write the executable *agm* and have a zygote for it in the block, which is yielded.

    Under :data:`DISABLE_ENV` there is none, and *agm* is a cold one. The zygote serves this
    checkout -- the same selection :func:`write_cold` makes. The stderr of one that the run does
    not share goes to the file *log*.
    """
    if os.environ.get(DISABLE_ENV):
        write_cold(agm)
        yield None
        return
    zygote = _zygote.start(
        Zygote,
        COMMAND,
        kind=KIND,
        env=os.environ,
        log=log,
        startup_timeout=_STARTUP_TIMEOUT,
    )
    try:
        _write_executable(agm, "-IS", _CLIENT.format(address=zygote.address))
        yield zygote
    finally:
        zygote.close()


def main(name: str) -> None:
    """Serve invocations on the socket *name* (the zygote process's entry point)."""
    _zygote.serve(name, _preload, _child)
