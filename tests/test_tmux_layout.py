"""Comprehensive tests for agnette.agm.tmux.layout."""

from __future__ import annotations

import pytest

from agnette.agm.tmux.layout import (
    apply_layout,
    build_row_layout,
    build_window_layout,
    layout_checksum,
    layout_for_window,
    resolve_window_layout_target,
    tmux_display,
)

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
# tmux_display (mocked)
# ---------------------------------------------------------------------------


def test_tmux_display_calls_require_capture_without_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_cmd: list[list[str]] = []

    def fake_require_capture(cmd: list[str]) -> str:
        captured_cmd.append(cmd)
        return "  @1\n"

    monkeypatch.setattr("agnette.agm.tmux.layout.require_capture", fake_require_capture)

    result = tmux_display("#{window_id}")

    assert result == "@1"
    assert captured_cmd == [["tmux", "display-message", "-p", "#{window_id}"]]


def test_tmux_display_calls_require_capture_with_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_cmd: list[list[str]] = []

    def fake_require_capture(cmd: list[str]) -> str:
        captured_cmd.append(cmd)
        return "160\n"

    monkeypatch.setattr("agnette.agm.tmux.layout.require_capture", fake_require_capture)

    result = tmux_display("#{window_width}", target="@1")

    assert result == "160"
    assert captured_cmd == [["tmux", "display-message", "-p", "-t", "@1", "#{window_width}"]]


# ---------------------------------------------------------------------------
# resolve_window_layout_target (mocked)
# ---------------------------------------------------------------------------


def test_resolve_window_layout_target_without_window_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_require_capture(cmd: list[str]) -> str:
        calls.append(cmd)
        if "#{window_id}" in cmd:
            return "@2\n"
        if "#{window_width}" in cmd:
            return "200\n"
        if "#{window_height}" in cmd:
            return "50\n"
        return ""

    monkeypatch.setattr("agnette.agm.tmux.layout.require_capture", fake_require_capture)

    window_id, width, height = resolve_window_layout_target()

    assert window_id == "@2"
    assert width == 200
    assert height == 50
    assert any("#{window_id}" in cmd for cmd in calls)
    assert any("#{window_width}" in cmd for cmd in calls)
    assert any("#{window_height}" in cmd for cmd in calls)


def test_resolve_window_layout_target_with_window_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_require_capture(cmd: list[str]) -> str:
        calls.append(cmd)
        if "#{window_width}" in cmd:
            return "160\n"
        if "#{window_height}" in cmd:
            return "40\n"
        return ""

    monkeypatch.setattr("agnette.agm.tmux.layout.require_capture", fake_require_capture)

    window_id, width, height = resolve_window_layout_target(window_id="@5")

    assert window_id == "@5"
    assert width == 160
    assert height == 40
    # Should NOT have queried #{window_id} since it was provided
    assert not any("#{window_id}" in cmd for cmd in calls)
    # But should have used -t @5 for width/height queries
    assert any("-t" in cmd and "@5" in cmd for cmd in calls)


def test_resolve_window_layout_target_uses_resolved_id_as_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    targets_used: list[str] = []

    def fake_require_capture(cmd: list[str]) -> str:
        if "-t" in cmd:
            idx = cmd.index("-t")
            targets_used.append(cmd[idx + 1])
        if "#{window_id}" in cmd:
            return "@3\n"
        if "#{window_width}" in cmd:
            return "80\n"
        if "#{window_height}" in cmd:
            return "24\n"
        return ""

    monkeypatch.setattr("agnette.agm.tmux.layout.require_capture", fake_require_capture)

    resolve_window_layout_target()

    # All target usages must reference the resolved window id
    assert all(t == "@3" for t in targets_used)


# ---------------------------------------------------------------------------
# apply_layout (mocked)
# ---------------------------------------------------------------------------


def test_apply_layout_calls_select_layout_with_correct_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[list[str]] = []

    def fake_require_success(cmd: list[str], **_kwargs: object) -> None:
        captured.append(cmd)

    monkeypatch.setattr("agnette.agm.tmux.layout.require_success", fake_require_success)

    apply_layout(pane_count=4, window_id="@1", width=100, height=50)

    assert len(captured) == 1
    cmd = captured[0]
    assert cmd[:4] == ["tmux", "select-layout", "-t", "@1"]
    expected_layout = layout_for_window(4, 100, 50)
    assert cmd[4] == expected_layout
