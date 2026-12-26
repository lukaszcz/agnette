"""Shell completion of values as a shell asks for it, in a process of its own.

A completion by a ``Complete`` instance forks, which needs a single-threaded process.
"""

from __future__ import annotations

import os
import signal
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from typer._completion_classes import ZshComplete
from typer.main import get_command

from tests._timeouts import DEADLOCK_TIMEOUT
from tests.agl.isolated_runner import run_callable

# No test but that of the time limit comes near it, however loaded the machine.
AMPLE_LIMIT = DEADLOCK_TIMEOUT

#: The body of an ``agm`` executable whose completions do not depend on the machine's speed.
AGM_WITH_AN_AMPLE_LIMIT = f"""\
import sys
import agnette.agl.completion
from agnette.agm.main import main
agnette.agl.completion.TIME_LIMIT = {AMPLE_LIMIT}
sys.argv[0] = "agm"
main()
"""


def _complete_in_process(
    workdir: Path,
    *,
    queries: list[tuple[list[str], str]],
    limit: float,
    environment: dict[str, str],
    handshake: str | None,
    terminated_in_cleanup: bool,
    terminal: bool,
) -> dict[str, Any]:
    """Answer each of *queries* as the shell would; return the candidates and all output,
    and the status of a termination that ended the queries.

    A package in ``workdir/tools`` is installed first. With *handshake*, the limit counts from
    when that file has been written; with *terminated_in_cleanup*, SIGTERM arrives while the
    completion's processes are being killed; with *terminal*, the process has one, and what
    was written to it is returned too.
    """
    from agnette.agm.cli import app
    from agnette.core.process import killing_descendants
    from tests._package_helpers import install_directory

    _prepare(workdir, limit, environment)
    if (workdir / "tools").is_dir():
        home = Path(os.environ["HOME"])
        install_directory(workdir / "tools", home=home, env=dict(os.environ))
    if handshake is not None:
        _count_the_limit_from(workdir / handshake, limit)
    if terminated_in_cleanup:
        _terminate_in_cleanup()
    screen = _take_a_terminal() if terminal else None
    with killing_descendants(), _Captured(workdir) as captured:
        shell = ZshComplete(get_command(app), {}, "agm", "_AGM_COMPLETE")
        status: object = None
        values: list[list[str]] = []
        try:
            for args, incomplete in queries:
                items = shell.get_completions(args, incomplete)
                values.append([cast(str, item.value) for item in items])
        except SystemExit as ended:
            status = ended.code
    return {
        "status": status,
        "values": values,
        "output": captured.output,
        "survivors": captured.survivors,
        "terminal": "" if screen is None else _written(screen),
    }


def _prepare(workdir: Path, limit: float, environment: Mapping[str, str]) -> None:
    import agnette.agl.completion

    agnette.agl.completion.TIME_LIMIT = limit
    os.environ.update(environment)
    os.chdir(workdir)


class _Captured:
    """Collect all output of the block and, on leaving, the recorded processes still alive."""

    def __init__(self, workdir: Path) -> None:
        self._workdir = workdir
        self.output = ""
        self.survivors: list[int] = []

    def __enter__(self) -> _Captured:
        self._saved = os.dup(1), os.dup(2)
        # Beside no file a completion could list.
        self._log = tempfile.TemporaryFile()
        os.dup2(self._log.fileno(), 1)
        os.dup2(self._log.fileno(), 2)
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.survivors = [pid for pid in _recorded_pids(self._workdir) if _alive(pid)]
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(self._saved[0], 1)
        os.dup2(self._saved[1], 2)
        self._log.seek(0)
        self.output = self._log.read().decode(errors="replace")
        self._log.close()


