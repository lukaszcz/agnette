# Control Flow

[← Index](index.md)

Control flow in AgL is expression-oriented: every construct produces a value.

| Construct | Type |
| --------- | ---- |
| [`if`](#if) with `else` | the common type of its branches |
| `if` without `else` | `unit` |
| [`case`](#case) | the common type of its branches |
| [loop](#loops) | `unit` |

A `unit`-typed construct evaluates to `()`. Exception control flow — `try`,
`catch`, `raise` — is covered in [Exceptions](exceptions.md).

## `if`

```ebnf
if_expr        ::= "if" "|"? if_cond_branch ("|" if_cond_branch)* if_else_branch?
if_cond_branch ::= or_expr "=>" branch_body
if_else_branch ::= "|"? "else" "=>" branch_body
```

An optional `|` after `if` lets every branch, the first included, start with
`|`. The `else` branch, if present, is last; its own `|` is optional:

```agl
enum Status
  | Complete
  | Blocked(reason: text)

program def main(status: Status, score: int) -> unit =
  if status is Complete =>
    print "done"
  else =>
    print status

  let label: text = if | score > 90 => "A" | score > 75 => "B" | else => "C"
  print(if score > 50 => "passed" else => "failed")
```

1. Conditions are evaluated left to right; each must be `bool`.
2. The first true condition's body runs in a fresh branch scope.
3. With no true condition, `else` runs if present; otherwise the `if`
   returns `()`.

With `else`, the `if` has the common type `T` of its branches (after
`int → decimal` widening). Without `else`, it has type `unit` and every branch
body must have type `unit` — an else-less `if` is for effects:

```agl
program def main() -> unit =
  let res = shell "make test"
  if res.exit-code != 0 =>
    print "command failed: %{res.stderr}"
```

A `:=` to an outer `var` inside a branch persists after the `if`.

### Branch bodies

The body after `=>`, in an `if` branch and a `case` branch alike, is either a
**suite** — an indented block on the following lines — or an **inline body**
on the same line. An inline body is exactly one item:

- an operator expression (`or_expr`),
- an inline assignment (`assign_target := or_expr`), or
- `raise` or `return`.

Nothing marks the end of an inline body, so it cannot hold a form that would
extend to the right past it: a `;` sequence, a `let` or `var` binder, a
[record update](expressions.md#record-update), a lambda, or an open `case`,
`if`, `try`, or loop. Write those as a suite, or parenthesize them
(`(let x = e; body)`); see [Inline bodies](grammar.md#inline-bodies).

A `;` after an inline body ends the whole `if`: in `if c => f(); g()`, the
call `g()` is the next item of the enclosing block and runs whatever `c` is.

## `case`

```ebnf
case_expr       ::= "case" or_expr "of" case_body
case_body       ::= case_branch_seq
                  | NEWLINE INDENT case_branch_seq NEWLINE? DEDENT
case_branch_seq ::= "|"? case_branch ("|" case_branch)*
case_branch     ::= pattern "=>" branch_body
```

The branch list either follows `of` on the same line or forms an indented
block below it. The first branch's `|` is optional in both forms; every later
branch starts with `|`. Branch bodies take the same forms as `if` branch
bodies.

```agl
enum Action
  | Stop
  | Continue(prompt: text)
  | Escalate(reason: text)

def next-prompt(action: Action) -> text =
  case action of
    | Stop => "Stop."
    | Continue(prompt) => prompt
    | Escalate(reason) => "Investigate:\n%{reason}"
```

1. The scrutinee is evaluated once.
2. Patterns are tried in order; the first match's body runs in a fresh branch
   scope with the pattern's bindings.

The arms must cover every possible scrutinee value, and no arm may be fully
covered by earlier arms; either violation is a static error
([Exhaustiveness and redundancy](pattern-matching.md#exhaustiveness-and-redundancy)).
The pattern forms are in [Pattern matching](pattern-matching.md).

The `case` has the common type of its branch bodies (after `int → decimal`
widening), and an outer expected type propagates into every branch.

### Parenthesizing `if` and `case`

`case` and `if` are the loosest expression forms, and their branch lists
extend as far to the right as they can. Each stands unparenthesized where it
is a whole expression — a block item, a binding initializer, a call argument,
a [loop body](#loops) item — and must be parenthesized wherever the grammar
takes an `or_expr`:

- as an operand of an operator (`1 + (if ok => 1 else => 2)`), of `raise`, or
  of `return`;
- as an inline [branch body](#branch-bodies);
- as an `if` condition, a `case` scrutinee, or an expression in a loop's `for`,
  `while`, `[n]`, or `until` part;
- as a parameter or field default, or a [record
  update](expressions.md#record-update) value.

## Loops

AgL has one loop construct covering every loop shape — `for`, `while`, `do`,
a `[n]` bound, and `until`/`done` termination — plus `break`/`continue`:

```ebnf
loop         ::= for_clause? while_clause? "do" loop_bound?
                 (suite loop_end? | marked_body loop_end)
for_clause   ::= "for" name "in" or_expr range_tail? NEWLINE?
range_tail   ::= ("to" | "downto") or_expr ("step" or_expr)?
while_clause ::= "while" or_expr NEWLINE?
loop_bound   ::= "[" or_expr "]"
loop_end     ::= "until" or_expr | "done"
```

The parts combine freely, as in `for x in xs while ok do[100] … until finished`:

| Part | Effect on the loop |
| ---- | ------------------ |
| `for x in xs` | one iteration per element, key, or character of `xs` |
| `for i in a to b` | one iteration per integer from `a` up to `b` (`downto`: down to `b`) |
| `while c` | exits when `c` is false, tested before each body execution |
| `do[n]` | allows at most `n` body executions; starting another raises `MaxIterationsExceeded` |
| `until c` | exits when `c` is true, tested after each body execution |
| `done`, or no terminator | no exit test: `until false` |

- **Clauses.** A loop has **at most one `for`** clause and **at most one
  `while`** clause, in that order, so a `while` guard can read the `for`
  variable.
- **`do`** is always present and may carry an iteration **bound** `[n]`.
- **Body.** An indented suite or an inline `;`-separated sequence
  ([`marked_body`](grammar.md#inline-bodies)).
- **Terminator.** `until E`, `done`, or — in the suite form only — nothing.
  `done` and an omitted terminator mean `until false`. After an inline body the
  terminator may follow on the same line; after a suite it starts its own line,
  at the level of the block holding the loop
  ([Continuation markers](lexical-structure.md#continuation-markers)).
- **Open forms in an inline body.** Unlike a [branch body](#branch-bodies),
  an inline loop body admits `case`, `if`, `try`, and a nested loop directly:
  the terminator closes the body, so no open form can extend past it. In
  `do … until p until q` the inner `until` binds first.

```agl
enum Review
  | Pass
  | Fail(issues: array[text])

def process(item: text) -> unit = print item

program def main(items: array[text], n: int, target: int, artifact: text) -> unit =
  # collection iteration, terminated by `done`
  for x in items do
    process(x)
  done

  # inclusive integer ranges with an optional stride
  for i in 1 to n do print i done
  for i in n downto 1 step 2 do print i done

  # a while guard with a bound as a safety limit
  var capacity = 1
  while capacity < target do[64]
    capacity := capacity * 2
  done

  # no for/while clause: the body runs before the first `until` test
  var draft = artifact
  do[5]
    let review: Review = ask "Review this draft:\n%{draft}"
    case review of
      | Fail(issues) => draft := ask "Fix %{issues} in this draft:\n%{draft}"
      | Pass => ()
  until review is Pass
  print draft
```

Every loop has type **`unit`** and returns `()`. Its body is a discarded-value
position on every iteration, so a bare body value must have type `unit` (or
bottom). A final `let` or `var` in the body is unit-valued and may bind a value
for the `until` condition:

```agl
program def main() -> unit =
  var attempts = 0
  do
    attempts := attempts + 1
    let finished = attempts >= 3
  until finished
```

### Clause semantics

**`for` — collection iteration.** `for x in COLLECTION` iterates an
`array[T]` (elements, in order), a `dict[K, V]` (keys, in insertion order), or
a `text` (each character as a length-1 `text`). A dict key is bound as
originally inserted (see [Destructive
assignment](bindings-and-scope.md#destructive-assignment)). `COLLECTION` is
evaluated once, at loop entry.

Mutating the collection during the loop is defined:

- **Array.** The loop iterates that same mutable value and takes its length
  at entry as an upper bound.
    - Each iteration reads the element at the cursor's current index from the
      live array, so assigning to an element the cursor has not yet reached —
      through any alias, including from the body — changes what `x` is bound
      to there.
    - Appending or inserting cannot raise the entry-time bound.
    - Removing elements or clearing the array ends iteration when the cursor
      reaches the live end.
    - Insertions and removals before the cursor shift live indices as usual
      and can make an element be visited again or skipped.
- **Dict.** `x` ranges over the key sequence fixed at entry; indexed
  assignment cannot change the key set, but a `d[k]` read in the body sees any
  value updated during the loop.

**`for` — integer range.** `for i in a to b` runs `i = a, a+1, …, b`;
`for i in a downto b` runs `i = a, a-1, …, b` (both inclusive). An optional
`step k` sets a positive `int` stride, for `downto` too; the default is `1`.
`a`, `b`, and `k` are each evaluated once at loop entry, in that order. A
degenerate range (`a > b` for `to`, `a < b` for `downto`) runs the body zero
times. A non-positive step raises **`RangeError`** at loop entry; written as
an `int` literal (`step 0`, `step -1`), it is a static error instead.

**`while E`.** `E` (`bool`) is evaluated before each body execution; if false,
the loop exits.

**`[n]` bound.** An `int` expression evaluated once at loop entry, in the
enclosing scope, that limits **body executions**: starting an execution beyond
the `n`-th raises **`MaxIterationsExceeded`**. If `n ≤ 0` the body runs zero
times and the loop completes normally. Without a bound, the loop has no
iteration limit.

**`until E`.** `E` (`bool`) is evaluated after each body execution, in the
iteration scope; if true, the loop exits. A loop with no `for` or `while`
clause therefore runs its body at least once, unless its bound is `≤ 0`.
Because `done` means `until false`, a `do[n] … done` loop with no other exit
runs its body `n` times and then raises `MaxIterationsExceeded`.

A loop exits without an exception on `for` exhaustion, a false `while`, a true
`until`, or `break`. A `return` inside a loop instead returns from the
enclosing function.

### Iteration order and scope

At loop entry the `for` collection or range expressions, then the `[n]`
bound, are evaluated once. Each iteration then runs these steps in order,
skipping the parts the loop does not have:

1. **`for`** advances and binds its variable; when exhausted, the loop exits.
2. **`while`** guard: if false, the loop exits.
3. **Bound**: if `n` body executions have already started, the loop raises
   `MaxIterationsExceeded` (or exits normally when `n ≤ 0`).
4. **Body**.
5. **`until`** condition: if true, the loop exits.

Each iteration opens a fresh scope:

| Part | Scope | Sees |
| ---- | ----- | ---- |
| `for` collection or range expressions, `[n]` bound | enclosing scope | neither the `for` variable nor any body binding |
| `while` guard | iteration scope | the `for` variable, no body binding |
| body | iteration scope | the `for` variable |
| `until` condition | iteration scope | the `for` variable and the body's `let`/`var` bindings, including a final binder |

- The `for` variable is a fresh **immutable** binding per iteration
  (assigning it is a static error). It is not in scope after the loop.
- The entry expressions are evaluated once, so mutating a `var` the bound read
  does not change the bound.
- Body bindings do not survive to the next iteration or past the loop.
  Persistent state lives in an outer `var` mutated with `:=`.

### `break` and `continue`

- **`break`** exits the innermost enclosing loop, which then returns `()`.
- **`continue`** starts the next iteration, which performs its normal `for`
  advance and loop checks. From the body or `until` condition it skips the
  rest of the current iteration (including the `until` test when it occurs in
  the body); from a `while` guard it starts over without entering the body.

Both are nullary expressions of the **bottom type**, usable in any value
position:

```agl
enum Item
  | Skip
  | Stop
  | Task(name: text)

program def main(items: array[Item], finished: bool, count: int) -> unit =
  for x in items do
    if x is Skip => continue
    if x is Stop => break
    let v: int = if finished => break else => count   # bottom in a typed branch
    print x
  done
```

**Where they are valid.** Anywhere in a loop's **interior** — its `while`
guard, body, or `until` condition — when the loop is in the same function or
lambda. Outside any loop, or across a `def` or lambda (`fn`) boundary into an
enclosing loop, they are a static error.

**With `try`.** `break` inside a `try` body exits the loop; `catch` does not
intercept it, and the `try`'s `finally` body runs first. A `finally` body
cannot be left by `break` or `continue` aimed at a loop outside it
([Exceptions](exceptions.md#finally)).

**`return` is not `break`.** A `return` inside a loop returns from the nearest
enclosing `def` or `fn`, abandoning every enclosing loop without a loop
result. The `finally` bodies of the `try`s it leaves run on the way out, and a
`return` cannot leave a `finally` body.
