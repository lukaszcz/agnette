# Shell commands and agents

AgL is a small statically typed language built around two operations: `exec` runs a shell
command, and `ask` calls an agent. Both are ordinary expressions, and the type you expect from
them decides how their output is read. This chapter writes a few programs for `linkcheck`;
save them in `repo/` as scratch files, and the [next chapter](commands.md) gives them a proper
home.

## A first program

Save this as `check.agl`:

```agl
program def main() -> unit =
  let branch: text = exec "git branch --show-current"
  let tests = exec "uv run pytest -q"
  if tests.exit-code == 0 =>
    print "%{branch}: tests pass"
  else =>
    print "%{branch}: tests fail\n%{tests.stdout}"
```

```bash
agm exec check.agl
```

```text
main: tests pass
```

What is in it:

- `program def` declares an entry point, which `agm exec` runs.
- Blocks are indented, as in Python. `let` binds a name once; names use `kebab-case`.
- Every string is a template: `%{expr}` inserts the value of an expression.
- `exec` runs its command through the shell, in the current directory.

One-liners need no file, and `agm repl` evaluates entries interactively:

```bash
agm exec -c 'print "hello"'
```

```text
$ agm repl
agl> let branch: text = exec "git branch --show-current"
branch : text = "main"
agl> :quit
```

## Run shell commands

The two `exec` calls above behave differently because their results have different types:

| Expected type | `exec` returns | A nonzero exit |
|---|---|---|
| none, or `ExecResult` | a record with `stdout`, `stderr`, and `exit-code` | is data: check `exit-code` |
| `text` | stdout, without its trailing newline | raises `ExecError` |
| any other type | stdout parsed as JSON and validated against the type | raises `ExecError` |
| `unit`: the result is not used | nothing | raises `ExecError` |

So `exec "make build"` on a line of its own stops the program when the build fails, and a
typed binding parses what a command prints:

```agl
program def main() -> unit =
  let todos: int = exec $ grep -rn "TODO" src | wc -l
  print "%{todos} TODOs"
```

`$` starts a verbatim literal: the rest of the line goes to the shell as written, so quotes
and pipes need no escaping.

A value interpolated into a command needs quoting. `%!{expr}` inserts it as one quoted shell
word, whatever it contains:

```agl
program def main(file: path) -> unit =
  let report = exec "uv run linkcheck %!{file}"
  print report.stdout
```

```bash
agm exec report.agl "release notes.md"
```

A parameter of the program is an argument on its command line. With a plain `%{file}` the
command would break on the space in this file name, and `agm exec` would warn before running
it:

```text
report.agl:2:39-45: warning: This hole inserts its value into the shell command verbatim.
Quote it with '%!{…}' ('%!${NAME}' for an environment variable), or mark a deliberate splice
with 'shell-raw'. [unquoted-exec-hole]
```

## Ask an agent

```agl
program def main() -> unit =
  let summary = ask "Read this repository and say in one sentence what it does."
  print summary
```

```bash
agm exec summarize.agl --agent claude/sonnet
```

```text
linkcheck is a command-line tool that reports broken relative links in Markdown files.
```

`ask` starts the agent CLI in the current directory, inside the sandbox, sends the prompt, and
returns the reply. The agent is a full coding agent: it reads and edits the workspace as it
would in an interactive session.

A few options of `agm exec` apply to every program:

