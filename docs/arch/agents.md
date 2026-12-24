# AgL Agent Runtime

AgL runs native agents and custom commands through a shared subprocess and session layer that owns command construction, prompt delivery, sandbox preparation, output capture, and conversation lifecycles. AgL orchestrates agents from typed programs through this layer ([agl/index.md](agl/index.md)).

## Agent Specs and the Runner

- An agent is an immutable host *spec* (`agent/spec.py`): one per native kind, each building its own argv and permission-mode flags, plus a verbatim custom command. AgL's `Agent` enum decodes into this catalog.
- The runner (`agent/runner.py`) delivers rendered prompts (placeholder, `@<path>` argument, or stdin), prepares the sandbox ([sandbox.md](sandbox.md)), captures output, and enforces an idle timeout.
- Interactive chats reuse the spec's interactive argv; they inherit the terminal, with no capture or idle timeout.

## Host Agent Values

Every CLI token or TOML string typed as `Agent` (including `--agent`) decodes through the shared host value decoder: tagged JSON, AgL value syntax, compact shorthand (`agent/values.py`: `claude[/MODEL][@EFFORT]`, `pi[/PROVIDER[/MODEL]][@EFFORT]`, …), else a verbatim command.

## Agent Defaults

Empty native fields (Pi provider, model, effort) are filled when an agent is *used*, from the most specific `[agent.<cli>[.<provider>][.<model>]]` table (`agent/spec_defaults.py`). The same lookup yields the agent's default `sandbox`, which applies to calls omitting `sandbox` and ranks just above `[exec]` ([config.md](config.md)), and bounds Claude's wait for background subagents, which is otherwise unlimited. AgL hosts validate `[agent]` strictly at startup (`agm test`: when a test allowing real agents first needs it) and pass both lookups to the interpreter as host services.

## Dispatch and Sessions

Every AgL `ask` dispatches through a session; a one-shot call opens an ephemeral one. `SessionService` (`agent/session/service.py`) gives one backend-neutral lifecycle for continuing conversations: opaque handles, backend instances, and release of every owned process at the command or interpreter boundary. Permission mode, sandbox limits, and environment are fixed when a session opens. Two backend families implement it:

- **CLI adapters** map the lifecycle to each agent CLI's create/continue/chat/compact/fork flags, preparing a fresh sandboxed command per prompt.
- **Pi RPC** owns one persistent streaming JSONL child process (`agent/session/rpc.py`), pumped on the calling thread without helper threads.

Structured responses carry a per-ask schema: `agent/output_schema.py` adapts closed schemas to Claude's and Codex's native response-schema flags, and every other case uses prompt instructions. The schema is a request, not a guarantee: a nonconforming answer is still a reply, which AgL validates and retries.

Sessions belong to the process that opened them: in a forked child every inherited session is inert and the default session reopens fresh unless carried. **Portable sessions** let a fork carry chosen sessions into its child: a backend snapshots a conversation as data only (`PortableSession`, `agent/session/protocol.py`), and the child materializes an independent backend from it on first use. Backends without a native fork (Codex, custom commands) refuse.

`agl/runtime/sessions.py` defines the firewall-safe host protocol the evaluator drives; `AglSessionHost` (`agent/session/service.py`) adapts the service to it, and hosts without a session service wrap a plain dispatcher (`AgentDispatcherSessionHost`). The `agnette.agent.session` package `__init__` is empty, so the AgL runtime uses the protocol without loading the service.

## Code Entry Points

- `src/agnette/agent/spec.py`, `values.py`, `spec_defaults.py` — specs, host shorthand, configured defaults.
- `src/agnette/agent/runner.py`, `transport.py` — prompt delivery, sandboxed execution, run results, transport diagnostics; `stream.py`, `output_schema.py` — structured output streams and native response schemas.
- `src/agnette/agent/session/` — session protocol, service, CLI adapters, Pi RPC backend.
- `src/agnette/agl/runtime/agents.py`, `host_agents.py`, `sessions.py` — AgL host services that resolve agents and dispatch calls.
