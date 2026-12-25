# Sandboxed Execution

Commands run inside a sandbox with an explicit filesystem/network policy and optional memory limits, giving agent-driven and untrusted commands least privilege by default. `agm run` is the CLI entry point; the preparation library is an in-process API shared by every sandboxing caller (agent runs, sessions, AgL `exec` and `shell`).

## Preparation Library

- **Requests** (`request.py`) are a leaf data layer: `SandboxLimits` is the command-independent shape an AgL `Sandbox` value decodes to, and a `SandboxRequest` separates the command's working directory from the directory where sandbox configuration resolves.
- **Preparation** (`prepare.py`) turns a request into a prepared command — resource-limit prefix, optional PTY relay, backend wrapper — and is the one place memory limits resolve (explicit value → `[run.<name>]` → `[run]` → built-in default). It never prints or exits; it raises typed errors.
- **Context.** `SandboxContext` bundles the ambient inputs (home, project, cwd, run config) for non-CLI callers. A host builds one lazy context and shares it across its agent and execution services, so sandbox config loads at most once per invocation.
- Interactive agent chats use the PTY relay; captured calls do not.

## Backends

`backend.py` defines the `SandboxBackend` protocol; `srt.py:SrtBackend` is the shipped implementation, delegating isolation to the external `srt` tool. `profile.py` derives the profile name — selecting the per-command settings file and `[run.<name>]` overrides — from an executable path or a shell command's first word.

## Settings Resolution

Settings files are looked up in the AgM home's `sandbox/`, the project's `config/sandbox/`, and `.sandbox/` under the configuration cwd. A per-command file is selected by profile name, falling back to a default; sections merge by key, lists append, and later deny lists subtract from earlier allow lists. An explicit settings file bypasses the lookup. Inside a project the result is patched to allow writes to the notes, scripts, deps, and `repo/.git` directories unless patching is disabled.

## `agm run`

`commands/run.py` is a thin client: it maps flags and config to a request (command aliases apply here only), prepares it, and runs the result in the foreground or prints it under `--dry-run`. Interactive commands use the PTY relay by default; sandbox and PTY can each be bypassed.

## Code Entry Points

- `src/agnette/sandbox/request.py`, `prepare.py` — data types; preparation and limit resolution.
- `src/agnette/sandbox/backend.py`, `srt.py`, `profile.py` — backend protocol, SRT backend, profile names.
- `src/agnette/sandbox/pty.py` — controlling-terminal relay.
- `src/agnette/agm/commands/run.py` — `agm run`; `src/agnette/config/sandbox/` — settings discovery and merging.
