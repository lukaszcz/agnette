"""The compiler cache on disk stays bounded without disturbing the commands using it."""

from __future__ import annotations

import os
import signal
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver, artifact_storage
from agnette.agm.commands import exec as exec_command
from tests import _zygote
from tests._agl_helpers import agl_roots
from tests._compiler_cache_helpers import (
    DAY,
    age,
    become_new_process,
    cache_directory,
    cache_files,
    exec_output,
    exec_with_cache,
    file_versions,
)
from tests._exec_helpers import exec_args_no_trace
from tests._signal_helpers import signal_handler
from tests._timeouts import DEADLOCK_TIMEOUT
from tests.agl.isolated_runner import run_callable

_OLD = 60 * DAY


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    """Programs with a library of their own each, and no cache yet."""
    for name in ("shared", "first", "second", "third"):
        (tmp_path / f"{name}-lib.agl").write_text(f'def value() -> text = "{name}"\n')
        (tmp_path / f"{name}.agl").write_text(
            f"import {name}-lib::*\nprogram def main() -> unit = print(value())\n"
        )
    return tmp_path


@pytest.fixture
def used_cache(workdir: Path) -> Path:
    """The programs, with a cache that holds the files every program uses."""
    assert exec_output(workdir, "shared.agl") == "shared\n"
    return workdir


def _run(workdir: Path, name: str) -> set[Path]:
    """Run program *name* in a new process; return the files it added to the cache."""
    before = cache_files(workdir)
    assert exec_output(workdir, f"{name}.agl") == f"{name}\n"
    return cache_files(workdir) - before


def test_files_no_command_used_for_long_are_deleted(used_cache: Path) -> None:
    used = _run(used_cache, "first")
    unused = _run(used_cache, "second")
    assert used and unused
    age(cache_files(used_cache), _OLD)
    aged = file_versions(used_cache)
    _run(used_cache, "first")
    refreshed = {
        path for path, version in file_versions(used_cache).items() if aged[path] != version
    }
    assert refreshed & used

    _run(used_cache, "third")

    assert not unused & cache_files(used_cache)
    assert refreshed <= cache_files(used_cache)


def test_a_command_reusing_recent_files_writes_nothing(used_cache: Path) -> None:
    _run(used_cache, "first")
    age(cache_files(used_cache), 60)
    before = file_versions(used_cache)

    _run(used_cache, "first")

    assert file_versions(used_cache) == before


def test_an_oversized_cache_loses_the_files_unused_longest(used_cache: Path) -> None:
    oldest = _run(used_cache, "first")
    newest = _run(used_cache, "second")
    # Sparse, so they take no space: far more than any reasonable limit.
    for path in oldest:
        os.truncate(path, 1 << 40)
    age(cache_files(used_cache), 3 * DAY)
    age(newest, 2 * DAY)

    _run(used_cache, "third")

    remaining = cache_files(used_cache)
    assert not oldest & remaining
    assert newest <= remaining
    assert sum(path.stat().st_size for path in remaining) < 1 << 30


def test_files_left_by_a_killed_command_are_deleted(used_cache: Path) -> None:
    _run(used_cache, "first")
    orphan = cache_directory(used_cache) / "tmpabcd1234"
    orphan.write_bytes(b"incomplete")
    age(cache_files(used_cache), _OLD)

    _run(used_cache, "second")

    assert not orphan.exists()


def test_a_command_soon_after_a_clean_up_deletes_nothing(used_cache: Path) -> None:
    unused = _run(used_cache, "first")
    age(unused, _OLD)

    _run(used_cache, "second")

    assert unused <= cache_files(used_cache)


def test_what_cannot_be_deleted_does_not_stop_the_clean_up(used_cache: Path) -> None:
    unused = _run(used_cache, "first")
    undeletable = cache_directory(used_cache) / "directory"
    undeletable.mkdir()
    age(cache_files(used_cache), _OLD)
    age([undeletable], 2 * _OLD)

    _run(used_cache, "second")

    assert undeletable.exists()
    assert not unused & cache_files(used_cache)


def _wait(event: threading.Event) -> None:
    assert event.wait(DEADLOCK_TIMEOUT)


def _on_cache_scan(workdir: Path, action: Callable[[], None]) -> None:
    """Do *action* before every listing of the cache directory by this process."""
    scandir = os.scandir

    def scan(path: str | os.PathLike[str] = ".") -> object:
        if Path(path) == cache_directory(workdir):
            action()
        return scandir(path)

    os.scandir = scan


def _exec_with_unreadable_directory(workdir: Path, program: str) -> None:
    def fail() -> None:
        raise OSError("storage went away")

    _on_cache_scan(workdir, fail)
    exec_with_cache(workdir, program)


