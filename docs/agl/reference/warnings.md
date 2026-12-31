# Static Warnings

[← Index](index.md)

A **static warning** is an advisory diagnostic from the static checks: it names
a likely mistake in a program that is otherwise valid. Every warning has a
**name**, and the names below are the whole catalog. Unlike a static error, a
warning does not stop a program by default, but a host can raise any warning to
an error, silence it, or leave it as a warning.

## Catalog

| Name | Reported when | Exemptable |
| ---- | ------------- | ---------- |
| `tab-indentation` | A TAB character appears outside string content: in indentation, between tokens, in a comment, or in an interpolation hole ([layout rules](lexical-structure.md#layout-indentation-newlines-continuation)). | no |
| `noop-parse-retries` | An `ask` or `exec` call passes `parse-error-retries` with a `text` target, which never fails parsing ([`parse-error-retries`](agent-calls.md#parse-error-retries)). | no |
| `unquoted-exec-hole` | A plain hole inserts runtime text into a shell command verbatim ([Hole warnings](shell-execution.md#hole-warnings)). | yes |
| `shell-quoted-hole` | A shell-quoted hole sits inside quotes the shell command text itself opens ([Hole warnings](shell-execution.md#hole-warnings)). | no |
| `unused-module-doc` | A [REPL](../../commands/agl.md#agm-repl) entry or loaded source starts with a module-level `@!doc`, which documents nothing there. | no |

A warning is reported at its source position as `warning: message [name]`,
ending in its name in brackets.

Three mechanisms decide whether a warning is reported:

| Mechanism | Set by | Scope | Effect |
| --------- | ------ | ----- | ------ |
| [Level](#levels) | the host, per warning name | every source of the run | drops the warning, reports it, or makes it an error |
| [`@allow`](#suppression-with-allow) | the source that contains the warning | one declaration, scope region, or module | hides the warning there, at any level |
| [`@exempts`](#exemption-with-exempts) | the function whose call sits in a hole | every direct call of that function, in every module | the call draws none of the named warnings |

## Levels

A warning is reported at one of three levels:

| Level | Effect |
| ----- | ------ |
| `allow` | Dropped: not reported. |
| `warn` | Reported; the program is unaffected. The default for every warning. |
| `deny` | Reported as an error (`error: message [name]`), so the program has a static error and nothing executes. |

The level is a host setting by warning name, never part of a program, and a
source [`@allow`](#suppression-with-allow) outranks it. A host may let its users
set it per warning; `agm` reads a [`[warnings]` configuration
table](../../commands/config.md#warnings) and a `--warning NAME=LEVEL` flag on
[`exec`, `check`, and `repl`](../../commands/agl.md#diagnostics-and-warnings),
with the flag winning over the table. [`agm test`](../../commands/agl.md#agm-test) takes the
flag only.

## Suppression with `@allow`

[`@allow("name", …)`](attributes.md#allow-and-exempts) hides the named warnings
reported anywhere inside the declaration it prefixes:

```agl
program def main(name: text) -> unit =
  @allow("unquoted-exec-hole")
  let listing: text = exec "ls %{name}"
  print listing
```

- **Region.** The region runs from the declaration's first attribute to its
  last token; declarations nested in it inherit it.
- **Modules and scope regions.** `@!allow("name", …)` written as an
  [inner attribute](attributes.md#inner-attributes) of a module or scope region
  hides them throughout that whole module or region in the same way.
- **What stays reported.** A warning outside the declaration, in another
  module, or not named stays reported.
- **Levels do not apply.** A hidden warning is never reported at any level, so
  a `deny` cannot turn it into an error.
- **Unresolved modules.** While a static error keeps a module's names from
  being resolved, its `@allow` regions are unknown, so that module's warnings
  are withheld: neither reported nor denied.

## Exemption with `@exempts`

Some warnings are about a value placed in a hole; those are marked *exemptable*
in the catalog. [`@exempts("name", …)`](attributes.md#allow-and-exempts) on a
function declares that a direct call of it, or of the method, placed in a hole
of a [shell command](shell-execution.md#hole-warnings) is exempt from the
named warnings:

```agl
@exempts("unquoted-exec-hole")
def passthrough(value: text) -> text = value

program def main(name: text) -> unit =
  exec "echo %{passthrough(name)}"
```

- **Exemptable names only.** `@exempts` may name only exemptable warnings;
  naming any other warning is a static error.
- **It belongs to the function**, so it holds in every module that imports it.
- **Direct calls only.** The result of any other expression, such as
  `passthrough(value) ++ "x"` or a function value bound to another name, is not
  exempt.
- **Related.** It is how `shell-raw` makes its holes exempt. A
  [`@shell-quoted`](attributes.md#shell-quoted) function, such as `shell-quote`
  or `shell-join`, is exempt from `unquoted-exec-hole` without naming it.

## Hosts and installed libraries

A host does not report warnings from installed libraries, such as the standard
library or an installed package, at any level: the user cannot act on them, so
they can neither print nor be denied. Warnings from code the user is developing
or running locally are reported as usual.
