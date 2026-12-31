# Agent Calls

[← Index](index.md)

An agent call sends a rendered prompt to a host-provided agent and yields a
**typed** result. Call the built-in `ask` function directly, or select it as a
method on the `Agent` value that should receive the request:

```agl
record Review
  approved: bool
  issues: array[text]

program def main(artifact: text) -> unit =
  let reviewer = AgentClaude("sonnet", "medium")
  let summary = ask "Summarize %{artifact} in one paragraph."
  let review: Review = reviewer.ask("Review this artifact:\n%{artifact}")
  print(summary)
  if not review.approved => print(review.issues)
```

The type a call must produce — `text` for `summary`, `Review` for `review` — is
its [target type](#target-types-types-as-contracts). It decides how the reply
is requested, parsed, and validated.

## `ask` — the agent call function

`ask` is a built-in function with this effective call signature:

```text
@arg-named
ask[T]{Decodable[T]}(@arg-pos prompt: text, agent: Agent = std/config::agent,
       format: text = "", strict-json: bool = false,
       parse-error-retries: int = std/config::parse-error-retries,
       sandbox: AgentSandbox = default-sandbox(agent),
       env: Environ = std/env::environ) -> T
```

- **`T`** is the [target type](#target-types-types-as-contracts).
- **`prompt`** is positional-only. Every other parameter is optional and
  named-only; see [Named parameters](#named-parameters).
- **Two defaults are shorthand.** Omitting `agent` runs the call in the
  [default session](#the-default-agent) instead of reading `std/config::agent`
  at the call, and omitting `strict-json` applies the `std/config::strict-json`
  setting instead of `false` ([`strict-json`](#strict-json)).

`ask` is a built-in call name ([Keywords](lexical-structure.md#keywords)); it
remains legal as a field or method name.

### Call forms

An agent call always runs in a [session](#sessions), which holds one
conversation with one agent. The call form selects the session:

| Form | Session and conversation | `sandbox` and `env` |
| ---- | ------------------------ | ------------------- |
| `ask(prompt)` — free `ask` without `agent` | the [default session](#the-default-agent): one conversation shared by every such call of the run | fixed when the default session opens; passing either is a static error |
| `ask(prompt, agent = a)` or `a.ask(prompt)` — an explicit agent | a short-lived session opened for this one call and closed after it; only the call's own [parse retries](#parse-retries) share it | per call |
| `s.ask(prompt)` — an explicit session `s` ([`Session::ask`](#sessionask)) | the conversation of `s` | fixed when `s` opens; not parameters |

`a.ask(prompt, …)` is the method `Agent::ask(self, prompt, …)`, with the
parameters of `ask` except `agent`. Every form accepts a contextual or explicit
`::[T]` target and the parse options `format`, `strict-json`, and
`parse-error-retries`.

### `ask` as a function value

Referenced without a call, `ask`, `reviewer.ask`, and `session.ask` are
`text -> T` function values with default options, `T` defaulting to `text`
([Built-in functions](functions.md#built-in-functions)). To set other
options, use a [partial application](functions.md#partial-application):

```agl
record Review
  approved: bool

program def main() -> unit =
  let reviewer = AgentCodex("o3", "high")
  let count: text -> int = ask
  let review = reviewer.ask::[Review]
  let careful: text -> Review = reviewer.ask(?, parse-error-retries = 3)
  ()
```

### Prompt sugar

With no named arguments, the prompt may follow the callee without
parentheses, as a quoted template or a `$` literal ([single-argument
sugar](functions.md#calling-functions)):

```agl
record Review
  summary: text

program def main() -> unit =
  let reviewer: Agent = AgentCommand("reviewer")
  let subject = "the release notes"
  let summary: text = ask $ Summarize %{subject}.
  let review: Review = reviewer.ask::[Review] $
    Review %{subject} and provide a concise summary.
```

### `Session::ask`

```text
@arg-named
Session::ask[T]{Decodable[T]}(self, @arg-pos prompt: text, format: text = "",
                strict-json: bool = false,
                parse-error-retries: int = std/config::parse-error-retries) -> T
```

`session.ask(...)` sends the prompt through that live [session](#sessions).
The session fixes the agent, sandboxing, and environment, so there is no
`agent`, `sandbox`, or `env` argument. Targets, parse options, and output
contracts work as for `ask`; parse retries stay in the session's conversation.

## Agents as values

`Agent` is a built-in enum whose member records select the backend:

```agl
def review-with(agent: Agent, artifact: text) -> text =
  agent.ask("Review this artifact:\n%{artifact}")

program def main(artifact: text) -> unit =
  let reviewers: array[Agent] = [
    AgentClaude("sonnet", "medium"),
    AgentCodex("o3", "high"),
    AgentPi("openai", "gpt-5"), # thinking defaults to ""
    AgentCommand("claude -p"),
  ]
  for reviewer in reviewers do
    print "%{reviewer}:\n%{review-with(reviewer, artifact)}"
  done
```

| Member | Runs |
| ------ | ---- |
| `AgentCommand(command)` | a shell-like command string |
| `AgentClaude(model, thinking)` | the Claude agent CLI |
| `AgentCodex(model, thinking)` | the Codex agent CLI |
| `AgentPi(provider, model, thinking)` | the Pi agent CLI |

Every field except `command` defaults to `""` (`AgentClaude()`,
`AgentPi(thinking = "low")`). An empty field passes no setting to the agent
unless the host configures a default ([agent
defaults](../../commands/agl.md#agent-defaults)); the value itself keeps `""`.
How the host invokes each member is described under [Session
runners](../../commands/agl.md#session-runners).

`Agent` values are ordinary enum data: they can be stored, passed, rendered,
compared, and JSON-encoded. A CLI or TOML value of type `Agent` also accepts
the host's compact forms ([Host Agent
syntax](../../commands/agl.md#host-agent-syntax)).

**`Agent` is decodable.** An `ask` whose target is `Agent`, or a cast of
foreign JSON to `Agent`, can produce an `AgentCommand` whose command the next
call through it spawns. Construct `Agent` values in source, or from trusted
data, when that matters.

### The default agent

Free `ask` — `ask` without `agent` — runs in the **default session**, the
[session](#sessions) that `Session::default()` returns:

- **Opened lazily, once.** Its first use opens it and snapshots
  `std/config::agent`, that agent's [default sandbox](#sandbox), and the
  ambient environment at that moment.
- **Shared.** Every later free `ask` in that run or REPL session continues the
  same conversation with the same agent.
- **Not switched by later writes.** A write to `std/config::agent` or
  `std/config::sandbox` after the first use does not change it. To use another
  agent, pass `agent` or open a session.
- **Initial agent.** The standard library's default `std/config::agent` is
  `AgentPi()`; the host's `--agent` and `[exec] agent` seeds override it, and
  a source write made before the first free `ask` takes effect:

```agl
import std/config

program def main() -> unit =
  std/config::agent := AgentClaude("sonnet", "medium")
  let answer: text = ask("Summarize")
```

## Sessions

A `Session` is one continuing conversation with one agent. Open one explicitly
when several calls or lifecycle operations must share it:

```agl
program def main() -> unit =
  let review = Session::open(AgentClaude("sonnet", "medium"), name = "release")
  let summary = review.ask("Read CHANGELOG.md and summarize it.")
  let risks = review.ask $ Now list the release risks.
  let drafting = review.fork()
  let notes = drafting.ask("Draft release notes that mention those risks.")
  review.close()
  drafting.close()
  print "%{summary}\n\nRisks:\n%{risks}\n\n%{notes}"
```

`Session::default()` returns the [default session](#the-default-agent) that
free `ask` uses.

### Opening a session

```text
Session::open(agent: Agent, transport: Option[SessionTransport] = None, name: text = "",
              sandbox: AgentSandbox = default-sandbox(agent),
              env: Environ = std/env::environ) -> Session
```

- **`transport`** selects how prompts reach the agent: `Some(Cli)`
  (prompt-by-prompt command-line continuation) or `Some(Rpc)` (a persistent RPC
  process). When omitted or `None`, `AgentPi` uses `Rpc` and every other agent
  `Cli`; an explicit-agent `ask` uses the same default. `Rpc` is supported only
  for `AgentPi`; selecting it for another agent raises `SessionError` at open.
- **`AgentCommand`** can hold a conversation only through a `%{SESSION_ID}`
  placeholder in its command ([Session
  runners](../../commands/agl.md#session-runners)). Opening a session, the
  default session included, on a command without one raises `SessionError`; an
  explicit-agent `ask` needs none.
- **`name`** is a display name for the conversation. Support for a non-empty
  `name` depends on the backend.
- **`sandbox`** and **`env`** select the session's sandboxing mode and process
  environment once, at open, with the same meaning as for `ask`
  ([`sandbox`](#sandbox), [`env`](#env)); neither changes for the session's
  lifetime.

A session's `sandbox` field reports its mode. For an opened session it is the
value given at open, and a fork has its parent's. For the default session it
is the mode the session runs under, with a `Sandbox` `settings` path
normalized (trailing separators and `./` segments collapse), so it may differ
textually from the path written.

### Session operations

| Operation | Effect |
| --------- | ------ |
| `ask(prompt, …)` | sends a prompt and returns the typed reply ([`Session::ask`](#sessionask)) |
| `chat(prompt = "")` | hands the terminal to the agent's interactive UI on the session's conversation, sending a non-empty `prompt` first, and returns `unit` when the agent exits; later operations continue the same conversation |
| `compact(instructions = "")` | compacts the conversation, following the optional instructions |
| `reset()` | keeps the session value but starts a fresh conversation |
| `fork()` | returns a new session whose history begins from the parent's and which inherits its sandboxing and environment |
| `stats()` | returns the session's token usage, cost, and context usage |
| `set-name(name)` | sets the display name |
| `close()` | closes the session; idempotent. Any later use of the closed session raises `SessionError` |

`ask`, `reset`, and `close` always work. Support for `chat`, `compact`, `fork`,
`stats`, `set-name`, and a non-empty `name` depends on the backend
([Session runners](../../commands/agl.md#session-runners)); an unsupported
operation raises `SessionError`.

### Sessions and forked processes

A session belongs to the process that opened it. In a process created by
`std/ps::fork`:

- **The parent's sessions are unusable.** Using one raises `SessionError`, and
  the default session is a fresh one.
- **Listed sessions are carried over.** The `sessions` argument of `fork` lists
  the sessions to carry into the child. Each resolves there to a snapshot of
  its conversation at the time of the call, which the child continues under
  the same handle, independently of the parent.
- **The default session is carried only if listed.** The child's default
  session is a snapshot only if `Session::default()` is listed.
- **An uncarriable session fails the fork.** A listed session that is closed,
  inherited or whose backend does not support `fork` makes `fork` raise
  `SessionError` before any child exists.

```agl
import std/ps

def risks(review: Session) -> text = review.ask("List the release risks.")

program def main() -> unit =
  let review = Session::open(AgentClaude("sonnet", "medium"))
  review.ask("Read CHANGELOG.md.")
  let child = ps::fork(fn() => risks(review), sessions = [review])
  let summary = review.ask("Summarize the changes for the release notes.")
  print "%{summary}\n\nRisks:\n%{ps::wait(child)}"
  review.close()
```

## Target types: types as contracts

Every `ask` call has a **target type**, determined from context as expected
types propagate ([Expected-type
propagation](expressions.md#expected-type-propagation)):

1. an explicit `::[T]` type argument,
2. the annotation of the enclosing `let`/`var`,
3. the declared type of the binding in a `:=`,
4. an expected type propagated from a larger expression (for example a
   function parameter type),
5. otherwise **`text`**.

```agl
record Review
  approved: bool
  issues: array[text]

def verdict(review: Review) -> text =
  if review.approved => "approved" else => "rejected: %{review.issues}"

program def main() -> unit =
  let reviewer = AgentClaude()
  let summary = ask "Summarize the changes."                # text: no context
  let files = ask::[array[text]] "List the changed files."  # array[text]: type argument
  print "%{summary}\nFiles: %{files}"
  var review: Review = reviewer.ask("Review the changes.")  # Review: annotation
  if not review.approved =>
    ask "Fix these issues:\n%{review.issues}"               # unit: value discarded
    review := reviewer.ask("Review the fixed changes.")     # Review: type of `review`
  print(verdict(review))
  print(verdict(AgentCodex().ask("Review the changes.")))   # Review: parameter type
```

The target type drives the call's **output contract**:

- the codec that parses the raw output (`text` or `json`),
- a JSON Schema derived from the type,
- format instructions delivered to the agent alongside the prompt,
- validation, corrective retries on failure, and the typed value bound on
  success.

You never write "Return JSON matching …" yourself — the type is the source of
truth. Two targets are special: a `text` target binds the raw output verbatim,
with no parsing or validation, and a [`unit` target](#unit-targets) ignores
the output.

### `unit` targets

A `unit` target has no output contract. The call is dispatched once, its
response is ignored, and the expression evaluates to `()`. A bare `ask` in a
discarded-value position is therefore a fire-and-forget call (`ask "Notify the
reviewer."`).

The parse options have nothing to act on, so they are rejected:

- **Concrete `unit` target.** `format`, `strict-json`, and
  `parse-error-retries` are static errors, whether literal or computed, except
  the literal defaults `format = ""` and `strict-json = false`.
- **`Decodable`-constrained type parameter instantiated at `unit`.** The call
  is the same fire-and-forget form, checked at the call instead: a non-empty
  `format` or a true `strict-json` raises `RangeError`, and
  `parse-error-retries` is ignored (a negative count still raises
  `RangeError`).

### Target requirements

When another part of the same enclosing expression constrains the target, AgL
first resolves that expression's types and builds the contract from the
resolved concrete target, so `select(ask("Choose a count."), 1)` with
`def select[T](first: T, second: T) -> T` asks for an `int`.

The target must be concrete, or built from `Decodable`-constrained type
parameters of an enclosing generic `def` ([Decodable agent
targets](generics.md#decodable-agent-targets)), and must have a finite JSON
Schema, which every non-generic [recursive type](types.md#recursive-types) has
([The finite-schema boundary](generics.md#the-finite-schema-boundary)). The
same holds for `ask-request`, a session's `ask` and an `exec` target.

## Named parameters

| Option | Type | When omitted | Accepted by |
| ------ | ---- | ------------ | ----------- |
| [`agent`](#the-default-agent) | `Agent` | `ask` runs in the default session; `ask-request` reads `std/config::agent` | free `ask`, free `ask-request` |
| [`format`](#format) | `text` | the target's codec | every form |
| [`strict-json`](#strict-json) | `bool` | the `std/config::strict-json` setting | every form |
| [`parse-error-retries`](#parse-error-retries) | `int` | the `std/config::parse-error-retries` setting, read at the call | every form |
| [`sandbox`](#sandbox) | `AgentSandbox` | the agent's default sandbox | `ask` with an explicit agent, `ask-request` |
| [`env`](#env) | `Environ` | the current ambient environment | `ask` with an explicit agent |

**`sandbox` and `env` require an explicit agent.** A free `ask` without `agent`
runs in the [default session](#the-default-agent), and `Session::ask` in its
session; both fix sandboxing and environment when the session opens, so either
option there is a static error. Pass `agent`, or use the receiver form.

```agl
record Review
  approved: bool
  issues: array[text]

program def main(diff: text) -> unit =
  let reviewer = AgentCodex("o3", "high")
  let review: Review = reviewer.ask(
    "Review this diff:\n%{diff}",
    strict-json = true,
    parse-error-retries = 2,
    sandbox = Native,
  )
  if not review.approved =>
    ask(
      "Fix these issues:\n%{review.issues}",
      agent = AgentClaude(),
      sandbox = Sandbox(memory = Some("8G")),
    )
```

### `format`

A `text` expression naming the output codec, `"text"` or `"json"`. It is
redundant: `text` targets use the `text` codec, and every other target —
`json`, records, enums, arrays, dicts, numbers, and `bool` — the `json` codec.
The default `""` equals omitting the option.

- **Literal value.** An unknown name, or a codec that does not support a
  concrete target type, is a static error.
- **Computed value.** It is checked at the call instead: any value other than
  `""` or the target's codec raises `RangeError` before dispatch.

### `strict-json`

A `bool` that selects the parsing mode of a JSON-codec call:

- **`true`** opts the call into [strict parsing](#strict-parsing). A literal
  `true` is a static error unless the codec is `json`; a computed `true`
  raises `RangeError` at the call in that case.
- **`false`** explicitly selects [lenient recovery](#lenient-recovery),
  overriding a strict setting. It has no effect on a `text` codec.
- **Omitted**, the `std/config::strict-json` [engine
  setting](host-environment.md#engine-settings) applies, which the host may
  set; its portable default is lenient recovery.

### `parse-error-retries`

An `int`, evaluated once per call: the number of corrective retries after
invalid structured output ([Parse retries](#parse-retries)).

- **Omitted**, it reads `std/config::parse-error-retries` at the call, so an
  earlier write to that setting applies.
- **Negative**, it raises `RangeError` before dispatch.
- **On a `text` target** it draws the `noop-parse-retries` [static
  warning](warnings.md), since text never fails parsing.

### `sandbox`

The call's sandboxing mode, an `AgentSandbox` value
([Types](types.md#agentsandbox)):

- `Sandbox(…)` (the default) — the agent process runs wrapped by the sandbox
  runtime, which applies the resource limits the record names; `AgentClaude`
  and `AgentCodex` run in their all-permissions mode inside it.
- `Native` — the agent process runs unwrapped; `AgentClaude` and `AgentCodex`
  run in their own auto-approve mode.
- `Disabled` — the agent process runs unwrapped with no permission setting.

`AgentPi` and `AgentCommand` never receive a permission setting, so for them
`Native` and `Disabled` are the same and `Sandbox` keeps their own default
permissions.

When omitted, the mode is `std/agent::default-sandbox(agent)`, the first of:

1. `std/config::sandbox`, from the point a program write
   (`std/config::sandbox := …`) sets it, or when a host source above the
   host's base configuration sets it;
2. the agent's host-configured sandbox mode (`[agent]` `sandbox` in AgM), if
   one is configured;
3. `std/config::sandbox` otherwise.

### `env`

The complete process environment of the agent process, an `Environ` value.
When omitted, it is the current ambient environment — the same default `exec`
uses.

## The prompt

The `prompt` argument is a template rendered by the uniform interpolation
rules ([Strings and interpolation](strings-and-interpolation.md)). The
rendered prompt reaches the agent verbatim, together with the contract's
format instructions, through the call's session; the host performs no further
template or environment-variable expansion over it.

## The JSON wire format

Structured outputs travel as **JSON**:

1. The agent must return exactly one JSON value.
2. The response must not include Markdown fences, prose, or other text
   (this is what the format instructions request; lenient parsing forgives
   violations, strict parsing does not).
3. Records are JSON objects with exactly the fields, each keyed by its
   effective JSON name (declared name unless overridden by
   [`@name`/`@json-name`](attributes.md#name-and-json-name)). A field with a
   declared [default](types.md#record-types) may be omitted; it then fills
   from that default.
4. A **plain enum** — one whose every member is fieldless — is the JSON
   string of the member's effective JSON tag (declared name unless overridden
   by [`@name`/`@json-name`](attributes.md#name-and-json-name)). No other
   shape names a member: a `"$case"` object is rejected.
5. Any other enum is a JSON object with a reserved **`"$case"`** tag naming
   the member's effective JSON tag, plus that member record's fields, each
   keyed by its effective JSON name, with the same default-omission rule as a
   record field. Every member takes this shape, fieldless ones included.
   `@json-name` rejects `"$case"` as a field's JSON name, so a user field can
   never collide with it.
6. An enum's shape follows the slot's enum type, not the value. A record that
   is a member of both a plain and a non-plain enum is a string in the first
   slot and a tagged object in the second; in a record-typed slot it is a
   plain object with no `"$case"` tag.
7. Unknown fields are rejected.
8. Missing fields without a declared default are rejected.
9. A dict takes its key type's [wire form](types.md#dict-wire-forms).
10. Numbers are read exactly, as `int` or `decimal`
    ([Numbers](types.md#numbers-int-and-decimal)).

For

```agl
enum Verdict
  | Approve
  | @json-name("needs-work") Revise

enum Review
  | Pass(note: text = "ok")
  | Fail(issues: array[text])
```

the valid `Verdict` responses are `"Approve"` and `"needs-work"`, and valid
`Review` responses include:

```json
{ "$case": "Pass" }
```

```json
{ "$case": "Fail", "issues": ["missing tests", "unclear API"] }
```

### Derived JSON Schema

The schema sent to agents and used for validation is derived from the target
type:

| AgL type | Schema |
| -------- | ------ |
| `text` | `{"type": "string"}` |
| `int` | `{"type": "integer"}` |
| `decimal` | `{"type": "number"}` |
| `bool` | `{"type": "boolean"}` |
| `json` | `{}` (any JSON value) |
| `array[T]` | `{"type": "array", "items": <T>}` |
| `dict[K, V]`, `K` `text` or a text alias | `{"type": "object", "additionalProperties": <V>}` |
| `dict[K, V]`, `K` an `int`, `decimal`, `bool`, or plain enum | as above plus `"propertyNames"`: a number-text `pattern`, `{"enum": ["true", "false"]}`, or `{"enum": [<tags>]}` |
| `dict[K, V]`, any other `Hashable` `K` | `{"type": "array", "items": <a closed object with required "key" and "value">}` |
| record | object schema: `additionalProperties: false`, `required` lists every field without a declared default, per-field `properties` keyed by effective JSON name, each with the field's `@doc` as `description` when present |
| plain enum | `{"enum": [<tag>, …]}` listing the members' effective JSON tags; when any constructor carries `@doc`, instead `oneOf` of per-member `{"const": <tag>}` schemas, each with its constructor's `@doc` as `description` when present |
| any other enum | `oneOf` of per-member-record schemas, each with the constructor's `@doc` as `description` when present, a `"$case"` `const` holding the member's effective JSON tag, record fields with the same `properties` and `required` treatment as a record, and `additionalProperties: false` |

A dict key in a target must be `Hashable` and itself decodable (never a type
variable or an exception). The schema of a record or enum that is recursive,
or that occurs in more than one place, is an entry of the schema's top-level
`"$defs"` object, and every occurrence is `{"$ref": "#/$defs/<key>"}`; every
other schema is inline, as the table shows.

### Format instructions

Alongside the prompt the agent receives instructions derived from the target
type. For a JSON target they embed the derived JSON Schema itself:

````text
Return exactly one JSON value conforming to the following JSON Schema.
Do not include Markdown, prose, or code fences.

```json
<derived JSON Schema>
```
````

For the permissive `json` type (schema `{}`) only the preamble is emitted. A
`text` target has no format instructions. The instructions always describe
the **strict** shape, whatever the parsing mode.

## Parsing: lenient and strict

### Lenient recovery

Lenient mode, the portable default, recovers **exactly one** JSON value from a
possibly chatty response, then validates it against the schema exactly as
strict mode does:

1. If the (whitespace-stripped) response is already a single valid JSON
   value, it is used as-is.
2. Otherwise, if the response contains a Markdown code fence, the fenced
   content is parsed, with trivial-malformation repair if needed.
3. Otherwise the whole response undergoes the same repair, which strips
   surrounding prose such as `Here you go: {…}`.
4. As a last resort, a single bare scalar (a number, `true`, `false`, or
   `null`) embedded in prose is recovered — but only when exactly one such
   token is present.

Two or more top-level JSON values are ambiguous, and recovery fails. Recovery
repairs format damage but never resolves ambiguous content: an object that
repeats a member name is rejected in both modes, including a repaired one
such as `Here: {"a": 1, "a": 2,}`.

When the target is a plain enum and the recovered value is not one of its
members, the whole response is searched for its member tags. A response
naming exactly one member — any number of times, as a whole word, in the
tag's exact spelling — recovers that member, so `The verdict is Approve.` and
`{"verdict": "Approve"}` both read as `"Approve"`. Naming two or more
different members is ambiguous. Only the target itself is searched for: a
plain enum nested in a record or array takes its exact string.

### Strict parsing

With `strict-json = true`, or a strict `std/config::strict-json` setting when
the option is omitted, the response must be exactly one bare JSON value with
nothing but surrounding whitespace.

## Parse retries

A call with `parse-error-retries = N` makes at most `N + 1` attempts:

1. Attempt 1 sends the rendered prompt with its format instructions.
2. The output is parsed and validated. Success returns the typed value.
3. Each failure triggers a corrective retry until the attempts run out.
   Exhaustion raises **`AgentParseError`** — with `N = 0`, directly on the
   first failure.

Every attempt of a call shares the call's session. What a retry sends depends
on whether that session **continues a conversation**, that is, whether the
agent still has the earlier prompts and replies:

| The call's session | A retry sends |
| ------------------ | ------------- |
| continues a conversation: the default session, every explicit session, and every explicit-agent ask except through an `AgentCommand` without `%{SESSION_ID}` | a short follow-up containing only a category-based validation summary, the JSON Schema if the first prompt did not spell it out, and a reminder to return valid JSON |
| cannot continue: an explicit-agent ask through an `AgentCommand` without `%{SESSION_ID}` | the complete prompt again: the original prompt, its format instructions, the failed response, the validation summary, and the reminder |

`%{SESSION_ID}` is the placeholder through which an `AgentCommand` command
resumes its own transcript ([Session
runners](../../commands/agl.md#session-runners)). The validation summary never
contains response-derived paths, keys, or values.

- **Single-prompt calls.** A call that can never retry — `N = 0`, or a `text`
  or `unit` target — sends exactly one prompt.
- **Transport failures** are not parse failures: `parse-error-retries` never
  retries them, and the host resends a prompt only on server overload.
- **`exec`.** An `exec` retry instead reruns the command
  ([Retries](shell-execution.md#retries)).

## Transport and session failures

- **`AgentCallError`** — the agent could not run or answer: a spawn or sandbox
  preparation failure, nonzero exit (of a `chat` too), idle timeout, output
  that is not valid UTF-8, or a failed RPC prompt; its `cause` field names
  which. Its message includes the error the agent reported, or else the
  captured stderr tail, when available.
- **`SessionError`** — a session lifecycle or capability failure: a session
  that cannot be opened, use of a closed session, an unsupported operation or
  transport, or a failed `chat` hand-over, `compact`, `fork`, `reset`,
  `set-name`, or `stats`. An agent on the `Rpc` transport starts when its
  session opens, so its spawn or sandbox preparation failure is a
  `SessionError`, except in an explicit-agent `ask`, which raises
  `AgentCallError`.
- **`AgentParseError`** — output arrived but could not meet the structured
  contract.
- **`RangeError`** — a negative `parse-error-retries`, or a computed `format`
  or `strict-json` that conflicts with the target, raised before dispatch
  ([Named parameters](#named-parameters)).

See the [exception catalog](exceptions.md#built-in-exception-catalog) for
their fields, and [Host environment](host-environment.md#agents) for what the
host delivers per dispatch.

## `ask-request` — the request builder

`ask-request` is the side-effect-free twin of `ask`: it builds the
first-attempt `AgentRequest` that the matching `ask` would dispatch,
**without invoking an agent**:

```text
@arg-named
ask-request[T]{Decodable[T]}(
  @arg-pos prompt: text,
  agent: Agent = std/config::agent,
  format: text = "",
  strict-json: bool = false,
  parse-error-retries: int = std/config::parse-error-retries,
  sandbox: AgentSandbox = default-sandbox(agent),
) -> AgentRequest
```

The builder never dispatches, retries, or parses. It differs from `ask` in
these ways:

- **Agent.** `agent` is captured in the request; `reviewer.ask-request(...)`
  captures its receiver instead.
- **Target.** The type argument and parse options select the output contract
  exactly as for `ask`, but the target comes from the type argument alone —
  the expected type here is the request record — and defaults to `text`.
- **`sandbox`** is recorded unchanged and is accepted without an explicit
  `agent`, since nothing is dispatched.
- **No `env`.** There is no `env` parameter, and the request carries no
  environment, so printing or inspecting it never leaks secrets.

```agl
record Summary
  title: text
  bullets: array[text]

program def main() -> unit =
  let request = ask-request::[Summary]("Summarize the release notes.", agent = AgentClaude())
  print(request.json-schema)
```

The result is an [`AgentRequest`](types.md#agentrequest) with `attempt` set
to `0`, `previous-error` set to `None`, and the requested output contract
recorded for inspection; `format-instructions` and `json-schema` are `None`
for a `text` or `unit` target.
