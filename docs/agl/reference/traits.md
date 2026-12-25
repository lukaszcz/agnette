# Traits

A trait names a capability a type may provide, as a set of **members**: function
signatures the capability supplies. An [instance](#instances) provides a trait for
a type, a [constraint](#constraint-entries) requires one of a type parameter, and a
[trait value](#trait-values) holds one function per member.

```agl
trait Display[A]
  def display(self) -> text

instance Display[int]
  def display(self) = "#%{self}"

def twice[A]{Display[A]}(x: A) -> text = x.display() ++ display(x)

program def main() -> unit = print(twice(7))
```

## Declarations

```agl
@doc("Types that can be compared for order.")
trait Ordered[A]

trait Sortable[A] extends Ordered[A], Eq[A]

scope Kit
  trait Showable[A]
end Kit

trait Kit::Weighed[A]
```

A trait takes a mandatory, non-empty type-parameter list, an optional
[`extends`](#supertraits) list of distinct trait applications, each mentioning one
of the trait's own type parameters, and an optional [member](#members) block.
`trait` and `instance` are [reserved words](lexical-structure.md#keywords). `@doc`
and `@allow` are the only attributes a trait accepts.

A trait shares its type namespace with records, enums, exceptions, and type
aliases, so it is declared, exported, imported (`import … hiding`, `use`),
renamed, and qualified like them, a name declared twice in one scope is an
error, and a trait at the module root cannot take a [reserved type
name](types.md#declaration-validity).

A trait opens a same-named scope that holds its members and the declarations
written at its path: `def Display::describe(x: int) -> text` declares an ordinary
function reached as `Display::describe`, and a `def Display::f(self, …)` a
[derived method](#derived-methods).

In the REPL, redeclaring a trait or an instance follows the
[redeclaration rules](types.md#repl-trait-and-instance-redeclaration).

## Members

```agl
trait Display[A]
  @doc("Renders a value.")
  def display(self) -> text
  def join[B](self, sep: B) -> text
```

A member is a `def` signature in an indented block under the trait, declared at
`Trait::member`. It is a function generic over the trait's type parameters, then
its own, whose first constraint is its trait.

- **Parameters.** Every parameter and the result type must be annotated, except a
  leading [`self`](#the-self-parameter). Parameter defaults are checked against
  their parameter types.
- **Type parameters and constraints.** A member takes its own type parameters and
  constraint block beside the trait's; its own type parameters must differ from
  the trait's. A constraint that another entry of the member, or the trait itself,
  provides as a supertrait is redundant; an entry that itself provides the trait
  as a supertrait is not.
- **Rendering.** `show` applies to values of the member's own type parameters with
  no `{Show[T]}` entry, and writes them as the [`Show`](#show) of the type each
  call picks does.
- **Name.** The name follows the [member naming rules](#member-names). It must
  differ from its siblings' and from every member of the trait's
  [supertraits](#supertraits).
- **Attributes.** `@doc`, `@allow`, `@arg-pos`, `@arg-std`, `@arg-named`, `@exempts`
  and `@shell-quoted` apply to a member as to any `def`; `@param` and `@extern-name`
  do not.
- **Body.** A member may have a [default body](#default-bodies).

A `builtin trait` declares exactly the members of the host-known trait it names; `Eq`,
`Hashable` and `Decodable` have none, [`Show`](#show) has `show`,
[`Complete`](#complete) has `completions` and [`Parse`](#parse) has `parse`.

### The `self` parameter

```agl
trait Monoid[A]
  def empty() -> A
  def combine(self, other: A) -> A
  def merge(left: A, right: A) -> A

instance Monoid[int]
  def empty() = 0
  def combine(self, other) = self + other
  def merge(left, right) = left + right

program def main() -> unit =
  print(1.combine(2))
  print(combine(1, 2))
  print(merge(1, 2))
```

A member whose first parameter is named `self` is a **self-member**. That `self`
is special:

- Its type is the trait's first type parameter, so its annotation may be omitted;
  a written one must be exactly that parameter (`self: A` in `Monoid[A]`).
- It is positional-only and takes no default.
- The member is a [trait method](#trait-methods): `x.combine(y)` selects it on a
  receiver `x` of any type the trait applies to, and passes `x` as `self`.

A self-member is otherwise an ordinary member: it is also called as
`combine(1, 2)` or `Monoid::combine(1, 2)`, and instances and trait values define
it like any other. A member that does not lead with `self` is never selected by
dot notation, whatever its parameter types: `1.merge(2)` is an error. A `self`
that is not the first parameter is an ordinary parameter and needs an annotation.

A leading `self` marks a receiver in three kinds of declaration:

| | [Method](functions.md#methods) | Self-member | [Derived method](#derived-methods) |
| --- | --- | --- | --- |
| Written | `def Type::f(self, …) = …` | `def f(self, …)` in the member block of `trait T[A, …]` | `def T::f(self, …) = …` |
| Type of `self` | `Type` | `A`, the trait's first type parameter | `Self`, an implicit type parameter constrained by `T[Self, …]` |
| Defined | once, by its body | by each instance or trait value; a default body is optional | once, by its body |
| `x.f(…)` selects it | by the static type of `x` | when `T` applies to the type of `x` and that type has no own field or method `f` | as a self-member |
| Bare name `f` | not injected | [injected](#calling-a-member) with `T` | not injected |

### Calling a member

A member is reached

- by its path, `Display::display(x)`;
- by its bare name, `display(x)`, wherever its trait is reached: declared in the
  scope, imported (`import k::Display`, `import k::*`), brought by `use`, or renamed;
- by dot notation: `x.display()` for a [self-member](#the-self-parameter)
  ([Trait methods](#trait-methods)), and `s.display(x)` on a
  [trait value](#trait-values) `s`.

Whichever spelling is used, the call needs evidence of the member's trait: a call
`display(1)` needs a `Display[int]` that a [given](generics.md#constraint-blocks) of
the enclosing declaration, an instance ([instance resolution](#instance-resolution))
or [explicit evidence](generics.md#explicit-evidence) provides, and is a type error
while none does; [`Show`](#show), [`Complete`](#complete) and, for a `Decodable`
type, [`Parse`](#parse) are also derived. On a trait value, the value itself
is the evidence.

The bare name is injected by the same rules as
[enum members](scopes.md#injected-enum-members): an own declaration of the name
wins, hiding the trait removes its members, and a trait inside a scope region
injects only where the trait itself is bare. Two kinds of name outrank an injected
member, which is then reached as `Trait::name` or by dot notation:

- a built-in call or type (`ask`, `print`, `Abort`, `ShellResult`): the bare name
  keeps meaning the built-in function or constructor;
- a declaration of that name beside the trait: where a module declares
  `trait Display[A]` with a member `display` and a function `display`, bare `display` is the
  function, in that module and wherever it is imported.

### Member names

```agl
infixl +++ at 30

trait Cat[A]
  def +++(self, other: A) -> A

def Cat::<<>>(self, other: Self) -> Self = other +++ self

instance Cat[int]
  def +++(self, other) = self * 10 + other

program def main() -> unit =
  print(1 +++ 2 +++ 3)
  print(Cat::+++(4, 5))
  print(Cat::<<>>(4, 5))
```

A member, a [derived method](#derived-methods) and a member defined in an
[instance block](#instance-blocks) are named under the same rules as a function
or method of that shape ([function names](lexical-structure.md#identifiers)), so
a name is valid for one exactly when it is valid for the other:

- A member may be named after a built-in type, as any function beneath a scope
  may; its bare name is then [not injected](#calling-a-member).
- An operator name is legal. It is reached as `Trait::+++`, bare where the member
  is [injected](#calling-a-member), and as an infix operator when the declaring
  module gives it a fixity. An operator-named member or derived method cannot be
  selected with dot notation.
- A derived method is not injected; `use` brings it in bare, and then infix where
  its module gives it a fixity.
- A name that is a reserved token (`==`) cannot be declared.

### Default bodies

```agl
trait Display[A]
  def display(self) -> text
  def display-twice(self, sep: text = "|") -> text = self.display() ++ sep ++ self.display()

instance Display[int]
  def display(self) = "#%{self}"

def bracket(prefix: text) -> Display[int] = Display(display = fn(x: int) => prefix ++ "%{x}")

program def main() -> unit =
  print(1.display-twice())
  print(bracket("<").display-twice(1))
```

A member declared with `= body` has a default body. An
[instance block](#instance-blocks) or a [construction](#trait-values) may omit the
member, which then runs the default body on the value being built, or define its
own function; omitting a member without a default body is an error. Parameter
defaults of the member are unaffected: they apply at each call.

The body is checked once, with the trait itself as a given, so it calls the
trait's members, including those with defaults, through that given. It may use the
member's own type parameters and constraints, and must have the declared result
type. It is a function of the module that declares the trait, so it sees that
module's bindings wherever the trait is constructed.

A default body renders values of the trait's type parameters through the
[`Show`](#show) of the types the trait value is built at, with no constraint:
`def describe(self) -> text = "a " ++ show(self)`.

## Instances

```agl
trait Display[A]
  def display(self) -> text

record Box[T]
  value: T

instance Display[int]
  def display(self) = "%{self}"

instance[A]{Display[A]} Display[array[A]]
  def display(self) = "[" ++ self[0].display() ++ "]"

instance display-box[B]{s: Display[B]}: Display[Box[B]]
  def display(self) = "Box(" ++ s.display(self.value) ++ ")"

instance def display-text: Display[text] = Display(display = fn(x: text) => x)

program def main() -> unit =
  print display-box::{display-text}.display(Box(value = "a"))
```

An instance declares that a type provides a trait. It is a root declaration of a
module or scope region; it is not allowed inside a nested block. Forms:

- `instance Head` and `instance[Ps]{Cs} Head` are unnamed. In the second form the
  context `{Cs}` (a constraint block) is optional.
- `instance name: Head` and `instance name[Ps]{Cs}: Head` are named. `name` is a
  plain name, and a context entry may be named as in a function's constraint block.
  A name that is a reserved call name is an error.
- `instance def name[Ps]{Cs}: Head = expr` is a named instance given as the value of
  its trait application.
- The first two forms (unnamed and named) may be followed by an indented block of member
  definitions, `def member(params) -> result = body`. A member's own type parameters
  and constraint block follow its name.

`Head` is an application of a user trait, of [`Show`](#show), [`Complete`](#complete) or
[`Parse`](#parse), possibly through a type alias; `Eq`, `Hashable` and `Decodable` have no user instances. A named
instance is a declaration in the value namespace of its scope; an unnamed one cannot
be named. `@doc` and `@allow` are the only attributes an instance, an instance
member, or a parameter of an instance member takes; parameters of instance members
have no zones.

An instance is declared in the module that declares its trait, or that declares
a type occurring as the head type of one of its arguments: a record, enum,
exception or trait type, or a [type alias](types.md#type-aliases). An argument
written through an alias belongs to the module of the outermost alias, not to that
of the type the alias names; an alias of the whole trait application does not
matter. Built-in types, function types, `unit` and type parameters have no module,
so only the trait's module may give them instances.
Scope regions do not matter, and a program's entry file and the REPL entries are
one module. A package's tests are not a home for its types.

To give an imported type an instance of an imported trait, declare an
[alias](types.md#type-aliases) of the type and give the instance to the alias, or
pass a [trait value](#trait-values) as [explicit evidence](generics.md#explicit-evidence).

Every instance of a loaded module applies program-wide: `import`, `use`,
`hiding` and `export` do not affect it. A named instance's name is an ordinary
declaration, which they select like any other.

The header is checked:

- every type parameter occurs in the head;
- every context entry is strictly smaller than the head (fewer type constructors
  and variables) and mentions no variable more often than the head does;
- a context entry that another entry provides as a supertrait is redundant;
- no two instances of the program have heads that unify, that is, whose variables
  could be chosen to make the heads equal. Aliases count: `Display[int]` and
  `Display[Count]` for `type Count = int` are two heads, and `Display[T]` unifies
  with both.

The first two checks read the head with its aliases expanded.

### Instance blocks

A block is the member form of the trait's constructor with the head's arguments
substituted. Each member is defined once, by the trait member's name, with the
trait member's parameter names, a leading `self` included, and count, and no
defaults. Annotations may be omitted; one that is written must equal the member's
substituted type.

- A member with a [default body](#default-bodies) in the trait may be left out,
  and the block itself may then be absent.
- A member the trait does not declare, a duplicate member, and a missing member
  without a default are errors.
- A member of a supertrait is defined by the supertrait's own instance, not here.
- A polymorphic member restates its own type parameters and constraints in order,
  after substituting the head's arguments and renaming the member's type
  parameters as needed. An entry is restated even if substitution makes it closed
  or another entry now entails it.

A member body sees the instance's context entries as givens, and its own constraint
entries as givens of the member.

Every supertrait entry of the head is resolved where the instance is declared, from the
instance's context, an instance ([instance resolution](#instance-resolution)), or by
derivation of a builtin trait, and stored in the value; an unprovided supertrait is an error.

An `instance def` value is checked against its head under the instance's context
entries as givens.

### Instance resolution

A goal for a user trait `Display[T]`, or for [`Show`](#show), [`Complete`](#complete) or [`Parse`](#parse), arises where a call, a
trait constructor or an instance needs the evidence of a trait application: a call
of a function with `{Display[T]}` or of a member (`display(x)`), a construction of a
trait with supertraits, the context of an instance, and a `_` in explicit evidence
`::{_}`. It is solved in order:

1. By the enclosing declaration's givens, when one provides it. A goal reached through two
   supertrait paths is ambiguous.
2. By an instance whose head the goal matches, among all instances of the program. A goal
   matches a head when substituting the instance's type parameters makes them equal, after
   expanding aliases of the goal where the head does not write them
   ([aliases](#aliases-in-goals)); the goal's own type variables are constants, so the goal
   `Display[T]` for a parameter `T` matches only `instance[A] Display[A]`, not
   `Display[int]`. The match that expands least is applied, and the entries of its context
   are goals solved the same way.
3. By derivation, for a [`Show`](#show) or [`Complete`](#complete) goal, or a
   [`Parse`](#parse) goal of a `Decodable` type, that no instance head matches. A matching
   instance whose context fails is an error. A function's own unconstrained `T` is not
   derived: its caller supplies it
   ([omitted constraints](generics.md#omitted-show-and-complete-constraints)).

```agl
trait Display[A]
  def display(self) -> text

instance Display[int]
  def display(self) = "%{self}"

instance[A]{Display[A]} Display[array[A]]
  def display(self) = "[" ++ display(self[0]) ++ "]"

def twice[A]{Display[A]}(x: A) -> text = display(x) ++ display(x)

program def main() -> unit =
  print(display([[1]]))
  print(twice(2))
```

Here `display([[1]])` uses the array instance twice and the `int` instance once.

#### Aliases in goals

A goal is matched as written first. Failing that, the aliases in its arguments are expanded
one step at a time, down to the types they are defined from, and the matching instance
needing the least expansion is used:

```agl
trait Display[A]
  def display(self) -> text

type Count = int
type Total = Count

instance Display[int]
  def display(self) = "%{self}"

instance Display[Count]
  def display(self) = "%{self} items"

program def main() -> unit =
  let total: Total = 3
  print(total.display())
  print([total][0].display())
  print((total + 1).display())
```

The first two calls use the `Count` instance; `total + 1` is an `int`, so the third uses the
`int` one.

- Expansion only removes aliases: an instance for `Display[Count]` does not apply to an `int`.
- A type parameter of a head stands for the argument as written, aliases included, and so do
  the goals of the instance's context. One occurring several times stands for the closest
  common type of its arguments.
- Two matches neither of which expands at least as little as the other in every position are
  ambiguous: with instances for `Display[Pair[Count, int]]` and `Display[Pair[int, Count]]`,
  a goal for `Pair[Count, Count]` is an error.
- Givens compete with instances in the same way, and win when both need the same expansion.
  Givens of `Eq`, `Hashable` and `Decodable` ignore aliases.
- [Trait types](#trait-types) are exact: `Display[Count]` and `Display[int]` are different
  types.

A goal that fails is an error:

- No given and no instance solves it: the error names the goal, or the context
  goal of the instance that failed. If the goal mentions a type parameter of the
  enclosing declaration, the error suggests adding it to the declaration's
  constraint block, so that callers supply it; the call is otherwise fixed with
  `::{…}`.
- Its type is still unknown when the call is complete: annotate, or write the
  type arguments `::[…]` or the evidence `::{…}`.

The evidence an inner goal needs comes from the caller's givens when it mentions the
declaration's own type parameters; a goal over closed types, or over types built from the
parameters, is solved where it is written, in the module of the declaration, whoever
calls. A default member body and an instance body likewise resolve in the module that
declares them. Only the outermost call site decides a goal that the callee defers by
constraint: the evidence travels with each call and is never found again by a callee.

### Instances as values

A named instance is also a value in its scope. A context-free one has the type of its
head, so `display-int.display(1)` and `let s: Display[int] = display-int` read it. One with a
context is referenced like a generic function value without value parameters: its
context entries come from the givens in scope, or from explicit evidence
`display-box::{display-int}`, and its type parameters from the expected type or from explicit
type arguments `display-box::[int]::{display-int}`. A reference without a providable
context is an error. An unnamed instance has no name to refer to it by.

A context-free instance is built when its module initialises, after the instances and
constants its value reads. A block instance with a context may be built once and shared by
references that give it the same context, since building one has no effects; an
`instance def` with a context is evaluated at each reference.

The value of an `instance def` is a
[constant expression](bindings-and-scope.md#constant-expressions) extended with lambdas,
function references and instance references: calls and effects are rejected, and an instance
value that reads itself is a static error. A lambda it holds, and the member bodies of a block
instance, are not evaluated until called, so they may name any instance or binding of the
module, itself and later ones included.

## Trait types

A trait is valid in any type position: `def f(x: Display[int])`, a field, an
element type. The type is a non-data handle. It is never `Eq`, `Hashable` or
`Decodable`, and `case`, `is`, `with`, `as` and `==` on a value of it are
errors. A trait takes its full parameter list as a type.

A trait type's arguments are **exact**: aliases there, at any depth, are neither
[converted nor joined](types.md#conversion-between-aliases). With
`type Name = text`, `Display[Name]` is not `Display[text]`, and a type parameter
met in such an argument is inferred as exactly the alias written there. Other
arguments only convert to it: with `u: U` and `c: Display[U]`, a `Display[Name]`
and a `text` give `U` = `Name`; a `Display[Name]` and a `Display[text]` are an
error.
An argument is **stated** when an annotation or explicit `::[…]` writes it, or a
value of known type carries it, also through generic functions. The result of a
generic call used directly as an argument or element states no argument of its
own: with `def displaying[T](x: T) -> Display[T]`,
`[displaying(name), displaying(ref)]` is an `array[Display[text]]`, while the
same two calls bound by `let` first state `Display[Name]` and `Display[Ref]`,
and are rejected.

## Trait values

```agl
trait Display[A]
  def display(self, width: int = 0) -> text

def int-shower(prefix: text) -> Display[int] =
  Display(display = fn(x: int, width: int) => prefix ++ "%{x}")

program def main() -> unit =
  let s = int-shower("n=")
  print(s.display(1))
  print([1, 2].map(fn(i) => s.display(i)))
```

A trait value holds one function per member.
An [instance](#instances-as-values) is one; the trait's constructor builds one by
hand.

A trait value is an opaque handle: it renders as `<Display>` wherever it occurs,
type arguments erased, `copy` and `shallow-copy` return it as is, and it has no
equality and no JSON form. It crosses the [extern boundary](ffi.md) as an opaque
handle that decodes back to the identical value.

### Construction

The trait's constructor is a value like a record's, with named-only fields:
`Trait(member = f, …)` names every member, each a function of the member's
declared parameter types and result. The argument's own parameter names are free.
The trait's parameters are inferred from the members and the expected type, which
types a lambda's omitted parameters.

- A member omitted from a construction takes its [default body](#default-bodies).
- A member with type parameters or constraints of its own is supplied as
  [described below](#polymorphic-members).
- A trait without members is built by `Marker()` or the bare `Marker`.
- An alias of a trait constructs like a record alias (`type IntShow = Display[int]`,
  then `IntShow(display = …)`), and an applied owner (`Display[int]::Display(…)`) supplies
  the type arguments exactly as for a record, so it admits no further ones.
- A trait constructor is never a pattern or an `is` candidate. A built-in trait
  without members has no constructor.

As a value the constructor is the bare name where an expected type fixes the
parameters (`let make: ((int) -> text) -> Display[int] = Display`), or `Display::[int]`
with explicit type arguments; `Display(display = ?)` is a partial application.

The constructor of a trait with supertraits takes the evidence of each, as a
constraint on the constructor: from the enclosing declaration's givens, or by
hand, `Greeter::{named-int()}(greet = …)`. The constructor *value* (the bare
name, or its partial application) captures that evidence when it is made, as a
generic function value does.

### Member calls

`s.m(…)` calls the member `m` of a trait-typed value `s`, or of one of its
supertraits, with the member's declared header: named arguments, zones and
parameter defaults apply, and defaults run at each call that omits them. `s` is the
evidence, not an argument: a [self-member](#the-self-parameter) takes its `self`
as an ordinary first argument, `s.display(1)`.

`s.m` without a call is an ordinary function value of the member's full parameter
list that keeps `s`, and `s.m(1, ?)` a partial application of it. A member with
constraints of its own takes them as `s.m::{…}(…)`, whose entries supply only
those: `s` is the member's trait entry.

### Polymorphic members

```agl
trait Reader[A]
  def read[T]{Decodable[T]}(owner: A, source: text) -> T

def decode-source[T]{Decodable[T]}(owner: int, source: text) -> T = parse(source)

def by-reference() -> Reader[int] = Reader(read = decode-source)
def by-lambda() -> Reader[int] = Reader(read = fn(owner, source) => parse(source))
```

The argument for a member with its own type parameters or constraints is checked
against the member's scheme: its type parameters are rigid and its constraints are
givens. It must be a lambda or a declared or built-in function reference (`put = print`),
optionally applied to type arguments or evidence (`dump-as::[int]`). The member's
type parameters cannot appear in the trait's own arguments and are not in scope
inside the argument expression: use other types in annotations or leave them off.
A constructor with such a member is not a function value (`Reader::[int]`), and
the member cannot be given or left to a partial application (`Reader(read = ?)`).

The caller supplies the member's own evidence at each call (`r.read::[int](0, "41")`).
A function reference's explicit evidence is evaluated at construction, except for
entries that read the member's own evidence. Those entries run at each member call
and cannot `return`, `break`, or `continue` to a target outside the entry.

## Trait methods

A trait method is called with dot notation, `x.f(…)`, on a receiver of any type
its trait applies to. It is either a [self-member](#the-self-parameter), which
each instance defines, or a derived method, which is defined once for all of
them.

### Derived methods

```agl
trait Display[A]
  def display(self) -> text

instance Display[int]
  def display(self) = "#%{self}"

def Display::shout(self) -> text = self.display() ++ "!"

def Display::framed(self, left: text = "<", right: text = ">") -> text =
  left ++ display(self) ++ right

def Display::banner(message: text) -> text = "== " ++ message ++ " =="

def loud[A]{Display[A]}(x: A) -> text = x.shout() ++ x.framed(right = "]")

program def main() -> unit =
  print(loud(7))
  print(Display::shout(8))
  print(Display::banner("hi"))
```

`def Trait::f(self, …)` declares a **derived method** of `Trait`: a function with an
implicit type parameter `Self`, the type of `self`, and an implicit leading
constraint `Trait[Self]`. Its body calls the trait's members, and those of its
supertraits, through that constraint, and may name `Self`. A `def Trait::g(…)`
without `self` is an ordinary scoped function, reached as `Trait::g`.

- Declaring a type parameter named `Self` is an error, and an annotation on `self`
  must be `Self`.
- A derived method may not reuse the name of a member of its trait.
- A derived method may also be declared for a builtin trait
  (`def Eq::same(self, other: Self) -> bool = self == other`).

For a trait of `n` parameters, the method's first `n - 1` type parameters bind the
trait's second to `n`-th parameters in order, and `_` binds one the method does not name.
Further type parameters, and the constraint block, are the method's own; the block may
name `Self`, but an entry repeating the implicit trait entry is an error, as is a
member's entry repeating its trait.

```agl
trait Convert[A, B]
  def convert(self) -> B

record Pair[X, Y]
  first: X
  second: Y

instance Convert[int, text]
  def convert(self) = "#%{self}"

def Convert::twice[B](self) -> array[B] = [convert(self), convert(self)]

def Convert::pair[B, C](self, other: C) -> Pair[B, C] =
  Pair(first = convert(self), second = other)

def twice-as-text[A]{Convert[A, text]}(x: A) -> array[text] = x.twice()

def pair-with-flag[A]{Convert[A, text]}(x: A) -> Pair[text, bool] = x.pair::[text, bool](true)

program def main() -> unit =
  print(twice-as-text(1))
  print(pair-with-flag(2).first)
```

A derived method is not injected as a bare name: it is called with dot notation or
by its qualified path, `Display::shout(x)`, as a function whose type parameters are
`Self`, those it binds, and its own, in that order, and whose first constraint entry
is the trait. Its declaration is visible where a method's is
([Method selection](functions.md#method-selection)): where its module is reached by an import route.

### Dot selection

```agl
trait Display[A]
  def display(self) -> text
  def pad(self, width: int = 4) -> text

trait Ord[A] extends Display[A]
  def compare(self, other: A) -> int

instance Display[int]
  def display(self) = "#%{self}"
  def pad(self, width) = "%{self}:%{width}"

instance Ord[int]
  def compare(self, other) = self - other

def largest[A]{Ord[A]}(x: A, y: A) -> text =
  if x.compare(y) > 0 => x.pad(2) | else => y.display()

program def main() -> unit =
  print(largest(3, 9))
```

When `x.f` has no visible field or method named `f` in the own level of the type of
`x`, the trait level is considered; on a trait-typed receiver the own level is the trait
value's members ([Member calls](#member-calls)).

**Applicable traits.** For a receiver whose type is `R`, a trait applies when

- the trait is [`Show`](#show) or [`Complete`](#complete), which every type has,
- the trait is a builtin trait (`Eq`, `Hashable`, `Decodable`) that holds for `R` by
  derivation, by its structure or, for a type variable inside `R`, by a constraint of the
  enclosing declaration (`1.same(1)`, or `x.same(x)` for `x: array[A]` under `{Eq[A]}`,
  given a derived method `Eq::same`);
- a constraint of the enclosing declaration, or a supertrait of one, has `R` as its first
  argument, or
- an [instance](#instances) declared in the using module or a module it depends on has `R`
  as the first argument of its head (every loaded instance, in the entry file and the
  REPL). A parameterised head covers every instantiation (`instance[A]{Display[A]}
  Display[array[A]]` applies to `array[int]`).

**Candidates.** The candidates are the self-members and the derived methods named `f`
of the applicable traits that are visible: a derived method where its declaration is
reached by an import route, a self-member where its trait is. Exactly one candidate is
selected, and a qualified call (`Display::shout(x)`) selects one. Several are ambiguous:
two traits, two routes to differently declared methods, or one trait applying to several
owning enums.

**`Show` and `Complete` come last.** The methods of the traits every type has,
[`Show`](#show) and [`Complete`](#complete), their derived methods included
(`def Show::f(self)`), are candidates only when the receiver has no own method and no other
trait's method of that name applies. A trait of your own named `Show` does not hide the
builtin one's method: `x.show()` on a receiver your trait does not apply to selects the
builtin.

**Enum member receivers.** The receiver is seen first as itself; for an enum member
record, when the trait does not apply to the record, it is then seen as each owning enum,
and the receiver widens to the enum a trait applies to, as for the enum's own methods
([Enum member receivers](functions.md#enum-member-receivers)). A trait applying to the record itself is therefore
selected there even if it also applies to the owning enum, so a record's own instance wins
over its enum's, and one generic instance covering both selects the record.

**No applicable trait.** When there are visible candidates but none of their traits
applies to `R`, the call is an error: there is no instance of the trait for `R`, which a
constraint, an instance, or a qualified call with explicit evidence supplies. A method
that exists only in a declaration not reachable here is reported as not visible. Without
visible candidates, a type variable has no fields or methods.

**Unknown receiver types.** If `R` is not known yet, it must be annotated first. A part
of `R` that is not known yet (the element type of an empty array, an enum parameter a
member does not fix) matches any type: a trait that could apply once it is fixed is
selected, and the call's arguments or the expected type must then fix it, else the
receiver must be annotated. When several traits could apply but not all certainly do, the
receiver must be annotated too.

**The trait goal.** The method's trait goal is resolved like any constraint: by a given
of the declaration, also through a supertrait (`y.display()` above), by the
instance matching it, or by explicit evidence. Every argument of the goal must be known:
a trait argument that no call argument, expected type or evidence fixes is an error.

**Method forms.** Bound method values (`let f = x.shout`), leading-dot expressions
(`xs.map(.shout())`), partial application (`x.framed("(", ?)`), `::[…]` and `::{…}` apply
as to any method. On a dot-call, `::[…]` supplies every type parameter after `Self`: the
trait's later parameters first (`_` slots included), then the method's own
(`x.pair::[text, bool](true)` [above](#derived-methods)); the qualified call
`Convert::pair::[int, text, bool](x, true)` supplies `Self` too. The entries of `::{…}`
follow the method's constraint block, led by the implicit trait entry: `x.framed::{d}()`.

A concrete receiver reaches the same methods through instances, and its own methods
win:

```agl
trait Display[A]
  def display(self) -> text

record Point
  x: int

instance Display[int]
  def display(self) = "#%{self}"

instance[A]{Display[A]} Display[array[A]]
  def display(self) = "%{self.map(.display())}"

instance Display[Point]
  def display(self) = "(%{self.x})"

def Display::shout(self) -> text = self.display() ++ "!"

def Point::display(self) -> text = "own"

program def main() -> unit =
  let p = Point(x = 1)
  print([1, 2].shout())
  print(p.display())
  print(p.shout())
```

`p.display()` selects the record's own method; `p.shout()` has no own candidate, so the
trait level selects `Display::shout` through the instance for `Point`.

## Supertraits

An `extends` entry makes a trait a *supertrait*: a declaration providing
`Sortable[T]` also provides `Ordered[T]` and `Eq[T]`, and transitively their
supertraits. A trait may extend traits declared in any module, and the
declaration order does not matter. An `extends` entry naming a non-trait is an
error. A trait cannot extend itself, directly or through other traits
(`trait A[X] extends B[X]` with `trait B[X] extends A[X]` is a supertrait cycle
error).

A trait's supertraits must not declare members of the same name. One member
reached along several supertrait paths at the same application is a single member;
a trait that inherits members from two different applications of one trait
(`extends Base[A], Base[B]`) is an error, whereas a supertrait without members may
appear at several applications.

Within a [constraint block](generics.md#constraint-blocks) an entry another
entry provides as a supertrait is redundant. A value of a trait holds a value of
each of its supertraits that carries evidence, so a given provides its supertraits
too, reached through it; a user supertrait reachable along two paths is ambiguous
to a goal that needs it.

Selecting a member on a trait value follows the same rule: a member whose
declaring supertrait the value reaches along two paths, which may hold different
values, is ambiguous, as a call, a function value, a partial application or a
leading-dot selection (`d.pair(x, x)` for `D` extending `L` and `R`, both
extending `Base`); a value of the supertrait itself (`b.pair(x, x)`) selects it
unambiguously.

## Builtin traits

The host-known traits `Eq`, `Hashable`, `Decodable`, `Show`, `Complete`, and `Parse` are
available bare through the prelude. Their declarations are in `packages/stdlib/src/value.agl`.

A `builtin trait` declaration is identified by its bare name, wherever it is
declared: the name must be that of a host-known trait, and the declaration must
match it in parameter count and in the traits its `extends` list resolves to,
however they are spelled, and in its members. A builtin trait is declared once per
program. All of them
may appear in a [constraint block](generics.md#constraint-blocks).

`show`, `completions` and `parse` are bare like any trait's members
([Calling a member](#calling-a-member)): an own declaration of the name wins,
and beside another `parse` imported by its bare name, such as that of
`std/json`, the bare name is ambiguous (write `json::parse` or `Parse::parse`).

`Eq` and `Hashable` are decided from the type alone and cost nothing at run
time. `Decodable[T]` holds for a type with a wire form — `unit`, or a finite
data type whose dict keys are `Hashable` and decodable — and, for a type
parameter, where the declaration's constraint block provides it. It never holds
for a function, an exception, a trait, an
[`@opaque`](attributes.md#opaque) record, or a type parameter without that constraint.

A `Decodable[T]` entry makes the function take the type's descriptor as an
implicit leading argument; the caller supplies it at every call, and a function
value, partial application, or bound method value captures it when made, and
[`parse`, `try-parse` and casts](generics.md#decodable-type-parameters) read it.
An `extern def`'s companion receives it as a
[type descriptor](ffi.md#type-descriptors).

### Show

```agl
record Point
  x: int

instance Show[Point]
  def show(self) = "(%{self.x})"

record Box[T]
  item: T

instance[T]{Show[T]} Show[Box[T]]
  def show(self) = "[" ++ self.item.show() ++ "]"

def label[T]{Show[T]}(value: T) -> text = "<" ++ show(value) ++ ">"

program def main() -> unit =
  print(label(Box(item = Point(x = 1))))
  print([1, 2].show())
```

Every type is `Show`. Its member `show` returns the result of the type's
[instance](#instances) where there is one, and otherwise the value as
`render(value, pretty = false, quote-strings = false)` writes it. It is called, passed as evidence
and built into [trait values](#trait-values) like any trait's member. Generic
functions, [trait members](#members), [default bodies](#default-bodies) and
[contextual instances](#instances) need no `{Show[T]}` entry: a value of type
`T` is rendered by the `Show` of the type each use picks for `T`
([omitted constraints](generics.md#omitted-show-and-complete-constraints)).

Inside `show`, rendering `self`, as `"%{self}"` or `print(self)` does, calls the
same `show` again and ends in `RecursionError`; cast to the underlying type
instead. Likewise, `parse::[temp]` inside the `parse` of `temp` calls that
`parse` again, down to the call-depth limit; read with `parse::[decimal]`:

```agl
type temp = decimal

instance Show[temp]
  def show(self) = "%{self as decimal}°C"

instance Parse[temp]
  def parse(source, origin) = parse::[decimal](source.replace("°C", ""))

program def main() -> unit =
  print(parse::[temp]("21°C"))
```

The host's own messages use instances too: the report and [trace](ffi.md#trace-hook) of an
uncaught exception, [REPL](../../commands/agl.md#agm-repl) echo, `:bindings` and `:info`, and
the case labels of [`agm test`](../../commands/agl.md#agm-test). Where `show` raises there,
the value appears as `<Type>`, naming its type, and none of its content.

### Complete

```agl
type Branch = text

instance Complete[Branch]
  def completions(prefix) = [prefix ++ "main", prefix ++ "dev"]

enum Color | Red | Green

program def main() -> unit =
  print(completions::[Branch]("release/"))
  print(completions::[Optional[Color]](""))
```

Every type is `Complete`. Its member `completions` returns the candidates for a value
of the type starting with `prefix`: the result of the type's [instance](#instances)
where there is one, as it returns it, and otherwise the derived candidates:

| Type | Derived candidates |
|---|---|
| `bool` | `true`, `false` |
| an enum | its members that need no arguments, by their [value-syntax](host-environment.md#value-syntax) names |
| `Option[T]` | those of `T` |
| `Optional[T]` | those of `T`, then `default` |
| an optional of an optional | none |
| any other type | none |

An instance may be for a [type alias](types.md#type-aliases), as `Branch` above: it
gives candidates to values typed with the alias, not to every `text`
([aliases in goals](#aliases-in-goals)). The standard library writes instances for `path`,
`git::ref` and `duration` ([standard candidates](host-environment.md#completion)).

Derived candidates are those starting with `prefix` that hold no line break. On
the [command line](host-environment.md#completion), no candidate holding a
control character is offered, an instance's included. An
`Option[T]` or `Optional[T]` uses `T`'s instance where there is one. Generic
functions, trait members, default bodies and contextual instances need no
`{Complete[T]}` entry: they use the instance of the type each use picks for `T`
([omitted constraints](generics.md#omitted-show-and-complete-constraints)).

### Instances for every type

An instance of `Show` or `Complete` is for every value of one declared type:

- each argument of its head is a declared type applied to distinct type parameters
  (`Show[Box[T]]`, not `Show[Box[int]]`). An argument written as an alias is judged by
  the alias: `Show[IntBox]` for `type IntBox = Box[int]` is allowed, `Show[Wrapped[int]]`
  for `type Wrapped[T] = Box[T]` is not;
- its context names only `Show` and `Complete`;
- a built-in type has no module, so only the module declaring the trait gives it an instance;
  an alias of one belongs to the alias's module.

### Parse

```agl
record Duration
  seconds: int

instance Parse[Duration]
  def parse(source: text, origin) =
    Duration(seconds = 60 * parse::[int](source.replace("m", "")))

program def main() -> unit =
  print(parse::[Duration]("30m"))
  print(parse::[Duration]("Duration(seconds = 5)"))
  print(try-parse::[Duration]("soon"))
```

`Parse[T]` says that `T` can be read from text. Its member
`parse(source: text, origin: ParseOrigin = Program) -> T` raises
`ValueParseError` when it cannot read `source`. Every `Decodable` type is
`Parse`, by [derivation](types.md#parse-and-try-parse), and a type without a
data form, such as an [`@opaque`](attributes.md#opaque) record, is one only by
its own instance.

An instance adds notations to a `Decodable` type and takes none away. Its
`parse` runs first. Where it raises an exception, the derived reading applies;
where both fail, `ValueParseError` gives both reasons: the instance's (the
exception's `message`, or its type name) and the derived one. A refused effect
(`BlockedEffectError`), an interrupt and a host exit propagate as they are.
An alias has [instances of its own](#aliases-in-goals). The derived reading of an
alias of `text` takes any text, so its `parse` only adds notations: with
`Parse[Issue]` for `type Issue = text`, text on which `parse` raises stays as
written.
The fallback belongs to the value of the instance, so it applies however
`parse` is called, a [trait value](#trait-values) included. It is attached only
where the type is known to be `Decodable`; elsewhere, or where the type has no
data form at the instantiation (`Box[T]` at `T = unit`), the instance reads
alone. A `ValueParseError` then names the type as written where the value was
completed, such as `Box[T]` or `T` in generic code, not the type of the call.

`origin` says where the text was written: `ParseOrigin::Argument`,
`ParseOrigin::Environment`, `ParseOrigin::Config(dir)` or
`ParseOrigin::Program`, the default. Name it through
`import std/value::ParseOrigin`; the prelude does not export it. The derived
reading takes text written for a program as
[value syntax](host-environment.md#value-syntax) or JSON, and text of the other
origins as the host does. Of the standard types only
[`path`](types.md#reading-paths) has an instance that reads the origins apart.

Instances of `Parse` follow the rules of [`Show`](#show) instances for their
head, and their context may name any trait. An instance serves its own type:
it gives no `Parse` to a container of it (`array[T]`) unless the container is
`Decodable`.

## Constraint entries

Each entry of a `{…}` constraint block is resolved as a trait application by
the same scope lookup as any type name, so every spelling that reaches the
trait works: `Eq[T]`, `value::Eq[T]`, or a renamed import
(`import std/value::{Hashable as Hash}`, then `{Hash[K]}`). Hiding a trait
(`import std/prelude::* hiding Eq`) removes its bare spelling.

Entries are rejected when they name a non-trait, have the wrong number of type
arguments, repeat, or mention no type parameter of the declaration. A trait may be
applied to any type over the declaration's parameters (`{Eq[array[T]]}`), and a goal
is solved by the entry that spells it exactly. An entry of a user trait, `Show`,
`Complete` or `Parse` may be named (`{shower: Display[T]}`). A written `{Show[T]}` or
`{Complete[T]}` entry is never redundant or unnecessary, although every type has both
traits. An `extern def` or
`builtin def` may name builtin traits only.
