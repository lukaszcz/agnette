"""List the case labels of a test file with ``agm test --list``, on a clock its companions move."""

from __future__ import annotations

import contextlib
import io
import mmap
import os
import shlex
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

import agnette.agm.cli as cli
from tests._agl_helpers import write_sandbox_home
from tests._timeouts import DEADLOCK_TIMEOUT
from tests.agl.isolated_runner import run_callable

_CLOCK_VARIABLE = "CASE_LABEL_TEST_CLOCK"


@dataclass(frozen=True)
class Listing:
    code: int
    out: str
    err: str

    @property
    def labels(self) -> dict[str, tuple[str, ...]]:
        """The labels of the listed cases of each test function."""
        labels: dict[str, tuple[str, ...]] = {}
        for line in self.out.splitlines():
            test, _, label = shlex.split(line)[0].partition("[")
            function = test.rpartition("::")[2]
            labels[function] = (*labels.get(function, ()), label.removesuffix("]"))
        return labels


def _shared_clock() -> memoryview[float]:
    """The seconds passed at once so far, shared by every process of a listing."""
    with Path(os.environ[_CLOCK_VARIABLE]).open("r+b") as clock:
        return memoryview(mmap.mmap(clock.fileno(), 0)).cast("d")


def pass_time(seconds: float) -> None:
    """Let *seconds* pass at once, from a companion."""
    _shared_clock()[0] += seconds


def pass_time_here(seconds: float) -> None:
    """Let *seconds* pass at once, from a companion, for its process alone."""
    monotonic = time.monotonic
    setattr(time, "monotonic", lambda: monotonic() + seconds)


def _list(workdir: Path) -> list[object]:
    os.chdir(workdir)
    write_sandbox_home(workdir / "home")
    clock = workdir / "clock"
    clock.write_bytes(bytes(8))
    out, err = io.StringIO(), io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(workdir / "home"))
        patch.setenv(_CLOCK_VARIABLE, str(clock))
        passed, monotonic = _shared_clock(), time.monotonic
        patch.setattr(time, "monotonic", lambda: monotonic() + passed[0])
        patch.setattr(
            sys, "argv", ["agm", "test", "--list", "--timeout", str(DEADLOCK_TIMEOUT), "suite.agl"]
        )
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with pytest.raises(SystemExit) as exited:
                cli.main()
    return [exited.value.code, out.getvalue(), err.getvalue()]


def list_cases(workdir: Path, source: str, **companions: tuple[str, str]) -> Listing:
    """List ``suite.agl`` holding *source*, beside modules of (AgL, Python) *companions*.

    Each label may take `DEADLOCK_TIMEOUT` seconds. Asserts that showing them
    writes nothing to standard output.
    """
    (workdir / "suite.agl").write_text(source)
    for name, (module, companion) in companions.items():
        (workdir / f"{name}.agl").write_text(module)
        (workdir / f"{name}.py").write_text(companion)
    result = run_callable(_list, workdir, {})
    assert result.stdout == ""
    code, out, err = result.value
    return Listing(code, out, err)
