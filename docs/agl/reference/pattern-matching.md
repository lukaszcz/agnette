# Pattern Matching

[← Index](index.md)

A **pattern** tests the shape of a value and binds names to its parts.
Patterns appear only in the branches of a `case` expression
([Control flow](control-flow.md#case)), which tries them in order against the
value of its **scrutinee**:

```agl
enum Review
  | Pass
  | Fail(issues: array[text])

def summary(review: Review) -> text =
  case review of
    | Pass => "passed"
    | Fail(issues) => "failed: %{issues}"
```

- The `|` before the first branch is optional; each further branch starts with
  `|`.
- `let` and `var` bind a single name, never a pattern; use `case` to
  destructure.
- A `catch` handler names an exception type and takes no pattern
  ([`try`/`catch`/`finally`](exceptions.md#try-catch-finally)).

## Pattern forms

```ebnf
pattern        ::= pattern_atom ("as" name)*
pattern_atom   ::= "_"                                    (* wildcard *)
                 | literal                                (* literal pattern *)
                 | name                                   (* field-directed binder or bare constructor *)
                 | name "(" pattern_fields? ")"          (* unqualified constructor *)
                 | qualifier_chain name
                     ("(" pattern_fields? ")")?           (* qualified constructor *)
pattern_fields ::= pattern_field ("," pattern_field)* ","?
pattern_field  ::= pattern                                (* positional sub-pattern *)
                 | field_name "=" pattern                 (* named sub-pattern *)
```

`qualifier_chain` is specified in [Lexical
structure](lexical-structure.md#qualifier-chains) and [Grammar](grammar.md#patterns).

| Form | Example | Matches | Binds |
| ---- | ------- | ------- | ----- |
| [Wildcard](#wildcard-_) | `_` | any value | nothing |
| [Literal](#literal-patterns) | `503`, `"stuck"`, `true`, `null` | an equal value | nothing |
| [Constructor](#constructor-patterns) | `Pass`, `Fail(issues)`, `Review::Fail()` | a record built by that constructor whose fields match the sub-patterns | what the sub-patterns bind |
| [As-pattern](#as-pattern-binder) | `Fail() as failure` | what the wrapped pattern matches | the name, to the whole matched value |

A bare name is never a free variable binder; [Variable binders](#variable-binders)
says what it means in each position.

### Wildcard `_`

Matches anything and binds nothing. The same spelling is the unreadable
discard binder of `let _ = value`
([Bindings and scope](bindings-and-scope.md#let-immutable-binding)).

```agl
enum FixResult
  | Complete(output: text)
  | Blocked(reason: text)

def output-or-empty(result: FixResult) -> text =
  case result of
    | Complete(output) => output
    | _ => ""
```

### As-pattern binder

`pattern as name` matches `pattern` and also binds `name` to the complete value
matched at that position.

- It binds less tightly than every other pattern form, so it wraps the whole
  preceding pattern.
- Several `as` binders may be chained; each receives the same value.
- An `as` binder is always a variable binder, even when its spelling is also a
  constructor name, and `_` is not a valid binder name.
- The name has the static type of its position, whatever the wrapped pattern:
  after `Rect(w, h) as rectangle` on a `Shape` scrutinee, `rectangle` is a
  `Shape`, not a `Shape::Rect`. Reach the fields through sub-patterns.

```agl
enum Shape
  | Rect(w: int, h: int)
  | Circle(r: int)

def describe(shape: Shape) -> text =
  case shape of
    | Rect(w, h) as rectangle => "%{rectangle} has area %{w * h}"
    | _ as other => "other shape: %{other}"
```

### Variable binders

A pattern has no free variable binder: a bare name `n` does not match
"anything, calling it `n`". What a bare name means depends on where it stands:

| Position | A bare name `n` is |
| -------- | ------------------ |
| `case` branch root | a constructor pattern: `n` must denote a visible fieldless constructor |
| sub-pattern assigned to field `f` | a binder for the field when `n` is `f`; a constructor pattern when `n` is a fieldless constructor of `f`'s type; a static error when `n` is `f` and also a member of `f`'s enum type, and for any other name |
| after `as` | always a binder |

So a name is bound in exactly two ways:

- **`pattern as name`** binds at any position; `_ as name` is the catch-all
  binder, and a constructor or literal may be followed by `as name`
  ([As-pattern binder](#as-pattern-binder)).
- **A field's own name** inside a constructor pattern binds that field
  ([Payload sub-patterns](#payload-sub-patterns)).

Binders are immutable and branch-local. Ordinary value bindings do not affect
constructor lookup in patterns, and capitalization carries no meaning
([Lexical structure](lexical-structure.md)).

### Literal patterns

An `int`, `decimal`, `bool`, `null`, or string literal matches by value
equality (the `==` semantics, so the pattern `1` matches the value `1.0`):

```agl
def greeting(attempt: int) -> text =
  case attempt of
    | 1 => "first try"
    | _ => "retry"
```

Restrictions:

- A pattern string literal cannot contain interpolation.
- There are no negative-number patterns (patterns have no unary minus).
- The literal's type must be comparable with the scrutinee's static type
  (a [convertible](types.md#conversion-between-aliases) type, possibly after
  `int → decimal` widening): an `int` pattern against a
  `text` scrutinee — or any literal other than `null` against a `json`
  scrutinee — is a static error, not a dead branch.
- A scrutinee whose static type is a type parameter `T` (bare, or a field
  typed `T`) never admits a literal pattern, constrained or not ([Constraint
  blocks](generics.md#constraint-blocks)).

**Patterns and the scrutinee's type.** A wildcard or binder does not need a
known type: the branch body can constrain the type at a binder's position,
including the whole scrutinee through `_ as name` (see [expected
types](expressions.md#expected-type-propagation)). A literal or constructor
pattern needs the type at the position it matches: a builtin default applies
if available, otherwise an annotation is needed.

### Constructor patterns

A constructor pattern matches a record value, including a member record of an
enum, and optionally destructures its fields. It has three spellings:

| Spelling | Example | Applies to |
| -------- | ------- | ---------- |
| **bare name** | `Pass` | a fieldless record only |
| **call form**, parentheses possibly empty | `Fail(reason)`, `Fail()` | every member record and standalone record |
| **qualified**, with or without parentheses | `Review::Pass`, `Review::Fail(reason)`, `Record::Record(…)`, `module::Enum::member`, `module::Record` | every member record and standalone record |

A bare name is a constructor pattern at a `case` branch root, where it must
denote a visible constructor, and in a field position that
[selects it](#payload-sub-patterns).

```agl
enum Review
  | Pass
  | Fail(reason: text)

def summarize(review: Review) -> text =
  case review of
    | Review::Pass => "passed"              # qualified nullary constructor
    | Fail(reason = "stuck") => "blocked"  # nested scalar literal
    | Fail(reason = reason) => reason        # named field binder
```

The first branch could equivalently use bare `Pass` or `Pass()`.

**Bare names match fieldless records only** — an enum member, a standalone
record, or an alias leading to one. A bare name for a record with fields is a
static error, even when every field has a default. This differs from a bare
constructor reference in value position, which constructs with the defaults
([Fieldless and all-defaulted constructor
references](expressions.md#fieldless-and-all-defaulted-constructor-references)).
Write `Fail()` to ignore every field, named-only fields included, or
destructure them.

**Records and aliases.** A record's owner-qualified form repeats its name,
`Record::Record(…)`. The owner may instead be an alias leading to the record;
the constructor is then named like the record, the owner, or an alias between
them (`Alias::Record(…)`, `Alias::Alias(…)`). A pattern spelled through an
alias matches the declaration the alias denotes, at the alias's type arguments
([Type aliases](types.md#type-aliases)).

**Constructor selection.** The scrutinee's static nominal type selects the
constructor among those visible where the pattern is written:

- Every [lookup step](scopes.md#names-and-visibility) there contributes, not
  only the nearest one with the spelling, so a same-named member of an enum in
  a nearer scope never hides the scrutinee's own member.
- Candidates constructing one declaration at the scrutinee's type arguments,
  such as a member reached through two aliases, are one candidate.
- A spelling that no visible constructor of that type shares is a static
  error, even when the type has a member of that name — for instance when only
  a function returning the type was imported.
- When two enums contribute the same unqualified member spelling, or a record
  constructor spelling collides with an injected member name, the scrutinee
  type selects the intended constructor, so the pattern needs no
  qualification.

#### Module-qualified constructor patterns

A constructor pattern may carry the same qualifiers as a value-position
constructor:

<!-- agl-check: fragment -->
```agl
import mylib

def color-name(value: mylib::Color) -> text =
  case value of
    | mylib::Color::Red => "red"
    | mylib::Color::Blue => "blue"
```

The prefix may name:

| Prefix | Example |
| ------ | ------- |
| the owning enum | `Color::Red` |
| a module and owning type | `mylib::Color::Red`, `mylib::Point` |
| the current module | `::Color::Red`, `::Point` |
| a module alone ([Module-qualified enum members](modules.md#module-qualified-enum-members)) | `mylib::Red`, `::Red` |
| a named scope ([Scopes](scopes.md)) | `Shapes::Point(x)`, `mylib::Shapes::Point(x)` |

- A module route uses slash segments (`company/colors::Color::Red`);
  constructor qualification uses `::`, never `.`.
- An enum owner qualifies only its inline members.
- A qualified spelling is looked up by its whole path, exactly as in value
  position ([Qualifier chains](lexical-structure.md#qualifier-chains)).
- Qualification is optional when the scrutinee type selects the constructor;
  when present, it must identify the scrutinee's exact nominal type.
- The right-hand side of `is`/`is not` takes the same qualifiers.

#### Payload sub-patterns

The parenthesized sub-patterns of a constructor pattern are matched against
the record's fields. **Each sub-pattern is first assigned to a field**, by the
same positional-greedy binding as call arguments
([Calling functions](functions.md#calling-functions)):

- **Positional sub-patterns** fill positional-capable (pos-only/standard) field
  slots left to right, in declaration order.
- **Named sub-patterns** (`field = pattern`) bind a specific field by name; they
  may follow positional sub-patterns.
- **Bare-name shorthand** (`x` in a position where positional slots are
  exhausted) means `x = x`. It is valid only when `x` names a named-only field.

A field's zone is set by its own `@arg-pos`, `@arg-std`, or `@arg-named`
[attribute](attributes.md#zone-attributes), else by one on its declaration,
else standard ([Record types](types.md#record-types)), so the same zones shape
destructuring and construction: a positional-only field is reached only by
position, a named-only field only by a named sub-pattern or the shorthand.

**Then a bare name is interpreted by its field.** Once a sub-pattern is
assigned to a field:

- the field's own name binds the field;
- a fieldless constructor of the field's type matches that constructor, as at
  a branch root: a fieldless member of its enum type, or its record type when
  that has no fields;
- any other bare name is a static error.

A spelling that is both the field name and a member of the field's enum type
is ambiguous, whether or not that member has fields: it reads as the binder
and as a constructor pattern written without its parentheses. Write `name()`
(or a qualified name) for the constructor and `_ as name` for the binder. A
field named like its own record type binds: a record has one constructor, so
both readings match the same values.

A bare name never moves to another field: for a member
`Err(reason: text, fatal: bool)`, the pattern `Err(fatal)` assigns `fatal` to
the first field, `reason`, and is a static error, not a binder for the field
`fatal`. Use a named sub-pattern (`Err(fatal = fatal)`) to select a field, or
`_ as fatal` to bind the first field under that name.

```agl
enum Outcome
  | Ok(value: int)
  | Err(reason: text, fatal: bool)

def describe(r: Outcome) -> text =
  case r of
    | Ok(value) => "ok %{value}"                        # binds the field 'value'
    | Err(reason, fatal = true) => "fatal: %{reason}"
    | Err(_ as why, fatal) => "error: %{why} (%{fatal})"  # renamed binder
```

The fully named spelling of `Ok(value)` is `Ok(value = value)`; a binder is
renamed with an as-pattern, as in `Ok(value = _ as v)`.

A sub-pattern, positional or named, is itself any pattern — a wildcard,
literal, field-directed bare name, explicit binder, or another constructor
pattern — so patterns nest arbitrarily. Here the last arm's binder is required
because `int` is an [open domain](#exhaustiveness-and-redundancy):

```agl
enum Response
  | Complete
  | Failed(code: int)

def describe(response: Response) -> text =
  case response of
    | Complete => "complete"
    | Failed(code = 503) => "unavailable"  # nested scalar literal
    | Failed(code = code) => "error %{code}"  # matched-field binder covers other ints
```

Static rules:

1. A constructor pattern requires a **record- or enum-typed scrutinee**;
   matching one against any other type, including an exception, is a static
   error.
2. An enum-member record must belong to the scrutinee's enum. A record
   constructor must denote the scrutinee's exact record type. Qualifiers and
   type aliases stand for what they name, but module identity and instantiated
   type arguments must agree.
3. Each field may appear at most once in a pattern.
4. Fields not mentioned in the pattern are ignored (patterns need not be
   complete).
5. A name may be bound only once per pattern.
6. A positional sub-pattern must precede all named sub-patterns. A positional
   sub-pattern that lands on a named-only field (no positional slot left) is a
   static error unless it is a bare name (read as `name = name`).
7. Naming a positional-only field in a named sub-pattern is a static error;
   rename its binder with an as-pattern in the field's positional slot instead
   (`Rect(_ as w)`).

### Patterns on generic nominal types

Constructor patterns work on instances of **generic** enums and records
([Generics](generics.md)) exactly as on monomorphic ones, unqualified or
qualified. When the scrutinee is a concrete instance such as `Option[int]`, a
destructured field is bound at the **instantiated** type — matching
`Some(value)` against an `Option[int]` binds `value: int`:

```agl
enum Option[T]
  | None
  | Some(value: T)

def describe-option(o: Option[int]) -> text =
  case o of
    | Option::None => "missing"
    | Option::Some(value) => "found %{value}"   # value: int
```

- The `Option::` qualifier is optional, since the scrutinee's static type
  determines constructor ownership; when present, it must agree with that
  type.
- The type arguments come from the scrutinee; an applied qualifier
  (`Option[int]::Some(value)`) is allowed and must match them.

Records follow the same rule, and a record alias is also a
constructor-pattern spelling for its target:

```agl
record Box[T]
  value: T

type IntBox = Box[int]

def unbox(box: IntBox) -> int =
  case box of
    | IntBox(value) => value    # value: int
```

## Matching semantics

1. The scrutinee is evaluated exactly once.
2. Branch patterns are tried **in order**; the first matching branch runs.
3. Pattern variables are bound as immutable snapshots of the selected field
   values in a fresh branch scope ([Bindings and scope](bindings-and-scope.md)).
   Reassigning a `var` field after matching does not change the bound name,
   though a bound array, dictionary, or record value still aliases that value.
4. Every possible scrutinee value matches some branch, and every branch is
   selectable for at least one value (see below), so a valid `case` always
   selects a branch.

## Exhaustiveness and redundancy

Every `case` must be **exhaustive**, and every arm **non-redundant**; a
violation of either is a static error.

- **Exhaustive.** The arms together must cover every value of the scrutinee
  type. Coverage includes the complete nested pattern, not only the outer
  constructor: matching `Some(true)` and `None` does not cover `Some(false)`.
- **Non-redundant.** An arm is redundant when every value it could match is
  already covered by earlier arms, as with duplicate arms or arms after a
  wildcard. Partial overlap is allowed when the later arm still matches at
  least one new value.

How a type's values can be covered depends on its **domain**:

| Domain | Types | Covered by |
| ------ | ----- | ---------- |
| closed | an enum (its member records), a record (its one constructor), `bool` (`true`, `false`) | listing every remaining constructor or literal, or an irrefutable wildcard or binder |
| open | `int`, `decimal`, `text`, `json`, arrays, dictionaries, exceptions, `unit`, functions, an unresolved type parameter | an irrefutable wildcard or binder only |
| empty | `bottom` | nothing: every arm is redundant |

- **Records.** A record type has exactly one constructor, so its empty
  constructor pattern (for example, `Point()`) covers every `Point` value,
  whatever its field domains. A record pattern that constrains fields is
  exhaustive only if its nested patterns cover those fields; an empty
  record-constructor pattern can cover the remainder.
- **Nesting.** The rule applies recursively: a payload of enum or `bool` type
  may itself be covered by a complete set of nested patterns.
- **Open domains.** A finite set of literals cannot exhaust an open domain;
  the remaining values need an irrefutable wildcard or binder pattern, also
  when the open domain occurs inside a constructor payload.
- **`bottom`.** A diverging expression (`raise`, `return`, `break`, or
  `continue`) produces no value to match, so every arm of a `case` over
  `bottom` is redundant.

`MatchError` is an ordinary constructible exception, not an automatic `case`
fallback. To reject part of a domain deliberately, cover it with an arm that
raises it explicitly ([Exceptions](exceptions.md#matcherror)):

```agl
enum Response
  | Complete(body: text)
  | Rejected(reason: text)
  | Deferred

def body-of(response: Response) -> text =
  case response of
    | Complete(body) => body
    | _ as other =>
      raise MatchError(
        message = "expected a completed response",
        scrutinee-type = "Response",
        scrutinee = other as json,
      )
```

## `is` versus `case`

Use `is` / `is not` ([Expressions](expressions.md#enum-member-and-exception-tests-is-is-not))
to test an enum member without destructuring — typically in `if` and `until`
conditions — and `case` when you need its fields:

```agl
enum Review
  | Pass
  | Fail(issues: array[text])

program def main(artifact: text) -> unit =
  var current = artifact
  do[3]
    let review: Review = ask "Review %{current}"
    case review of
      | Fail(issues) => current := ask "Fix %{issues} in %{current}"
      | Pass => ()
  until review is Pass
```

| | `is` / `is not` | `case` |
| --- | --------------- | ------ |
| Result | `bool` | the selected branch's value |
| Tests | one enum member, or one exception type | every arm, exhaustively |
| Binds fields | no | yes |
| Narrows the tested value's type | no | no; fields are reached through sub-pattern binders |

`is` / `is not` also apply to generic enum instances, with the member qualified
as in a pattern:

```agl
program def main() -> unit =
  let probe: Option[int] = Some(99)
  if probe is Option::Some => print "probe is some"
  if probe is not Option::None => print "probe is not none"
```

There is no constructor pattern for exceptions (rule 1 above); use
`case e as? T of` to test and destructure together ([`is` on
exceptions](expressions.md#enum-member-and-exception-tests-is-is-not)):

```agl
exception Problem
exception Timeout extends Problem
exception Detailed extends Problem
  detail: text

def describe(e: Problem) -> text =
  case e as? Detailed of
    | Some(value) => "detail: %{value.detail}"
    | None =>
      if e is Timeout => "timed out" else => e.message
```
