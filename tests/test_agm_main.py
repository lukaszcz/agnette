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
import agnette.core.lazy_dataclasses as lazy_dataclasses
from agnette.agm.main import main
from agnette.core.std_streams import open_closed_standard_streams, redirect_output
from tests.agl.isolated_runner import run_callable


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record the dataclass installations and the CLI run, which exits with status 3."""
    recorded: list[str] = []

    def install_cache() -> None:
        recorded.append("cache")

    def install_laziness() -> None:
        recorded.append("laziness")

    def cli() -> None:
        recorded.append("cli" if gc.isenabled() else "cli without collection")
        raise SystemExit(3)

    monkeypatch.setattr(dataclass_code, "install_code_cache", install_cache)
    monkeypatch.setattr(lazy_dataclasses, "install_lazy_methods", install_laziness)
    monkeypatch.setattr(agnette.agm.cli, "main", cli)
    yield recorded
    gc.enable()
    gc.unfreeze()


def test_the_cli_runs_with_fast_dataclasses_and_collection_deferred(
    calls: list[str],
) -> None:
    with pytest.raises(SystemExit):
        main()

    assert calls == ["cache", "laziness", "cli without collection"]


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
    result = run_callable(_closed_streams, tmp_path)

    assert result.value == ["", True, True, True]


def _redirect_closed_output(workdir: Path, descriptor: int) -> str:
    path = workdir / "output"
    path.touch()
    os.close(descriptor)
    redirect_output(path)
    os.write(1, b"out")
    os.write(2, b"err")
    assert os.get_inheritable(1) and os.get_inheritable(2)
    return path.read_text()


@pytest.mark.parametrize("descriptor", [1, 2])
def test_redirect_with_closed_output_descriptor(tmp_path: Path, descriptor: int) -> None:
    result = run_callable(_redirect_closed_output, tmp_path, {"descriptor": descriptor})
    assert result.value == "outerr"


@pytest.mark.parametrize(
    ("completing", "expected"), [(True, SystemExit), (False, KeyboardInterrupt)]
)
def test_an_interrupted_completion_ends_quietly_even_while_importing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    completing: bool,
    expected: type[BaseException],
) -> None:
    class _Interrupted:
        def __getattr__(self, name: str) -> object:
            raise KeyboardInterrupt

    monkeypatch.setitem(sys.modules, "agnette.agm.cli", _Interrupted())
    monkeypatch.delenv("_AGM_COMPLETE", raising=False)
    if completing:
        monkeypatch.setenv("_AGM_COMPLETE", "complete_zsh")

    with pytest.raises(expected) as ended:
        main()

    assert capsys.readouterr() == ("", "")
    if isinstance(ended.value, SystemExit):
        assert ended.value.code == 130


def test_an_interrupted_completion_ends_quietly_while_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(*args: object) -> object:
        raise KeyboardInterrupt

    monkeypatch.setattr("agnette.agm.cli_support.command_tree.for_command_line", interrupted)
    monkeypatch.setenv("_AGM_COMPLETE", "complete_zsh")

    with pytest.raises(SystemExit) as ended:
        main()

    assert ended.value.code == 130
    assert capsys.readouterr() == ("", "")
