# Lexical Structure

[← Index](index.md)

AgL source is split into tokens — names, numbers, templates, operators, and
punctuation — and its line breaks and indentation give the token stream its
block structure. Three rules differ from most languages:

- **Names are greedy.** A name runs until whitespace or a delimiter, so `a+b`,
  `a-b`, and `valid?` are single names. Write spaces around an operator:
  `a + b` ([Identifiers](#identifiers)).
- **`/` divides only with whitespace on both sides.** Unspaced, it separates
  the segments of a module path ([Qualifier chains](#qualifier-chains)).
- **Indentation is significant**, and a line break ends an item unless one of
  four continuation rules joins the lines
  ([Layout](#layout-indentation-newlines-continuation)).

## Source text

AgL source is Unicode text: a surrogate code point (U+D800-U+DFFF) anywhere
in the source is a lexical error. Line endings are normalized before
scanning: every `\r\n` and every lone `\r` is treated as a single `\n`.
Source locations (lines and columns) are 1-based.

## Comments

A `#` that does not continue an identifier begins a comment that runs to the
end of the line (`a#b` is one [identifier](#identifiers)). There are no block
comments.

```agl
# This is a comment
let x = 1   # so is this
```

## Layout: indentation, newlines, continuation

AgL uses significant indentation (Python-style). Newlines separate items in
a block; an increase in indentation opens a nested block and a decrease
closes it. A semicolon `;` also separates items; see
[Program structure](program-structure.md).

A line break does not end the item in four cases:

| The item continues when | Rule |
| ----------------------- | ---- |
| a `(`, `[`, or `{` is open | [Continuation inside brackets](#continuation-inside-brackets) |
| the next line starts with `\|`, `else`, `catch`, `finally`, `until`, `done`, `->`, `=>`, or `=` | [Continuation markers](#continuation-markers) |
| the line ends with an operator that still awaits its operand | [Operator continuation](#operator-continuation) |
| the next line is more indented and starts with an operator applied to the operand that ends the line | [Operator continuation](#operator-continuation) |

### Indentation

- **Width.** Leading spaces count 1 column each; a tab advances to the next
  multiple of 4 columns, but draws the `tab-indentation` [static
  warning](warnings.md), as does a tab anywhere else outside string content.
- **Dedent.** A dedent must return to an active prior indentation level, else
  it is a lexical error.
- **Base.** The indentation of the line holding a source's first token is its
  base; indentation is read relative to it. A line indented less than the base
  is a misaligned dedent, except where indentation is not measured: inside
  brackets ([Continuation inside brackets](#continuation-inside-brackets)) and
  after a line ending in an operator that still awaits its operand, `:=`
  included ([Operator continuation](#operator-continuation)). Tab stops are
  measured from the start of the line, so a tab after a base that is not a
  multiple of 4 spans fewer columns than without the base.
- **Blank lines and comment-only lines** are ignored for layout purposes.
- **Triple-quoted strings.** The lines inside a triple-quoted string are not
  layout: when its margin is 0 they keep every column they have, base
  included.

### Continuation inside brackets

While any `(`, `[`, or `{` is open, newlines do not terminate the item; the
logical line continues until the bracket closes, so argument lists and
container literals may span lines.

An interpolation hole is not a bracket: a newline anywhere inside `%{…}` or
`%!{…}`, even within brackets there, is a lexical error.

### Continuation markers

None of `|`, `else`, `catch`, `finally`, `until`, `done`, `->`, `=>`, and `=`
can begin a construct, so a line whose first token is one of them never
starts a new item or opens a block. It closes every block indented more than
it and continues the construct left open there, so its column, which may not be
less than the base, decides which of several nested constructs it continues. A
marker that ends a suite is therefore indented less than that suite; an `until`
or `done` that does so stands at the level of the block holding the loop.

This is what lets `if`/`case` branches, `else` branches, `catch` and
`finally` clauses, enum members, and the `until`/`done` terminator of a
loop align with the construct that owns them:

```agl
enum Review
  | Pass
  | Fail(issues: array[text])

def grade(score: int) -> text =
  if
    | score >= 90 => "excellent"
    | score >= 60 => "pass"
    | else => "fail"

def refine(draft: text, reviewer: Agent, author: Agent) -> text =
  var current = draft
  do[5]
    let review: Review = reviewer.ask("Review %{current}")
    case review of
      | Fail(issues) => current := author.ask("Fix %{issues} in %{current}")
      | Pass => ()
  until review is Pass
  current
```

The same rule lets a long signature or binding wrap before its return type,
its `=`, or a branch arrow:

```agl
def describe(status: text)
    -> text
    = case status of
      | "ok"
        => "all clear"
      | _
        => "needs attention"

program def main()
    -> unit
    = print (describe "ok")
```

### Operator continuation

A line break is ignored wherever it would separate an operator from its
operand. This holds for every operator — built-in, word (`and`, `or`, `not`,
`is`, `in`, `to`, `downto`, `step`, `with`, `as`), and user-defined — as well
as for `.`, `:=`, and a signature's `->`.

**Trailing operator.** A line ending with an operator that still awaits its
operand is unfinished, so the next line continues it whatever its
indentation. A prefix operator awaits one as well: a line may end in `not` or
a negating `-`.

```agl
program def main() -> unit =
  let scaled = [1, 2, 3].map(fn v => v * 2) |>
  .fold(0, fn (total, v) => total + v)
  let wide = 1 +
      2
  print (scaled + wide)
```

**Leading operator.** A line that is **more indented** than its block and
opens with an operator applied to the operand that ends the line before
continues that line instead of opening a block:

```agl
program def main() -> unit =
  let report = [1, 2, 3]
    .select(fn v => v > 1)
    .map(fn v => v * 2)
    |> .fold(0, fn (total, v) => total + v)
  print report
```

The indentation is what makes the second form a continuation. At its block's
own level a line opening with `.` or `-` is an item in its own right, so a
block ending in a leading-dot method value or a negation keeps its meaning:

```agl
record Box
  value: int

def Box::scale(self, factor: int) -> Box = Box(value = self.value * factor)

def doubler() -> (Box) -> Box =
  let factor = 2
  .scale(factor)

program def main() -> unit = print (doubler()(Box(value = 3)).value)
```

The prefix operator `not` takes no operand from the line before, so a line
opening with it never continues that line: it is an item at any indentation,
and a suite may begin with `not ready`.

The first line of a suite is never a continuation, whatever it opens with. The
line before a suite ends no operand: neither the `]` of a loop bound nor a
function signature written without `=` does.

```agl
def negate(n: int) -> int
  -n

program def main() -> unit =
  var n = 3
  do[2]
    -n |> print
    n := n - 1
  until n == 1
  print (negate n)
```

Three exceptions:

- **Module headers.** A trailing operator never continues a module header,
  which spells a path rather than an expression. A header owns no block, so a
  more indented line opening with an operator still continues it; the joined
  item then decides whether it is a header ([Soft keywords](#soft-keywords)).
- **Region lines.** Neither form applies to a region line: one that consists of
  `scope` and a `::` path, or of `end` and a `::` path closing an open region.
- **`:=`** is the one continuation operator that also opens an indented suite
  ([Bindings and scope](bindings-and-scope.md#suite-initializers)), so a line
  more indented than a trailing `:=` opens the assignment's block rather than
  continuing its line.

## Identifiers

A name is a token of one of two classes. Both are ordinary names in
declaration and reference positions:

| Token | Start | Used for |
| ----- | ----- | -------- |
| `NAME` | a letter or `_` | Every kind of name: types, constructors, variables, fields, functions, parameters, type parameters |
| `OP_NAME` | an operator-name character | Variables, functions, constructors, and other positions that accept a name |

A `NAME` starts with a letter (any Unicode letter, not just ASCII) or `_`,
and then continues for as long as the next character is **not** whitespace
and **not** one of the delimiter characters:

```
(  )  [  ]  {  }  :  ,  .  |  ;  /  @  =
```

Every other character continues an identifier:

- **Operator characters and quotes are name characters.** The quotes `"` and
  `'`, `#`, and the operator characters `+`, `*`, `-`, `?`, `!`, `$`, `<`,
  `>` may appear *inside* an identifier, so `ask-prompt`, `valid?`, `exec$`,
  `do-it-now!`, `a+b`, `a#b`, and `foo"bar` each scan as a single name.
- **A quote starts a template only at the start of a token.** A leading `"`
  or `'` (or one preceded by whitespace) still starts a string template, since
  an identifier must begin with a letter or `_`.
- **`=` and `@` are delimiters**, so `a=b` scans as three tokens and
  `@arg-pos` as two — the attribute name after `@` is one identifier, hyphens
  included.

**Capitalization carries no syntactic or semantic meaning.** `option` and
`Option`, `some` and `Some` are equally valid as type names, value names,
constructors, or functions; what a name denotes depends only on its
declaration and position. Names are still matched exactly: `Some` and `some`
are two distinct names. Type names and value names live in separate
namespaces ([Bindings and scope](bindings-and-scope.md)).

### Operator names

**Operator names** (`OP_NAME`) are the second lexical class of identifier.
They start with an operator-name character and continue while the next
character is also one.

- **Operator-name characters** are Unicode punctuation or symbol characters,
  except the structural delimiters: parentheses, brackets, braces, `:`, `,`,
  `.`, `;`, quotes, `@`, `#`, and `_`.
- **Reserved spellings.** A run that spells a reserved operator or
  punctuation token (`=`, `==`, `!=`, `<`, `<=`, `>`, `>=`, `->`, `=>`, `:=`,
  `::`, `+`, `-`, `*`, `/`, `|`, `?`) is that token instead. Other runs, such
  as `==>`, `>>`, `|>`, `<|`, `>=>`, `%$`, `~`, and `⊕`, are operator names.
- **`$`.** A `$` at the start of a token opens a
  [verbatim literal](#verbatim-literals), so an operator name never *starts*
  with `$`; inside or at the end of a run `$` is an ordinary operator-name
  character (`<$>`, `<|$`).
- **`?`.** The placeholder spellings `?` and `?<digits>` (`?1`, `?12`) are
  reserved tokens used only as whole call arguments for partial application
  ([Functions](functions.md#partial-application)). The digits must be
  adjacent: `? 1` is a bare `?` followed by an integer literal. A standalone
  `?` is therefore not available as an operator name, while longer runs that
  contain `?` (`??`, `?=`, `%?`) are ordinary operator names.

**Function names.** A `def` takes either class as its name, subject to the
reserved and special names under [Keywords](#keywords): `def +++(a: int, b: int)`
declares a function, `def Owner::+++(self, other: Owner)` a method or scoped
function.

- A function is called by its name, `+++(1, 2)` or `Owner::+++(a, b)`.
- An operator name is also used infix once an `infixl`/`infixr` declaration
  gives it a fixity ([User-defined operators](#user-defined-operators)).
- Dot notation takes only a `NAME`, so a method with an operator name is
  reached by its qualified path, or bare through `use`.

Trait members, derived methods and instance members follow this rule
([Trait member names](traits.md#member-names)).

### Operator disambiguation

Scanning is maximal munch: a run continues as far as its class allows, then
reserved spellings are recognized. Use spaces around operators when you want
them read as operators.

| Source | Scans as | |
| ----- | ----- | - |
| `ask-prompt` | `ask-prompt` | one identifier |
| `a - b` | `a`, `-`, `b` | spaces break the identifier |
| `a.b` | `a`, `.`, `b` | `.` is a delimiter |
| `a -> b` | `a`, `->`, `b` | arrow |
| `a->b` | `a->b` | one identifier |
| `x == 3` | `x`, `==`, `3` | equality |
| `a+b`, `n*x` | `a+b`, `n*x` | one identifier each |
| `foo"bar` | `foo"bar` | one identifier |
| `valid?` | `valid?` | one identifier |
| `>>`, `\|>`, `%$` | `>>`, `\|>`, `%$` | operator names |
| `?` | `?` | placeholder, not an operator name |
| `?1` | `?1` | numbered placeholder |
| `? 1` | `?`, `1` | placeholder, then an integer |
| `??` | `??` | operator name |
| `ask$`, `a$b` | `ask$`, `a$b` | one identifier each |
| `<$>`, `<\|$` | `<$>`, `<\|$` | operator names |
| `x+$ y` | `x+$`, `y` | one identifier, then another |
| `ask $ x` | `ask`, then a `$` literal | space before `$` opens a `$` literal |
| `$-rf` | a `$` literal, payload `-rf` | token-start `$` |

## Keywords

A word that looks like a keyword is one of three kinds:

| Kind | Examples | Usable as a name |
| ---- | -------- | ---------------- |
| Reserved word (below) | `def`, `let`, `if`, `true` | never |
| [Soft keyword](#soft-keywords) | `import`, `scope`, `and`, `not` | everywhere outside its promotion window |
| [Name with a special role](#names-with-a-special-role) | `self`, `print`, `int`, `_` | yes; special only in the positions listed |

The following words are **always reserved** and can never be used as names:

```text
record enum type trait instance program def fn let var for while do until done
if else case of try catch finally raise return break continue exception extends builtin extern as as?
true false null
infixl infixr prio
```

`as?` is a single token: no whitespace may separate `as` and `?`. Written
with whitespace, `as` is the cast keyword and `?` a separate placeholder
token.

### Names with a special role

Every other word is a name, though some have a special role in
particular positions.

**Built-in call names.** `print`, `render`, `ask`, `ask-request`, `exec`,
`copy`, `shallow-copy`, `resource`, and `resource-dir` name the built-in
functions. The bare spelling always means the built-in, so:

- **Never a local name.** None may be declared as a `let`/`var` binding, a
  function or lambda parameter, a `for` variable, a pattern binder, or a
  `catch` binder, nor be the bare name of a value an `import` or `use` renames
  or selects ([`use` declarations](modules.md#use-declarations)).
- **Never a bare-only declaration.** In a module without a path identity
  ([Modules](modules.md#slash-path-identity)), none may name a root function,
  record, exception, or constructor-bearing alias either, since such a
  declaration is reachable only bare.
- **Qualified declarations are allowed.** Elsewhere — in a named scope or a
  module with a path identity — a function or constructor, including an enum
  member, may take the name but is reached only qualified (`Mode::exec`).
- **Fields and methods are unaffected.** Each stays legal as a field or
  method name.

**`self`** is not a keyword. It is special in one position only: as the
**first parameter** of

- a `def` whose enclosing path resolves to a record, enum, enum member,
  exception, or built-in receiver type — a [method](functions.md#methods);
- a `def` whose enclosing path resolves to a trait — a
  [derived method](traits.md#derived-methods);
- a trait member ([The `self` parameter](traits.md#the-self-parameter)).

There it names the receiver and may omit its type annotation. The enclosing
path may be a foreign receiver name made bare-visible by an import or `use`.
Elsewhere `self` is an ordinary name, including as a field name or an
annotated function parameter, and gets no such treatment:
`def f(self) -> int` at the module root is an error. The three receiver forms
are compared in [The `self` parameter](traits.md#the-self-parameter).

**`Self`** is the implicit type parameter of a derived method; no type
parameter of one may be declared with that name. Elsewhere it is an ordinary
name.

**Built-in type names** — `text`, `json`, `bool`, `int`, `decimal`, `array`,
`dict`, and `unit` — denote the built-in types in type positions. A function
declared at the module root may not be named after one of them, nor after a
built-in exception or built-in record or enum type (`Abort`, `ShellResult`, …),
and neither may a type or trait declared there ([Declaration
validity](types.md#declaration-validity)). A declaration beneath a
[scope](scopes.md) may, since its path reaches it; a function so named is also
called bare inside its scope ([Lookup steps](scopes.md#lookup-steps)). A type
parameter ([Generics](generics.md#declaring-type-parameters)) may not be named
after a built-in type.

**`Eq` and `Hashable`** are ordinary names of the builtin [traits](traits.md)
the standard library declares; a constraint block (`{Eq[T]}`, `{Hashable[K]}`)
resolves them by scope ([Constraint blocks](generics.md#constraint-blocks)).

**`at`** introduces the priority of an infix declaration
([User-defined operators](#user-defined-operators)). It is a name everywhere
else; `prio`, which may follow it, is reserved.

**`_`** is the wildcard in pattern and `catch` positions
([Pattern matching](pattern-matching.md)) and the discarding binder of a
`let` or `var` ([Bindings and scope](bindings-and-scope.md)). It is never
readable.

### Soft keywords

Soft keywords are promoted to keywords only inside a promotion window, and
are valid names everywhere else.

**Module and scope soft keywords:**

| Keyword | Window |
|---------|--------|
| `import` | At item-start, before a name |
| `use` | At item-start, when the item is a use declaration, or `use` and a bare module route |
| `export` | At item-start, before a name |
| `hiding` | Within an import, use, or export declaration |
| `scope` | At item-start, when the item is `scope` and a `NAME (:: NAME)*` scope path |
| `end` | At a region's layout level, while that region is open, when the item is `end` and a scope path |

A scope closer must repeat exactly the path of the region it closes. At other
layout levels `end` is a name; for example it can be a record field or the
first expression in a declaration suite.

```agl
let import = 1          # 'import' not at item-start: a name
let export = "hello"    # 'export' not at item-start: a name
let use = "hello"       # 'use' without a declaration form: a name
record R
  end: int              # 'end' is a field name, not a closer
```

Each window is decided by the item alone, and for `end` by the regions open
around it. Where the item could also read as an expression, a binding of that
name is read as the keyword; parenthesize the argument to call it:

| Written at item-start | Read as | Write instead |
| --------------------- | ------- | ------------- |
| `import x …`, `export x …` | a module header | `import(x) …` |
| `use x` | a use declaration lacking its tail | `use(x)` |
| `use a::b`, `use a as b`, `use ::a::b` | a use declaration | `use(a::b)`, `use(a) as b` |
| `scope x` | a region header | `scope(x)` |
| `end x` at the level of an open region, or of the whole program | that region's closer, or a stray one | `end(x)` |

Elsewhere the word is a name, at item-start too: `use + 1`, `use[0]`,
`use x + y`, `import.size`, `export := 2`, `scope x + 1`, and `end and`
continued on the next line outside a region all read a binding.

**Operator soft keywords** — `and`, `or`, `not`, `is`, `in`, `to`, `downto`,
`step`, and `with` spell the built-in operators. An operator's spelling only
has to be unambiguous where an operand could stand instead, so each is promoted
in operator position alone:

| Keywords | Window |
|----------|--------|
| `and` `or` `is` `in` `to` `downto` `step` `with` | Directly after a token that closes an operand |
| `not` | Not directly after a token that closes an operand, and directly before one that can start an operand |

A token closes an operand when it ends a value: a `NAME`, a number, `true`,
`false`, `null`, a template's closing quote, or a closing `)`, `]`, or `}`.
The `]` of a loop bound closes none: a loop body follows it. The first token
of a line that continues no other follows no operand either.
A token can start an operand when it begins a value: a `NAME` or a qualifier,
a number, `true`, `false`, `null`, a template's opening quote, a `$` literal,
an opening `(`, `[`, or `{`, a `-`, a leading `.`, an operator name, `break`,
or `continue`. A `not` that ends the source still awaits its operand, so it is
the operator. So `a or b`, `not ready`, and `1 to 9 step 2` read as operators.
Within those windows, three positions still spell a name:

- **Before `=`, `:`, or an attached `::`.** A following `=` or `:` marks a
  name: `R(step = 2)` names an argument and `with: int` a field. A `::` written
  directly after the word makes it a qualifier, so `step::first` selects a
  member of a scope or type named `step`, while `not ::ready` negates a member
  of the current module.
- **After `.`, `::`, a declaration keyword, `for`, or `as`.** Only a name can
  stand there, so `Option::or` and `flag.not()` name members, and
  `for not in flags` binds a loop variable. The declaration keywords are
  `def`, `record`, `enum`, `exception`, `type`, `trait`, and `instance`.
- **In a module header or a region line.** `import`, `use`, `export`, `scope`,
  and `end` each spell a path, so `import lib/not`, `use lib::* hiding and`,
  and `scope step` name a module, a member, and a region.

At an unqualified type head, `not` is a name too, including in
`extends not[T]` and `{not[T]}`.

Because the window is decided by the neighbouring tokens alone, an operator
word that names a value is read as the operator wherever its window is open.
Parentheses close the window: `(step)` and `(not)` are names everywhere.

- **An infix word directly after an operand is the operator.** A value's name
  stands there only as the argument of a
  [single-argument call](functions.md#calling-functions): with a binding
  `step`, `print step` is a syntax error, so write `print(step)`.
- **`not` before a token that can start an operand is the operator**, unless
  it follows an operand itself. With a binding `not`:

  | Written | Read as | Write instead |
  | ------- | ------- | ------------- |
  | `not x`, `not(x)`, `not[0]` | the negation of `x`, `(x)`, `[0]` | `(not)(x)`, `(not)[0]` |
  | `not - 1`, `not.size` | the negation of `-1`, of `.size` | `(not) - 1`, `(not).size` |
  | `not and x`, `not \|> f` | the negation of `and x`, of `\|> f` | `(not) and x`, `(not) \|> f` |
  | `not` ending a line before a line that opens with such a token | the negation of that line | `(not)` |
  | `not` ending the source | an unfinished negation | `(not)` |

  An enum member with a payload cannot be named `not`: a branch after `|` may
  legitimately begin with `not (`.
- **Elsewhere `not` is a name.** `[not]`, `f(not)`, `not == flag`,
  `fn not => not`, an enum member `| not`, and the argument in `print not` all
  read a binding or declare one. The argument of a single-argument call is
  never a prefix operation, so `print not ready` is a syntax error: write
  `print(not ready)`.

## Qualifier chains

`::` separates qualifier-chain segments from the member they select. A chain
can begin with a module route, continue through named scopes or types, and end
at a value, type, or enum member:

<!-- agl-check: fragment -->
```agl
foo/bar::thing              # suffix module route, member thing
/foo/bar::thing             # anchored module route
Point::distance             # local scope member
foo/bar::Geometry::Point    # module route, then scope members
::Outer::Inner::name        # path anchored at the current module root
```

- **Module route.** A slash-separated path before the first `::` is a module
  route. A leading `/` anchors that route to the complete module path;
  otherwise it may be a suffix route or an alias.
- **Module-root anchor.** A leading `::` anchors the chain at the current
  module's own root.
- **Scope segments.** Subsequent `::` segments name scopes or types.

How a chain is looked up:
[Suffix and anchored references](modules.md#suffix-and-anchored-references)
and [Names and visibility](scopes.md#names-and-visibility).

### Adjacency and division

A route or chain segment is byte-adjacent up to and including its `::`:
`foo/bar::thing` is a qualifier, while `foo / bar::thing` is division followed
by a separate qualifier, and `foo ::thing` is not a qualifier chain.

`/` is the division operator only when written with whitespace on **both**
sides. This matches `+`, `-` and `*`, which are identifier characters and so
already need surrounding space to read as operators (`a+b` is one name). Left
unspaced, `/` separates route segments, so:

- a `/` touching an operand on either side (`1/2`, `a/2`, `(1)/(2)`, `a/ b`,
  `a /b`) is rejected;
- a module route `a/b`, `a/b/c` or `/a/b` anywhere is rejected too, being no
  value; reach a member of an imported module with `::`.

<!-- agl-check: error -->
```agl
let q = a / b        # division
let r = a/b::thing   # qualifier
let s = a/ b         # error: reads as a path, but the segments are split
let t = a /b         # error: same
let u = a/b          # error: a module route is not a value
```

### Type arguments in a chain

A chain segment may carry type arguments, as in `Option[int]::Some`, only when
its full path selects a generic type of matching arity and the next segment
selects one of that type's inline members (a record's own name counts:
`Box[int]::Box`). The `[` is byte-adjacent to the segment name. Type arguments
on any other segment — a plain scope, a non-generic type, or a type followed by
another declaration beneath it — are a static error.

Three forms that also follow `::` apply to the complete callee and are not
qualifier segments:

| Form | Meaning |
| ---- | ------- |
| `callee::[T]` | type arguments |
| `callee::[T](args)` | typed call, e.g. `ask::[Review](…)` |
| `callee::{d}` | explicit evidence |

Only in an `import`, `use` or `export` header does `name::{` continue a route
(`use kit::{a, b}`).

## Numbers

There are two numeric token forms and **no floating-point tokens**:

| Token | Pattern | Type |
| ----- | ------- | ---- |
| `INT` | `[0-9]+` | `int` (arbitrary precision) |
| `DECIMAL` | `[0-9]+\.[0-9]+` | `decimal` (exact) |

A decimal literal requires digits on both sides of the dot. There is no
exponent notation. Negative numbers are written with the unary minus
operator: `-3` is `-` applied to the literal `3`.

## Strings and templates

Every string literal is a **template**: text fragments plus interpolation
holes. Every hole opens with `%`:

| Hole | Shell-quoted form | Holds |
| ---- | ----------------- | ----- |
| `%{expr}` | `%!{expr}` | an expression |
| `%${NAME}` | `%!${NAME}` | an environment variable |

A `%` that opens no hole is literal text, as is `${…}`.

Both `"` and `'` are quote delimiters, giving four quoted forms:

- `"…"` / `'…'` — single-line.
- `"""…"""` / `'''…'''` — triple-quoted, multi-line.

A [`$` verbatim literal](#verbatim-literals) is a third template spelling with
the same four holes. Escapes and the meaning of holes are specified in
[Strings and interpolation](strings-and-interpolation.md).

A triple-quoted template is **dedented**. After its escapes are decoded:

1. one newline directly after the opening quotes is dropped;
2. the margin is the least indentation (spaces and tabs) over its non-blank
   lines, where an interpolation hole counts as non-blank content;
3. every line loses its first *margin* whitespace characters, and holes are
   never altered;
4. one newline directly before the closing quotes is dropped.

```agl
program def main() -> unit =
  let body = """
    Fix these issues:
      - missing tests
  """
  print body    # "Fix these issues:\n  - missing tests"
```

## Verbatim literals

A `$` at the start of a token opens a **verbatim text literal** (`$`
literal) — a third template spelling alongside quoted and triple-quoted
templates — wherever a template may stand (e.g. `receiver.ask $ prompt`).
Its payload runs to the end of the line, or fills an indented block:

```agl
program def main() -> unit =
  let name = "world"
  print $ Hello, %{name}! It's "quoted" # and this is no comment
  let note = $
    Dear %{name},
      indentation beyond the margin is kept.
  print note
```

### Payload

After `$`, leading horizontal whitespace (spaces and tabs) is discarded.
The rest of the line decides the form:

- **Inline.** If the rest contains anything other than a newline, the payload is
  the rest of that line, with trailing horizontal whitespace discarded.
- **Block.** If nothing else follows `$` on its line, the payload is a
  following indented block:
    - **End.** The block ends at the first non-blank line indented at or
      below the line holding `$` (or at end of input).
    - **Margin.** The dedent margin is the indentation of the block's *first
      non-blank line*. Every block line is dedented by the margin
      (indentation beyond the margin is kept) and the lines are joined with
      `\n`.
    - **Under-indented line.** A later non-blank block line indented more
      than the line holding `$` but less than the margin is a lexical error
      rather than a normal end of block — in `$\n    one\n  two`, `two`
      (indent 2) is more indented than the line holding `$` (indent 0) but
      under the margin `one` set (indent 4), so it is rejected.
    - **Blank lines.** Leading and interior blank lines are kept as empty
      lines; blank lines trailing the block's last content line are dropped.

A payload that is empty — nothing but whitespace before the line ends
(inline), or a block with no non-blank line — is a lexical error.

### Placement

A `$` literal is not valid directly inside brackets — `(`, `[`, `{`, or a
`%{…}` or `%!{…}` interpolation hole — so it cannot be a call or constructor
argument, an array or dict element, or the expression inside a hole; use a
quoted template in those positions instead.

### Content

The payload reaches the literal's value verbatim: `#`, `;`, quotes,
parentheses, and every dollar form it contains (`$VAR`, `${NAME}`, `$(cmd)`)
pass through unchanged, never read as AgL syntax. Only two kinds of spelling
are recognized inside the payload:

- `%{expr}`, `%!{expr}`, `%${NAME}`, and `%!${NAME}` — interpolation holes, on
  the same terms as in any other template ([Strings and
  interpolation](strings-and-interpolation.md)).
- `\%` immediately before a hole opener — the one escape sequence, writing the
  opener literally (`\%{`, `\%!{`, `\%${`, `\%!${`). Every other backslash
  is literal payload text.

## Operators and punctuation

```text
=>   ->   =   ==   !=   <   <=   >   >=   :=
::   +   -   *   /   @   @!   ?   ?N
(   )   [   ]   {   }
:   ,   .   |   ;
```

Multi-character operators are matched greedily.

- **`->`** is the **function-type and return-type arrow**: `int -> text`,
  `def f(x: int) -> text = …`, `fn(x: int) -> text => …`.
- **`=>`** is the **branch and lambda-body arrow**: it separates a condition,
  pattern, or lambda head from its body.
- **`==`** is equality and **`!=`** inequality.
- **`=`** is never a comparison: it separates a binder, named argument, or
  field from its value (`let x = …`, `f(name = …)`, `R(field = …)`).
- **`:=`** is destructive assignment.
- **`@`** and **`@!`** introduce [attributes](#attributes).
- **`?`** and **`?N`** are the [placeholders](#operator-names) of partial
  application.

**`::`** is one token, distinct from two `:`. It has three roles:

| Written | Role |
| ------- | ---- |
| after a tightly written route or chain segment | [qualifier-chain](#qualifier-chains) separator |
| after a complete callee and directly followed by `[` | type-argument introducer: `callee::[Type]`, `callee::[Type](args)` |
| after a complete callee and directly followed by `{`, outside a module header | explicit-evidence introducer: `callee::{entry, …}` |

**`[`** opens a loop bound, an index, or an array literal, by what precedes
it:

- **After `do`.** A `[` that follows `do` — with or without intervening
  whitespace (`do[n]` and `do [n]` are equivalent) — opens the loop bound
  `[expr]`, never an array literal. A `do` body therefore cannot itself
  *begin* with a bare array literal; parenthesize it
  (`do ([item1, item2]) until …`).
- **Adjacent to an expression.** Elsewhere, a `[` adjacent to an
  expression-ending token starts indexing.
- **After whitespace.** Whitespace keeps the bracket an array literal, so
  `xs[0]` indexes while `f [0]` is the single-argument call sugar `f([0])`.

## Attributes

`@` introduces an **attribute** on a declaration — `@name`, or `@name(args)`
with an ordinary call argument list. `@` is a delimiter, so the attribute name
is a separate identifier token and may be hyphenated (`@arg-pos`).

Several attributes may be written in a row. A declaration, a field, and a
parameter take their attributes on the line above or in front of them on the
same line. An enum member takes its attributes after its `|`; its name and
further attributes may continue on indented lines below, with its fields
indented further:

```agl
@doc("Formats one entry.")
def label(@arg-pos count: int, @arg-named key: text) -> text = "%{key}: %{count}"

record Entry
  @arg-named
  label: text
  @arg-named count: int

enum Shape
  | @doc("A rectangle.")
    @arg-pos
    Rect
      width: int
      height: int
  | Empty
```

`@!` introduces an **inner attribute**: `@!name`, or `@!name(args)`, with `!`
directly after the `@`. Unlike a prefix attribute it is a complete item that
ends at the item separator (a newline or `;`): it attaches to the enclosing module or scope region, not to
what follows.

```agl
@!doc("Shared helpers.")
@!allow("tab-indentation")

scope internal
  @!doc("Not for direct use.")
end internal
```

Placement, catalog, and arguments: [Attributes](attributes.md).

## Operator precedence

From loosest to tightest binding. Infix operators carry an integer
**priority** (larger binds tighter); the levels without one bind tighter than
every infix operator:

| Priority | Operators | Associativity |
| -------- | --------- | ------------- |
| 10 | `or` | left |
| 20 | `and` | left |
| 25 | `not` (prefix) | — |
| 30 | `==` `!=` `<` `<=` `>` `>=` `in` | **non-associative** |
| 40 | `+` `-` | left |
| 50 | `*` `/` | left |
| | `is`, `is not` | non-chaining |
| | `as`, `as?` (casts) | left |
| | `-` (unary prefix) | — |
| | function application `f x` | **non-chaining** |
| | `.name`, `[index]`, `(args)`, `::[T]`, `::{d}` (postfix) | left |
| | atoms: literals, names, `( expr )`, `(op)` operator values, `()`, templates, `break`, `continue` | — |

[User-defined operators](#user-defined-operators) take any integer priority
and interleave with the numbered rows. The prelude's operators:

- `++` is infixr at `+`'s priority, so `"a" ++ b == c` is `("a" ++ b) == c`
  and `++` does not mix with `+`/`-` unparenthesized;
- `|>` (infixl 5) and `<|` (infixr 4) bind looser than `or`;
- `>>` (infixl) and `<<` (infixr) sit at 60.

`to`, `downto`, and `step` appear only in a `for` clause
([Control flow](control-flow.md)).

How the levels group:

- **`not`** takes as its operand everything that binds at priority 25 or
  tighter: `not a == b` is `not (a == b)`, while `not a and b` is
  `(not a) and b`.
- **Comparisons** do not chain: `x == y == z`, `1 < 2 < 3`, and `a <= b != c`
  are static errors, while a parenthesized comparison is an ordinary operand
  (`(a == b) == c`).
- **Mixed associativity.** Operators at one priority cannot mix left and right
  associativity in a chain; parenthesize one side.
- **`is`** binds tighter than every infix operator and looser than a cast:
  `a == e is X` is `a == (e is X)`, and `x as T is P` is `(x as T) is P`. Its
  right side is a constructor name, so it does not chain.
- **Casts** are left-associative (`x as json as text` is
  `(x as json) as text`) and bind looser than unary minus (`-x as json` is
  `(-x) as json`); see [Casts](expressions.md#casts-as-and-as).
- **Application** is the single-argument call sugar (`print x`, `ask "…"`,
  `f val`). It binds tighter than every binary operator: `print x + 1` is
  `(print x) + 1`. It does not chain — `f g x` is a parse error — but a postfix
  call can be the argument, so `f g(x)` is `f(g(x))`. A `-` or `(` after the
  callee is not an argument: `f -1` is subtraction and `f (x)` a parenthesized
  call. Neither is a `not` expression: `print not ready` is a parse error, and
  the negation takes the call's parentheses, `print(not ready)`.
- **Operator names as values.** An operator name after an expression is read
  as an infix operator, so an operator-name value used as an argument is
  parenthesized: `print(>>)`, not `print >>`. A built-in symbolic operator is
  a value only in parentheses of its own, such as `(+)`; see
  [Operators as function values](expressions.md#operators-as-function-values).

Looser than the whole table:

- **`with`**, the record-update operator, binds looser than every level in
  the table, on both sides; see
  [Record update](expressions.md#record-update).
- **`case` and `if`** expressions are looser still, and some positions require
  them in parentheses
  ([Parenthesizing `if` and `case`](control-flow.md#parenthesizing-if-and-case)).

### User-defined operators

The prelude's text concatenation `++` (`+` is numeric only) and the standard
library's other operators are ordinary user-declarable infix operators. An
`infixl` or `infixr` declaration gives an operator name its associativity and
priority, beside the function that implements it:

```agl
infixl <+> at 45
infixr <<< at prio <+> + 1

def <+>(a: int, b: int) -> int = a * 10 + b

def <<<(a: int, b: int) -> int = a - b

program def main() -> unit =
  print (1 <+> 2 <+> 3)    # (1 <+> 2) <+> 3 = 123
  print (9 <<< 5 <<< 2)    # 9 <<< (5 <<< 2) = 6
  print (1 <+> 9 <<< 5)    # 1 <+> (9 <<< 5) = 14
```

- **Priority.** A priority is a literal integer (`at 45`) or relative to
  another operator (`at prio Y + n`, `at prio Y - n`); an omitted priority is
  40. `Y` is looked up at the module root like any operator name, the module's
  own infix declarations first, in any order; it may be a built-in operator.
  Relative priorities may not form a cycle.
- **Placement.** Infix declarations stand at the module root only. A built-in
  operator's fixity cannot be redeclared.
- **Lookup.** An operator in a chain is a name: it is looked up at its site
  exactly like a function of that name — lexical bindings first, then the
  scope steps, own declarations before imports, two distinct imported
  declarations ambiguous — and reached through the same imports, `use`
  declarations, re-exports, renames, and aliases. A use is a call of the
  selected declaration with the two operands.
- **Fixity.** Its fixity is the one the selected declaration's module declares
  for that name. An `infixl`/`infixr` declaration applies to the module's own
  declarations of the name, at any scope path, and to its `let`/`var` binders
  of the name; it is never exported on its own. A fixity declaration for a
  name the module does not declare is an error, as is an operator use that
  selects a declaration whose module declares no fixity for it.
- **REPL.** In the REPL the session is one module: an operator's definition
  comes in the same entry as its fixity declaration or an earlier one.
