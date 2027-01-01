"""Modules that load when first used."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.core.deferred_modules import defer_modules

_NAME = "agm_test_deferred"
_BODY = """\
import sys
sys.agm_test_loads = getattr(sys, "agm_test_loads", 0) + 1
import {name} as itself
EARLY = hasattr(itself, "VALUE")
VALUE = 42
def doubled():
    return itself.VALUE * 2
"""


@pytest.fixture
def loads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], int]:
    """Make the deferrable module available; the result counts how often its body ran."""
    (tmp_path / f"{_NAME}.py").write_text(_BODY.format(name=_NAME), encoding="utf-8")
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.setattr(sys, "agm_test_loads", 0, raising=False)
    monkeypatch.setitem(sys.modules, _NAME, sys)
    del sys.modules[_NAME]

    def count() -> int:
        loaded: int = getattr(sys, "agm_test_loads")
        return loaded

    return count


def _import() -> object:
    return __import__(_NAME)


def test_a_deferred_module_loads_when_something_is_taken_from_it(loads: Callable[[], int]) -> None:
    defer_modules([_NAME])
    module = _import()
    assert module is _import()
    assert loads() == 0

    assert getattr(module, "doubled")() == 84
    assert getattr(module, "VALUE") == 42
    assert getattr(module, "EARLY") is False
    assert (loads(), type(module)) == (1, type(sys))
    assert module is _import()


def test_a_deferred_module_knows_where_it_comes_from(
    loads: Callable[[], int], tmp_path: Path
) -> None:
    defer_modules([_NAME])
    module = _import()

    assert getattr(module, "__file__") == str(tmp_path / f"{_NAME}.py")
    assert getattr(module, "__name__") == _NAME
    assert loads() == 0
    assert not hasattr(module, "missing")
    assert loads() == 1


def test_a_module_that_is_loaded_or_cannot_be_deferred_is_left_alone(
    loads: Callable[[], int], tmp_path: Path
) -> None:
    module = _import()
    (tmp_path / "agm_test_package").mkdir()
    (tmp_path / "agm_test_package" / "__init__.py").write_text("", encoding="utf-8")

    defer_modules([_NAME, "agm_test_package", "agm_test_absent", "sys"])

    assert sys.modules[_NAME] is module
    assert loads() == 1
    assert not {"agm_test_package", "agm_test_absent"} & sys.modules.keys()


def test_a_module_whose_body_fails_reports_it_at_each_use(
    loads: Callable[[], int], tmp_path: Path
) -> None:
    (tmp_path / f"{_NAME}.py").write_text("raise OSError('unavailable')\n", encoding="utf-8")
    defer_modules([_NAME])
    module = _import()

    for _ in range(2):
        with pytest.raises(OSError, match="unavailable"):
            getattr(module, "VALUE")


def test_threads_that_use_a_deferred_module_at_once_load_it_once(
    loads: Callable[[], int],
) -> None:
    defer_modules([_NAME])
    module = _import()
    start = threading.Barrier(8)
    values: list[object] = []

    def use() -> None:
        start.wait()
        values.append(getattr(module, "VALUE"))

    threads = [threading.Thread(target=use) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert values == [42] * 8
    assert loads() == 1
