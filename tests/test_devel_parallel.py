"""Parallel workers of the ``devel`` package: ``devel/parallel``.

Workers are forked processes, so what they observe lands in files of ``tmp_path/log``, and
``std/ps::fork`` needs a single-threaded process, so each program runs in the isolated runner.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests._devel_helpers import run_devel_program
from tests._git_helpers import git_lines, git_output, init_repo
from tests.agl.isolated_runner import run_callable

_IMPORTS = ("devel/parallel", "std/fs", "std/os", "std/time")

# A worker whose bracket is observable in `events`, running `work`.
_TRACED_WORKER = """
var events: array[text] = []
let worker = parallel::Worker(
  acquire = fn(n: int) => (events.push("acquire %{n}"); n),
  work = WORK,
  release = fn(n: int) => events.push("release %{n}"),
)
"""


def _run_program(workdir: Path, body: str) -> None:
    """Run *body* in ``workdir/repo``, called in the isolated process."""
    with pytest.MonkeyPatch.context() as patch:
        run_devel_program(body, workdir / "repo", patch, imports=_IMPORTS)


def _run(tmp_path: Path, body: str) -> list[str]:
    """Run *body* with a ``log`` directory for its workers; return the lines it printed."""
    (tmp_path / "repo").mkdir(exist_ok=True)
    (tmp_path / "log").mkdir()
    body = f'let log = "{tmp_path / "log"}"\n{body.strip()}'
    return run_callable(_run_program, tmp_path, {"body": body}).stdout.splitlines()


def test_map_runs_jobs_concurrently_and_keeps_their_order(tmp_path: Path) -> None:
    # The first two jobs each wait for the other to start; the first then outlasts the second.
    body = """
print(parallel::map(
  2,
  fn(n: int) => (
    fs::write("%{log}/at-%{n}", "");
    if n < 3 => (do time::sleep(0.01) until fs::exists("%{log}/at-%{3 - n}"));
    if n == 1 => (do time::sleep(0.01) until fs::exists("%{log}/done-2"));
    fs::write("%{log}/done-%{n}", "");
    n * 10
  ),
  [1, 2, 3],
))
"""

    assert _run(tmp_path, body) == ["[10, 20, 30]"]


def test_map_runs_at_most_limit_jobs_at_once(tmp_path: Path) -> None:
    body = """
print(parallel::map(
  2,
  fn(n: int) => (
    fs::write("%{log}/active-%{n}", "");
    let active = fs::glob("active-*", log).size();
    time::sleep(0.05);
    fs::remove("%{log}/active-%{n}");
    active
  ),
  [1, 2, 3, 4, 5],
))
"""

    (line,) = _run(tmp_path, body)

    peaks = json.loads(line)
    assert len(peaks) == 5
    assert max(peaks) <= 2


def test_schedule_offers_jobs_as_results_arrive_and_folds_them_into_the_state(
    tmp_path: Path,
) -> None:
    # Job 3 depends on the results of jobs 1 and 2.
    body = """
print(parallel::schedule(
  2,
  parallel::worker(fn(n: int) => n * 10),
  [],
  next = fn(results: array[int], running: array[int]) =>
    (if results.size() < 2 => [1, 2] else => [3]).select(fn(n: int) =>
      not (running.contains(n) or results.contains(n * 10))),
  collect = fn(results: array[int], n: int, result: int) => results.concat([result]),
))
"""

    (line,) = _run(tmp_path, body)

    results = json.loads(line)
    assert sorted(results[:2]) == [10, 20]
    assert results[2:] == [30]


def test_a_job_is_acquired_collected_and_released_in_the_caller(tmp_path: Path) -> None:
    body = (
        _TRACED_WORKER.replace("WORK", 'fn(n: int) => fs::write("%{log}/worked-%{n}", "")')
        + """
let collected = parallel::schedule(
  1,
  worker,
  0,
  next = fn(collected: int, running: array[int]) => [1, 2].drop(collected),
  collect = fn(collected: int, n: int, _: unit) => (events.push("collect %{n}"); collected + 1),
)
print(collected)
print(events)
"""
    )

    count, events = _run(tmp_path, body)

    assert count == "2"
    assert json.loads(events) == [
        f"{event} {n}" for n in (1, 2) for event in ("acquire", "collect", "release")
    ]
    assert sorted(path.name for path in (tmp_path / "log").iterdir()) == ["worked-1", "worked-2"]


@pytest.mark.parametrize(
    ("work", "collect"),
    [
        pytest.param(
            'if n == 1 => raise Abort(message = "boom") else => time::sleep(60)',
            "collected + 1",
            id="worker",
        ),
        pytest.param(
            "if n == 2 => time::sleep(60)",
            'if n == 1 => raise Abort(message = "boom") else => collected',
            id="collect",
        ),
    ],
)
def test_the_first_failure_stops_the_other_workers_and_releases_every_job(
    tmp_path: Path, work: str, collect: str
) -> None:
    body = (
        _TRACED_WORKER.replace("WORK", f"fn(n: int) => ({work})")
        + f"""
try
  let _ = parallel::schedule(
    2,
    worker,
    0,
    next = fn(collected: int, running: array[int]) =>
      [1, 2].select(fn(n: int) => not running.contains(n)),
    collect = fn(collected: int, n: int, _: unit) => ({collect}),
  )
catch Abort as e =>
  print(e.message)
print(events)
"""
    )

    message, events = _run(tmp_path, body)

    assert message == "boom"
    assert sorted(json.loads(events)) == ["acquire 1", "acquire 2", "release 1", "release 2"]


def test_a_non_positive_limit_is_rejected_before_any_job_is_offered(tmp_path: Path) -> None:
    body = """
try
  let _ = parallel::schedule(
    0,
    parallel::worker(fn(n: int) => n),
    0,
    next = fn(count: int, running: array[int]) => (print("offered"); [1]),
    collect = fn(count: int, n: int, result: int) => count + 1,
  )
catch RangeError =>
  print("rejected")
"""

    assert _run(tmp_path, body) == ["rejected"]


def test_worktree_workers_run_on_branches_of_their_own_and_leave_only_unmerged_ones(
    tmp_path: Path, env: dict[str, str]
) -> None:
    repo = init_repo(tmp_path / "repo", env)
    body = """
let main-dir = os::cwd()
let worker = parallel::in-worktrees("job", fn(name: text) => (
  fs::write("%{name}.txt", name);
  git::add(["%{name}.txt"]);
  let _ = git::commit("add %{name}");
  os::cwd() != main-dir and git::branch::current() != Some("main")
))
print(parallel::schedule(
  2,
  worker,
  [],
  next = fn(isolated: array[bool], running: array[parallel::Checkout[text]]) =>
    ["merged", "kept"].drop(isolated.size() + running.size()),
  collect = fn(isolated: array[bool], checkout: parallel::Checkout[text], result: bool) => (
    if checkout.job == "merged" => (let _ = git::merge(checkout.branch));
    isolated.concat([result])
  ),
))
"""

    assert _run(tmp_path, body)[-1] == "[true, true]"

    assert git_output(repo, ["ls-tree", "--name-only", "HEAD", "merged.txt"], env) == "merged.txt"
    assert len(git_lines(repo, ["worktree", "list"], env)) == 1
    branches = git_lines(repo, ["for-each-ref", "--format=%(refname:short)", "refs/heads"], env)
    (kept,) = [branch for branch in branches if branch != "main"]
    assert git_output(repo, ["ls-tree", "--name-only", kept, "kept.txt"], env) == "kept.txt"
