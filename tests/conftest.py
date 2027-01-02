"""Shared test fixtures."""

from __future__ import annotations

import atexit
import dataclasses
import gc
import inspect
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest
from xdist.workermanage import WorkerController

from agnette.agent.runner import PromptRunResult
from agnette.agl.self_validation import self_validation_enabled, set_self_validation_enabled
from agnette.core import dry_run, process
from agnette.core.process import CapturedOutput
from agnette.packages import python_deps
from agnette.packages.store import PackageStore
from tests import (
    _agm_zygote,
    _command_coverage,
    _coverage_metadata,
    _coverage_reports,
    _durations,
    _isolation,
    _stdlib_seed,
    _zygote,
)
from tests._coverage_signals import make_coverage_signal_safe
from tests._exec_helpers import write_home_config
from tests._package_helpers import PythonInstaller
from tests.agl import isolated_runner, shared_modules

_GC_THRESHOLDS = pytest.StashKey[tuple[int, int, int]]()
_GC_COLLECTIONS = pytest.StashKey[int]()
_COVERAGE_METADATA = pytest.StashKey[Path]()
_STDLIB_SNAPSHOT = pytest.StashKey[Path]()
_STDLIB_SEED = pytest.StashKey[Path]()
_ZYGOTES = pytest.StashKey[dict[str, tuple[str, int]]]()
_TEMP_ROOT = pytest.StashKey[Path]()

# Enable the optional invariant self-checks — match-compilation self-checks, IR
# structural validation, and completion's re-raising of the failures it would
# degrade — for the whole test suite.  They are disabled in
# normal execution (zero production cost); turning them on here makes every case
# compiled and every program lowered anywhere in the suite double as an invariant
# oracle.  Individual tests may disable them to exercise the production path (see
# the ``self_validation_disabled`` fixture).
set_self_validation_enabled(True)


def _detach_from_controlling_terminal() -> None:
    """Put this process in a new session so it has no controlling terminal.

    Tests spawn many external processes — interactive shells through the
    workspace-shell wrapper (``bash -i`` / ``zsh -i``), the fake ``tmux`` shell
    script, runner/selector scripts, ``git``.  Each of these opens ``/dev/tty``
    on startup.  When the suite runs in a real terminal and one of those
    processes reads the controlling terminal while *not* in the foreground
    process group, the kernel raises ``SIGTTIN`` and suspends the whole
    ``just check`` job — the intermittent ``zsh: suspended (tty input)`` hang.

    ``os.setsid`` drops the controlling terminal entirely, so ``/dev/tty`` opens
    fail with ``ENXIO`` (exactly as under CI / an agent harness) and ``SIGTTIN``
    can never fire.  This makes the suite behave identically regardless of how
    it is launched and removes a whole class of concurrency-sensitive hangs.

    ``setsid`` fails for a process-group leader; the project always runs tests
    via ``uv run`` (so pytest is a child, never the leader), but we degrade
    gracefully if that ever changes.
    """
    try:
        os.setsid()
    except OSError:
        # Already a session/group leader — leave the disposition unchanged.
        return


def pytest_configure(config: pytest.Config) -> None:
    """Detach test-running processes from the controlling terminal.

    Runs once per process.  Under ``-n auto`` only the xdist *workers* execute
    tests, so the controller stays attached (it owns terminal reporting); each
    worker detaches.  Without xdist the single process runs tests and detaches.

    Also registers the per-test cost accounting and the e2e command-coverage
    gate as plugins in their own right. As conftest hooks they would miss
    session-scoped fixture setup, whose hooks run for the session node, above
    this directory; and both declare ``pytest_sessionfinish`` and
    ``pytest_testnodedown``, which one module cannot define twice. Registering
    them with ``-p`` would break every invocation that does not put the
    repository root on ``sys.path`` (plain ``uv run pytest``).
    """
    config.addinivalue_line("markers", "own_thread: run the test on a thread of its own")
    config.pluginmanager.register(_durations, "agm_test_cost")
    config.pluginmanager.register(_command_coverage, "agm_command_coverage")
    worker_input = getattr(config, "workerinput", {})
    if "agm_coverage_metadata" in worker_input:
        _coverage_metadata.configure(Path(worker_input["agm_coverage_metadata"]))
    _zygote.use_shared(
        {
            kind: _zygote.SharedZygote(*zygote)
            for kind, zygote in worker_input.get("agm_zygotes", {}).items()
        }
    )
    _zygote.preload_coverage(warm=False)
    # Collect cyclic compiler state at bounded test boundaries, not during allocations.
    thresholds = gc.get_threshold()
    config.stash[_GC_THRESHOLDS] = thresholds
    config.stash[_GC_COLLECTIONS] = 0
    gc.set_threshold(0)
    config.add_cleanup(lambda: gc.set_threshold(*thresholds))
    is_xdist_worker = hasattr(config, "workerinput")
    xdist_active = getattr(config.option, "dist", "no") != "no"
    if is_xdist_worker or not xdist_active:
        _detach_from_controlling_terminal()
    if is_xdist_worker:
        atexit.register(_exit_without_finalization)
    # pytest-cov has its controller before configure; start before xdist launches nodes.
    _coverage_reports.configure(config)


