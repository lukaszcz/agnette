# Host Environment

[← Index](index.md)

An AgL program does not run in a vacuum: a **host** embeds the language,
supplies the agents, provides external values for a selected program's
signature and module parameters, executes shell commands, and records the
trace. This chapter specifies the contract between a program and its host —
what a program may assume, and which knobs are host-configurable. The `agm`
command line and configuration files that realize this contract are described
in the [command reference](../../commands/agl.md).

## The execution pipeline

A conforming host processes a program in this order:

1. **Parse** — syntax errors abort here.
2. **Name resolution** — scope errors abort here.
3. **Static validation** — any type error, non-exhaustive case, or redundant
   case arm aborts here. Independent advisory diagnostics are collected
   separately.
4. **Host-input validation** — externally provided values are checked against
   the selected `program def`'s own value parameters and every module and
   function parameter it reaches.
5. **Contract materialization** — every agent-call and `exec` site's output
   contract (codec, schema, format instructions) is built.
6. **Execution.**

A failure in steps 1–5 means **nothing executes**: no statement runs, no
agent is called, no shell command is spawned. [Static
warnings](warnings.md) (for example a useless `parse-error-retries` on a `text`
target) do not prevent execution, unless the host sets their level to `deny`, which
makes them static errors. A failed name resolution withholds the warnings of modules
it never reached. A host chooses warning levels and does not report warnings from
installed libraries.

## Agents

Each agent call dispatches an `Agent` value — the call's `agent` option, or
the `std/config::agent` setting — whose member selects the backend:
`AgentCommand` runs a command string, and each provider member carries its
provider-specific fields. The host contributes no agents of its own.

