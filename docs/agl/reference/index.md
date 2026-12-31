# AgL Language Reference

AgL (Agnette Language) is the statically checked agent workflow DSL of Agnette
(Agentic Notation & Execution Toolkit), run by AgM (Agnette Manager) through `agm exec`
and `agm repl`. AgL programs call AI agents with typed output contracts, chain their
results, and branch on structured agent outcomes.

AgL is a typed, expression-oriented orchestration language, not a general-purpose one.

Core ideas of AgL:

- **Agent calls are first-class expressions.** `reviewer.ask("Review %{artifact}")`
  calls a host-provided agent with a rendered prompt template; the result is
  a typed value usable in any expression position.
- **Types are contracts at the LLM boundary.** Annotating an `ask` call's
  result type drives the format instructions sent to the agent, the parsing
  and validation of its raw output, and the retry-or-abort behavior on
  malformed output.
- **Structured outputs have one canonical wire format** — JSON, parsed
  leniently by default and validated strictly, always.
- **Everything is an expression.** There is no statement category: binders
  (`let`/`var`) scope over a continuation, side-effecting forms have type
  `unit` and return `()`, and `if`/`case`/`try` with matching branches yield
  a typed value.
- **Functions are first-class.** `def` declarations and `fn` lambdas produce
  values of function type `A -> B` or `(A, B) -> C`.
- **Mutability is explicit.** `let` binds immutably, `var` mutably, and record
  fields may be marked `var`. `:=` updates a mutable binding, container element,
  or field in place. Binding never copies, so aliases observe mutation. `=` binds
  and names arguments, never assigns; equality is `==`.
- **Failures are exceptions.** Parse failures, cast failures, loop exhaustion,
  explicitly raised match errors, recursion depth, and shell errors are typed,
  catchable exceptions.
- **Blocks use indentation**, with deterministic inline forms for one-liner
  workflows.

A taste of the language: an agent implements a specification, then a second agent
reviews the result and the first fixes the reported issues until the review passes, for at
most five rounds.

```agl
enum Review
  | Pass
  | Fail(issues: array[text])

let reviewer = AgentClaude("opus")
let impl = AgentClaude("sonnet")

def review(spec: text) -> Review =
  reviewer.ask """
    Review the changes in the working tree against this specification:

    %{spec}

    Report every correctness issue you find.
  """

def fix(issues: array[text]) -> text =
  impl.ask """
    Fix these review issues:

    %{issues}

    Respond with a summary of the changes.
  """

program def main(spec: text) -> unit =
  let summary: text = impl.ask """
    Implement this specification:

    %{spec}

    Respond with a summary of the changes.
  """
  print summary

  do[5]
    let outcome = review(spec)
    case outcome of
      | Pass => print "Review passed."
      | Fail(issues) => print(fix(issues))
  until outcome is Pass
```

`review` returns a `Review` because its result type says so: the agent is told to answer
in that shape, and its reply is parsed and validated into the enum. One review per round
decides both what to fix and whether to stop; a fifth failed round raises
`MaxIterationsExceeded`.

## Chapters

