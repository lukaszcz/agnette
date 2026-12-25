"""`std/ps` outcomes that a program cannot provoke."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
from unittest import mock

from agnette.agl import PipelineDriver
from agnette.agl.runtime.transfer import ImageTransfer, TransferError
from tests._agl_helpers import agl_roots, run_inline_code
from tests.agl.isolated_runner import run_callable

_PROGRAM = """\
import std/ps
import std/ps::{ProcessExitError}

program def main() -> unit =
  try
    print ps::wait(ps::fork(fn() => 1))
  catch ProcessExitError as e =>
    print "exit %{e.exit-code} signal %{e.signal}"
"""


def _run_with_untransferable_result(workdir: Path) -> bool:
    runtime = PipelineDriver(get_sandbox_context=None, resolve_agent_spec=None)
    with mock.patch.object(ImageTransfer, "dumps", side_effect=TransferError("untransferable")):
        return run_inline_code(runtime, _PROGRAM, roots=agl_roots(workdir)).ok


def test_a_result_the_child_cannot_transfer_makes_wait_raise_an_exit_error_without_code(
    tmp_path: Path,
) -> None:
    run = run_callable(_run_with_untransferable_result, tmp_path)

    assert run.value
    assert run.stdout == "exit Option::None signal Option::None\n"


_FAILING = """\
import std/ps
import std/os

exception Oops extends Exception
  code: int

instance Show[Oops]
  def show(self) = "oops %{self.code}"

exception Quitting extends Exception

instance Show[Quitting]
  def show(self) =
    os::exit(0)
    "never"

def failing() -> int = raise Oops(message = "raw secret", code = 1)

def quitting() -> int = raise Quitting(message = "raw secret")

program def main() -> unit =
  let first = ps::fork(failing)
  let second = ps::fork(quitting)
  print("forked")
"""


def _run_with_failing_children(workdir: Path) -> list[str]:
    runtime = PipelineDriver(get_sandbox_context=None, resolve_agent_spec=None)
    trace = workdir / "trace.jsonl"
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        assert run_inline_code(runtime, _FAILING, roots=agl_roots(workdir), trace_file=trace).ok
    return [stderr.getvalue(), trace.read_text()]


def test_an_unconsumed_child_failure_is_reported_by_its_show(tmp_path: Path) -> None:
    run = run_callable(_run_with_failing_children, tmp_path)

    for report in run.value:
        assert "oops 1" in report
        assert "<Quitting>" in report
        assert "raw secret" not in report
