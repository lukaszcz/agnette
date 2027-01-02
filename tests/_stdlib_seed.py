"""The compiled standard library, built once per run and copied into each worker's cache.

The controller starts :func:`start` while it creates the workers; a worker, and each of the run's
zygotes, takes its copy in :func:`plant`, before it preloads the library from it. Run as a module,
this compiles the library.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]

# Names the seed a zygote plants in its own cache.
ENVIRONMENT_KEY = "_AGM_TEST_STDLIB_SEED"


def _gate(seed: Path) -> Path:
    """The file locked until *seed* is complete."""
    return seed.with_suffix(".lock")


def start(seed: Path) -> Callable[[], None]:
    """Start compiling the library into the cache directory *seed*; return what ends that."""
    seed.mkdir()
    with _gate(seed).open("wb") as gate:
        # The process holds the lock through the descriptor it inherits, until it ends.
        fcntl.flock(gate, fcntl.LOCK_EX)
        process = subprocess.Popen(
            [sys.executable, "-m", __name__],
            cwd=_REPO_ROOT,
            env={**os.environ, "XDG_CACHE_HOME": str(seed)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            pass_fds=(gate.fileno(),),
        )

    def end() -> None:
        process.kill()
        process.wait()

    return end


def plant(seed: Path, cache: Path) -> None:
    """Copy *seed*, once it is complete, into the cache directory *cache*.

    A failed compilation leaves it incomplete; the worker then compiles the rest itself.
    """
    with _gate(seed).open("rb") as gate:
        fcntl.flock(gate, fcntl.LOCK_SH)
    shutil.copytree(seed, cache, dirs_exist_ok=True)


def plant_in_server() -> None:
    """Plant the seed this zygote was started with, if any, in its cache."""
    seed = os.environ.pop(ENVIRONMENT_KEY, None)
    if seed is not None:
        plant(Path(seed), Path(os.environ["XDG_CACHE_HOME"]))


if __name__ == "__main__":
    from agnette.agl.self_validation import set_self_validation_enabled
    from tests import _zygote

    set_self_validation_enabled(True)
    _zygote.preload_stdlib()
