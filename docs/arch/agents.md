# AgL Agent Runtime

AgL runs native agents and custom commands through a shared subprocess and session layer that owns command construction, prompt delivery, sandbox preparation, output capture, and conversation lifecycles. AgL orchestrates agents from typed programs through this layer ([agl/index.md](agl/index.md)).

## Agent Specs and the Runner

- An agent is an immutable host *spec* (`agent/spec.py`): one per native kind, each building its own argv, plus a verbatim custom command. AgL's `Agent` enum decodes into this catalog.
- `agent/spec.py` holds each native CLI's permission-mode flag table (`PermissionMode`: native, unrestricted, none); session adapters attach native response-schema flags, and sandbox preparation adds `--no-daemon` for Codex.
- The runner (`agent/runner.py`) delivers rendered prompts (placeholder, `@<path>` argument, or stdin), prepares the sandbox from a `SandboxRun` ([sandbox.md](sandbox.md)), captures output, and enforces an idle timeout. Results keep streams undecoded until their text is needed. Arguments interpolate `%{name}` holes through `util/interp.py`.
- Interactive chats are ordinary stdlib externs reusing spec-owned interactive argv builders; they inherit the terminal, with no capture or idle timeout. A session chat (`SessionOperations.chat`) runs the spec's session variant of that argv through the runner's interactive mode.

## Host Agent Values

Every CLI token or TOML string typed as `Agent` (including `--agent`) decodes through the shared host value decoder: tagged JSON, AgL value syntax, compact shorthand (`agent/values.py`: `claude[/MODEL][@EFFORT]`, `pi[/PROVIDER[/MODEL]][@EFFORT]`, …), else a verbatim command.

## Agent Defaults

Empty native fields (Pi provider, model, effort) are filled when an agent is *used*, from the most specific `[agent.<cli>[.<provider>][.<model>]]` table (`agent/spec_defaults.py`). The same lookup on the resolved spec yields its `sandbox` text, which hosts decode like the `sandbox` setting (`agl/runtime/engine_config.py:agent_sandbox_resolver`) for calls omitting `sandbox`; the host passes that resolver only while `std/config::sandbox` ranks at `[exec]` or below, and the interpreter drops it on a source `sandbox` write (`agm/cli_support/engine_seeds.py:host_agent_sandbox_resolver`). AgL hosts validate `[agent]` strictly at startup and pass both resolvers to the interpreter as host services.

## Dispatch and Sessions

Every AgL `ask` dispatches through a session: a one-shot call opens an ephemeral session. Production hosts back sessions with `SessionService`, so asks run through its CLI adapters or Pi RPC; `agl/runtime/agents.py:value_driven_agent_factory` is the dispatcher only for hosts without a session service. A decoded `AgentRequest` carries the call's evaluated environment.

Structured responses carry a per-ask schema through `AglSessionHost` and `SessionAskRequest`. `agent/output_schema.py` adapts closed schemas for Claude and Codex; adapters unwrap native results before AgL validation. Pi, custom commands, unconstrained JSON, open dictionaries, and optional fields use prompt instructions.

`SessionService` (`agent/session/service.py`) gives one backend-neutral lifecycle for continuing conversations: opaque handles, backend instances, and release of every owned process at the command or interpreter boundary. `SessionService.ask` resends an ask whose `SessionAskError` is `server_overloaded` with backoff (`OVERLOAD_RETRY_DELAYS`). Permission mode, sandbox limits, and environment are fixed when a session opens, with no per-ask override. Two backend families implement it:

- **CLI adapters** map the lifecycle to each agent CLI's create/continue/chat/compact/fork flags, preparing a fresh sandboxed command per prompt. Codex always runs with `--json`; a failure it reports there replaces the stderr tail.
- **Pi RPC** owns one persistent streaming JSONL child process (`agent/session/rpc.py`); one `poll`-driven pump on the calling thread multiplexes stdin writes with stdout/stderr reads, so the backend starts no Python thread; signals wake the pump and its stderr echo (`core.signals`), so Ctrl-C is prompt without an idle deadline, even on a stalled terminal; an interrupted start or close still terminates the child and closes its pipes at once. A chat closes the process, lends the session id to the Pi CLI adapter, then resumes it in a new process.

Sessions are owned by the process that opened them: in a forked child every inherited session is inert (its backend drops only its descriptor copies, never the shared process), the default session reopens fresh, and sweeps close only the child's own sessions. Close and reset sweeps defer termination signals until every eligible session has had a close attempt.

**Portable sessions** let a fork carry chosen sessions into its child. `SessionBackend.portable()` snapshots a conversation as a `PortableSession` (`agent/session/protocol.py`): data only, holding no process or descriptor, so it crosses `os.fork` by memory inheritance and needs no release. `materialize()` opens the child's own backend, independent of its source, on first use:

- **CLI adapters** (Claude, Pi): the snapshot is the data-only native fork; `materialize()` returns it. Backends without a native fork (Codex, custom commands) raise `SessionHostError` for the `fork` operation.
- **Pi RPC**: a temporary Pi process resumes the session and clones it, and the clone's id is the snapshot; the parent's process is untouched. `materialize()` spawns a Pi process resuming that id (verified), so the child is its OS parent.

`SessionService.portable(handles)` returns a `PortableSet` (snapshots by handle, plus the default handle if listed) and rejects unknown, closed or foreign handles. Every snapshot is taken from a live backend, so a handle the caller never used is materialized first and passing a snapshot on yields an independent one. `enter_forked_child(portables)` rebinds each listed handle to the service's entry for its lazily materialized snapshot, which a child that never uses it neither opens nor closes; the default handle is the snapshot if listed, else it reopens fresh. `SessionParticipant` (`agl/runtime/fork_participants.py`) takes the snapshots in `prepare` and installs them in the child; `std/ps::fork`'s `sessions` argument supplies the handles (`Session.id`) through `ProcessHost.fork`, and a `SessionHostError` reaches AgL as `SessionError` ([agl/execution/ffi.md](agl/execution/ffi.md)); `AgentDispatcherSessionHost` has no fork and refuses any listed session. The `agnette.agent.session` package is empty, so the AgL runtime uses the protocol without loading the service.

A handle reports whether later prompts continue the conversation, which decides whether the evaluator sends a short corrective follow-up or a full prompt. Each spec names its default transport. `agl/runtime/sessions.py` defines the firewall-safe host protocol; `AglSessionHost` (`agent/session/service.py`) adapts the service to it.

## Code Entry Points

- `src/agnette/agent/spec.py`, `values.py`, `spec_defaults.py` — specs, host shorthand, configured defaults.
- `src/agnette/agent/runner.py` — prompt delivery, sandboxed execution, run results.
- `src/agnette/agent/session/` — session protocol, service, CLI adapters, Pi RPC backend.
- `src/agnette/agl/runtime/agents.py`, `host_agents.py`, `sessions.py` — AgL host services that resolve agents and dispatch calls.
