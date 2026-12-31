"""The pane layout: its tmux layout string, and `agm tmux layout`, which applies it."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agm.tmux.layout import (
    build_row_layout,
    build_window_layout,
    layout_checksum,
    layout_for_window,
)
from tests._agm_helpers import invoke_agm
from tests._dry_run_helpers import unplanned_lines
from tests._tmux_helpers import logged_tmux_commands, use_fake_tmux

# ---------------------------------------------------------------------------
# layout_checksum
# ---------------------------------------------------------------------------


def test_layout_checksum_empty_string() -> None:
    assert layout_checksum("") == "0000"


def test_layout_checksum_single_char() -> None:
    # 'A' = 65; checksum = (0 >> 1) + ((0 & 1) << 15) + 65 = 65 => "0041"
    assert layout_checksum("A") == "0041"


def test_layout_checksum_known_value() -> None:
    # Verify a known multi-character string produces the expected 4-hex-digit result.
    # Manually compute: starting checksum=0
    # 'a'=97: (0>>1) + ((0&1)<<15) + 97 = 97
    # 'b'=98: (97>>1) + ((97&1)<<15) + 98 = 48 + 32768 + 98 = 32914 = 0x8092
    result = layout_checksum("ab")
    assert len(result) == 4
    assert result == "8092"


# ---------------------------------------------------------------------------
# layout_for_window: strings real tmux 3.4 accepts and reports back unchanged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pane_count", "width", "height", "layout"),
    [
        (1, 200, 50, "ac9d,200x50,0,0,0"),
        (2, 100, 30, "737b,100x30,0,0{49x30,0,0,0,50x30,50,0,1}"),
        (
            4,
            100,
            50,
            "9a87,100x50,0,0[100x24,0,0{49x24,0,0,0,50x24,50,0,1},"
            "100x25,0,25{49x25,0,25,2,50x25,50,25,3}]",
        ),
        (
            5,
            150,
            40,
            "ff6c,150x40,0,0[150x19,0,0{49x19,0,0,0,49x19,50,0,1,50x19,100,0,2},"
            "150x20,0,20{74x20,0,20,3,75x20,75,20,4}]",
        ),
        (
            9,
            120,
            60,
            "3eaa,120x60,0,0[120x19,0,0{39x19,0,0,0,39x19,40,0,1,40x19,80,0,2},"
            "120x19,0,20{39x19,0,20,3,39x19,40,20,4,40x19,80,20,5},"
            "120x20,0,40{39x20,0,40,6,39x20,40,40,7,40x20,80,40,8}]",
        ),
    ],
)
def test_layout_for_window_matches_tmux(
    pane_count: int, width: int, height: int, layout: str
) -> None:
    assert layout_for_window(pane_count, width, height) == layout


# ---------------------------------------------------------------------------
# build_row_layout / build_window_layout
# ---------------------------------------------------------------------------


def test_build_row_layout_numbers_panes_from_the_start_index() -> None:
    assert build_row_layout(100, 50, 7, 5, 2) == "100x50,0,7{49x50,0,7,5,50x50,50,7,6}"


def test_build_row_layout_last_pane_gets_remaining_width() -> None:
    assert build_row_layout(10, 5, 0, 0, 3) == "10x5,0,0{2x5,0,0,0,2x5,3,0,1,4x5,6,0,2}"


def test_build_window_layout_last_row_gets_remaining_height() -> None:
    assert build_window_layout(80, 10, 3, 1, 3) == ("80x10,0,0[80x2,0,0,0,80x2,0,3,1,80x4,0,6,2]")


# ---------------------------------------------------------------------------
# agm tmux layout
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "window"), [([], "@0"), (["--window", "@5"], "@5")], ids=["current", "given"]
)
def test_layout_arranges_the_panes_of_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str], window: str
) -> None:
    log = use_fake_tmux(tmp_path, monkeypatch)

    assert invoke_agm("tmux", "layout", *options, "4").exit_code == 0

    *queries, change = logged_tmux_commands(log)
    assert change == f"select-layout -t {window} {layout_for_window(4, 200, 50)}"
    # The size is that of the window laid out, not of the current one.
    assert [q for q in queries if "window_id" not in q] == [
        f"display-message -p -t {window} #{{window_width}}",
        f"display-message -p -t {window} #{{window_height}}",
    ]


@pytest.mark.parametrize("failing", ["display-message", "select-layout"])
def test_a_failing_tmux_is_the_exit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    log = use_fake_tmux(tmp_path, monkeypatch, failing=failing)

    result = invoke_agm("tmux", "layout", "2")

    assert result.exit_code == 3
    assert logged_tmux_commands(log)[-1].startswith(failing)


def test_dry_run_plans_the_layout_without_applying_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = use_fake_tmux(tmp_path, monkeypatch)

    result = invoke_agm("tmux", "layout", "--dry-run", "2")

    assert result.exit_code == 0
    assert unplanned_lines(result.stdout) == []
    assert layout_for_window(2, 200, 50) in result.stdout
    assert "select-layout" not in log.read_text()
