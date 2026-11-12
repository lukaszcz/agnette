# Attributes

[← Index](index.md)

An attribute is a `@name` or `@name(args)` prefix on a defining declaration,
or an [inner attribute](#inner-attributes) `@!name` or `@!name(args)` heading a
module or scope region. It annotates that declaration, module, or region for
the compiler or the host; nothing in the program can read it.

## Placement

An attribute may prefix a `record`, `enum`, enum member, `exception`, `type`
alias, any `def` form (`program`, `builtin`, and `extern` included), a
`builtin var`, a field, a parameter, and a `let`/`var` binding. `import`,
`use`, `export`, `infix`, and scope regions take no prefix attribute. Several
attributes may be written in a row; their layout is given in
[Lexical structure](lexical-structure.md#attributes), their syntax in
[Grammar](grammar.md#attributes).

Every built-in attribute but `@config`, `@allow`, `@exempts`, and `@inherit`
takes one constant text expression positionally, or nothing at all; see
[Constant arguments](#constant-arguments) below. `@allow`, `@exempts`, and
`@inherit` take one or more such expressions, `@allow("a", "b")`. `@config`
instead takes one or more `key = value` entries; see [`@config`](#config). An unknown name, a misplaced,
repeated, or conflicting attribute, and an argument list the attribute does not
admit are static errors.

## Inner attributes

An inner attribute `@!name` or `@!name(args)` attaches to the module or named
scope region that encloses it, not to a following declaration. It takes the same
argument list as a prefix attribute. Only `@doc` and `@allow` may be written
this way; any other inner attribute is a static error.

Inner attributes stand in the header position: before every other item of the
module, or immediately after a `scope` header before any item of the region.
Comments and blank lines may precede or separate them. An inner attribute
anywhere else, including inside a function body or block, is a static error.
Each attribute's own rules apply, so `@!doc` appears at most once per module,
and at most once per scope path across all the regions spelling it: a re-opened
`scope s`, or `scope a::b` together with a `scope b` nested in `scope a`, share
one `@!doc`. Their arguments are [constant arguments](#constant-arguments) resolved
from the module root, or from the region's scope. In `scope a::b` they attach to `b`.

```agl
# A comment may come first.
@!doc("""
  Text helpers.

  Version %{version}.
""")
@!allow("tab-indentation")

let version = "1"

scope internal
  @!doc("Helpers not meant for direct use.")
  def helper() -> unit = ()
end internal
```

## Constant arguments

An attribute's text argument is a literal, a template whose holes name
constants, or a reference to a constant — anything the compiler can reduce to
text before the program runs:

```agl
let aspects = "correctness, efficiency"
let rounds = 3

@doc("Review %{aspects} over %{rounds} rounds.")
@command(default-command)
program def review(scope: text) -> unit = print "%{scope}: %{aspects}"

let default-command = "devel review"
```

A name in such an argument, in a hole or on its own, is a constant of the
**declaring module**: one reached from the attribute's own scope region
outward to the module root, or under an explicit scope path. A name reached
only through another module is a static error, as is one that no constant of
this module declares. Order does not matter — a constant denotes its value, so
an argument may name one declared further down the file — while a constant
defined in terms of itself is a static error.

A hole renders a `text`, `int`, `decimal`, or `bool` constant exactly as
interpolation renders it at runtime. An array, dict, constructor, `unit`, or
`null` constant has no compile-time text and cannot fill a hole, though it
is an ordinary constant elsewhere. The whole argument must be text: a
number folds inside a hole, not as the argument itself.

Folding happens first, so an attribute that narrows its text to a particular
spelling — `@name`, `@json-name`, `@command`, `@extern-name`, the `@opt-*`
attributes, and the names of `@allow` and `@exempts` — checks the folded result.

A binding a host can override — a [module parameter](#module-parameters) or an
[engine setting](host-environment.md#engine-settings) — may be named too, and
folds to the value its declaration writes. Attribute text is fixed when the
program is compiled, so it states the declared default, while a reference to
that same binding in an expression reads whatever value the host bound.

## Catalog

| Attribute | Argument | Allowed on | Effect |
| --------- | -------- | ---------- | ------ |
| `@doc("…")` | prose | every defining declaration (`trait` and a trait member included); `@!doc` on a module or scope region | Describes the declaration, module, or region; hosts show it in help, and enum-member prose annotates derived JSON Schema. |
| `@arg-pos` | none | `def` parameter, field, or their declaring `def`, `record`, `exception`, enum member, or trait member | Positional-only zone. |
| `@arg-std` | none | same | Standard zone (positional or named). |
| `@arg-named` | none | same | Named-only zone. |
| `@extern-name("…")` | Python identifier | `extern def` | Names the companion function. |
| `@param` | none | module-root or scope-region `let`/`var` binding; `def`, `extern def`, or `program def` parameter | Exposes the binding or parameter as a host parameter. |
| `@opt-name("…", ...)` | one or more flag words | `program def` parameter, `@param` parameter, or `@param` binding | External spelling: flag, `--no-` negation, config key, completion. |
| `@opt-short("c", ...)` | one or more ASCII letters | `program def` parameter, `@param` parameter, or `@param` binding | One-letter flag `-c`. |
| `@opt-env("VAR", ...)` | one or more variable names | `program def` parameter, `@param` parameter, or `@param` binding | Environment fallback when no CLI token supplies the value. |
| `@opt-metavar("…")` | placeholder | `program def` parameter, `@param` parameter, or `@param` binding | Value placeholder in usage and help. |
| `@opt-hidden` | none | `program def` parameter, `@param` parameter, or `@param` binding | Omits the flag from help and completion; the parameter still binds. |
| `@inherit("a.b.c", ...)` | one or more dotted config addresses | `program def` parameter, `@param` parameter, or `@param` binding | Defaults the parameter to the configured value of another command's parameter; see [`@inherit`](#inherit). |
| `@name("…", ...)` | one or more AgL identifiers | field, enum member, or record declaration | Alternative external name; default JSON name. |
| `@json-name("…")` | non-empty text, not `"$case"` | same | Overrides the JSON name only. |
| `@command("…", ...)` | one or more command paths | `program def` | Registers the program as that package command. |
| `@allow("name", ...)` | one or more warning names | every defining declaration; `@!allow` on a module or scope region | Hides the named static warnings within the declaration, module, or region. |
| `@exempts("name", ...)` | one or more exemptable warning names | any `def` form or trait member | Exempts the function's call results from the named static warnings. |
| `@shell-quoted` | none | any `def` form or trait member | Declares the function's call results complete, quoted shell words. |
| `@opaque` | none | `record` | Declares a host-created handle type that source cannot construct or update and that is not data. |
| `@config(key = value, ...)` | one or more keyed entries | `program def` | States the values module parameters, function parameters, program arguments and engine settings take when this program is selected. |

## Zone attributes

`@arg-pos` (positional-only), `@arg-std` (positional or named), and
`@arg-named` (named-only) are mutually exclusive. In front of a `def`
parameter or field they zone that entry; in front of the declaration they set
the zone of every entry that names none. A lambda parameter takes no zone
attribute. Zones, their default per declaration form, and their ordering rule:
[parameters](functions.md#parameters) and
[record fields](types.md#field-zones); zones in patterns:
[Pattern matching](pattern-matching.md).

## `@doc`

One [constant text expression](#constant-arguments) of prose. It never changes
a declaration's meaning. On a module or scope region it is written `@!doc` and is that module's or
region's documentation. A host shows a `program def`'s `@doc` as the
program's description (never its module's `@!doc`) — wherever the program runs, including as the prose of
the command it registers — and each host-facing parameter's `@doc` as that
parameter's help ([Host environment](host-environment.md#help)). Where a host
has room for one line only, such as a listing of commands, it shows the
opening paragraph.
An inline enum member's `@doc`, or a referenced member record's own `@doc`, is
the `description` of that member's `oneOf` alternative in a
[derived JSON Schema](agent-calls.md#derived-json-schema). A record's, enum's,
member's, or field's `@doc` also reaches the companion of an extern with a `Decodable` entry
through its [type descriptor](ffi.md#type-descriptors).

## `@extern-name`

Names the Python companion function of an `extern def` when it differs from
the declared AgL name ([Python FFI](ffi.md#declarations-and-companions)).

## `@name` and `@json-name`

Placement: a field of a record, exception, or enum member; an inline enum
member; or a record declaration (a record's own `@name`/`@json-name` doubles
as its JSON tag wherever it is an enum member). Not legal on an enum or
exception declaration, a parameter, a binding, a function, or a `type` alias.

`@name("…", ...)` takes one or more distinct AgL identifiers that are not hard
keywords; soft keywords are fine. Each is an alternative external name. The
first is the default JSON name when no `@json-name` is given.

`@json-name("…")` takes any non-empty text except `"$case"` (reserved for
the enum-member discriminator). It overrides the JSON name only, leaving the
declared name and any `@name` untouched everywhere else.

Effective JSON name: `@json-name` if present, else the first `@name` argument, else the
declared name. This is the object key a record or exception field encodes
and decodes under, and the JSON tag naming a record wherever it inhabits an
enum, wherever a value crosses JSON: agent structured output, `as`/`as?`
casts, program parameters, and [uncaught-exception
reports](host-environment.md#results-and-termination). A dict key of an enum
whose members have no fields encodes as its member's tag ([Dict wire
forms](types.md#dict-wire-forms)). Rendering (`print`, string
interpolation, …) always uses the declared name.

Two sibling fields or enum members whose effective JSON names collide, or
whose declared/`@name` spellings collide, are static errors, checked across
a record's own fields, an exception's inherited field chain, and an enum's
members (inline and referenced alike).

A record's, enum member's, or field's `@name` arguments are also accepted in place of
the declared name in [host value syntax](host-environment.md#value-syntax):
`Square` and `sq` both construct the `Square` member below.

```agl
enum Shape
  | @name("sq") Square
      side: int
  | Rect
      @json-name("w") width: int
      @json-name("h") height: int
  | Circle

record Job
  @name("file") @json-name("file_path") file-path: path
  shape: Shape
```

## `@command`

`@command` registers a `program def` as a command of the package that owns its
module ([Packages](packages.md#programs-and-commands)). Each argument is a
command path: space-separated words naming the command a reader invokes, so
`@command("devel review")` is invoked as `devel review`. A path whose first
word is one of the host's own commands, or any word of which looks like an
option, is a static error; validating the package also rejects a first word
naming one of AgM's config sections
([`agm pkg`](../../commands/pkg.md#commands)). It appears at most once, and on
a `program def` alone. The first path is canonical; later paths are aliases.

A command is a way to refer to a program, so the registration carries no prose
of its own: the program's `@doc` describes it wherever it runs, the listing of
its command included.

```agl
@command("devel review")
@doc("Review the working tree and report findings by severity.")
program def main(@arg-pos subject: text) -> unit =
  print "reviewing %{subject}"
```

A program outside a package registers nothing: nothing reads its `@command`.

## `@allow` and `@exempts`

Both take one or more [constant text expressions](#constant-arguments), each
naming a [static warning](warnings.md). An unknown name, or a name repeated within
one attribute, is a static error; the error points at the offending argument.
Neither attribute changes what a program computes. Their semantics are described
under [Suppression with `@allow`](warnings.md#suppression-with-allow) and
[Exemption with `@exempts`](warnings.md#exemption-with-exempts).

`@allow` may prefix every declaration that takes attributes; its region is the
whole declaration, attributes included. As `@!allow` on a module or scope region
its region is the whole module or region, nested declarations included. `@exempts` may prefix any `def` form:
`def`, `program def`, `extern def`, `builtin def`, a method, or a trait member; on any other
declaration it is a static error.

```agl
@allow("tab-indentation")
def double(n: int) -> int =
  @allow("noop-parse-retries")
  let result = n * 2
  result

@exempts("unquoted-exec-hole")
def passthrough(value: text) -> text = value
```

## `@shell-quoted`

`@shell-quoted` declares that every call of the function returns complete,
quoted POSIX shell words, as `shell-quote` and `shell-join` do. It may prefix
any `def` form, a method included, or a trait member; on any other declaration
it is a static error. Like `@exempts`, it belongs to the function, so it holds in every module
that imports it, and it does not change what a program computes. A direct call
of the function in a hole of an `exec` command is exempt from
`unquoted-exec-hole` and is checked by `shell-quoted-hole`; see [Hole
warnings](shell-execution.md#hole-warnings).

```agl
@shell-quoted
def shell-option(name: text, value: text) -> text = "--%{name}=" ++ shell-quote(value)
```

## `@opaque`

`@opaque` prefixes a `record`; on any other declaration it is a static error.
The record's values are created by a companion or the host, never by source:
construction, in every form, and `with` updates are static errors, and the
type is non-data (no equality, no `json` conversion, not an `ask` or `exec`
output type). Its fields are read-only (a `var` field is a static error), and it may be generic. See [Opaque
records](types.md#opaque-records) and [minting opaque values](ffi.md#opaque-values).

```agl
@opaque
record Handle[T]
  id: int
```

## Module parameters

`@param` exposes an ordinary static `let` or `var` binding as a module
parameter. The binding must be at module root or directly in a scope region
(never in a function, block, or lambda), must bind a name rather than `_`, and
must have an initializer; it cannot be a `builtin var`. Its annotated or
inferred type must be closed and decodable at the host parameter boundary. The
module parameters of the module root, and of each scope region, need distinct
external names; different routes may reuse one.

How a host value takes the initializer's place: [Host
parameters](host-environment.md#host-parameters). A `var` stays mutable
after a host value is bound; when exported (see
[Modules](modules.md#re-exports-and-visibility)), an importer may also write
it.

The [host parameter attributes](#host-parameter-attributes) and `@doc` apply to
the binding; its external name is its `@opt-name`, else its declared name.
Flags, configuration routes, precedence, help, and REPL behavior:
[Host parameters](host-environment.md#host-parameters).

```agl
@param @doc("Log level") @opt-short("l") var level: int = 1

scope debug
  @param @opt-name("trace") let tracing = false
end debug
```

## Function parameters

`@param` also marks a value parameter of a `def`, `extern def`, or `program def`
declared at module root or in a scope region as a host parameter. The parameter
must have a default and a name other than `_`. A lambda parameter, a parameter
of a `builtin def` or of an operator-named `def`, a method's `self`, and a
positional-only `program def` parameter cannot carry it. The
parameter's type must be closed (a generic `T` is rejected) and decodable at
the host parameter boundary, like a module parameter's. The `@param` parameters
of one function need distinct external names.

The [host parameter attributes](#host-parameter-attributes), `@doc`, and the
[zone attributes](#zone-attributes) apply to the parameter; its external name is
its `@opt-name`, else its declared name. The parameter stays an ordinary
parameter of its function: an explicit argument at a call always supplies its
value, and a host value replaces only the default, for every call of any
program that reaches the function. Flags, configuration routes, precedence, and
help: [Host parameters](host-environment.md#host-parameters). On a `program
def`, the parameter is also a program argument, bound at the entry call; its
host value then defaults every other call that omits it.

```agl
def refine(@param @doc("Round limit.") @opt-name("max-steps") steps: int = 4) -> int = steps
```

## `@config`

`@config` states, in source, the values a `program def` selects for module
parameters, function parameters, program arguments and engine settings when it
is the program a host runs — the source-level counterpart of that program's
own configuration table. It takes
one or more `key = value` entries, comma-separated and optionally spanning
several lines with a trailing comma, and is legal only on a `program def`, at
most once.

Each `key` is an ordinary AgL reference — bare, qualified relative to the
enclosing scopes, anchored with a leading `::`, or a module route — resolved by
ordinary scope lookup in the scope that declares the `program def` (not its
own parameter scope). The same visibility and import rules apply as for any
reference: a target reached only through another module still needs that
module imported to be named.

Each key must resolve to a [module parameter](#module-parameters) — a
`@param` binding anywhere in the program's transitive import closure,
including its own module — or one of the root `std/config` [engine
settings](host-environment.md#engine-settings), or name a parameter of a
function as `function::parameter`. The function is any `def` the key
reaches by the same reference rules (`review::refine::max-steps`; a method
through its receiver, `review::Counter::bump::by`; the selected program
itself, `main::count`), and the parameter is named by its declared name, not
its `@opt-name`. It must be a [`@param`](#function-parameters) parameter, or
a parameter of the `program def` carrying the `@config`; either way it must be
addressable by name, so a positional-only (`@arg-pos`) parameter is no target,
as it has no key in a configuration file. Any other target (a plain `let`/`var`, a
non-engine `builtin var`, a function, a type, a parameter of a `def` that is
not `@param`, a non-`@param` parameter of another `program def`) is a static
error, as is a key that resolves to no declaration
— which includes a bare name that only a signature parameter binds, since a
`program def`'s own parameter scope is not where a `@config` key resolves; the
program's own parameters are written `main::count`. Two entries addressing the
same target, by any two spellings, are a static error.

A module or function parameter target the program does not reach has no
effect. A `@param` function parameter's value is a default for every call that
omits the argument, like a host value; the carrying program's own parameter is
bound as an argument when that program is selected.

Each `value` is a [constant expression](bindings-and-scope.md#constant-expressions),
checked against the target's declared type — the module or function
parameter's own type, or the engine setting's type.

```agl
import std/config
import std/log

@param let retries: int = 1

scope Debug
  @param let verbose: bool = false
end Debug

def refine(@param steps: int = 4) -> int = steps

@config(
  retries = 5,
  Debug::verbose = true,
  refine::steps = 8,
  main::count = 3,
  config::timeout = Some("30m"),
  log::level = log::Level::Debug,
)
program def main(count: int) -> unit = print retries
```

`@config` applies only when its `program def` is the **selected** program: a
program reached through an ordinary call, or a sibling `program def` in the
same module that is not selected, keeps its own parameters and settings
unaffected by it. `agm check` and the REPL validate a `@config` attribute
statically and apply nothing. Where `@config` ranks against the command line
and configuration files: [Precedence](host-environment.md#precedence).

## `@inherit`

`@inherit("tools.review.limit", ...)` makes a host parameter default to the
value configured for a parameter of another command, so related commands share
one setting. Each argument is a constant text address of two or more
dot-separated words (ASCII letters, digits, `_`, interior `-`); a repeated
address is a static error. A command word of any other spelling, such as one
containing a dot, cannot be addressed. It applies to a `program def`
parameter, a [`@param`](#function-parameters) parameter, or a
[`@param`](#module-parameters) binding; a positional-only `program def`
parameter cannot carry it.

An address names a registered command (or its alias) followed by a
configuration key of that command: the longest leading words naming a command
path are the command, the rest is the key, so `tools.review.max.steps` reads
the key `max.steps` of `tools review`. The first address that yields a value
supplies it. Only configuration is read: the command's program tables
(its command-path and inherited group tables) and its package's
[manifest `[config]`](../../commands/pkg.md#config) — never that command's
command line, environment, `@config`, or `@inherit`, so inheritance does not
chain. An address naming no registered command, or a command group, contributes
nothing and draws a warning in a loose source; inside a package it is a
[`pkg check`](../../commands/pkg.md#commands) validation error, as is a key that is
no argument, `@param` spelling, or engine setting of the target program.

The value is decoded as the inheriting parameter's own type, with relative path
values anchored to the file that defines them; a value its type rejects is a
configuration error naming both parameters. Where `@inherit` ranks:
[Precedence](host-environment.md#precedence). `agm check` and the REPL validate
`@inherit` statically and apply nothing.

```agl
@command("tools audit")
program def audit(@inherit("tools.review.limit") limit: int = 10) -> unit =
  print limit
```

## Host parameter attributes

`@opt-name`, `@opt-short`, `@opt-env`, `@opt-metavar`, and `@opt-hidden`
shape how a `program def` value parameter ([Program
definitions](program-structure.md#program-definitions)), a
[`@param`](#function-parameters) parameter, or a
[`@param`](#module-parameters) binding is addressed by the host; their effects
are in the [catalog](#catalog). Beyond it:

- Each `@opt-name` is a flag word; the first is canonical and the rest are alternate flags and
  config keys. A flag word uses ASCII letters and digits with single interior hyphens.
- `@opt-short` accepts one or more ASCII letters as short flags.
- `@opt-env` tries its variables in order; unset and empty variables supply nothing.
- A positional-capable parameter under `@opt-hidden` keeps its usage slot.

A positional-only program parameter is never addressed by name, so `@opt-name`,
`@opt-short`, `@opt-env`, and `@opt-hidden` on one are static errors.
`@opt-metavar` and `@doc` still apply to it.

```agl
@doc("Deploy a release tag.")
program def main(
  @doc("Release tag.") @opt-metavar("TAG") @arg-pos tag: text,
  @doc("Cluster to deploy to.") @opt-name("to") @opt-env("DEPLOY_CLUSTER") cluster: text = "staging",
  @opt-hidden @opt-env("DEPLOY_SKIP_CHECKS") skip-checks: bool = false,
) -> unit =
  let mode = if skip-checks => "unchecked" else => "checked"
  print "deploying %{tag} to %{cluster} (%{mode})"
```

In `deploy.agl`, `agm exec deploy.agl v1.4 --to prod` deploys to `prod`, and
with no `--to` the cluster comes from `DEPLOY_CLUSTER`, else `staging`. Help
lists `TAG` and `--to`; `--skip-checks` and `DEPLOY_SKIP_CHECKS` work but stay
unlisted.

Value resolution and help: [Program arguments](host-environment.md#program-arguments)
and [Precedence](host-environment.md#precedence).