Per dispatch, an agent receives the rendered prompt, the output contract
(format instructions plus derived JSON Schema, so schema-capable backends
can use native structured output), the attempt number, and — on corrective
retries — a validation summary, plus the failed response when the session
cannot continue the conversation ([Parse retries](agent-calls.md#parse-retries)).
The agent process is spawned under the call's `env` argument, exactly as
`exec` spawns its command ([Shell
execution](shell-execution.md#spawn-parameters)). The agent returns raw text.
Hosts must pass the rendered prompt through verbatim, with no second template
or environment-variable expansion.

Transport failures (spawn failure, nonzero exit, timeout) surface as the
catchable `AgentCallError` with an enumerated `cause`; exit 0 with empty
output is a valid empty response ([Exceptions](exceptions.md#agentcallerror)).

## Program arguments

A `program def`'s own value parameters ([Functions](functions.md#parameters))
are its external inputs. The host supplies them as named external values at
run start:

```agl
@doc("Greets someone.")
program def main(name: text, times: int = 1, shout: bool = false) -> unit =
  let greeting = if shout => "HELLO, %{name}!" else => "Hello, %{name}."
  for i in 1 to times do print greeting done
```

```text
agm exec greet.agl Ada --times 2 --shout
```

- **The selected program only.** The host supplies values for the
  **selected** program only — a program reached through an import keeps its
  parameters as ordinary function arguments, supplied by its caller.
- **Ordinary call semantics.** The host binds only the parameters it has an
  external value for, and every other parameter uses its own default,
  evaluated exactly as an omitted call argument is — at the entry call, after
  every module's static bindings have initialized, so a default may read
  module-level state and an exception it raises is an ordinary uncaught program
  exception.
- **One resolution chain.** Each parameter's value resolves through the chain
  in [Precedence](#precedence): the command line first, the declared default
  last.

### Command-line projection

A `program def`'s parameter list defaults to the named-only AgL zone, so a
call from AgL names every argument (`main(name = "Ada")`). On the command
line, a parameter is a positional slot, a named flag, or both:

| Parameter | Command line |
|---|---|
| unzoned and required, such as `name: text` | positional slot |
| unzoned and required, but carrying `@opt-name` or `@opt-short`, or of type `bool`, `Option[T]`, or `Optional[T]` (whose negated form a positional slot cannot spell) | named flag |
| unzoned and defaulted | named flag |
| `@arg-pos` | positional slot |
| `@arg-std` | positional slot or named flag |
| `@arg-named` | named flag |

An explicit `@arg-pos`, `@arg-std`, or `@arg-named` sets both the AgL and the
CLI zone.

A positional-capable parameter takes a positional token; a name-addressable
one takes a flag whose form follows its type:

| Type | Named form |
|---|---|
| `bool` | `--name` for `true`, the negated `--no-name` for `false`; neither takes a value |
| `Option[T]` | `--name value` or `--name=value` for `Some`, with the value read as a `T`; the negated `--no-name` for `None` |
| `Optional[T]` | as `Option[T]`; the exact value `default` reads as `Default` and any other value as `Some` |
| any other | `--name value` or `--name=value` |

- A positional token is read as the same parameter's `--name` value is; a
  `bool` slot takes `true` or `false`.
- `@opt-short` adds a one-letter spelling.
- Supplying a parameter twice, or naming no declared parameter, is a usage
  error.
- A parameter may be named after an [engine setting](#engine-settings): it
  claims the setting's bare flag and config leaf, and the setting stays
  reachable through its qualified spellings.

Token details (short-flag groups, `--`):
[`agm exec`](../../commands/agl.md#program-arguments).

### Validation

- **Before execution.** Supplied values are validated after type checking and
  **before any statement executes**; a default is not validated, only
  evaluated later as above.
- **Missing arguments.** A required parameter with no external value is a
  **host invocation error** — reported as CLI usage, not catchable
  in-language.
- **Config keys.** An explicitly positional-only parameter has no config key:
  a config entry naming it is ignored with a warning, and a
  [`@config`](attributes.md#config) key naming it is a static error. An
  unzoned required parameter keeps its config key even though its CLI slot is
  positional.

### Reading values

An external value is text — a CLI token, an `@opt-env` variable, a config
string. How it is read follows the declared type:

| Declared type | The text is read as |
|---|---|
| `text` | itself, verbatim |
| `Agent` | a JSON object, then an `Agent` member constructor call, then compact shorthand (`claude/opus@high`), and otherwise a verbatim command ([host Agent syntax](../../commands/agl.md#host-agent-syntax)) |
| any other type | one **strict JSON value or AgL [value syntax](#value-syntax) literal**, validated against the declared type |

For a type of the last row:

- **JSON first.** Text that parses as strict JSON and decodes into the type is
  read as JSON, and any other text as one value-syntax literal (so `{}` for a
  dict whose JSON form is an entries array, see
  [Dict wire forms](types.md#dict-wire-forms), is an empty dict literal).
- **No lenient recovery.** External values are not chatty agent output, so no
  lenient recovery applies.
- **Errors.** Text that is neither reports both reasons; text that parses as
  JSON but neither decodes nor reads as a literal of the type reports its JSON
  decode failure.
- **Plain enums.** A value for a plain enum — one whose every member is
  fieldless — may also be a member's bare JSON name, which takes precedence
  over another member's declared name of the same spelling.

A config file may also give any structured host value — a program argument,
module parameter, or engine setting — natively, as a table or array in the
value's [JSON shape](agent-calls.md#the-json-wire-format)
([Configuration](../../commands/agl.md#configuration)).

For example, dict parameters with `int`, plain-enum, and record keys:

```agl
enum Level
  | Debug
  | Info

record Point
  x: int
  y: int

program def main(
  by-int: dict[int, text] = {},
  by-level: dict[Level, int] = {},
  by-point: dict[Point, text] = {}
) -> unit =
  print(by-int)
  print(by-level)
  print(by-point)
```

```text
--by-int '{1: "one", -2: "two"}'                # value syntax
--by-int '{"1": "one"}'                         # JSON object, stringified keys
--by-level '{Debug: 1, Info: 2}'                # bare names are constructors
--by-point '{Point(x = 1, y = 2): "a"}'         # value syntax
--by-point '[{"key": {"x": 1, "y": 2}, "value": "a"}]'   # JSON entries
```

With the program in `prog.agl`, its config table is `[prog.main]`:

```toml
[prog.main]
by-int = { "1" = "one" }
by-level = { Debug = 1 }
by-point = { "Point(x = 1, y = 2)" = "a" }
```

#### A type's own `Parse`

A parameter whose type has its own [`Parse`](traits.md#parse) instance
reads its text with that `parse`; so does an `Option[T]` or `Optional[T]`
parameter whose `T` has one, giving `Some` of the result. An `Option` or
`Optional` type with an instance of its own reads the whole text instead, and
`--no-x` still gives `None`; if its `parse` raises, the text is read as a `T`,
giving `Some`, as without the instance. A parameter typed by an alias uses the
[alias's instances](traits.md#aliases-in-goals). The flag of a `bool` alias stays
a flag and its `@opt-env` value is read as for `bool`; its `parse` reads the
texts given for it elsewhere: config strings, positional-only tokens, optional
values and nested strings.

```agl
import std/value::ParseOrigin

record Ticket
  id: text

instance Parse[Ticket]
  def parse(source, origin) =
    case origin of
      | ParseOrigin::Config(dir) => Ticket("%{dir}: %{source}")
      | _ => Ticket(source)

program def main(ticket: Ticket) = print(ticket.id)
```

- **Origin.** `parse` gets where the text was written:
  `ParseOrigin::Argument` for a command-line token, `ParseOrigin::Environment`
  for an `@opt-env` variable, and `ParseOrigin::Config(dir)` for a string set
  by a config file, a package manifest or `@inherit`, with the directory of the
  file that sets it.
- **Only text.** A declared default, an `@config` value and a native config
  value that is not a string are not read by `parse`.
- **Before the run.** `parse` runs while the host reads the values, so each
  reading sees module-level bindings at their initial values, the resolved
  [engine settings](#engine-settings), and `@param` parameters at their declared
  defaults, never the supplied values. Shell commands run and `print` writes to
  standard output; agent calls and HTTP requests are refused
  (`BlockedEffectError`). No AgL state it changes is seen by another reading or
  by the program. A companion module is imported once for all of them, so what it
  keeps in its own globals does persist; values held in
  [`runtime.state`](ffi.md#companion-state) do not reach the program. In the
  REPL it runs before the entry that loads the parameter's module, and sees the
  session's bindings and settings as they are.
- **Refused invocations.** No `parse` runs if an engine setting is invalid or the
  program arguments do not bind (one is missing, unknown or in excess).
- **Fields only.** A value `parse` returns, such as an
  [opaque record](ffi.md#opaque-values), must carry what it needs in its fields.
- **Errors.** A text that neither `parse` nor the derived reading accepts, and a
  refused effect, are errors of that parameter, reported as for any other value.

### Parameter types

- **Readable.** The declared type must be
  [`Decodable`](generics.md#decodable-type-parameters) or have its own
  [`Parse`](traits.md#parse) instance (as an `Option` or `Optional` parameter,
  its value type may have it instead), even for a parameter whose default is
  always used. Otherwise `unit`, function types, and a type reaching a dict
  whose key is not `Hashable` or not decodable (an exception key) are rejected,
  as is a container of a type that only its `Parse` reads.
- **Text only.** A type that is not `Decodable`, such as an
  [opaque record](ffi.md#opaque-values), takes only text: a number, boolean,
  array, or table from a config file is a configuration error.
- **`json` aliases.** A config string for a `json` parameter is the value
  itself. A `json` alias with its own `Parse` instead reads that string as
  written; if `parse` raises, the string is the value.
- **Recursive types.** A [recursive](types.md#recursive-types) record or enum
  decodes normally, subject to the
  [finite-schema boundary](generics.md#the-finite-schema-boundary); a type beyond
  it can be a parameter only through its own `Parse`, and then takes only text.
- **Aliases.** The value placeholder of a parameter typed by an
  [alias](types.md#type-aliases) is the alias's name in capitals: `PATH` for
  `path`, `OUT-DIR` for `type out-dir = path`. The alias may also be the `T` of
  an `Option[T]` or `Optional[T]` parameter; an alias of the whole optional type
  names the placeholder itself. A positional slot shows the parameter's name,
  engine settings keep their own placeholders, and `@opt-metavar` replaces any
  placeholder.
- **`path`.** A parameter typed [`path`](types.md#type-aliases) —
  directly, as `Option[path]` or `Optional[path]`, or through an alias — reads
  its text with `path`'s [`Parse` instance](types.md#reading-paths); a host
  presents it as a filesystem location, with filesystem completion. A `path`
  inside a structured value (`array[path]`, `dict[text, path]`) is read the same
  way.

Every string in a config file, whatever its parameter's type, first expands
`$VAR` and `${VAR}`, to the value `%${VAR}` has in the program
([Environment variables](../../commands/config.md#environment-variables)).

### Unicode

- A CLI token, an `@opt-env` variable's value, and a config string must be
  valid Unicode; a value holding a surrogate code point is a host invocation
  error naming the parameter.
- The process environment the host exposes through `std/env::environ` must be
  valid Unicode in names and values: a host finding a variable it cannot
  decode fails before the program runs, naming the variable.

### Value syntax

A value-syntax literal is a data-only subset of AgL's own expression syntax:
an integer, decimal, `true`/`false`, a quoted text literal, an `[item, ...]`
array, a `{key: value, ...}` dict whose keys are value-syntax literals read
against the declared key type, or a constructor reference or call — `Name`,
`Name()`, or `Name(arg, ..., field = value, ...)`. Nesting is unrestricted.
It is read by host inputs and by a `text`-to-structured-type cast or `parse`
([Parsing values](types.md#parsing-values)), each alongside strict JSON and
with no lenient recovery. A cast to `Agent` accepts a JSON object, a
member constructor call, or shorthand, but never falls back to a verbatim
command the way a host `Agent` input does.

- **Custom notations.** `parse` reads a quoted string that stands where a type
  has its own `Parse` or `Show` instance with that type's `parse`
  ([Parsing values](types.md#parse-and-try-parse)), in JSON as in value syntax:
  `["5s", "90s"]`. A string in a config file's array or table reads the same way,
  so a `type tags = json` with its own `Parse` reads the strings of an
  `array[tags]`.
- **Text.** A quoted text literal takes the [template
  escapes](strings-and-interpolation.md#escapes) and holds no interpolation: an
  unescaped hole opener (`%{`, `%!{`, `%${NAME}`, `%!${NAME}`) is an error,
  and `${` is ordinary text. Rendering writes every `%` as `\%`, so a rendered
  text reads back unchanged.
- **Constructors.** Arguments bind against the declared fields by the same
  [zone rules](functions.md#parameters) as an ordinary call, except that a
  named-only field always takes an explicit `field = value` (value syntax has
  no variables, so there is no bare-name shorthand). A name matches a record's
  or enum member's declared name or its
  [`@name`](attributes.md#name-and-json-name). An optional qualifier is the
  single name immediately enclosing the declaration: its innermost scope
  (`Geo::Point(...)`) or, for an inline enum member, its enum
  (`Shape::Square(...)`); a top-level record takes none. Where an enum type is
  expected, the enum's own name also qualifies any of its members.
- **Defaults.** An argument for a field with a declared
  [default](types.md#record-types) may be omitted; a constructor whose every
  field has a default may be spelled bare (`Name`) or as `Name()`. Strict JSON
  likewise may omit a defaulted field's key, and the derived JSON Schema
  ([Agent calls](agent-calls.md#derived-json-schema)) excludes it from
  `"required"`.
- **Dicts.** A bare name is always a constructor, so a text key is quoted
  (`{"cpu": 2}`). A key equal to an earlier one, after reading against the key
  type, is an error.
- **`json` slots.** `null` and a heterogeneous array or dict are legal only in
  a `json`-typed slot, read as plain data with text dict keys and no
  constructor calls, since a `json` value has no declared type to resolve one
  against.

```agl
record Retry
  count: int = 3

record Config
  retry: Retry = Retry
  verbose: bool = false
```

`Retry`, `Retry()`, `Config(verbose = true)`, and the bare `Config` all
construct a value with `retry` filled from its default.

A rendered record or enum value
([Uniform rendering rules](strings-and-interpolation.md#uniform-rendering-rules))
parses back through `parse`/`as` to an equal value when every field,
transitively, holds value-syntax data (no function values) and each nested
record's or enum member's declaration sits at top level or directly inside one
scope or enum — so its rendered qualifier is the single name value syntax
accepts.

### Completion

A command line completes the value of a parameter or engine setting with the
[derived candidates](traits.md#complete) of its type, after `--x`, `--x=` and a short
spelling, and in a positional slot; an instance's candidates replace the derived ones. The
standard library writes three:

| Type | Candidates |
|---|---|
| `path` | the entries of the typed directory whose names start with the typed part, spelled as typed; directories end in `/`, `~/` lists the home directory, and names starting with `.` appear only once a `.` is typed |
| `git::ref` | `HEAD` and the local branches, remote-tracking branches (not the symbolic `origin/HEAD`) and tags of the repository of the working directory, each in its short unambiguous form; other revisions, such as `HEAD~2`, are not offered |
| `duration` | a number with each of `s`, `m` and `h`, and a number with a unit itself |

A directory that is missing or unreadable, a place outside a repository, a missing `git`, and
any other text for a `duration` offer nothing. A `path` or `duration` engine setting completes
alike.

Where the candidates of a parameter's type come from an instance, its `completions` function
runs while the command line is completed, loading only the companions of the instance's module
and of what it imports:

- Nothing typed on the command line is read: module bindings have their initial values, and
  `@param` values and engine settings their declared defaults. The environment and working
  directory are those of the shell.
- `exec` runs; agent calls and HTTP requests are refused. Output is discarded.
- A completion that fails, or takes longer than 2 seconds, offers nothing. No process it
  started outlives it on Linux; elsewhere one that started a session of its own may.
- The candidates offered are those starting with the typed text that hold no control
  character, such as a line break.

### Presentation attributes

`@opt-name`, `@opt-short`, `@opt-env`, `@opt-metavar`, `@opt-hidden`, and
`@doc` shape how a value parameter, function parameter or module parameter is
addressed and described; see [Attributes](attributes.md#host-parameter-attributes).

### Help

A host is expected to describe the selected program on request. What it shows
is drawn entirely from declarations: the `program def`'s `@doc` describes the
program, each positional slot is named after its parameter, and each
name-addressable parameter is listed with its long flag, its `@opt-short`
spelling if any, its value placeholder, and its own `@doc`. Module and function
parameters follow, one section per module declaring a visible reached parameter,
titled by its module path, each parameter under its shortest resolving spelling; a
parameter with no resolving spelling is omitted.

Help rewraps each prose paragraph to the terminal width, after removing the
prose's common indentation. A paragraph holding an indented line — an example,
a list, a table — keeps its line breaks and indentation.

## Host-configurable settings

### Host parameters

A **host parameter** is a value the host may supply in place of a default.
There are four kinds:

- a value parameter of the selected `program def` — a *program argument*
  (see [Program arguments](#program-arguments));
- a [`@param`](attributes.md#function-parameters) parameter of a `def` — a
  *function parameter*: the host value replaces the default at every call that
  omits the argument, so it reaches nested calls, method calls, and partial
  applications alike, and an explicit argument always wins. A seeded mutable
  default (an array, say) is copied afresh for each call;
- a static `let` or `var` marked [`@param`](attributes.md#module-parameters) —
  a *module parameter*: the host value is bound during static initialization
  instead of evaluating the initializer;
- an [engine setting](#engine-settings).

```agl
@param let verbose = false

def note(message: text, @param prefix: text = "info") -> unit =
  if verbose => print "[%{prefix}] %{message}"

program def main(name: text) -> unit =
  note("greeting %{name}")
  print "Hello, %{name}."
```

```text
agm exec hello.agl Ada --verbose --prefix debug
```

Here `main` has the program argument `name`, the function parameter `prefix`,
the module parameter `verbose`, and the engine settings. The rest of this
section specifies which parameters a program has
([Reachability](#reachability)), how each is spelled
([External names and spellings](#external-names-and-spellings),
[Claim levels](#claim-levels)), and which config tables set it
([Config routes](#config-routes)). Which source wins is in
[Precedence](#precedence).

#### Reachability

A module or function parameter belongs to every selected program that
**reaches** it, not to every program that merely imports its module. A program
reaches a declaration when it is read, assigned or called:

- by the program's body or the default of one of its parameters;
- by the body or a parameter default of any function the program reaches, by
  name, as a function value, or as a method;
- by the initializer of any static binding the program reaches.

A function parameter is reached when its function is. Host parameters are
listed with the selected program's own module first. A parameter the program
does not reach has no host surface: it has no flag, appears in no help, and
takes no configured value.

#### `@param` on a `program def` parameter

A `@param` parameter of a `program def` plays two roles, by whether its
program is the selected one:

| Parameter of program `p` | When `p` is selected | For any other command that reaches `p` |
|---|---|---|
| with `@param` | a program argument, the one parameter of that command: it is bound at the entry call, and its value is also the default of every other call to the program that omits it | a function parameter |
| without `@param` | a program argument, bound at the entry call only | an ordinary function argument, supplied by its caller |

#### External names and spellings

The parameter's **external name** is its `@opt-name`, or its declared name; it
is used in flags, config leaves, help, and completion. A parameter is spelled
bare, by its external name alone, and qualified, by a dotted path ending in
that name:

| Parameter | Spellings |
|---|---|
| root module parameter `verbose` in `A/logging` | `--verbose`, `--logging.verbose`, `--A.logging.verbose` |
| `trace` in `scope debug` of `A/logging` | `--trace`, `--logging.debug.trace`, `--A.logging.debug.trace` |
| `max-steps` of function `refine` in `devel/review` | `--max-steps`, `--review.refine.max-steps`, `--devel.review.refine.max-steps` |
| `max-steps` of method `review` on `Agent` in `devel/review` | `--max-steps`, `--review.Agent.review.max-steps`, `--devel.review.Agent.review.max-steps` |
| root module parameter `n` of an anonymous entry | `--n` |
| `n` of function `f` in an anonymous entry | `--n`, `--f.n` |
| `by` of method `bump` on `Counter` in an anonymous entry | `--by`, `--Counter.bump.by` |

- **Bare.** The bare spelling is usable when it resolves to the parameter
  ([Claim levels](#claim-levels)).
- **Module path.** A parameter of a named module is qualified by a suffix of
  its module path (`logging.`, `A.logging.`).
- **Scope path.** A parameter in a scope adds the scope path.
- **Function path.** A function parameter adds its function's qualified path;
  the receiver qualifier of a method is part of the path. `--refine.max-steps`
  is no spelling.
- **Anonymous entry.** An anonymous entry (a loose file or `-c` source) has no
  module prefix: its parameters are spelled bare plus their scope path alone.
- **Separator.** Module, scope and function paths are dotted in flags and
  TOML, never `::`.
- **Values.** `bool`, `Option[T]`, and `Optional[T]` parameters also take
  `--no-...`; other types take a value read as for
  [program arguments](#reading-values).

#### Claim levels

Several parameters may want one spelling. A long spelling is claimed by the
first of these **claim levels** that has a claimant (a short spelling by the
same levels, without level 3):

1. host flags;
2. the selected program's own value parameters;
3. every parameter's most qualified spelling, which no abbreviation can take, so
   each parameter stays addressable: those of named modules first, then those of
   an anonymous entry, so an entry never takes an imported module's spelling;
4. parameters of the program's own module;
5. parameters of modules with the program's **owner**;
6. parameters of modules with any other owner;
7. the [engine settings](#engine-settings).

- **Module and owner.** A parameter's module is the one declaring it (the
  function's, for a function parameter). A module's owner is the package
  mounting it, or else the loose module root it was found through; an inline
  `-c` program belongs to the working directory's root, as a file there does.
- **Shadowing.** A parameter in a helper module of the program's own package
  thus shadows a same-named parameter of a dependency, and parameters of
  modules in the loose root holding the program's file shadow those of other
  roots. A shadowed parameter keeps its qualified spellings and is listed in
  help under those alone.
- **Ambiguity.** Several parameters at one level make a spelling ambiguous
  only when it is used; the diagnostic names their declaration paths and the
  spellings each keeps.
- **Collisions.** Parameters of named modules that a program reaches may not
  share a most qualified spelling (colliding routes, such as the module
  `a/refine` and the function `refine` of module `a`): the program is
  rejected, as is a file by `agm check` and a module loaded by the REPL.

Two consequences of level 3:

- In an anonymous entry, a root `@param n` keeps `--n` while the `n`
  parameters of functions `f` and `g` are `--f.n` and `--g.n`; with only `f`
  and `g`, `--n` is ambiguous.
- An imported module `tools` with a root `@param n` keeps `--tools.n` even
  when the entry declares a scope or function `tools` with its own `n`.

#### Config routes

Two config routes reach a module or function parameter:

- The **declaration route** is the parameter's own table. A module parameter's
  is its declaring module's table, by any unambiguous module suffix:
  `[A.logging]` for root bindings, `[A.logging.debug]` for `scope debug`, or
  the exact quoted `["A/logging".debug]`. A function parameter's is its
  function's qualified table, by the same module suffixes: `[review.refine]` or
  `[devel.review.refine]` for `refine`, `[review.Agent.review]` for a method.
  The leaf is the parameter's external name.
- The **program route** is the selected program's own table (see
  [Config-file schema](#config-file-schema)). It addresses a parameter through
  any resolving spelling, the dotted ones as quoted keys, so a parameter whose
  bare name a nearer declaration claims is still configurable per program.

For a program `main` in `tool.agl` that imports `A/logging` and `devel/review`:

```toml
[A.logging]
verbose = true

[A.logging.debug]
trace = true

[devel.review.refine]
max-steps = 6                     # default of every call of refine

[tool.main]
verbose = false                   # wins over [A.logging]
"A.logging.debug.trace" = false   # wins over [A.logging.debug]
"review.refine.max-steps" = 8     # wins over [devel.review.refine]
```

The routes have these special cases:

- **A `program def`'s declaration route** is its qualified table
  (`[A.logging.inner]`). It sets a `@param` parameter (`limit` of `inner`) both
  when `inner` is the selected program and when another command reaches it; in
  the second case only this table is read, not the command-path table of
  `inner`.
- **Another program's table.** The qualified table of a program other than
  the selected one, declared by the entry file or a module in its import
  closure, is checked as that program's program route: a key the program
  reads there when selected (an argument, an engine setting, a parameter
  override) draws no warning, and any other key draws the warning it draws
  when that program is selected. Only the program's `@param` parameters take
  a value from it.
- **Enclosing tables.** Every table between a module's table and a
  declaration's table is the table of the scope at that depth, or of a
  method's receiver type: `[A.logging.debug]` encloses
  `[A.logging.debug.flush]`, and `[review.Agent]` encloses
  `[review.Agent.review]`. Such a table sets the `@param` bindings of its
  scope and nothing else: any other key set there draws a warning and has no
  effect, whether or not the scope declares a parameter.
- **Anonymous entries.** An entry module no package owns (a loose file or `-c`
  source) has no declaration route; a loose file's own parameters are
  configured through its program route. The table named for the file alone
  (`[tool]` for `tool.agl`) and the tables of its scopes (`[tool.debug]`) are
  no routes of it: a key set there, other than a nested scope's table or the
  table of one of the file's programs, draws a warning and has no effect,
  unless an imported module routed to the same table declares it.
- **Tables are judged per run.** A key is checked against the declarations
  of the modules the run loads. A table names a module by suffix, so one
  table may also address a module the run does not load: a key meant for
  that module draws the warning too, which states only that this run reads
  nothing under that key. A table no loaded declaration is routed to
  (another module's, or one named for a package or directory alone, such as
  `[A]` for `A/logging`) is not examined.
- **Unreached parameters.** A configured key naming a parameter that a module
  in the program's import closure declares, but the program does not reach, is
  not an undeclared key: it draws no warning and has no effect.
- **Duplicates.** Setting two spellings of one parameter in one layer is an
  error, as is a spelling several parameters claim.
- **`agm check` and the REPL.** `agm check` validates parameter declarations
  but supplies no values. The REPL has no selected program, program route, or
  parameter flags: every module and function parameter reads only its
  declaration route (its module's or its function's table) when the REPL first
  loads its module.

**One leaf addresses one parameter.** A table may be a parameter's declaration
route and a table of the selected program at once: `[dv.review]` is the program
route of `agm dv review` and the module route of `dv/review`. A leaf set in
such a table that would reach a different parameter through each route (a
program argument `agent` and a module parameter `agent` of `dv/review`) is an
error naming both; so is the same leaf in an inherited group table (`[dv]`).
The check applies to leaves present in tables the program reads. The argument
stays configurable through its module-suffix program table (`[main.review-main]`
for `review-main` in `dv/main`) or `@opt-name`, which also gives either
parameter a distinct key.

**A table at a leaf position** is a nested route, never a value, when its path
is a table of a command registered by any package (or a group of one) or a
declaration or program route table: a scope region, a function, a command.
`[devel.other]` is not the value of an `other` leaf of `[devel]`, and
`[devel.review.refine]` is not the value of a `refine` argument of
`[devel.review]`. Any other table is a native value of a table-typed parameter.
A table-typed parameter named like a route table must therefore be set as a
string or in a table where its name is no route.

### Engine settings

The standard-library module `std/config` declares the engine settings as
`builtin var` bindings, read and written through a qualified target
(`std/config::strict-json`) after `import std/config`. Each declaration's
constant initializer is its portable default, used when the host supplies no
value.

| Setting | AgL type | Portable default | Governs |
| --- | -------- | ---------------- | ------- |
| `trace` | `bool` | `false` | [tracing](#tracing) |
| `trace-file` | `Option[path]` | `None` | the trace destination |
| `strict-json` | `bool` | `false` (lenient recovery) | JSON-codec calls without a `strict-json` option |
| `agent` | `Agent` | `AgentPi()` | `ask` without an `agent` option |
| `sandbox` | `AgentSandbox` | `Sandbox` (every field defaulted) | agent calls without a `sandbox` option |
| `timeout` | `Option[duration]` | `None` | `exec` and `shell` without a `timeout` option; its initial value also sets the agent idle timeout |
| `parse-error-retries` | `int` | `4` | `ask` without a `parse-error-retries` option (`exec` defaults to `0`) |
| `debug` | `bool` | `false` | whether `std/fs` temporary paths are kept |

A setting's value comes from three places, each overriding the one before:

1. the **initial value** the host resolves before execution
   ([Precedence](#precedence));
2. a **source write** to `std/config::X`, from its program point onward;
3. a **call option** of the same name, where the call takes one, for that
   call alone. A call option always overrides its setting, in both directions:
   `strict-json = false` forces lenient parsing under a strict setting.

With no `timeout`, the agent idle timeout is host-defined.

#### Flags

Every engine setting is also a host parameter of the selected program, claimed
at the last level: its bare flag (`--timeout 30s`) and its qualified flag
(`--std.config.timeout 30s`) set the initial value.

- `bool` and `Option[T]` settings also take `--no-...` (`--no-trace`,
  `--no-timeout`, `--no-debug`, `--no-strict-json`), except `trace-file`, which
  has no negation.
- `--trace`, `--trace-file`, and `--no-trace` are mutually exclusive, as are a
  flag and its negation.
- A program or module parameter of the same name claims the bare spelling
  first, so the setting is then set through the qualified spelling or `[exec]`.

#### Host text for `timeout`

Host text for `timeout` is a number of seconds, or a number with unit `s`, `m`
or `h` (`90`, `10m`, `2h`). Other text of a `decimal`, such as `1e3`, is read
as seconds too.

#### Host text for `agent` and `sandbox`

Host text for `agent` uses the host `Agent` syntax of [Reading
values](#reading-values); a native agent's empty provider, model, or
`thinking` field takes its default from host configuration when the agent is
used ([Agent defaults](../../commands/agl.md#agent-defaults)). Host text for
`sandbox` is strict JSON or one value-syntax literal — a member name
(`Native`, `Disabled`, `Sandbox`, or a member's `@name` spelling such as
`native`) or constructor call
(`Sandbox(memory = Some("8G"))`), with omitted fields filled from their
declared defaults ([host AgentSandbox
syntax](../../commands/agl.md#host-agentsandbox-syntax)).

#### Initial values and writes

**Initial values.** The host applies each initial value before execution. Two
of them also turn `trace` on:

- a host `trace-file` value, unless the CLI sets `trace` (a configured
  `trace-file` does so even beside a configured `trace = false`);
- a `debug` initial value of `true`, when no host value sets `trace` or
  `trace-file`.

**Positional effect.** Thereafter a write to `std/config::X` governs the
statements that follow it in program order, and stays effective if a later
expression fails.

- **`trace`, `trace-file`.** Writing either updates the trace destination for
  subsequent calls: `trace-file := Some(path)` enables tracing, and a later
  `trace := false` disables it while retaining the path. Trace output is
  best-effort: a filesystem failure disables tracing for the rest of the run
  without rolling back the assigned values.
- **`timeout`.** A write changes only the `exec` and `shell` timeout; the agent
  idle timeout cannot change mid-program. Reading `timeout` returns seconds,
  whatever text supplied it.
- **`debug`** is read once, when the host session (the run, or the REPL
  session) ends.

**Rejected values.** A write the engine cannot accept raises a catchable
exception and leaves the setting unchanged:
[`RangeError`](exceptions.md#rangeerror) for a negative `parse-error-retries`,
[`TypeError`](exceptions.md#typeerror) for a `timeout` that is not positive or
is too long to wait for, or a blank `trace-file`. Zero is no valid duration of
a timeout: `None`, which a config file also spells as a blank string or a
non-positive number, is how to have none. The same invalid values supplied by
the host are pre-execution errors. An `exec` or `shell` call's
own `timeout` option raises the same `TypeError`
([Shell execution](shell-execution.md#spawn-parameters)).

### Precedence

Every host parameter — program argument, function parameter, module parameter
or engine setting — takes the first value supplied, left to right:

```
CLI  >  @opt-env  >  program route  >  @inherit  >  @config  >  manifest [config]  >  declaration route  >  default
```

| Tier | Supplies the value from | Absent for |
|---|---|---|
| CLI | a flag or positional token | |
| `@opt-env` | an environment variable the parameter names | an engine setting |
| Program route | the selected program's own tables (its qualified table and, for a registered command, its command-path table), then inherited group tables; see [Config-file schema](#config-file-schema) | inline `-c` source and the REPL ([below](#hosts-without-some-tiers)) |
| `@inherit` | another command's configuration, read by [`@inherit`](attributes.md#inherit): its program tables, then its package's manifest `[config]` | an engine setting |
| `@config` | the selected program's own [`@config`](attributes.md#config) entries | |
| Manifest `[config]` | the package manifest's [`[config]`](../../commands/pkg.md#config) table: command table, then inherited group table, then manifest root | a program no package owns |
| Declaration route | the parameter's own table: its module's for a module parameter, its function's for a function parameter, `[exec]` (global engine defaults) for an engine setting | a program argument, which has no declaration route beyond its program route |
| Default | a program argument's or function parameter's declared default, a module parameter's initializer, an engine setting's portable default | |

- **`@inherit`.** Another command's command line, environment, `@config`, and
  `@inherit` never contribute. An address naming no registered command draws a
  warning and supplies nothing.
- **`@config`.** A program argument takes its value only when that program is
  the selected one; a function `@param` takes it as the default of every
  reaching call, like a host value.
- **Manifest `[config]`** supplies program arguments, module and function
  parameters, and engine settings alike.
- **Default.** A required program argument has no default: left unsupplied by
  every tier, it is an error.
- **Shadowed engine settings.** A program-route leaf with the bare name of an
  engine setting sets a same-named parameter instead when one claims that
  spelling; the setting is then addressed by the quoted key
  `"std.config.NAME"`.

#### Engine settings after the initial value

These tiers choose an engine setting's **initial** value; a source write to
`std/config::X` overrides it from its program point onward
([positional effect](#initial-values-and-writes)). For example, `--sandbox
Native` overrides both `[prog.main] sandbox = "Sandbox"` and
`[exec] sandbox = "Sandbox"`; a later
`std/config::sandbox := AgentSandbox::Disabled` overrides the flag
from that point on. A call omitting `sandbox` uses its agent's host-configured
sandbox mode, when one exists, in place of a `sandbox` from the declaration
route or default ([`sandbox`](agent-calls.md#sandbox)).

#### Hosts without some tiers

Hosts without some tiers skip them.

- **Inline `-c` source** has no program or declaration route and no manifest:
  all its parameters (program arguments, module and function parameters)
  resolve as CLI > `@opt-env` > `@inherit` > `@config` > default, while its
  file-backed imports keep their module routes.
- **The REPL** has no selected program: engine settings resolve as CLI >
  `[exec]` > declared default, `@inherit` and `@config` apply nothing, and a
  `program def` declared there is an ordinary function, so its named-only
  parameters are supplied as `main(x = 5)`.

### Config-file schema

**`[exec]`.** The `[exec]` table holds global engine defaults under the settings' names
(`strict-json`, `trace-file`) beside the execution options `echo` and
`max-call-depth`; any other `[exec]` key draws an undeclared-key warning and is
ignored.

**Qualified tables.** A program's qualified table is its module suffix (the entry file's stem, or
a package-qualified route) followed by its declaration path: `[prog.main]` for
`main` in `prog.agl`. One table supplies both the program's engine-setting
overrides and its value parameters. A longer suffix, or an exact quoted module
route such as `["review-tools/review".review.main]`, disambiguates same-leaf
modules.

```toml
[exec]
sandbox = "Native"

[prog.main]
sandbox = 'Sandbox(memory = Some("8G"))'
```

**Command-path tables.** A program a package registers as a command is also
addressed by that command path and by every
[alias](../../commands/pkg.md#aliases) path naming the command: `agm dv
review`, registered for `review-tools/review::main`, reads `[dv.review]`
however the program is run — as the command, by installed reference, or by
file path. Setting one leaf through two spellings of the same program in one
config layer is an error.

**Inherited group tables.** Every proper prefix of a command path is an
inherited group table (`[dv]` for `dv review`): a deeper prefix wins over a
shallower one, and the program's exact tables win over any of them regardless
of config layer. A leaf an
inherited table sets joins ambiguity checks but is exempt from undeclared-key
warnings, since a descendant command may consume it. So is a leaf of a group
table of other registered commands where that table is also a module's table
or a loose entry file's stem table.

**Schema sections.** AgM's own schema sections — `[agent]`, `[deps]`,
`[modules]`, `[packages]`, `[params]`, and `[warnings]` — keep their own
meaning at every depth, so no route passes through one: a module whose stem is
`agent` has no `[agent.<program>]` route, and a package command whose first
word is a section name is rejected.

## Tracing

While tracing is active, a conforming host writes one JSON object per line.

**Record envelope.** Every record starts with `kind`, `ts`, `file`, `line`,
`col`, and `pid`, in that order:

- `ts` is an ISO-8601 local timestamp with an offset;
- `file`, `line`, and `col` identify the source location when known and are
  `null` otherwise. Source columns are 1-based;
- `pid` is the id of the process that wrote the record.

Each record is written with a single append, so concurrent processes' records
do not interleave on local filesystems.

**Run boundaries.** `run_start` records the invoked `command` and selected
`function` when known. It also includes:

- `arguments` by program parameter name;
- `parameters` for host-seeded `@param` bindings and `def` parameters of other
  functions (keyed `module::function::param`, a scope path preceding the
  function name);
- `config` for other host-seeded values.

Parameter and config keys use qualified names. Run boundaries delimit each
execution, including entries appended to a shared file. Positional source
writes may enable or disable tracing, so records outside the active interval
(including run start or end) can be absent.

**Values.** Trace records encode values by their runtime shape, uniformly
across events:

- enum values retain their `$case` tag, and decimal values are exact text
  strings;
- a non-empty dict whose keys are not text is written as an array of
  `{"key": …, "value": …}` entries; text-keyed and empty dicts are objects;
- cycles and non-data values degrade to markers.

Tracing records only observable boundaries:

- run start (with the invoked command, selected `program def` function, and
  host-supplied values when known) and end (with success/failure);
- stdout emitted by `print`;
- each agent request and response. A request records the fully composed prompt,
  the selected `Agent` value as given (`agent`, variant and payload), the agent
  actually dispatched after [`[agent]` defaults](../../commands/agl.md#agent-defaults)
  (`effective_agent`, a `$case`-tagged object), the `AgentSandbox` it runs under
  (`sandbox`, the session's fixed one for a session ask), the `SessionTransport`
  member name it is driven through (`transport`), attempt information, and output
  contract; a response records its full content or transport/cancellation
  outcome;
- every `exec` and `shell` invocation (command, exit code, duration, stdout, stderr, and
  timeout flag);
- an exception only when it escapes the program uncaught;
- records a companion emits through `runtime.trace` ([FFI](ffi.md#trace-hook)).

Ordinary expression evaluation is not traced.

## Results and termination

A run ends in one of three ways:

1. **Success** — all statements executed; the host can observe the final
   bindings, each scoped one under its full path spelling.
2. **Pre-execution failure** — a static error, program-argument validation error, or
   host configuration error; nothing was executed.
3. **Uncaught exception** — the program started and an exception reached the
   top. The host's message writes it with [`Show`](traits.md#show); the result it
   observes carries the exception's type name, its fields keyed by their
   effective JSON name, and the exception's source location
   ([Exceptions](exceptions.md#where-exceptions-come-from)). A field
   holding a value with a reference cycle ([Types](types.md#cycles)), or a
   value of a kind with no JSON representation, is reported as a placeholder
   marker, so reporting a failure never fails. A field whose declared type
   has no JSON form is reported from its value alone: an enum member carries
   its effective `$case` tag ([`@json-name`](attributes.md#name-and-json-name),
   else `@name`, else the declared name), nested record and exception fields
   are keyed by their effective JSON names as in the typed encoding, and a
   non-empty dict with non-`text` keys is an array of `{"key": …, "value": …}`
   objects.

When the run ends early — by an uncaught exception, `std/os::exit`, an
interrupt, or termination by SIGTERM or SIGHUP — the `finally` bodies pending
at that point run, innermost first, before the run's cleanup
([Exceptions](exceptions.md#finally)). In the REPL, Ctrl-C runs the cancelled
entry's pending `finally` bodies.

### Child processes

A process the program forked through `std/ps` belongs to the run until it is detached.

- **Success.** The run waits for every such process still running. Their results are discarded; a
  failure nobody consumed is reported as a warning that names the call site that forked the
  process.
- **Any other end** — an uncaught exception, `std/os::exit`, an interrupt (Ctrl-C), or
  termination by SIGTERM or SIGHUP. The run terminates those processes (SIGTERM, then SIGKILL
  after a grace period), each unwinding and releasing what it owns, before the run's other
  cleanup. A second interrupt during termination kills them at once.

Surviving members of an attached child's process group are terminated during cleanup, even if
the child has already finished. A detached process is neither waited for nor terminated.

In the REPL, a process belongs to the session and outlives the entry that forked it. Ctrl-C
cancels the entry and terminates only the processes that entry forked; an entry that ends with
an uncaught exception does the same. Leaving the REPL (`:quit`, `:exit`, Ctrl-D,
`std/os::exit`, or a termination signal) or `:reset` terminates every attached process of every
entry.
