"""A dataclass whose methods an earlier process compiled is defined without compiling them."""

from __future__ import annotations

import atexit
import dataclasses
import marshal
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn, cast

import pytest

import agnette.core.dataclass_code as dataclass_code
from agnette.core.dataclass_code import CodeCache, default_code_cache_path, install_code_cache


def _point_class() -> Callable[[int, int], object]:
    """A frozen two-field dataclass, defined afresh."""

    @dataclasses.dataclass(frozen=True)
    class Point:
        x: int
        y: int

    return Point


def _define_point(
    cache: CodeCache, monkeypatch: pytest.MonkeyPatch
) -> Callable[[int, int], object]:
    """Define :func:`_point_class` through *cache*."""
    with monkeypatch.context() as patch:
        patch.setattr(dataclasses, "exec", cache.exec, raising=False)
        return _point_class()


def _define_label(cache: CodeCache, monkeypatch: pytest.MonkeyPatch) -> None:
    """Define, through *cache*, a dataclass whose generated methods differ from ``Point``'s."""
    with monkeypatch.context() as patch:
        patch.setattr(dataclasses, "exec", cache.exec, raising=False)

        @dataclasses.dataclass
        class Label:
            text: str


def _refuse_compiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any compilation by the cache from here on."""

    def refuse(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("compiled")

    monkeypatch.setattr(dataclass_code, "compile", refuse, raising=False)


_NOT_A_DICT: list[int] = [1, 2]
_MISTYPED: dict[object, object] = {"source": 1, 2: "code"}


def _cache_file(tmp_path: Path) -> Path:
    """A file in a directory that is missing, as its parent is, like an unused cache's."""
    return tmp_path / "cache" / "agm" / "code.marshal"


def test_a_saved_class_is_defined_by_the_next_process_without_compiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cache_file(tmp_path)
    first = CodeCache(path)
    _define_point(first, monkeypatch)
    first.save()

    second = CodeCache(path)
    _refuse_compiling(monkeypatch)
    point = _define_point(second, monkeypatch)

    assert point(1, 2) == point(1, 2)
    assert repr(point(1, 2)).endswith("Point(x=1, y=2)")
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(point(1, 2), "x", 3)


def test_nothing_is_saved_when_nothing_was_compiled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cache_file(tmp_path)
    first = CodeCache(path)
    _define_point(first, monkeypatch)
    first.save()
    saved = path.stat().st_mtime_ns
    path.chmod(0o444)

    second = CodeCache(path)
    _define_point(second, monkeypatch)
    second.save()

    assert path.stat().st_mtime_ns == saved


def test_a_cache_with_nothing_compiled_writes_no_file(tmp_path: Path) -> None:
    path = _cache_file(tmp_path)
    CodeCache(path).save()

    assert not path.exists()


@pytest.mark.parametrize(
    "content",
    [b"not marshal data", marshal.dumps(_NOT_A_DICT), marshal.dumps(_MISTYPED)],
)
def test_an_unusable_cache_file_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    path = _cache_file(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    cache = CodeCache(path)
    point = _define_point(cache, monkeypatch)
    cache.save()

    assert point(1, 2) == point(1, 2)
    _refuse_compiling(monkeypatch)
    _define_point(CodeCache(path), monkeypatch)


@pytest.mark.parametrize("code", [b"", b"damaged", marshal.dumps("text")])
def test_a_class_whose_kept_code_is_damaged_is_compiled_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: bytes
) -> None:
    path = _cache_file(tmp_path)
    first = CodeCache(path)
    _define_point(first, monkeypatch)
    first.save()
    kept = cast("dict[str, bytes]", marshal.loads(path.read_bytes()))
    damaged: dict[str, bytes] = {source: code for source in kept}
    path.write_bytes(marshal.dumps(damaged))

    cache = CodeCache(path)
    point = _define_point(cache, monkeypatch)
    cache.save()

    assert point(1, 2) == point(1, 2)
    _refuse_compiling(monkeypatch)
    _define_point(CodeCache(path), monkeypatch)


def test_unwritable_storage_is_harmless(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("", encoding="utf-8")
    cache = CodeCache(blocker / "code.marshal")
    _define_point(cache, monkeypatch)

    cache.save()

    assert blocker.is_file()


def test_a_failed_write_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cache_file(tmp_path)
    path.mkdir(parents=True)
    cache = CodeCache(path)
    _define_point(cache, monkeypatch)

    cache.save()

    assert [entry.name for entry in path.parent.iterdir()] == [path.name]


def test_an_oversized_cache_keeps_only_the_entries_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cache_file(tmp_path)
    first = CodeCache(path)
    _define_label(first, monkeypatch)
    first.save()
    monkeypatch.setattr(dataclass_code, "MAX_ENTRIES", 1)

    second = CodeCache(path)
    _define_point(second, monkeypatch)
    second.save()

    _refuse_compiling(monkeypatch)
    _define_point(CodeCache(path), monkeypatch)
    with pytest.raises(AssertionError):
        _define_label(CodeCache(path), monkeypatch)


def test_the_default_file_lives_in_the_agm_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    assert default_code_cache_path().parent == tmp_path / "agm"


def test_installing_serves_dataclasses_from_the_cache_and_saves_it_at_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _cache_file(tmp_path)
    at_exit: list[Callable[[], None]] = []
    monkeypatch.setattr(atexit, "register", at_exit.append)
    # Restored at teardown, undoing the installation.
    monkeypatch.setattr(dataclasses, "exec", CodeCache(path).exec, raising=False)

    install_code_cache(path)
    point = _point_class()
    for save in at_exit:
        save()

    assert point(1, 2) == point(1, 2)
    _refuse_compiling(monkeypatch)
    _define_point(CodeCache(path), monkeypatch)
