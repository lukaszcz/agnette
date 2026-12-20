# Configuration

Project configuration lives in `linkcheck/config/`, outside the repository: it applies to
every workspace and never shows up in a diff. `agm init` made the directory a git repository
of its own, and AgM commits the changes it makes there. Commit your own edits as in any
repository.

```text
config/
├── config.toml    settings: this chapter and the following ones
├── setup.sh       runs once in each new workspace
├── env.sh         environment variables that need shell logic
└── .env           environment variables in dotenv syntax (you create it)
```

## Set up new workspaces

A fresh worktree has no virtual environment. Let AgM create one, in `config/setup.sh`:

```bash
# Initialize a newly created worktree here.
uv sync
```

`agm open` runs the script once for each workspace it creates, in the new session and in the
workspace directory. After changing the script, `agm workspace setup` runs it again in the
current workspace.

## Set the environment

Put plain assignments into `config/.env`:

```bash
PYTHONDONTWRITEBYTECODE=1
```

Every workspace session gets `PROJ_DIR` and `REPO_DIR`, then the variables of `.env` and
`.env.local`, then whatever `env.sh` exports. A session that is already open keeps its
environment; refresh it, or load the environment into any other shell inside the project, with:

```bash
eval "$(agm config env)"
```

Dot files in `config/`, `.env` included, are also copied into each new worktree, so tools that
read them from the working directory find them there. Keep such files out of version control,
as the `.gitignore` from the previous chapter does with `.env*`: `agm close` does not remove a
worktree that holds untracked files.

A workspace can differ from the rest. Files in `config/worktrees/<branch>/` (`config.toml`, `.env`,
`env.sh`, dot files) apply to that branch workspace only and override the shared ones.

## Choose the agents

Settings are TOML. AgM merges `config.toml` files from several layers, a later one overriding
an earlier one key by key:

1. `~/.agm/config.toml`: your defaults for all projects;
2. `config/config.toml`: the project;
3. `config/worktrees/<branch>/config.toml`: one branch workspace;
4. `.agm/config.toml` in the directory `agm` is invoked from.

Which agent you prefer is a personal choice, so it belongs in `~/.agm/config.toml`:

```toml
[exec]
agent = "claude/sonnet"    # the default agent of AgL programs and commands

[agent.claude]
effort = "medium"          # default effort for every Claude model

[agent.claude.opus]
effort = "high"            # default effort for one model
```

An agent is written `CLI/MODEL@EFFORT`, where everything after the CLI is optional:

| Text | Agent |
|---|---|
| `claude` | Claude Code with its own default model |
| `claude/opus@high` | Claude Code, model `opus`, effort `high` |
| `codex@high` | Codex, default model, effort `high` |
| `pi/openai/gpt-5` | Pi, provider `openai`, model `gpt-5` |

The same text names an agent everywhere: in configuration, in a command-line option such as
`--agent codex`, and in the agent parameters of commands. A model or effort that is left out
comes from the `[agent]` tables, and otherwise from the agent CLI itself. With no
configuration at all, the default agent is Pi.

## Adjust the sandbox

Agent calls from AgL run in the same sandbox as `agm run`: the agent works without permission
prompts, confined to the workspace. Two adjustments are common.

**Policy.** The sandbox policy is JSON, selected by command name: `claude.json` for `claude`,
and `default.json` for a command without a file of its own. AgM merges the files of
`~/.agm/sandbox/`, the project's `config/sandbox/`, and `.sandbox/` in the current directory.
To let sandboxed commands reach the Python package index, create
`config/sandbox/default.json`:

```json
{
  "network": {
    "allowedDomains": ["pypi.org", "files.pythonhosted.org"]
  }
}
```

A list is appended to the lists of the earlier layers, so the installed defaults stay in
force.

**Mode.** To run agents outside the sandbox, under their own permission system, set the
sandbox mode to `Native`:

```toml
[exec]
sandbox = "Native"    # every agent call

[agent.codex]
sandbox = "Native"    # or the calls of one agent CLI
```

`Native` starts Claude Code and Codex unwrapped, in their own auto-approve modes.

The [AgM overview](../commands/index.md#configuration) describes the configuration directory
in full, [Sandboxing](../commands/run.md) the sandbox, and
[Agent defaults](../commands/agl.md#agent-defaults) the `[agent]` tables.

Next: [Shell commands and agents](agl.md).