| Option | Effect |
|---|---|
| `--agent AGENT` | The agent for this run; the default is `[exec] agent` from the [configuration](configuration.md#choose-the-agents) |
| `--echo` | Show the agent's progress on stderr while it works |
| `--trace` | Record every agent call and shell command in a JSONL file under `.agent-files/logs/` |
| `--timeout 10m` | Stop a command or an agent that has been silent for that long |

## Types are output contracts

An agent's reply is useful to a program only when it has a known shape. In AgL you state the
shape as a type. Save this as `commit.agl`:

```agl
record Message
  subject: text
  body: text

program def main() -> unit =
  let diff: text = exec "git diff --cached"
  let message: Message = ask """
    Write a commit message for this diff.
    The subject is `type: summary`, imperative, at most 72 characters.

    %{diff}
  """
  exec "git commit -m %!{message.subject} -m %!{message.body}"
```

Stage a change and let the agent describe it:

```bash
echo "Report broken relative links in Markdown files." > README.md
git add README.md
agm exec commit.agl
git log -1 --format=%B
```

```text
docs: describe linkcheck in the README

Add a one-line description of what the tool reports.
```

Because `message` is declared as a `Message`, AgL

1. derives a JSON Schema from the record and sends it along with the prompt;
2. parses the reply, tolerating code fences and surrounding prose, and validates it;
3. on invalid output, tells the agent what was wrong and asks again, four times by default,
   before it raises `AgentParseError`.

You never write "answer in JSON" yourself, and the rest of the program works with a typed
value. Here that value is model-written text entering a shell command, which is exactly what
the `%!{…}` holes are for.

## Agents, sessions, and chat

Which agent answers, and what it remembers, depends on how you call it:

| Call | Agent and conversation |
|---|---|
| `ask "…"` | The default agent, in one conversation shared by all such calls of the run |
| `agent.ask "…"` | The agent value `agent`, in a fresh conversation |
| `session.ask "…"` | The conversation of a session opened with `Session::open(agent)` |
| `agent.chat "…"`, `session.chat "…"` | The agent's interactive terminal UI; the program continues when you leave it |

Agents are values, built with `AgentClaude(model, thinking)`, `AgentCodex(model, thinking)`,
or `AgentPi(provider, model, thinking)`, where `thinking` is the effort level and every
argument is optional. A program can combine them:

```agl
program def main() -> unit =
  let reviewer = AgentClaude("opus", "high")
  let gaps: array[text] = reviewer.ask "List the edge cases that tests/ does not cover."
  if not gaps.is-empty() =>
    let session = Session::open(AgentCodex())
    session.ask "Add a test for each of these cases:\n%{gaps}"
    session.chat "Walk me through the new tests."
    session.close()
```

One agent finds the gaps as a typed list; another writes the tests, then explains them to you
interactively in the same conversation.

## A workflow: fix the tests

Shell commands and agents combine into loops that would otherwise be you, pasting test output
into a chat. Save this as `fix-tests.agl`:

```agl
enum Outcome
  | Fixed(summary: text)
  | Stuck(reason: text)

@doc("Run the tests and have an agent fix the code until they pass.")
program def main(
  @doc("Command that runs the tests.")
  test-command: text = "uv run pytest -q",
  @doc("Fix attempts before giving up.")
  max-rounds: int = 3
) -> unit =
  var tests = exec test-command
  for round in 1 to max-rounds while tests.exit-code != 0 do
    let outcome: Outcome = ask """
      `%{test-command}` fails. Fix the code, not the tests.
      Answer `Stuck` if the tests themselves are wrong.

      %{tests.stdout}
    """
    case outcome of
      | Fixed(summary) => print "Round %{round}: %{summary}"
      | Stuck(reason) => raise Abort(message = reason)
    tests := exec test-command
  done
  if tests.exit-code != 0 =>
    raise Abort(message = "Tests still fail after round %{max-rounds}.")
  print "Tests pass."
```

Break `broken_links`, for example by deleting the `not` in its last line, and run:

```bash
agm exec fix-tests.agl --echo
```

```text
Round 1: Restored the negation in the existence check of broken_links.
Tests pass.
```

The new constructs:

- **`enum`** declares alternatives, each with its own fields. As an output contract it lets
  the agent choose: it reports a fix, or says why it cannot make one.
- **`case … of`** branches on the alternative. A pattern names the fields it binds:
  `Fixed(summary)` binds the field `summary`.
- **`var`** declares a mutable binding, and `:=` assigns to it.
- **The loop** runs `round` from 1 to `max-rounds` while the tests fail. Each `ask` continues
  the same conversation, so the agent knows what it has already tried.
- **`raise`** ends the program with an error, and `agm exec` exits with status 2.
- **`@doc`** documents the program and its parameters for `--help`.

## Check before you run

Agent calls cost time and tokens, so AgL finds mistakes before making any. Remove the `Stuck`
branch from `fix-tests.agl`, and:

```bash
agm check fix-tests.agl
```

```text
fix-tests.agl:20:5-21:61: error: Non-exhaustive case; missing pattern: Stuck(reason = _).
```

`agm check` type-checks a file without running it. `agm exec` performs the same checks first:
a program with a static error never runs a command and never calls an agent.

## AgL for Python programmers

| Python | AgL |
|---|---|
| `x = 1` | `let x = 1`, immutable; `var x = 1` and `x := 2`, mutable |
| `max_rounds` | `max-rounds` |
| `f"{name}: {count}"` | `"%{name}: %{count}"` |
| `def f(x: int) -> int:` | `def f(x: int) -> int =` |
| `lambda x: x + 1` | `fn(x) => x + 1` |
| `list[str]`, `dict[str, int]` | `array[text]`, `dict[text, int]` |
| `@dataclass class Point` | `record Point` |
| a tagged union with `match` | `enum` with `case … of`, checked for missing cases |
| `Optional[T]` | `Option[T]`, with values `Some(x)` and `None` |
| `try` / `except E as e` / `raise` | `try` / `catch E as e =>` / `raise` |
| `import os`, `os.getcwd()` | `import std/os`, `os::cwd()` |
| `subprocess.run(...)`, an agent SDK | `exec`, `ask` |

The [language reference](../agl/reference/index.md) covers the whole language; the chapters
most relevant here are [Shell execution](../agl/reference/shell-execution.md) and
[Agent calls](../agl/reference/agent-calls.md).

Next: [Custom commands](commands.md).
