"""agm tmux layout."""

from __future__ import annotations

from agnette.agm.cli_support.args import TmuxLayoutArgs
from agnette.agm.tmux.layout import apply_layout, resolve_window_layout_target
from agnette.agm.tmux.session import validate_pane_count


def run(args: TmuxLayoutArgs) -> None:
    pane_count = validate_pane_count(["tmux", "layout"], args.pane_count)
    window_id, width, height = resolve_window_layout_target(args.window_id)
    apply_layout(
        pane_count=pane_count,
        window_id=window_id,
        width=width,
        height=height,
    )
