# AgL Agent Runtime

AgL programs run native agents and custom commands through one shared subprocess and session layer, `agnette.agent`. It owns command construction, prompt delivery, sandboxing, output capture, and conversation lifecycles; the AgL runtime only decides what to ask ([agl/index.md](agl/index.md)).

## Agent Specs and the Runner

- An agent is an immutable host *spec*: one per native kind, each building its own command line, plus a verbatim custom command. AgL's `Agent` values decode into specs.
- The runner delivers a rendered prompt, prepares the sandbox ([sandbox.md](sandbox.md)), captures output, and enforces the idle timeout. It reports every outcome as a value; callers map failures to their own errors.
- Interactive chats inherit the terminal, with no capture or idle timeout.

Every CLI or TOML value typed as `Agent` goes through the shared host-value decoder ([agl/hosting.md](agl/hosting.md)), which adds a compact agent shorthand and otherwise reads the text as a command.

## Agent Defaults

The `[agent]` configuration tables fill the empty fields of a native spec and supply its default sandbox. They apply when an agent is *used*, never when its AgL value is built, so AgL values stay independent of configuration. Precedence is in [config.md](config.md).

## Sessions

Every AgL `ask` dispatches through a session; a one-shot call opens an ephemeral one. `SessionService` gives all backends one lifecycle: it hands out opaque handles and releases every process it owns when the command ends. Permission mode, sandbox, and environment are fixed when a session opens. There are two backend families:

- **CLI adapters** map the lifecycle to each agent CLI's own flags and start a fresh process per prompt.
- **Pi RPC** keeps one streaming child process per session.

Two rules shape the layer:

- **Native response schemas are a request, not a guarantee.** Closed output schemas are passed to agents that support them, and prompt instructions cover the rest; AgL validates and retries either way.
- **Sessions belong to the process that opened them.** A forked child receives only the conversations explicitly carried into it, as data-only snapshots of backends that can fork.

The AgL evaluator drives sessions through a protocol defined on the AgL side; the service adapts to it, so the runtime never loads the service.

## Code Entry Points

- `src/agnette/agent/spec.py`, `values.py`, `spec_defaults.py` — specs, host shorthand, configured defaults.
- `src/agnette/agent/runner.py`, `transport.py` — prompt delivery, sandboxed execution, transport diagnostics; `stream.py`, `output_schema.py` — structured output streams and native response schemas.
- `src/agnette/agent/session/` — session protocol, service, CLI adapters, Pi RPC backend.
- `src/agnette/agl/runtime/agents.py`, `host_agents.py`, `sessions.py` — the AgL side: agent decoding, companion services, the session-host protocol.
