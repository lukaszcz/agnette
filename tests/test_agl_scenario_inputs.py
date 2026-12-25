"""The scenario harness hands a scenario's inputs to the program as ``agm`` would."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.agl.scenario_harness import assert_program_scenario


def test_surplus_positionals_reach_the_program_and_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    program = tmp_path / "count.agl"
    program.write_text("program def main(@arg-pos count: int) -> unit = print(count)\n")
    scenario = {
        "name": "surplus",
        "positional": [1, 2, 3],
        "expect": {"host_error": {"message_contains": ["positional"]}},
    }

    assert_program_scenario(
        program, scenario, lambda: capsys.readouterr().out, tmp_path, monkeypatch, None
    )