| Chapter | Contents |
| ------- | -------- |
| [Lexical structure](lexical-structure.md) | Source text, comments, layout, keywords, qualifier-chain spelling, identifiers and operator names, literals, operator precedence, user-defined operators |
| [Program structure](program-structure.md) | Modules, `program def` entry points and their parameters, declarations, block values and discarded values, inline forms |
| [Types](types.md) | Built-in types, `record`/`enum`/`type` declarations, opaque records, library types the language names, assignability, casts (`as`/`as?`), mutable fields and reference semantics, copying, parsing |
| [Bindings and scope](bindings-and-scope.md) | `let`, `var`, `:=`, `builtin var`, `def`, lexical scoping, shadowing |
| [Expressions](expressions.md) | Literals, constructors, calls, operators, `as`/`as?` cast operators, `render`, JSON parsing, `case`/`if` expressions, `unit`-typed forms, expected-type propagation |
| [Strings and interpolation](strings-and-interpolation.md) | Templates, escapes, `%{…}`, `%!{…}`, `%${…}`, and `%!${…}` holes, `$` literals, uniform rendering rules |
| [Functions](functions.md) | `def` declarations, `fn` lambdas, optional/named arguments, function types, first-class values, recursion and depth limit |
| [Control flow](control-flow.md) | `if`, `case`, unified loops (`for`/`while`/`do`/`until`/`done`), `break`, `continue` |
| [Pattern matching](pattern-matching.md) | Patterns, source priority, exhaustiveness, redundancy |
| [Traits](traits.md) | `trait` declarations, members and `self`, instances, `extends`, the builtin traits (`Eq`, `Hashable`, `Decodable`, `Show`, `Complete`, `Parse`), constraint-entry resolution |
| [Generics](generics.md) | Type parameters on `def`/`record`/`enum`/`type`, type application, inference and `::[…]` override, generic constructor values, strict parametricity, constraint blocks (`Eq`/`Hashable`), invariance, erasure |
| [Agent calls](agent-calls.md) | `ask`, agents as values, call options, output contracts, the JSON wire format, parse retries |
| [Shell execution](shell-execution.md) | `exec` for a command's output vs `shell` for its whole outcome, shell-quoted holes and their warnings, `ExecError` |
| [Exceptions](exceptions.md) | The exception model, `try`/`catch`/`finally`/`raise`, the built-in exception catalog |
| [Attributes](attributes.md) | `@name` declaration attributes: placement, catalog, zones, `@doc`, `@allow`, `@exempts`, `@shell-command`, `@shell-quoted`, `@opaque`, `@extern-name`, command registration, program parameter options |
| [Static warnings](warnings.md) | The warning catalog, levels, `@allow` regions, `@exempts`, host control |
| [Modules](modules.md) | File-based module system: module identity, import forms, `use`, qualified access, re-exports and visibility, the prelude, cyclic imports, REPL imports |
| [Named scopes](scopes.md) | Nestable declaration namespaces, qualifier paths, visibility, and `use` |
| [Packages](packages.md) | Package module trees and identity, test modules, package-qualified paths, import visibility, programs as commands, params and qualified configuration keys, resources and companions |
| [Python FFI](ffi.md) | `extern def`, the companion Python file, value mapping across the boundary, callbacks, `ExternError`, companion state, the trace hook, `Decodable`-constrained type parameters |
| [Host environment](host-environment.md) | The execution pipeline, agents, program arguments and value syntax, host parameters, engine settings and their precedence, tracing |
| [Grammar](grammar.md) | The complete EBNF |

The reference names a library type or function only where the language's semantics
depend on it; the `std/*` modules are documented by their sources.

## Notation

Code blocks marked `agl` contain AgL source. Grammar fragments use an
EBNF-like notation: `::=` defines a production, `|` separates alternatives,
`?` marks an optional element, `*` and `+` mark repetition, and quoted
strings are literal tokens. Token names in `UPPER_CASE` refer to the lexical
tokens defined in [Lexical structure](lexical-structure.md).

Throughout the reference, "the host" refers to the runtime environment that
embeds AgL: it dispatches selected `Agent` values, supplies program arguments,
executes shell commands, and records traces. Behavior described as
*host-configurable* has a documented portable default that hosts may override;
everything else is fixed by the language.

## Error model at a glance

AgL distinguishes three failure layers:

1. **Static errors** — syntax, scope, type, case-exhaustiveness, and
   case-redundancy errors. A program with a static error never executes any
   expression and never calls any agent.
2. **Static warnings** — named advisory diagnostics such as `parse-error-retries`
   on a `text` target or an unquoted hole in a shell command. A warning does
   not prevent execution unless a host denies it, which makes it a static
   error. See [Static warnings](warnings.md).
3. **Runtime exceptions** — typed, catchable in-language values such as
   `AgentParseError`, `MaxIterationsExceeded`, or `RecursionError`. Uncaught
   exceptions terminate the program. See [Exceptions](exceptions.md).

A missing required program argument, or a supplied value that does not
decode to its declared type, is a **host invocation error**: reported before
anything runs and not catchable in-language. See
[Host environment](host-environment.md).
