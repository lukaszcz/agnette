# Strings and Interpolation

[← Index](index.md)

Every string literal in AgL is a **template**: a sequence of literal text
fragments and [holes](#interpolation), each hole a `%`-form whose value is
inserted as text. A template evaluates to `text`:

```agl
program def main(name: text) -> unit =
  print "Hello, %{name}! Your home is %${HOME}."
```

The quoted forms, triple-quoted dedent, and the `$` literal's payload are
lexical ([Strings and templates](lexical-structure.md#strings-and-templates));
this chapter specifies escapes, holes, and rendering.

## Interpolation

A template has four hole forms. Each opens with `%`:

| Hole | Meaning |
| ---- | ------- |
| `%{expr}` | the value of `expr`, rendered as text |
| `%!{expr}` | `expr` rendered as text, then [shell-quoted](#shell-quoted-holes): `%{std/prelude::shell-quote("%{expr}")}` |
| `%${NAME}` | the environment variable `NAME`: `%{std/prelude::getenv("NAME")}` |
| `%!${NAME}` | the environment variable, shell-quoted: `%!{std/prelude::getenv("NAME")}` |

All hole forms are the same in quoted, triple-quoted, and `$` templates.

**Expression holes.** An expression hole holds any expression, `case` and `if`
included (`"%{if n == 1 => "one" else => "many"}"`). Its value is converted to
text by the [uniform rendering rules](#uniform-rendering-rules), the same in
every position: an `ask` prompt, a `print` argument, an `exec` command, or any
other template.

**Environment holes.** `NAME` is an AgL identifier. The hole reads the
environment snapshot supplied to the running program, and a missing variable
raises the same exception as the `getenv` call the hole stands for.

**Holes that are calls.** The environment and shell-quoted holes are calls
qualified through the prelude, so they need no import, a local binding named
`getenv` or `shell-quote` does not affect any hole, and they are available
wherever the prelude is.

**Literal `%` and `$`.**

- A `%` that begins no complete opener — `%$` without a complete `{NAME}`, or
  `%!` not followed by `{` or a complete `${NAME}` — is literal text.
- `${…}` is always literal text: `"${HOME}"` is the seven characters
  `${HOME}`.
- `\%` writes a literal percent sign, so `\%{`, `\%!{`, `\%${`, and `\%!${`
  write the openers literally.

**Constant templates.** A template whose holes are all constant, and shown by no
[custom `Show` instance](#custom-show-instances), is itself a
[constant expression](bindings-and-scope.md#constant-expressions), so it may
fill a position that runs no code — an attribute argument, a `builtin var`
default, a root binding initializer. Environment and shell-quoted holes are
calls and so are never constant. Nor is a hole whose type contains an exception or
a type variable: what shows its value is not known.

### Shell-quoted holes

A shell-quoted hole renders its value to text like any hole, then quotes that
text as one literal POSIX shell word (the [quoting
functions](shell-execution.md#quoting-functions) give the exact form).
Whatever the value holds — spaces, quotes, `$(…)`, `;`, globs, newlines — a
shell reads it back as exactly the rendered text.

```agl
program def main() -> unit =
  let name = "it's here"
  # The shell sees: ls -- 'it'\''s here'
  let listing: text = exec "ls -- %!{name}"
  # The shell sees: echo '[1, 2]' '3'
  let echoed: text = exec $ echo %!{[1, 2]} %!{3}
  print(listing ++ echoed)
```

A non-text value is rendered first and the rendering is quoted, so an array
becomes one word, not one word per element.

## Escapes

| Escape | Decodes to |
| ------ | ---------- |
| `\"` | `"` |
| `\'` | `'` |
| `\\` | `\` |
| `\/` | `/` |
| `\b` | backspace |
| `\f` | form feed |
| `\n` | newline |
| `\r` | carriage return |
| `\t` | tab |
| `\%` | `%` (also escapes a following hole opener) |
| `\uXXXX` | the Unicode scalar value `U+XXXX` |

Any other escape is a lexical error. `\uXXXX` denotes a Unicode scalar value
from its 4 hex digits. An astral character (outside the Basic Multilingual
Plane) is written as an adjacent pair of `\uXXXX` escapes — a UTF-16 high
surrogate (`\uD800`-`\uDBFF`) immediately followed by a low surrogate
(`\uDC00`-`\uDFFF`), as in JSON — which decodes to the one character the pair
encodes. Any other surrogate escape is a lexical error, since a `text` value
never holds a surrogate code point ([Types](types.md#text)).

## The `$` literal

A **verbatim text literal** (`$` literal) is a template like any other,
evaluating to `text`, but treats its payload differently from a quoted
template:

- Only the four [hole forms](#interpolation) interpolate, with the same rules
  and rendering as any other template:

  ```agl
  program def main() -> unit =
    let plan: text = ask $ Plan the rollout to the %${REGION} region.
  ```

- `$VAR`, `$(cmd)`, and every other dollar form are inert payload text.
- The only escape is `\%` immediately before a hole opener, writing the opener
  literally (`\%{`, `\%!{`, `\%${`, `\%!${`); `#`, `;`, quotes, parentheses,
  and every other backslash are literal payload text. So `\\%{x}` is a
  backslash followed by a literal `%{x}`; to place a backslash directly before
  an interpolation, interpolate it (`%{"\\"}%{subdir}`).

The payload's extent, trimming, block dedent, and placement are lexical rules
([Verbatim literals](lexical-structure.md#verbatim-literals)). Because the
literal runs to the end of its line and
[application never chains](lexical-structure.md#operator-precedence), a `$`
literal is the last thing on its line and supplies at most one argument
directly; pipe the result instead of nesting another call after it:

```agl
program def main() -> unit =
  let dir = "."
  print <| exec::[text] $ printf '%s' %!{dir}
```

[Shell execution](shell-execution.md) and [Agent calls](agent-calls.md) show
it supplying `exec`'s and `ask`'s single argument, including on a method
receiver (`reviewer.ask $ …`) and with explicit type arguments
(`ask::[T] $ …`).

## Uniform rendering rules

Every conversion of a value to text — a hole, `print`, `as text` — is
[`Show`](traits.md#show): the value's [custom instance](#custom-show-instances) if
its type has one, and otherwise the following rules, which
[`render`](expressions.md#render) adjusts by its two parameters:

| Value type | Rendered as |
| ---------- | ----------- |
| `text` | verbatim (no quotes); nested inside another value, a quoted AgL string literal |
| `int`, `decimal`, `bool` | plain scalar text |
| `unit` | `()` |
| `json` | compact, single-line JSON |
| `array[E]` | `[e1, e2, …]` — AgL array syntax |
| `dict[K, V]` | `{k1: value1, k2: value2}` — AgL dict syntax, each key in value syntax: a `text` key quoted (`{"a": 1}`), any other key as it renders (`{1: "one"}`, `{Color::Red: 1}`) |
| record | `TypeName(v1, v2, f3 = value3, …)` — AgL constructor form, for an [opaque record](types.md#opaque-records) too. Fieldless: bare `TypeName` (no parens), which round-trips as written. |
| enum | inline member: the same constructor form, qualified `TypeName::Member(…)`; fieldless inline member: `TypeName::Member`. A referenced member keeps its record's own form. |
| exception | `TypeName(v1, v2, f3 = value3, …)` — the same constructor form, positional fields spanning the whole `extends` chain (base fields first) |
| function | an opaque handle ([Function types](types.md#function-types)) |
| [trait value](traits.md#trait-values) | an opaque handle naming the trait without its type arguments, such as `<Show>` |

- **Fields.** A field renders positionally (bare value) iff it is not
  named-only and sits at or before the last positional-only field in
  declaration order; every other field renders as `name = value`. Both groups
  keep declaration order.
- **Single line.** Interpolation, `print`, and `as text` render structured
  values on a **single line**; `render` is multi-line unless `pretty = false`
  ([`render`](expressions.md#render) defines its parameters).
- **Top level versus nested.** A `text` value rendered directly is verbatim,
  and a `json` value printed or interpolated directly is pure JSON. A nested
  `text` value, and a string inside a nested `json` value, is emitted as a
  quoted AgL string literal: full JSON escaping plus `\%` for `%`, so it
  cannot be misread as interpolation syntax and the output is AgL value
  syntax.
- **`bool`** renders as `true` / `false`.
- **`decimal`** renders in plain fixed-point notation — never scientific
  notation — with trailing zeros dropped (`1.50` → `1.5`, `1E+2` → `100`).
- **No wrappers.** No boundary tags or other wrappers are added around
  interpolated values.

For when a rendered value parses back to an equal value, see
[Value syntax](host-environment.md#value-syntax).

### Custom `Show` instances

A [`Show`](traits.md#show) instance replaces these rules for the values of its
type, everywhere they are converted to text, at any depth: in containers, dict
keys and values, record and enum fields, and exception fields.

```agl
record Celsius
  degrees: int

instance Show[Celsius]
  def show(self) = "%{self.degrees}°C"

record Reading
  room: text
  value: Celsius

program def main() -> unit =
  let reading = Reading(room = "kitchen", value = Celsius(21))
  print(reading.value)      # 21°C
  print(reading)            # Reading(room = "kitchen", value = "21°C")
  print([reading.value])    # ["21°C"]
```

- **Nested** inside another value, the result of a custom `show` is a quoted AgL
  string literal, whatever the type of the value shown.
- **At the top level** it is kept as is: `pretty` does not lay it out, and
  `quote-strings` quotes it only if the value shown is a `text`.
- **The static type decides** which instance applies: an [enum member
  record](types.md#enum-types) shown as its enum uses the enum's rendering, and
  shown as itself its own. Likewise, an exception shown at a static type without an
  instance renders the derived way at its runtime type, each field by its own `Show`.
- `value as text` returns a `text` value unchanged, and otherwise what `show`
  returns.

A container literal written directly in a hole keeps the type [described
below](#container-literals-in-interpolation), so its elements are shown as `json`.

### Container literals in interpolation

A non-empty array or dict literal written directly in a hole is checked as
`array[json]` or `dict[text, json]`, respectively, and a container literal
nested inside it as `json`; it keeps AgL container rendering. Its elements are
`json` values, so no `Show` instance of their own types applies to them. Cast
with `as json` when JSON rendering is required:

```agl
record R
  x: int

program def main() -> unit =
  let r = R(x = 1)
  print "%{r}"                              # R(x = 1)
  print "%{r as json}"                      # {"x": 1}
  print "%{[r as json, null]}"              # [{"x": 1}, null]
```

## Templates in `exec` commands

`exec` templates use the same rendering. A plain hole inserts its value
**verbatim** into the command string; only a [shell-quoted
hole](#shell-quoted-holes) quotes. A plain hole carrying runtime text, and a
shell-quoted hole inside quotes the command itself opens, draw [static
warnings](shell-execution.md#hole-warnings). See [Shell
execution](shell-execution.md).

## Errors

Unterminated strings and holes, unknown (such as `\$`) or unpaired-surrogate
escapes, a newline inside an expression hole, and an empty or bracketed `$` literal
are lexical errors ([Lexical structure](lexical-structure.md)).
