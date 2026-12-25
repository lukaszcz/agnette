# Shell Execution: `exec` and `shell`

[← Index](index.md)

Two built-in **functions** run a shell command, called with the uniform call
syntax:

| Function | Result | Nonzero exit |
| -------- | ------ | ------------ |
| [`exec`](#exec-the-commands-output) | stdout, decoded into the [target type](agent-calls.md#target-types-types-as-contracts); `text` by default | raises `ExecError` |
| [`shell`](#shell-the-whole-outcome) | a [`ShellResult`](types.md#shellresult) | data: branch on `exit-code` |

```agl
record PullRequest
  number: int
  title: text

program def main() -> unit =
  let diff = shell "git diff --quiet"                          # ShellResult; nonzero exit is data
  let branch = exec "git branch --show-current"                # stdout; raises on nonzero exit
  let pr: PullRequest = exec "gh pr view --json number,title"  # stdout parsed as JSON
  exec "make build"                                            # unit; raises on nonzero exit
  let state = if diff.exit-code == 0 => "clean" else => "uncommitted changes"
  print "#%{pr.number} %{pr.title} on %{branch}: %{state}"
```

`exec` is a built-in call name ([Keywords](lexical-structure.md#keywords));
it remains legal as a field or method name. `shell` is an ordinary standard
library function: a program may declare that name for itself. Referenced
without a call, `exec` is a `text -> T` function value and `shell` a
`text -> ShellResult` one, both with default options
([Built-in functions](functions.md#built-in-functions)); a [partial
application](functions.md#partial-application) sets others, as in
`shell(?, cwd = Some("docs"))`.

## Spawn parameters

```text
@arg-named
exec[T]{Decodable[T]}(
  @arg-pos command: text,
  env: Environ = std/env::environ,
  cwd: Option[path] = None,
  timeout: Option[duration] = std/config::timeout,
  sandbox: Option[Sandbox] = None,
  format: text = "",
  strict-json: bool = false,
  parse-error-retries: int = 0,
) -> T

@arg-named
shell(
  @arg-pos command: text,
  env: Environ = std/env::environ,
  cwd: Option[path] = None,
  timeout: Option[duration] = std/config::timeout,
  sandbox: Option[Sandbox] = None,
) -> ShellResult
```

`command` is positional-only and every option named-only. Both functions run
the command the same way; `exec` also takes [parsing
options](#named-parameters). `T` defaults to `text`.

- **`env`** is the complete environment of the shell; it replaces rather than
  merges with the host process environment. The default is the current
  ambient environment.
- **`cwd`** is the working directory the command runs in; `None` means the
  process working directory.
- **`timeout`** is an idle timeout: the command is terminated once it has
  written no output for that long. It is a [`duration`](types.md#builtin-aliases), a number of
  seconds (`Some(90)`, or `Some(10 * minute)` with `std/time::minute`
  imported). A duration of zero or less, or one too long for the host to wait,
  raises `TypeError` at the call, before the command is spawned. `None` means
  no timeout; when omitted, the `std/config::timeout` setting applies.
- **`sandbox`** is a `Sandbox` record ([Types](types.md#sandbox)) naming
  resource limits, or `None` for an unsandboxed run.

### Sandboxed commands

With a `Sandbox`, the command runs wrapped by the sandbox runtime, which
applies the record's limits:

- **Limits.** `memory` and `swap` are `Optional[text]`: `Some("8G")` applies
  that limit, `None` means no limit, and `Default` takes the host's configured
  limit ([`agm run`](../../commands/run.md)).
- **Configuration is selected by the first shell word.** The host selects its
  configuration by the command's first shell word — `make` for `"make test"`,
  never the `sh` that runs it. A command whose first word cannot be determined
  selects the general settings.
- **Configuration resolves from the host's location.** The configuration,
  including a relative `settings` path, always resolves from the host's own
  location, never from `cwd`, so a call site cannot supply the settings that
  confine it.
- **Preparation failure.** A sandbox preparation failure raises `ExecError`
  exactly like a spawn failure.

```agl
program def main() -> unit =
  let tests: text = exec("make test", sandbox = Some(Sandbox()))
  let suite: text = exec(
    "make integration-test",
    sandbox = Some(Sandbox(memory = Some("8G"))),
    timeout = Some(1800),
  )
```

## Single-argument sugar and `$` commands

With no named arguments, the command may follow `exec` or `shell` without
parentheses, as a quoted template or a [`$`
literal](strings-and-interpolation.md#the-literal), whose payload reaches the
shell verbatim apart from `%{…}`, `%!{…}`, `%${…}`, and `%!${…}` holes.

Two expansions meet in such a command, and they read different environments:

- **AgL holes** are rendered before the command is spawned. `%${NAME}` and
  `getenv` read the program's own environment snapshot.
- **Shell dollar forms** (`$HOME`, `${name}`, `$(date)`) are expanded by the
  shell at run time, using the call's `env`.

So `%!${HOME}` and the shell's `"${HOME}"` agree only while `env` leaves `HOME`
as the program sees it:

```agl
program def main(directory: text) -> unit =
  let sources: text = exec $ find %!{directory} -name '*.agl'
  let scripts: text = exec $
    for file in "$HOME"/bin/*; do
      printf '%s\n' "$file"
    done
  print "Sources:\n%{sources}\nScripts:\n%{scripts}"
  print <| exec $ date
```

## Interpolation in shell templates

The command template renders interpolations like every other template
([Uniform rendering rules](strings-and-interpolation.md#uniform-rendering-rules));
use `%{value as json}` to pass a structured value as JSON. Interpolated values
are inserted **verbatim** by a plain hole; a [shell-quoted
hole](strings-and-interpolation.md#shell-quoted-holes) (`%!{value}`,
`%!${NAME}`) inserts the value as one quoted shell word. Text from models or
users inside a shell command is an injection hazard unless it is quoted.

### Quoting functions

| Function | Returns |
| -------- | ------- |
| `shell-quote(value)` | `value` as one literal POSIX shell word: always single-quoted, each `'` written as `'\''`, empty text as `''` |
| `shell-join(values)` | each text of an array quoted, the words joined with spaces, so one array hole yields one word per element |
| `shell-raw(value)` | `value` unchanged: it marks a deliberate unquoted splice |

`%!{value}` is shorthand for `%{shell-quote("%{value}")}`. All three functions
come from `std/exec` through the prelude. `shell-quote` and `shell-join` are
declared [`@shell-quoted`](attributes.md#shell-quoted), as may be any function
that returns complete, quoted shell words.

```agl
program def main() -> unit =
  let name = "it's here"
  let files = ["a b.txt", "c.txt"]
  let found: text = exec "grep -l %{shell-quote(name)} %{shell-join(files)}"
  print(found)
```

### Hole warnings

Two [static warnings](warnings.md) check the holes of a shell command: the
argument of `exec` or `shell`, or of any parameter marked
[`@shell-command`](attributes.md#shell-command);
[`@allow`](attributes.md#allow-and-exempts) hides either within a declaration.

**`unquoted-exec-hole`** reports a hole that inserts runtime text verbatim,
anchored at the hole. An environment hole `%${NAME}` is reported. Exempt are:

- holes of type `int`, `decimal` or `bool`;
- [constant expressions](bindings-and-scope.md#constant-expressions), such as
  literals, constructors, templates of those, and references to root or
  scope-region `let` constants of the same module. A `var`, an `@param let`
  ([static comparison](bindings-and-scope.md#static-comparison)), and a
  function-local binding are never constant here, so a hole that refers to
  one is reported, directly or through other bindings;
- direct calls of a function or method declared
  [`@shell-quoted`](attributes.md#shell-quoted), which includes every `%!{…}`
  and `%!${NAME}` hole and `shell-quote` and `shell-join`;
- direct calls of one declared
  [`@exempts("unquoted-exec-hole")`](attributes.md#allow-and-exempts), such as
  `shell-raw` (which marks a deliberate raw splice).

The first two exemptions cover only holes shown by no [custom `Show`
instance](strings-and-interpolation.md#custom-show-instances), at any depth.

**`shell-quoted-hole`** reports a direct call of a `@shell-quoted` function or
method (so every `%!{…}` and `%!${NAME}` hole) placed inside quotes the command
text itself opens, anchored at the hole: in `'%!{value}'` or `"%!{value}"` the
hole's own quotes cancel or join the surrounding ones and the value is not
protected. `shell-raw` and other `@exempts` functions never warn here, since a
raw splice inside quotes can be deliberate. A plain hole inside quotes keeps
the `unquoted-exec-hole` warning, noting that the surrounding quotes do not
protect its value.

**Quote state** is judged conservatively from the literal text: `'…'`, `"…"`
and backslash escapes, with each constant hole counted as its text and each
`int`, `decimal`, `bool` or `@shell-quoted` call hole as words. Judging stops
for the rest of the command at:

- a hole of unknown text;
- a command or parameter expansion (`$(`, a backtick, `${`), or `$'`;
- a heredoc (`<<`), or a comment (`#` at the start of a word);
- a backslash-newline outside `'…'`;
- a `\`, `$` or `<` directly before a hole (which, if empty, could join the
  next text).

**Checked commands.** A direct call is checked, not one through a function
value. Only the template literal given as the command is checked: directly, through parentheses, as the result of an `if` or `case`
arm, of a block's final item, or of a `try` body or `catch` arm. A command
reached through a binding, a pipe, or an operator is not checked.

## `exec`: the command's output

`exec` decodes stdout into its **target type**, determined from context as for
`ask` ([Target types](agent-calls.md#target-types-types-as-contracts)). A
nonzero exit always raises `ExecError`, whatever the target; so do a spawn
failure, a sandbox preparation failure, a timeout, and unparseable output
([Exceptions](#exceptions)).

Without an expected type (also as in `print <| exec "…"`; see [Built-in
functions](functions.md#built-in-functions)) the target is `text`. Any other
type parses stdout, honouring the [parsing options](#named-parameters):

```agl
program def main() -> unit =
  let file = "README.md"
  let out = exec "cat %!{file}"               # text: stdout verbatim
  let counts: dict[text, int] = exec(         # JSON parsed
    "compute-stats --json",
    parse-error-retries = 1,
  )
  print(counts)
```

Where context requires `unit` — a non-final bare expression in a block, the
result of a `unit` function, or a binding annotated `unit` — successful stdout
is discarded and the call returns `()`. For a concrete `unit` target, the only
accepted parsing options are the literal defaults `format = ""` and
`strict-json = false`.

```agl
program def main() -> unit =
  exec "make build"
  let completed: unit = exec "make lint"
```

A target that is a `Decodable`-constrained type parameter
([Decodable agent targets](generics.md#decodable-agent-targets)) behaves as its
instantiation does, with [parsing options](#named-parameters) checked against
the instantiated type at runtime.

## `shell`: the whole outcome

`shell` returns a [`ShellResult`](types.md#shellresult) (`stdout`,
`exit-code`, `stderr`). A **nonzero exit does not raise**; branch on
`exit-code`. Both streams are returned as the command wrote them.

```agl
program def main() -> unit =
  let res = shell "ls -la"
  print(res.stdout)
  if res.exit-code != 0 =>
    print("command failed: %{res.stderr}")
```

A spawn failure, a sandbox preparation failure, a timeout, and undecodable
output raise `ExecError`; a timeout never produces a `ShellResult`.

## Execution semantics

1. The rendered command runs via the host shell (`sh -c` semantics) with the
   user's privileges, using its `env`, `cwd`, `timeout`, and `sandbox`
   arguments.
2. Standard output and standard error are captured.
3. On exit status 0, `exec` strips trailing newlines from stdout — as in
   `$(…)` command substitution — before parsing. `shell` returns stdout and
   stderr as-is.
4. The exit code is the shell's exit status; a command terminated by a signal
   reports the negated signal number (`-9` for `SIGKILL`).
5. While tracing is active, every execution, each retry included, is
   recorded ([Tracing](host-environment.md#tracing)).

## Output decoding

Output is decoded as strict UTF-8, and only the streams a call and outcome
turn into an AgL value are decoded. There is no decoding parameter and no
`bytes` type; convert on the shell side (`cmd | iconv -f latin1 -t utf-8`,
`cmd | base64`).

| Call / outcome | Streams decoded | On undecodable bytes |
|----------------|-----------------|----------------------|
| `shell`, any exit | stdout and stderr | raises `ExecError` |
| `exec`, exit 0 | stdout; none for a `unit` target | raises `ExecError` immediately, never a parse retry |
| `exec`, nonzero exit | stdout and stderr | the nonzero-exit `ExecError` is raised as usual |
| Timeout | stdout and stderr, truncated | the timeout `ExecError` is raised; an incomplete **trailing** UTF-8 sequence is dropped, an invalid byte elsewhere still fails |
| Spawn failure | none | unchanged |

In every case an undecodable stream's `ExecError` field is `""`, and the
message names the stream and the byte offset of the first invalid byte
([`ExecError`](exceptions.md#execerror)).

## Named parameters

`exec` accepts the same parsing options as `ask`
([Named parameters](agent-calls.md#named-parameters)):

- **`format`** — `text` codec name, `"text"` or `"json"`, matching the target.
  An unknown literal codec name is a static error; a mismatching computed
  value raises `RangeError` before the command is spawned.
- **`strict-json`** — `bool`; opts the JSON codec into strict parsing. A
  computed `true` on a non-`json` codec raises `RangeError` before the command
  is spawned. When omitted, the `std/config::strict-json` setting applies, as
  for `ask`.
- **`parse-error-retries`** — `int`; the number of retries after a parse
  failure. It defaults to `0` and, unlike `ask`'s, never reads
  `std/config::parse-error-retries`. A negative count raises `RangeError`
  before the command is spawned.

A `unit` target has nothing to parse, so there the options are rejected:

- **Concrete `unit` target.** Specifying any parsing option is a static error
  except for the literal defaults `format = ""` and `strict-json = false`,
  which are equivalent to omitting them.
- **`Decodable`-constrained type parameter.** Compatibility with the
  instantiated target is checked at runtime after the arguments are
  evaluated. At `unit`, a non-empty `format` or a true `strict-json` raises
  `RangeError`. Nonnegative retry counts are ignored; negative counts still
  raise `RangeError`.

## Retries

**Retries rerun the command.** Unlike an `ask` retry, which sends corrective
feedback ([Parse retries](agent-calls.md#parse-retries)), an `exec` retry
executes the command again with the same evaluated spawn parameters. If every
attempt fails to parse, `ExecError` is raised.

## Exceptions

| Failure | Calls | Raised |
| ------- | ----- | ------ |
| Spawn failure, sandbox preparation failure, timeout | `exec`, `shell` | `ExecError` |
| Nonzero exit | `exec` | `ExecError` |
| Output that is not valid UTF-8 | per [Output decoding](#output-decoding) | `ExecError` |
| Output that fails to parse on every attempt | `exec` | `ExecError`, with `exit-code` `0`, the last output in `stdout`, and the parse errors in `stderr` |
| `timeout` of zero or less, or too long for the host to wait | `exec`, `shell` | `TypeError`, before the command is spawned |
| Negative `parse-error-retries`; computed `format` or `strict-json` conflicting with the target | `exec` | `RangeError`, before the command is spawned |

Catch `ExecError` like any exception ([`ExecError`](exceptions.md#execerror)):

```agl
program def main() -> unit =
  try
    let counts: dict[text, int] = exec "compute-stats --json"
    print(counts)
  catch ExecError as e =>
    print "command failed (%{e.exit-code}): %{e.stderr}"
```
