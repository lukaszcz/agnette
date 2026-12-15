# tmux sessions

`agm tmux` creates and closes plain tmux sessions and applies AgM's pane layout.
[`agm workspace open`](workspaces.md#agm-workspace-open) uses the same sessions and layout
for workspaces, adding the workspace shell and environment.

| Command | Description |
|---|---|
| `agm tmux open [-d\|--detach] [-n\|--num-panes PANES] [--dry-run] [SESSION]` | Open a tmux session |
| `agm tmux close [--dry-run] SESSION` | Close a tmux session |
| `agm tmux layout [-w\|--window WINDOW_ID] [--dry-run] PANES` | Apply AgM's tmux pane layout to a window |

## `agm tmux open`

Creates a session named `SESSION`, or named by tmux when omitted, with 4 panes by default,
and attaches to it. Run inside tmux, it switches the client to the new session instead.

- `-d`, `--detach`: create the session without attaching.
- `-n`, `--num-panes PANES`: create the session with `PANES` panes, a positive integer.

## `agm tmux close`

Kills the session `SESSION`.

## `agm tmux layout`

Arranges the `PANES` panes of the current window in a grid of equal rows: one row up to 3
panes, two rows up to 8, three up to 15, and so on, each row split into equal columns.

- `-w`, `--window WINDOW_ID`: apply the layout to a specific tmux window ID.
