# Shell Execution: `exec`

[← Index](index.md)

`exec` runs a shell command and yields its output. It is a built-in
**function** called with the uniform call syntax; its result depends on the
[target type](#the-three-forms-of-exec):

```agl
record PullRequest
  number: int
  title: text

program def main() -> unit =
  let diff: ExecResult = exec "git diff --quiet"               # ExecResult; nonzero exit is data
  let branch = exec "git branch --show-current"                # stdout; raises on nonzero exit
  let pr: PullRequest = exec "gh pr view --json number,title"  # stdout parsed as JSON
  exec "make build"                                            # unit; raises on nonzero exit
  let state = if diff.exit-code == 0 => "clean" else => "uncommitted changes"
  print "#%{pr.number} %{pr.title} on %{branch}: %{state}"
```

`exec` is a built-in call name ([Keywords](lexical-structure.md#keywords));
it remains legal as a field or method name. Referenced without a call, it is
a `text -> T` function value with default options, `T` defaulting to `text`
([Built-in functions](functions.md#built-in-functions)). A host
may statically disallow shell execution, in which case every `exec` call or
value is a static error.

## Spawn parameters

```text
@arg-named
exec[T]{Decodable[T]}(
  @arg-pos command: text,
  env: Environ = std/env::environ,
  cwd: Option[path] = None,
  timeout: Option[text] = std/config::timeout,
  sandbox: Option[Sandbox] = None,
  format: text = "",
  strict-json: bool = false,
  parse-error-retries: int = 0,
) -> T
```

`command` is positional-only and every option named-only. `T` defaults to
`text`.
See [Named parameters](#named-parameters) for the parsing options.

- **`env`** is the complete environment of the shell; it replaces rather than
  merges with the host process environment. The default is the current
  ambient environment.
- **`cwd`** is the working directory the command runs in; `None` means the
  process working directory.
- **`timeout`** is an idle timeout: the command is terminated once it has
  written no output for that long. The text is a positive number of seconds
  with an optional `s`, `m`, or `h` suffix (`Some("90")`, `Some("10m")`); any
  other text, a duration of zero (`Some("0")`) or one too long for the host to
  wait included, raises `TypeError` at the call, before the command is
  spawned. `None` means no timeout; when omitted, the `std/config::timeout`
  setting applies.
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
    timeout = Some("30m"),
  )
```

## Single-argument sugar and `$` commands

With no named arguments, the command may follow `exec` without parentheses,
as a quoted template or a [`$` literal](strings-and-interpolation.md#the-literal),
whose payload reaches the shell verbatim apart from `%{…}`, `%!{…}`, `%${…}`,
and `%!${…}` holes.

Two expansions meet in such a command, and they read different environments:

- **AgL holes** are rendered before the command is spawned. `%${NAME}` and
  `getenv` read the program's own environment snapshot.
- **Shell dollar forms** (`$HOME`, `${name}`, `$(date)`) are expanded by the
  shell at run time, using `exec`'s `env`.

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
argument of `exec`, or of any parameter marked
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

## The three forms of `exec`

`exec`'s behavior depends on its **target type**, determined from context as
for `ask` ([Target types](agent-calls.md#target-types-types-as-contracts)),
the default being `text`.

| Form | Target | Result | Nonzero exit | [Parsing options](#named-parameters) |
| ---- | ------ | ------ | ------------ | ------------------------------------ |
| [Structured](#structured-form-target-is-execresult) | `ExecResult` | the `ExecResult` record | data: branch on `exit-code` | rejected |
| [Parsed](#parsed-form-any-other-non-unit-target) | any other non-`unit` type; `text` is the default | stdout parsed into the target | raises `ExecError` | apply |
| [Unit](#unit-form-target-is-unit) | `unit` | `()`; stdout is discarded | raises `ExecError` | rejected |

In every form, a spawn failure, a sandbox preparation failure, and a timeout
raise `ExecError` ([Exceptions](#exceptions)).

A target that is a `Decodable`-constrained type parameter
([Decodable agent targets](generics.md#decodable-agent-targets)) takes the form
of its instantiation: a call whose parameter is instantiated at `ExecResult` is
structured, at `unit` it is the unit form, and at any other type it is
parsed. [Parsing options](#named-parameters) are checked against the instantiated
type at runtime.

### Structured form — target is `ExecResult`

Where the target is `ExecResult` (from an annotation, another expected type or
`exec::[ExecResult]`), `exec` returns the
[`ExecResult`](types.md#execresult) record (`stdout`, `exit-code`, `stderr`,
`timed-out`). A **nonzero exit does not raise**; branch on `exit-code`:

```agl
program def main() -> unit =
  let res: ExecResult = exec "ls -la"
  print(res.stdout)
  if res.exit-code != 0 =>
    print("command failed: %{res.stderr}")
```

A spawn failure or timeout raises `ExecError` in this form; a timeout never
produces an `ExecResult`.

The structured form applies when the target is the program's `ExecResult` at the time of
the call (its own `builtin record ExecResult` when it declares one), so in the REPL a
function compiled before such a declaration takes the parsed form afterwards.

### Parsed form — any other non-`unit` target

`exec` parses stdout into the target type (honouring `format`,
`strict-json`, and `parse-error-retries`). A nonzero exit and unparseable
output both raise `ExecError`. Without an expected type (also as in
`print <| exec "…"`; see [Built-in functions](functions.md#built-in-functions))
the target is `text`:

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

### Unit form — target is `unit`

When context requires `unit` — a non-final bare expression in a block, the
result of a `unit` function, or a binding annotated `unit` — a nonzero exit
raises `ExecError`, successful stdout is discarded, and the call returns `()`.
For a concrete `unit` target, the only accepted [parsing
options](#named-parameters) are the literal defaults `format = ""` and
`strict-json = false`.

```agl
program def main() -> unit =
  exec "make build"
  let completed: unit = exec "make lint"
```

## Execution semantics

1. The rendered command runs via the host shell (`sh -c` semantics) with the
   user's privileges, using its `env`, `cwd`, `timeout`, and `sandbox`
   arguments.
2. Standard output and standard error are captured.
3. In the parsed form, on exit status 0, trailing newlines are stripped from
   stdout — as in `$(…)` command substitution — before parsing. The
   structured form returns stdout and stderr as-is.
4. The exit code is the shell's exit status; a command terminated by a signal
   reports the negated signal number (`-9` for `SIGKILL`).
5. While tracing is active, every execution, each retry included, is
   recorded ([Tracing](host-environment.md#tracing)).

## Output decoding

Output is decoded as strict UTF-8, and only the streams a form and outcome
turn into an AgL value are decoded. There is no decoding parameter and no
`bytes` type; convert on the shell side (`cmd | iconv -f latin1 -t utf-8`,
`cmd | base64`).

| Form / outcome | Streams decoded | On undecodable bytes |
|-----------------|------------------|-----------------------|
| Structured, any exit | stdout and stderr | raises `ExecError` |
| Parsed, exit 0 | stdout | raises `ExecError` immediately, never a parse retry |
| Parsed or unit, nonzero exit | stdout and stderr | the nonzero-exit `ExecError` is raised as usual |
| Unit, exit 0 | none — stdout is discarded | no error |
| Timeout (any form) | stdout and stderr, truncated | the timeout `ExecError` is raised; an incomplete **trailing** UTF-8 sequence is dropped, an invalid byte elsewhere still fails |
| Spawn failure | none | unchanged |

In every case an undecodable stream's `ExecError` field is `""`, and the
message names the stream and the byte offset of the first invalid byte
([`ExecError`](exceptions.md#execerror)).

## Named parameters

`exec` accepts the same parsing options as `ask`
([Named parameters](agent-calls.md#named-parameters)). They act only in the
parsed form:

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

The structured and unit forms have nothing to parse, so there the options are
rejected:

- **Concrete `ExecResult` or `unit` target.** Specifying any parsing option is
  a static error except for the literal defaults `format = ""` and
  `strict-json = false`, which are equivalent to omitting them.
- **`Decodable`-constrained type parameter.** Compatibility with the
  instantiated target is checked at runtime after the arguments are
  evaluated. At `ExecResult` or `unit`, a non-empty `format` or a true
  `strict-json` raises `RangeError`. Nonnegative retry counts are ignored;
  negative counts still raise `RangeError`.

## Retries

**Retries rerun the command.** Unlike an `ask` retry, which sends corrective
feedback ([Parse retries](agent-calls.md#parse-retries)), an `exec` retry
executes the command again with the same evaluated spawn parameters. If every
attempt fails to parse, `ExecError` is raised.

## Exceptions

| Failure | Forms | Raised |
| ------- | ----- | ------ |
| Spawn failure, sandbox preparation failure, timeout | every form | `ExecError` |
| Nonzero exit | parsed, unit | `ExecError` |
| Output that is not valid UTF-8 | per [Output decoding](#output-decoding) | `ExecError` |
| Output that fails to parse on every attempt | parsed | `ExecError`, with `exit-code` `0`, the last output in `stdout`, and the parse errors in `stderr` |
| `timeout` text that is not a positive duration | every form | `TypeError`, before the command is spawned |
| Negative `parse-error-retries`; computed `format` or `strict-json` conflicting with the target | every form | `RangeError`, before the command is spawned |

Catch `ExecError` like any exception ([`ExecError`](exceptions.md#execerror)):

```agl
program def main() -> unit =
  try
    let counts: dict[text, int] = exec "compute-stats --json"
    print(counts)
  catch ExecError as e =>
    print "command failed (%{e.exit-code}): %{e.stderr}"
```
