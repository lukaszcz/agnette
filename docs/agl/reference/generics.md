# Generics

[← Index](index.md)

AgL supports **prenex (rank-1) parametric polymorphism**: declarations may
abstract over types using type parameters, and those parameters are
instantiated at concrete types where the declaration is used. Type parameters
appear only at the top of a declaration — there are no nested or
higher-ranked type quantifiers. Identifier case classifies nothing; examples
follow the standard library's convention of capitalized type and constructor
names.

Four bracket forms recur on this page. Square brackets carry types, braces
carry [trait](traits.md) constraints; a leading `::` marks the form that is
written at a use:

| | Types | Trait constraints |
| --- | --- | --- |
| On the declaration | `[T, U]` — [type parameters](#declaring-type-parameters) | `{Eq[T]}` — [constraint block](#constraint-blocks) |
| At a use, normally | [inferred](#inference-and-explicit-type-arguments) | [resolved](#givens-and-goals) |
| At a use, by hand | `::[int, text]` — [explicit type arguments](#inference-and-explicit-type-arguments) | `::{shower, _}` — [explicit evidence](#explicit-evidence) |

## Declaring type parameters

`def`, `record`, `enum`, and `type` aliases may declare type parameters in a
bracketed list immediately after the declared name. Each parameter is an
ordinary `name` that is in scope **as a type** throughout the declaration's
body.

```agl
def id[T](x: T) -> T = x

record Box[T]
  value: T

enum Option[T]
  | None
  | Some(value: T)

type Transform[A, B] = A -> B
```

- **Several parameters.** A declaration may have several parameters
  (`def apply[A, B](…)`, `enum Outcome[T, E]`), and each must be a distinct
  name.
- **Built-in type names.** A type parameter of any declaration cannot be named
  like a built-in type (`int`, `array`, …), which a type position always reads
  as the built-in.
- **`_` in place of a name** is accepted only in a slot a method does not
  declare itself: a receiver slot (see [Generic methods](#generic-methods)) or
  a trait-parameter slot of a [derived method](traits.md#derived-methods).
- **Declarations without type parameters.** `program def` and `exception`
  cannot declare type parameters.
- **Traits and instances** declare theirs as described in
  [Traits](traits.md#declarations).

Inside the body, a type parameter may be used anywhere a type is expected — a
field type, a parameter or result type, a nested `let` annotation, or a
lambda's signature:

```agl
def singleton[T](x: T) -> array[T] =
  let single: array[T] = [x]
  single

def via-lambda[A](x: A) -> A =
  let g: A -> A = fn(y: A) -> A => y
  g(x)
```

A `var` field is mutable at every instantiation; type arguments substitute its
field type but not its mutability.

## Generic methods

A [method](functions.md#methods) on a generic type restates the type's
parameters before its own: in `def Box::map[E, U](self, …)` on `record Box[T]`,
`E` is the receiver's `T` and `U` belongs to the method.

- **Receiver slots.** For a type with `N` type parameters, the method's first
  `N` type parameters bind those receiver parameters in positional order. The
  names need not match the type declaration's names, and a method must provide
  every receiver slot.
- **`_` slots.** `_` may occupy a receiver slot the method does not use, and
  may repeat. Each `_` slot is a private rigid binding: it participates in
  receiver matching but cannot be named in the method body.
- **Own parameters.** Type parameters after the receiver slots belong to the
  method itself.
- **Builtin receivers.** A builtin receiver instead binds its parameters in
  the receiver segment (`array[E]::name`, `dict[K, V]::name`); the method's own
  list holds only its own parameters.

```agl
record Box[T]
  value: T

enum Outcome[A, B]
  | Ok(value: A)
  | Err(error: B)

def Box::get[E](self) -> E = self.value
def Box::map[E, U](self, f: E -> U) -> Box[U] = Box(f(self.value))
def Box::size[_](self) -> int = 1
def Outcome::is-ok[_, _](self) -> bool = self is Ok

program def main() -> unit =
  let box = Box(7)
  let mapped = box.map::[text](fn(value: int) -> text => "v=%{value}")
  let outcome: Outcome[int, text] = Ok(1)
  print box.get()
  print box.size()
  print mapped.value
  print outcome.is-ok()
```

At a call the receiver fixes the receiver slots: `box.map` has `E` fixed as
`int`, so inference and the `::[…]` suffix apply only to the method's own
parameters, here `U`. A bound method value follows the same rule.

A method's own `{…}` [constraint block](#constraint-blocks) follows all of its
type parameters and may constrain receiver-fixed and own parameters alike:

```agl
record Box[T]
  value: T

def array[E]::has{Eq[E]}(self, value: E) -> bool = value in self
def Box::same[E]{Eq[E]}(self, other: Box[E]) -> bool = self.value == other.value
def Box::keyed[E, K]{Hashable[K]}(self, key: K) -> dict[K, E] = {key: self.value}

program def main() -> unit =
  let box = Box(3)
  print([1, 2, 3].has(3))
  print box.same(Box(3))
  print box.keyed("three")
```

A `def` in a type scope without a `self` receiver is not a method: it has no
receiver slots, declares its own type parameters, and does not capture the
type's:

```agl
record Box[T]
  value: T

def Box::build[U](value: U) -> Box[U] = Box(value)

program def main() -> unit =
  let box = Box::build("ready")
  print box.value
```

## Type application

A generic type is **used** by applying it to type arguments, `Name[arg, …]`,
producing a distinct concrete type for each instantiation. An imported
declaration may be applied through a bare name an import tail or `use`
provides, or through a qualified name such as `lib::Box[int]`. The built-in
`array[T]` and `dict[K, V]` use the same form.

```agl
record Box[T]
  value: T

enum Outcome[T, E]
  | Ok(value: T)
  | Err(error: E)

program def main() -> unit =
  let count: Box[int] = Box(1)
  let outcome: Outcome[int, text] = Err("missing")
  let nested: Box[Box[int]] = Box(count)
  print nested.value.value
  print(outcome is Err)
```

<!-- agl-check: fragment -->
```agl
import containers::*

def unwrap(box: Box[int]) -> int = box.value
let qualified-box: containers::Box[int] = containers::Box(2)
```

## Inference and explicit type arguments

Type arguments are normally **inferred** from the argument types and the
expected (contextual) type. Each occurrence of a generic function or
constructor is instantiated independently; only the surrounding expression's
argument and result equalities connect occurrences.

- **Aliases join.** Arguments of different
  [aliases](types.md#conversion-between-aliases) of one type fix the type
  argument at their closest common ancestor, in any order. A type argument
  stated explicitly or by a method receiver is not raised. An expected type is
  not raised for [literals, branches, and constructors](types.md#conversion-between-aliases),
  while a function's arguments come first.
- **References take the other arguments' types.** A generic function,
  constructor, or operator passed as an argument is checked after the other
  arguments, so `apply(name, single, ref)` instantiates `single` at `text`
  wherever it stands.
- **Function arguments first.** A function's argument types fix its
  instantiation before an expected result type is used, so
  `let d: decimal = id(1)` instantiates `id` at `int` and then widens the `int`
  result to `decimal`.
- **Constructors take the expected type's arguments.** A generic constructor's
  arguments are checked against them, and widen to them:
  `let t: Option[decimal] = Some(1800)`. This does not apply to a
  [partial application](functions.md#partial-application).
- **Divergence fixes nothing.** A divergent argument such as `raise …`
  constrains nothing, so `id(raise Abort(message = "x"))` needs result context
  or explicit type arguments.
- **Unknown types.** Diagnostics show a type not yet known as `_`, as in
  `array[_]`; `_` cannot be written as a type.
- **Explicit arguments.** The `::[…]` suffix supplies type arguments, one per
  declared type parameter, in declaration order. On a callee it forms a typed
  call (`id::[int](9)`); without a call it instantiates a function value
  (`id::[int]`).

```agl
def id[T](x: T) -> T = x
def apply[A, B](x: A, f: A -> B) -> B = f(x)

program def main() -> unit =
  print id(5)
  print id("hi")
  let d: decimal = id(1)
  print id::[int](9)
  let next = apply::[int, int](10, fn(n: int) -> int => n + 1)
  let int-id = id::[int]
  print(int-id(next) + d)
```

### Generic functions as values

A generic `def` or field-bearing constructor used as a first-class value must
have its instantiation fixed within the expression it appears in, by one of:

- an expected function type,
- explicit type arguments,
- the other arguments and result of an enclosing higher-order call —
  including a later sibling argument.

```agl
def id[T](x: T) -> T = x
def apply[T](f: T -> T, value: T) -> T = f(value)

record Box[T]
  value: T

def build[T](factory: T -> Box[T], value: T) -> Box[T] = factory(value)

program def main() -> unit =
  let f: text -> text = id         # expected function type
  let n = apply(id, 42)            # fixed by the sibling argument
  let made = build(Box, 7)         # generic constructor as a value
  print f("via value")
  print(n + made.value)
```

A binding is an inference boundary: `let f = id` is a static error even if a
later expression calls `f`, because that use cannot specialize an
already-bound value. [Partial application](functions.md#partial-application)
infers from its fixed arguments, placeholder positions, and an expected
function type in the same way.

## Constructor type arguments

The constructors of a generic record or enum are generic too, and are inferred
like functions: from constructor arguments, the expected type, or the
surrounding expression. A fieldless member infers its enum's type arguments
from the expected type:

```agl
enum Option[T]
  | None
  | Some(value: T)

enum Outcome[T, E]
  | Ok(value: T)
  | Err(error: E)

program def main() -> unit =
  let empty: Option[int] = None              # T from the annotation
  let some = Some::[int](8)                  # T explicit
  let owned = Option[int]::Some(13)          # owner-applied
  let none = Option[int]::None
  let ok: Outcome[int, text] = Ok::[int, text](1)
  let make = Some::[text]                    # a function value
  print make("ready")
```

Explicit constructor type arguments take one of three forms:

- `Member::[…]` on an inline enum member accepts either the type parameters
  that member captures or the owning enum's full parameter list, substituted
  through the member's captured parameters: in `Outcome[T, E]`, `Ok` captures
  only `T`, so both `Ok::[int]` and `Ok::[int, text]` construct `Ok[int]`.
- `Enum[…]::Member` applies the owning enum first, under the [segment
  type-argument rule](lexical-structure.md#qualifier-chains)
  (`Option[int]::Some`); the member then takes no `::[…]` of its own.
- `Record::[…]` on a standalone record accepts only the record's own type
  parameters; a scoped one takes them after its full path (`Geo::Pair::[int]`).
  A referenced enum member is applied through its own record, never through an
  enum owner.

A field-bearing member with a required field yields a function value; a
fieldless or all-defaulted one yields the constructed value, which is not
callable ([Fieldless and all-defaulted constructor
references](expressions.md#fieldless-and-all-defaulted-constructor-references)).

## Strict parametricity

A value whose static type is a **bare type parameter** `T` is **opaque**: the
generic body may **pass it, return it, and store it**. It may also render the
value (`print`, interpolation, `as text`) and copy it, which every value
supports. `show` and `completions` reach the
[instance of the actual type](#omitted-show-and-complete-constraints), and a
[cast](#casts-of-generic-types) is decided by the actual types.
Every other operation that depends on what `T` is, is a static error:

- `==`, `!=`, and `in` — unless a [constraint block](#constraint-blocks)
  provides `Eq` for `T` (`Hashable` for `in` on a dict); ordering (`<`, `<=`,
  `>`, `>=`) never lifts,
- arithmetic,
- field access (`x.foo`) or indexing (`x[0]`),
- `is` / `is not`,
- decoding into `T` with `parse`, `try-parse`, `as`, or `as?` — unless a
  constraint block provides [`Decodable`](#decodable-type-parameters) for `T`,
  or [`Parse`](#parse-and-decodable-in-generic-code) where the source is `text`.

<!-- agl-check: error -->
```agl
def bad[T](x: T) -> bool = x == x     # static error: '==' needs 'Eq' for 'T'
```

Apart from rendering, completion, and casts, a generic definition therefore
behaves uniformly at every instantiation. A structure built around `T` — a
`Box[T]` or `array[T]` — supports every operation except those needing
`Eq`/`Hashable` on the nested `T`, such as `==` or `in` over `array[T]`.

This guarantee does not extend to a Python companion behind `extern def`,
which receives the ordinary runtime representation and is trusted to preserve
parametricity ([Python FFI](ffi.md#returns)). A `Decodable`-constrained
extern type parameter reaches its companion as a descriptor ([Type
descriptors](ffi.md#type-descriptors)).

### Omitted `Show` and `Complete` constraints

A function or method needs no `{Show[T]}` entry to render a `T`, or a value
containing one: by `show`, `print`, `render`, an interpolation hole, a cast to
`text` or a failing cast's `raw`. Nor does it need a `{Complete[T]}` entry to
call `completions` on a `T`, an `Option[T]` or an `Optional[T]`; other types
containing `T` offer no candidates and require nothing of it. The requirement is
inferred from its body and its parameter defaults, including what the generic
functions they use require, and every call or function value supplies the
instance of its own type arguments. [Traits](traits.md#show) says the same of
trait members, default bodies and contextual instances:

<!-- agl-context: record Point -->
<!-- agl-context:   x: int -->
```agl
instance Show[Point]
  def show(self) = "(%{self.x})"

def label[T](value: T) -> text = "<%{value}>"
def labels[T](values: array[T]) -> array[text] = values.map(label)

program def main() -> unit =
  print(labels([Point(x = 1)]).show())     # ["<(1)>"]
```

The inferred requirement is no part of the signature: it cannot be named, and
[`::{…}`](#explicit-evidence) lists written entries only. A function that neither
renders nor completes anything of `T` requires nothing of it.

### Constraint blocks

A **constraint block** `{…}` after a function's type parameters states which
[traits](traits.md) the function needs of them. Each **entry** applies a trait
— builtin (`Eq`, `Hashable`, `Decodable`, `Show`, `Complete`, `Parse`) or user-declared — to a type over
those parameters:

```agl
def same[T]{Eq[T]}(a: T, b: T) -> bool = a == b
def has-key[K, V]{Hashable[K]}(key: K, entries: dict[K, V]) -> bool = key in entries
```

Three terms describe how a constraint is used, here and in
[Traits](traits.md):

- A **goal** is a trait application that some use needs: `a == b` above needs
  `Eq[T]`, and a call `same(1, 2)` needs `Eq[int]`.
- **Evidence** is what satisfies a goal. For a user trait it is a
  [trait value](traits.md#trait-values); for `Decodable` it is the type's wire
  descriptor; for `Eq` and `Hashable` it is the fact itself, decided from the
  type alone.
- A **given** is an entry seen from inside its declaration: evidence the
  declaration holds for the entry's trait application, and for the trait's
  supertraits, because every caller must supply it.

**Where a block may appear.** A generic function declaration — `def`,
`extern def`, `builtin def`, or a method, including a builtin-receiver method —
may follow its type parameters with a constraint block. A
[method's block](#generic-methods) follows all of its type parameters. A
[trait member](traits.md#members), a
[derived method](traits.md#derived-methods), and an
[instance](traits.md#instances) take one too. Type declarations (`record`,
`enum`, `exception`, `type`) carry no constraints: a constraint belongs to the
operation that needs it, never to the type that carries the parameter.

**What an entry may be.** An entry is a trait applied to types over the type
parameters in scope from the declaration or its receiver; the trait is
resolved by scope like any type name
([Constraint entries](traits.md#constraint-entries)). Each of these is a static
error:

- an entry that is not a trait, has the wrong number of type arguments, or
  mentions no type parameter;
- a block on a declaration with no type parameters;
- a repeated entry, or an entry another entry already entails through its
  supertraits (`{Hashable[K], Eq[K]}`: `Eq[K]` is redundant);
- a user-trait entry on an `extern def` or `builtin def`, which may constrain
  builtin traits only.

A trait may be applied to any type over the parameters (`{Eq[array[T]]}`). A
goal is solved by the entry that spells it exactly, so that entry provides
`Eq[array[T]]` and nothing about `T`.

#### Builtin and user-trait entries

The two kinds of entry differ in what they carry and how a caller satisfies
them:

| | `Eq[T]`, `Hashable[T]` | `Decodable[T]` | `Show[T]`, `Complete[T]`, `Parse[T]` | User trait, `Display[T]` |
| --- | --- | --- | --- | --- |
| Lets the body | compare: `==`, `!=`, `in` | decode: `parse`, `try-parse`, `as`, `as?`, `ask` and `exec` targets | call `show`, `completions`, `parse` and `try-parse` | call the trait's members |
| Evidence | none at run time | the type's wire descriptor | a trait value | a trait value |
| A caller satisfies it with | a type that [qualifies](#which-types-are-eq-and-hashable), or its own given | a type with a wire form, or its own given | its own given, an instance, explicit evidence, or derivation: of `Show` for any type, of `Parse` for a `Decodable` one | its own given, an instance, or [explicit evidence](#explicit-evidence) |
| Entry may be named | no | no | yes | yes |
| [`::{…}`](#explicit-evidence) entry | must be `_` | must be `_` | an expression, or `_` | an expression, or `_` |

**`Eq` and `Hashable` entries.** `Hashable` extends `Eq`, so a `Hashable`
entry also provides `Eq`. An entry lifts the strict-parametricity restriction
on `==`/`!=` and `in` for that parameter — and for any type that mentions it,
such as `array[T]` or `Option[T]` — throughout the declaration's body,
including a method's receiver parameters. A `Hashable` entry additionally
lifts the dict [hashing operations](types.md#arrayt-and-dictk-v) on a
`dict[T, V]`.

**`Decodable` entries** are described under
[Decodable type parameters](#decodable-type-parameters), and how `Parse` relates
to them under [`Parse` and `Decodable` in generic
code](#parse-and-decodable-in-generic-code).

**User-trait entries.** The declaration holds a value of the trait for the
type, with its supertraits, and its body calls the trait's
[members](traits.md#calling-a-member) through it:

```agl
trait Display[A]
  def display(x: A) -> text

def describe[A]{Display[A]}(x: A) -> text = display(x)
def twice[A]{Display[A]}(x: A) -> text = describe(x) ++ describe(x)
```

**Named entries.** A user-trait entry may be named, `{shower: Display[T]}`: the
name is a value of `Display[T]` in the declaration's body and parameter defaults,
and it cannot repeat a parameter's or another entry's name. A
[`Show`](traits.md#show), [`Complete`](traits.md#complete) or
[`Parse`](traits.md#parse) entry may be named too; one of `Eq`, `Hashable` or
`Decodable` cannot.

#### Givens and goals

Inside a declaration with a constraint block, a goal is solved as follows:

1. **By a given or an instance.** Both compete by least alias expansion; a given
   wins a tie ([instance resolution](traits.md#instance-resolution)). For example,
   `describe(x)` in `twice` above forwards the given. A given also provides its trait's
   supertraits. Member calls and references resolve by the same rules.
2. **By derivation**, for a builtin trait: from the type, using the givens for
   the type parameters it mentions. A [`Show`](traits.md#show) or
   [`Complete`](traits.md#complete) goal that no instance matches is always derived, except
   on a function's own unconstrained `T`, which its caller supplies
   ([omitted constraints](#omitted-show-and-complete-constraints)).

A goal that none solves is a static error. So is a user-trait goal the
givens provide along two different supertrait paths; for a builtin trait the
first given providing it serves.

The caller of a function with a user-trait entry supplies the value by
forwarding its own given, by an instance, or with
[explicit evidence](#explicit-evidence).

#### Where a constraint is checked

A constraint is checked wherever its parameter is **instantiated**:

- an inferred call,
- an explicit `::[…]`,
- a method's receiver type argument,
- a function value fixed by its expected type,
- a partial application,
- a bound method value.

It is checked against the concrete type supplied there or, when that is the
caller's own type parameter, against what the caller's constraint block
provides, including the supertraits of its entries:

```agl
def same[T]{Eq[T]}(a: T, b: T) -> bool = a == b
def relay[T]{Eq[T]}(a: T, b: T) -> bool = same(a, b)   # relay's 'Eq[T]' covers the call
```

A caller parameter without a matching entry never satisfies a constraint. A caller's `Hashable`
satisfies a callee's `Eq` (its supertrait); the reverse does not.

#### Which types are `Eq` and `Hashable`

- **`Eq`** is exactly the equality [Values and
  equality](types.md#values-and-equality) defines for concrete data.
- **`Hashable`** is narrower — deeply immutable data: as `Eq`, but no field
  may be declared `var` at any depth, and an `array` or `dict` never
  qualifies.
- **Generic nominal types.** A generic nominal type satisfies either kind only
  where its type arguments do, at the parameter positions its fields use.
- **Exceptions.** An exception ancestor is disqualified when a descendant adds
  a non-qualifying field, since an ancestor-typed value may hold that
  descendant.
- **Handles.** An opaque `Session` satisfies neither kind.

### Explicit evidence

`::{…}` after a callee supplies the evidence for its constraint block by
hand, instead of leaving it to the caller's givens and visible
[instances](traits.md#instance-resolution):

```agl
trait Display[A]
  def display(x: A) -> text

record Item
  name: text

def int-shower(tag: text) -> Display[int] = Display(display = fn(x: int) => tag ++ "%{x}")
def text-shower(tag: text) -> Display[text] = Display(display = fn(x: text) => tag ++ x)

def combine[A, B]{Display[A], Display[B]}(a: A, b: B) -> text = display(a) ++ display(b)
def Item::label[T]{Display[T]}(self, x: T) -> text = self.name ++ display(x)

def partly[B]{Display[B]}(b: B) -> text =
  combine::[int, B]::{int-shower("a"), _}(1, b)   # _ resolves from partly's given

program def main() -> unit =
  print combine::{int-shower("a"), text-shower("b")}(1, "x")
  print partly::{text-shower("b")}("x")
  let f = combine::{int-shower("a"), text-shower("b")}        # a function value
  print display::{int-shower("c")}(2)                         # a trait member's own trait is first
  print Item("n").label::{int-shower("d")}(3)                 # a method call
```

- **Position.** The form follows any `::[…]` and applies to a call, a function
  value or a method.
- **Entries.** There is one entry per entry of the callee's block, in order. A
  trait member's own trait comes first, as does the implicit trait entry of a
  [derived method](traits.md#dot-selection).
- **Entry values.** Each entry is an expression whose value is a trait value
  of exactly the entry's trait, or `_` to leave that entry to resolution. An
  `Eq`, `Hashable` or `Decodable` entry must be `_`, since its evidence is
  derived.
- **Precedence.** Explicit evidence takes precedence over the givens and
  instances.
- **Checking and inference.** Entries are checked against the constraints with
  any explicit type arguments substituted. They also take part in inference:
  an entry of type `Display[int]` fixes the parameter it spells to `int`.
- **Errors.** A count other than the callee's, or `::{…}` on a callee with no
  constraints, is a static error.
- **Supertrait ambiguity.** An explicit entry settles a
  [supertrait ambiguity](#givens-and-goals): pass a value of the ambiguous
  trait as the entry.
- **Trait constructors.** Evidence for a trait with user supertraits
  (`Greeter::{named-int()}(greet = …)`) is given the same way, or taken from
  the constructing declaration's givens
  ([Construction](traits.md#construction)).

### Decodable type parameters

A `Decodable[T]` constraint lets the body decode into `T`, or a type built from it
(`array[T]`, `dict[text, T]`, `Box[T]`), with `parse`, `try-parse` and the
fallible casts `as` and `as?` — each otherwise a static error on a type
parameter. The constraint supplies the type's wire descriptor, passed implicitly:

```agl
def decode[T]{Decodable[T]}(source: text) -> T = parse(source)
def decode-all[T]{Decodable[T]}(source: text) -> array[T] = parse(source)
def from-json[T]{Decodable[T]}(raw: json) -> T = raw as T
def via[T]{Decodable[T]}(source: text) -> array[T] = decode-all(source)
```

- **Which parameters need it.** Every type parameter a decoded type mentions
  needs the constraint, including one used only phantomly (`Tag[T]`).
- **Satisfying it.** A constraint is satisfied by a concrete type with a wire
  form, or by the caller's own entry; the error for a type that has none names
  the missing `Decodable[…]` goal.
- **No default.** The type is not defaulted: the call must fix `T`, by
  argument, `::[…]` or expected type.
- **Agent and shell calls.** The constraint also serves
  [agent and `exec` targets](#decodable-agent-targets).

**Casts.** A `Decodable` constraint lets a cast read or decode into `T`
([Casts of generic types](#casts-of-generic-types)). `parse` and `try-parse`
always read the text.

**`unit`.** `unit` is decodable, so `T` may be instantiated at it. `parse` then
succeeds exactly when the text is `()`: on any other it raises
[`ValueParseError`](exceptions.md#valueparseerror), and `try-parse` returns
`Err`. A cast succeeds only from a `unit` source; any other, the text `"()"`
included, raises [`CastError`](exceptions.md#casterror). A cast whose target is
the concrete `unit` stays a static error.

**Composed targets.** A composed target with no wire form at the instantiation
(`array[T]` at `T = unit`) cannot be read: a cast to it fails with `CastError`,
`parse` with `ValueParseError`, and `try-parse` returns `Err`. `ask`, `exec`
and `ask-request` into it raise [`TypeError`](exceptions.md#typeerror), as does
passing it for a callee's `Decodable` type parameter, at the call or the creation
of the function value.

### Casts of generic types

A cast whose source or target type mentions type parameters gives what the same
cast gives at the actual type arguments, which a generic `def`, trait member,
[default body](traits.md#default-bodies) or
[contextual instance](traits.md#instances), and each lambda in them, receives
implicitly:

```agl
def convert[A, T]{Decodable[T]}(x: A) -> T = x as T
def numbers[T]{Decodable[T]}(source: text) -> array[T] = source as array[T]
def to-json[T](items: array[T]) -> json = items as json
def as-ints[T](value: Option[T]) -> Option[int] = value as Option[int]

program def main() -> unit =
  print(convert::[text, int]("42"))    # 42
  print(to-json([1, 2]))               # [1, 2]
  print(as-ints(Some(1)))              # Option::Some(value = 1)
  try
    print(as-ints(Some("one")))
  catch CastError as e =>
    print(e.message)
```

- **Failure.** A cast that would be a static error with the actual types raises
  [`CastError`](exceptions.md#casterror) naming them, or yields `None` under
  `as?`. A cast to `text`, or an alias of it, never fails for lack of a cast:
  `convert::[unit, text](())` is `"()"`.
- **Reading `text`.** A cast from `text` reads the target as
  [that cast](types.md#casting-text) does at the actual types, and accepts what
  `parse` does: a target with a `Parse` under the constraints needs nothing
  more. So `{Parse[T]}` suffices for a cast to `T`, also for a type that is not
  `Decodable`. A `Parse` instance of the target that cannot be applied, or is
  ambiguous, is a static error. A bare source may be `text`, so it too needs
  only that `Parse` where no type arguments make the target `Decodable`, as for
  a record with a function field; the cast fails for other sources unless the
  types are equal.
- **`Decodable`.** Otherwise a target that mentions a type parameter needs the
  constraint when the target or the source is a bare parameter, or the source
  is `text` or `json`. Other casts, such as `array[A]` to `array[T]` or `A` to
  `json`, decode nothing and need none.
- **Static errors.** A cast no types for the parameters could make valid is a
  static error: `42 as array[T]`, `f as T` for a function `f`, `x as unit`.
  Otherwise the two types could be equal, one could widen or narrow to the
  other, or either could be `text` or `json` and the cast then exists.

A cast that needs no types, such as `as text` or an upcast, takes none.

### `Parse` and `Decodable` in generic code

`Decodable[T]` says that `T` has a data form; [`Parse[T]`](traits.md#parse)
says that `T` can be read from text. Every `Decodable` type has a `Parse`, its
own instance or else the derived one, with one exception: a type whose own
instance has a context that does not hold has none. So where `Decodable[T]` is
given, `Parse[T]` is passed along without being written: `{Decodable[T]}` also
allows `parse` and `try-parse`, which read `T` by that `Parse`, also within
types built from `T`.

Here `Box[int]` has a data form but no `Parse`, as no instance gives
`Labelled[int]`:

```agl
trait Labelled[T]
  def label(self: T) -> text

record Box[T]
  item: T

instance box-parse[T]{Labelled[T]}: Parse[Box[T]]
  def parse(source: text, origin) = raise Abort(message = "unread")

def head-of[T]{Decodable[T]}(items: array[T]) -> T = items[0]

def load[T]{Decodable[T]}(s: text) -> T = parse(s)

program def main() -> unit =
  print(head-of([Box(item = 1)]))   # `load::[Box[int]]` is a static error
```

`head-of` accepts `Box[int]` because it reads nothing: a function takes the
`Parse[T]` only where it reads with it, in its body or in a parameter's default,
even when that argument is passed. `load` does read. Instances of a trait may be
written later, so a member with `{Decodable[U]}` always takes the `Parse[U]`,
and calling it at `Box[int]` is a static error.

A type with its own `Parse` need not be `Decodable`:

```agl
record Matcher
  matches: text -> bool

instance Parse[Matcher]
  def parse(source: text, origin) = Matcher(matches = fn(s: text) => s == source)

def load[T]{Decodable[T]}(s: text) -> T = parse(s)

def load-any[T]{Parse[T]}(s: text) -> T = parse(s)

program def main() -> unit =
  print(load::[int]("42"))
  let matcher: Matcher = load-any("a")   # `load::[Matcher]` is a static error
  print(matcher.matches("a"))
```

| Written | Allowed for `T` | Types accepted |
| --- | --- | --- |
| `{Decodable[T]}` | `parse`, `try-parse`, casts to `T` from any source, `ask`, `exec`; also for types built from `T`, such as `array[T]` | every `Decodable` type, except, for a trait member, one whose own `Parse` instance has an unmet context |
| `{Parse[T]}` | `parse`, `try-parse`, casts from `text` to `T`, for `T` itself only | every `Decodable` type, and every type with its own `Parse` |
| neither | none of these | every type |

## Invariance

Type arguments are **invariant**: an applied type matches another only when
its type arguments are equal up to [conversion between
aliases](types.md#conversion-between-aliases). No variance or subtyping applies
through a type argument, and neither does the `int` → `decimal` widening. Arrays and
dicts are shared mutable references, so accepting an `array[int]` as an
`array[decimal]` would let the callee store a fraction into the caller's
integer array:

<!-- agl-check: error -->
```agl
def halve-first(xs: array[decimal]) -> unit =
  xs[0] := xs[0] / 2

program def main() -> unit =
  let counts: array[int] = [3, 4]
  halve-first(counts)   # static error: expected 'array[decimal]', got 'array[int]'
```

Annotating the value at the type it is used as works, because each `int`
element widens as the literal is built: `let amounts: array[decimal] = [3, 4]`.
Likewise `Box[int]` and `Box[decimal]` are unrelated types, and `array[int]` is
not assignable to `array[json]` (use `as json`).

## Recursive generic functions

A generic function with an omitted result annotation can infer through direct
or mutual recursion when each recursive call uses the caller's type parameters
unchanged and in declaration order:

```agl
def last-of[T](values: array[T], index: int) =
  if index + 1 < values.size() => last-of(values, index + 1) else => values[index]
```

In a function body, a recursive call at a different instantiation — growing,
fixing, or permuting type arguments — requires an explicit result annotation.
So do mutually recursive generic functions whose results are different
[aliases](types.md#conversion-between-aliases) of one type, or `int` and
`decimal`.
Parameter defaults are checked after inference and are not subject to this rule.

## Recursive generic types

A generic record or enum may reference itself, directly or through other
declarations, under the [recursive types](types.md#recursive-types) rules. The
self-reference's type argument may be a different type built from the
parameter (polymorphic recursion), combining any parameters, containers, and
other generic declarations; each reference in a mutually recursive group may
recurse at a different argument:

```agl
record Pair[A, B]
  first: A
  second: B

enum Perfect[T]
  | Single(value: T)
  | Succ(next: Perfect[Pair[T, T]])

def depth[T](p: Perfect[T]) -> int =
  case p of
    | Single() => 0
    | Succ(next) => 1 + depth(next)   # recurses at Perfect[Pair[T, T]]

program def main() -> unit =
  let level0: Perfect[int] = Single(1)
  let level1: Perfect[int] = Succ(Single(Pair(1, 2)))
  print(depth(level0) + depth(level1))   # 1
```

Each `Succ` layer doubles the payload type. [Inhabitation](types.md#inhabitation)
applies as for any recursive type: `Single` is the base case that makes
`Perfect[T]` constructible for every `T`. Values are constructed, matched,
compared, and folded like those of any other recursive type; `depth`, with its
annotated result, recurses at each new instantiation.

## The finite-schema boundary

A recursive generic type is unrestricted as a value, but four kinds of
position require the instantiations a type reaches to close finitely:

- **A decoding target** — any type that must be `Decodable`: a JSON-decoded
  `ask`/`exec` response type ([Agent calls](agent-calls.md)), the target of
  `parse`, `try-parse`, or a fallible `as` or `as?` cast
  ([Expressions](expressions.md#casts-as-and-as)), and a type argument for a
  [`Decodable`-constrained](#decodable-type-parameters) parameter.
- **A host parameter type** other than `text`: a `program def` value parameter
  ([Host environment](host-environment.md#program-arguments)), a
  [`@param`](attributes.md#function-parameters) parameter, or a
  [`@param`](attributes.md#module-parameters) binding.
- **An `extern def` parameter or result** ([Python FFI](ffi.md)).
- **A rendering or reading that reaches an instance needing evidence** of its
  type arguments: a `Show` instance needing more than `Show`, as for a
  `{Complete[T]}` constraint or a [generic cast](#casts-of-generic-types) in
  `show`, or a `Parse` instance with a context, as
  `instance[T]{Parse[T]} Parse[Box[T]]`.

The first two derive a **finite JSON Schema**; the FFI requires the same
closure without deriving one, except for a type a `Decodable` entry names
([type descriptors](ffi.md#type-descriptors)), which derives one like an `ask`
target.

Uniform recursion (`Tree[T]` referencing `Tree[T]`), permutation (`Swap[B, A]`
referencing `Swap[A, B]`), and argument-constant recursion (`R[int]`
referencing `R[T]`) reach finitely many concrete shapes. A growing reference
like `Perfect[T]`'s reaches infinitely many (`Perfect[int]`,
`Perfect[Pair[int, int]]`, …), so a type reaching it has no finite schema and
is rejected at that use site:

<!-- agl-check: error -->
```agl
record Pair[A, B]
  first: A
  second: B

enum Perfect[T]
  | Single(value: T)
  | Succ(next: Perfect[Pair[T, T]])

program def main() -> unit =
  let bad: Perfect[int] = AgentPi().ask("Give me a value.")
  # static error: 'ask' needs 'Decodable[Perfect[int]]', which does not hold:
  # type 'Perfect[int]' cannot be used as a decoding target: its recursive
  # instantiations never close, so it has no finite JSON schema.
```

A cast `source as Perfect[int]` reports the same unsolved `Decodable` goal.

The fourth position needs the instance's evidence for every type rendered or
read, so it is rejected only where a type nesting itself at growing arguments,
as `Perfect` does, reaches such an instance at a type made of its parameters.
That holds even where the evidence would be the same at every level, or the
growing argument is never shown or read. Arguments that grow only as written,
through a type alias (`Node[Same[T]]` within `Node[T]`, for `type Same[T] = T`),
count too. It is also rejected where an instance that could apply within the
type is written through an alias that grows, or through an alias of a part
within which something grows. A given reads the components such a type names in
its own fields; one for a component nested two or more levels down
(`Parse[Grow[array[array[T]]]]`, for a `Grow[T]` holding `Grow[array[T]]`) is
ignored. The error is at the rendering or reading, or at the call that supplies
the type argument. A field of an exception, which renders by the exception's
run-time type, and a value in a host message (such as a REPL echo) are then
written as `<TypeName>`. So is evidence that would contain itself: a `Show`
needing a `Complete` that needs that same `Show`.

Nothing else about `Perfect[int]` is restricted: it can be constructed, matched,
compared, passed, returned, rendered (subject to the fourth position's limits),
and converted **to** `json` (a finite runtime value always converts).

## Decodable agent targets

`ask`, `ask-request`, a session's `ask` and `exec` accept a target built from
[`Decodable`-constrained](#decodable-type-parameters) type parameters. The entry's
descriptor is the call's output contract, so a call has the schema, format
instructions, `format`, `strict-json` and `parse-error-retries` semantics, and
the `unit` form of its instantiation of `T` (see
[`ask`](agent-calls.md#target-types-types-as-contracts) and
[`exec`](shell-execution.md#exec-the-commands-output)):

```agl
def ask-all[T]{Decodable[T]}(prompt: text) -> array[T] = ask(prompt)
def run[T]{Decodable[T]}(command: text) -> T = exec(command)
def request[T]{Decodable[T]}(agent: Agent, prompt: text) -> AgentRequest =
  agent.ask-request::[T](prompt)
```

- **The constraint is required.** Without it the target is an unsolved
  `Decodable[…]` goal, a static error.
- **No default.** A constrained parameter is never defaulted: `ask` and `exec`
  default to `text` only for an otherwise unconstrained call-site target.
- **Options.** Options that depend on the target are checked statically when
  it is concrete. For a target built from a constrained parameter, an option
  the instantiation does not accept raises `RangeError` at the call instead,
  and the [`noop-parse-retries`](warnings.md#catalog) warning is not issued
  (see [`ask`'s options](agent-calls.md#named-parameters)).

## Erasure

Generics attach **no run-time type information** to values: one generic body,
and one generic constructor, serves every instantiation, and there is no
reflection over a value's type arguments.

Evidence is what a generic body does receive: the trait value of a user-trait,
`Show`, `Complete`, or `Parse` constraint,
[inferred](#omitted-show-and-complete-constraints) ones included, a `Decodable`
entry's type descriptor, and the types a [cast of generic
types](#casts-of-generic-types) depends on are passed at run time, as implicit
leading arguments, so the body can use them. It is data the caller supplies, not
information read from a value. `Eq` and `Hashable` entries pass nothing: they
are decided from the type alone ([Builtin traits](traits.md#builtin-traits)).

## See also

- [Types](types.md) — applied types, type aliases, recursive types.
- [Functions](functions.md) — generic function declarations, partial
  application.
- [Bindings and scope](bindings-and-scope.md#overload-sets-shadowing-and-ambiguity)
  — unqualified member ambiguity, shadowing of constructors.
- [Pattern matching](pattern-matching.md#patterns-on-generic-nominal-types) —
  bare names in patterns, patterns on generic types.
