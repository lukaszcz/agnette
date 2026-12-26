# Types

[← Index](index.md)

AgL is statically typed with nominal user types, a small set of built-ins,
and directed implicit coercions. The full program is scope-resolved and
type-checked before any expression executes; checking stops at the first
error, and a program with a static error never runs.

```agl
record Issue
  title: text
  severity: int

enum Review
  | Pass
  | Fail(issues: array[Issue])

type Reviews = dict[text, Review]

program def main() -> unit =
  let reviews: Reviews = {"parser": Pass, "lexer": Fail([Issue("Missing tests", 3)])}
  let wire = reviews as json
  print(wire as Reviews == reviews)   # true
```

The page covers, in order:

- the [built-in types](#built-in-types), and which types count as
  [data](#data-and-non-data-types);
- the declared types — [records](#record-types), [enums](#enum-types) and
  [aliases](#type-aliases) — with their [recursion](#recursive-types) and
  [identity](#module-and-scope-qualified-type-identity) rules (exceptions are
  declared types too: [Exceptions](exceptions.md));
- how types relate: [assignability](#assignability-and-coercion),
  [casts](#casts-and-convertibility) and [equality](#values-and-equality);
- two special-purpose topics: [builtin declarations](#builtin-type-declarations)
  and [redeclaration in the REPL](#repl-type-redeclaration).

## Built-in types

| Type | Values |
| ---- | ------ |
| [`unit`](#unit) | the single value `()` |
| [`text`](#text) | immutable Unicode text |
| [`int`, `decimal`](#numbers-int-and-decimal) | exact integers and exact decimals |
| [`bool`](#bool) | `true` and `false` |
| [`json`](#json) | any JSON-shaped value, `null` included |
| [`array[T]`, `dict[K, V]`](#arrayt-and-dictk-v) | mutable homogeneous containers |
| [`() -> B`, `A -> B`, `(A, B, …) -> C`](#function-types) | functions |

A **type expression** is one of:

- a built-in type or a function type;
- a name — a user type, an alias, or, inside a generic declaration, one of its
  type parameters — optionally preceded by a
  [qualifier chain](lexical-structure.md#qualifier-chains) (`mylib::Point`,
  `Geometry::Point`);
- an **applied type**, a name applied to type arguments, which instantiates a
  generic declaration: `Box[int]`, `Outcome[int, text]`, `Box[Box[int]]`,
  `mylib::Box[int]`. `array[T]` and `dict[K, V]` are the same form.

Type arguments are invariant. See [Generics](generics.md) for type parameters,
inference, and invariance, and [Grammar](grammar.md#type-expressions) for the
complete syntax.

There are no union types, no string-literal types, and no optional/nullable
types; model alternatives and optionality with enums.

### `unit`

`unit` is the type of expressions that exist only for their side effect. Its
only value is `()`, which is also the empty argument list of a zero-argument
call — the two are syntactically unified. `print(…)`, `:=`, an `if` without
`else`, and loops have type `unit`.

```agl
program def main() -> unit =
  let _: unit = print "hello"
```

`unit` is a [non-data type](#data-and-non-data-types): it has no JSON encoding
and cannot be stored in a `json` slot. It renders as `()`. In the REPL, an
entry of type `unit` echoes nothing by default
([`agm repl` evaluation notes](../../commands/agl.md#evaluation-notes)).

### `text`

An immutable sequence of Unicode scalar values.

- **Valid Unicode only.** A surrogate code point (U+D800–U+DFFF) never appears
  in a `text` value: every source of `text` from outside the program —
  literals, parsed values, decoded bytes, host input — rejects input that is
  not valid Unicode.
- **Indexing.** `s[i]` returns the scalar value at an integer index as `text`;
  negative indexes count from the end, and an out-of-range index raises
  `IndexError`. Text cannot be changed through indexed assignment.
- **Methods.** Text methods come from the standard library and may also be
  declared by user modules ([Builtin-type methods](#builtin-type-methods)).
- **Agent results.** Untyped `ask` results default to `text` ([Agent
  calls](agent-calls.md)).

### Numbers: `int` and `decimal`

There is **no binary floating-point type**.

- `int` — an arbitrary-precision integer. An integer of any length, written or
  decoded, is an exact `int`.
- `decimal` — an exact decimal number. Literals with a fractional part, such
  as `1.5`, are `decimal`.

**The decimal context.** `decimal` arithmetic uses a fixed context that is part
of the language and does not vary by host: 28 significant digits,
round-half-even, and an adjusted exponent bounded by ±999999, with subnormal
values reaching below it. A `decimal` value is always finite and within this
range. Range is checked, not precision: a value with more than 28 significant
digits is created and kept exactly. An out-of-range decimal literal is a
compile-time error.

**Decoding boundaries.** Every decoding boundary — JSON or TOML text, an agent
or HTTP response, a host-supplied program argument, an extern return value —
rejects a non-finite number with that boundary's own error, and rejects an
out-of-range one for a `decimal` target, so a `decimal` can never arise out of
range. A `json` value may hold a number of any finite magnitude, but not one no
`decimal` can hold at all (such as `1e99999999999999999999`).

**Arithmetic.** A `decimal` operator (`+ - *` or `/`) rounds its result to 28
significant digits; unary `-` is exact, including in a constant expression.

- A result that underflows may lose precision or become zero.
- A result that overflows, or is otherwise invalid (such as division by zero),
  raises the catchable `ArithmeticError`
  ([Exceptions](exceptions.md#arithmeticerror)), labelled with the operator.
- Converting an out-of-range `int` to `decimal` — `as decimal`, or the implicit
  widening of a mixed-operand operator, a `dict` key, a call argument, or
  another `decimal`-typed context — raises the same way, labelled with the
  operator or `as decimal`; `as? decimal` yields `None` instead.

**Comparison.** Comparing an `int` with a `decimal` never widens:
`== != < <= > >=` and `in` compare the two exact values whatever the `int`'s
magnitude, so they never raise
(`10.pow(30) + 1 == 1000000000000000000000000000001.0` is true). An `int`
outside the range is never `in` a `dict` with `decimal` keys.

**The JSON wire.** Both kinds are plain JSON numbers, parsed and emitted
exactly.

- **Reading.** A number written without a fraction or exponent reads as an
  `int`; any other reads as a `decimal`.
- **A target of the other kind.** The number converts as the cast would: an
  `int` widens, and a `decimal` narrows to `int` only when integral
  ([`decimal as int` integrality](#decimal-as-int-integrality)), so `2.0`
  fills an `int` target and `2.5` does not.
- **Trailing zeros.** A `decimal` or `json` target keeps the exact value,
  trailing zeros included, and its JSON encoding shows them — except for a
  number whose coefficient digits plus exponent magnitude exceed 10,000, which
  is encoded in scientific notation without trailing zeros.

### `bool`

`true` or `false`. Booleans never coerce to or from numbers.

### `json`

`json` holds any *JSON-shaped* value: `null`, booleans, numbers, text, and
arrays/dictionaries of JSON-shaped values. The literal `null` has type `json`.
Records, enums, exceptions, and functions are **not** JSON-shaped.

`null` is not assignable to `text`, `int`, `decimal`, `bool`, records, or
enums. Use an enum for optionality — the standard library's `Option[T]` is the
general form of this shape:

```agl
enum MaybeText
  | Missing
  | Present(value: text)
```

### `array[T]` and `dict[K, V]`

Homogeneous containers, and **mutable reference values**: binding, assignment,
passing as an argument, and storing in a field never copy an array or dict —
every alias shares the same underlying object. Elements are read with indexing
(`xs[0]`, `metadata["key"]`) and updated in place with indexed `:=` ([Bindings
and scope](bindings-and-scope.md#destructive-assignment)). There is no `len`
operator.

**Dict keys.** `dict[K, V]` admits any key type `K`, even a non-hashable one
such as `array[int]`. Only a *hashing operation* requires `K` to be `Hashable`
([Constraint blocks](generics.md#constraint-blocks)):

- **Hashing operations:** a non-empty dict literal `{k: v, …}`, indexing
  (`d[k]`), indexed assignment (`d[k] := v`), and `k in d`.
- **Not hashing operations:** the type itself, empty `{}`, `for`, rendering,
  and `copy`/`shallow-copy`.

`==` needs `Eq` on the whole dict type. A dict with a `Hashable` key encodes to
JSON in its key's form, and decodes back when the key is also decodable
([Dict wire forms](#dict-wire-forms)). Standard-library dict methods follow the
same split.

**Crossing the FFI.** Arrays, dicts, and records with a `var` field cross the
[FFI](ffi.md) as live views; other values cross as independent values. Use
`copy`, `shallow-copy`, or `as json` for a boundary snapshot.

### Builtin-type methods

`array[T]`, `dict[K, V]`, `text`, `json`, `int`, `decimal`, and `bool` can
have methods declared by any module ([Methods](functions.md#methods)); the
prelude makes the standard library's visible ([Prelude](modules.md#prelude)).

### Cycles

Because arrays, dicts, and `var` record fields are mutable references, a value
can come to contain itself — a genuine reference cycle:

```agl
record Node
  children: array[Node]

program def main() -> unit =
  let xs: array[Node] = [Node(children = [])]
  let n = Node(children = xs)
  xs[0] := n
```

A `var` field can close a cycle directly:

```agl
enum Link
  | End
  | Cell(var next: Link)
```

`End` makes this recursive declaration inhabited; a `Cell` may first point at
`End` and later receive itself with `cell.next := cell`.

A walk over a value meets a cycle when it re-enters a value already on its own
path. A **shared** (diamond) structure — the same value reachable twice, but
never from itself — is not a cycle.

- **These raise** the catchable `CyclicValueError`
  ([Exceptions](exceptions.md#cyclicvalueerror)) on a cycle: rendering
  (`print`, `render`, interpolation, REPL echo), `as text`, `as json`, and
  rendering a cyclic live view in an extern companion. `as?` yields `None`
  instead.
- **These traverse a cycle without raising:** `copy` (see [Copying
  values](#copying-values)); `==`, which treats a pair already being compared
  as equal and so terminates co-inductively; and trace logging, which records a
  placeholder ([Tracing](host-environment.md#tracing)).

### Copying values

Because binding is by reference, an independent value must be requested
explicitly with the prelude functions `copy` and `shallow-copy`. Both are
generic and identity-typed (`T -> T`), accept an explicit type argument
(`copy::[decimal](5)`), and are first-class values once an expected type or
type argument fixes `T`:

```agl
program def main() -> unit =
  let clone: array[int] -> array[int] = copy
  let clone-level = shallow-copy::[array[int]]
```

`shallow-copy` rebuilds exactly **one** level: a new array, dict, record,
enum, or exception holding the *same* element or field references. Replacing
the copy's top-level contents — including a `var` field — does not affect the
original, but a container reached through the copy is shared with the
original. Every other value (`int`, `decimal`, `bool`, `text`, `json`, `unit`,
a function) is returned as-is. `shallow-copy` never recurses and never raises.

```agl
program def main() -> unit =
  let inner = [1, 2]
  let outer = [inner]
  let copied = shallow-copy(outer)
  copied[0][0] := 9
  print(outer)   # [[9, 2]]
```

`copy` is deep: every array, dict, record, enum, and exception reachable from
the value is rebuilt, and a `json` leaf is copied. Function values are
returned as-is, so a container reachable only through a closure stays shared.
**Sharing is preserved**: two slots pointing at one array before the copy
point at one new array after it. `copy` is the one deep walk that completes on
a cyclic value: it produces an isomorphic, independent cycle (which still
raises `CyclicValueError` when rendered).

```agl
program def main() -> unit =
  let shared = [1]
  let pair = [shared, shared]
  let copied = copy(pair)
  copied[0][0] := 9
  print(pair)     # [[1], [1]]
  print(copied)   # [[9], [9]]
```

### Function types

A function value has a positional function type. The parameters appear as a
type or a parenthesized comma-separated list of types; `->` separates them
from the result type. A single parameter may omit parentheses, and chained
arrows associate to the right:

<!-- agl-check: fragment -->
```agl
let f: int -> text = classify        # one param, text result
let g: (int, int) -> int = add       # two params, int result
let h: () -> bool = fn() => true     # zero params
let k: int -> text -> bool = chain   # int -> (text -> bool)
```

Function type assignability is by **exact structural match** — same parameter
count, parameter types in order, and result type; no variance applies. Named
and defaulted arguments belong to declared names (`def`s and built-ins), not to
function value types.

Function values are capability handles, [not data](#data-and-non-data-types):
they render as an opaque handle such as `<function: int -> int>`, but have no
JSON encoding and no equality. See [Functions](functions.md).

## Data and non-data types

A **non-data** type is one of:

- `unit`;
- a [function type](#function-types);
- a [trait type](#trait-types);
- an [opaque record](#opaque-records);
- an array, dict, record, enum, or exception type that contains one of these at
  any depth — for an exception, in a field of its own, of an ancestor, or of a
  descendant, since a base-typed value may hold a descendant.

Every other type is a **data** type. A non-data value is bound, stored, passed,
returned, and rendered like any other, but:

- it has **no equality** ([Values and equality](#values-and-equality));
- it has **no JSON encoding**: `as json` is a static error ([Convertibility to
  `json`](#convertibility-to-json));
- it **cannot be decoded from `json`** or used as an `ask` or `exec` output
  type. `unit` itself is accepted as an `ask` or `exec` result type
  ([Agent calls](agent-calls.md), [Shell execution](shell-execution.md));
- it can be read from `text` by `parse` or a cast only if its type has its own
  [`Parse`](traits.md#parse) instance. An instance for a contained type does
  not itself make the containing non-data type parseable. `parse` also reads
  `unit`, though a cast to `unit` is a static error.

Two related rules:

- **`as text`** rejects a source that is itself `unit`, a function, or a trait
  value. `print`, interpolation, and `as text` on a value that contains one
  render it ([Conversion matrix](#conversion-matrix)).
- **A type parameter** is data only as far as its constraints say: `Eq` or
  `Hashable` gives it equality, `Decodable` makes it a decoding target, and
  nothing lets it convert to `json`
  ([Constraint blocks](generics.md#constraint-blocks)).

## Library types named by the language

The standard library declares these types and the language's own constructs
use them. The prelude ([Modules](modules.md#prelude)) makes them available
without an import.

### `Option` and `Optional`

`Option[T]` is `Some(value)` or `None`. `as?` yields one, and a possibly absent
value has this type, since ordinary types are not nullable.

`Optional[T]` is `Option[T]`'s `Some` and `None` members plus `Default`, for
host parameters that distinguish a value, explicit absence, and the host's
default ([Program arguments](host-environment.md#program-arguments)).

`Optional` [references](#referenced-members) the two members `Option` declares,
so a receiver typed by a shared member (`Option::Some[T]`, `Option::None`) sees
both enums' methods. Where both have a method of one name, `Option`'s wins as
the declaring enum's: `Some(1).map(f)` is `Option::map`. Annotate the value
`Optional[int]` to select `Optional::map`.

### `ShellResult`

The record `shell` returns, with the command's `stdout`, `exit-code`, and
`stderr` ([Shell execution](shell-execution.md#shell-the-whole-outcome)).

### `Agent`

A builtin enum of agent backends whose members are records: `AgentPi` (the
default), `AgentClaude`, `AgentCodex`, and `AgentCommand`. Its `ask` and
`ask-request` methods select the receiver agent ([Agent
calls](agent-calls.md)).

### `AgentRequest`

The first-attempt request `ask-request` builds without dispatching: the agent,
the prompt, the output contract the call selects, the attempt number and
previous error, metadata, and the sandbox
([`ask-request`](agent-calls.md#ask-request-the-request-builder)).

### `Session`

An [opaque record](#opaque-records) standing for a continuing agent
conversation ([Sessions](agent-calls.md#sessions)); the host creates its values.

### `Sandbox`

`Sandbox` is a builtin record naming a sandboxed run's resource limits
([Shell execution](shell-execution.md)). Every field has a default, so the
bare `Sandbox`, `Sandbox()`, and a partial call such as
`Sandbox(memory = Some("8G"))` are all valid constructions ([Fieldless and
all-defaulted constructor
references](expressions.md#fieldless-and-all-defaulted-constructor-references)).

### `AgentSandbox`

`AgentSandbox` is a builtin enum selecting a sandboxing mode: `Disabled`,
`Native`, or a referenced `Sandbox` record ([Enum types](#enum-types)). Because
the third member references `Sandbox` rather than declaring its own record, a
`Sandbox` value widens into an `AgentSandbox` slot with no rewrapping, and
`is`/`case` reach it under its own name (`Sandbox`, not
`AgentSandbox::Sandbox`). See [Engine
settings](host-environment.md#engine-settings) for
`std/config::sandbox`.

## Record types

A `record` declares a nominal product type, its fields in an indented block,
one per line:

```agl
record Issue
  title: text
  var severity: int
  description: text

program def main() -> unit =
  let positional = Issue("Missing tests", 3, "No failure-path tests exist.")
  let named = Issue(
    title = "Missing tests",
    severity = 3,
    description = "No failure-path tests exist."
  )
  named.severity := 1
  print(positional == named)   # false
```

- **Defaults.** A field without `= <constant expr>` is required; a field with
  one is optional, and a construction that omits it uses the default. A
  default is a [folded position](bindings-and-scope.md#folded-positions): it
  reads no `var`, and an `@param let` it reads contributes its declared
  initializer, whatever value the host supplies. It is not constant if it
  depends on the [`Show`](traits.md#show) of a type parameter, as building a
  trait value whose [default bodies](traits.md#default-bodies) render `T` does.
- **`var` fields.** A field marked `var` is a mutable reference slot:
  `receiver.field := value` updates the shared record in place, so every alias
  observes it. `var` is valid on records and enum-member records, not
  exceptions, and affects assignment only. `with`
  ([Record update](expressions.md#record-update)) always builds a new shallow
  value instead.
- **Fieldless records.** A fieldless record omits the body (`record Token`) or
  writes `record Token()`. Its bare reference constructs a value, as does that
  of a record whose every field has a default ([Fieldless and all-defaulted
  constructor
  references](expressions.md#fieldless-and-all-defaulted-constructor-references)).
- **Inline form.** A parenthesized field list is equivalent to the block:
  `record Point(x: int, y: int)`.

Two record types with identical fields are still distinct types, as are
same-named records from different modules or scopes ([Module- and
scope-qualified type identity](#module-and-scope-qualified-type-identity)). A
record may be generic ([Generics](generics.md)). Records, enums, and exceptions
may have [methods](functions.md#methods).

### Field zones

A field's **zone** says how a construction may supply it. A
[zone attribute](attributes.md#zone-attributes) selects it:

| Zone | Attribute | Supplied |
| ---- | --------- | -------- |
| positional-only | `@arg-pos` | positionally |
| standard | `@arg-std` | positionally or as `field = value` |
| named-only | `@arg-named` | as `field = value` |

- **Default.** Record fields, inline enum-member fields, and an exception's own
  fields are standard by default, whatever their number. An exception's
  inherited `message` field is named-only ([Exceptions](exceptions.md)).
- **Placement.** In front of a field (on its line or the line above), a zone
  attribute zones that field; in front of the declaration, every field that
  carries none of its own.
- **Order.** Fields are listed in zone order — positional-only, then standard,
  then named-only; a field after one from a later zone is a static error.

```agl
record Pair[T1, T2]      # both fields standard
  fst: T1
  snd: T2

record Span              # first positional-only, last standard
  @arg-pos first: int
  last: int

@arg-named
record Labelled          # both fields named-only
  id: int
  label: text

record Mixed
  id: int
  @arg-named
  value: int
  @arg-named label: text

program def main() -> unit =
  let p = Pair(1, snd = "b")     # first positional, second named
  let s = Span(0, last = 4)      # Span(first = 0, last = 4) is an error
  let l = Labelled(id = 1, label = "x")
  let m = Mixed(7, value = 2, label = "y")
  print(s.last - s.first + p.fst + l.id + m.value)
```

A parenthesized field list takes the same attributes:
`record Span(@arg-pos first: int, last: int)`. Rendering follows the same zones
([Uniform rendering rules](strings-and-interpolation.md#uniform-rendering-rules)).

### Opaque records

A record prefixed with [`@opaque`](attributes.md#opaque) declares a handle type
whose values are created outside the program — by a Python companion
([Python FFI](ffi.md#opaque-values)) or the host — and never by source. It may
be generic, and a type parameter need not appear in a field.

```agl
@opaque
record Handle[T]
  id: int
  label: text

def label-of[T](h: Handle[T]) -> text = h.label
```

The value may be stored, passed, and returned like any other, and its fields
read. Otherwise:

- **Read-only fields.** A `var` field is a static error.
- **No construction in source.** Source cannot construct it, in any form, or
  derive one with `with`.
- **Non-data.** An opaque record is a
  [non-data type](#data-and-non-data-types): it has no equality or `json`
  conversion and cannot be an `ask` or `exec` output type. Its own `Parse`
  instance permits `parse` and casts from `text`, including `as?`, but not
  casts from `json`. A type containing an opaque record at any depth is
  non-data as well and needs its own `Parse` instance to be read from text.

## Enum types

An `enum` declares a closed nominal union of record types. A value of an enum
is one of its member-record values; constructing a member does not wrap or
retag the record.

```agl
enum Outcome
  | Ok(value: int)
  | Err(reason: text, fatal: bool)

let ok = Outcome::Ok(42)
let ok2 = Outcome::Ok(value = 42)
let err = Outcome::Err("bad", false)
let named-err = Outcome::Err(reason = "bad", fatal = false)
```

A member is written in one of two ways, and the spelling decides what it is:

```agl
record Saved
  id: int

record Box[T]
  value: T

enum Stored[T] = ::Saved | ::Box[T] | Fresh(value: T)
```

| | [Inline member](#inline-members) | [Referenced member](#referenced-members) |
| --- | --- | --- |
| Written as | a bare name, with or without fields: `Fresh(value: T)` | a qualified path: `::Saved`, `::Box[T]`, `lib::Saved` |
| Its record | a new record, declared in the enum's scope | an existing record, which keeps its own type and path |
| Path through the enum | `Stored::Fresh` | none: `Stored::Saved` does not exist |
| Bare name (`Fresh`, `Saved`) | [injected](#member-names-and-scope) | [injected](#member-names-and-scope) |

A bare name always declares. `enum Stored = Saved | Fresh` declares a new
fieldless `Stored::Saved`, even where a record `Saved` is visible; `::Saved`
references the module's own record ([Self-reference](#self-reference-typename)).

### Inline members

A bare member name declares a new record in the enum's scope, fieldless or with
fields. Member fields follow the record rules — standard by default,
positionally or by name — and accept defaults, `var`, and zone attributes
(`| @arg-named Values(var a: int, b: int)` makes every field named-only). They
may also be written in an indented block under the member, one per line, with
attributes on the line above a field. One enum may mix both forms, though by
convention it uses one:

```agl
enum VerifyResult
  | Verified
  | Completed
      @doc("absolute file path of the next unblocked task")
      next-task-file: path
  | Rejected
      reason: text
  | Blocked
      reason: text
      recoverable: bool = false
```

**Type parameters.** An inline member captures exactly the enum type parameters
its fields use, including alias arguments, in declaration order: `Tree[T]::Leaf`
is fieldless and non-generic, while `Tree[T]::Node(value: T)` captures `T`. A member type may be
selected from an applied owner, `Reply[text]::Answer`, which is already
concrete and takes no further type arguments; `Reply::Answer[text]` applies the
member directly.

### Referenced members

A qualified member spelling **references** an existing record instead of
declaring one, as `::Saved` and `::Box[T]` do in `Stored` above.

- A reference must name a record, possibly through a type alias; the member is
  the record itself.
- The reference may apply the enum's type parameters (`::Box[T]`).
- Referencing a record does not re-export it: the record is reached at its own
  path, not through the enum.

### Member names and scope

- **Distinct members.** An enum may not name one member declaration twice, even
  at different type arguments, and its members' terminal names — the last
  segment of each member's path — must be distinct.
- **Scope.** The enum's scope contains only its inline members:
  `Stored::Fresh` exists, `Stored::Saved` does not.
- **Bare names.** Every member's terminal name is also injected as a bare
  constructor and pattern candidate wherever the enum is reached
  ([Injected enum members](scopes.md#injected-enum-members)).

### Member types

Each member is a record type usable in any type position, such as
`array[Stored::Fresh]`; a referenced member keeps its own type and path. Member
records support construction, field access, methods, `with`, casts, and
standalone JSON decoding like other records.

- **Methods.** A member's methods include those of every enum that declares or
  references it, widening the receiver to that enum when one is selected; the
  declaring enum's method wins over a same-named one of a referencing enum
  ([Methods](functions.md#methods)).
- **Widening.** A member value widens to an enum only in a known enum-typed
  slot ([Assignability and coercion](#assignability-and-coercion)), so its
  inferred type is the member record type; `with` applies while it has that
  type.

```agl
enum Review
  | Pass
  | Fail(issues: array[text])

program def main() -> unit =
  let failed = Fail(["no tests"])         # Review::Fail
  let amended = failed with issues = []   # still Review::Fail
  let review: Review = amended            # widens in the Review-typed slot
  print review
```

Enums are the intended model for agent outcomes. Their JSON wire shape (a
member tag string, or a `"$case"`-tagged object) is described under [Nominal
types `as json`](#nominal-types-as-json-structural-encoding); construction in
[Expressions](expressions.md#enum-member-construction), and destructuring in
[Pattern matching](pattern-matching.md).

## Trait types

A [trait](traits.md#trait-types) applied to its type arguments (`Show[int]`) is
a type in any type position. It is a [non-data](#data-and-non-data-types)
handle: never `Eq`, `Hashable` or `Decodable`, and not matchable, testable,
updatable, castable or comparable.

## Recursive types

A record, enum, or exception may reference its own type, directly or through
other declarations, in its fields or enum-member fields — within one module or
across any number of imported modules:

```agl
enum Tree
  | Leaf
  | Node(value: int, left: Tree, right: Tree)

record Category
  name: text
  subcategories: array[Category]

exception Retryable extends Exception
  causes: array[Retryable]
```

### Inhabitation

Recursion is legal only when a finite value can be built — the type must be
**inhabited**. The chain is broken by:

- an enum member that needs no value of the same (or a mutually recursive)
  type — a **base case**, such as `Leaf`;
- an `array[T]`/`dict[K, V]` field, since the empty container is always a
  value, as with `Category.subcategories`.

A declaration with no such escape has no finite value and is rejected where it
is declared:

- a record or exception with a required field that needs a value of the same,
  or a mutually recursive, declaration;
- an enum each of whose members does — including an enum whose only member
  carries itself, and a mutually recursive pair with no base case or container
  field on either side.

<!-- agl-check: error -->
```agl
record Node
  next: Node
# Rejected: every value of 'Node' would be infinite.
```

`Exception`, which is not constructible itself, is inhabited through its
constructible descendants.

An inline enum member is a record of its own, so the rule applies to each
member: a base-case sibling does not rescue a member that requires itself:

<!-- agl-check: error -->
```agl
enum Chain
  | Link(next: Chain::Link)
  | End
# Rejected: every value of 'Chain::Link' would be infinite, although 'Chain'
# itself has the base case 'End'.
```

A generic declaration applied to an instance of itself, such as
`Box[Box[int]]`, is not recursion: it is inhabited according to its arguments.
For recursion at a different type argument, see [Recursive generic
types](generics.md#recursive-generic-types).

### Recursive aliases are not allowed

A `type` alias may not be recursive, directly or through another alias: an
alias has no nominal identity to anchor a cycle, so recursion must pass
through a `record`, `enum`, or `exception`.

## Module- and scope-qualified type identity

Every `record`, `enum`, and `exception` declaration introduces its own type,
identified by its **defining module, scope path, and name**. Two same-named
types are distinct when they come from different modules or named scopes,
including a module root and a scope in that module, whatever their structure:

<!-- agl-check: fragment -->
```agl
# In foo.agl
record Point
  x: int
  y: int

# In bar.agl
record Point
  x: int
  y: int

# In entry.agl
import foo
import bar

let p: foo::Point = foo::Point(x = 0, y = 0)
# let q: bar::Point = p   # static error: bar::Point is not foo::Point
```

Because a type is its declaration, not its name, the same path declared twice
in one module — which only the REPL allows — yields two distinct types ([REPL
type redeclaration](#repl-type-redeclaration)).

### Qualified type references

A type in another module or a named scope is spelled with its qualifier in
annotations, cast targets, and constructor expressions. Type arguments follow
the complete name, or a qualifier segment under the [segment type-argument
rule](lexical-structure.md#qualifier-chains):

<!-- agl-check: fragment -->
```agl
import mylib
import mylib as M

let p1: mylib::Point = mylib::origin()
let p2: M::Point = M::origin()
let b: mylib::Box[int] = mylib::Box(value = 2)

scope A
  record Token
end A

let token: A::Token = A::Token()
```

A type position takes only type declarations — records, enums, exceptions,
aliases, and builtin types — looked up by whole path at each [lookup
step](scopes.md#names-and-visibility). A scope region is no type, so an own
`scope Geo` never hides an imported `record Geo`.

### Self-reference: `::TypeName`

`::TypeName` names the **current module's own** type, read from the root,
bypassing every enclosing scope, import, and `use`:

```agl
record Node
  value: int

def make() -> ::Node = Node(value = 0)
```

## Type aliases

`type` declares an alias: a type defined from another, its target.

```agl
enum Review
  | Pass
  | Fail(issues: array[text])

type Status = Review
type Issues = array[text]
type Metadata = dict[text, json]
```

An alias is a type of its own with the values, fields, methods, patterns,
operators, equality, and JSON forms of its target. It differs from the target in
its name, in which types [convert](#conversion-between-aliases) to it, and in
the [trait instances](traits.md#instances) it may have.

- **Resolution.** The target is resolved where the alias is declared, through
  that site's own declarations, imports, and `use` declarations, and means that
  wherever the alias is used. Alias chains resolve transitively.
- **Names.** A type written through an alias is named by the alias wherever a
  type is named: diagnostics, the REPL, function renderings, and the
  `source-type` and `target-type` of errors. `let n: Issues = []` has type
  `Issues`, and `array[Status]` is shown as written. An alias with parameters is
  shown applied to its arguments. JSON Schemas describe the target.
- **Errors.** An alias whose target names no type, or that is part of an alias
  cycle, is an error at its declaration whether or not it is used (a cycle at
  the alias declared first).

### Conversion between aliases

A type is defined along a **chain**: itself, its target, that type's target,
and so on to a type that is not an alias. With `type Name = text`,
`type Branch = Name`, and `type Ref = text`, the chain of `Branch` is `Branch`,
`Name`, `text`.

Two types **convert** when they are equal after expanding every alias and, at
every position, one chain contains the other's type. So `Branch` converts to
and from `Name` and `text`, but `Name` and `Ref`, which are siblings, do not
convert. The rule applies inside containers, function types, and type
arguments: `array[Branch]` converts to `array[text]`, not to `array[Ref]`.
[Trait types](traits.md#trait-types) are exact. Converting does nothing to the
value and never copies it: an `array[text]` bound as an `array[Name]` is the
same array.

- **Widening.** `int` widens to `decimal` through an alias on one side at most:
  with `type Cents = int` and `type Span = decimal`, an `int` is accepted as a
  `Span`, a `Cents` is not. Widening to `json`, an enum, or an exception
  ancestor reads through aliases on both sides, but the type arguments of an
  enum member must convert.
- **Equality and membership.** The operands of `==`, `!=`, and `in` must
  convert or widen, so a `Name` is never compared with a `Ref`.
- **Common types.** Branches, literal elements, and inferred type arguments
  **join** to the closest common ancestor at each position: `[branch, ref]` is
  an `array[text]`, `[branch, name]` an `array[Name]`. The result does not
  depend on the order. Numbers of two differently aliased types, or an `int`
  and an aliased `decimal`, join to `decimal`.
- **Inferred and written.** An argument converts to the parameter type with the
  inferred type arguments written into it: with `type Id[T] = T` and
  `f(a: Id[T], b: T)`, `f(name, name)` is accepted and `f(name, ref)` is not.
- **Order.** The order of arguments, elements, and branches changes neither what
  is accepted nor what is inferred. Aliases flow from a value into the call
  around it, never back: a generic call used as an argument keeps the type, and
  the instances, that its own arguments give it, as if bound by `let`. The
  exception is [trait type](traits.md#trait-types) arguments, which a generic
  call's result does not state. Where a `let` binding is accepted only through a
  common ancestor of two sibling aliases, the inline form may be rejected.
- **Lambdas** whose parameters are not annotated are checked from left to right,
  so their order may matter: for `def both[A](f: unit -> A, g: unit -> A)`,
  `both(fn(u) => 2.5, fn(u) => 1)` is accepted and the swapped call is not.
- **Functions as values.** A function passed as a value takes what the call
  passes in: with `apply(x, f)` calling `f(x)`, `apply(ref, id)` is a `Ref`,
  and `apply(ref, f)` is an error for `f: Name -> Name`. A generic function
  given where `Ref -> Name` is expected converts through their common ancestor,
  as `id::[text]` does.
- **Fixed types.** Type arguments stated by an annotation, an explicit
  `::[…]`, or a method receiver are not raised: `names.push(ref)` is an error
  for `names: array[Name]`, while `refs.concat(texts)` is an `array[Ref]`. An
  expected type also stands for literals, branches, and constructors, whose
  values each convert to it: `[ref]` and `[ref, name]` are errors as an
  `array[Name]`. A function's arguments join first, so `pick(ref, name)`, a
  `text`, is accepted as a `Name`.
- **Operators and methods** return their usual types: `span * 2` is a
  `decimal`, `name ++ "x"` a `text`. A method declared on the target returns
  its declared types.
- **Casts** between siblings are allowed: `ref as Name`.
- **Parameters an alias discards.** A type argument occurring only in an
  alias's arguments is inferred from them like any other: with
  `type Tag[T] = text`, `Tag[Name]` and `Tag[Ref]` fix it at `text`, while
  `Tag[int]` and `Tag[text]` disagree, in either order.
- **Patterns.** A constructor qualified by an applied type, as in
  `Option[Name]::Some(value)` or `is Option[Name]::Some`, or by an alias of
  one, requires type arguments that convert to the scrutinee's.

Conversion is checked one step at a time, so a value passed through the common
ancestor forgets where it came from:

```agl
type Name = text
type Ref = text

program def main() -> unit =
  let ref: Ref = "r"
  let forgotten: text = ref
  let name: Name = forgotten
  print(name)
```

<!-- agl-check: error -->
```agl
type Name = text
type Ref = text

program def main() -> unit =
  let ref: Ref = "r"
  let name: Name = ref
```

### Paths through an alias

A spelling through an alias means what the same spelling through its target,
as written, means at the alias's declaration — in every position: type, value,
constructor, pattern, `is`, `use` target, import and export items, and
`hiding`. With `type Geo = Base`:

- **Paths beneath.** `Geo::Inner` means what `Base::Inner` means at the alias's
  declaration, whether or not `Base` is nameable where `Geo` is read. A reading
  module's own declarations beneath `Base` are not reached through another
  module's `Geo`, and a target spelled with a module route
  (`type Geo = base::Base`) reaches only what that module exports.
- **Anchors.** `::Geo::f` reads only the own module's `Base::f`; the route
  `al::Geo::f` only what module `al` exports beneath `Base`.
- **No declarations beneath.** An alias declares no scope. Declaring beneath a
  name the module declares as an alias — `def Geo::f()`, `let Geo::v = 1`,
  `record Geo::Part`, or `scope Geo` — is an error, whichever comes first;
  declare beneath the target. Beneath an *imported* alias's name, a module's
  own declaration stands at its written path and wins over what the alias
  reaches.
- **Receivers.** `def Geo::m(self)` is an error: a method receiver names its
  type directly ([Methods](functions.md#methods)).
- **One declaration.** Reaching a type directly and through aliases, even
  aliases from different modules, is never an ambiguity; aliases of two
  distinct types still clash.
- **Own aliases are own paths.** A path reached through an alias the module
  declares counts as the module's own: with `type Color = lib2::Color` beside
  `import lib::*` whose `Color` also declares `Red`, `Color::Red` is
  `lib2::Color::Red`; where only the imported type declares `Green`,
  `Color::Green` reaches that one.
- **`is` tests.** An `is` test through an alias tests the declaration it
  denotes; for an exception alias, that includes descendants.

```agl
record Base
  x: int

record Base::Inner
  y: int

type Geo = Base

def Base::m(self) -> int = self.x

scope Base
  def make() -> Geo = Geo(x = 2)
end Base

def Base::twice(self) -> int = self.m() * 2

program def main() -> unit =
  let b = Geo::make()
  let i: Geo::Inner = Base::Inner(y = 3)
  print(b.twice() + i.y + Geo::twice(b))
```

### Constructors through an alias

An alias of a record or exception is also its constructor. The owner-qualified
form `Point::Point(…)` accepts, in either position, the type's name or any
alias on the chain to it. With `type P = Point` and `type Q = P`:

- each of `Q::Q(…)`, `Q::P(…)`, `Q::Point(…)`, `P::P(…)`, and `P(…)` constructs
  a `Point`, in expressions and patterns;
- `P::Other(…)` is an error.

A constructor reached through an alias builds a value of the alias's type: with
`type Q = Point`, `Q(x = 1)` has type `Q`. A member reached through an alias of
an enum has its own type.

A `use` rename names the type too: after `use lib::{Point as R}`, `R::R(…)` is
`lib::Point::Point(…)`.

### Aliases of applied types

An alias of an applied generic names that applied type and fixes its type
arguments. With `type B = Box[int]`:

- **Constructor.** `B::B(value = 1)` is `Box[int]::Box(value = 1)`, and
  `B(value = "s")` or a `B::B(…)` pattern on a `Box[text]` is an error. The
  constructed value has type `B`.
- **Other paths.** Any other path beneath a bare alias segment reads beneath
  the target's head: `B::helper()` for a static `def Box::helper()` is
  `Box::helper()`, while a written application used as a segment
  (`Box[int]::helper()`) stays under the [segment type-argument
  rule](lexical-structure.md#qualifier-chains).
- **Identity.** Aliases of the same applied type are one declaration; `B` and
  the generic `Box` are distinct, so `hiding Box` leaves `B`.

Two rules cover aliases with type parameters of their own:

- **Renaming or applying.** Whether an alias renames a declaration or applies
  one is decided after expanding every alias in it: with `type Id[T] = T`,
  `type IB = Id[Base]` renames `Base`, and an alias that passes a parameter
  through (`Id`) reaches nothing beneath its bare name.
- **Constructor inference.** A parameterized alias constructor infers only the
  parameters its target mentions; an explicit application still supplies every
  declared one. With `type Tagged[X] = Point`, both calls below construct a
  `Point`: `Tagged(x = 1)` has type `Point`, since nothing supplies `X`, and
  `Tagged::[int](x = 1)` has type `Tagged[int]`.

### Aliases of enums

An alias of an enum owns the enum's members too. With
`enum Reply[T] = Silent | Answer(value: T)`, `type Texts = Reply[text]`, and
`type Rows[A] = Reply[array[A]]`:

- `Texts::Answer` is `Reply[text]::Answer` in types, constructors, patterns,
  and `is` tests, and carries the alias's type arguments:
  `Texts::Answer(value = 1)` is an error.
- A parameterized alias names a member type only once applied
  (`Rows[int]::Answer`). An unapplied `Rows::Answer` in a constructor,
  pattern, or `is` test infers `A`: `Rows::Answer(value = ["a"])` constructs a
  `Reply[array[text]]::Answer`, while `Rows::Answer(value = 1)` and a
  `Rows::Answer` test on a `Reply[int]` are errors.
- A bare member name the alias injects — through an import item naming the
  alias, the module's own alias, or `use Texts::*` — is the *generic* member,
  whose type arguments inference fixes as for any constructor: with only
  `Texts` imported, bare `Answer(value = 1)` constructs a `Reply[int]` member.
  Every route to one member is one candidate, so importing both `Reply` and
  `Texts` leaves bare `Silent` unambiguous.

### Aliases of structural and builtin types

- **Structural types.** An alias of a structural type (`type F = int -> bool`)
  reaches no paths; two aliases of the same structural type are one
  declaration for name resolution, and siblings for
  [conversion](#conversion-between-aliases).
- **Builtin types.** An alias of a builtin type reads as that builtin
  (`type T2 = text` makes `T2::size` mean `text::size`), but methods are
  declared on the builtin directly (`def text::shout(self)`).

### Builtin aliases

There are two builtin aliases, which the standard library declares and the
prelude forwards:

| Declaration | Module | Meaning |
|---|---|---|
| `builtin type path = text` | `std/path` | A filesystem location. |
| `builtin type duration = decimal` | `std/time` | A length of time in seconds. |

Each is an ordinary alias of its target: it
[converts](#conversion-between-aliases) to and from it, also as a type argument
(`Box[path]` and `Box[text]`), and is a sibling of every other alias of it, such
as your own `type Span = decimal` for `duration`.
`std/time` declares `Parse[duration]`, so reading a `duration` from text also
takes a number with unit `s`, `m` or `h`, such as `30s`. Both aliases have their own
[`Complete`](traits.md#complete) instances
([standard candidates](host-environment.md#completion)).

- **Declaration.** Where no declaration of one is visible, as under
  `--no-stdlib`, its name still denotes its target, while a visible declaration
  of that name takes precedence.
- **Host presentation of `path`.** A host presents a program parameter
  annotated `path`, `Option[path]`, `Optional[path]`, or an alias of one as a
  filesystem location ([Host
  environment](host-environment.md#program-arguments)); any other annotation,
  including a non-builtin alias named `path`, is ordinary `text`.

#### Reading paths

`std/path` gives `path` an instance of [`Parse`](traits.md#parse), whose
reading depends on the [origin](traits.md#parse) of the text:

| Origin | A path is the text |
|---|---|
| `Config(dir)` | with a leading `~` or `~user` expanded; a relative path resolves against `dir`, else, when it does not exist there, against the current directory |
| `Argument`, `Environment` | with a leading `~` or `~user` expanded |
| `Program` (the default, as in casts) | as written |

A blank text is itself from every origin. An engine path setting such as
`trace-file` is read the same way, also under `--no-stdlib`, where a `path`
parameter is plain text.

## Declaration validity

The following are static errors:

1. A type declared at a path where the module already declares a type. At the
   module root, also a type or [trait](traits.md) named like a built-in type
   (`text`, `int`, `array`, …), a built-in exception
   ([Exceptions](exceptions.md)), or a library type the host produces, such
   as `ShellResult` or `Agent` — except as a
   [builtin declaration](#builtin-type-declarations).
2. Duplicate record fields, duplicate enum member declarations or terminal
   names, or duplicate fields within one inline member.
3. References to unknown types in records, enums, aliases, or function
   parameter declarations.
4. Cyclic aliases, and declarations beneath a name the same module declares
   as an alias ([Type aliases](#type-aliases)).
5. An **uninhabitable** record, enum, or exception ([Inhabitation](#inhabitation)).

Type declarations are valid at the module root and in [named scope
regions](scopes.md), not in expression blocks.

## Assignability and coercion

Typing is exact nominal matching, up to [conversion between
aliases](#conversion-between-aliases), with these implicit coercions:

1. **`int` widens to `decimal`.** An `int` is accepted wherever a `decimal` is
   expected, and mixed arithmetic yields `decimal`.
2. **A `json` target accepts any *scalar* JSON-shaped value** — `null`,
   `bool`, `int`, `decimal`, or `text`.
3. **An enum member record widens to an enum that declares or references it.**
4. **An enum widens to another enum that contains all of its constructors**,
   at matching type arguments; the value stays the same record.
5. **A derived exception widens to any ancestor in its `extends` chain**,
   keeping its concrete identity; `as` to a named ancestor does the same
   explicitly ([`try`/`catch`/`finally`](exceptions.md#try-catch-finally)).

The widenings of rules 3–5 are limited:

- **They need a known target slot** — a position whose
  [expected type](expressions.md#expected-type-propagation) is already an enum
  or exception type. They never find a common type while inferring a mixed
  expression: `[Pass, Fail(issues = [])]` needs an annotation, and without a
  known target slot `case` and `if` branches must have the same type after
  rule 1. An enum slot still allows widening while its type arguments are
  inferred.
- **They never propagate through containers or type arguments.** An
  `array[Review::Pass]` is not an `array[Review]`.

There are no other implicit conversions. In particular an `array` or `dict`,
even a JSON-shaped one, is never implicitly absorbed into `json`, because an
implicit conversion never builds a data structure; write `as json`.

Equality operands follow [Values and equality](#values-and-equality).

## Casts and convertibility

AgL provides two cast operators ([Expressions](expressions.md#casts-as-and-as)
for syntax and precedence):

- **`EXPR as T`** — converts the value to type `T`, raising `CastError`
  ([Exceptions](exceptions.md)) when a fallible conversion fails.
- **`EXPR as? T`** — `Some(value)` on success, `None` on conversion failure,
  including where `as` would raise `CyclicValueError` or `ArithmeticError`.
  A refused effect from custom `Show` or `Parse` still propagates.

Among enum members, enums, and exceptions, casts are **identity casts**,
never parsing conversions: the result is the same value, and a fallible one
checks the runtime nominal identity ([Conversion matrix](#conversion-matrix)).
A cast between unrelated exception types, siblings included, is a static
error. See [Exceptions](exceptions.md#casts-and-is) for exception `is` tests.

### The rule

**If a value converts to `T` by itself, `as T` does just that. Otherwise, `as`
to `text` shows and `as` from `text` parses.** A value converts by itself where
its type is accepted as a `T` ([Assignability](#assignability-and-coercion)), so
`let x: T = e` and `e as T` never give different values. The first case that
applies decides:

1. **`e` converts to `T` by itself:** that conversion.
2. **The types are equal once aliases are expanded**, also inside containers:
   the value, unchanged.
3. **`T` is `text` or an alias of it:** `e` is [shown](traits.md#show).
4. **`e` is `text` or an alias of it:** `e` is [parsed](#casting-text) as a `T`.
5. **Any other cast** decodes from `json`, encodes to `json`, narrows, or widens,
   as the [matrix](#conversion-matrix) lists.

| Cast | Converts by itself? | Result |
| ---- | ------------------- | ------ |
| `s as path` | yes | the same text |
| `p as text` (`p` is a `path`) | yes | its text |
| `n as decimal` (`n` is an `int`) | yes | the same number |
| `"42" as json` | yes | the JSON string `"42"`, not the number |
| `1800 as duration` | yes | 1800 seconds |
| `"30m" as duration` | no | parsed: 1800 seconds |
| `"soon" as duration` | no | parsing fails: `CastError`; `as?` gives `None` |
| `d as text` (`d` is a `duration`) | no | shown: `1800` |

### Casting `text`

A cast from `text` reads its target as [`parse`](#parsing-values) does: by the
target's own [`Parse`](traits.md#parse) instance, falling back to the derived
reading of a `Decodable` type. A string inside the value whose type has its own
`Parse` or `Show` instance is read by that type's `parse`, as
[`parse` reads nested values](#parsing-values). So a type that is not
`Decodable` is cast from `text` if it has its own instance, though not from
`json`. A failure raises `CastError`, not `ValueParseError`, and `as?` gives
`None`; a refused effect passes through both. Casts read at the origin
`Program`. `parse::[T](s)` differs from `s as T` only where `text` converts to
`T` by itself (`parse::[json]("42")` is the number 42) and at `unit`, which
`parse` reads while the cast is a static error.

With the [round-trip law](#parsing-values), `(t as text) as T == t`. The
exception is `json`, to which `text` converts by itself: read it back with
`parse::[json]`.

### Conversion matrix

Each combination of source and target type has one of three outcomes:

- A **total** conversion has no conformance failure, so it never raises
  `CastError` — though rendering or JSON conversion still raises
  `CyclicValueError` on a reference cycle.
- A **fallible** conversion may raise `CastError`.
- A **static cast error** rejects the combination before the program runs.

A cast to the source's own type is an accepted no-op, except for `unit`,
function and trait types, where it is a static cast error. For an array or dict
it yields the *same* value, not a copy, unlike `as json`, which builds an
independent snapshot. Aliases are expanded before the table applies: with `Name`
and `Ref` aliases of `text`, `array[Name] as array[Ref]` casts `array[text]` to
itself.

| Target type | Permitted source types | Outcome |
| ----------- | ---------------------- | ------- |
| `text` | any type but `unit`, a function type, or a trait type (`text`, `json`, `bool`, `int`, `decimal`, `array[E]`, `dict[K,V]` for any `K`, record, enum, exception, type parameter), whatever it contains | total — the value is [shown](traits.md#show) |
| `json` | any type with a JSON representation — see [Convertibility to `json`](#convertibility-to-json) | total — canonicalizes the value to `json` |
| `bool` | `bool` | total (no-op) |
| `bool` | `text`, `json` | fallible — value must be a JSON boolean |
| `int` | `int` | total (no-op) |
| `int` | `decimal` | fallible — decimal must have no fractional part |
| `int` | `text`, `json` | fallible — value must be an integral number |
| `decimal` | `decimal` | total (no-op) |
| `decimal` | `int` | total (widening, same as the implicit coercion) |
| `decimal` | `text`, `json` | fallible — value must be a number |
| `array[E]` | identical `array[E]` | total (no-op) |
| `array[E]` | `text` | fallible — [parsed](#casting-text) |
| `array[E]` | `json` | fallible — element validation |
| `dict[K,V]` | identical `dict[K,V]` | total (no-op), for any key type `K` |
| `dict[K,V]` for a `Hashable`, decodable `K` | `text` | fallible — [parsed](#casting-text) |
| `dict[K,V]` for a `Hashable`, decodable `K` | `json` | fallible — key decoding per its wire form, then value validation |
| record `R` | same record `R` | total (no-op) |
| record `R` | `text` | fallible — [parsed](#casting-text) |
| record `R` | `json` | fallible — field validation |
| enum `E` | same enum `E` | total (no-op) |
| enum `E` | member record `R` of `E` | total identity upcast (no-op) |
| member record `R` of `E` | `E` | fallible identity downcast — checks that the runtime member is `R` |
| enum `B` | enum `A` whose constructors `B` all contains | total identity widening (no-op) |
| enum `B` | enum `A` sharing some but not all constructors with `B` | fallible identity cast — checks that the runtime constructor belongs to both |
| enum `E` | `text` | fallible — [parsed](#casting-text) |
| enum `E` | `json` | fallible — member validation |
| exception type `T` | `T`, or any descendant of `T` | total identity upcast (no-op), including to the root `Exception` |
| exception type `T` | any ancestor of `T` | fallible identity downcast — checks that the runtime type is `T` or a descendant |
| exception type | `json` | **static cast error** — an exception cannot be decoded |
| exception type | `text` | **static cast error** unless it has its own `Parse` |
| a type that is not `Decodable`, with its own `Parse` | `text` | fallible — [parsed](#casting-text) |
| `Agent` | `text` | fallible — a JSON object, an `Agent` member constructor call, or shorthand; no verbatim command fallback |
| `Agent` | `json` | fallible — validates a tagged `Agent` member object |
| a type parameter, or a type mentioning one, as source or target | any that types for the parameters could make valid | as the same cast written with the actual types; `CastError` where that one is a static error — see [Casts of generic types](generics.md#casts-of-generic-types) |
| type parameter `T` | `T` | total (no-op) |
| `unit`, function type, trait type | any type | **static cast error** |
| any type | `unit`, function type, trait type | **static cast error**, except a `unit` source to a type parameter or `text` to a function alias with its own `Parse` |

Any combination not listed is a static cast error; in particular, booleans
never convert to or from numbers.

### Parsing values

When the target requires structure (`bool`, `int`, `decimal`, array, dict,
record, or enum), the source's type decides the work:

- **A `json` source** is only **validated** against the target's shape.
- **A `text` source** is first **parsed**, and the result is then validated.
  Parsing is strict — no surrounding prose, no Markdown fences, and no
  recovery. It reads exactly one JSON value when that JSON decodes into the
  target, and otherwise exactly one AgL
  [value-syntax](host-environment.md#value-syntax) literal.

A JSON object with a duplicate member name is rejected, by every JSON parse in
the language. (Agent output, by contrast, is parsed with lenient recovery by
default — [Agent calls](agent-calls.md).)

#### `parse` and `try-parse`

`parse` is the member of the builtin trait [`Parse`](traits.md#parse), and
`try-parse::[T](source)` is `parse::[T](source)` returning a `ValueParseError`
as `Result::Err` instead of raising it:

```agl
program def main() -> unit =
  print(parse::[array[int]]("[1, 2]"))
  print(try-parse::[int]("none"))
```

Every `Decodable` type has a **derived** `parse`, used unless the type's own
[instance](traits.md#parse) reads the text. It accepts exactly the targets
`as T` does and converts text the same way, with these differences:

- **Failure.** `parse` raises `ValueParseError`
  ([Exceptions](exceptions.md#valueparseerror)) instead of `CastError`.
- **A `json` target** parses strict JSON or value-syntax plain data, where the
  cast [embeds the text](#text-as-json-embedding-not-parsing).
- **A `unit` target** reads `()`.

And:

- **A `text` target** returns the text unchanged.
- **The target.** `T` comes from an explicit `::[T]` or the expected type, and
  a call supplying neither is a static error.
- **Type parameters.** `T` may be, or contain, a type parameter under a
  constraint ([`Parse` and `Decodable` in generic
  code](generics.md#parse-and-decodable-in-generic-code)).

**Nested values.** Inside a structured value, a quoted string standing where the
type has its own `Parse` or `Show` instance is read with that type's `parse`,
dict keys included, under the same `origin` as the whole text. If `parse` fails,
the string is decoded as a JSON string of that type, and a failure of both gives
both reasons. Numbers, booleans and constructors are already raw input and are
decoded directly. An instance applies to a nested type as at top level: where
its context has no solution, the reading is a static error. A custom notation
inside another value is therefore quoted:

```agl
record Seconds
  count: int

instance Show[Seconds]
  def show(self) = "%{self.count}s"

instance Parse[Seconds]
  def parse(source, origin) = Seconds(count = source.replace("s", "") as int)

program def main() -> unit =
  let waits = parse::[array[Seconds]]('["5s", "90s"]')
  print(show(waits))  # ["5s", "90s"]
```

Casts from `json`, and agent and `exec` output, use no `Parse` instance.

**Round trip.** For every type `T` with `Parse` and every value `t`,
`parse::[T](show(t)) == t` at the default origin, `Program`; for a type without
`==` the result is an equivalent value, and for an alias of `text` the law
holds of the values `parse` produces. The derived behaviours satisfy it, and a
type's own `Show` and `Parse` instances are required to keep it; nothing checks
it. A `Show` which hides content cannot satisfy the law. A `Parse` may accept
further notations beside what `show` gives, as long as shown text keeps its
meaning. For an alias of `text` within a container, text which was never parsed
comes back parsed.

#### `text as json` — embedding, not parsing

Because `text` is already JSON-shaped, `"42" as json` is the JSON **string**
`"42"`: a total cast that wraps the text without interpreting it. To read a
text's contents as JSON, use `parse::[json]("42")`, which yields the JSON
number `42`.

### `decimal as int` integrality

`decimal as int` succeeds only when the value has no fractional part:
`3.0 as int` yields `3`, while `3.5 as int` raises `CastError`. The same rule
narrows a `json` or wire number to `int`, which must also lie within the
`decimal` range: a `json` number of magnitude `1e1000000` or more does not
narrow.

### Convertibility to `json`

A type converts to `json` iff no [non-data type](#data-and-non-data-types) —
`unit`, a function type, a [trait type](#trait-types), or an
[opaque record](#opaque-records) — and no dict with a non-`Hashable` key is
reachable from it:

- `text`, `json`, `bool`, `int`, and `decimal` always convert;
- `array[E]` converts iff `E` does; `dict[K, V]` iff `K` is `Hashable` and `V`
  converts;
- a record, enum, or exception converts iff neither is reachable from its
  declaration at its type arguments, transitively through its fields — for an
  exception also through its ancestors and its descendants, since a
  base-typed value may hold a descendant.

So `array[R] as json`, `dict[text, array[R]] as json`, and a recursive
`record Node(tag: int, children: array[Node])` all convert exactly as `R`
does, and a record with a `unit` or function field is a static error. A
type that mentions **type variables** converts when it would with every variable
bound to data: inside a generic `def`, the actual types then decide the cast
([Casts of generic types](generics.md#casts-of-generic-types)).

### Nominal types `as json` — structural encoding

Records, enums, exceptions, and containers of them convert to `json` only by an
explicit `as json`, never implicitly. The encoding is structural:

- **record** → a JSON object with one key per field, in declaration order,
  keyed by each field's effective JSON name (its declared name unless
  [`@name`/`@json-name`](attributes.md#name-and-json-name) overrides it).
- **plain enum** (every member fieldless) → the JSON string of the member's
  effective tag: `"Pass"`.
- **any other enum** → a JSON object with a `"$case"` key holding the member's
  effective tag, plus one key per member field; a fieldless member is the
  object with only `"$case"`. The shape follows the slot's static type: a
  record that is a member of both a plain and a non-plain enum is a string in
  the first slot, a tagged object in the second, and its own record object in
  a record-typed slot.
- **exception** → a JSON object with every field of the value's runtime
  exception type, in declaration order.
- **`array[E]`/`dict[K, V]`** → the JSON array, or the dict's
  [key-directed form](#dict-wire-forms), converting each element, key, and
  value the same way.

Except for exceptions and any type that reaches one (which cannot decode), this
is exactly what the decoding rows of the [conversion matrix](#conversion-matrix)
accept, so a round trip recovers the value: `(rs as json) as array[R] == rs`.

```agl
record R
  x: int

program def main() -> unit =
  let r: R = R(x = 1)
  print r                                   # R(x = 1)
  print(r as json)                          # {"x": 1}
  print render(r as json, pretty = true)
```

A finite value of a JSON-convertible recursive type always converts, even a
growing polymorphic-recursive one such as `Perfect[int]`; a schema boundary
still requires a finite schema ([The finite-schema
boundary](generics.md#the-finite-schema-boundary)).

### Dict wire forms

A dict's JSON form is chosen by its static key type `K`, so a generic field
`dict[K, V]` takes the form of each instantiation's key type:

| Key type | JSON form |
| -------- | --------- |
| `text`, or a text alias such as `path` | object keyed by the text |
| `int`, `decimal` | object keyed by the number's exact JSON text (`"-2"`, `"1.50"`) |
| `bool` | object keyed by `"true"` or `"false"` |
| an enum whose members all have no fields | object keyed by the member's effective `$case` tag (see [`@json-name`](attributes.md#name-and-json-name)) |
| any other `Hashable` key: a record, an exception, `json`, `Option[...]`, an enum with a member that has fields | array of `{"key": <key>, "value": <value>}` objects, each key in its own JSON form |

The [derived JSON Schema](agent-calls.md#derived-json-schema) follows the
same forms. Every form keeps insertion order, and an empty dict still takes
its key type's form.

```agl
enum Color
  | Red
  | @json-name("bleu") Blue

record Point
  x: int
  y: int

program def main() -> unit =
  let by-int: dict[int, text] = {1: "a", -2: "b"}
  let by-color: dict[Color, int] = {Red: 1, Blue: 2}
  let by-point: dict[Point, text] = {Point(x = 1, y = 2): "p"}
  print(by-int as json)    # {"1": "a", "-2": "b"}
  print(by-color as json)  # {"Red": 1, "bleu": 2}
  print(by-point as json)  # [{"key": {"x": 1, "y": 2}, "value": "p"}]
```

**Decoding** — a cast from `text` or `json`, `parse`, agent and `exec` output,
and program parameters — reads the same forms for any `Hashable`, decodable key
type; host text and text casts may also spell a dict in [value
syntax](host-environment.md#value-syntax).

- **Stringified keys.** A stringified key is read as its type: a number key
  follows the number rules (`"2.0"` fills an `int` key, `"2.5"` does not), a
  `bool` key is exactly `"true"` or `"false"`, and an enum key is a member's
  effective tag.
- **Entries.** An entries element must be an object with exactly the members
  `key` and `value`.
- **Duplicate keys.** Two wire keys that decode to equal keys (`"1"` and
  `"1.0"` for an `int` key, or a repeated entry key) fail the conversion with
  the conversion's own failure — `CastError` for `as`, `None` for `as?`,
  `ValueParseError` for `parse`, `ExecError` for `exec` output, a retry or
  `AgentParseError` for agent output, and a host invocation error for a program
  parameter.
- **Keys that do not decode.** A type-variable key decodes only under
  `Hashable` and `Decodable` constraints, and an exception key never decodes.

**Non-`Hashable` keys.** A type that reaches a dict with a non-`Hashable` key —
directly or through type arguments, as `Outer[array[int]]` does when `Outer[T]`
holds a `Box[Wrap[T]]` and `Box[K]` a `dict[K, int]` — cannot be decoded, cast
to `json`, or used in an `extern def` signature (where a type-variable key
counts as `Hashable`). `as text` renders it.

## Values and equality

Every [data type](#data-and-non-data-types) has full value equality
(`==` / `!=`):

- Scalars compare by value; `int` and `decimal` compare numerically and
  exactly, without widening ([Numbers](#numbers-int-and-decimal)).
- Arrays compare element-wise; dicts by key set and per-key values.
- Records and exceptions compare by nominal type and field values. An enum
  value is its member record, so an enum-typed value compares with a
  member-typed one by value.
- `json` values compare structurally.

Both operands must have [convertible](#conversion-between-aliases) types,
possibly after `int` → `decimal` widening, or
one operand's type must widen to the other's by [assignability
rules](#assignability-and-coercion) 3–5: `opt == None`, `Some(1) == opt`, and
a derived exception against an ancestor-typed value all check, while two
distinct member types (`Some(1) == None`) do not. Ordering comparisons accept
only numbers or `text` ([Expressions](expressions.md)).

A [non-data type](#data-and-non-data-types) has **no equality**: function
types, [trait types](traits.md#trait-types), `unit`, and
[opaque records](#opaque-records), and transitively an `array`, `dict`, record,
enum, or exception that contains one at any depth. So `==` on two
`array[int -> int]` values is a static error. A type parameter is comparable
only under an `Eq` or `Hashable` constraint
([Constraint blocks](generics.md#constraint-blocks)).

Equality is cycle-safe: cyclic values, including cycles through `var` fields,
compare structurally and never raise `CyclicValueError` ([Cycles](#cycles)).

## Builtin type declarations

`builtin record`, `builtin enum`, `builtin exception`, and `builtin type`
declare host-recognized types; they are a standard-library authoring form.
The `builtin` modifier may sit on the declaration keyword's line or the line
above it. The declared name and complete shape — fields, or members and their
fields — must match a recognized built-in exactly, and each complete scoped
name may be declared only once across the program, so a program loading the
default standard library cannot redeclare one at the same path ([Builtin
declarations](scopes.md#builtin-declarations)).

A builtin type declaration also names the type of the values the host
produces under that name: `shell` returns the program's
`ShellResult`, `ask-request` builds its `AgentRequest`, and a built-in
exception the host raises is its `builtin exception` of that name. Such a
value carries that declaration's path, so it renders under it and a `catch`
naming the declaration matches it. Consequently:

- If a program declares its own `builtin` for a name, a `catch` naming the
  standard declaration of that name is rejected.
- The host fills nominal fields with standard values, so a field whose type is
  nominal — `AgentRequest`'s `agent` and its `Option` fields, and the `agent`
  field of `AgentCallError` and `AgentParseError` — must resolve to the
  standard type. Redeclaring both such a field's type (a program's own
  `builtin enum Agent`, or `Option` under `--no-stdlib`) and its containing
  builtin, so that the field resolves to the redeclaration, is an error at the
  `ask`/`ask-request` call or the `catch` clause that uses them.
- The agent an `ask` or `ask-request` dispatches to, as argument or receiver,
  must be the standard `Agent`.

## REPL type redeclaration

In the REPL, redeclaring a record, enum, or exception creates a new type that
shares the old one's name but is unrelated to it. A failed entry changes
nothing.

**Generation spelling.** Diagnostics and displays spell an earlier generation
of a redeclared type (or [trait](#repl-trait-and-instance-redeclaration)) as
`Name#n`, so it reads apart from the current one. `n` counts the declarations
of that name that took effect (not those of a failed entry), from the oldest:
`P#1` is the first `P`. A member of a superseded enum is spelled through it, as
in `P#1::A`.

- **Later spellings.** Every later spelling of the name — constructor,
  annotation, `catch`, pattern, `is`, bare or qualified — means the new
  declaration. The new declaration starts with no methods.
- **Earlier values.** A value built earlier keeps its declaration's fields,
  members, methods, and equality; using it where the new type is expected, or
  comparing it with a new value, is a type error. It still matches `_`,
  renders, and matches or casts through an alias declared before the
  redeclaration: with `type OldA = A` declared first, an earlier `A::Tint`
  value `v` still satisfies `v is OldA::Tint`.
- **Aliases.** An alias names its type permanently; no redeclaration or import
  retargets it. A redeclared alias is a sibling of the one it replaces. A path
  beneath an alias reads the current target path: after `type OldB = Base` and
  a redeclaration of `Base`, `OldB::h` reads whatever `Base::h` currently is.
- **Alias visibility.** While an alias's written target still selects its
  original declaration, later `use` visibility changes apply to its
  constructors and match-witness spellings. If that spelling becomes shadowed
  or ambiguous, constructor visibility freezes at declaration time.
- **Referenced members.** Redeclaring a record an existing enum references, or
  the enum declaring a referenced member, keeps that enum's member set but
  stops injecting the superseded member.
- **Inline members.** Redeclaring an enum creates new inline member types, and
  a scope nested under a superseded member becomes unspellable.

## REPL trait and instance redeclaration

In the REPL, redeclaring a trait creates a new trait that shares the old one's
name but is unrelated to it; diagnostics spell an earlier one `Name#n`, as for
a [redeclared type](#repl-type-redeclaration):

- **Later spellings.** Every later spelling of the name, including a
  constraint entry, an `extends` clause, and an instance head, means the new
  trait. Its members, default bodies, and supertraits are those of the new
  declaration, and the bare member names it injects are its own.
- **Retained declarations.** A retained instance, function, or trait value
  keeps the trait it was declared against. An instance of the old trait
  supplies no evidence for the new one, and a function constrained by the old
  trait still requires it. A retained trait that extends the redeclared one
  keeps extending the old one.
- **Redeclaring an instance.** An instance declaration supersedes an earlier
  declaration of the same name, whatever its kind. It also supersedes an
  earlier instance, named or unnamed, for the same trait and head, in any
  scope, however the head is spelled (through a `use`, a qualified name, or an
  alias of the whole trait application) and whatever its type parameters are
  called. An alias in an argument makes a
  [different head](traits.md#aliases-in-goals). A more general instance
  whose head only overlaps an earlier one is an overlap error, as in a file.
- **Superseded instances.** A superseded instance is not a candidate for
  implicit resolution; code that already resolved to it keeps it, while a generic
  function takes the instance each later call supplies, and a superseded named
  instance is still usable as a value under its name.
- **Failed entries.** Which instances a failed entry keeps depends on how they
  are declared. A context-free instance persists only if execution reached it.
  An instance with a context is kept wherever it is declared in the entry,
  provided the types its head and context name are kept. An instance that is
  not kept supersedes nothing, and a trait redeclared in the failed entry is
  not kept either. An earlier instance whose head overlaps that of a kept one
  stays superseded even if what else superseded it is not kept.
