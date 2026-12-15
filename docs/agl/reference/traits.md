# Traits

A trait names a capability a type may provide. A trait declaration introduces a
name in the type namespace and may declare members: function signatures the
capability provides. A [trait value](#trait-values) supplies one function per member.
Constraint blocks resolve their entries to traits by scope.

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
`extends` list of distinct trait applications, each mentioning one of the
trait's own type parameters, and an optional member block. `trait` and `instance` are [reserved words](lexical-structure.md#keywords).

A trait shares its type namespace with records, enums, exceptions, and type
aliases, so it is declared, exported, imported (`import … hiding`, `use`),
renamed, and qualified like them, and a name declared twice in one scope is an
error. `@doc` is the only attribute a trait accepts. A trait opens a
same-named scope that holds its members, its [derived methods](#derived-methods) and
scoped functions: `def Show::describe(x: int) -> text` declares an ordinary function
reached as `Show::describe`, and a `def` whose first parameter is `self` a derived method.

## Members

```agl
trait Show[A]
  @doc("Renders a value.")
  def show(x: A) -> text
  def join[B](x: A, sep: B) -> text
```

A member is a `def` signature in an indented block under the trait. It is
declared at `Trait::member` and takes its own type parameters and constraint
block beside the trait's; its own type parameters must differ from the trait's.
Its name follows the [function naming rule](lexical-structure.md#identifiers),
[below](#member-names). A member
named like a built-in call such as `ask`, or like a built-in type such as `Abort`
or `ExecResult`, is not injected as a bare name: the bare name keeps meaning the
built-in function or constructor, and the member is reached as `Trait::ask` or by
dot notation. Nor is a member named like a declaration beside its trait: where a
module declares `trait Show[A]` with a member `show` and a function `show`,
bare `show` is the function, in that module and wherever it is imported. A
leading `self` is positional-only. Every parameter and the return type must be annotated, except a leading `self`, which is the
trait's first type parameter; an explicit `self` annotation must equal it, and
`self` takes no default. Parameter defaults are checked against their parameter
types. A constraint another entry of the member, or the trait itself, provides
as a supertrait is redundant; an entry that itself provides the trait as a
supertrait is not. A member's name must differ from its siblings' and from every
member of its supertraits, and a trait's supertraits must not declare members of
the same name. One member reached along several supertrait paths at the same
application is a single member; a trait that inherits members from two different
applications of one trait (`extends Base[A], Base[B]`) is an error, whereas a
supertrait without members may appear at several applications. `@doc`,
`@arg-pos`, `@arg-std`, `@arg-named`, `@exempts` and `@shell-quoted` apply to a
member as to any `def`; `@param` and `@extern-name` do not. A `builtin trait`
declares no members. A member may have a [default body](#default-bodies).

A member name is also injected bare wherever its trait is reached: declared
in the scope, imported (`import k::Show`, `import k::*`), brought by `use`, or
renamed. Injection follows the same rules as
[enum members](scopes.md#injected-enum-members): an own declaration of the
name wins, hiding the trait removes its members, and a trait inside a scope
region injects only where the trait itself is bare. A built-in call or type of
the same bare name (`print`, `Abort`), or a declaration of that name beside the
trait, outranks an injected member, so the member is reached as `Trait::name`
or by dot notation. The member is a function whose first constraint is its trait, so a bare call `show(1)` needs a `Show[int]`
that a [given](generics.md#constraint-blocks) of the enclosing declaration, a visible
instance ([instance resolution](#instance-resolution)) or
[explicit evidence](generics.md#explicit-evidence) provides, and is a type error
while none does.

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
a name is valid for one exactly when it is valid for the other. In particular a
member that does not lead with `self` cannot be named after a built-in type, as a
function cannot, while one that does may, as a method may. An operator name is
legal: it is reached as `Trait::+++`, bare where the member is
[injected](#members), and as an infix operator when the declaring module gives
it a fixity; an operator-named member or derived method cannot be selected with
dot notation. A derived method is not injected; `use` brings it in bare, and then infix where its module gives it a fixity.
A name that is a reserved token (`==`) cannot be declared.

## Instances

```agl
trait Show[A]
  def show(x: A) -> text

record Box[T]
  value: T

instance Show[int]
  def show(x) = "%{x}"

instance[A]{Show[A]} Show[array[A]]
  def show(x) = "[" ++ show(x[0]) ++ "]"

instance show-box[B]{s: Show[B]}: Show[Box[B]]
  def show(x) = "Box(" ++ s.show(x.value) ++ ")"

instance def show-text: Show[text] = Show(show = fn(x: text) => x)

program def main() -> unit =
  print(show-box::{show-text}.show(Box(value = "a")))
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

`Head` is an application of a user trait, possibly through a type alias; a builtin
trait has no user instances. A named instance is a declaration in the value
namespace of its scope; an unnamed one cannot be named. `@doc` and `@allow` are
the only attributes an instance, an instance member, or a parameter of an
instance member takes; parameters of instance members have no zones.

The header is checked: every type parameter occurs in the head; every context
entry is strictly smaller than the head (fewer type constructors and variables) and
mentions no variable more often than the head does; a context entry that another
entry provides as a supertrait is redundant; and no two instances of one module
have heads that unify, that is, whose variables could be chosen to make the heads
equal.

### Instance blocks

A block is the member form of the trait's constructor with the head's arguments
substituted: each member is defined once, by the trait member's name, with the trait
member's parameter names and count and no defaults. Annotations may be omitted; one
that is written must equal the member's substituted type. A member with a default
body in the trait may be left out, and the block itself may then be absent. A member
the trait does not declare, a duplicate member, and a missing member without a
default are errors; a member of a supertrait is defined by the supertrait's own
instance, not here. A polymorphic member restates its own type parameters and
constraints in order, after substituting the head's arguments and renaming the
member's type parameters as needed. An entry is restated even if substitution
makes it closed or another entry now entails it.

A member body sees the instance's context entries as givens, and its own constraint
entries as givens of the member.

Every supertrait entry of the head is resolved where the instance is declared, from the
instance's context, a visible instance ([instance resolution](#instance-resolution)), or by
derivation of a builtin trait, and stored in the value; an unprovided supertrait is an error.

An `instance def` value is checked against its head under the instance's context
entries as givens.

### Instance resolution

A goal for a user trait `Show[T]` arises where a call, a trait constructor or an
instance needs the evidence of a trait application: a call of a function with `{Show[T]}`
or of a member (`show(x)`), a construction of a trait with supertraits, the context of an
instance, and a `_` in explicit evidence `::{_}`. It is solved in order:

1. By the enclosing declaration's givens, when one provides it. A goal reached through two
   supertrait paths is ambiguous.
2. By an instance whose head the goal matches. The candidates are the instances visible
   from the module of the use site, [by import route](modules.md#instance-visibility),
   plus the module's own. A goal matches a head when substituting the instance's type
   parameters makes them equal; the goal's own type variables are constants, so the goal
   `Show[T]` for a parameter `T` matches only `instance[A] Show[A]`, not `Show[int]`.
   The one match is applied, and the entries of its context are goals solved the same way.

```agl
trait Show[A]
  def show(x: A) -> text

instance Show[int]
  def show(x) = "%{x}"

instance[A]{Show[A]} Show[array[A]]
  def show(x) = "[" ++ show(x[0]) ++ "]"

def twice[A]{Show[A]}(x: A) -> text = show(x) ++ show(x)

program def main() -> unit =
  print(show([[1]]))
  print(twice(2))
```

Here `show([[1]])` uses the array instance twice and the `int` instance once.

A goal no given and no instance solves is an error that names the goal, or the context goal
of the instance that failed. If the goal mentions a type parameter of the enclosing
declaration, the error suggests adding it to the declaration's constraint block, so that
callers supply it; the call is otherwise fixed with `::{…}`. Several matching instances
are an ambiguity, and the error lists their declarations; pass the one to use with `::{…}`.
A goal whose type is still unknown when the call is complete is an error too: annotate,
or write the type arguments `::[…]` or the evidence `::{…}`.

The evidence an inner goal needs comes from the caller's givens when it mentions the
declaration's own type parameters; a goal over closed types, or over types built from the
parameters, is solved where it is written, in the module of the declaration, whoever
calls. A default member body and an instance body likewise resolve in the module that
declares them. Only the outermost call site decides a goal that the callee defers by
constraint: the evidence travels with each call and is never found again by a callee.

### Instances as values

A named instance is also a value in its scope. A context-free one has the type of its
head, so `show-int.show(1)` and `let s: Show[int] = show-int` read it. One with a
context is referenced like a generic function value without value parameters: its
context entries come from the givens in scope, or from explicit evidence
`show-box::{show-int}`, and its type parameters from the expected type or from explicit
type arguments `show-box::[int]::{show-int}`. A reference without a providable
context is an error.

A context-free instance is built when its module initialises, after the instances and
constants its value reads. A block instance with a context may be built once and shared by
references that give it the same context, since building one has no effects; an
`instance def` with a context is evaluated at each reference. The value of an `instance def`
is a [constant expression](bindings-and-scope.md#constant-expressions) extended with lambdas,
function references and instance references: calls and effects are rejected, and an instance
value that reads itself is a static error. A lambda it holds, and the member bodies of a block
instance, are not evaluated until called, so they may name any instance or binding of the
module, itself and later ones included. An unnamed instance has no name to refer to it by.

An instance is exported with its module; [instance visibility](modules.md#instance-visibility)
follows the import route.

## Trait types

A trait is valid in any type position: `def f(x: Show[int])`, a field, an
element type. The type is a non-data handle. It is never `Eq`, `Hashable` or
`Decodable`, and `case`, `is`, `with`, `as` and `==` on a value of it are
errors. A trait takes its full parameter list as a type.

## Trait values

```agl
trait Show[A]
  def show(x: A, width: int = 0) -> text

def int-shower(prefix: text) -> Show[int] =
  Show(show = fn(x: int, width: int) => prefix ++ "%{x}")

program def main() -> unit =
  let s = int-shower("n=")
  print(s.show(1))
  print([1, 2].map(fn(i) => s.show(i)))
```

The trait's constructor is a value like a record's, with named-only fields:
`Trait(member = f, …)` names every member, each a function of the member's declared
parameter types and result, by name only. The trait's parameters are inferred
from the members and the expected type, which types a lambda's omitted
parameters. As a value the constructor is the bare name where an expected type
fixes the parameters (`let make: ((int) -> text) -> Show[int] = Show`), or
`Show::[int]` with explicit type arguments; `Show(show = ?)` is a partial
application. An alias of a trait constructs like a record alias
(`type IntShow = Show[int]`, then `IntShow(show = …)`), and an applied owner
(`Show[int]::Show(…)`) supplies the type arguments exactly as for a record, so it
admits no further ones. A trait without members is built by `Marker()` or the bare
`Marker`. A trait constructor is never a pattern or an `is` candidate. A
built-in trait has no constructor. A member omitted from a construction takes its
[default body](#default-bodies), and one with type parameters or constraints of its
own is supplied as [described below](#polymorphic-members). The constructor of a trait with
supertraits takes the evidence of each, as a constraint on the constructor:
from the enclosing declaration's givens, or by hand,
`Greeter::{named-int()}(greet = …)`. The constructor *value* (the bare name, or its
partial application) captures that evidence when it is made, as a generic function
value does.

`s.m(…)` calls the member `m` of a trait-typed value, or of one of its
supertraits, with the member's declared header: named arguments, zones and parameter defaults apply, defaults run at
each call that omits them, and `self` is an ordinary first argument. `s.m`
without a call is an ordinary function value of the member's full parameter list
that keeps `s`, and `s.m(1, ?)` a partial application of it. A member with
constraints of its own takes them as `s.m::{…}(…)`, whose entries supply only
those: `s` is the member's trait entry.

### Default bodies

```agl
trait Show[A]
  def show(x: A) -> text
  def show-twice(x: A, sep: text = "|") -> text = show(x) ++ sep ++ show(x)

def bracket(prefix: text) -> Show[int] = Show(show = fn(x: int) => prefix ++ "%{x}")

program def main() -> unit = print(bracket("<").show-twice(1))
```

A member declared with `= body` has a default body. The body is checked once, with
the trait itself as a given, so it calls the trait's members, including those with
defaults, through that given. It may use the member's own type parameters and
constraints, and must have the declared result type. A construction may omit the
member, which then runs the default body on the value being built, or supply its
own function. Parameter defaults of the member are unaffected: they apply at each
call. Omitting a member without a default body is an error. The body is a
function of the module that declares the trait, so it sees that module's bindings
wherever the trait is constructed.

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

A trait value is an opaque handle: it renders as `<Show>` wherever it occurs,
type arguments erased, `copy` and `shallow-copy` return it as is, and it has no
equality and no JSON form. It crosses the [extern boundary](ffi.md) as an opaque
handle that decodes back to the identical value.

## Trait methods

A trait method is called with dot notation, `x.f(…)`. It is either a
[member](#members) whose first parameter is `self`, or a derived method.

### Derived methods

```agl
trait Show[A]
  def show(x: A) -> text

instance Show[int]
  def show(x) = "#%{x}"

def Show::shout(self) -> text = show(self) ++ "!"

def Show::framed(self, left: text = "<", right: text = ">") -> text =
  left ++ show(self) ++ right

def Show::banner(message: text) -> text = "== " ++ message ++ " =="

def loud[A]{Show[A]}(x: A) -> text = x.shout() ++ x.framed(right = "]")

program def main() -> unit =
  print(loud(7))
  print(Show::shout(8))
  print(Show::banner("hi"))
```

`def Trait::f(self, …)` declares a **derived method** of `Trait`: a function with an
implicit type parameter `Self`, the type of `self`, and an implicit leading
constraint `Trait[Self]`. Its body calls the trait's members, and those of its
supertraits, through that constraint, and may name `Self`. Declaring a type parameter
named `Self` is an error, and an annotation on `self` must be `Self`. A derived method
may also be declared for a builtin trait (`def Eq::same(self, other: Self) -> bool =
self == other`). A `def Trait::g(…)` without `self` is an ordinary scoped function,
reached as `Trait::g`.

For a trait of `n` parameters, the method's first `n - 1` type parameters bind the
trait's second to `n`-th parameters in order, and `_` binds one the method does not name.
Further type parameters, and the constraint block, are the method's own; the block may
name `Self`, but an entry repeating the implicit trait entry is an error, as is a
member's entry repeating its trait. A derived method may not reuse the name of a member
of its trait.

```agl
trait Convert[A, B]
  def convert(x: A) -> B

record Pair[X, Y]
  first: X
  second: Y

instance Convert[int, text]
  def convert(x) = "#%{x}"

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
by its qualified path, `Show::shout(x)`, as a function whose type parameters are
`Self`, those it binds, and its own, in that order, and whose first constraint entry
is the trait. Its declaration is visible where a method's is
([Methods](functions.md#methods)): where its module is reached by an import route.

### Dot selection

When `x.f` has no visible field or method named `f` in the own level of the type of
`x`, the trait level is considered; on a trait-typed receiver the own level is the trait
value's members ([Trait values](#trait-values)). For a receiver whose type is `R`, a trait
applies when

- the trait is a builtin trait (`Eq`, `Hashable`, `Decodable`) that holds for `R` by
  derivation, by its structure or, for a type variable inside `R`, by a constraint of the
  enclosing declaration (`1.same(1)`, or `x.same(x)` for `x: array[A]` under `{Eq[A]}`,
  given a derived method `Eq::same`);
- a constraint of the enclosing declaration, or a supertrait of one, has `R` as its first
  argument, or
- an [instance](#instances) visible from the using module has `R` as the first argument of
  its head. A parameterised head covers every instantiation (`instance[A]{Show[A]}
  Show[array[A]]` applies to `array[int]`).

The receiver is seen first as itself; for an enum member record, when the trait does not
apply to the record, it is then seen as each owning enum, and the receiver widens to the
enum a trait applies to, as for the enum's own methods ([Methods](functions.md#methods)).
A trait applying to the record itself is therefore selected there even if it also applies
to the owning enum, so a record's own instance wins over its enum's, and one generic instance
covering both selects the record.

The candidates are the self-members and the derived methods named `f` of the applicable
traits that are visible: a derived method where its declaration is reached by an import
route, a self-member where its trait is. Exactly one candidate is selected, and a
qualified call (`Show::shout(x)`) selects one. Several are ambiguous: two traits, two
routes to differently declared methods, or one trait applying to several owning enums.
When there are visible candidates but none of their traits applies to `R`, the call is an
error: there is no instance of the trait for `R`, which a constraint, an instance reached
by an import route, or a qualified call with explicit evidence supplies; if `R` is not
known yet, it must be annotated first. A part of `R` that is not known yet (the element
type of an empty array, an enum parameter a member does not fix) matches any type: a trait
that could apply once it is fixed is selected, and the call's arguments or the expected
type must then fix it, else the receiver must be annotated. When several traits could
apply but not all certainly do, the receiver must be annotated too. A method that exists only in a declaration not
reachable here is reported as not visible. Without visible candidates, a type variable has
no fields or methods.

```agl
trait Show[A]
  def show(self) -> text
  def pad(self, width: int = 4) -> text

trait Ord[A] extends Show[A]
  def compare(self, other: A) -> int

instance Show[int]
  def show(self) = "#%{self}"
  def pad(self, width) = "%{self}:%{width}"

instance Ord[int]
  def compare(self, other) = self - other

def largest[A]{Ord[A]}(x: A, y: A) -> text =
  if x.compare(y) > 0 => x.pad(2) | else => y.show()

program def main() -> unit =
  print(largest(3, 9))
```

The method's trait goal is resolved like any constraint: by a given of the
declaration, here also through a supertrait, by the visible instance matching it, or by
explicit evidence. Every argument
of the goal must be known: a trait argument that no call argument, expected type or
evidence fixes is an error. Bound method values (`let f = x.shout`), leading-dot
expressions (`xs.map(.shout())`), partial application (`x.framed("(", ?)`),
`::[…]` and `::{…}` apply as to any method. On a dot-call, `::[…]` supplies every
type parameter after `Self`: the trait's later parameters first (`_` slots
included), then the method's own (`x.pair::[text, bool](true)` above); the
qualified call `Convert::pair::[int, text, bool](x, true)` supplies `Self` too. The
entries of `::{…}` follow the method's constraint block, led by the implicit trait entry:
`x.framed::{d}()`.

A concrete receiver reaches the same methods through instances:

```agl
trait Show[A]
  def show(self) -> text

record Point
  x: int

instance Show[int]
  def show(self) = "#%{self}"

instance[A]{Show[A]} Show[array[A]]
  def show(self) = "%{self.map(.show())}"

instance Show[Point]
  def show(self) = "(%{self.x})"

def Show::shout(self) -> text = self.show() ++ "!"

def Point::show(self) -> text = "own"

program def main() -> unit =
  let p = Point(x = 1)
  print([1, 2].shout())
  print(p.show())
  print(p.shout())
```

`p.show()` selects the record's own method; `p.shout()` has no own candidate, so the
trait level selects `Show::shout` through the instance for `Point`.

## Supertraits

An `extends` entry makes a trait a *supertrait*: a declaration providing
`Sortable[T]` also provides `Ordered[T]` and `Eq[T]`, and transitively their
supertraits. A trait may extend traits declared in any module, and the
declaration order does not matter. A trait cannot extend itself, directly or
through other traits (`trait A[X] extends B[X]` with `trait B[X] extends A[X]`
is a supertrait cycle error).

Within a [constraint block](generics.md#constraint-blocks) an entry another
entry provides as a supertrait is redundant. A value of a trait holds a value of
each of its supertraits that carries evidence, so a given provides its supertraits
too, reached through it; a user supertrait reachable along two paths is ambiguous
to a goal that needs it. Selecting a member on a trait value follows the same rule:
a member whose declaring supertrait the value reaches along two paths, which may hold
different values, is ambiguous, as a call, a function value, a partial application
or a leading-dot selection (`d.pair(x, x)` for `D` extending `L` and `R`, both
extending `Base`); a value of the supertrait itself (`b.pair(x, x)`) selects it unambiguously.

An `extends` entry naming a non-trait is an error.

In the REPL, redeclaring a trait or an instance follows the
[redeclaration rules](types.md#repl-trait-and-instance-redeclaration).

## Builtin traits

The host-known traits `Eq`, `Hashable`, and `Decodable` are available bare
through the prelude. Their declarations are in `packages/stdlib/src/value.agl`.

A `builtin trait` declaration is identified by its bare name, wherever it is
declared: the name must be that of a host-known trait, and the declaration must
match it in parameter count and in the traits its `extends` list resolves to,
however they are spelled. A builtin trait is declared once per program. All three
may appear in a [constraint block](generics.md#constraint-blocks).

`Eq` and `Hashable` are decided from the type alone and cost nothing at run
time. `Decodable[T]` holds for a type with a wire form — `unit`, or a finite
data type whose dict keys are `Hashable` and decodable — and, for a type
parameter, where the declaration's constraint block provides it. It never holds
for a function, an exception, a trait, an
[`@opaque`](attributes.md#opaque) record, or a type parameter without that constraint. A
`Decodable[T]` entry makes the function take the type's descriptor as an
implicit leading argument; the caller supplies it at every call, and a function
value, partial application, or bound method value captures it when made, and
[`parse`, `try-parse` and casts](generics.md#decodable-type-parameters) read it.
An `extern def`'s companion receives it as a
[type descriptor](ffi.md#type-descriptors).

## Constraint entries

Each entry of a `{…}` constraint block is resolved as a trait application by
the same scope lookup as any type name, so every spelling that reaches the
trait works: `Eq[T]`, `value::Eq[T]`, or a renamed import
(`import std/value::{Hashable as Hash}`, then `{Hash[K]}`). Hiding a trait
(`import std/prelude::* hiding Eq`) removes its bare spelling. Entries are
rejected when they name a non-trait, have the wrong number of type arguments,
repeat, or mention no type parameter of the declaration. A trait may be applied
to any type over the declaration's parameters (`{Eq[array[T]]}`), and a goal is
solved by the entry that spells it exactly. A user-trait entry may be named
(`{shower: Show[T]}`). An
`extern def` or `builtin def` may name builtin traits only.
