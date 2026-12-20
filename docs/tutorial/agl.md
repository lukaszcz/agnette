# Shell commands and agents

AgL is a small statically typed language built around two operations: `exec` runs a shell
command, and `ask` calls an agent. Both are ordinary expressions, and the type you expect from
them decides how their output is read. This chapter writes a few programs for `linkcheck`;
save them in `repo/` as scratch files, and [Custom commands](commands.md) gives the ones
worth keeping a proper home.

## A first program

Save this as `check.agl`:

```agl
program def main() -> unit =
  let project: text = exec $ uv version
  let tests = exec $ uv run pytest -q
  if tests.exit-code == 0 =>
    print "%{project}: tests pass"
  else =>
    print "%{project}: tests fail\n%{tests.stdout}"
```

```bash
agm exec check.agl
```

```text
linkcheck 0.1.0: tests pass
```

What is in it:

- `program def` declares an entry point, which `agm exec` runs.
- Blocks are indented, as in Python. `let` binds a name once; names use `kebab-case`.
- `exec` runs a command through the shell, in the current directory. The command starts after
  `$` and runs to the end of the line, exactly as you would type it.
- Every string is a template: `%{expr}` inserts the value of an expression.

One-liners need no file, and `agm repl` evaluates entries interactively:

```bash
agm exec -c 'print "hello"'
```

```text
$ agm repl
agl> let project: text = exec $ uv version
project : text = "linkcheck 0.1.0"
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

So `exec $ make build` on a line of its own stops the program when the build fails, and a
typed binding parses what a command prints:

```agl
program def main() -> unit =
  let todos: int = exec $ grep -rn "TODO" src | wc -l
  print "%{todos} TODOs"
```

Everything after `$` belongs to the shell: quotes, pipes, redirections, and the shell's own
`$VAR` need no escaping. A `$` that ends its line takes the indented block below it as the
command, for a script of several lines.

The one thing AgL reads in a command is a `%{…}` hole, and a value inserted into a command
needs quoting. `%!{expr}` inserts it as one quoted shell word, whatever it contains:

```agl
program def main(file: path) -> unit =
  let report = exec $ uv run linkcheck %!{file}
  print report.stdout
```

```bash
agm exec report.agl "release notes.md"
```

A parameter of the program is an argument on its command line. With a plain `%{file}` the
command would break on the space in this file name, and `agm exec` would warn before running
it:

```text
report.agl:2:40-46: warning: This hole inserts its value into the shell command verbatim.
Quote it with '%!{…}' ('%!${NAME}' for an environment variable), or mark a deliberate splice
with 'shell-raw'. [unquoted-exec-hole]
```

`exec` is an ordinary function, and the command is its `text` argument. A quoted string or a
variable can take the place of the `$` literal (`exec "make build"`, `exec command`), and
options are named arguments in parentheses:
`exec("make build", cwd = Some("docs"), timeout = Some("10m"))`.

## Use the standard library

`exec` reaches every tool on the machine, but much of what a program needs is a function call
away. The standard library has modules for git, files, paths, text, JSON, HTTP, and more.
This program checks every Markdown file that git tracks:

```agl
import std/git

program def main() -> unit =
  let pages = git::files().select(.ends-with(".md"))
  let report = exec $ uv run linkcheck %{shell-join(pages)}
  if report.exit-code == 0 =>
    print "No broken links in %{pages.size()} files."
  else =>
    print report.stdout
```

- `import std/git` makes the module available as `git`, and `git::files()` calls its function
  `files`.
- The result is an `array[path]`: there is no output to split into lines, and a failure raises
  `GitError`.
- `.ends-with(".md")` is a function that calls the method on its argument, short for
  `fn(file) => file.ends-with(".md")`.
- `shell-join` quotes each element of an array, so every file name is one shell word.

Where the library has a function, prefer it to a command: its arguments and its result are
typed, and nothing needs quoting or parsing. `exec` remains the way to run everything else:
build tools, test runners, and programs such as `linkcheck`. The modules are documented in
their [sources](https://github.com/lukaszcz/agm/tree/main/packages/stdlib/src).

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
import std/git

record Message
  subject: text
  body: text

program def main() -> unit =
  let diff = git::patch(git::CommitToIndex())
  let message: Message = ask """
    Write a commit message for this diff.
    The subject is `type: summary`, imperative, at most 72 characters.

    %{diff}
  """
  let hash = git::commit("%{message.subject}\n\n%{message.body}")
  print "Committed %{hash.slice(0, 7)}"
```

`git::patch` returns a diff as text, here the one between the last commit and the index: the
staged changes. `git::commit` commits them and returns the hash of the new commit.

Stage a change and let the agent describe it:

```bash
echo "Report broken relative links in Markdown files." > README.md
git add README.md
agm exec commit.agl
git log -1 --format=%B
```

```text
Committed 67e199c
docs: describe linkcheck in the README

Add a one-line description of what the tool reports.
```

Because `message` is declared as a `Message`, AgL

1. derives a JSON Schema from the record and sends it along with the prompt;
2. parses the reply, tolerating code fences and surrounding prose, and validates it;
3. on invalid output, tells the agent what was wrong and asks again, four times by default,
   before it raises `AgentParseError`.

You never write "answer in JSON" yourself, and the rest of the program works with a typed
value. Here the value goes to `git::commit` as an argument, so the model's text never passes
through a shell. Where it does enter a command, insert it with `%!{…}`.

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

Next: [Workflows](workflows.md).