@pytest.hookimpl(trylast=True)
def pytest_collection_finish() -> None:
    """Spare the collected suite, a large heap that lives as long as the run, every collection."""
    gc.freeze()


@pytest.hookimpl(trylast=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Guard coverage against signal handlers once pytest-cov measures (workers start here)."""
    make_coverage_signal_safe()


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Have a worker no test failed on delete its temporary files as it ends.

    The workers do so at the same time; pytest's controller deletes an old run's files alone.
    """
    root = session.config.stash.get(_TEMP_ROOT, None)
    if hasattr(session.config, "workerinput") and root is not None and not session.testsfailed:
        atexit.register(shutil.rmtree, root, ignore_errors=True)


def _exit_without_finalization() -> None:
    """End an xdist worker without deallocating its heap object by object.

    Registered at configure, so every exit handler a test registers runs first; the
    earlier ones it skips (coverage's, logging's) have nothing left to do, since the
    worker has already sent its results and saved its coverage. The controller
    waits for each worker process to exit.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def pytest_unconfigure(config: pytest.Config) -> None:
    """Spare the xdist controller pytest's final full collections; it runs no tests."""
    if not hasattr(config, "workerinput") and getattr(config.option, "dist", "no") != "no":
        gc.freeze()


def _stdlib_snapshot(config: pytest.Config) -> Path:
    """The shipped standard library's manifest and module tree, copied once per test run.

    Tests that edit or relocate a standard library copy this snapshot, so only this
    one copy reads the shipped tree and nothing else in that tree reaches them.
    """
    if _STDLIB_SNAPSHOT not in config.stash:
        from agnette.packages.distribution import MANIFEST_NAME
        from agnette.packages.layout import MODULE_TREE_DIRNAME
        from agnette.stdlib_locator import shipped_stdlib_root

        directory = tempfile.TemporaryDirectory(prefix="agm-stdlib-snapshot-")
        config.add_cleanup(directory.cleanup)
        shipped, snapshot = shipped_stdlib_root(), Path(directory.name)
        shutil.copy2(shipped / MANIFEST_NAME, snapshot / MANIFEST_NAME)
        shutil.copytree(
            shipped / MODULE_TREE_DIRNAME,
            snapshot / MODULE_TREE_DIRNAME,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        config.stash[_STDLIB_SNAPSHOT] = snapshot
    return config.stash[_STDLIB_SNAPSHOT]


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: WorkerController) -> None:
    """Share the standard library, source and compiled, coverage's static analysis and the zygotes.

    All but the source are made once, in the background, without blocking workers.
    """
    _share_library_and_coverage(node)
    config = node.config
    if _ZYGOTES not in config.stash:
        config.stash[_ZYGOTES] = _start_zygotes(config, node.workerinput)
    node.workerinput["agm_zygotes"] = config.stash[_ZYGOTES]


def _start_zygotes(config: pytest.Config, shared: Mapping[str, str]) -> dict[str, tuple[str, int]]:
    """Start the run's zygotes over what the workers share; return each one's name and pid."""
    if os.environ.get(_zygote.DISABLE_ENV):
        return {}
    directory = tempfile.TemporaryDirectory(prefix="agm-zygotes-")
    config.add_cleanup(directory.cleanup)
    environment = {_stdlib_seed.ENVIRONMENT_KEY: shared["agm_stdlib_seed"]}
    if "agm_coverage_metadata" in shared:
        environment[_coverage_metadata.ENVIRONMENT_KEY] = shared["agm_coverage_metadata"]
    zygotes, end = _zygote.share(
        {
            _agm_zygote.KIND: _agm_zygote.COMMAND,
            isolated_runner.KIND: isolated_runner.COMMAND,
        },
        Path(directory.name),
        environment,
    )
    # Cleanups are LIFO: the zygotes end before their directory, and the seed's, goes.
    config.add_cleanup(end)
    return {kind: (zygote.name, zygote.pid) for kind, zygote in zygotes.items()}


def _share_library_and_coverage(node: WorkerController) -> None:
    """Start making what the workers share, and tell *node* where it will be."""
    config = node.config
    node.workerinput["agm_stdlib_snapshot"] = str(_stdlib_snapshot(config))
    if _STDLIB_SEED not in config.stash:
        directory = tempfile.TemporaryDirectory(prefix="agm-stdlib-seed-")
        config.add_cleanup(directory.cleanup)
        config.stash[_STDLIB_SEED] = Path(directory.name) / "cache"
        # Cleanups are LIFO: the compilation ends before its directory goes.
        config.add_cleanup(_stdlib_seed.start(config.stash[_STDLIB_SEED]))
    node.workerinput["agm_stdlib_seed"] = str(config.stash[_STDLIB_SEED])
    if os.environ.get("COVERAGE_CORE") != "sysmon" or config.getoption("no_cov", default=False):
        return
    if _COVERAGE_METADATA not in config.stash:
        directory = tempfile.TemporaryDirectory(prefix="agm-coverage-metadata-")
        config.add_cleanup(directory.cleanup)
        # Absent when pytest runs without its cache plugin.
        cache: pytest.Cache | None = getattr(config, "cache", None)
        kept = Path(directory.name) / "kept" if cache is None else cache.mkdir("agm-coverage")
        kept.mkdir(exist_ok=True)
        preparation = _coverage_metadata.Preparation(Path(directory.name), kept)
        # Pytest cleanups are LIFO: join the writer before removing its directory.
        config.add_cleanup(preparation.close)
        config.stash[_COVERAGE_METADATA] = preparation.path
    node.workerinput["agm_coverage_metadata"] = str(config.stash[_COVERAGE_METADATA])


def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> bool | None:
    """Run a test marked ``own_thread`` on a thread of its own.

    Required of a test that makes ``sys.monitoring`` callbacks fail wherever they run: by
    exhausting Python's stack under coverage, or by interrupting from one. Where a callback
    fails as an ``except`` clause ends, CPython leaves the exception being handled for the
    rest of the thread. A real signal is never raised there.
    """
    if pyfuncitem.get_closest_marker("own_thread") is None:
        return None
    test = pyfuncitem.obj
    arguments = {name: pyfuncitem.funcargs[name] for name in inspect.signature(test).parameters}
    with ThreadPoolExecutor(max_workers=1) as thread:
        thread.submit(test, **arguments).result()
    return True


@pytest.fixture(autouse=True)
def no_exception_left_handled() -> Generator[None, None, None]:
    """Fail the test that leaves an exception being handled on its thread (see ``own_thread``)."""
    yield
    assert sys.exception() is None


def pytest_runtest_setup(item: pytest.Item) -> None:
    _zygote.limit_memory()
    # Allocation pressure varies greatly between lexer cases and REPL histories.
    # Collect only at test boundaries, before cyclic compiler graphs accumulate.
    if gc.get_count()[0] < 50_000:
        return
    count = item.config.stash[_GC_COLLECTIONS] + 1
    gc.collect(2 if count == 60 else 0)
    item.config.stash[_GC_COLLECTIONS] = 0 if count == 60 else count


@pytest.fixture(scope="session", autouse=True)
def compiler_gc_policy(
    pytestconfig: pytest.Config, isolated_compiler_cache: None
) -> Generator[None, None, None]:
    """Keep compiler state for the whole session and its heap out of cyclic collection.

    A worker preloads the standard library. Parsed modules, retained artifacts and the REPL
    bootstrap image then persist across its tests (the first two are discarded when the
    session ends), so a test that needs a cold compilation, or that mutates compiled state,
    clears them itself (``clear_retained_artifacts``). The heap they add to the collected suite
    is frozen too, so compiler-heavy tests do not rescan it; a serial session unfreezes it at
    its end, and the GC thresholds are restored either way.
    """
    if hasattr(pytestconfig, "workerinput"):
        _zygote.preload_stdlib()
    gc.collect()
    gc.freeze()
    try:
        yield
    finally:
        from agnette.agl.artifact_cache import clear_retained_artifacts
        from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache

        clear_retained_artifacts()
        clear_parsed_module_cache()
        # Workers exit after this session; keep metadata frozen through shutdown.
        # In-process pytest callers must regain ordinary process GC behavior.
        if not hasattr(pytestconfig, "workerinput"):
            gc.unfreeze()
        gc.set_threshold(*pytestconfig.stash[_GC_THRESHOLDS])


@pytest.fixture(scope="session", autouse=True)
def isolated_compiler_cache(
    pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory
) -> Generator[None, None, None]:
    """Keep compiler artifacts and inherited child-process caches disposable.

    A worker's cache starts with the compiled standard library.
    """
    pytestconfig.stash[_TEMP_ROOT] = tmp_path_factory.getbasetemp()
    cache = tmp_path_factory.mktemp("compiler-cache")
    worker_input = getattr(pytestconfig, "workerinput", {})
    if "agm_stdlib_seed" in worker_input:
        _stdlib_seed.plant(Path(worker_input["agm_stdlib_seed"]), cache)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_CACHE_HOME", str(cache))
        yield


@dataclass(frozen=True, slots=True)
class ProgramGuard:
    """The stub programs every test sees on ``PATH`` unless it fakes one itself."""

    bin_dir: Path
    log: Path


_BLOCKED_PROGRAMS = ("uv", "pip", "pip3", "tmux")


@pytest.fixture(scope="session", autouse=True)
def program_guard(
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[ProgramGuard, None, None]:
    """Make every real Python installer, and the user's tmux server, unreachable.

    Stub ``uv``/``pip``/``pip3``/``tmux`` at the front of ``PATH`` log their argv and
    exit 97; the offline settings also stop ``python -m pip`` and any ``uv`` found by
    other means. The patch is this fixture's own, so a test's ``monkeypatch``
    cannot undo it; a fake a test installs is prepended later and wins.
    Subprocesses inherit all of it.
    """
    bin_dir = tmp_path_factory.mktemp("program-guard")
    log = bin_dir / "calls.log"
    log.touch()
    for name in _BLOCKED_PROGRAMS:
        stub = bin_dir / name
        stub.write_text(
            f'#!/bin/sh\necho "{name} $*" >> "{log}"\n'
            'echo "real program blocked in tests" >&2\nexit 97\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
    patch = pytest.MonkeyPatch()
    patch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    patch.setenv("UV_OFFLINE", "1")
    patch.setenv("UV_NO_CONFIG", "1")
    patch.setenv("PIP_NO_INDEX", "1")
    patch.setenv("PIP_CONFIG_FILE", os.devnull)
    try:
        yield ProgramGuard(bin_dir, log)
    finally:
        patch.undo()


@pytest.fixture
def work_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The test's temporary directory, entered as the working directory."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def fresh_python_overlay_state(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Give every test its own process-wide overlay state, releasing the locks it took."""
    held: dict[Path, int] = {}
    monkeypatch.setattr(python_deps, "_fixed", {})
    monkeypatch.setattr(python_deps, "_stale", {})
    monkeypatch.setattr(python_deps, "_held", held)
    yield
    for fd in held.values():
        os.close(fd)


@pytest.fixture(autouse=True)
def fail_on_blocked_program(program_guard: ProgramGuard) -> Generator[None, None, None]:
    """Fail a test during which a real installer or tmux was invoked and blocked."""
    before = program_guard.log.stat().st_size
    yield
    assert program_guard.log.stat().st_size <= before, (
        "test invoked a blocked program:\n" + program_guard.log.read_text(encoding="utf-8")
    )


@pytest.fixture(scope="session", autouse=True)
def shared_qualifier_modules(tmp_path_factory: pytest.TempPathFactory) -> Generator[None]:
    """Reuse immutable qualifier libraries while keeping every REPL session fresh."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(shared_modules, "directory", tmp_path_factory.mktemp("qualifier-modules"))
        yield


@pytest.fixture(scope="session", autouse=True)
def isolated_runner_session(
    pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory
) -> Generator[None, None, None]:
    """Tell the isolated runner where pytest was invoked and where its temp root is."""
    isolated_runner.bind_session(
        pytestconfig.invocation_params.dir, tmp_path_factory.getbasetemp().resolve()
    )
    yield
    isolated_runner.bind_session(None, None)


@pytest.fixture
def no_cyclic_gc() -> Generator[None, None, None]:
    """Make ownership assertions independent of cyclic collection timing.

    The garbage a test leaves is young; the boundary collection reclaims it.
    """
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


@pytest.fixture()
def self_validation_disabled() -> Generator[None, None, None]:
    """Run the body with the optional self-checks off, as in normal execution.

    The suite enables them globally; tests that pin the production path — where a
    compile or lowering is trusted without being re-verified, or a completer
    degrades a failure to no suggestions — take this fixture.
    """
    previous = self_validation_enabled()
    set_self_validation_enabled(False)
    try:
        yield
    finally:
        set_self_validation_enabled(previous)


@pytest.fixture()
def default_sigint() -> Generator[None, None, None]:
    """Ensure SIGINT uses Python's default handler for the duration of a test.

    When the test suite is launched as a background process (e.g. by a CI runner
    or agent harness, or with a trailing ``&``), the shell sets SIGINT to
    ``SIG_IGN`` and child processes — pytest-xdist workers and any subprocess
    they spawn — inherit it.  Interrupt tests must restore the default
    disposition so SIGINT is actually delivered as ``KeyboardInterrupt`` and so
    spawned ``agm`` processes reset to the default handler on ``exec`` instead of
    silently ignoring the signal.
    """

    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


@pytest.fixture()
def pass_time(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Let seconds pass at once for the timeouts of `agnette.core.process`."""
    passed = 0.0

    def advance(seconds: float) -> None:
        nonlocal passed
        passed += seconds

    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + passed, sleep=time.sleep)
    monkeypatch.setattr(process, "time", clock)
    return advance


@pytest.fixture()
def unhurried_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stretch the time a cleanup command is given, if any, past any load of the machine."""
    run = subprocess.run

    def unhurried(cmd: list[str], *, timeout: float, **kwargs: Any) -> object:
        return run(cmd, timeout=timeout * 1000, **kwargs)

    monkeypatch.setattr(subprocess, "run", unhurried)


@pytest.fixture(autouse=True)
def install_test_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep the test off real agent CLIs, the network, the host's projects and installed AgM.

    Tests that exercise the installation-prefix fallback take the
    ``installed_agm_prefix`` fixture besides.
    """
    _isolation.install_test_guards(monkeypatch, tmp_path_factory.getbasetemp())


@pytest.fixture(autouse=True)
def standard_dataclasses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo what an in-process run of the ``agm`` executable installs in ``dataclasses``."""
    for name in ("_process_class", "_add_slots"):
        monkeypatch.setattr(dataclasses, name, getattr(dataclasses, name))
    # Shadows the builtin while the code cache is installed.
    monkeypatch.setattr(dataclasses, "exec", exec, raising=False)


@pytest.fixture(autouse=True)
def reset_dry_run_state() -> Generator[None, None, None]:
    dry_run.set_enabled(False)
    yield
    dry_run.set_enabled(False)


@pytest.fixture(autouse=True)
def clear_workspace_shell_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip agm workspace-shell control variables inherited from the host.

    When the suite is run from inside an agm workspace shell, the process
    inherits ``AGM_REAL_SHELL``/``AGM_WORKSPACE_SHELL`` and friends.  Any test
    that spawns the shell wrapper with ``{**os.environ}`` would then pick up the
    host's real shell instead of the one it set up, so the wrapper would launch
    e.g. zsh in place of the requested bash.  Remove them so tests behave the
    same whether or not the suite itself runs inside a workspace shell.
    """

    for name in list(os.environ):
        if name.startswith("AGM_"):
            monkeypatch.delenv(name, raising=False)


#: The environment the suite was launched with, captured before any fixture
#: rewrites it.  Only the isolation tests read it — to prove the suite no longer
#: runs against it.
LAUNCH_ENVIRONMENT: Mapping[str, str] = MappingProxyType(dict(os.environ))

#: Git identity for every test, so committing never needs a personal
#: ``~/.gitconfig``.  ``GIT_CONFIG_NOSYSTEM`` drops the machine-wide file too.
GIT_IDENTITY: Mapping[str, str] = MappingProxyType(
    {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@test.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@test.com",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
)

#: Variables that tell AgM which project and terminal it is running inside.  A
#: suite launched from an agm workspace inherits them and would otherwise
#: resolve *that* project instead of the one the test built.
_HOST_CONTEXT_VARIABLES = ("PROJ_DIR", "REPO_DIR", "TMUX", "TMUX_PANE")


def _git_ceiling_directories(tmp_path_factory: pytest.TempPathFactory) -> str:
    """Pytest's shared temp root itself, so git discovery can never climb past it.

    A tmp root nested under, or coinciding with, a git-tracked directory (e.g. a
    sandboxed ``TMPDIR`` under the invoking user's home) would otherwise let git,
    walking upward from a test's own repository, discover that outer one instead.
    The ceiling directory itself is excluded from discovery, so it must be the
    root a test's tree hangs from, not that root's parent, or a repository at the
    root itself would still be found.
    """
    return str(tmp_path_factory.getbasetemp().resolve())


@pytest.fixture(autouse=True)
def isolate_host_environment(
    clear_workspace_shell_env: None,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run every test against its own empty home, never the developer's.

    ``HOME`` resolves the AgM home (``~/.agm``), so without this a developer who
    has run ``agm pkg install`` makes the suite read their installed package
    store and their ``config.toml`` — the suite would then pass
    or fail depending on the machine.  Point ``HOME`` (and the XDG roots git
    consults) at a per-test directory, supply git identity explicitly so an
    empty home can still commit, and drop the project/terminal variables an agm
    workspace shell exports, drop every inherited ``GIT_*`` variable (``GIT_DIR``,
    ``GIT_CONFIG_*``, ...) that would redirect or reconfigure git, and drop inherited
    proxy settings so HTTP clients can initialize before their fake transport takes over.
    Drop shell startup overrides so subprocesses cannot source the host's rc files.

    Tests that need a populated home build one and pass it explicitly, as
    ``home=`` or in an ``env`` mapping.  The home lives outside the test's own
    ``tmp_path`` so that a test inspecting that directory sees only its own
    files.
    """
    home = Path(tempfile.mkdtemp(prefix="isolated-home-", dir=tmp_path_factory.getbasetemp()))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    for name, value in GIT_IDENTITY.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", _git_ceiling_directories(tmp_path_factory))
    for name in (*_HOST_CONTEXT_VARIABLES, "BASH_ENV", "ENV", "ZDOTDIR"):
        monkeypatch.delenv(name, raising=False)
    for name in tuple(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def start_outside_any_project(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start every test in a private empty directory, never in the launching one.

    Project discovery, configuration and package-store resolution default to the
    process working directory. Launched from a checkout inside a real AgM
    project, that would make every test that resolves a context read the host
    project's configuration and package store. The directory lives outside the
    test's own ``tmp_path`` so that a test listing that directory sees only its
    own files.
    """
    monkeypatch.chdir(tempfile.mkdtemp(prefix="cwd-", dir=tmp_path_factory.getbasetemp()))


_REPO_STDLIB_ROOT = Path(__file__).resolve().parent.parent / "packages" / "stdlib"


@pytest.fixture(autouse=True)
def pin_agm_stdlib_to_repo(
    clear_workspace_shell_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin the AgL stdlib to the in-repo tree so tests never read installed files.

    ``clear_workspace_shell_env`` strips every ``AGM_*`` variable first; this
    runs afterwards and points ``AGM_STDLIB`` at ``<repo>/packages/stdlib``.  Every
    ``agm exec``/``agm repl`` invocation — in-process or as a subprocess that
    inherits the environment — then resolves the standard library from the
    current source tree, independent of whatever ``~/.agm`` happens to contain.
    """
    monkeypatch.setenv("AGM_STDLIB", str(_REPO_STDLIB_ROOT))


@pytest.fixture()
def installed_agm_prefix(monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], None]:
    """Opt out of ``detach_installed_agm_prefix`` for one test by pinning a staged prefix."""

    def pin(prefix: Path) -> None:
        monkeypatch.setattr("agnette.config.home.agm_installation_prefix", lambda: prefix)

    return pin


@pytest.fixture()
def python_installer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PythonInstaller:
    """Replace the Python installer with a recorder for AgM home ``tmp_path / "home"``."""
    recorder = PythonInstaller(home=tmp_path / "home")
    monkeypatch.setattr(process, "run_foreground", recorder.run_foreground)
    monkeypatch.setattr("agnette.core.pyenv.shutil.which", lambda _name: "/opt/tools/uv")
    return recorder


@pytest.fixture()
def env(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """Environment dict with git identity and a home of its own.

    A separate home from the one :func:`isolate_host_environment` installs, so a
    test that passes this mapping to a subprocess can inspect what AgM wrote
    under it.
    """
    e = os.environ.copy()
    e.update(GIT_IDENTITY)
    e["GIT_CEILING_DIRECTORIES"] = _git_ceiling_directories(tmp_path_factory)
    e["SHELL"] = shutil.which("bash") or "/bin/sh"
    for name in _HOST_CONTEXT_VARIABLES:
        e.pop(name, None)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    e["HOME"] = str(fake_home)
    e["XDG_CONFIG_HOME"] = str(fake_home / ".config")
    e["XDG_DATA_HOME"] = str(fake_home / ".local" / "share")
    return e


@dataclass(slots=True)
class FakeAgentTransport:
    """Records dispatched agent runs and stubs their transport result.

    Every dispatched ``(prompt, runner argv)`` pair is recorded on ``calls``, and its
    environment on ``envs``.
    Queue responses built with :meth:`success` / :meth:`failure` via
    :meth:`queue` to script what consecutive dispatches return, in order.  A
    queued callable is called when its dispatch happens and returns that
    dispatch's response, letting a test act as the agent would.  A transport
    that was never scripted answers every dispatch with a placeholder
    success; once scripted, a dispatch past the last queued response fails the
    test rather than inventing one.
    """

    calls: list[tuple[str, list[str]]] = field(default_factory=list)
    envs: list[dict[str, str]] = field(default_factory=list)
    _responses: list[object] = field(default_factory=list)
    _scripted: bool = False

    def queue(self, *responses: object) -> None:
        """Append *responses* to the FIFO consumed one-per-dispatch.

        A callable takes no arguments and returns the response, after any side effects.
        """
        self._scripted = True
        self._responses.extend(responses)

    @staticmethod
    def success(stdout: str = "ok") -> PromptRunResult:
        """Build a successful transport result carrying *stdout*."""
        return PromptRunResult(
            spawn_error=None,
            timed_out=False,
            returncode=0,
            stdout=CapturedOutput(data=stdout.encode(), truncated=False),
            stderr=CapturedOutput(data=b"", truncated=False),
            elapsed=0.0,
        )

    @staticmethod
    def codex_success(reply: str = "ok") -> PromptRunResult:
        """Build a successful Codex run whose JSONL stream completes with *reply*."""
        return FakeAgentTransport.success(
            json.dumps({"type": "thread.started", "thread_id": "thread"})
            + "\n"
            + json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": reply}}
            )
        )

    @staticmethod
    def failure(
        *,
        spawn_error: str | None = None,
        timed_out: bool = False,
        returncode: int | None = None,
        stdout: str = "",
        stderr: str = "",
        elapsed: float = 0.0,
    ) -> PromptRunResult:
        """Build a failing transport result: spawn error, timeout, or bad exit code."""
        return PromptRunResult(
            spawn_error=spawn_error,
            timed_out=timed_out,
            returncode=returncode,
            stdout=CapturedOutput(data=stdout.encode(), truncated=timed_out),
            stderr=CapturedOutput(data=stderr.encode(), truncated=timed_out),
            elapsed=elapsed,
        )

    def _next_response(self) -> object:
        if self._responses:
            response = self._responses.pop(0)
            return response() if callable(response) else response
        if self._scripted:
            raise AssertionError("agent dispatched more times than there were queued responses")
        return self.success()


@pytest.fixture()
def fake_agent_transport(monkeypatch: pytest.MonkeyPatch) -> FakeAgentTransport:
    """Stub the ``agnette.agent.runner`` prepare/run seam that every agent dispatch uses.

    Replaces ``prepare_rendered_prompt_run`` and ``run_prepared_prompt_result``
    so no real subprocess is spawned, regardless of whether the dispatch is
    driven through the ``agm exec`` CLI, ``exec_command.run``, or a bare
    ``PipelineDriver`` — all three route through the same seam. See
    :class:`FakeAgentTransport` for recording/queuing behavior.
    """
    from agnette.agent.runner import PreparedPromptRun

    transport = FakeAgentTransport()

    def prepare(
        prompt: str, *, runner: list[str], env: dict[str, str], **_: object
    ) -> PreparedPromptRun:
        transport.calls.append((prompt, runner))
        transport.envs.append(env)
        return PreparedPromptRun(env={}, argv=runner)

    monkeypatch.setattr("agnette.agent.runner.prepare_rendered_prompt_run", prepare)
    monkeypatch.setattr(
        "agnette.agent.runner.run_prepared_prompt_result",
        lambda _prepared, **_: transport._next_response(),
    )
    return transport


_TEMP_DIRECTORY_NUMBERS = itertools.count()
# Read before a fixture drops the host's ``AGM_*`` variables.
_NEUTRAL_TEMP_DIRECTORIES = os.environ.get("AGM_TEST_NEUTRAL_TMP_PATH") == "1"


@pytest.fixture
def tmp_path(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory of the test's own, named after it to help reading a failure.

    Pytest's own fixture lists every directory made so far to number the next one.

    An absolute path embedded in a message can thus supply the very word an assertion is
    looking for: ``assert "ambiguous" in message`` has passed on the strength of a
    ``..._ambiguous_module_fails0`` path component alone, with the production wording deleted.
    Setting ``AGM_TEST_NEUTRAL_TMP_PATH=1`` names directories neutrally instead, so any
    assertion resting on its own test's name fails.
    """
    name = "t" if _NEUTRAL_TEMP_DIRECTORIES else re.sub(r"\W", "_", request.node.name)[:30]
    number = next(_TEMP_DIRECTORY_NUMBERS)
    return tmp_path_factory.mktemp(f"{name}-{number}", numbered=False)


@pytest.fixture
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Return a setter for the home config file's contents; ``tmp_path`` becomes the cwd."""
    config = write_home_config(tmp_path, monkeypatch, "") / ".agm" / "config.toml"

    def write(contents: str) -> None:
        config.write_text(contents)

    return write


@pytest.fixture(scope="session")
def copy_stdlib(pytestconfig: pytest.Config) -> Callable[[Path], Path]:
    """Return a copier of the shipped standard library into a directory a test may edit.

    Copies the manifest and module tree from one snapshot shared by the whole run,
    overwriting what the directory already holds, and returns the directory.
    """
    worker_input = getattr(pytestconfig, "workerinput", {})
    snapshot = (
        Path(worker_input["agm_stdlib_snapshot"])
        if "agm_stdlib_snapshot" in worker_input
        else _stdlib_snapshot(pytestconfig)
    )
    return lambda destination: Path(shutil.copytree(snapshot, destination, dirs_exist_ok=True))


@pytest.fixture(scope="session")
def _installed_stdlib_store(tmp_path_factory: pytest.TempPathFactory) -> PackageStore:
    """A store holding the shipped ``std``, installed once per session by the real installer."""
    from agnette.packages.install import refresh_managed_stdlib
    from agnette.packages.store import global_store
    from agnette.stdlib_locator import shipped_stdlib_root

    store = global_store(home=tmp_path_factory.mktemp("std-store-home"), env={})
    with pytest.MonkeyPatch.context() as isolated:
        isolated.setenv("HOME", str(tmp_path_factory.mktemp("std-install-home")))
        isolated.chdir(tmp_path_factory.mktemp("std-install-cwd"))
        refresh_managed_stdlib(store, shipped_stdlib_root())
    return store


# Store trees the real installer produced for each custom shipped tree, per worker.
# Validating the whole standard library dominates an install; a copy with fresh
# stamps is what a fresh install of the same tree would leave behind.
_custom_stdlib_stores: dict[tuple[tuple[str, str], ...], Path] = {}


def _copy_with_fresh_stamps(source: Path, destination: Path) -> None:
    """Copy a tree's contents and symlinks, stamping every entry with the current time."""
    destination.mkdir(parents=True, exist_ok=True)
    for entry in source.iterdir():
        target = destination / entry.name
        if entry.is_symlink():
            target.symlink_to(entry.readlink())
        elif entry.is_dir():
            _copy_with_fresh_stamps(entry, target)
        else:
            shutil.copyfile(entry, target)


@pytest.fixture
def install_store_stdlib(
    _installed_stdlib_store: PackageStore,
    copy_stdlib: Callable[[Path], Path],
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., Path]:
    """Return an installer of the managed ``std`` into a test's store, yielding its tree.

    The tree is what ``refresh_managed_stdlib`` produces, so it is served as the
    installed standard library. With *files* (relative path to text) the shipped
    root is patched to a temporary copy carrying them and the installer runs on
    that, so the store copy equals the patched shipped tree.
    """
    import semver

    from agnette.packages.install import refresh_managed_stdlib
    from agnette.version import AGM_VERSION

    def install(store: PackageStore, *, files: Mapping[str, str] | None = None) -> Path:
        if files is None:
            shutil.copytree(_installed_stdlib_store.root, store.root, dirs_exist_ok=True)
        else:
            source = copy_stdlib(tmp_path_factory.mktemp("custom-stdlib"))
            for relative, text in files.items():
                (source / relative).parent.mkdir(parents=True, exist_ok=True)
                (source / relative).write_text(text, encoding="utf-8")
            monkeypatch.setattr("agnette.stdlib_locator.shipped_stdlib_root", lambda: source)
            key = tuple(sorted(files.items()))
            if store.root.exists() and any(store.root.iterdir()):
                refresh_managed_stdlib(store, source)
            elif key in _custom_stdlib_stores:
                _copy_with_fresh_stamps(_custom_stdlib_stores[key], store.root)
            else:
                refresh_managed_stdlib(store, source)
                template = tmp_path_factory.mktemp("custom-stdlib-store") / "store"
                _copy_with_fresh_stamps(store.root, template)
                _custom_stdlib_stores[key] = template
        return store.canonical_package_path("std", semver.Version.parse(AGM_VERSION))

    return install
