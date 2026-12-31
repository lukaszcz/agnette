"""Commands run as processes of their own over one compiler cache, and the files they leave."""

from __future__ import annotations

import importlib
import os
import time
from collections.abc import Iterable
from pathlib import Path

from agnette.agl import artifact_storage
from agnette.agm.commands import exec as exec_command
from agnette.core import code_fingerprint
from tests._exec_helpers import exec_args_no_trace
from tests.agl.isolated_runner import run_callable

DAY = 24 * 60 * 60


def become_new_process(workdir: Path) -> None:
    """Give this process, made by the isolated runner, a new process's state and *workdir*'s cache.

    The launcher it was forked from may have identified the running code and started its one
    clean-up of the cache already.
    """
    importlib.reload(code_fingerprint)
    importlib.reload(artifact_storage)
    os.environ["XDG_CACHE_HOME"] = str(workdir / "cache")


def exec_with_cache(workdir: Path, program: str) -> None:
    """Run ``agm exec`` on *program* of *workdir* with its cache; let the cache's clean-up end.

    To be called in a process of the isolated runner.
    """
    become_new_process(workdir)
    exec_command.run(exec_args_no_trace(workdir / program))
    artifact_storage.finish_prune()


def exec_output(workdir: Path, program: str) -> str:
    """What ``agm exec`` on *program* of *workdir* prints, run in a process of its own."""
    return run_callable(exec_with_cache, workdir, {"program": program}).stdout


def cache_directory(workdir: Path) -> Path:
    """The directory in the cache of *workdir* that holds what the compiler keeps."""
    return workdir / "cache" / "agm" / "agl"


def cache_files(workdir: Path) -> set[Path]:
    """Every file the compiler keeps in the cache of *workdir*."""
    return {path for path in cache_directory(workdir).iterdir() if path.is_file()}


def file_versions(workdir: Path) -> dict[Path, tuple[int, int]]:
    """The identity and modification time of every file the compiler keeps for *workdir*."""
    return {
        path: (status.st_ino, status.st_mtime_ns)
        for path in cache_files(workdir)
        for status in (path.stat(),)
    }


def age(paths: Iterable[Path], seconds: float) -> None:
    """Make *paths* look last used *seconds* ago."""
    moment = time.time() - seconds
    for path in paths:
        os.utime(path, (moment, moment))
