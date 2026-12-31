# Workflows

This chapter writes two workflows for `linkcheck`: one has an agent fix the code until the
tests pass, the other reviews the source from several angles in parallel. They introduce
enums, loops, functions, parallel processes, exceptions, and tests.

## Loop until the tests pass

Save this as `fix-tests.agl`:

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
  var tests = shell test-command
  for round in 1 to max-rounds while tests.exit-code != 0 do
    let outcome: Outcome = ask """
      `%{test-command}` fails. Fix the code, not the tests.
      Answer `Stuck` if the tests themselves are wrong.

      %{tests.stdout}
    """
    case outcome of
      | Fixed(summary) => print "Round %{round}: %{summary}"
      | Stuck(reason) => raise Abort(message = reason)
    tests := shell test-command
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
- **`shell test-command`** runs a command that is a value, here a parameter of the program,
  where the earlier programs wrote theirs after `$`.
- **The loop** runs `round` from 1 to `max-rounds` while the tests fail. Each `ask` continues
  the same conversation, so the agent knows what it has already tried.
- **`raise`** ends the program with an error, and `agm exec` exits with status 2.
- **`@doc`** documents the program and its parameters for `--help`.

## Check before you run

Remove the `Stuck` branch from `fix-tests.agl` and check the file:

```bash
agm check fix-tests.agl
```

```text
fix-tests.agl:20:5-21:61: error: Non-exhaustive case; missing pattern: Stuck(reason = _). Add a branch for it, or a final '| _ => ...'.
```

`agm check` type-checks a file without running it. `agm exec` performs the same checks before
it runs anything.

## Wrap a prompt in a function

Save this as `review.agl`:

```agl
record Finding
  file: path
  line: int
  problem: text

def Finding::show(self) -> text = "%{self.file}:%{self.line}: %{self.problem}"

def review(aspect: text) -> array[Finding] =
  ask """
    Review src/ for %{aspect}.
    Report only problems you have verified, each with its file and line.
  """

program def main(aspect: text) -> unit =
  for finding in review(aspect) do
    print finding.show()
  done
```

```bash
agm exec review.agl "error handling"
```

```text
src/linkcheck/__init__.py:12: A file that does not exist ends the run with a traceback.
```

- **`def`** declares a function. Its body is an expression, and the value of the body is the
  result; `return` is only for leaving early.
- **The return type is the contract.** The `ask` in `review` has to produce the function's
  result, so the agent replies with an `array[Finding]`, validated as in the previous chapter.
- **A method** is a function declared under a type, with `self` as its first parameter:
  `Finding::show` is called as `finding.show()`.
- **`for … in`** runs its body once for each element of an array.

Larger workflows have the same structure: a function for each prompt, typed data between
them, and a program that sequences the calls.

## Work in parallel

Reviews of different aspects are independent, so they can run in parallel. Add
`import std/ps` at the top of `review.agl` and replace `main`:

<!-- agl-context: import std/ps -->
<!-- agl-context: record Finding -->
<!-- agl-context:   file: path -->
<!-- agl-context:   line: int -->
<!-- agl-context:   problem: text -->
<!-- agl-context: def Finding::show(self) -> text = "%{self.file}:%{self.line}: %{self.problem}" -->
<!-- agl-context: def review(aspect: text) -> array[Finding] = ask "Review src/ for %{aspect}." -->
```agl
@doc("Review the source from several angles at once.")
program def main() -> unit =
  let aspects = ["correctness", "error handling", "test coverage"]
  let reviews = aspects.map(fn(aspect) => ps::fork(fn() => review(aspect)))
  for findings in ps::wait-all(reviews) do
    for finding in findings do
      print finding.show()
    done
  done
```

```bash
agm exec review.agl
```

```text
src/linkcheck/__init__.py:13: A `mailto:` link is reported as a broken file link.
src/linkcheck/__init__.py:12: A file that does not exist ends the run with a traceback.
tests/test_linkcheck.py:6: No test runs `main` or checks its exit status.
```

- **`fn(aspect) => …`** is an anonymous function, here the one that `map` applies to each
  aspect.
- **`ps::fork`** takes a function without parameters, starts it in a child process, a copy of
  the running program, and returns a handle at once.
- **`ps::wait-all`** waits for the children and returns their results in the order of the
  handles: an array of three `array[Finding]`.
- **Each child has a conversation of its own.** The three reviews run as three agents at the
  same time; in a loop over `review`, they would have followed each other in one conversation.

The children share the working directory, which suits agents that only read. Agents that edit
need a checkout each: `agm devel deliver -j` in the [last chapter](devel.md) gives every
parallel task a worktree of its own.

