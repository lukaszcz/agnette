"""Compiler behavior across invocations sharing a disposable frontend cache."""

from __future__ import annotations

import hashlib
import os
import pickle
import shlex
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agnette.agl import artifact_serialization
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.artifact_storage import finish_prune
from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from agnette.agl.modules.roots import RootSet
from agnette.agl.pipeline import ParsedEntry, PipelineDriver
from agnette.agl.program_host import RunResult
from tests._agl_helpers import run_inline_code
from tests._compiler_cache_helpers import file_versions


def _execute(root: Path, cache: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agnette.agm.cli", "exec", "-c", "print marker"],
        cwd=root,
        env={**os.environ, "AGM_STDLIB": str(root), "XDG_CACHE_HOME": str(cache)},
        capture_output=True,
        text=True,
        check=False,
    )


def _library(root: Path, value: int = 41) -> Path:
    source = root / "src" / "prelude.agl"
    source.parent.mkdir(parents=True)
    source.write_text(
        f"builtin def print[T](@arg-pos value: T) -> unit\nlet marker: int = {value}\n"
    )
    return source


def test_separate_commands_observe_source_edits_after_caching(tmp_path: Path) -> None:
    source = _library(tmp_path)
    cache = tmp_path / "cache"
    first = _execute(tmp_path, cache)
    assert first.returncode == 0, first.stderr
    assert first.stdout == "41\n"
    assert list((cache / "agm" / "agl").rglob("*.cache"))
    previous = source.stat()
    source.write_text(source.read_text().replace("41", "42"))
    os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    second = _execute(tmp_path, cache)
    assert second.returncode == 0, second.stderr
    assert second.stdout == "42\n"


def test_commands_running_at_once_share_a_cache(tmp_path: Path) -> None:
    _library(tmp_path)
    cache = tmp_path / "cache"

    with ThreadPoolExecutor() as commands:
        together = [commands.submit(_execute, tmp_path, cache) for _ in range(3)]
        results = [command.result() for command in together]
    results.append(_execute(tmp_path, cache))

    assert [(result.returncode, result.stdout) for result in results] == [(0, "41\n")] * 4


