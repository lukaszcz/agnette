"""The ``agm`` executable: what it sets up around the CLI."""

from __future__ import annotations

import gc
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import agnette.agm.cli
import agnette.core.dataclass_code as dataclass_code
from agnette.agm.main import main
from agnette.core.std_streams import open_closed_standard_streams
from tests.agl.isolated_runner import run_callable


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record the cache installation and the CLI run, which exits with status 3."""
    recorded: list[str] = []

    def install() -> None:
        recorded.append("install")

    def cli() -> None:
        recorded.append("cli" if gc.isenabled() else "cli without collection")
        raise SystemExit(3)

    monkeypatch.setattr(dataclass_code, "install_code_cache", install)
    monkeypatch.setattr(agnette.agm.cli, "main", cli)
    yield recorded
    gc.enable()
    gc.unfreeze()


def test_the_cli_runs_with_the_cache_installed_and_collection_deferred(
    calls: list[str],
) -> None:
    with pytest.raises(SystemExit):
        main()

    assert calls == ["install", "cli without collection"]


def test_the_cli_status_is_the_exit_status_and_the_heap_is_left_frozen(
    calls: list[str],
) -> None:
    with pytest.raises(SystemExit) as exit:
        main()

    assert exit.value.code == 3
    assert gc.get_freeze_count() > 0


def _closed_streams(workdir: Path) -> list[object]:
    for descriptor in (0, 2):
        os.close(descriptor)
    sys.stdin = sys.stderr = None
    stdout = sys.stdout
    open_closed_standard_streams()
    with open(workdir / "later", "w") as later:
        number = later.fileno()
    assert sys.stdin is not None and sys.stderr is not None
    sys.stderr.write("discarded")
    sys.stderr.flush()
    return [sys.stdin.read(), number > 2, sys.stdout is stdout, os.get_inheritable(2)]


def test_closed_standard_descriptors_are_opened_on_the_null_device(tmp_path: Path) -> None:
    result = run_callable(_closed_streams, tmp_path, timeout=30.0)

    assert result.value == ["", True, True, True]
