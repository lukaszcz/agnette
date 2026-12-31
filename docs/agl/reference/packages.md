# Packages

[← Index](index.md)

A package is a portable, versioned collection of AgL modules. To the language
it is a module tree with a name: every module the package provides has a
[slash path](modules.md#slash-path-identity) whose first segment is the package
name, and a package module sees only the modules it is entitled to.

The manifest format, dependency resolution, the package store, and the
`agm pkg` commands are host mechanisms described in the
[package command reference](../../commands/pkg.md); this chapter covers what a
package means to AgL source.

Two terms recur. A **package module** is a module file inside a package's
module tree. A **loose module** is any other source: a file no package owns,
`-c` source, or a REPL entry.

## Layout and identity

A package is a directory holding a `package.toml` manifest and a module tree
in its `src/` subdirectory, optionally with [test modules](#test-modules) in
`tests/`. Everything else in the directory — prompts, templates, data — is a
resource, laid out freely outside these two trees.

```
review-tools/
  package.toml          # manifest: name, version, dependencies, commands
  src/                  # module tree: modules import as review-tools/...
    review.agl
    review.py           # extern companion, beside its module
    lint.agl
  tests/                # test modules: import as review-tools/tests/...
    review.agl
    helpers.agl
  prompts/              # resources, any layout outside src/ and tests/
    review.md
```

- **Name.** The package name must be a single AgL identifier segment and not a
  reserved keyword; validating a package also rejects a name AgM reserves for
  its own commands or config sections
  ([`agm pkg`](../../commands/pkg.md#layout)).
- **Identity.** The name is the mandatory first segment of every module the
  package provides: `review-tools/src/review.agl` has identity
  `review-tools/review`, both inside the package and from any importer.
- **Only `src/` and `tests/` are mounted.** The `src/` tree is mounted under
  the package name, and the `tests/` tree under `<name>/tests`. The package
  root itself is not a search root, so a module file placed elsewhere does not
  belong to the package and is not mounted.
- **Development checkouts.** A package under development — a source checkout
  discovered from an execution root or from a source file's containing tree —
  behaves exactly like an installed one. Its modules keep their
  package-qualified identity, so a file inside the package is compiled the
  same way whether it is executed directly, imported, or invoked through a
  registered command.

## Test modules

A **test module** is a module file in a package's `tests/` tree.
`review-tools/tests/helpers.agl` has identity `review-tools/tests/helpers`. It
belongs to the package like any package module; it differs in who sees what:

- **Importers.** Only test modules of the same package, and
  [loose modules](#import-visibility), may import it. An import from the
  package's `src/` tree or from another package is a static error.
- **Imports.** A test module may also import the packages declared as
  [test dependencies](../../commands/pkg.md#test-dependencies), which `src/`
  modules do not see.
- **Wildcards.** `import review-tools/*` covers `src/` only;
  `import review-tools/tests/*` covers the test modules, leaving out any
  subdirectory of `tests/` that is a package of its own (has its own
  `package.toml`).
- **One file.** An identity that both `src/` and `tests/` define, such as
  `src/tests/helpers.agl` beside `tests/helpers.agl`, is ambiguous. A package
  [fails validation](../../commands/pkg.md#agm-pkg-check) if it has `src/tests/`
  or `src/tests.agl`.
- **Not distributed.** Test modules exist only in source trees: archives and
  installed copies leave `tests/` out.

Which modules are test modules follows from the tree a file is in, not from its
identity.

## Import visibility

Package modules import with the ordinary [import forms](modules.md#imports).
What they may import is restricted:

- modules of the same package, through their package-qualified paths (its
  [test modules](#test-modules) only from a test module);
- modules of packages the manifest declares as dependencies (from a test
  module, as test dependencies too), direct dependencies only — a dependency's
  own dependencies are not visible unless declared too;
- the standard library, which never needs a declaration.

<!-- agl-check: fragment -->
```agl
import review-tools/lint          # same package
import judge/verdict              # declared in [dependencies]
import std/fs                     # always visible
```

- **Outside the set.** An import outside this set is a static error naming the
  missing dependency, even when a module with that path exists on some search
  root.
- **Loose modules are unrestricted.** Loose modules — `-c` source, REPL
  entries, and files no package owns — may import any mounted package module,
  test modules included, alongside their loose neighbours.
- **Ownership follows location.** Ownership follows the file's location, not
  the path spelling and not how the file was reached: a file inside a package
  imports under its package's entitlements whether an import reached it or it
  is the entry program, and a loose module never borrows package visibility by
  sharing a declared dependency's leading path segment.
- **Ambiguity.** The rules are those of every module: a package module path
  must resolve to exactly one file across the mounted roots, and a loose
  module whose path collides with a package module is an ordinary ambiguity
  error.

## Programs and commands

A package module may declare [`program def`](program-structure.md) entry
points like any other module. A program is addressed by its package-qualified
module route and declaration path, `review-tools/review::main`, which is how
the host selects it for execution and how a manifest `[commands]` entry names
it. Inside the package it is an ordinary function.

A program registers itself as a command by carrying
[`@command`](attributes.md#command), whose argument is the command path a
reader invokes; the program's `@doc` is that command's prose. A package's
commands are therefore declared where its programs are, and the manifest need
name only the commands no program claims. Declaring one command path in both
places — a manifest `[commands]` entry and a program's `@command` — is an
error whenever the two name different programs.

```agl
@command("dv review")
@doc("Review the working tree.")
program def main(strict: bool = false) -> unit =
  print "review (strict = %{strict})"
```

A registered command runs its program exactly as a directly executed selected
program runs: its own value parameters and every `@param` binding or
function parameter it reaches form its host surface, with the same
[presentation attributes](attributes.md#host-parameter-attributes),
[flags](host-environment.md#program-arguments), and
[help](host-environment.md#help). Command
groups and aliases are defined in the
[package manifest](../../commands/pkg.md#commands), and either may name a
command a program registers.

A package's [`@test`](attributes.md#test-and-cases) functions belong in its
`tests/` tree: one in a module under `src/` is a validation error.

## Configuration routes

Besides the tables every program reads, three kinds of table configure a
package-owned program
([Config-file schema](host-environment.md#config-file-schema),
[Precedence](host-environment.md#precedence)):

- its package-qualified program table;
- the table of each command or [alias](../../commands/pkg.md#aliases) path
  naming it, with inherited group tables for the path's prefixes;
- its manifest [`[config]`](../../commands/pkg.md#config) table.

With `dv review` registered for the program above, this configures it however
it is run:

```toml
[dv.review]
strict = true
```

## Resources and companions

[`resource` and `resource-dir`](expressions.md#resource-and-resource-dir) in a
package-owned module are anchored at the package root, not at the module's
directory, so a resource path is stable wherever the package is mounted and
whoever imports it.

- The literal path is relative, forward-slash, and cannot escape the package.
- It resolves during linking, and a missing target is a static error.
- Package validation and archive creation check every literal resource target,
  so a resource excluded from an archive — anything under `tests/` named by a
  `src/` module included — fails creation rather than producing a broken
  package.

<!-- agl-check: fragment -->
```agl
import std/fs

let prompt = resource("prompts/review.md")

program def main() -> unit =
  print(fs::read(prompt))
```

An [`extern def`](ffi.md) companion is the `.py` sibling of its module inside `src/` or
`tests/`; there is no separate declaration for it. The third-party Python distributions a
companion imports are declared as PEP 508 requirements in the manifest:

```toml
[python]
dependencies = ["typesafe-sdk>=0.7,<1"]
```

Distributions that only test modules' companions import go in
[`[test.python]`](../../commands/pkg.md#test-dependencies) instead.

Companions run in AgM's own interpreter, whose environment must satisfy the
requirements; installing and checking them is described in
[`agm pkg`](../../commands/pkg.md#python). A run that would import a companion
of a package with an unsatisfied requirement fails before evaluation, naming
the package and the requirement. A test module's companion needs the package's
`[test.python]` requirements too.

## Diagnostics

An import from a package module that reaches outside its package, its declared
dependencies, and the standard library is a visibility error naming the
undeclared package, and an import of a test module by a module that may not see
it names that module. A package with no `src/` module tree or with `src/tests`,
a command that names no valid `program def`, and a literal resource with no
target are reported by package validation before anything runs. A command
registered in a test module is reported by `agm pkg check` only. All of these
are static errors.