def _execute_in_process(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, source: str = "print marker"
) -> RunResult:
    """``_execute`` *source* within this process, after dropping every in-memory cache."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    clear_parsed_module_cache()
    clear_retained_artifacts()
    return run_inline_code(
        PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None),
        source,
        roots=RootSet(roots=frozenset(), stdlib_roots=frozenset({root})),
    )


@pytest.mark.parametrize(
    "damage",
    [
        lambda _data: b"",
        lambda _data: b"incomplete cached artifact",
        lambda data: data[: len(data) // 2],
        lambda data: data[:-1] + bytes([data[-1] ^ 1]),
        lambda data: data.replace(pickle.BININT1 + b"\x29", pickle.BININT1 + b"\x2a"),
    ],
    ids=["empty", "foreign", "truncated", "last-byte", "41-as-42"],
)
def test_corrupt_cache_rebuilds_without_changing_output(
    tmp_path: Path,
    damage: Callable[[bytes], bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _library(tmp_path)
    cache = tmp_path / "cache"
    assert _execute_in_process(tmp_path, cache, monkeypatch).ok
    assert capsys.readouterr().out == "41\n"
    finish_prune()
    entries = [path for path in (cache / "agm" / "agl").iterdir() if path.suffix]
    assert {".cache", ".scope", ".checked", ".ir"} <= {entry.suffix for entry in entries}
    for entry in entries:
        entry.write_bytes(damage(entry.read_bytes()))
    repaired = _execute_in_process(tmp_path, cache, monkeypatch)
    assert repaired.ok, repaired.diagnostics
    assert capsys.readouterr().out == "41\n"


def test_unavailable_cache_does_not_prevent_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _library(tmp_path)
    cache = tmp_path / "cache"
    cache.write_text("a file cannot hold a cache directory")
    result = _execute_in_process(tmp_path, cache, monkeypatch)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "41\n"


@pytest.mark.parametrize(("literal", "expected"), [("41", "42\n"), ("1.5", "2.5\n")])
def test_a_cached_library_runs_as_when_it_was_first_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    literal: str,
    expected: str,
) -> None:
    source = _library(tmp_path)
    source.write_text(source.read_text() + f"def more() = {literal} + 1\n")
    cache = tmp_path / "cache"
    assert _execute_in_process(tmp_path, cache, monkeypatch, "print more()").ok
    assert capsys.readouterr().out == expected
    finish_prune()
    written = file_versions(tmp_path)

    assert _execute_in_process(tmp_path, cache, monkeypatch, "print more()").ok

    assert capsys.readouterr().out == expected
    assert file_versions(tmp_path) == written


def test_the_constraints_of_a_cached_library_still_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _library(tmp_path)
    source.write_text(
        source.read_text()
        + "builtin trait Eq[A]\ndef same[T]{Eq[T]}(a: T, b: T) -> bool = a == b\n"
    )
    cache = tmp_path / "cache"
    assert _execute_in_process(tmp_path, cache, monkeypatch).ok
    capsys.readouterr()

    met = _execute_in_process(tmp_path, cache, monkeypatch, "print (same(1, 1))")
    unmet = _execute_in_process(
        tmp_path, cache, monkeypatch, "def f() -> int = 1\nprint (same(f, f))"
    )

    assert met.ok, met.diagnostics
    assert capsys.readouterr().out == "true\n"
    assert not unmet.ok
    assert [diagnostic.line for diagnostic in unmet.diagnostics] == [2]


def _replace_cached_syntax(root: Path, payload: bytes | None) -> None:
    """Make *payload* the content of each cached parse; ``None`` leaves an incomplete file."""
    entries = list((root / "cache" / "agm" / "agl").glob("*.cache"))
    assert entries
    for entry in entries:
        entry.write_bytes(
            b"incomplete"
            if payload is None
            else entry.read_bytes()[:32] + hashlib.sha256(payload).digest() + payload
        )


@pytest.mark.parametrize(
    "payload", [None, b"", b"broken", pickle.dumps(None), pickle.dumps((None, 1))]
)
def test_an_unusable_cached_parse_is_rebuilt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: bytes | None,
) -> None:
    _library(tmp_path)
    cache = tmp_path / "cache"
    assert _execute_in_process(tmp_path, cache, monkeypatch).ok
    assert capsys.readouterr().out == "41\n"
    _replace_cached_syntax(tmp_path, payload)

    result = _execute_in_process(tmp_path, cache, monkeypatch)

    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "41\n"


def test_a_cached_parse_cannot_run_a_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    self_validation_disabled: None,
) -> None:
    _library(tmp_path)
    cache = tmp_path / "cache"
    assert _execute_in_process(tmp_path, cache, monkeypatch).ok
    capsys.readouterr()
    marker = tmp_path / "unexpected"

    class UnwantedCommand:
        def __reduce__(self) -> tuple[object, tuple[str]]:
            return os.system, (f"touch {shlex.quote(str(marker))}",)

    _replace_cached_syntax(tmp_path, pickle.dumps(UnwantedCommand()))

    result = _execute_in_process(tmp_path, cache, monkeypatch)

    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "41\n"
    assert not marker.exists()


def test_a_companion_removed_after_caching_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _library(tmp_path)
    source.write_text(source.read_text() + "extern def answer() -> int\n")
    companion = source.with_suffix(".py")
    companion.write_text("def answer(): return 42\n")
    assert _execute_in_process(tmp_path, tmp_path / "cache", monkeypatch, "print answer()").ok
    assert capsys.readouterr().out == "42\n"
    companion.unlink()

    cached, cold = (
        _execute_in_process(tmp_path, tmp_path / name, monkeypatch, "print answer()")
        for name in ("cache", "empty")
    )

    assert not cached.ok
    assert [d.message for d in cached.diagnostics] == [d.message for d in cold.diagnostics]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("failure", ["read", "replace", "directory"])
def test_cache_io_failure_preserves_compilation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    source = _library(tmp_path)
    source.write_text(source.read_text() + "\nprogram def main() -> unit = print marker\n")
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    if failure == "directory":
        (tmp_path / ".cache").write_text("not a directory")
    else:
        operation = "read_bytes" if failure == "read" else "replace"
        original = getattr(Path, operation)

        def fail(path: Path, *args: object, **kwargs: object) -> object:
            if path.suffix == ".cache" or path.parent.name == "agl":
                raise OSError("cache storage is unavailable")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, operation, fail)
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = driver.run(source.read_text(), default_stdlib=False)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "41\n"
    # Exercise imported-module persistence with the same unavailable storage.
    roots = RootSet(roots=frozenset(), stdlib_roots=frozenset({tmp_path}))
    result = driver.run("program def main() -> unit = print marker", roots=roots)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "41\n"


class _NotCompilerData:
    """Neither a dataclass nor an enum, so no artifact may hold it."""


def _save_and_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: object) -> object:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    artifact_serialization.save(b"k" * 32, "serialization-test", value)
    return artifact_serialization.load(b"k" * 32, "serialization-test")


def test_a_rejected_class_raises_under_self_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(pickle.UnpicklingError):
        _save_and_load(tmp_path, monkeypatch, _NotCompilerData())


def test_a_rejected_class_is_a_miss_in_production(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, self_validation_disabled: None
) -> None:
    assert _save_and_load(tmp_path, monkeypatch, _NotCompilerData()) is None


def test_an_unpicklable_artifact_raises_under_self_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises((pickle.PicklingError, TypeError, AttributeError)):
        _save_and_load(tmp_path, monkeypatch, lambda: None)


def test_an_unpicklable_artifact_is_a_miss_in_production(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, self_validation_disabled: None
) -> None:
    assert _save_and_load(tmp_path, monkeypatch, lambda: None) is None


def _parse_entry(source: str, *, inline_code: bool = True) -> ParsedEntry:
    return PipelineDriver.parse_entry(source, inline_code=inline_code)


def test_a_known_entry_is_served_as_first_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    source = "let marker = app :: config\nprint marker"
    first = _parse_entry(source)

    second = _parse_entry(source)

    assert first.program is not None
    assert second.program == first.program
    assert second.next_id == first.next_id
    assert second.spaced_qualifiers == first.spaced_qualifiers != ()


def test_an_inline_entry_and_a_file_entry_are_cached_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    source = 'print "hi"'
    inline = _parse_entry(source)

    entry = _parse_entry(source, inline_code=False)

    assert entry.program is not None
    assert entry.program != inline.program


@pytest.mark.parametrize("source", ["print\t1", "print (1"])
def test_an_entry_with_advisories_or_errors_reports_them_every_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    first = _parse_entry(source)

    second = _parse_entry(source)

    assert first.warnings or first.diagnostics
    assert (second.warnings, second.diagnostics) == (first.warnings, first.diagnostics)