def test_a_clean_up_that_failed_is_retried_by_the_next_command(workdir: Path) -> None:
    for name in ("first", "second"):
        before = cache_files(workdir) if name == "second" else set()
        run = run_callable(_exec_with_unreadable_directory, workdir, {"program": f"{name}.agl"})
        assert run.stdout == f"{name}\n"
    unused = cache_files(workdir) - before
    assert unused
    age(unused, _OLD)

    _run(workdir, "third")

    assert not unused & cache_files(workdir)


def _exec_during_a_stalled_clean_up(workdir: Path, program: str) -> bool:
    """Run *program* while the clean-up waits; return whether the command ended first."""
    started, release = threading.Event(), threading.Event()
    released: list[bool] = []

    def stall() -> None:
        started.set()
        released.append(release.wait(DEADLOCK_TIMEOUT))

    become_new_process(workdir)
    _on_cache_scan(workdir, stall)
    exec_command.run(exec_args_no_trace(workdir / program))
    assert started.wait(DEADLOCK_TIMEOUT)
    release.set()
    artifact_storage.finish_prune()
    return released == [True]


def test_a_command_does_not_wait_for_the_clean_up(workdir: Path) -> None:
    run = run_callable(_exec_during_a_stalled_clean_up, workdir, {"program": "first.agl"})

    assert run.stdout == "first\n"
    assert run.value


def _signals_held_by_the_clean_up(workdir: Path, program: str) -> list[list[int]]:
    masks: list[list[int]] = []
    _on_cache_scan(
        workdir, lambda: masks.append(sorted(signal.pthread_sigmask(signal.SIG_BLOCK, [])))
    )
    with (
        signal_handler(signal.SIGQUIT, signal.SIG_DFL),
        signal_handler(signal.SIGTERM, lambda number, frame: None),
        signal_handler(signal.SIGUSR1, lambda number, frame: None),
    ):
        exec_with_cache(workdir, program)
    return masks


def test_the_clean_up_takes_no_signal_the_command_handles(workdir: Path) -> None:
    """A signal it took would run a handler in the main thread even where that holds them."""
    run = run_callable(_signals_held_by_the_clean_up, workdir, {"program": "first.agl"})

    assert run.value
    for held in run.value:
        assert {signal.SIGINT, signal.SIGTERM, signal.SIGUSR1} <= set(held)
        # A default disposition runs no Python code, so the clean-up need not hold it.
        assert signal.SIGQUIT not in held


def _run_without_threads(workdir: Path, program: str) -> None:
    def refuse(_thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    become_new_process(workdir)
    threading.Thread.start = refuse
    path = workdir / program
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = driver.run(path.read_text(), entry_path=path, roots=agl_roots(workdir))
    assert result.ok, result.diagnostics
    # A fork does not wait for a clean-up that never started.
    artifact_storage.finish_prune()


def test_a_program_that_cannot_start_a_clean_up_still_fills_the_cache(workdir: Path) -> None:
    run = run_callable(_run_without_threads, workdir, {"program": "first.agl"})

    assert run.stdout == "first\n"
    assert cache_files(workdir)


class TestCompilerFingerprint:
    """Artifacts are invalidated by any change to a compiler source, without reading it."""

    @pytest.fixture
    def source(self, tmp_path: Path) -> Path:
        path = tmp_path / "module.py"
        path.write_text("x = 1\n", encoding="utf-8")
        age([path], DAY)
        return path

    def test_is_stable_for_unchanged_sources(self, source: Path) -> None:
        assert artifact_storage.fingerprint([source]) == artifact_storage.fingerprint([source])

    def test_changes_when_a_source_is_edited(self, source: Path) -> None:
        before = artifact_storage.fingerprint([source])
        source.write_text("x = 2\n", encoding="utf-8")

        assert artifact_storage.fingerprint([source]) != before

    def test_changes_when_a_source_is_touched(self, source: Path) -> None:
        before = artifact_storage.fingerprint([source])
        age([source], 0)

        assert artifact_storage.fingerprint([source]) != before

    def test_changes_when_a_source_moves(self, source: Path) -> None:
        before = artifact_storage.fingerprint([source])
        moved = source.rename(source.with_name("other.py"))

        assert artifact_storage.fingerprint([moved]) != before


def _threads_left_by_preloading(workdir: Path) -> int:
    become_new_process(workdir)
    # The clean-up the preload's cache writes start ends only once it is waited for.
    awaited = threading.Event()
    finish_prune = artifact_storage.finish_prune

    def wait_for_it() -> None:
        awaited.set()
        finish_prune()

    artifact_storage.finish_prune = wait_for_it
    _on_cache_scan(workdir, lambda: _wait(awaited))
    before = threading.active_count()
    _zygote.preload_stdlib()
    assert cache_files(workdir)
    return threading.active_count() - before


def test_preloading_for_forks_leaves_no_clean_up_running(tmp_path: Path) -> None:
    assert run_callable(_threads_left_by_preloading, tmp_path).value == 0
