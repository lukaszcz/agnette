# Traits

A trait names a capability a type may provide. A trait declaration introduces a
name in the type namespace. A trait has no members and no instances, so a
declared trait is named only in `extends` entries and in constraint blocks.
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

A trait takes a mandatory, non-empty type-parameter list and an optional
`extends` list of distinct trait applications, each mentioning one of the
trait's own type parameters. A trait has no member block, and `instance` declarations are a
syntax error. `trait` and `instance` are [reserved words](lexical-structure.md#keywords).

A trait shares its type namespace with records, enums, exceptions, and type
aliases, so it is declared, exported, imported (`import … hiding`, `use`),
renamed, and qualified like them, and a name declared twice in one scope is an
error. `@doc` is the only attribute a trait accepts. A trait opens a
same-named scope that holds scoped functions (`def Show::describe(x: int) -> text`
declares an ordinary function reached as `Show::describe`). A method
declaration under a trait (`def Show::describe(self)`) is an error.

## Supertraits

An `extends` entry makes a trait a *supertrait*: a declaration providing
`Sortable[T]` also provides `Ordered[T]` and `Eq[T]`, and transitively their
supertraits. A trait may extend traits declared in any module, and the
declaration order does not matter. A trait cannot extend itself, directly or
through other traits (`trait A[X] extends B[X]` with `trait B[X] extends A[X]`
is a supertrait cycle error).

Within a [constraint block](generics.md#constraint-blocks) an entry another
entry provides as a supertrait is redundant.

A trait names no type: writing one where a type is expected (`def f(x: Eq[int])`)
is an error, as is an `extends` entry naming a non-trait.

## Builtin traits

The standard library declares the host-known traits in `std/value`, available
bare through the prelude:

<!-- agl-check: fragment -->
```agl
builtin trait Eq[A]
builtin trait Hashable[A] extends Eq[A]
builtin trait Decodable[A]
```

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
[`@opaque`](attributes.md#opaque) record, or an unbounded type parameter. A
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
rejected when they name a non-trait or a user trait, have the wrong number of
type arguments, repeat, mention no type parameter of the declaration, or apply a
trait to anything but a bare type parameter (`{Eq[array[T]]}` is not
supported). An
`extern def` or `builtin def` may name builtin traits only.
