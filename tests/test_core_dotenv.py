"""Tests for agnette.core.dotenv."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.core.dotenv import write_dotenv_values
from agnette.core.env import load_dotenv_file


class TestWriteDotenvValues:
    def test_writes_sorted_assignments(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        write_dotenv_values(env_file, {"B": "2", "A": "1"})
        assert env_file.read_text(encoding="utf-8") == "A=1\nB=2\n"

    def test_creates_parent_directories(self, tmp_path: Path) -> None:
        env_file = tmp_path / "a" / "b" / ".env"
        write_dotenv_values(env_file, {"KEY": "val"})
        assert env_file.read_text(encoding="utf-8") == "KEY=val\n"

    @pytest.mark.parametrize(
        "value",
        [
            "has # literal comment",
            "first line\nsecond line",
            "first line\rsecond line",
            "first line\r\nsecond line",
            " leading space",
            "trailing space ",
            "'literal single quotes'",
            '"literal double quotes"',
            "  both 'quotes' and \"quotes\" with \\slashes # intact  ",
        ],
    )
    def test_value_round_trips_through_dotenv_loader(self, tmp_path: Path, value: str) -> None:
        env_file = tmp_path / ".env"
        write_dotenv_values(env_file, {"VALUE": value})
        assert load_dotenv_file(env_file) == {"VALUE": value}