## Handle failures

Every failure is an exception with a type and fields. One that nothing catches ends the
program: `agm exec` reports it with its source location and exits with status 2.

| Failure | Exception |
|---|---|
| A command cannot start or times out, or exits nonzero in an `exec` | `ExecError`, with `exit-code`, `stdout`, and `stderr` |
| A library function fails | A type of its module, such as `GitError` or `FsError` |
| The agent cannot run, or exits with an error | `AgentCallError` |
| A reply still breaks its contract after the retries | `AgentParseError`, with the `raw` reply |
| The program gives up | `Abort`, or an exception type you declare |

A function that may have nothing to return does not raise: it has an `Option` result,
`Some(value)` or `None`. `git::branch::current()` is `None` on a detached `HEAD`, and
`git::branch::current().unwrap-or("detached")` supplies a fallback.

In `review.agl`, a child that fails takes the run with it: `ps::wait-all` raises the child's
exception, and the reviews that succeeded are lost. To keep them, catch the failure in
`review`:

<!-- agl-context: record Finding -->
<!-- agl-context:   file: path -->
<!-- agl-context:   line: int -->
<!-- agl-context:   problem: text -->
```agl
def review(aspect: text) -> array[Finding] =
  try
    ask """
      Review src/ for %{aspect}.
      Report only problems you have verified, each with its file and line.
    """
  catch AgentCallError as e =>
    print "No review of %{aspect}: %{e.message}"
    []
```

- **`try` is an expression.** Its value is the reply, or the `[]` of the handler.
- **A handler** names the exception type it catches, subtypes included; `catch _ as e` catches
  every exception, and a bare `raise` in a handler passes the exception on.
- **`finally => …`** after the handlers runs however the `try` ends.

## Testing workflows

A test is a function marked `@test`. `std/test` provides the assertions, and stand-ins for
the agent. Save this as `review-test.agl`, beside `review.agl`:

<!-- agl-check: fragment -->
```agl
import std/test::*
import review::*

@test
@doc("The agent's findings are what `review` returns.")
def returns-the-findings() -> unit =
  let found = [Finding("src/linkcheck/__init__.py", 12, "A missing file ends in a traceback.")]
  let calls = script-agent(["%{found as json}"])
  assert-eq(review("error handling"), found)
  assert-eq(calls.size(), 1)
```

```bash
agm test review-test.agl
```

```text
PASS review-test.agl::returns-the-findings (0.20s)
1 passed, 0 failed, 0 not run
```

- **`import review::*`** makes the names of `review.agl` visible without a qualifier, and
  `as json` turns `found` into JSON, the form an agent replies in.
- **`script-agent`** answers the agent calls with the given replies, one each, and returns the
  calls made. The reply is validated against the output contract, as an agent's is.
- **`assert-eq`** fails the test unless its two arguments are equal, and shows both.
- **No real agent runs** unless the test allows it: a call that nothing answers fails the
  test. Shell commands and the filesystem are real.

The [`agm test` reference](../commands/agl.md#agm-test) covers how tests are selected, run,
and reported.

## AgL for Python programmers

| Python | AgL |
|---|---|
| `x = 1` | `let x = 1`, immutable; `var x = 1` and `x := 2`, mutable |
| `max_rounds` | `max-rounds` |
| `f"{name}: {count}"` | `"%{name}: %{count}"` |
| `def f(x: int) -> int:` | `def f(x: int) -> int =` |
| `lambda x: x + 1` | `fn(x) => x + 1` |
| `list[str]`, `dict[str, int]` | `array[text]`, `dict[text, int]` |
| `for x in xs:` | `for x in xs do … done` |
| `@dataclass class Point` | `record Point` |
| `def norm(self)` in a class | `def Point::norm(self)` |
| a tagged union with `match` | `enum` with `case … of`, checked for missing cases |
| `Optional[T]` | `Option[T]`, with values `Some(x)` and `None` |
| `try` / `except E as e` / `raise` | `try` / `catch E as e =>` / `raise` |
| `import os`, `os.getcwd()` | `import std/os`, `os::cwd()` |
| `subprocess.run(...)`, an agent SDK | `exec $ …`, `ask "…"` |
| `multiprocessing.Process`, `join()` | `ps::fork`, `ps::wait` |

The [language reference](../agl/reference/index.md) covers the whole language; the chapters
most relevant here are [Shell execution](../agl/reference/shell-execution.md),
[Agent calls](../agl/reference/agent-calls.md), [Functions](../agl/reference/functions.md),
and [Exceptions](../agl/reference/exceptions.md).

Next: [Custom commands](commands.md).