def _count_the_limit_from(marker: Path, limit: float) -> None:
    """Wait for *marker* before the wait that the limit bounds, so machine speed cannot matter."""
    from agnette.agl.runtime import processes
    from agnette.agl.runtime.processes import ProcessHost

    settle = ProcessHost.settle_any
    passed = 0.0
    setattr(processes, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + passed))

    def settle_once_written(host: ProcessHost, ids: Any, deadline: float | None = None) -> Any:
        if deadline is None:
            return settle(host, ids, deadline)
        nonlocal passed
        given_up = time.monotonic() + DEADLOCK_TIMEOUT
        while not (marker.exists() and marker.read_text().endswith("\n")):
            if time.monotonic() >= given_up:
                raise TimeoutError(f"completion did not reach {marker}")
            time.sleep(0.01)
        passed += limit + 1
        return settle(host, ids, deadline)

    setattr(ProcessHost, "settle_any", settle_once_written)


def _terminate_in_cleanup() -> None:
    from agnette.core import process

    listing = process._own_children
    caller = os.getpid()

    def terminated_once() -> list[int]:
        # The patch is inherited by the supervisor but also remains in its caller.
        if os.getpid() != caller:
            process._own_children = listing
            os.kill(os.getpid(), signal.SIGTERM)
        return listing()

    process._own_children = terminated_once


def _take_a_terminal() -> int:
    """Make a new terminal this session's controlling one; return its other end."""
    # Only a session leader without a terminal can take one.
    if os.getsid(0) != os.getpid():
        os.setsid()
    screen, line = os.openpty()
    os.close(os.open(os.ttyname(line), os.O_RDWR))
    os.close(os.open("/dev/tty", os.O_RDWR))
    os.set_blocking(screen, False)
    return screen


def _written(screen: int) -> str:
    try:
        return os.read(screen, 4096).decode(errors="replace")
    except BlockingIOError:
        return ""


def _recorded_pids(workdir: Path) -> list[int]:
    return [int(path.read_text()) for path in workdir.glob("*.pid")]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def shell_answers(
    tmp_path: Path,
    queries: Sequence[tuple[list[str], str]],
    *,
    files: Mapping[str, str],
    limit: float = AMPLE_LIMIT,
    environment: Mapping[str, str] | None = None,
    handshake: str | None = None,
    terminated_in_cleanup: bool = False,
    terminal: bool = False,
) -> list[list[str]]:
    """Complete each of *queries* beside *files*; Tab must print and leave nothing."""
    result = run_callable(
        _complete_in_process,
        tmp_path,
        {
            "queries": list(queries),
            "limit": limit,
            "environment": lay_out(tmp_path, files, environment or {}),
            "handshake": handshake,
            "terminated_in_cleanup": terminated_in_cleanup,
            "terminal": terminal,
        },
    )
    assert result.value["output"] == ""
    assert result.value["terminal"] == ""
    assert result.value["survivors"] == []
    assert result.value["status"] == (128 + signal.SIGTERM if terminated_in_cleanup else None)
    return cast("list[list[str]]", result.value["values"])


def lay_out(
    tmp_path: Path, files: Mapping[str, str], environment: Mapping[str, str]
) -> dict[str, str]:
    """Write *files* and make a home; return *environment* using it."""
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return {"HOME": str(home), **environment}


def values_here(args: list[str], incomplete: str) -> list[str]:
    """Complete as :func:`answers` does, from the working directory and environment as set."""
    arguments = {
        "queries": [(args, incomplete)],
        "limit": AMPLE_LIMIT,
        "environment": dict(os.environ),
        "handshake": None,
        "terminated_in_cleanup": False,
        "terminal": False,
    }
    result = run_callable(_complete_in_process, Path.cwd(), arguments).value
    assert (result["output"], result["status"]) == ("", None)
    return cast("list[str]", result["values"][0])


def complete_branch(tmp_path: Path, source: str, incomplete: str = "", **options: Any) -> list[str]:
    """Complete ``--branch`` of the program *source*."""
    files = {"prog.agl": source, **options.pop("files", {})}
    return shell_answers(
        tmp_path, [(["exec", "prog.agl", "--branch"], incomplete)], files=files, **options
    )[0]
