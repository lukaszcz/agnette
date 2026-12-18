"""Deferred cyclic collection: off through startup, back on once evaluation starts."""

from __future__ import annotations

import gc
from collections.abc import Iterator

import pytest

from agnette.core.heap import defer_collection, resume_collection
from tests._agl_helpers import run_program


@pytest.fixture(autouse=True)
def restore_collection() -> Iterator[None]:
    """Leave the worker collecting normally, nothing frozen."""
    yield
    resume_collection()
    gc.enable()
    gc.unfreeze()


def test_deferring_stops_collection() -> None:
    defer_collection()

    assert not gc.isenabled()


def test_resuming_freezes_the_startup_heap_and_collects_again() -> None:
    defer_collection()
    resume_collection()

    assert gc.isenabled()
    assert gc.get_freeze_count() > 0


def test_resuming_without_deferring_changes_nothing() -> None:
    gc.disable()

    resume_collection()

    assert not gc.isenabled()
    assert gc.get_freeze_count() == 0


def test_evaluating_a_program_resumes_collection() -> None:
    defer_collection()

    result = run_program('print "hi"')

    assert result.ok
    assert gc.isenabled()
