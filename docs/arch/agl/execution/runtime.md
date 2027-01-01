# AgL Host Runtime

The runtime package is the eval-free services layer: agents and sessions, codecs, host-value decoding, rendering, serialization, tracing, processes, and the Python FFI registry. It imports neither the evaluator nor the pipeline, and builds on the shared agent and core layers.

## Agents and Sessions

`runtime/agents.py` and `runtime/sandbox_values.py` convert AgL agent and sandbox values into host specs. `runtime/sessions.py` defines the session-host protocol the evaluator drives; the shared agent service implements it ([agents.md](../../agents.md)), and hosts without that service use a dispatcher-backed fallback.

## Codecs

Strict parsing and lenient recovery are separate: only agent and shell output may use the lenient codec (`runtime/codec.py`), while casts and value parsing are always strict. JSON from any source is validated against the schema of a type descriptor and becomes values through one typeless decode walk (`runtime/convert.py`). An agent's native structured output does not replace that validation.

## Rendering and Serialization

One renderer (`runtime/render.py`) serves interpolation, `print`, casts to text, REPL echo, and host messages, and one serializer (`runtime/serialize.py`) emits all JSON. Values carry no names, so every render site receives a `ValueDescriptors` view of the compiled program. Custom `Show` instances reach the renderer through callbacks the evaluator supplies (`eval/showing.py`).

## Host-Backed Values and Tracing

`builtin var` bindings are identified by module, scope path, and name. Root `std/config` bindings are engine settings with live effects ([hosting.md](../hosting.md#engine-settings)); others are ambient values a host may seed. The trace store (`runtime/trace.py`) writes best-effort JSONL of observable effects, never of ordinary evaluation.

## Host Sessions and Processes

A `HostSession` (`runtime/host_session.py`) bundles one agent-session host, the companion state, and one `ProcessHost`, and gives them one teardown order: processes first, then agent sessions, then companion state. An interpreter owns one unless its host supplies it; the REPL supplies one across entries.

`ProcessHost` (`runtime/processes.py`) is the mechanism behind `std/ps`: forked children that run a callable and report an opaque outcome. It knows no AgL values.

- Forking requires a single Python thread, so any helper thread must end first, as the artifact cache's cleanup does.
- A child leads its own process group, and termination signals the whole group. No child outlives the session it was forked in unless detached.
- Other services carry their state across a fork as *fork participants* (`runtime/fork_participants.py`): standard streams, companion state, and agent sessions.
- Signals are held across ownership changes and taken only in blocking waits ([core.md](../../core.md)).

## Effect Policy

A `HostSession` may carry an `EffectPolicy` (`runtime/effect_policy.py`) that makes each kind of effect (agents, shell, HTTP) blocked, real, or faked by an AgL handler. The host uses it to run program code outside a run ([hosting.md](../hosting.md#running-program-code-for-the-host)), and tests run under a `TestContext`, the policy that `std/test` changes. The policy is consulted where an effect leaves AgL: the evaluator for the shell, the session host for agents, and any companion that sends requests itself.

## Code Entry Points

- `src/agnette/agl/runtime/agents.py`, `sessions.py`, `request.py`, `sandbox_values.py`, `host_agents.py` — agent dispatch, the session protocol, requests, sandbox operands, agent services for companions.
- `src/agnette/agl/runtime/arguments.py`, `param_resolution.py`, `value_decode.py`, `slot_reading.py`, `parse_origin.py`, `engine_config.py` — host parameters and host-value decoding ([hosting.md](../hosting.md)).
- `src/agnette/agl/runtime/codec.py`, `convert.py`, `schema_check.py`, `descriptors.py` — output parsing, decoding, schema checks that load `jsonschema` only to word a violation, descriptor composition.
- `src/agnette/agl/runtime/render.py`, `serialize.py`, `messages.py`, `option.py` — rendering, JSON, shared error wording, `Option` construction.
- `src/agnette/agl/runtime/trace.py`, `host_settings.py`, `types.py` — tracing, live settings, host types.
- `src/agnette/agl/runtime/host_session.py`, `processes.py`, `process_records.py`, `fork_participants.py` — host sessions, processes, outcome records, fork participants.
- `src/agnette/agl/runtime/effect_policy.py`, `test_context.py`, `test_sessions.py` — effect control, and the policy and sessions of tests.
- `src/agnette/agl/runtime/externs.py`, `boundary.py`, `transfer.py`, `type_contracts.py`, `return_check.py` — the FFI ([ffi.md](ffi.md)); `host_fs.py`, `host_text.py` — helpers shared by standard-library companions.
