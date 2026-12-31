# Bindings and Scope

[← Index](index.md)

AgL has two value binders (`let` and `var`), destructive assignment (`:=`), and
function declarations (`def`):

| Form | Effect | Allowed |
| --- | --- | --- |
| [`let x = e`](#let-immutable-binding) | binds a new immutable name | in any block, at a module root, in a [named scope region](scopes.md) |
| [`var x = e`](#var-mutable-binding) | binds a new mutable name | as `let` |
| [`x := e`](#destructive-assignment) | updates an existing `var`, container element, or `var` field; never binds | in any block |
| [`def f(…) = e`](#def-function-declarations) | declares a function, an immutable binding | at a module root and in a named scope region |

```agl
def double(n: int) -> int = n * 2

program def main() -> unit =
  let base = 3           # immutable
  var total = 0          # mutable
  total := double base   # reassign
  print total            # 6
```

There is no bare assignment: `x = e` as an item is a syntax error — use
`let`/`var` to bind, `:=` to reassign, or `==` to compare.

How a name is looked up — the order of scopes, imports, and `use` declarations
— is described in [Names and visibility](scopes.md#names-and-visibility); this
page covers the binders themselves, [namespaces and
constructors](#names-namespaces-and-constructors), and [lexical
scoping](#lexical-scoping).

## `let` — immutable binding

```ebnf
let_decl   ::= attributes? "let" decl_head (":" type_expr)? "=" init_value
init_value ::= expr | suite
```

```agl
enum Review
  | Pass
  | Fail(issues: array[text])

program def main(artifact: text) -> unit =
  let review: Review = ask "Review %{artifact}"   # annotation sets the agent's output type
  let count = 3                                   # inferred: int
```

- **One name.** `let` binds exactly **one** name; there are no destructuring
  binders — use `case` to match or destructure a value.
- **Type.** An annotation declares the binding's type, and the initializer is
  checked against it. Without one, the type is inferred from the initializer,
  so a bottom initializer (one that never yields a value, such as a `raise`)
  needs an annotation ([Typing of bindings](#typing-of-bindings)).
- **Initializer first.** The initializer is evaluated and checked before the
  name becomes visible, so `let x = x + 1` in an inner scope reads the outer
  `x`.
- **Immutable.** The name cannot be reassigned with `:=`. `let` freezes the
  *name*, never the *data*: a `let`-bound array, dict, or record with `var`
  fields can still be updated in place through the name ([Destructive
  assignment](#destructive-assignment)). Use `copy` for an independent value
  ([Copying values](types.md#copying-values)).
- **Scope.** In a block, the binding scopes over its **continuation**: the
  remaining items of the block, and any enclosing continuation that evaluates
  after the block, such as a loop's `until` condition ([Lexical
  scoping](#lexical-scoping)). At the root of a module with a [static
  root](modules.md#library-modules-and-cycles) — every file-backed module —
  and in its named scope regions, a binding is instead visible throughout the
  module regardless of declaration order ([Names and
  visibility](scopes.md#names-and-visibility)).
- **Block value.** A final binder makes its block `unit`-valued ([The block's
  value](program-structure.md#the-blocks-value)).

### The `_` wildcard binder

`let _ = e` and `var _ = e` evaluate `e` and discard its value. Use `_` to
discard a non-`unit` value intentionally.

- `_` introduces no name: it is never readable, even when an outer scope binds
  that spelling, and it may be repeated in a scope.
- An annotation on `_` types the initializer as it does for a named binder.
  Without one, the initializer is checked without an expected type.

### REPL persistence and echo

At the REPL top level, a completed `let` persists its binding across later
entries and echoes the bound name, value, and type. If a later initializer
fails, completed bindings and function closures stay available.

### Binder scope paths

At the module root, `let` and `var` accept an optional scope-path prefix on the
binder (`let A::x = 1`, `var A::count = 0`), declaring the binding at that path
rather than in the module root namespace; a binder in a nested block takes no
path. The prefix is an ordinary declaration path, not a module route or a
type-argument-applied segment; a prefix naming a type alias the same module
declares is an error ([Type aliases](types.md#type-aliases)). See [Named
scopes](scopes.md#binder-paths) for binders inside a `scope` region.

### Host parameters

A module-root or scope-region binding may be marked `@param` to admit a
host-supplied initial value. It is an ordinary `let` or `var` in all language
semantics; see [Host parameters](host-environment.md#host-parameters).

## `var` — mutable binding

```ebnf
var_decl ::= attributes? "var" decl_head (":" type_expr)? "=" init_value
```

Identical to `let` — the wildcard binder, scope paths, `@param`, and REPL
behaviour included — except that the binding is **mutable**: it may later be
updated with `:=`.

## `:=` — destructive assignment

```ebnf
assign_stmt   ::= assign_target ":=" init_value
assign_target ::= qualifier_chain? name
                | postfix "[" expr "]"
                | postfix "." field_name
```

`:=` updates something that already exists; it never creates a binding. The
assignment has type `unit` and returns `()`. It has three target forms:

| Target | Updates | Requirement | Run-time failure |
| --- | --- | --- | --- |
| `name := v` | the binding `name` | the nearest visible `name` is a `var` or a [`builtin var`](#builtin-var-host-backed-bindings) | none |
| `c[i] := v` | an array element or an existing dict key, in place | `c` has an array or dict type; how `c` is bound does not matter | `IndexError`, `KeyError` |
| `r.f := v` | a field of a record, in place | `f` is declared `var`; how `r` is bound does not matter | none |

### Rebinding a name

```agl
program def main() -> unit =
  var attempts: int = 0
  attempts := attempts + 1   # target type: int
  print attempts
```

A bare `name := value` (no index) rebinds the nearest visible **mutable**
binding, reaching through enclosing scopes ([Mutation across
scopes](#mutation-across-scopes)). The right-hand side is checked against the
binding's declared type.

- **Qualified targets.** The qualifier is the same one a read uses, so a scoped
  `var`'s path (`A::count := 1`) is a valid target; see [Named
  scopes](scopes.md#names-and-visibility) for the scoped forms.
- **Cross-module targets.** A target in another module — qualified, or bare
  through an import tail or `use` — must be an exported `var`
  ([Modules](modules.md#re-exports-and-visibility)) or a [`builtin
  var`](#builtin-var-host-backed-bindings); an exported `let` is not writable.

### Element assignment

`:=` also updates an array element or an existing dictionary key:

```agl
program def main() -> unit =
  let xs = [1, 2]
  xs[0] := 10
  var metadata = {"status": "draft"}
  metadata["status"] := "ready"
```

The opening `[` must be adjacent to the target name or the preceding index
(`xs[0]`); `xs [0]` is not an indexed assignment target.

- **In place.** Arrays and dicts are mutable reference values
  ([Types](types.md)), so an indexed assignment mutates the container **in
  place**: every binding, field, closure capture, or loop cursor referencing it
  observes the change.
- **Any container expression.** The container may be any array- or dict-typed
  expression — a `let` binding, a parameter, a record or exception field, a
  call result, or a qualified read. Mutating contents is not rebinding, so
  `let` does not restrict it.
- **Arrays.** Array assignment uses the negative-index and `IndexError` rules
  of array access.
- **Dicts.** A dictionary index has, or coerces to, the key type
  ([Indexing](expressions.md#indexing)). Assignment updates existing keys only
  — a missing key raises `KeyError` — and replaces only the value: the stored
  key keeps its originally inserted form even when the index is an equal but
  differently written value.

```agl
program def main() -> unit =
  let price: json = 1.50
  let labels: dict[json, text] = {price: "x"}
  labels[1.5] := "y"
  print(labels)   # {1.50: "y"}
  let counts: dict[decimal, int] = {1.5: 0, 2.0: 0}
  counts[2] := 1  # the int index coerces to the decimal key
```

### Field assignment

`receiver.field := value` updates a field declared `var` on a record or
enum-member record:

```agl
record Counter
  var hits: int

program def main() -> unit =
  let counter = Counter(hits = 0)
  let alias = counter
  counter.hits := counter.hits + 1
  print(alias.hits)   # 1
```

- **Any receiver expression.** The receiver may be any record-typed postfix
  expression — a binding (`let` included), a field, an indexed element, a
  parameter, or a call result — and the shared value is mutated in place.
- **Not assignable.** Fields without `var`, and every exception field (an
  exception cannot declare a `var` field).
- **Enum receivers.** An enum-typed receiver has no fields: narrow it with a
  `case` pattern or cast it to its member record first.

Indexed or field assignment can close a reference cycle; see
[Cycles](types.md#cycles). Binding and assignment never copy; see [`copy` and
`shallow-copy`](types.md#copying-values).

### Evaluation order

- **`target[index] := value`** evaluates left to right: the container, the
  index, `value`, then the checked store.
- **A nested target** such as `m["a"]["b"] := v` evaluates the outer container
  and reads its `"a"` entry before `"b"` and `v` are evaluated. A `KeyError` or
  `IndexError` while reaching the target therefore aborts before `value` runs,
  while `value`'s side effects always precede the store's own check.
- **`receiver.field := value`** evaluates the receiver, `value`, then the
  store.

### Static rules

All checked before execution:

1. Redeclaring a name in the same scope is an error.
2. Assigning to an undeclared name is an error.
3. A bare `name := value` to an immutable binding — `let`, a function
   parameter, a catch binder, or a pattern binder — is an error.
4. A field-assignment target must be a `var` field of a record or enum-member
   record.
5. Reading a name that is not visible in the current scope chain is an error.
6. The built-in call names cannot be binder or parameter names
   ([Keywords](lexical-structure.md#keywords)).

## Suite initializers

Every binder and `:=` initializer takes the same two shapes a function body
does: one expression, or an indented **suite** whose value is its last item.
Names bound inside the suite are local to it.

```agl
program def main(threshold: int) -> unit =
  let verdict =
    let doubled = threshold * 2
    let limit = doubled + 1
    if threshold > limit => "over" else => "under"

  var budget: int =
    let base = threshold
    base * 3

  budget :=
    let spent = budget - 1
    spent * 2

  print verdict
  print budget
```

A `:=` that ends its line is otherwise a [line
continuation](lexical-structure.md#layout-indentation-newlines-continuation);
the suite form wins when the next line is indented further.

## `def` — function declarations

`def` is a static declaration valid at the module root and in [named scope
regions](scopes.md); a `def` inside a nested block is a static error. Its head
may include a scope path (`def Text::render(value: text) -> text = value`). It
introduces an immutable function binding; root and same-scope `def`s may refer
to one another regardless of order, so they may be mutually recursive. See
[Functions](functions.md) for declarations, parameters, and recursion, and
[Generics](generics.md) for type parameters.

## Typing of bindings

- With an annotation, the initializer is checked against the annotated type
  (`int → decimal` widening applies; see [Types](types.md)).
- Without an annotation, the type is inferred from the initializer. **An
  untyped `ask` or `exec` defaults to `text`**:

  ```agl
  program def main() -> unit =
    let x = ask "A"
    let res = exec "ls"
  ```

- A module-level `var` of a module with a static root ([Library modules and
  cycles](modules.md#library-modules-and-cycles)) needs an annotation when its
  initializer would infer a single enum member: `var v = Some(1)` infers
  `Option::Some`, so no later write could hold `None`, and it is rejected;
  `var v: Option[int] = Some(1)` is fine. A module-level `let` is never
  reassigned and has no such restriction.
- A binding of a function value has a function type:

  ```agl
  def classify(n: int) -> text = if n > 0 => "positive" else => "non-positive"

  program def main() -> unit =
    let double = fn(x: int) => x * 2   # double: int -> int
    let f: int -> text = classify      # explicit function type annotation
  ```

## Constant expressions

Several positions accept only a **constant expression**, one whose value is
fixed without running the program:

- a root or scope-region `let`/`var` initializer in a module with a [static
  root](modules.md#library-modules-and-cycles);
- a `builtin var` default;
- an [attribute argument](attributes.md#constant-arguments);
- a [`@config`](attributes.md#config) value or a
  [`@cases`](attributes.md#test-and-cases) array;
- a [record field default](types.md#record-types).

```agl
let retries = 3
let labels = ["draft", "ready"]
let banner = "up to %{retries} attempts"   # template over a constant
let fallback: Option[int] = Some(retries)
```

A constant expression is one of:

- a literal, a literal container, or a constructor, applied or as a value;
- a [`resource`/`resource-dir`](expressions.md#resource-and-resource-dir) call;
- a unary operator over a constant expression (`-1`, `not true`);
- a [template](strings-and-interpolation.md) whose holes are all constant
  expressions;
- a reference to a `let` or `var` with a constant initializer, declared at the
  root, or in a named scope region, of the **same module**.

**Not constant:** other reads, calls other than constructors and resource
lookups, binary operators (`1 + 2`), and `%${NAME}`, `%!{…}`, and `%!${NAME}`
holes.

**References.** A constant reference resolves by the ordinary [scope
rules](scopes.md#names-and-visibility) and may name a binding declared further
down the file. A binding defined in terms of itself, directly or through
another binding, is a static error.

**Module parameters.** A [module parameter](attributes.md#module-parameters)
is a constant like any other binding. Reading one at run time yields the value
the host settled on, including in a root `let` or `var` initializer.

### Folded positions

An attribute argument, a `@config` value, a `@cases` array, a `builtin var`
default, and a record field default are **folded**: their value is fixed before any binding
initializes.

- **No `var`.** A folded position never reads a `var` — a plain `var`, an
  `@param var`, or a `builtin var` such as an [engine
  setting](host-environment.md#engine-settings) — directly or through a
  binding whose initializer reads one, since the program may reassign it
  before the folded value is used. Reading one is a static error at the
  reference; declare the value with `let` instead.
- **`@param let`.** A folded position may read an `@param let`, and uses its
  declared initializer, whatever value the host supplies.
- **Initializers.** A root or scope-region initializer runs when the module
  starts, before any code can assign a `var`, so it may read one.

<!-- agl-check: error -->
```agl
var label = "audit"

@doc("Runs %{label}.")   # error: 'label' is a 'var'
program def main() -> unit =
  label := "changed"
```

### Static comparison

Where the compiler compares or inspects the value of an expression that runs —
duplicate [dict-literal keys](expressions.md#duplicate-keys) and [`exec`
hole](shell-execution.md#hole-warnings) quoting — a reference is followed
through `let` bindings only: a `var` and an `@param let`, whose values are
settled at run time, are not constant there, directly or through other
bindings.

### Instance values

The value of an [`instance def`](traits.md#instances), in every module, is a
constant expression extended with:

- lambdas — a lambda's body is evaluated only when it is called, so it is
  unrestricted;
- references to functions;
- references to named instances, including their `::[…]` and `::{…}`
  applications whose evidence entries are themselves constant in this sense;
- the instance's own named context entries.

Instances are static declarations: a named instance is visible throughout its
scope, and the instances and constants of a module are initialised in
dependency order. An instance value that reads itself, directly or through
other instances or constants, is a static error.

## `builtin var` — host-backed bindings

```ebnf
builtin_var_def ::= attributes? "builtin" NEWLINE? "var" name ":" type_expr ["=" expr]
```

A `builtin var` declares a body-less, host-backed, **mutable** binding: its
initial value comes from the host rather than from an initializer. It is a
standard-library authoring form; a program meets it as an ordinary exported
`var`.

- **Form.** The type is mandatory. The default is optional and must be a
  [constant expression](#constant-expressions) of that type. The `builtin`
  marker may be on the same line as `var` or on the line directly above it.
- **Placement.** A declaration may appear only at the root, or in a named scope
  region, of a module whose path identity lies under `std` — whether that
  module is the entry program or an import; elsewhere it is a static error.
- **Identity.** Its host identity is its defining module, scope path, and name,
  so equal names in different scopes or modules are independent.
- **Initial value.** A host seed, when supplied, is the initial value;
  otherwise the declared default is. Reading a binding with neither raises an
  error.
- **Reads and writes** name the binding exactly as for an exported `var` (a
  qualifier always works; an import tail or `use` may contribute a bare name),
  and a write takes effect from its program point onward, like any `var`
  mutation.

The root `std/config` bindings are the program's [engine
settings](host-environment.md#engine-settings); other standard-library modules
use `builtin var` for their own ambient host values.

## Names, namespaces, and constructors

Identifier capitalization carries **no** meaning: a name's case never
determines whether it denotes a type, a value, or a constructor
([Lexical structure](lexical-structure.md)). What a name denotes is fixed by
how it is declared and the position it appears in.

AgL keeps **two namespaces**: a *type* namespace and a *value* namespace. A
name may exist in both at once: an imported type and an own function of one
name do not collide. One module, though, may not declare a type or trait and a
`def`, `let`, or `var` of one name at the same path.

| Declaration | Type namespace | Value namespace |
| --- | --- | --- |
| `record`, `exception` | the type | its constructor, same spelling |
| `enum` | the type | nothing of its own; its members are its constructors |
| `type` alias | the alias | a constructor only when its target has one |
| `trait` | the trait | its [trait-value](traits.md#trait-values) constructor |
| `def`, `let`, `var` | nothing | the binding |
| `scope` region | nothing | nothing: it only prefixes the names inside it |

A `record` or `exception` declaration introduces a type name *and* a
same-spelled value binding for its constructor:

```agl
record Box[T]
  value: T
# 'Box' the type lives in the type namespace;
# 'Box' the constructor lives in the value namespace.
let b: Box[int] = Box(value = 1)
```

**Type-only names.** These have no constructor of their own:

- an enum (its members are its constructors) and an alias of an enum;
- an alias of a structural type;
- an alias whose target is one of its own type parameters, since a type
  parameter shadows any type of the same name (in `type G[Col] = Col`, `Col`
  is the parameter).

Such a name lives only in the type namespace, at the module root or in a named
scope, so a value of the same spelling — a builtin, an imported function, an
enclosing declaration — stays visible beside it:

```agl
enum render
  | Plain
  | Fancy
def show(style: render) -> text =
  render(1)   # the builtin 'render'
```

Where no value of that spelling is visible, using the name as a value,
qualifying a constructor with it, or calling it is a static type error,
whether the name is declared locally or imported.

**Scope regions.** A [named scope](scopes.md) region occupies neither
namespace: it only prefixes the names of the declarations inside it. Beside an
own `scope Geo`, an imported type `Geo` stays visible in type position, and an
imported value `Geo` in value position.

### Constructors in the value namespace

Record constructors and [injected enum-member
constructors](scopes.md#injected-enum-members) are ordinary bindings in the
value namespace.

- **Called directly**, a constructor binds its arguments positional-greedy
  ([Constructors](expressions.md#constructors)).
- **As a value.** A constructor with at least one required field (no `=`
  default) is also an **ordinary function value**: it can be stored, passed,
  and called. Reached through a variable, it is called **positionally**, in
  field declaration order, since a function value has no named parameters.

```agl
record Box[T]
  value: T

def apply[A, B](x: A, f: A -> B) -> B = f(x)

program def main() -> unit =
  let mk: int -> Box[int] = Box   # the constructor as a function value
  print(mk(1).value)              # called positionally
  print(apply(42, mk).value)      # passed to a higher-order function
```

- **Generic constructors.** A **generic** constructor used as a value needs
  expression-local evidence for its instantiation, exactly like a generic `def`
  used as a value: an annotation, or a surrounding higher-order call's other
  arguments or result. A bare `let f = Some` is a static error.
- **No required field.** A fieldless constructor reference, or one whose every
  field has a default, constructs its value immediately instead; use
  `fn() => Marker` where a `() -> Marker` function is required ([Fieldless and
  all-defaulted constructor
  references](expressions.md#fieldless-and-all-defaulted-constructor-references)).

See [Generics](generics.md) for constructor typing and inference.

### Overload sets, shadowing, and ambiguity

This section covers what happens when one spelling could mean several
declarations. The general rule is that of [name
lookup](scopes.md#names-and-visibility): a spelling is decided at the first
lookup step that finds anything for it.

- A declaration of the module itself at that path wins.
- Otherwise exactly one distinct declaration provided by the imports and `use`
  declarations there is selected, however many routes reach it.
- Two or more distinct provided declarations are a **static scope ambiguity
  error**, reported at the reference.

A spelling reached through a rename — a type alias, `import … as`, `use … as`
— is its target, so reaching one declaration both directly and through a
rename, or through two renames, is never an ambiguity ([Type
aliases](types.md#type-aliases) covers aliases of applied types).

The rest of the section applies this rule to constructors, whose bare names
are the ones most often shared.

#### Constructors sharing a name

Several visible constructors may share an unqualified member name:

```agl
enum Holder[T]
  | Empty
  | Tagged(by: T)

enum Other
  | Tagged(label: text)      # same unqualified name 'Tagged'

let h: Holder[int] = Holder::Tagged(by = 7)   # bare 'Tagged' is ambiguous here
```

- **Value position.** A bare reference must resolve to exactly one constructor
  candidate at the deciding lookup step — two of the module's own, or two
  contributed ones when the module declares none, are a **static scope
  ambiguity error**. This holds even when an expected enum type contains one of
  the candidates: scope resolves the name before that type checks the
  expression.
- **Repair.** **Qualify** the reference: an inline member with its owning enum
  (`Holder::Tagged`), a record with its own name (`Saved::Saved`).
- **Patterns and `is` tests** differ: their scrutinee's static enum type
  selects among the bare candidates ([Constructor
  patterns](pattern-matching.md#constructor-patterns)).
- **Module-qualified spellings.** A module-qualified member spelling
  (`mylib::Tagged`, `::Tagged`) selects the same member in every position,
  unless a same-named declaration claims its value spelling as described below
  ([Modules](modules.md#module-qualified-enum-members)).

#### Precedence between a member and another declaration

An enum member's bare spelling is an injected convenience
([Injected enum members](scopes.md#injected-enum-members)), so it gives way to
a declaration that owns the name. At one lookup step, a bare name in value
position selects the first of:

1. a declaration of the module itself at that path — it claims the spelling
   over any injected member;
2. a member of an enum the module declares — it claims the spelling over an
   imported declaration;
3. a record or exception constructor of that name that an import or `use`
   declaration reaches at that step, whichever module declares it and
   whichever contributions reach it;
4. a member of an imported enum.

A member that yields stays reachable qualified. Where `a` declares
`enum Color = Red | Green` and `b` declares `record Red`, after `import a`,
`import b`, `use a::Color`, and `use b::Red`, bare `Red` is `b`'s record and
`Color::Red` the member.

Two limits apply:

- **Only constructors outrank an imported member.** An imported enum member
  and an imported declaration of another kind, such as a function of that
  name, are two distinct provided declarations: the bare name is ambiguous.
- **Value position only.** An enum-member pattern or `is` test selects among
  the bare candidates by its scrutinee's type ([Constructor
  patterns](pattern-matching.md#constructor-patterns)).

#### Shadowing by a nearer binding

A **nearer ordinary binding shadows** a constructor or a set of same-named
constructors entirely: an inner `let`, `var`, or function parameter named
`Tagged` hides the outer constructors for the rest of its scope, like any other
shadowing.

```agl
def shadow(Tagged: int) -> int = Tagged * 10   # parameter hides the constructor
```

#### Declaring over a constructor's name

Whether an ordinary declaration may claim a constructor's spelling **in that
constructor's own scope** depends on whether the constructor stays reachable:

- An inline **enum member** may be claimed. Its name is `Owner::member`, and
  the unqualified spelling is an injected convenience, so the member is
  reachable qualified. The claiming declaration owns expression position,
  while case-pattern constructor lookup stays independent.
- A constructor **declared in another module** may be claimed, since module
  qualification still reaches it. This covers the **prelude** names —
  exception types (`Abort`, `AgentParseError`, …), enum members (`Some`,
  `AgentCommand`, …), and records (`ShellResult`, `AgentRequest`). They are
  conveniences, not reserved words.
- A **record**, **exception**, or **type alias** declared in the *same* module
  may **not** be claimed. Its constructor name is the declaration itself, with
  no qualified spelling to fall back on, so a second declaration of that name
  is a duplicate-declaration error.

<!-- agl-check: error -->
```agl
enum Color
  | Red
  | Blue

let Red = 5                 # allowed — 'Color::Red' still names the member
let ShellResult = 0         # allowed — declared in another module
def AgentCommand(n: int) -> int = n + 1

scope Collision
  record Widget
    x: int

  let Widget = 1              # error: 'Widget' is already declared in this scope
end Collision
```

#### Reaching past a shadow with `::name`

Use [`::name`](modules.md#the-current-module-anchor-name) to reach the module's
own top-level declaration past any shadowing: it skips every nearer binding
and lookup step and reads none of the module's imports or uses:

```agl
enum Color
  | Red
  | Blue

let Red = 5

program def main() -> unit =
  let Red = "local"
  print(::Red)                # 5: the root 'let', not the local or the member
```

## Lexical scoping

All binding is statically scoped: what a name refers to is fixed by where it
is written, never by who calls. This section covers the scopes that blocks
introduce; the module-level order of [named scopes](scopes.md), imports, and
`use` declarations is described in [Names and
visibility](scopes.md#names-and-visibility), and block-local bindings are
nearer than all of it.

The program root is a scope, and these constructs each introduce a nested
scope:

1. each loop iteration (a fresh scope per iteration),
2. each `if` branch body,
3. each `case` branch body,
4. a `try` body,
5. each `catch` body,
6. a `finally` body,
7. each function call (a fresh call scope with parameters bound),
8. a [suite initializer](#suite-initializers) and a parenthesized block.

A function or lambda parameter, a pattern variable, and a `catch` binder lie
just outside their body's scope, so the body may shadow them; a `for` variable
shares its body's scope.

`let` and `var` bind in the *current* scope only; bindings never escape their
scope. A lambda closes over its definition environment but is not
self-recursive: the name a `let` binds it to is not in scope inside its body
([Functions](functions.md#lambdas-are-not-self-recursive)).

### Shadowing

Inner scopes may **shadow** outer bindings with a new `let` or `var`.
Shadowing is not mutation; the outer binding is unchanged when the inner
scope ends:

```agl
program def main(condition: bool) -> unit =
  let x = "outer"
  if condition =>
    let x = "inner"    # shadows the outer x
    print "uses %{x}"  # inner
  print "uses %{x}"    # outer
```

### Mutation across scopes

`:=` reaches *through* scopes to the nearest visible mutable binding:

```agl
enum Review
  | Pass
  | Fail(issues: array[text])

program def main(spec: text) -> unit =
  var artifact: text = ask "Implement %{spec}"
  let review: Review = ask "Review %{artifact}"
  case review of
    | Fail(issues) => artifact := ask "Fix %{issues} in %{artifact}"
    | Pass => ()
  print artifact
```

### Loop scope

Each loop iteration opens a fresh scope whose bindings the `until` condition
sees; see [Iteration order and scope](control-flow.md#iteration-order-and-scope).

### Pattern and catch variables

Pattern variables and `catch` binders are immutable and scoped to their
branch or handler body. See [Pattern matching](pattern-matching.md) and
[Exceptions](exceptions.md).

### Function parameter scope

Each call opens a fresh scope with the function's parameters bound. A default
is evaluated at each call that omits its argument, but its names resolve in the
function's **definition** scope, never the call site:

```agl
let default-limit: int = 3

def summarize(doc: text, limit: int = default-limit) -> text =
  "[%{limit}] %{doc}"

program def main() -> unit =
  let default-limit = 100      # not seen by the default
  print(summarize("notes"))    # [3] notes
```
