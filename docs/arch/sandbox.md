# Sandboxed Execution

Commands run inside a sandbox with an explicit filesystem and network policy and optional memory limits. `agm run` is the CLI entry point; the preparation library is an in-process API shared by every sandboxing caller: agent runs, sessions, and AgL `exec` and `shell`.

## Preparation Library

- **A request** describes one sandboxed invocation. It separates the command's working directory from the directory where sandbox configuration resolves, so the directory a command works on can never supply the settings that confine it.
- **Preparation** turns a request into a ready-to-run command with its cleanup, and is the one place memory limits resolve. It never prints or exits; callers present its typed errors and warnings.
- **The context** bundles the ambient inputs of non-CLI callers and reports each warning once. A host builds one lazily and shares it between its agent and shell services.

## Backends and Settings

`SandboxBackend` is the seam for isolation methods; the shipped implementation delegates to the external `srt` tool. Settings files are selected by a profile name derived from the command, checked against the settings `srt` knows, and merged across the AgM home, the project, and the invocation directory. Inside a project they are extended so that commands can write to its shared directories. User-visible rules are in [the command reference](../commands/run.md).

## `agm run`

`commands/run.py` is a thin client: it maps flags and config to a request, prepares it, and runs the result in the foreground or prints it under `--dry-run`. Interactive commands get a controlling terminal through a PTY relay; captured calls do not use it.

## Code Entry Points

- `src/agnette/sandbox/request.py`, `prepare.py` — data types; preparation and limit resolution.
- `src/agnette/sandbox/backend.py`, `srt.py`, `profile.py` — backend protocol, SRT backend, profile names.
- `src/agnette/sandbox/pty.py` — controlling-terminal relay.
- `src/agnette/agm/commands/run.py` — `agm run`; `src/agnette/config/sandbox/` — settings discovery, checking (`schema.py`), and merging.
