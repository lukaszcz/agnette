"""Share static coverage analysis, never collectors or measured execution."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import pickle
import sys
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from types import CodeType
from typing import TYPE_CHECKING, BinaryIO, cast

if TYPE_CHECKING:
    from coverage.bytecode import TBranchTrails

# Control-flow and line-mapping inputs; constant values and names do not affect the result.
type _CodeKey = tuple[str, bytes, int, bytes, bytes]
type _Offsets = dict[int, int]
type _Analysis = tuple[_Offsets, _Offsets, TBranchTrails]
type _Snapshot = tuple[dict[str, _Offsets], dict[_CodeKey, _Analysis]]

ENVIRONMENT_KEY = "_AGM_TEST_COVERAGE_METADATA"
_ANALYSIS_WORKERS = 4  # Bound interpreter memory and startup CPU.
_KEPT_SECONDS = 24 * 60 * 60  # Of an analysis no source has any more.
_path: Path | None = None
_installed = False


class Preparation:
    """Publish one private snapshot while xdist creates workers; join before cleanup.

    *kept* holds the analysis of unchanged sources between runs.
    """

    def __init__(self, directory: Path, kept: Path) -> None:
        self.path = directory / "coverage-metadata.pickle"
        gate = self.path.with_suffix(".lock").open("wb")
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="agm-coverage-metadata"
        )
        try:
            # Acquire before publishing the path, not after the writer thread starts.
            fcntl.flock(gate, fcntl.LOCK_EX)
            self._future = self._executor.submit(_create_ready, directory, kept, gate)
        except BaseException:
            gate.close()
            self._executor.shutdown(wait=True)
            raise

    def close(self) -> None:
        """Finish finite checkout analysis even on interrupt, then surface failures."""
        interrupted: KeyboardInterrupt | None = None
        joins: tuple[Callable[[], object], ...] = (
            lambda: wait((self._future,)),
            self._executor.shutdown,
        )
        for join in joins:
            while True:
                try:
                    join()
                    break
                except KeyboardInterrupt as error:
                    interrupted = error
        try:
            self._future.result()
        except BaseException as error:
            if interrupted is not None:
                raise error from interrupted
            raise
        if interrupted is not None:
            raise interrupted


def _create_ready(directory: Path, kept: Path, gate: BinaryIO) -> Path:
    # Closing releases waiting readers on success AND failure. A failed writer
    # publishes nothing: readers then fail on the missing file, never analyze cold.
    with gate:
        return create(directory, kept)


def configure(path: Path) -> None:
    """Bind the snapshot created by this pytest invocation's controller."""
    global _path
    _path = path


def launcher_environment(environment: dict[str, str]) -> dict[str, str]:
    """Pass only the configured suite snapshot, not an inherited host value."""
    environment.pop(ENVIRONMENT_KEY, None)
    if _path is not None:
        environment[ENVIRONMENT_KEY] = str(_path)
    return environment


def configure_server() -> None:
    """Consume the launcher's private snapshot path before serving children."""
    path = os.environ.pop(ENVIRONMENT_KEY, None)
    if path is not None:
        configure(Path(path))


def _code_key(code: CodeType) -> _CodeKey:
    return (
        code.co_filename,
        code.co_code,
        code.co_firstlineno,
        code.co_linetable,
        code.co_exceptiontable,
    )


def _analysis_version() -> bytes:
    """What an analysis depends on besides its source: the interpreter, coverage, this module."""
    import coverage

    return b"\0".join(
        (sys.version.encode(), coverage.__version__.encode(), Path(__file__).read_bytes())
    )


def _keep_analysis(path: Path, entry: Path) -> None:
    """Write the pickled analysis of the source at *path* to *entry*, whole or not at all."""
    pending = entry.with_suffix(f".{os.getpid()}")
    pending.write_bytes(pickle.dumps(_analyze(path), protocol=5))
    pending.replace(entry)


def _analyze(path: Path) -> _Snapshot:
    """Build only serializable static analysis in a fresh interpreter."""
    from coverage import bytecode, sysmon

    filename = str(path)
    multiline = sysmon.get_multiline_map(filename)
    analyses: dict[_CodeKey, _Analysis] = {}
    pending = [compile(path.read_bytes(), filename, "exec", dont_inherit=True)]
    while pending:
        code = pending.pop()
        constants = cast(tuple[object, ...], code.co_consts)
        pending.extend(value for value in constants if isinstance(value, CodeType))
        # Sysmon deliberately ignores deferred annotation execution.
        if code.co_name == "__annotate__":
            continue
        trails = bytecode.branch_trails(code, multiline)
        analyses[_code_key(code)] = (
            bytecode.bytes_to_lines(code),
            bytecode.always_jumps(code),
            {offset: dict(branches) for offset, branches in trails.items()},
        )
    return {filename: multiline}, analyses


