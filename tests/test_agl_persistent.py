"""Persistent mapping handles: forks share a snapshot but track only their own changes."""

from __future__ import annotations

from agnette.agl.semantics.persistent import PersistentDict


def test_a_fork_sees_the_snapshot_and_reports_only_its_own_changes() -> None:
    source: PersistentDict[int, str] = PersistentDict()
    source[1] = "a"
    child = source.fork()
    child[2] = "b"

    assert dict(child) == {1: "a", 2: "b"}
    assert child.changed_values() == ("b",)
    assert dict(source) == {1: "a"}


def test_a_deleted_key_leaves_no_changed_value() -> None:
    source: PersistentDict[int, str] = PersistentDict()
    source[1] = "a"
    child = source.fork()
    child[2] = "b"
    del child[1]
    del child[2]

    assert len(child) == 0
    assert child.changed_values() == ()
    assert source[1] == "a"
