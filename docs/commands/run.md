# Sandboxing

`agm run` runs a command inside an Anthropic Sandbox Runtime (`srt`) sandbox with an
explicit filesystem and network policy and, by default, a memory limit. AgL agent calls and
sandboxed `exec` and `shell` commands use the same sandbox, settings and limits.

`srt` 0.0.56 is the oldest supported version. Older ones replace a settings file they find
invalid with built-in defaults, under which `filesystem.denyRead` paths are readable, and those
before 0.0.50 split arguments that contain spaces. AgM does not check the version;
`npm ls -g @anthropic-ai/sandbox-runtime` shows it. Install the latest with
`npm install -g @anthropic-ai/sandbox-runtime`.

```text
agm run [--no-sandbox] [-f|--file SETTINGS] [--no-patch] [--pty|--no-pty]
        [--memory LIMIT|--no-memory-limit] [--swap LIMIT|--no-swap-limit]
        [--dry-run] COMMAND [ARGS...]
```

```bash
agm run claude                      # the sandbox profile and limits configured for claude
agm run --memory 8G npm test        # a tighter memory limit
agm run --no-sandbox make           # no sandbox, no limits
```

Arguments after `COMMAND` are passed as separate values, including quoted strings with
spaces (for example, `agm run cmd "AA BB CC"`).

`agm run` exits with the command's exit status: as from a shell, 127 when the command is not
found, 126 when it cannot be executed, and 128+N when signal N kills it. It exits 1 when the
sandbox cannot be prepared.

## Options

- `--no-sandbox`: run directly without `srt`, skipping sandbox settings discovery and
  patching. Memory and swap limits then apply only when given explicitly.
- `-f`, `--file SETTINGS`: use one settings file directly instead of discovered settings.
- `--no-patch`: do not append the project's notes, scripts, and dependencies directories and
  the repository `.git` path to `filesystem.allowWrite`. They are appended when the command runs
  inside a project.
- `--pty` / `--no-pty`: enable or disable the controlling pseudo-terminal; enabled by
  default and allocated only when stdin and stdout are terminals.
- `--memory LIMIT`: set `MemoryMax=LIMIT`; defaults to `32G` in sandbox mode. `0` means a
  zero memory limit; `unlimited` means no memory cap.
- `--swap LIMIT`: set `MemorySwapMax=LIMIT`; defaults to `0` in sandbox mode. `unlimited`
  means no swap cap.
- `--no-memory-limit`: do not set `MemoryMax`.
- `--no-swap-limit`: do not set `MemorySwapMax`.

## Resource limits

Limits are applied by running the command in a delegated `systemd-run --user --scope`; the
bootstrap exports `SANDBOX_CGROUP` and enables the memory controller for descendant
cgroups.

Each limit is the first of: the command-line flag, `[run.<command>]`, `[run]`, the built-in
default (`32G` memory, `0` swap).

`LIMIT` grammar (both flags, whitespace-trimmed): `infinity` or `unlimited`, a percentage
(`N%`), or whitespace-separated `<number>[KMGTPE][B]` groups with case-sensitive suffixes.

## Configuration

`agm run` reads the `[run]` tables of the merged [`config.toml` layers](config.md#config-files):

| Key | Meaning |
|---|---|
| `[run].memory` | Default `MemoryMax` for sandboxed runs |
| `[run].swap` | Default `MemorySwapMax` for sandboxed runs |
| `[run].pty` | Whether interactive runs receive a controlling pseudo-terminal; defaults to `true` |
| `[run.<command>].memory` | Per-command `MemoryMax` override |
| `[run.<command>].swap` | Per-command `MemorySwapMax` override |
| `[run.<command>].pty` | Per-command pseudo-terminal override |
| `[run.<command>].alias` | A command line that replaces the invoked command name before execution; the invocation's arguments follow it |

```toml
[run]
memory = "16G"

[run.claude]
alias = "claude --dangerously-skip-permissions"
```

`<command>` is the last path component of the command as invoked, before alias replacement:
`claude` for both `agm run claude` and `agm run /usr/bin/claude`.

## Sandbox settings

A settings file is a JSON object of
[`srt`](https://github.com/anthropic-experimental/sandbox-runtime) settings, chiefly the `network`
and `filesystem` policies. It is checked before the command runs:

- Any other content, or a bad value of a known key (`null` included), is an error.
- A policy list that no settings file has is empty: without `network.allowedDomains`, no domain
  is allowed.
- An unknown key is passed on to `srt` with a warning.

Settings are resolved as follows:

- Per settings directory: prefer `<command>.json`, else the aliased command's settings
  file, else `default.json`. Finding none in any directory is an error.
- Merge the matching files in this order (later over earlier):
    1. `<AgM-home>/sandbox/`, with the AgM home selected as for
       [`config.toml`](config.md#config-files);
    2. the project sandbox config directory, `<project-config-dir>/sandbox/`;
    3. `./.sandbox/`.
- `network` and `filesystem` are merged by key; their list-valued keys are appended and
  deduplicated in precedence order.
- Later `network.deniedDomains` entries remove matching earlier `network.allowedDomains`
  entries; later `filesystem.denyRead` and `filesystem.denyWrite` entries remove matching
  earlier `filesystem.allowRead` and `filesystem.allowWrite` entries.
- Any other top-level key, such as `allowPty` or `ignoreViolations`, replaces the earlier value.

## AgL calls

An AgL agent call's `sandbox = Sandbox(...)`, or `sandbox = Some(Sandbox(...))` on `exec` or `shell`
(see [`sandbox`](../agl/reference/agent-calls.md#sandbox) and
[Spawn parameters](../agl/reference/shell-execution.md)), shares this machinery:

- **Limits.** It resolves memory and swap from the same `[run.<name>]` → `[run]` →
  built-in chain, keyed by the real command name (the agent's executable, or a shell
  command's first word), never the agent's configured name or `sh`.
- **Settings.** It resolves settings through the same discovery and merge chain. It never
  has an alias to fall back to, so an unmatched name goes straight to `default.json`.
- **Aliases and `pty`.** `[run.<command>].alias` and `.pty` are read only by `agm run`
  itself; AgL calls never remap commands through aliases.
- **Terminal.** Sandboxed `ask`, `exec` and `shell` capture output without a pseudo-terminal. `chat`
  inherits the terminal and allocates a controlling pseudo-terminal inside its sandbox; it
  uses the same resource-limit and settings resolution as `ask`.

## Agent notes

- **Codex.** Sandboxed Codex launches include `--no-daemon`, keeping execution inside the
  sandbox instead of connecting to a shared host daemon. This applies after alias
  resolution and also to AgL agent calls, sessions, and interactive chats. Codex must
  support `--no-daemon`; a version without it fails to launch rather than using a host
  daemon.
- **Pi.** The bundled `pi.json` profile sets `network.allowAllUnixSockets` so Pi extensions
  can create local IPC sockets. On Linux, SRT's seccomp filter cannot allow Unix sockets by
  path, so this permission is necessarily all-or-nothing; filesystem policy still controls
  which socket paths Pi can create or access.
