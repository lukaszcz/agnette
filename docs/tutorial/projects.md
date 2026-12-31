# Projects and workspaces

An AgM **project** is a directory that holds a repository together with everything around it:
branch worktrees, dependency checkouts, notes, scripts, and configuration. A **workspace** is
one checkout of the repository with a tmux session of its own. This chapter creates the
`linkcheck` project and walks through the life of a workspace.

## Create the project

```bash
agm init linkcheck
cd linkcheck
```

`agm init` creates this layout and initializes `repo/` as an empty git repository:

```text
linkcheck/
├── repo/        the main repository, which is also the main workspace
├── worktrees/   one git worktree per branch workspace
├── deps/        checkouts of repositories the project depends on
├── notes/       notes kept outside the repository
├── scripts/     AgL workflows of the project
└── config/      project configuration
```

The directory tree is the whole project model: AgM keeps no database. A command finds the
project by walking up from the current directory, so it behaves the same in `linkcheck/`, in
`repo/`, and in any worktree.

There are two other ways to start:

- `agm init linkcheck https://github.com/org/linkcheck.git` clones an existing repository into
  `repo/`.
- `agm init` inside an existing repository leaves its files where they are and keeps the AgM
  directories in a git-ignored `.agm/` subdirectory (the *embedded* layout).

## Add the code

Scaffold a Python package in `repo/` and add the development tools:

```bash
cd repo
uv init --package --name linkcheck .
uv add --dev pytest ruff
printf '.venv/\n__pycache__/\n.env*\n' >> .gitignore
```

The `.gitignore` already exists: AgM wrote it to ignore `.agent-files/`, the directory where
agents and workflows keep plans, reviews, and logs.

Replace `src/linkcheck/__init__.py` with the first version of the tool:

```python
"""Report broken relative links in Markdown files."""

import re
import sys
from pathlib import Path

LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def broken_links(file: Path) -> list[str]:
    """Return the relative link targets of `file` that do not exist."""
    targets = [target.split("#")[0] for target in LINK.findall(file.read_text())]
    local = [target for target in targets if target and "://" not in target]
    return [target for target in local if not (file.parent / target).exists()]


def main() -> None:
    broken = [(name, target) for name in sys.argv[1:] for target in broken_links(Path(name))]
    for name, target in broken:
        print(f"{name}: broken link: {target}")
    sys.exit(1 if broken else 0)
```

Add a test in `tests/test_linkcheck.py`:

```python
from pathlib import Path

from linkcheck import broken_links


def test_reports_missing_targets_only(tmp_path: Path) -> None:
    (tmp_path / "guide.md").write_text("# Guide")
    page = tmp_path / "index.md"
    page.write_text("[guide](guide.md) [gone](gone.md) [web](https://example.com)")
    assert broken_links(page) == ["gone.md"]
```

Run it and commit:

```bash
uv run pytest -q
git add -A
git commit -m "chore: scaffold linkcheck"
```

Note that `broken_links` drops the `#anchor` part of a link without checking it. Checking
anchors is the feature that the [last chapter](devel.md) hands to agents.

## Open the main workspace

```bash
agm open repo
```

This starts a tmux session named `linkcheck` in `repo/`, split into four panes (`-n` sets
another number), and attaches to it. Run inside tmux, it switches to the session instead.

Every shell of the session has the workspace environment:

```bash
echo $PROJ_DIR    # .../linkcheck
echo $REPO_DIR    # .../linkcheck/repo
```

`REPO_DIR` is the directory of the current workspace, so scripts and agent instructions can
refer to it without knowing which branch they run on.

## Work on a branch

`agm open BRANCH` gives a branch a workspace of its own, so parallel agents never share a
checkout:

```bash
agm open feat/anchors
```

AgM creates the branch `feat/anchors` from the branch checked out in `repo/`, checks it out as
a git worktree in `worktrees/feat/anchors`, and opens the tmux session `linkcheck/feat/anchors`
there, with `REPO_DIR` set to the worktree. A branch that already exists, locally or on a
remote, is checked out instead of created.

```bash
agm workspace list
```

```text
  main
* feat/anchors
```

The `*` marks the workspace you are in. Move between the sessions with tmux, for example
`prefix s`. Two variations for later use:

```bash
agm open -d fix/typo                  # create the workspace without switching to it
agm open -p feat/anchors feat/json    # start the new branch from feat/anchors
```

Close a workspace when its branch is merged or abandoned. From the main session:

```bash
agm close feat/anchors
```

This removes the worktree, deletes the branch, and closes the tmux session. AgM does not
discard work: uncommitted changes in the worktree, or a branch that is not merged, stop the
command. `--keep-branch` removes the worktree but keeps the branch, and `-f` forces the
removal of both.

## Run commands in the sandbox

```bash
agm run claude
```

`agm run` runs a command in a sandbox with a filesystem policy, a network policy, and a memory
limit. With the installed settings, the command writes only to the current directory, the
project's `notes/`, `scripts/`, `deps/`, and git data, and a few temporary, cache, and
configuration directories. It cannot read `~/.ssh` and similar directories, and reaches only an
allowlist of network domains. Inside that boundary an agent can work without permission prompts:
the installed configuration starts `claude` with `--dangerously-skip-permissions`, and `codex`
with `--yolo`.

Any command can run this way:

```bash
agm run uv run pytest -q
agm run --dry-run uv run pytest -q    # print the limits and settings files that would apply
```

## Remotes and dependencies

Two more project commands, which `linkcheck` does not need yet:

- `agm sync pull` fetches the repository's remotes, then merges the upstream branch of every
  workspace into it.
- `agm dep new URL` clones another repository under `deps/` and exports its location to every
  workspace as `<NAME>_DIR`. Each workspace can select its own branch of the dependency; see
  [Dependencies](../commands/dependencies.md).

The [workspace reference](../commands/workspaces.md) specifies every command and option of
this chapter.

Next: [Configuration](configuration.md).