def source_paths() -> tuple[Path, ...]:
    """List the checkout sources covered by measurement and report analysis."""
    root = Path(__file__).resolve().parents[1]
    return tuple(
        path
        for base in (root / "src", root / "packages" / "stdlib" / "src")
        for path in base.rglob("*.py")
    )


def create(directory: Path, kept: Path) -> Path:
    """Analyze checkout bytecode without importing or executing application code.

    *kept* holds each source's analysis between runs, under the source's content.
    """
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import get_context

    version = _analysis_version()
    entries = {
        path: kept
        / hashlib.sha256(b"\0".join((version, os.fsencode(path), path.read_bytes()))).hexdigest()
        for path in source_paths()
    }
    present = set(kept.iterdir())
    missing = {path: entry for path, entry in entries.items() if entry not in present}
    if missing:
        # Spawn avoids forking the threaded xdist controller.
        with ProcessPoolExecutor(
            max_workers=_ANALYSIS_WORKERS, mp_context=get_context("spawn")
        ) as pool:
            for _ in pool.map(_keep_analysis, missing, missing.values()):
                pass
    source_maps: dict[str, _Offsets] = {}
    analyses: dict[_CodeKey, _Analysis] = {}
    for entry in entries.values():
        maps, file_analyses = cast(_Snapshot, pickle.loads(entry.read_bytes()))
        source_maps.update(maps)
        analyses.update(file_analyses)
    # Another run may be reading or writing a recent one.
    for outdated in present - set(entries.values()):
        with contextlib.suppress(FileNotFoundError):
            if time.time() - outdated.stat().st_mtime > _KEPT_SECONDS:
                outdated.unlink()
    snapshot = directory / "coverage-metadata.pickle"
    pending_snapshot = snapshot.with_suffix(".pending")
    pending_snapshot.write_bytes(pickle.dumps((source_maps, analyses), protocol=5))
    pending_snapshot.replace(snapshot)
    return snapshot


def install() -> bool:
    """Use immutable analysis from the suite's private snapshot when configured."""
    global _installed
    if _path is None:
        return False
    if _installed:
        return True
    from coverage import sysmon

    # Async paths are published only after the controller has acquired this gate.
    # Synchronous manual probes have no gate. Missing/failed snapshots must raise.
    gate = _path.with_suffix(".lock")
    if gate.exists():
        with gate.open("rb") as ready:
            fcntl.flock(ready, fcntl.LOCK_SH)
    source_maps, analyses = cast(_Snapshot, pickle.loads(_path.read_bytes()))
    original_multiline = sysmon.get_multiline_map
    original_lines = cast(Callable[[CodeType], _Offsets], getattr(sysmon, "bytes_to_lines"))
    original_jumps = cast(Callable[[CodeType], _Offsets], getattr(sysmon, "always_jumps"))
    original_trails = cast(
        "Callable[[CodeType, Mapping[int, int]], TBranchTrails]", getattr(sysmon, "branch_trails")
    )

    def get_multiline_map(filename: str) -> _Offsets:
        result = source_maps.get(filename)
        return result if result is not None else original_multiline(filename)

    def bytes_to_lines(code: CodeType) -> _Offsets:
        result = analyses.get(_code_key(code))
        return result[0] if result is not None else original_lines(code)

    def always_jumps(code: CodeType) -> _Offsets:
        result = analyses.get(_code_key(code))
        return result[1] if result is not None else original_jumps(code)

    def branch_trails(code: CodeType, multiline_map: Mapping[int, int]) -> TBranchTrails:
        result = analyses.get(_code_key(code))
        if result is not None and multiline_map is source_maps.get(code.co_filename):
            return result[2]
        return original_trails(code, multiline_map)

    setattr(sysmon, "get_multiline_map", get_multiline_map)
    setattr(sysmon, "bytes_to_lines", bytes_to_lines)
    setattr(sysmon, "always_jumps", always_jumps)
    setattr(sysmon, "branch_trails", branch_trails)
    _installed = True
    return True
