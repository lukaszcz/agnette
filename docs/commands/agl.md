# AgL workflow DSL

Four commands work with AgL sources. The language itself is documented in the
[AgL language reference](../agl/reference/index.md).

| Command | Purpose |
|---|---|
| [`agm exec`](#agm-exec) | Run an AgL program from a file, an installed package, or inline source |
| [`agm check`](#agm-check) | Statically check AgL files without running anything |
| [`agm test`](#agm-test) | Run the tests written in AgL sources |
| [`agm repl`](#agm-repl) | Evaluate AgL interactively in a persistent session |

Several sections under `agm exec` also apply to
[registered package commands](pkg.md#registered-commands) and, except for program arguments, to
`agm repl`:

| Topic | Sections |
|---|---|
| A program's parameters on the command line | [Program arguments](#program-arguments), [Host parameters](#host-parameters) |
| Text forms of `Agent` and `AgentSandbox` values | [Host Agent syntax](#host-agent-syntax), [Host AgentSandbox syntax](#host-agentsandbox-syntax) |
| How agents are invoked | [Agents](#agents), [Agent defaults](#agent-defaults), [Agent command interpolation](#agent-command-interpolation), [Session runners](#session-runners) |
| Config tables, precedence, and `std/config` writes | [Configuration](#configuration) |

## `agm exec`

Run an AgL program.

```bash
agm exec review.agl                       # run the file's only program
agm exec review.agl src/ --max-rounds 2   # pass the program's own arguments
agm exec review.agl -p triage::main       # select one of several programs
agm exec review_tools/review::main        # run a program of an installed package
agm exec -c 'print "hello"'               # run inline source
```

```text
agm exec [--echo|--no-echo] [--strict-json|--no-strict-json]
         [--max-call-depth N] [--agent AGENT] [--sandbox SANDBOX]
         [--timeout DURATION|--no-timeout]
         [--trace|--trace-file PATH|--no-trace]
         [--debug|--no-debug] [--parse-error-retries N]
         [--no-stdlib] [--warning NAME=LEVEL]...
         [-I DIR]... [-p PATH]
         (FILE | PACKAGE/MODULE::PROGRAM | -c SOURCE) [ARG]... [--NAME VALUE]...
```

**Source.** The program comes from exactly one of:

- `FILE` — an AgL source file. An existing `FILE` path wins even if its name contains `::`.
- `PACKAGE/MODULE::PROGRAM` — an installed program reference, resolved through the active
  package selection (`agm exec review_tools/review::main`).
- `-c SOURCE` — inline source text.

**Entry program.** `exec` initializes the linked program and invokes one `program def`:

- A file must declare at least one `program def`. Its sole entry runs, or the one selected with
  `-p` by declaration path (`review::main`); several entries with none selected are an error.
- Inline source without a `program def` is wrapped in a synthetic `program def main`.
- Inline source declaring a `program def` is an ordinary module with a static root, so its
  statements and non-constant bindings belong in the program body.

Either way, inline source resolves in source order and reports the same diagnostics as the same
declarations in a file.

Tokens after the source are the selected program's own [arguments](#program-arguments).

### Module resolution

Imports resolve against an unordered set of search roots:

- the directory of `FILE` (the working directory for `-c`), unless `FILE` belongs to a package,
  whose modules are reachable only under the package name;
- if that directory is inside a development package: that package and the recursive closure of
  its relative-`path` manifest dependencies, each contributing its `src/` tree under its package
  name;
- the active installed packages ([effective selection](pkg.md#concepts)), likewise under their
  names, except those a development package above replaces;
- the selected standard library (below);
- the AgM home's global `lib` directory (overridable by `[modules] lib_root`);
- `[modules] roots` from any config layer;
- `-I`/`--module-path` roots.

A module name must resolve to exactly one file across all roots; zero or several distinct files
are static errors (exit 1).

**Standard library.** The standard library is the first of:

1. `AGM_STDLIB`, replacing the whole selection (the active package is not mounted as well);
2. a development `std` checkout whose module tree holds `FILE` (or the working directory),
   whatever version it declares;
3. the active immutable `<AgM-home>/packages/std/<AGM_VERSION>/` package matching the running
   binary; a selected active package of another version is an error;
4. Agnette's bundled copy (`agnette/stdlib/` in a wheel, `packages/stdlib/` in a source checkout)
   when no active package is selected, or its store tree is absent, damaged, or different from
   the bundled copy, so a wheel runs AgL even when the home has no active `std`.

**AgM home.** `AGM_HOME` selects the whole runtime home (config, sandbox settings, global
library, package store); by default AgM uses `<prefix>/.agm` for an executable installed as
`<prefix>/bin/agm`, if that directory holds a package store index, then `~/.agm`. `AGM_STDLIB`
relocates only the standard library.

**Configured roots.** `[modules] lib_root` and `roots` are
[path-valued settings](config.md#path-valued-settings). An entry naming no directory is skipped
with a `warning:` naming it and its config file; an `-I` root naming no directory is an error
(exit 1) before anything runs.

**Python companions.** A module or file-backed entry declaring `extern def`
([Python FFI](../agl/reference/ffi.md)) needs a companion `.py` at the same path. The path is
derived, not searched, so root ambiguity never applies. A missing companion is a static
diagnostic, which `agm check` reports too. Companions are imported only for a run, so one that
fails to import or lacks a declared extern name as a callable attribute is an error (exit 1) of
`agm exec`, before the program starts.

**Resources.** `resource` and `resource-dir` ([Expressions](../agl/reference/expressions.md))
anchor at the declaring module's directory or owning package root, so calling them from inline
`-c` source or a direct `agm repl` entry is a static error.

### Options

#### Source and program

| Option | Meaning |
|---|---|
| `-c SOURCE`, `--code SOURCE` | AgL program source text, instead of `FILE`. |
| `-p PATH`, `--program PATH` | Select a `program def` by declaration path (`main`, `review::main`). With a `PACKAGE/MODULE::PROGRAM` reference, replaces its program path and keeps its module. |
| `ARG`, `--NAME VALUE` | The selected program's own value parameters; see [Program arguments](#program-arguments). |
| `-h`, `--help` | The selected program's help, or `agm exec`'s own; see [Tokens and help](#tokens-and-help). |

#### Modules and warnings

| Option | Meaning |
|---|---|
| `-I DIR`, `--module-path DIR` | Add a module search root (repeatable), relative to the working directory; it must be an existing directory. |
| `--no-stdlib` | Disable the automatic `import std/prelude::*` in the entry and all library modules. |
| `--warning NAME=LEVEL` | Set a named static warning's level (repeatable): `allow` (drop it), `warn` (report it), or `deny` (report it as an error). |

- **Explicit prelude imports.** Regardless of `--no-stdlib`, a module whose explicit import
  expansion includes `std/prelude` gets that contribution instead of the automatic prelude, so
  plain `import std/prelude` leaves prelude names qualified-only.
- **Warning levels.** `--warning` overrides the `[warnings]` [config table](config.md#warnings);
  a source `@allow` region outranks both. An unknown name or level, or one name given two
  different levels, is a usage error (exit 1).

#### Execution options

| Option | `[exec]` key | Default | Effect |
|---|---|---|---|
| `--echo` / `--no-echo` | `echo` | off | Echo live agent progress and the final response to stderr |
| `--max-call-depth N` | `max-call-depth` | `256` | Maximum recursion depth |
| `--agent AGENT` | `agent` | `AgentPi()` | The agent of `ask` and `chat` calls without `agent` |
| `--sandbox SANDBOX` | `sandbox` | `Sandbox` | The sandbox mode of agent calls without `sandbox` |
| `--strict-json` / `--no-strict-json` | `strict-json` | lenient | How agent JSON output is parsed |
| `--timeout DURATION` / `--no-timeout` | `timeout` | none | Initial shell-command and agent idle timeouts |
| `--trace` / `--trace-file PATH` / `--no-trace` | `trace`, `trace-file` | off | Trace logging |
| `--debug` / `--no-debug` | `debug` | off | Debug mode |
| `--parse-error-retries N` | `parse-error-retries` | `4` | Default `parse-error-retries` for `ask` |

`--echo` and `--max-call-depth` are options of `agm exec` itself. The other flags set the
[engine settings](#engine-settings), which follow their own naming rules.

- **`--echo` / `--no-echo`** overrides `[exec] echo`. Independently of echo, when tracing is
  enabled the agent response record groups intermediate progress and stderr chunks in its
  `intermediate_output` array. Each item has a `type` (`message`, `tool_call`, `tool_result`,
  `progress` for unclassified output, or `stderr`) and text, and may include `tool_name` and
  `tool_call_id`; final output is recorded as `content`.
- **`--max-call-depth N`** overrides `[exec] max-call-depth`. Exceeding the limit raises
  `RecursionError`.
- **`--agent AGENT`** seeds `std/config::agent`, in [host Agent syntax](#host-agent-syntax). An
  `AgentCommand(...)` command is shell-split and validated before execution; a malformed one
  (e.g. an unclosed quote) exits 1 with nothing run.
- **`--sandbox SANDBOX`** seeds `std/config::sandbox`, in
  [host AgentSandbox syntax](#host-agentsandbox-syntax).
- **`--strict-json`**: agents must return exactly one bare JSON value (no fences, prose, or
  repair). **`--no-strict-json`** (default): recover exactly one JSON value from chatty output
  (stripping fences/prose, repairing trivially malformed JSON), then validate it strictly
  against the schema. `ask`'s [`strict-json`](../agl/reference/agent-calls.md#strict-json)
  argument overrides either per call.
- **`--timeout DURATION`** overrides the initial shell-command and agent idle timeouts, seeding
  `std/config::timeout` with `Some(DURATION)`. `DURATION` is a positive number of seconds, such
  as `90` or `1e3`, or a number without an exponent and a unit `s`, `m`, or `h`; zero is rejected.
  Completion offers the units after a number. **`--no-timeout`** removes configured ones,
  seeding `None`.
- **`--trace` / `--trace-file PATH` / `--no-trace`** are mutually exclusive. Tracing is **off by
  default** (on under `debug`).
    - `--trace` writes to an auto-timestamped path under `.agent-files/logs/` in the root of the
      enclosing git repository, or in the working directory outside one.
    - `--trace-file` writes a JSONL trace to `PATH`. A configured `trace-file` also turns tracing
      on, even beside `trace = false`.
    - `--no-trace` disables tracing, overriding `[exec] trace = true`.
    - These options set the initial state; a `std/config::trace := true` write still enables
      tracing.
    - `run_start` records supplied program arguments, seeded module and function parameters
      (the latter keyed `module::function::param`), and host config values.
- **`--debug` / `--no-debug`** seeds `std/config::debug` (overrides `[exec] debug`). Debug mode:
    - keeps the temporary files and directories created by `std/fs::temp-file` and
      `std/fs::temp-dir` instead of removing them, when the run ends with `debug` set;
    - turns trace logging on unless `trace` or `trace-file` is given on the CLI or in
      configuration.
- **`--parse-error-retries N`** seeds `std/config::parse-error-retries` (overrides
  `[exec] parse-error-retries`). A negative `N` exits 1 before execution.

#### Engine settings

An **engine setting** is one of the eight `std/config` bindings that configure the running
engine: `agent`, `sandbox`, `strict-json`, `timeout`, `trace`, `trace-file`, `debug`, and
`parse-error-retries` ([reference](../agl/reference/host-environment.md#engine-settings)). A
program can also write them at run time; see
[Source-level engine settings](#source-level-engine-settings-stdconfig).

Their flags (`--strict-json`, `--agent`, `--sandbox`, `--timeout`, `--trace`, `--trace-file`,
`--debug`, `--parse-error-retries`, with their `--no-...` forms) are not options of `agm exec`
itself. Each engine setting is a [host parameter](#host-parameters) of the selected program,
at the last claim level:

- **A parameter can shadow the bare flag.** The program's value parameters and every module and
  function parameter it reaches claim a name first, so a parameter named `timeout` shadows
  `--timeout`. A program with an `agent: Agent` argument (as `devel review` has) therefore binds
  `--agent` to the argument, while the engine agent stays settable as `--std.config.agent` and
  `[exec] agent`.
- **The qualified spelling always works.** Every engine setting stays addressable as
  `--std.config.NAME` (`--std.config.timeout 30s`, `--no-std.config.timeout`) and, in a program
  table, as the quoted key `"std.config.timeout"`.
- **A flag outranks config.** A flag given on the command line outranks every config layer; the
  full chain is under [Precedence](#precedence).
- **`agent` and `sandbox` need no import.** Both are decoded before execution, overriding
  qualified program-table and `[exec]` config, and are effective whether or not the program
  loads `std/config` or `--no-stdlib` is given.

`--echo` and `--max-call-depth` are not engine settings: no parameter can take their names
([Reserved names](#reserved-names)), and they have no `std/config` binding.

### Program arguments

The selected `program def`'s value parameters are the command line after the source. A required
parameter fills a positional slot and a defaulted one becomes a `--NAME` flag:

```agl
program def main(target: path, max-rounds: int = 3, fix: bool = false) -> unit =
  print "Reviewing %{target}: up to %{max-rounds} rounds, fix = %{fix}"
```

```bash
agm exec review.agl src/ --max-rounds 5 --fix
agm exec review.agl --help                     # the program's own help
```

The language-side rules are in
[Program arguments](../agl/reference/host-environment.md#program-arguments).

#### Positional slots and flags

Whether a parameter is a positional slot, a named flag, or both follows its type, default, and
[zone attribute](../agl/reference/attributes.md#zone-attributes); the full table is under
[Command-line projection](../agl/reference/host-environment.md#command-line-projection). In
short:

- a required `x: T` without a zone attribute fills a positional slot, and a defaulted
  `x: T = VALUE` becomes `--x`;
- a required `bool`, `Option[T]`, or `Optional[T]` stays `--x` / `--no-x`, since a positional
  slot cannot spell the negative;
- `@arg-pos` is never addressable by name, `@arg-std` accepts a positional token or `--x`, and
  `@arg-named` requires `--x`.

A positional token skips an `@arg-std` slot already given as `--x` when a later required slot can
be reached only by position. AgL calls retain their declared parameter zones.

#### Flag forms

A name-addressable parameter's type selects its flag form; every value-taking flag also accepts
`--x=VALUE`:

| Type | Flag |
|---|---|
| `bool` | `--x` / `--no-x`, no value |
| `Option[T]` | `--x VALUE` (`Some`) / `--no-x` (`None`); `VALUE` verbatim for `text`, [host Agent syntax](#host-agent-syntax) for `Agent`, else strict JSON or [value syntax](../agl/reference/host-environment.md#value-syntax) for `T` |
| `Optional[T]` | Like `Option[T]`, plus the exact `--x default` spelling for `Default` |
| `text` | `--x VALUE`, verbatim |
| `Agent` | `--x VALUE`, in [host Agent syntax](#host-agent-syntax) |
| `json` | `--x VALUE`, strict JSON or a value-syntax literal restricted to JSON-shaped data (no constructor calls) |
| other | `--x VALUE`, strict JSON or [value syntax](../agl/reference/host-environment.md#value-syntax) validated against the type |

- **Own `Parse`.** A type with its own `Parse` instance, or the `T` of `Option[T]` and
  `Optional[T]`, [reads the value text itself](../agl/reference/host-environment.md#a-types-own-parse),
  from the command line, `@opt-env` or a config string: a `duration` takes `30m`, a `path`
  `~/x`.
- **Positional tokens.** A positional token is read exactly as the same parameter's `--x VALUE`
  is: for an `@arg-pos` or `@arg-std` slot of `Option[T]` or `Optional[T]` it is a `T` and
  supplies `Some` (`hi` for `Option[text]`), and `default` supplies `Optional`'s `Default`. A
  positional slot has no `--no-x`, so `None` comes from `--no-x` on an `@arg-std` parameter or
  from an omitted parameter's declared default; a `bool` slot takes `true` or `false`.
- **Value placeholders.** A parameter typed by a type alias shows the alias's name in capitals
  (`PATH`, `REF`), also as the `T` of `Option[T]` or `Optional[T]`; an alias of the whole optional
  type shows its own name. `@opt-metavar` replaces the placeholder.
- **`path` parameters.** A `path` parameter — `path`, `Option[path]`, `Optional[path]`, or an
  alias of one — expands a leading `~` in its value, also on the command line and from
  `@opt-env` ([Reading paths](../agl/reference/types.md#reading-paths)), as `--trace-file` does.
  Shell completion offers filesystem paths for its value (`--x <TAB>`, `-x <TAB>`,
  `--x=<TAB>`) and for its positional slot.
- **`git::ref` and `duration` parameters.** Completion offers `HEAD` and the branches and tags of
  the current repository, and a typed number with each unit (`5` gives `5s`, `5m`, `5h`).
- **Other values.** A `bool` completes `true` and `false`, an `enum` its members that need no
  arguments (a member's `@name` when present), `Option[T]` and `Optional[T]` what `T` does
  (`Optional` also `default`), and any other type without its own `Complete` instance nothing.
  Candidates follow `--x`, `-x`, and
  `--x=`, and fill the positional slot.

The `path`, `git::ref` and `duration` candidates come from standard-library `Complete`
instances. `--no-stdlib` disables automatic prelude imports, not explicit imports, so these
instances can still provide completions when their modules are explicitly imported.

Completion works alike under `agm exec FILE`, a registered package command, and for engine
settings (`--agent`, `--sandbox`, …).

A type with its own `Complete` instance is completed by running its `completions` function, for
at most 2 seconds; see [completion](../agl/reference/host-environment.md#completion). In Bash
and zsh, if the instance fails or has no matches, AgM does not fall back to filenames.

Path completion, here and for AgM's own path arguments, lists the entries of the typed
directory and keeps it as typed; directories end in `/`. `~/` lists the home directory. Names
starting with `.` appear only once a `.` is typed. A directory that is missing or unreadable
offers nothing.

#### Omitted and invalid arguments

An omitted argument resolves through the one [precedence chain](#precedence); a required one
left unresolved is an error.

Reported as CLI usage, before any agent runs:

- a value from the command line or an `@opt-env` variable that fails to parse;
- a parameter supplied twice (two flags, or positional plus `--x`);
- an unrecognized `--flag`;
- more positionals than positional-capable parameters.

A value from a config table that fails to parse is a configuration error instead (exit 1, no
usage).

Config tables differ from flags in two ways:

- **Positional-only parameters have no key.** An explicit `@arg-pos` parameter skips the config
  table; an unzoned required parameter retains its config key.
- **A key cannot spell `None`** for `Option[T]` or `Optional[T]`: a present key normally supplies
  `Some`, and an absent one falls through to the declared default. For `Optional[T]`, the exact
  string `"default"` supplies `Default`; pass `--no-x` for `None`.

#### Reserved names

A parameter whose projected flag collides with a reserved flag has no static check, only a host
one:

- selecting that program for execution fails;
- `--help` and shell completion silently fall back to `agm exec`'s own help and options.

`agm exec` reserves:

- its own options: `--help`/`-h`, `--program`/`-p`, `--code`/`-c`, `--module-path`/`-I`,
  `--max-call-depth`, `--no-stdlib`, `--warning`, `--echo`/`--no-echo`;
- other parameters' projected flags (`cache: bool`'s `--no-cache` vs `no-cache: bool`).

The [engine settings](#engine-settings) are not reserved: a parameter may take an engine
setting's name and shadows its bare spelling.

A [registered package command](pkg.md#registered-commands) reserves `-h`/`--help`,
`--echo`/`--no-echo`, and `--max-call-depth`; its engine-setting flags are the same parameters as
under `agm exec`.

Because of the help fallback, `agm exec FILE --nope -h` prints `agm exec`'s help (exit 0) for a
colliding program, but is a usage error (exit 1) when the program's own parser exists to reject
`--nope`.

#### Tokens and help

- **`--`.** A bare `--` ends `agm exec`'s option scanning and reaches the program as its own
  end-of-options marker: in `agm exec FILE -- --odd-looking-value` and `agm exec FILE -- --help`
  the token after `--` is a positional. A `--` that introduces a flag-shaped source is consumed
  by `agm exec` instead (`agm exec -- --odd-name.agl` runs that file), so the program's marker
  needs a second one: `agm exec -- --odd-name.agl -- --odd-looking-value`.
- **Flag values.** A value-taking flag consumes the next token even if flag-shaped (`--msg --x`
  supplies `--x`); spell the value inline (`--msg=--x`) when the next token is meant as its own
  flag.
- **`-h`/`--help`.** The selected program owns the help flags:
    - With one entry program, or one selected by `-p`, `agm exec FILE -h`, `agm exec -h FILE`,
      and `agm exec FILE -p NAME --help` print its help: usage line, `@doc` description, and per
      visible parameter its flags, value placeholder, and `@doc`.
    - A `-h` where a value is expected (`--msg -h`, `-va -h`) is that value, and the program
      runs.
    - With several entries and none selected, `agm exec`'s help is printed with the `-p`
      choices; an unreadable source or an unprojectable parameter also falls back to it.

#### Inline programs

- Inline `-c` source without a `program def` gets a parameterless synthetic `main`, so it accepts
  no `ARG`/`--NAME` tokens; declare a `program def` to add parameters.
- Even then it takes no positionals: a bare token after `-c SOURCE` is the mutually exclusive
  `FILE` selector (`agm exec -c '…' hello` fails with
  `error: positional argument 'hello' is not allowed with -c/--code, …`), although `-c … --help`
  shows a positional usage slot for positional-capable parameters.
- Named options work, so give inline programs only standard or named-only parameters.

#### Attributes on a parameter

Language-side definitions: [Program arguments](../agl/reference/host-environment.md#program-arguments).

| Attribute | Effect on the CLI |
|---|---|
| `@doc("prose")` | On the `program def`, the help's description; on a parameter, that option's help entry |
| `@opt-name("flag-word", ...)` | Names the long flags, their negations, and config keys; the first is canonical |
| `@opt-short("t", ...)` | Adds short flags beside the long flags |
| `@opt-env("VAR", ...)` | Reads the first nonempty variable when no CLI token supplies the parameter |
| `@opt-metavar("PATH")` | Replaces the value placeholder in usage and help |
| `@opt-hidden` | Omits the parameter's `--name` entry from `--help` and from shell completion; a positional-capable parameter keeps its usage slot |

- **Short flags.** A short flag takes `-t VALUE` or `-tVALUE`. One-letter flags group (`-abc` is
  `-a -b -c`), and only the last may take a value, so in `-va -h`, `-h` is `-a`'s value, not a
  help request. Completion offers short spellings alongside long ones, except for `@opt-hidden`
  parameters.
- **Empty environment variables.** An empty `@opt-env` variable counts as unset
  (`VAR= agm exec FILE` falls through to the config table, then the default), so it cannot
  deliver an empty `text`; use a `""` default or `--x=""`.

### Host parameters

A `@param let` or `@param var` binding (a *module parameter*), or a `@param` parameter of a `def`
(a *function parameter*), that the selected program reaches becomes a host option. One that is
merely imported has no option, help entry, or configured value, and a config key naming it draws
no warning. Reachability, claim levels, shadowing, and precedence are specified in
[Host parameters](../agl/reference/host-environment.md#host-parameters).

**Flag spellings.** A parameter is spelled bare, by its external name alone (`--verbose`), when
that spelling resolves to it, and always by dotted qualified flags
([External names and spellings](../agl/reference/host-environment.md#external-names-and-spellings)):

- an `A/logging` parameter `verbose` is `--verbose`, `--logging.verbose`, or
  `--A.logging.verbose`; one in `scope debug` adds the scope path (`--logging.debug.trace`);
- a function parameter adds its function's path, a method's receiver included: `max-steps` of
  `refine` in `devel/review` is `--review.refine.max-steps` or
  `--devel.review.refine.max-steps` (never `--refine.max-steps`), and `aspects` of
  `Agent::review` is `--review.Agent.review.aspects`;
- a loose or inline entry has no module prefix: parameter `n` of `f` is `--n` or `--f.n`, and a
  root module parameter `n` just `--n`.

Paths are dotted in flags and TOML; `::` is only for declaration paths in AgL source.

**Other rules.**

- `bool`, `Option[T]`, and `Optional[T]` also take `--no-...`; `@opt-short("v")` adds `-v`.
- A same-package parameter shadows a dependency's, and any parameter shadows an engine setting's
  bare name; a shadowed parameter keeps its qualified flags. Several parameters at one level make
  a spelling ambiguous only when used. See the
  [claim levels](../agl/reference/host-environment.md#claim-levels).
- A `@param` parameter of the selected `program def` is that program's own argument (one option,
  settable by the program's table and manifest like any other); every other command that reaches
  the program sees it as a function parameter.
- `@opt-env` is the fallback after CLI flags; `@opt-hidden` removes the entry from help and
  completion without disabling it.

**Help.** Selected-program help shows its usual options first, then one `Parameters of MODULE`
section for each module declaring a reached module or function parameter (`Module parameters`
for those the file itself declares), then an `Execution options` section listing the engine settings and the shared execution options. Each
visible parameter appears under its shortest resolving spelling, so a shadowed one shows only
qualified spellings; one with no resolving spelling is omitted.

### Host Agent syntax

Every CLI argument or TOML string of the standard `Agent` type — an `Agent`-typed program
parameter or flag, `--agent`, or the `agent` config key — is read as the first of:

1. a JSON object;
2. an [AgL value syntax](../agl/reference/host-environment.md#value-syntax) `Agent` member
   constructor call (`AgentCodex(model = "o3", thinking = "high")`, `AgentClaude("opus")`, bare
   or qualified `Agent::AgentPi(...)`) or a member name alone for its defaults (`AgentClaude`);
3. compact shorthand, every name and the effort optional:
    - `claude[/MODEL][@EFFORT]` → `AgentClaude(MODEL, EFFORT)`
    - `codex[/MODEL][@EFFORT]` → `AgentCodex(MODEL, EFFORT)`
    - `pi[/PROVIDER[/MODEL]][@EFFORT]` → `AgentPi(PROVIDER, MODEL, EFFORT)`
    - any other `PROVIDER/MODEL[@EFFORT]` → `AgentPi(PROVIDER, MODEL, EFFORT)`
4. otherwise a verbatim `AgentCommand` (`--agent 'worker --flag'`).

A config value may instead be a native TOML table, read directly as the tagged JSON object.

| Text | Reads as |
|---|---|
| `claude` | `AgentClaude()` |
| `codex@high` | `AgentCodex("", "high")` |
| `claude/sonnet@medium` | `AgentClaude("sonnet", "medium")` |
| `pi/anthropic` | `AgentPi("anthropic")` |
| `pi/openai/gpt-5@low` | `AgentPi("openai", "gpt-5", "low")` |
| `openrouter/qwen3` | `AgentPi("openrouter", "qwen3")` |
| `claude/opus[1m]@high` | `AgentClaude("opus[1m]", "high")` |
| `vertex/claude-sonnet-4@20250514@` | `AgentPi("vertex", "claude-sonnet-4@20250514")` |
| `bin/agent` | `AgentPi("bin", "agent")` |
| `./bin/agent`, `claude -p`, `claudex` | a verbatim `AgentCommand` |
| `openrouter/anthropic/claude-sonnet-4` | a verbatim `AgentCommand` |
| `claude/`, `claude:high`, `pi/anthropic/` | a host error |

**Shorthand rules.**

- **Effort.** The effort follows the last `@`.
- **Omitted parts.** An omitted name or effort is `""`, filled at dispatch from the
  [agent defaults](#agent-defaults): bare `claude` is `AgentClaude()`, `claude@high` sets only
  the effort, and `pi/anthropic` only the provider.
- **Characters.** Provider and effort start with a letter or digit and continue with
  `[A-Za-z0-9._+-]`, so `./agent` stays a command. A model may also contain `@`, `:`, `[`, and
  `]` (`claude/opus[1m]@high`, `ollama/llama3:8b`).
- **A model containing `@`** takes a trailing `@` for no effort
  (`vertex/claude-sonnet-4@20250514@`) or an explicit effort
  (`vertex/claude-sonnet-4@20250514@high`).

**Native text.** Text is *native* when, ignoring surrounding whitespace, it starts with `claude`,
`codex`, or `pi` in any case, followed by the end of the text, `/`, `@`, or `:`.

- Native text that breaks its form (`claude/`, `claude:high`, `pi/`, `pi/anthropic/`, surrounding
  whitespace as in ` claude` or `claude `) is a host error, never a verbatim command.
- A name followed by anything else is not native: `claude -p` and `claudex` are commands.
- `pi/` takes at most `pi/PROVIDER/MODEL`, so a model id containing `/` needs the constructor
  form (`AgentPi("openrouter", "anthropic/claude-sonnet-4")`).

**Other text.**

- Two-segment text such as `bin/agent` reads as Pi shorthand, so write a relative command path as
  `./bin/agent`.
- Generic text with three or more segments (`openrouter/anthropic/claude-sonnet-4`) is not
  shorthand but a verbatim command.
- Text that is a member call or name alone but fails to read or bind — an unclosed
  `AgentClaude(model = "x"`, an unknown field, a qualifier naming anything but `Agent` — is a
  host error, not a verbatim command.
- Whitespace-only text is always a host error, never a verbatim empty command.

### Host AgentSandbox syntax

Every CLI argument or TOML string of the standard `AgentSandbox` type — an `AgentSandbox`-typed
program parameter, `--sandbox`, or the `sandbox` config key — is read as strict JSON or one
[AgL value syntax](../agl/reference/host-environment.md#value-syntax) literal:

- a bare member name (`Native`, `Disabled`, `Sandbox`), or a member's `@name` spelling from the
  standard library's declaration (`native` or `auto` for `Native`, `none` for `Disabled`),
  accepted whether or not the program loads it;
- a member constructor call (`Sandbox(memory = Some("8G"))`). `Sandbox`'s fields all default, so
  an omitted field fills from its own declared default — `Sandbox` and `Sandbox()` construct the
  same value as one another.

Unlike [`Agent`](#host-agent-syntax), there is no compact shorthand and no verbatim-command
fallback: text that fails to parse and validate is a host error.

### Agents

The language-side semantics of agent calls are in
[Agent calls](../agl/reference/agent-calls.md); this section covers what the host does.

**Structured output.** `ask` uses native response schemas for Claude Code (`--json-schema`) and
Codex (`--output-schema`) when the target fits their strict schema subset. AgM wraps and unwraps
the response for transport; the AgL result type is unchanged.

- Pi, custom commands, unconstrained `json`, open dictionaries, and records with defaulted fields
  use schema instructions in the prompt.
- The agent may ignore the requested schema, so every response is validated by AgL. One that
  does not match, including one without the envelope, gets the configured parse retries; a retry
  spells the schema out in the prompt.
- Text and unit results do not request a native schema.

**Selecting the agent.** `ask` takes a typed `Agent` value as `agent`. Without one it uses the
lazy default session, which at first use snapshots `std/config::agent` and that agent's default
sandbox mode: its [configured `sandbox`](#agent-defaults) while that applies, else
`std/config::sandbox`. Later free asks reuse that agent, sandboxing, and conversation. This program-body fragment
assumes a `Review` type and an `artifact` binding:

<!-- agl-check: fragment -->
```agl
let reviewer = AgentClaude("sonnet", "medium")
let review: Review = ask("Review %{artifact}", agent = reviewer)
let summary: text = ask "Summarize %{artifact}"
```

**Agent constructors.** `AgentCommand(command)`, `AgentClaude(model = "", thinking = "")`,
`AgentCodex(model = "", thinking = "")`, and `AgentPi(provider = "", model = "", thinking = "")`
each build their own argv; select one with an `Agent` value or `std/config::agent`.

- An empty field passes no flag unless a configured [agent default](#agent-defaults) applies.
- The built-in `std/config::agent` is `AgentPi()`, so `[agent]` chooses its provider, model, and
  effort; with none set, the Pi CLI's own defaults apply.

**Interactive chat.** Use `chat` to hand the terminal to an agent's interactive UI:

```agl
program def main(log: path) -> unit =
  chat("Help me debug the failure recorded in %{log}", agent = AgentClaude())
  AgentCodex().chat "Review the fix in the working tree"
  print "Finished"
```

`chat` and `Agent::chat` are ordinary externs in `std/agent`, returning `unit`.

- The prompt defaults to `""`; free `chat` uses the current `std/config::agent`.
- Each call starts a fresh conversation and waits until the agent exits, inheriting stdin,
  stdout, and stderr.
- They accept `sandbox` and `env` with the same defaults as an explicit-agent `ask`, apply
  configured agent defaults, and allocate a controlling terminal inside an AgM sandbox.
- AgM ignores SIGINT and SIGQUIT while waiting, as for `std/os::edit`.
- There is no idle timeout, response capture, parsing, or retry.
- Launch failures and nonzero exits raise `AgentCallError`.
- `AgentCommand` keeps its command and prompt-file interpolation; supply an interactive command.

`Session::chat(prompt = "")` opens the same UI on a session's conversation instead, under the
sandboxing and environment the session opened with; asks before and after it share the
conversation ([session runners](#session-runners)). `chat` is a member of the `Agentic` trait, so
code generic over agents and sessions can chat with either.

### Agent defaults

The `[agent]` config section supplies defaults for an `AgentClaude`, `AgentCodex`, or `AgentPi`
field that is `""` — the Pi provider, the model, and the effort (`thinking`) — and the agent's
sandbox mode. It applies when `agm exec`, `agm repl`, or a package-registered command uses the
agent (`ask`, `chat`, their Agent methods, or sessions), and under `agm test` to the agents of a
test that [allows real ones](#effects-in-a-test), which reads it when first needed.

**Tables.** Each CLI has one table level per name field, and each level allows these keys:

| Table | Keys |
| --- | --- |
| `[agent.claude]` | `effort`, `sandbox`, `background-wait`, `model`, model tables |
| `[agent.claude.MODEL]` | `effort`, `sandbox`, `background-wait` |
| `[agent.codex]` | `effort`, `sandbox`, `model`, model tables |
| `[agent.codex.MODEL]` | `effort`, `sandbox` |
| `[agent.pi]` | `effort`, `sandbox`, `provider`, `model`, provider tables |
| `[agent.pi.PROVIDER]` | `effort`, `sandbox`, `model`, model tables |
| `[agent.pi.PROVIDER.MODEL]` | `effort`, `sandbox` |

**Resolution order.** Empty fields resolve in order, each lookup using the names already
resolved:

1. the Pi provider from `[agent.pi]`;
2. the model: Pi from `[agent.pi.PROVIDER]`, then `[agent.pi]`; Claude and Codex from
   `[agent.claude]` or `[agent.codex]`;
3. the effort, the sandbox, and the background wait, each from the most specific table on the
   resolved provider and model that sets it.

```toml
[agent.claude]                            # every Claude model
model = "opus"
effort = "medium"
sandbox = "Native"
[agent.claude.opus]                       # one Claude model
effort = "high"
[agent.codex."gpt-5.1-codex"]             # one Codex model ([agent.codex] for all)
effort = "xhigh"
[agent.pi]                                # every Pi provider and model
provider = "anthropic"
effort = "low"
[agent.pi.anthropic]                      # one Pi provider
model = "claude-sonnet-4-5"
effort = "medium"
[agent.pi.anthropic."claude-sonnet-4-5"]  # one Pi provider/model
effort = "high"
[agent.pi.anthropic.claude-haiku-4]       # narrower table: the Pi CLI's own default
effort = ""
```

With this config:

| Agent | Runs with |
|---|---|
| `AgentClaude()` (`--agent claude`) | `--model opus --effort high`: the model from `[agent.claude]`, then the effort from `[agent.claude.opus]` |
| `AgentClaude("sonnet")` | `--effort medium` |
| `claude@low` | `opus` at `low` |
| `AgentPi()` (the built-in `std/config::agent`) | provider `anthropic`, model `claude-sonnet-4-5`, effort `high` |

Every Claude call omitting `sandbox` runs `Native`.

**Sandbox.** `sandbox` takes [host AgentSandbox syntax](#host-agentsandbox-syntax).

- It applies to a call that omits `sandbox` (`ask`, `ask-request`, `chat`, `Session::open`, and
  the default session) only while `std/config::sandbox` comes from `[exec]` or the engine
  default: it ranks just above `[exec] sandbox` in the [precedence](#precedence) chain. A CLI
  flag, program table, `@config`, or manifest `[config]` value overrides it, and so does a source
  write from that program point on.
- `std/agent::default-sandbox(agent)` returns the sandbox mode such a call uses.

**Background wait.** `background-wait` limits how long a non-interactive Claude call waits, after
Claude's last turn, for its background subagents and commands: a positive number of seconds, or a
number with unit `s`, `m`, or `h`.

- When the limit passes, Claude Code stops the unfinished work and still reports success.
- By default there is no limit: AgM turns off Claude Code's own (10 minutes). The agent
  [idle timeout](#configuration), if set, still applies.
- AgM passes the limit in `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS`; a value the call's environment
  already has overrides the setting.

**Set, empty, and absent keys.**

- A table that sets a key, even to `""`, ends that key's lookup: `effort = ""` restores the agent
  CLI's own default for that model or provider instead of falling through to a broader table, and
  `model = ""` or `provider = ""` passes no flag. `sandbox = ""` uses `std/config::sandbox`, and
  `background-wait = ""` sets no limit.
- Only an absent key falls through; with nothing set, no flag is passed.
- A non-empty field is never overridden, and `AgentCommand` is unaffected.

**Names in table headers.**

- Quote a model or provider name containing any character outside TOML bare keys
  (`A-Za-z0-9_-`), such as `"gpt-5.1-codex"`, `"llama3:8b"`, or `"opus[1m]"`; unquoted, a dot
  splits it into nested tables and other characters are invalid TOML.
- The setting keys share their table with the names below it: `[agent.claude.effort]` configures
  a model named `effort`, but cannot coexist with an `effort` key on `[agent.claude]`.

**Loading and validation.** The section layers like [any other config](index.md#configtoml) and
is read once, at startup, from the merged config. It is validated strictly; an invalid section is
a fatal config error (exit 1) before anything runs:

- every key of `[agent]` must be a `claude`, `codex`, or `pi` table (a bare `[agent] effort` is
  an error);
- each table allows only the text settings listed above plus its name sub-tables, and every
  `sandbox` and `background-wait` must decode;
- tables nest no deeper than `[agent.claude.MODEL]`, `[agent.codex.MODEL]`, or
  `[agent.pi.PROVIDER.MODEL]`.

**What a program sees.** The AgL value itself keeps its empty fields (printing shows them), and
so does `Session::open(a).agent`, which is `a` as given; `Session::default().agent` instead
reports the agent the default session runs with, defaults applied. Agent trace records carry
both: `agent`, the value as given, and `effective_agent`, the agent dispatched.

### Agent command interpolation

The argv an `Agent` builds (an `AgentCommand`'s command string; provider records' fixed flags)
interpolates `%{name}` strictly from the call's `env` (by default the program's ambient
environment) plus `PROMPT_FILE`, which wins on conflicts. No workflow variables are added.

- `%%` is an alias of `%{PROMPT_FILE}`, and `\%{` stands for a literal `%{`.
- The command is split into arguments by shell quoting rules before interpolation, so an inserted
  value stays within one argument, whatever it contains.
- A prompt-file placeholder places the prompt file there; otherwise AgM appends `@<path>`, except
  `AgentCodex`, which pipes the prompt on stdin.
- AgL text literals interpolate `%{…}` themselves, so write `\%{PROMPT_FILE}` inside
  `AgentCommand("…")`.
- An unresolvable hole raises a catchable `AgentCallError` with `cause`
  `"interpolation_failure"`.

### Session runners

Every agent call runs in a session (an explicit-agent ask in a short-lived one) whose runner the
`Agent` member and `SessionTransport` select. See
[Agent calls](../agl/reference/agent-calls.md#sessions) for the session semantics.

| Agent, transport | Invocation | Native optional operations |
| --- | --- | --- |
| `AgentCommand`, `Cli` | the command | `chat` |
| `AgentClaude`, `Cli` | `claude -p --session-id <id> …`, later prompts `--resume <id>` | `chat`, `compact`, `fork` |
| `AgentCodex`, `Cli` | `codex exec --json … -` starts a thread, `codex exec resume <id> --json … -` continues it (prompt on stdin) | `chat` |
| `AgentPi`, `Cli` | `pi -p --session-id <id> …` | `chat`, `fork` |
| `AgentPi`, `Rpc` (the `AgentPi` default) | one persistent `pi --mode rpc …` process | `chat`, `compact`, `fork`, `set-name`, `stats` |

`…` stands for the member's non-empty fields, after [agent defaults](#agent-defaults):
`--model`/`--effort` (Claude), `--model`/`-c model_reasoning_effort=` (Codex),
`--provider`/`--model`/`--thinking` (Pi), plus the sandbox mode's permission flag
([sandbox](../agl/reference/agent-calls.md#sandbox)).

Every runner supports `ask`, `reset`, and `close`; any other operation raises `SessionError`.

**Chat.** A `chat` runs the same invocation without the non-interactive flag, the prompt as its
last argument: `claude --session-id <id> …` (`--resume <id>` once the conversation has started),
`codex resume <id> …`, `pi --session-id <id> …`; a command session runs its command with the
terminal attached. A Pi RPC session stops its process for the chat and resumes the conversation
in a new one afterwards. Limits:

- a Codex session can chat only after its first `ask`, which starts the thread;
- a Claude conversation that begins with a chat the user leaves without sending anything is not
  saved, so the next operation fails;
- Pi finds a session by the working directory, so chat from the directory the session asks from.

**Session names.** A non-empty `Session::open` `name` is passed to Claude and Pi and rejected for
command and Codex sessions.

**Single-prompt asks.** An explicit-agent ask that sends a single prompt
(`parse-error-retries = 0`, or a `text` or `unit` target) runs Claude or Codex as a plain prompt
command (`claude -p …`, `codex exec --json … -`).

**Codex.**

- Sandboxed Codex invocations (asks, sessions, `chat`) add `--no-daemon`, so execution stays
  inside the sandbox instead of a shared host daemon; the installed Codex must support the flag.
- A failed Codex turn reports the error from its JSONL output (`turn.failed` or `task_complete`)
  rather than the stderr tail.
- An ask Codex rejects as `server_overloaded` is resent after 5, 10, 20, 40, and 60 seconds
  before it fails.

**Command sessions.** A continuing `AgentCommand` session requires an unescaped `%{SESSION_ID}`
in its command. AgM substitutes a generated id into the argv (not the child environment); the
command must use it to create or resume its transcript.

- Free `ask` with an `AgentCommand` default agent and `Session::open(AgentCommand(...))` open
  continuing sessions; opening one from a command without the placeholder raises `SessionError`.
- An explicit-agent ask (`AgentCommand(...).ask(...)` or `ask(..., agent = AgentCommand(...))`)
  needs none: without it, each corrective retry reruns the command with the complete prompt.

### Configuration

`config.toml` supplies defaults for everything the command line can set: the
[`[exec]` table](#exec-table) holds global defaults, and [qualified tables](#config-routes)
address one program, module, or function. [Precedence](#precedence) ranks them against CLI flags
and source attributes.

#### `[exec]` table

`[exec]` supplies host defaults, overridable by CLI flags. Its keys are the
[execution options](#execution-options):

```toml
[exec]
echo = false                    # echo agent progress and final responses to stderr
max-call-depth = 256            # recursion call-depth limit
agent = "claude/sonnet@medium"  # native shorthand or custom command
sandbox = "Native"              # bare member name or a Sandbox(...) constructor call
strict-json = false             # lenient JSON recovery is the default
timeout = "30m"                 # initial shell-command and agent idle timeout
trace = false                   # trace logging off by default; set true to enable
# trace-file = "trace.jsonl"    # explicit trace path (omit for auto timestamped path)
debug = false                   # keep std/fs temporary paths after exit; trace unless configured
parse-error-retries = 4         # default parse-error-retries for ask
```

- **Engine settings and host options.** All keys but `echo` and `max-call-depth` are
  [engine settings](#engine-settings), which a program can also change with
  [`std/config` writes](#source-level-engine-settings-stdconfig). Agent output echo is a host
  option and has no source-level register.
- **Host option values.** `echo` must be a boolean and `max-call-depth` a positive integer;
  another value exits 1 before execution, naming the key.
- **None values.** A blank `timeout` or `trace-file` string, or a `timeout` given as a
  non-positive TOML number, means none, and masks a lower source's value. These are the config
  file's spellings of none, as `--no-timeout` is the command line's; they are not durations.
- **Durations.** A timeout is a positive duration. One of zero written as text
  (`timeout = "0"`, `--timeout 0s`), or one too long to wait for, is rejected like any other
  invalid duration, on every surface.
- **`debug` and tracing.** `debug` turns tracing on only when neither `trace` nor `trace-file` is
  set at any source, a none `trace-file` included.
- **Table values.** A table value (such as `agent` or `sandbox` as a TOML table) in a higher
  config layer replaces a lower layer's value wholesale, like any host parameter.
- **Other keys.** A key `[exec]` does not declare draws a warning on stderr and is ignored.

#### Config routes

A **route** is the config table that addresses one declaration, named by module suffix and scope
path. The language reference defines the routes and their special cases
([Config routes](../agl/reference/host-environment.md#config-routes),
[Config-file schema](../agl/reference/host-environment.md#config-file-schema)); in summary:

| Route | Example table | Supplies |
|---|---|---|
| Program route | `[review-tools.review.review.main]` | The selected program's engine-setting overrides, its value parameters, and overrides of the module and function parameters it reaches |
| Declaration route of a module parameter (its **module route**) | `[A.logging]`, `[A.logging.debug]`, `["A/logging".debug]` | A module's parameters, at its root or in a scope |
| Declaration route of a function parameter | `[devel.review.refine]`, `[review.refine]`, `[review.Agent.review]` | A function's or method's parameters |
| `[exec]` | `[exec]` | Engine settings for every program |

Leaves use `@opt-name` when present.

How `agm exec` forms the tables:

- **Module component.** A loose entry file's module component is its `.agl` stem. A file run
  from a package (development checkout, installed store tree, or selected standard library)
  keeps its package-qualified route, like an installed reference.
- **Program route.** A `review::main` program in `review-tools/review` reads engine overrides and
  its value parameters from `[review-tools.review.review.main]`, a shorter unambiguous suffix, or
  the exact quoted route `["review-tools/review".review.main]`. It overrides a module or function
  parameter through any resolving spelling: the bare external name, or a dotted qualified
  spelling as a quoted key such as `"A.logging.verbose"`, which reaches a parameter whose bare
  name a nearer declaration claims.
- **Group tables.** A [registered command](pkg.md#registered-commands)'s program route also
  inherits from its [group tables](pkg.md#registered-commands): a table named for a proper prefix
  of the command's path — its own or an alias's — feeds every command beneath it, deepest prefix
  first, below the program's own tables but above `@inherit`.
- **Loose and inline entries.** An entry module no package owns (a loose file or `-c` source) has
  no declaration route: a loose `prog.agl`'s own `@param let own` is set through its program
  route, `[prog.main] own = 11`, never `[prog] own = 11`. Inline `-c` programs have no program
  route either.

#### Precedence

Every argument, module parameter, function parameter, and engine setting takes the first value
supplied, left to right; each tier is specified under
[Precedence](../agl/reference/host-environment.md#precedence):

```text
CLI > @opt-env > program route > @inherit > @config > manifest [config] > declaration route > default
```

- **Program route** — the program's own tables, then a registered command's group tables.
- **[`@inherit`](../agl/reference/attributes.md#inherit)** — another command's configured value:
  the first address yielding a value supplies it, read from that command's program tables, then
  its package's manifest `[config]`. An address naming no registered command draws a warning on
  stderr and supplies nothing.
- **[`@config`](../agl/reference/attributes.md#config)** — the selected program's own entries,
  which set module parameters, function parameters, and the program's own signature arguments
  (`main::x`).
- **[Manifest `[config]`](pkg.md#config)** — for a package-owned program, further defaults,
  signature arguments included: its own command table, then an inherited group table, then the
  manifest root.
- **Declaration route** — `[exec]` for an engine setting.
- **Engine settings** take no `@opt-env` and no `@inherit`, and a source write overrides every
  tier from its program point on; see
  [Source-level engine settings](#source-level-engine-settings-stdconfig).
- **Inline `-c` entries** have no config-file route or manifest, but `@inherit` and `@config`
  still apply to their arguments and module and function parameters; their imported modules
  retain their declaration routes.

#### Unrecognized keys

A key in the selected program's table naming neither a name-addressable parameter nor an engine
setting (typically a misspelling) is reported on stderr and ignored; one naming a positional-only
parameter is reported with a distinct message (supply it positionally). Either way the program
runs on its declared defaults.

The qualified table of another program the run loads (a sibling in the same file, or a program of
an imported module) is checked as that program's own: each key draws the warning it would draw
with that program selected, so settings meant for it are not reported.

A key in a table that encloses a declaration's table is reported and ignored likewise unless it
names a `@param` binding of that scope: a scope's table (`[A.logging.debug]`, enclosing
`[A.logging.debug.flush]`) or a method receiver's (`[review.Agent]`).

A key set in a loose entry file's stem table (`[prog] own = 11` for `prog.agl`) or in the table of
one of its scopes (`[prog.debug]`) is reported and ignored too, since those tables are no routes
of the file: only a table of one of the file's programs, or a key an imported module routed to
that table declares, is read there.

The check is per run: a table is judged against the modules the run loads. A table names a
module by suffix, so a key meant for a module this run does not load, in a table that also
matches a loaded module or the entry file's stem, is reported as well; the warning says only that
this run reads nothing under that key. A table no loaded declaration is routed to is not examined.

Two kinds of key are exempt from this warning, since either may be another command's default
rather than this one's typo:

- a key an inherited group table sets, and a key in a group table of other registered commands
  that is also a loaded module's table or a loose entry file's stem table;
- a key in a registered command's own table that a registered descendant command consumes
  instead.

#### TOML values

A TOML value is already host-native, unlike a CLI token or `@opt-env` variable, which are always
text.

| TOML value | Parameter type | Read as |
|---|---|---|
| string | any but `json`, `Option[json]` or `Optional[json]` | the same way a CLI token is (verbatim for `text`, else strict JSON or value syntax) |
| string | `json`, `Option[json]` or `Optional[json]` | the parameter's own JSON *string* value, never re-read as JSON source or value syntax; for `Optional[json]`, `"default"` is `Default` |
| table or array | any | the matching JSON object or array |

- **Own `Parse`.** A string for a type with its own `Parse` instance is read by it, with the
  directory of the file that sets it
  ([details](../agl/reference/host-environment.md#a-types-own-parse)).
- **Nested strings.** A string nested inside a table or array is read exactly as a top-level
  string of that position's type is, so `levels = ["Debug", "Info"]`,
  `points = ["Point(1, 2)", { x = 3, y = 4 }]`, and `workers = ["claude/opus@high", "codex"]` all
  decode; a string in a nested `json` position stays a JSON string.
- **Dict keys.** A native table given for a `dict` reads each table key as a string of the key
  type would be read at that position, whatever the dict's JSON form: `{ "2.0" = "a" }` for an
  `int` key, `{ Blue = 1 }` or `{ bleu = 1 }` for an enum key (declared name or JSON tag),
  `{ "Point(x = 1, y = 2)" = "a" }` for a record key, and `{}` for any.
- **Entry arrays.** A dict whose JSON form is an array of `{"key": …, "value": …}` entries also
  accepts an array of `{ key = …, value = … }` tables.
- **Enum members.** A CLI token, `@opt-env` value, or config string for an enum whose members are
  all fieldless names a member by its declared name, its `@name`, or its JSON name —
  `--level Debug` and `--level debug` alike for `@json-name("debug") Debug`. Where one spelling
  is one member's JSON name and another's declared name, the JSON name wins.

#### Source-level engine settings (`std/config`)

A program sets its [engine settings](#engine-settings), mutable bindings backed by the live
engine and readable by qualified reference, by importing `std/config` and writing them:

```agl
import std/config

record Plan
  tasks: array[text]

program def main(spec: path) -> unit =
  std/config::agent := AgentClaude("sonnet", "medium")
  std/config::strict-json := true                # agents must answer with bare JSON
  std/config::parse-error-retries := 2           # ask's default corrective retry count
  std/config::trace-file := Some("trace.jsonl")  # trace to this file from here on

  let plan: Plan = ask "Plan the implementation of %{spec}"
  for task in plan.tasks do
    print task
```

A qualified target (`std/config::KEY := …`) always works; after `import std/config::*`, so does
bare `KEY := …`.

| Setting | Example write | Effect |
|---|---|---|
| `agent` | `std/config::agent := AgentClaude("sonnet", "medium")` | The agent of later calls without `agent` |
| `sandbox` | `std/config::sandbox := AgentSandbox::Native` | The sandbox mode of later calls without `sandbox` |
| `strict-json` | `std/config::strict-json := true` | Require bare JSON from agents |
| `timeout` | `std/config::timeout := Some(30)` | Shell-command idle timeout |
| `trace` | `std/config::trace := true` | Enable trace logging for this program |
| `trace-file` | `std/config::trace-file := Some("trace.jsonl")` | Explicit trace path |
| `debug` | `std/config::debug := true` | Keep `std/fs` temporary paths after the run |
| `parse-error-retries` | `std/config::parse-error-retries := 2` | `ask`'s default corrective retry count |

`timeout` (`Option[duration]`, in seconds) takes `Some(600)` or `None`; `trace-file`
(`Option[path]`) takes `Some("…")` or `None`.

**Precedence.** For every engine setting:

```text
source write > CLI > program table > @config > manifest [config] > [exec] > engine default
```

- `@config` is the selected program's own [`@config`](../agl/reference/attributes.md#config)
  entries.
- The [manifest `[config]`](pkg.md#config) tier applies to a package-owned program and resolves
  its own command table, then an inherited group table, then the manifest root.
- For an agent call omitting `sandbox`, the agent's [configured `sandbox`](#agent-defaults) ranks
  just above `[exec] sandbox`.
- Engine settings take no `@inherit`.
- CLI, config, `@config`, and the manifest supply the **initial** value; a source write overrides
  it from that program point on: after `--no-trace`, `std/config::trace := true` enables tracing
  from there, and `std/config::strict-json := true` overrides `[exec] strict-json = false`.

**Positional effect.** Writes take effect positionally, like `var` mutation:

- `trace`/`trace-file` writes reconfigure the trace destination for subsequent calls;
  `trace-file := Some(path)` enables tracing, and a later `trace := false` disables it without
  clearing the path.
- `strict-json` and `timeout` writes affect subsequent agent-output parsing and `exec` and `shell`
  calls.
- `debug` matters only when the run ends: its final value decides whether `std/fs` temporary
  paths are kept.

**Invalid values.**

- `parse-error-retries` must not be negative: a negative source write raises the catchable
  `RangeError` (exit 2 when uncaught) and leaves the setting unchanged; a negative CLI, config,
  `@config`, or manifest value exits 1 before execution.
- An invalid engine value in any config tier exits 1 before execution, as an undecodable bool
  (`strict-json = "maybe"`) does; every `@config` value is checked even when a higher tier
  overrides it.

**Timeouts.**

- A CLI, program-table, or `[exec]` timeout seeds both the shell-command and agent idle timeouts; a
  source `timeout` write changes only the **shell-command** timeout. The agent idle timeout cannot
  change mid-program.
- A bad duration in a source write — zero or less, or too long to wait for — is a runtime AgL
  error (exit 2, as the write is evaluated at runtime); a
  bad `--timeout`, program-table, or `[exec]` value exits 1 before execution.
- Reading `timeout` gives seconds: `--timeout 10m` reads as `600`.

### Exit codes

| Code | Meaning |
|------|---------|
| `0` | The workflow completed successfully, or `std/os::exit(0)` requested success |
| `1` | Pre-execution failure: unreadable file, static language diagnostics (including invalid `case` coverage and a `deny`-level warning), host configuration error (including an invalid engine setting from the CLI, a config table, `@config`, or the manifest, or an invalid `[warnings]` table), or program-argument validation failure; it can also be requested with `std/os::exit(1)` |
| `2` | The workflow executed but ended with an uncaught AgL exception; it can also be requested with `std/os::exit(2)` |
| `130` | The run was interrupted by Ctrl-C (for example, cancelling an agent call); execution unwinds through cleanup |
| `3`–`255` | Requested by `std/os::exit(code)` |
| `128+N` | Terminated by signal `N` (SIGTERM → `143`, SIGHUP → `129`), after the run's cleanup |

`std/os::exit` accepts only the portable range `0..255`, so every supported host preserves
the status; an out-of-range value raises `RangeError` instead of terminating.

### Forked processes

Processes the program forked with `std/ps` and did not detach are awaited at a normal end (their
results are discarded and unconsumed failures are warned about). Ctrl-C, SIGTERM, SIGHUP,
`std/os::exit`, and an uncaught exception terminate them instead, before the run's other
cleanup. Detached processes are left alone. See
[Child processes](../agl/reference/host-environment.md#child-processes).

### Diagnostics and warnings

- **Errors.** Error diagnostics (static errors, including non-exhaustive or redundant `case`
  arms, host configuration errors, program-argument failures) and uncaught AgL exceptions go to
  stderr and set the exit code.
- **Uncaught exceptions.** Reported as `AgL exception: Type(field = value, ...): message: at
  path:line:col`. A standard-library exception with a message omits its fields, which the
  message already words. [`Show` instances](../agl/reference/traits.md#show) apply: an
  exception with its own is reported as `AgL exception: ` followed by what it writes, and a
  field reaching a value with one is written with it. A `show` that raises leaves `<Type>`.
- **Agent failures.** Agent transport failures include the captured stderr tail in the exception
  message, even when agent output echo and tracing are disabled.
- **Warnings.** Advisory warnings go to stderr as `path:line:col: warning: message [NAME]`,
  the location extended to `col-endcol` or `col-endline:endcol` for a warning about a range, and
  end in the warning's name (the [catalog](../agl/reference/warnings.md#catalog)); at the
  default `warn` level they never affect the exit code and the program runs to completion.
- **Warning levels.** Levels come from `--warning`, then the `[warnings]`
  [config table](config.md#warnings), then the default `warn`; a source `@allow` outranks both. A
  `deny`-level warning is printed as `error: message [NAME]`, exits 1, and nothing runs. A
  [registered package command](pkg.md#registered-commands) has no `--warning` flag and uses
  `[warnings]` only.
- **Installed code.** Warnings anchored in installed code (store packages, including the managed
  `std`, and the shipped standard library), including an entry file inside one, are never
  reported or denied. Development checkouts, `AGM_STDLIB`, loose module roots, and loose files
  are local.
- **Program output.** Program `print` output goes to stdout, free of diagnostics.

### Compilation cache

Imported modules, including the standard library, are precompiled on demand into
`$XDG_CACHE_HOME/agm/agl` (default `~/.cache/agm/agl`). Source and dependency edits, compiler
updates, and relevant compilation settings invalidate artifacts automatically; initialization and
execution always use the current invocation's configuration and runtime state. The cache is
disposable: deleting it or making it unavailable does not prevent execution.

## `agm check`

Statically check AgL files: nothing is evaluated and no agent runs.

```bash
agm check workflow.agl             # one program file
agm check lib/*.agl                # library modules, no `program def` required
```

```text
agm check [-I DIR]... [--no-stdlib] [--warning NAME=LEVEL]... FILE...
```

Run the full **static** pipeline (parse, module loading, scope resolution, type checking, match
compilation, lowering) on each `FILE` and print GNU-style diagnostics. Every `FILE` is checked
independently, in argument order, even after a failure; a clean `FILE` prints nothing.

Differences from `agm exec`:

- **No `program def` is required**, so `agm check` can check library modules directly. `agm exec`
  requires an entry `program def`.
- **A `program def` is validated with its module**, including that each value parameter's type
  can cross the host/JSON boundary (`text` verbatim, or a finite, JSON-decodable data type; a
  function type is rejected), and that the file's import closure declares no parameters sharing
  a full spelling (as for `agm exec`).
- **No entry is selected, configured, or run**: no argument projection, no `-p`.

[`agm pkg check`](pkg.md#agm-pkg-check) is different: it validates a package's manifest and module-tree
discipline (dependency declarations, mounted roots, registered command references), not AgL
program correctness.

### Module resolution

The [`agm exec` roots](#module-resolution), assembled fresh per `FILE`, since they anchor at the
checked file.

### Options

| Option | Meaning |
|---|---|
| `-I DIR`, `--module-path DIR` | As for [`agm exec`](#modules-and-warnings), per checked file and its library modules. |
| `--no-stdlib` | As for [`agm exec`](#modules-and-warnings), per checked file and its library modules. |
| `--warning NAME=LEVEL` | As for [`agm exec`](#modules-and-warnings) (repeatable); a `deny`-level warning is an error. |

### Exit codes

| Code | Meaning |
|------|---------|
| `0` | No `FILE` produced an error-severity diagnostic |
| `1` | Some `FILE` produced an error-severity diagnostic (a `deny`-level warning included), was unreadable or missing, or had an invalid module-root or `[warnings]` configuration; also a usage error, such as no `FILE` |

### Diagnostics and warnings

Diagnostics go to stderr in `agm exec`'s compiler style: location, `error:` or `warning:`,
message. Most carry a span, so the location has one of four shapes:

```text
path:line: error: message
path:line:col: error: message
path:line:col-endcol: error: message
path:line:col-endline:endcol: error: message
```

Related notes are indented two spaces under their diagnostic. A diagnostic from an imported
module carries that module's path. **Warnings** (e.g. a TAB character in code) do not affect the
exit code unless denied (`--warning NAME=deny` or `[warnings]`), which turns one into an error; each
ends in its name in brackets:

```text
path:line:col: warning: message [tab-indentation]
```

### Example

```bash
agm check workflow.agl
agm check lib/*.agl                    # library modules, no `program def` required
agm check -I vendor/ workflow.agl       # add an extra module search root
agm check --no-stdlib lib/helpers.agl
```

```bash
$ agm check lib/helpers.agl            # clean: no output
$ echo $?
0
$ agm check bad.agl                    # static error on stderr
bad.agl:3:11-24: error: 'undefined-name' is not defined.
$ echo $?
1
```

## `agm test`

Run [`@test`](../agl/reference/attributes.md#test-and-cases) functions, each in a process of its
own.

```bash
agm test                                              # the tests of the package here
agm test tests/review.agl                             # one file
agm test tests/review.agl::refine-loop                # one test, or every test of a scope
agm test 'tests/time.agl::parses-durations[1h]'       # one case
```

```text
agm test [-I DIR]... [--no-stdlib] [--warning NAME=LEVEL]... [--jobs N] [--timeout DURATION]
         [--fail-fast] [--show-output] [--quiet] [--list] [TARGET...]
```

A test passes if its function returns. Test assertions come from `std/test`: `assert`,
`assert-eq`, and `raised`, which returns the exception an action raises.

```agl
import std/test::*

@test
@doc("Text splits at every separator.")
def splits-words() -> unit =
  assert-eq("a b".split(" "), ["a", "b"])
  assert(raised(fn() => [1][1]) is IndexError)
```

### Targets

| Target | Selects |
|---|---|
| none | The tests of the package containing the current directory (its `tests/`); an error outside a package |
| a directory with `package.toml` | The tests under its `tests/` |
| another directory | The tests of the `.agl` files under it |
| `FILE.agl` | All tests of the file |
| `FILE.agl::PATH` | The test, or all tests of the scope, at the declaration path `PATH` |
| `FILE.agl::PATH[LABEL]` | One case of a test with cases |

- Quote a target with a case label: `[...]` is special to shells.
- A directory search skips subdirectories that have a `package.toml` of their own, and files
  without `@test`. Naming a file without `@test` is a command-line error.
- A test selected by several targets runs once. A directory, `PATH` or `LABEL` that selects no
  test fails the run.
- A case of a type with a [`Show` instance](../agl/reference/traits.md#show) is labelled by
  what `show` returns, or `<Type>` where it raises, exits, needs an agent or HTTP, or does not
  return within the `--timeout`. It runs apart from the command, its output discarded, and sees
  the declared defaults of parameters and settings.
- Any other case is labelled by its record's `name` field if that is `text`, else its first
  `text` field, which shows by the `Show` of its type as above; a `text`, `int`, `decimal`, `bool`
  or fieldless enum value is its own label; any other case is `#N`, its position from 1. Cases
  sharing a label each get the suffix `#N`. A test whose `@cases` array is empty is an error of
  its file.

`--list` prints the selected tests and cases, as targets, without running them.

### Module resolution and requirements

Each file has its own module roots, those [`agm check`](#module-resolution_1) gives it, so a
[test module](../agl/reference/packages.md#test-modules) may import its package's `src/`
modules, its other test modules and its
[test dependencies](pkg.md#test-dependencies).

Before compiling a file of a package, `agm test` checks that the packages the file may import
are available in the versions the manifest requires, and that the package's Python
requirements are satisfied (for a test module, the test ones too). A file whose requirements
are unmet fails like one that does not compile. The message of an unmet test dependency names
`agm pkg install --editable DIR` (with `--project` when the version in effect comes from the
[project store](pkg.md#project-store), and names the `[packages]` pin holding the package, if
any); that of an unmet Python requirement, [`agm pkg sync`](pkg.md#agm-pkg-sync) or an install,
whichever repairs it.

### How tests run

All selected files are compiled first, each once. A file that does not compile fails the run
but not the other files. Tests then run in parallel, in forked processes.

- **Isolation.** Each test initializes the modules afresh, in a fresh, empty working
  directory with a `TMPDIR` of its own, both removed afterwards. Standard input is empty and
  the environment is inherited.
- **Hermetic configuration.** Configuration only locates modules and packages. Engine settings
  and `@param` parameters have their declared defaults: no config file, manifest `[config]` or
  environment option applies, nor does the `[warnings]` table. The two exceptions are the
  sandbox settings files, for a sandboxed shell command, and the agent configuration, for the
  agents a test allows.
- **Effects.** See [effects in a test](#effects-in-a-test).
- **Failure.** A test fails on an uncaught exception, a blocked effect, its timeout, or if its
  process ends before the function returns (a signal, or `std/os::exit`, even with status 0).

### Effects in a test

| Effect | By default | Replaced or allowed with |
|---|---|---|
| Shell commands (`exec`, `shell`, `std/git`) | real | `std/test`: `fake-exec`, `script-exec` |
| Agent prompts and chats | blocked | `std/test`: `fake-agent`, `script-agent`, `allow-real-agents` |
| `std/http` requests | blocked | `std/test-http`: `fake-http`, `allow-real-http` |
| `sysone/jev` requests | blocked | `std/test-http`: `allow-real-http`; they cannot be faked |

The sources of `std/test` and `std/test-http` document these functions. A fake is an AgL
function or a script of replies; the last fake or permission of a kind wins and lasts until
the test ends.

- A blocked effect raises
  [`BlockedEffectError`](../agl/reference/exceptions.md#blockedeffecterror) and fails the test
  even if it catches the exception.
- Opening, forking, resetting and closing a fake session sends nothing and is not blocked. A
  session stays fake or real as it was opened; within a handler, every operation on a real one
  but closing it is refused.
- After `allow-real-agents`, agent calls use the host's [agent](#agent-defaults) and agent
  sandbox configuration.
- A sandboxed shell command of the test is confined by the [sandbox settings files](run.md), without
  the `[run]` configuration, whether or not real agents are allowed.
- Nothing else is intercepted: the filesystem, `std/os` and other companions are real.

### Options

| Option | Meaning |
|---|---|
| `-I DIR`, `--module-path DIR` | As for [`agm exec`](#modules-and-warnings), per file. |
| `--no-stdlib` | As for [`agm exec`](#modules-and-warnings), per file. |
| `--warning NAME=LEVEL` | Set a warning's level over the default (repeatable); `[warnings]` does not apply. A `deny`-level warning is an error. |
| `--jobs N` | Run `N` tests at a time (default: the CPU count). |
| `--timeout DURATION` | Wall-clock limit per test: a positive number of seconds, or a number with unit `s`, `m` or `h`, such as `10m` (default: 60), as for [`agm exec --timeout`](#options). A test exceeding it is terminated with the processes it started. |
| `--fail-fast` | After the first failure, a file that does not compile included, start no more tests and terminate the running ones. |
| `--show-output` | Show the output of passing tests; failing tests always show theirs. |
| `--quiet` | Show progress as one character per test, and name only failures (see [the report](#report-and-exit-codes)). |
| `--list` | List the selected tests instead of running them. |

### Report and exit codes

One line per test, in selection order, gives its outcome (`PASS`, `FAIL` or `NOT RUN`), name
and duration. A failure adds the test's `@doc`, the exception or cause, its location, and the
test's output. A summary ends the report. Files that did not compile are reported first;
warnings and unmatched targets go to stderr. A warning or error that several files share is
reported once.

With `--quiet`, each test is one character instead: `.` passed, `F` failed, `-` not run. The
failures follow in full, and with `--show-output` the passing tests that printed something.

| Code | Meaning |
|------|---------|
| `0` | Every selected test passed (with `--list`: every file compiled and something was selected) |
| `1` | A test failed or did not run, a file did not compile, a target matched nothing, or nothing was selected |
| `2` | Command-line error: an unknown option, an invalid value, no target outside a package, or a target that is malformed, is neither a directory nor an `.agl` file, or names a file without `@test` |
| `128+N` | Terminated by signal `N` (Ctrl-C: 130, SIGTERM: 143, SIGHUP: 129), after cleanup |

## `agm repl`

Interactive AgL. Unlike `agm exec`, which runs a whole program in a fresh environment, the REPL
keeps a **persistent session**: each entry is parsed, statically checked (including pattern
coverage), and evaluated once against an environment accumulating bindings, types, and
declarations, so earlier results stay available and agent calls fire exactly once.

```bash
agm repl                                 # interactive console
agm repl --agent claude/sonnet@medium    # choose the session's default agent
agm repl --plain                         # plain line front end, e.g. in an editor buffer
```

```text
agm repl [--strict-json|--no-strict-json]
         [--echo|--no-echo]
         [--max-call-depth N] [--agent AGENT] [--sandbox SANDBOX]
         [--timeout DURATION|--no-timeout]
         [--trace|--trace-file PATH|--no-trace]
         [--debug|--no-debug] [--parse-error-retries N]
         [--quiet] [--no-stdlib] [--plain] [--warning NAME=LEVEL]...
```

A session is driven by AgL entries and [meta-commands](#meta-commands) such as `:help`, `:type`,
and `:quit`; see [Examples](#examples).

### Front ends

Both front ends share session and evaluation behavior:

- **Console** (prompt_toolkit): syntax highlighting, tab-completion, multiline editing,
  history, colour themes; see [Entry editing](#entry-editing) and
  [Console-only editing features](#console-only-editing-features).
- **Plain**: no styling, colour, or ANSI escapes. Same `agl> ` / `...> ` prompts; reads stdin
  lines and accumulates multiline entries like the console, so pasted or programmatically sent
  blocks work. For pipes and non-terminal consumers such as an editor's comint buffer.

Plain is used automatically when stdin or stdout is not a terminal, or `TERM=dumb`; `--plain`
forces it on a terminal. No flag forces the console onto a non-terminal.

### Session state

**Settings.** The REPL reuses `[exec]` settings for agent output echo, `agent`, `sandbox`, call
depth, JSON strictness, and timeout. As in `agm exec`:

- each typed `Agent` value selects its own backend command;
- `--agent` and `[exec] agent` accept [host Agent syntax](#host-agent-syntax), and `--sandbox`
  and `[exec] sandbox` accept [host AgentSandbox syntax](#host-agentsandbox-syntax);
- all are effective whether or not the session loads `std/config` or `--no-stdlib` is given;
- [`[agent]` defaults](#agent-defaults) apply.

**Default conversation.** Free `ask` lazily opens one default conversation, snapshotting `agent`,
that agent's default sandbox mode (as in [`agm exec`](#agents)), and the ambient
`std/env::environ` at first use; later free calls reuse them even if the settings change or
`setenv` is called. Explicit `Session::open` sessions stay live until
closed or the REPL exits. `:reset` clears AgL bindings and settings and closes host sessions: a
later free `ask` opens a new default conversation with freshly snapshotted values.

**Prelude.** Each loaded program gets the automatic prelude as in `agm exec`, so `Option`,
`Some`, `None`, etc. are unqualified from a fresh prompt.

**Entries and imports.** An entry resolves like a module, except that its imports are hoisted:
an `import` written after a declaration in the same entry still applies to the whole entry. How
the same source is split into entries never changes what a name selects. Imports resolve against
the [`agm exec` roots](#module-resolution) anchored at the working directory, as for `-c`; there
is no `-I`. Retained imports and `use` declarations, and which later ones replace them, are
described under [Modules: REPL](../agl/reference/modules.md#repl).

**Module and function parameters.** When the REPL first loads a module with `@param` bindings or
`@param` function parameters, it seeds them from their
[declaration routes](#config-routes): the module's route for bindings, the function's for its
parameters. It does not read program routes and offers no parameter flags. Loaded modules whose
parameters share a full spelling are rejected, as under `agm exec`. A seeded `var` keeps later
writes for the session; `:reset` restores the configured initial value when the module is loaded
again.

**Python companions and runtime state.**

- An imported module's `extern def` companion ([Python FFI](../agl/reference/ffi.md)) is
  imported once per session, so its module globals last for the session; `:reset` discards the
  cached companion and a later import creates new globals. It is also imported again when its file
  changes, or when a wildcard import of its module matches other modules, which gives the module's
  types new identities; functions kept from before keep the earlier companion.
- A value from `runtime.state(...)` instead belongs to the session: it survives across entries
  and is closed at `:reset` or exit, so `std/fs` temporary paths stay usable until then (or are
  kept, with `std/config::debug` set).
- A directory entered with `os::chdir` persists across entries and is restored at `:reset` or
  exit.
- A direct entry has no backing file, so it cannot declare `extern def` or call
  `resource`/`resource-dir`; imported file-backed modules use them normally.

### Entry editing

In both front ends:

- **Multiline editing is AgL-aware.** A complete entry submits; an incomplete one opens a
  `...>` continuation:
    - Enter on an unterminated block (`record`, `enum`, `if`, `case`, `try`, `do`, …) or a `$`
      literal header with nothing after it (`exec $`, `ask $`) continues.
    - A trailing body-less `record`/`exception` header also continues, since it can still take
      an indented field block; a blank line submits it as fieldless.
    - Trailing inner attributes (`@!doc`, `@!allow`) likewise continue, since an item may follow
      them.
    - Enter on a blank continuation line force-submits, except inside an open triple-quoted
      string.
    - The plain front end applies the same completeness test to stdin lines, except that an
      entry whose latest line is indented stays open until a blank line or end of input, since
      an indented block parses after every line yet can always take one more.
- **Ctrl-C cancels the current entry without exiting.** During a live agent call it interrupts
  the call and stops the entry. Effects completed before cancellation persist; unreached
  operations do not run.
- **Forked processes.** Processes the cancelled entry forked with `std/ps` are terminated, as
  when an entry ends with an uncaught exception; those of other entries keep running until
  `:reset` or exit terminates them (detached processes survive both).

### Console-only editing features

- **Highlighting** follows the live session. Highlighted: keywords, string/number literals,
  operators, builtin types (`text`, `int`, `decimal`, `bool`, `json`, `array`, `dict`, `unit`),
  and types and constructors declared in the session or the current line. Declaration sites
  colour by position (the name after `record`/`enum`/`type` is a type, an inline enum member
  after `|` a constructor), so a type and a like-named constructor differ even mid-declaration;
  at use sites a constructor call (`Box(…)`, `Ok::[…](…)`) colours as a constructor and an
  annotation as a type.
- **Completion** follows the live session too, offering keywords, builtin functions, binding
  names, and meta-commands. It offers nothing inside a string.
- **Themes**: **dark** (VS Code Dark+), **light** (VS Code Light+), and the default **auto**,
  which reads the terminal background from `$COLORFGBG` (set by most terminals; falls back to
  dark). `:theme dark|light|auto` switches and [saves](#saved-settings) the theme. In the plain
  front end `:theme` works and persists but has no visible effect.
- **History** persists in the AgM home's `repl_history` (`~/.agm/repl_history` by default).

### Saved settings

The `[repl]` config table holds the settings the meta-commands change. A meta-command saves its
setting to the AgM home's `config.toml` (`~/.agm/config.toml` by default); the keys can also be
set directly.

| Key | Default | Set by |
|---|---|---|
| `theme` | `"auto"` | `:theme dark\|light\|auto` |
| `echo` | `true` | `:set echo on\|off` |
| `echo-unit` | `false` | `:set echo-unit on\|off` |

`--quiet` turns echo off for one session without saving.

### Meta-commands

Meta-commands start with a single `:`; a line starting with `::` is an AgL entry (an anchored name):

| Command | Action |
|---------|--------|
| `:help` | List the available meta-commands |
| `:quit` / `:exit` (or Ctrl-D) | Exit the REPL, terminating the session's attached forked processes |
| `:reset` | Clear the whole session (bindings, types, declarations, imports, and uses), terminating its attached forked processes |
| `:type EXPR` | Type-check `EXPR` against the session and print its type (no eval); a module-level `@!doc` draws the `unused-module-doc` warning as in an entry |
| `:info NAME` | Show a declaration (including named instances), imported module, or scope region as concise AgL, with its documentation; the rich console highlights it. Details: [`:info`](#info) |
| `:bindings` / `:env` | List current bindings as `name : Type = value` |
| `:set echo on\|off` | Toggle result echoing |
| `:set echo-unit on\|off` | Toggle echoing `unit`-typed entries too (off by default) |
| `:load FILE` | Load a saved transcript by its original entries (each read exactly as typed, whatever its indentation), or an ordinary `.agl` file one item per entry. Details: [`:load` and `:save`](#load-and-save) |
| `:save FILE` | Write the accumulated session source and entry boundaries to a transcript |
| `:theme [dark\|light\|auto]` | Show or switch the syntax-highlighting theme; [saves](#saved-settings) it |

### Options

| Option | Meaning |
|---|---|
| `--strict-json` / `--no-strict-json`, `--agent AGENT`, `--sandbox SANDBOX`, `--timeout DURATION` / `--no-timeout`, `--debug` / `--no-debug`, `--parse-error-retries N` | The [engine settings](#engine-settings), as for `agm exec`; `debug` is read when the session ends. |
| `--trace` / `--trace-file PATH` / `--no-trace` | As for `agm exec`; with `--trace-file`, each evaluated entry appends its JSONL records to `PATH` as one trace *run*. |
| `--max-call-depth N` | As for `agm exec`. |
| `--echo` / `--no-echo` | Echo live agent progress and final responses to stderr, as in `agm exec`; defaults to `[exec] echo` (off). |
| `--quiet` | Do not echo entry results, for this session only (does not persist and overrides a saved `echo = true`). |
| `--no-stdlib` | Disable the automatic prelude for every loaded program (entries and library modules); explicit imports still work. `:reset` keeps this choice. |
| `--plain` | Force the plain [front end](#front-ends). There is no `--no-plain`. |
| `--warning NAME=LEVEL` | As for `agm exec` (repeatable); a `deny`-level warning rejects its entry with an inline error. |

The engine settings take their bare names only: there is no program to shadow them, and the
qualified `--std.config.NAME` spellings are not accepted. They resolve as CLI, then `[exec]`,
then the declared default.

### Evaluation notes

#### Entry results

- **Blank and comment-only entries** (`#` starts a comment) are no-ops: a fresh prompt, no error.
- **Expression entries** echo the value (`3`, `"hello"`); the text result of a standalone `ask`
  call is shown unquoted. **Binding entries** echo `name : Type = value`. Echo, `:bindings`
  and `:info` write values with their [`Show` instances](../agl/reference/traits.md#show);
  a `show` that raises leaves `<Type>`.
- **`unit`-typed entries** echo nothing by default. This covers both an explicit `()` result and
  a statement-like expression (`print`, `:=`, an else-less `if`, a loop, a discarded binding), so
  every `unit`-typed entry is silent uniformly. `:set echo-unit on` echoes them too.
- **Declaration entries** echo `NAME declared`, with the full path for a scoped declaration
  (`Tools::twice declared`) or `scope … end` region (`Tools declared`). `import`, `use`,
  `export`, and fixity declarations echo nothing.
- **Bare type expressions** (`int`, a declared `enum`/`record`/`type` name, `array[int]`,
  `(int) -> bool`, or a qualified spelling such as `lib::Agent::Mood`) echo the resolved type
  (`<type: int>`) rather than being rejected as values:
    - an unapplied generic such as `Option` shows its generic definition, and the name of an alias
      without parameters shows its target (a parameterised alias must be applied); elsewhere a type
      written through an alias is shown by the alias's name, as in value echoes and `:type`;
    - the name is looked up exactly as in an annotation;
    - a bare type entry may start with inner attributes (`@!doc`, `@!allow`), governed as in any
      entry, and a `:load`ed file holding a single bare type runs as one type entry;
    - this is a REPL convenience only: names that are also values (a record constructor, a
      binding) evaluate normally.

#### `:info`

`:info NAME` reads `NAME` exactly as an entry would.

**Name lookup.**

- Bare, qualified, applied-owner (`Slot[int]::Filled`), and alias-qualified spellings select what
  they select in an expression or type (including anchored `::name` spellings).
- A hidden, unknown, or ambiguous name reports that error, a hidden module or scope region
  included (a name removed by `hiding` reports the hiding under the written name).
- A builtin type (`int`, `text`, `bool`, ...) reads as a type, as in an entry, and is shown
  beside any same-named module or scope region (`json` after `import std/json`).
- A declaration of the same spelling takes precedence over a module or region, except that a lone
  slash route (`std/fs`, `/std/fs`) names the module.
- `:info` answers before the first entry; if the standard library fails to load, it reports that
  failure until an entry loads it.

**Declarations.**

- A declaration is shown by its written path — scope path and name in its declaring module —
  whichever spelling reached it: with `type G = Base` and `def Base::h`, `:info G::h` shows
  `def Base::h`.
- A record, enum, or exception shows its declaration (an exception with its `extends` base and
  own fields).
- A declaration's `@doc` is shown as an attribute line above its AgL (triple-quoted when
  multi-line), and a field's or enum member's `@doc` likewise above (or, for enum members,
  before) the field or member it documents.

**Modules and scope regions.**

- A module or scope region (`Debug`, `a::b`, `lib::Debug`) is whatever the spelling names as a
  qualifier in an entry, through imports, `use`, aliases, and regions declared in the session.
- An imported module shows its `@!doc` above `module std/fs`, a region above `scope a::b`. A
  module or region without documentation shows just its header.
- A spelling reaching several modules, regions, or a builtin type shows each under a label naming
  its source (`Module (lib):`, `Scope (this session):`, `Type (builtin):`) after a headline
  counting them (`json names a builtin type and a module.`).
- Re-opening a region in a later entry with a new `@!doc` replaces its documentation.

#### Module-level `@!doc`

A module-level `@!doc` in an entry or a `:load`ed file documents nothing (a session is no module)
and draws the `unused-module-doc` warning. A region's `@!doc` is unaffected, and
`@!allow("unused-module-doc")` hides the warning.

#### `:load` and `:save`

`:save FILE` writes a transcript: the entries that succeeded since the last `:reset`, each
framed by a `# agm:entry:` comment line that keeps its boundaries. `:load FILE` replays a
transcript entry by entry, or runs any other AgL source file one top-level item per entry,
whatever its extension.

**Inner attributes and warnings.**

- A loaded file's leading inner attributes head its first entry (which draws the
  `unused-module-doc` warning, once), and its `@!allow` names govern the warnings of every entry
  loaded from it, but not warnings from imported library modules.
- A saved transcript records the `@!allow` names an entry ran under, so replaying it raises the
  same warnings.
- Each entry reports its TAB-indentation advisories, governed in a plain file by the `@allow`
  regions of its inner attributes and items, and in a transcript by the entry's own `allow=`
  marks, inner attributes and items.
- After a failing entry halts the load, the later entries' advisories are still reported,
  governed the same way, unless it failed to resolve.

**Locations.** A loaded file's (or transcript's) diagnostics, runtime errors and trace records
name the file and use file-relative lines and columns (text typed at the prompt is `<repl>`). A
file that is not UTF-8 text reports an error.

**Failures.**

- A plain file that fails to parse runs nothing.
- In a transcript, an entry that fails to parse fails only that entry, after the earlier entries
  ran.
- An error found while converting an item (`use a::{}`, a chained comparison, over-deep nesting,
  a misplaced inner attribute in a scope region) fails only that item's entry, after the earlier
  entries ran, as scope and type errors do and in a transcript.

**Differences from `agm check`.** An entry sees no later declaration in a loaded file, and
`agm check` rejects REPL-only constructs (bare expressions, bare type entries, redefinitions,
imports after declarations) without reporting advisories.

#### Engine settings in a session

Import `std/config` and write a qualified target (`std/config::strict-json := true`), as in a
[program](#source-level-engine-settings-stdconfig).

- The write takes effect positionally, so subsequent entries see it even if a later expression in
  the same entry fails; `trace`/`trace-file` writes reconfigure the trace destination.
- The initial timeout (`--timeout` or `[exec] timeout`) is also the idle timeout for CLI and Pi
  RPC agent sessions; a source `timeout` write changes only `exec` and `shell`.
- `:reset` restores the pre-loop CLI/`[exec]` defaults.

### Exit codes

Per-entry errors are reported inline and never exit; the REPL fails only before the loop starts.
The exception is `std/os::exit(code)`, which ends the REPL with its `0..255` status after
finalizing the entry's trace. SIGTERM and SIGHUP end it with `128+N` after the session's cleanup.

| Code | Meaning |
|------|---------|
| `0` | The session ended normally (`:quit`/`:exit` or Ctrl-D) |
| `1` | Pre-loop setup failure, reported before the prompt appears: an unknown or malformed option; an invalid engine setting from the CLI or `[exec]` (such as a blank or unreadable `agent`/`sandbox`, a negative `parse-error-retries`, or a non-bool `strict-json`, `trace`, or `debug`); another invalid `[exec]` value; an invalid `[agent]` section or `[warnings]`, `[repl]` or `[modules]` table; an unwritable `--trace-file`; or a standard library or package selection that cannot be resolved or loaded |
| `0`–`255` | Requested by `std/os::exit(code)` in an entry |
| `128+N` | Terminated by signal `N` (SIGTERM → `143`, SIGHUP → `129`), after the session's cleanup |

**`agent` and `sandbox`.** `--agent`/`[exec] agent` and `--sandbox`/`[exec] sandbox` are decoded
before the prompt appears: a blank value, or text that fails to read or bind, exits with an error
naming the flag or config key, and so does an agent command that does not shell-split. For
`agent`, other text is custom command text, not an AgL parse error; `sandbox` has no such
fallback.

### Examples

```text
$ agm repl
agl> let greeting = "hello"
greeting : text = "hello"
agl> greeting ++ ", world"
"hello, world"
agl> :type 1 + 2
int
agl> def shout(s: text) -> text = s.upper() ++ "!"
shout declared
agl> shout(greeting)
"HELLO!"
agl> :bindings
greeting : text = "hello"
shout : text -> text = <function: text -> text>
agl> :quit
```

`:type` inspects an expression's type without evaluating it; `:bindings` lists what the session
has accumulated.
