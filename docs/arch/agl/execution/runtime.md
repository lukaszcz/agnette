# AgL Host Runtime

The runtime package is the eval-free services layer: agent dispatch and session bridging, codecs, parameter conversion, host-environment types, rendering, serialization, tracing, processes, and the Python FFI registry. It imports neither the evaluator nor the pipeline, and builds on the shared agent and core layers.

## Agents and Sessions

- `runtime/agents.py` converts between `Agent` values and host specs: host requests carry the spec, while AgL `Session`/`AgentRequest` values keep the `Agent` value ([../../agents.md](../../agents.md)).
- `runtime/sessions.py` defines the session-host protocol the evaluator drives (implemented by the shared service's `AglSessionHost`) and a dispatcher-backed fallback host.
- `runtime/sandbox_values.py` decodes `sandbox` operands into host permission modes and `SandboxLimits` ([../../sandbox.md](../../sandbox.md)).

## Codecs

`runtime/codec.py` keeps strict parsing and lenient recovery separate: agent and shell output use the configured policy, while casts and value parsing are always strict. Output contracts and cast decoders consume the typeless schemas and decode walks held by type descriptors. Session hosts use native response schemas where the agent supports them and prompt instructions otherwise; AgL validation and parse retries apply either way. Every JSON/TOML decoder reads numbers exactly and rejects non-finite values and duplicate object keys.

`parse` of a planned type follows the plan beside the decode walk (`runtime/slot_reading.py`): the text's form (JSON or value syntax) is chosen first, then each slot is read once. Successful slot readings retain their typed values and sharing through validation. Casts from `json` and agent or shell output carry no plan.

## Rendering and Serialization

- **Values carry only identity and data.** Display names, field labels, and signatures come from a `ValueDescriptors` view of the compiled program, threaded to every render site (evaluator, FFI, REPL).
- **One renderer** (`runtime/render.py`) serves interpolation, `print`, `as text`, REPL echo, and host messages. Custom `Show` instances reach it through its `Shows` callbacks (`eval/showing.py`); host messages enter through `IrInterpreter.show_for_host`, which leaves `<Type>` where `show` fails. Fields are normalized to declaration order at construction, so rendering, JSON, and equality agree without type information.
- **Plan-directed JSON** (`runtime/serialize.py`) follows encode plans from `type_derivation.py`; **decoding** (`runtime/convert.py`) builds values from the typeless decode schema.
- **Descriptor composition** (`runtime/descriptors.py`) instantiates descriptor templates at run time with the derivation lowering uses ([lowering.md](lowering.md#the-ir)).
- **Trait values** are opaque: they have no equality or JSON form and cross the extern boundary as handles.
- **Accepted host values** are remembered on disk per schema (`runtime/accepted_values.py`), so repeated runs skip schema validation.
- **Error wording** for schema violations is shared by agent and shell output, casts, and host values.

## Host-Backed Values and Tracing

`builtin var` bindings are identified by module, scope path, and name. Root `std/config` bindings are engine-setting registers with live effects ([../hosting.md](../hosting.md)); others are ambient values a host may seed (e.g. the environment snapshot). The trace store (`runtime/trace.py`) writes best-effort JSONL for run boundaries, `print`, agent requests and responses, shell executions, escaping exceptions, and companion trace records — never ordinary evaluation.

## Process Host

`runtime/processes.py` is the eval-free `ProcessHost` behind `std/ps`: `os.fork`ed children (forking requires a single Python thread) that run a callable and report an opaque outcome over a private pipe. It knows no AgL values.

- **Lifetime.** A child leads its own process group. Termination signals the group, drains until a shared deadline, then kills stragglers; a child tears down its own children the same way with half the grace and, once terminated, bounds its other subprocess stops (`core/process.py`). Terminations and subprocess stops fit the parent's deadline; cleanup that outlasts the grace period is killed and can orphan descendants. `scope()` terminates the processes forked inside it when it exits by an exception. `start_termination` begins one without waiting; later waits complete it.
- **Session end.** `end` either settles — awaiting attached processes and reporting unconsumed failures — or terminates them. Child exception summaries identify the type without invoking user `Show`.
- **Fork participants** (`runtime/fork_participants.py`) extend a fork with other services' state: stdio flushing, companion state ([ffi.md](ffi.md)), and agent-session ownership ([../../agents.md](../../agents.md)).
- **Signals** are held across ownership changes and taken only in blocking waits ([../../core.md](../../core.md)).

`runtime/host_session.py` bundles one session host, companion state bag, and `ProcessHost` as a `HostSession`. An interpreter owns one unless supplied; the REPL supplies one across entries. Teardown ends processes, then closes agent sessions, then companion state.

## Effect Policy

A `HostSession` given an `EffectPolicy` (`runtime/effect_policy.py`) restricts the effects of the AgL code it runs. Each effect kind is blocked, real or faked by an AgL handler; a running handler sees the unfaked states. A blocked effect raises `BlockedEffectError`, and is logged if the policy has a log. `blocked_policy(use)` blocks agents and HTTP and leaves the shell real. The seams:

- **Shell** — the evaluator's `exec` and `shell` (`eval/effects.py`).
- **Agents** — the session host: `PolicySessionHost` holds sessions in memory and refuses or fakes their agent, `std/agent::chat` included.
- **HTTP** — the companions sending requests: `std/http`, which a fake can answer, and `sysone/jev`, which is refused unless HTTP is real.

## Test Context

A test runs under a `TestContext` (`runtime/test_context.py`), the policy `std/test` changes: agents and HTTP are blocked by default, the shell is real. Its session host (`runtime/test_sessions.py`) keeps each session fake (`PolicySessionHost`) or real (the embedder's `RealAgents`, from `agm.cli_support.real_agents`) as it was opened. The calls a fake receives (recorded by `std/test`) and the refusals are logged in files (`agnette.core.record_log`) shared with forked processes.

## Code Entry Points

- `src/agnette/agl/runtime/agents.py`, `sessions.py`, `request.py`, `sandbox_values.py` — agent dispatch, sessions, requests, sandbox operands; `host_agents.py` — companion agent services.
- `src/agnette/agl/runtime/arguments.py`, `param_resolution.py`, `value_decode.py`, `engine_config.py` — argument binding, host parameter ranking and decoding, host-value decoding, engine settings ([../hosting.md](../hosting.md)); `parse_origin.py` — `ParseOrigin` values of host input.
- `src/agnette/agl/runtime/codec.py`, `convert.py`, `render.py`, `serialize.py`, `descriptors.py`, `accepted_values.py`, `messages.py` — output parsing, conversion, rendering, JSON serialization, descriptor composition, the accepted-value cache, shared error wording.
- `src/agnette/agl/runtime/trace.py`, `host_settings.py`, `types.py`, `option.py` — tracing, live settings, host types, `Option` construction.
- `src/agnette/agl/runtime/processes.py`, `process_records.py`, `fork_participants.py`, `host_session.py` — processes, outcome records, fork participants, and shared service ownership.
- `src/agnette/agl/runtime/effect_policy.py`, `test_context.py`, `test_sessions.py` — effect control, and the policy and fake or real sessions of tests.
- `src/agnette/agl/runtime/externs.py`, `boundary.py` — the FFI ([ffi.md](ffi.md)); `host_fs.py`, `host_text.py` — helpers shared by standard-library companions.
