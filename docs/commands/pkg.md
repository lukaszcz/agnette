# Packages

A package is a portable, versioned collection of AgL modules that can register `agm` commands: a
directory holding a `package.toml` [manifest](#manifest), a module tree in `src/`, and optionally
[test modules](../agl/reference/packages.md#test-modules) in `tests/`. `agm pkg`
scaffolds, validates, archives, and installs packages. See the
[AgL package reference](../agl/reference/packages.md) for what a package means to AgL source
(module identity, import visibility, resources).

The usual flow:

```sh
agm pkg init review-tools                   # scaffold package.toml and src/main.agl
agm pkg check review-tools                  # validate; changes nothing
agm pkg install --editable review-tools     # develop: activate the directory in place
agm pkg create review-tools                 # distribute: write review-tools-0.1.0.agmpkg
agm pkg install review-tools-0.1.0.agmpkg   # install an immutable copy
```

| Command | Description |
|---|---|
| [`agm pkg init [DIR] [--name NAME] [--version VERSION]`](#agm-pkg-init) | Scaffold a new package |
| [`agm pkg check [DIR]`](#agm-pkg-check) | Validate a package directory |
| [`agm pkg create [DIR] [-o FILE]`](#agm-pkg-create) | Validate and write a `<name>-<version>.agmpkg` archive |
| [`agm pkg install SRC [--project] [--editable] [--reinstall] [--shadow]`](#agm-pkg-install) | Install and activate a directory or archive |
| [`agm pkg switch NAME@VERSION [--project]`](#agm-pkg-switch) | Switch the active version |
| [`agm pkg uninstall NAME[@VERSION] [--project]`](#agm-pkg-uninstall) | Remove the active package or an exact stored version |
| [`agm pkg list`](#agm-pkg-list) | List installed versions and active editable packages (both stores in a project) |
| [`agm pkg info NAME`](#agm-pkg-info) | Show an active package's metadata and dependency status |
| [`agm pkg sync [--project]`](#agm-pkg-sync) | Install the store's unsatisfied Python requirements |

Conventions shared by these commands:

- **`DIR`** defaults to the current directory.
- **Target store.** `install`, `uninstall`, `switch`, and `sync` act on the global store unless
  given `--project` (see [Project store](#project-store)).
- **`--dry-run`** is available on commands that report planned operations (`init`, `create`,
  `install`, `switch`, `uninstall`, `sync`); read-only `check`, `list`, and `info` do not accept
  it. A dry run prints its plan as `dry-run:` lines and never a result line such as
  `installed NAME VERSION`.
- **Failure.** A command that fails reports the reason on stderr as `error: ...` and exits with
  status 1.

## Concepts

The rest of the page uses these terms.

- **Identity.** A package's name plus its complete version, build metadata included
  ([`[package]`](#package)).
- **Store.** Where installed packages live: the *global store* `<AgM-home>/packages/`, and inside
  a project optionally a [*project store*](#project-store).
- **Active.** Each store has an activation index selecting one version of each package name.
  `install` activates what it installs; `switch` selects another stored version.
- **Effective selection.** The packages a run uses: the global index, then (inside a project) the
  project index replacing same-named entries, then [`[packages]` pins](#version-pins). A
  development checkout of the same name precedes all of them.

A package reaches a run in one of three ways:

| | Installed | Editable | Development checkout |
|---|---|---|---|
| Created by | `agm pkg install SRC` | `agm pkg install --editable DIR` | Nothing: the package tree containing the file being run (or the working directory) |
| Lives in | An immutable copy in the store, with a `RECORD` | The source directory, selected by a store's index | The source directory, selected by no store |
| Source edits | Not seen; install them with `--reinstall` or as a new version | Visible immediately | Visible immediately |
| Runs as `agm COMMAND` | Yes | Yes, re-derived on every dispatch | No; run its programs with [`agm exec`](agl.md#agm-exec) |

## Quick start: a package with a command

```sh
agm pkg init review-tools
# creates review-tools/package.toml and review-tools/src/main.agl
```

Replace the starter program in `review-tools/src/main.agl` (any module under `review-tools/src/`
works) and register it in `review-tools/package.toml`:

```agl
@doc("Review a change")
program def review(target: text, strict: bool = false) -> unit =
  print "reviewing %{target}"
```

```toml
[commands]
pr-review = { program = "review-tools/main::review" }
```

```sh
agm pkg check review-tools
agm pkg install --editable review-tools   # source edits take effect immediately
agm pr-review src --strict                # required `target` is positional, defaulted `strict` a flag
agm pr-review --help
```

## Layout

```
review-tools/
  package.toml        # manifest
  src/                # module tree: modules import as review-tools/...
    main.agl
    main.py           # optional extern companion beside its module
  tests/              # optional test modules: import as review-tools/tests/...
    main.agl
  prompts/            # resources: anything outside src/ and tests/
```

- **Package name.** One AgL identifier segment and not a reserved keyword. `pkg check`,
  `pkg create`, and `pkg install` also reject a name AgM reserves: a built-in command or root
  alias (`wsp`, `wt`), or one of AgM's own config sections (`agent`, `deps`, `modules`,
  `packages`, `params`, `warnings`).
- **Imports.** Package modules may import only their own package, packages declared in
  [`[dependencies]`](#dependencies), and `std`. Test modules may also import
  [test dependencies](#test-dependencies), and nothing else may import them
  ([Test modules](../agl/reference/packages.md#test-modules)). [`agm test`](agl.md#agm-test)
  runs their tests.
- **Tests are not distributed.** Archives and installed copies leave out `tests/` and the
  manifest's `[test]` tables, and neither affects the content hash.

## Manifest

`package.toml` supports `[package]` (required), `[dependencies]`, `[python]`,
[`[test.dependencies]` and `[test.python]`](#test-dependencies), `[commands]`, `[aliases]`, and
`[config]`.
`pkg check`, `pkg create`, and `pkg install` reject a key the schema does not define, so a
misspelled field is an error rather than silently ignored.

### `[package]`

```toml
[package]
name = "review-tools"          # required: one AgL identifier segment, not a keyword or reserved name
version = "1.0.0"              # required: complete semantic version
description = "Review workflows"
license = "MIT"
authors = ["Ada <ada@example.test>"]
repository = "https://example.test/review-tools"
keywords = ["review", "workflow"]
```

| Key | Required | Value |
|---|---|---|
| `name` | yes | The [package name](#layout) |
| `version` | yes | A complete semantic version |
| `description`, `license`, `repository` | no | A non-empty string |
| `authors`, `keywords` | no | A list of non-empty strings |

A package identity is the complete version, build metadata included: `1.0.0+linux` and
`1.0.0+macos` are distinct packages.

### `[dependencies]`

```toml
[dependencies]
std = "0.1"                                          # minimum version; "0.1" means 0.1.0
helpers = { version = "1.2.0", path = "../helpers" }  # local checkout, relative to the package
remote = { version = "2.0.0", url = "https://example.test/remote.agmpkg", hash = "sha256=<64 hex>" }
```

- **Version floor.** A value is a minimum version with no upper bound; build metadata is ignored
  when matching.
- **Sources.** `path` and `url` are optional development and download sources; they cannot be
  combined. A `path` must be relative. A `url` requires a SHA-256 `hash` with a `sha256=`,
  `sha256:`, or `sha256-` prefix, and a `hash` is accepted only beside a `url`.
  [`install`](#agm-pkg-install) uses a source only when no stored version meets the floor.
- **`std`** is an AgM compatibility contract: the running AgM must be at least the declared
  version and in the same release line (same minor for `0.x`, same major from `1.x`).
- **Visibility.** Only direct dependencies are importable; a dependency's own dependencies are
  not.

### `[python]`

```toml
[python]
dependencies = ["typesafe-sdk>=0.7,<1", "tomli; python_version < '3.11'"]
```

`dependencies` lists the third-party Python distributions the package's
[companions](../agl/reference/ffi.md) import, as [PEP 508](https://peps.python.org/pep-0508/)
requirements.

**Declaring requirements**

- These are manifest errors: an invalid requirement, a direct URL reference (`name @ url`), and
  a marker that does not evaluate as a requirement's — one referring to `extra`, `extras`, or
  `dependency_groups`, or comparing values incomparably (such as `os_name ~= "posix"`).
- A distribution may be listed more than once, for example with markers selecting
  per-environment variants.
- Requirements are stored verbatim, as declared, and are part of the package's content hash.

**Checking requirements**

Companions run in AgM's own interpreter, so requirements are checked against its environment:

- A requirement whose marker does not apply is always satisfied.
- A requested extra holds when every requirement the installed distribution declares for that
  extra is itself satisfied.

**Installing requirements**

| Command | What it does with `[python]` requirements |
|---|---|
| [`check`](#agm-pkg-check), [`info`](#agm-pkg-info) | Only report them |
| [`install`](#agm-pkg-install), [`sync`](#agm-pkg-sync) | Install unsatisfied requirements into AgM's interpreter environment |
| The same with `--project` | Install a [project](#project-store) package's requirements into the project's [Python overlay](#python-overlay) instead, which a run consults before AgM's environment |

`sync` installs the requirements of the store's index selection and of the packages its
[sync-layer pins](#version-pins) select, with the [`[test.python]`](#test-dependencies) ones of
editable packages.

**Unsatisfied at run time**

A program whose run imports one of the package's companions while a requirement is unsatisfied
fails before running, with an error naming the package and the requirement. The error suggests
a repair that depends on where the package comes from:

| The package is | Suggested repair |
|---|---|
| Covered by a sync | `agm pkg sync` (`agm pkg sync --project` for a project package) |
| Another store package | Pin it under `[packages]` in the AgM home config (the project config, for a project package) then run that sync, or select it with `agm pkg switch` (`--project`) |
| In no store, such as a development checkout | `agm pkg install [--editable] <root>` |

### Test dependencies

```toml
[test.dependencies]
helpers = { version = "1.0.0", path = "../helpers" }

[test.python]
dependencies = ["hypothesis>=6"]
```

What only the package's [test modules](../agl/reference/packages.md#test-modules) need.

- **Same form.** `[test.dependencies]` takes the values of [`[dependencies]`](#dependencies), and
  `[test.python]` the requirements of [`[python]`](#python). A package name cannot be in both
  `[dependencies]` and `[test.dependencies]`.
- **Visibility.** Test modules see both dependency tables; `src/` modules see `[dependencies]`
  only. When the file run or checked is a test module, its package's test `path` dependencies
  are mounted from the checkout too.
- **Installing.** An [editable install](#agm-pkg-install) is the development install: it resolves
  the package's `[test.dependencies]`, never those of its dependencies. A requirement on the
  package itself reached through them is met by the package. Other installs ignore
  `[test.dependencies]`, and neither activation nor a run checks them;
  [`agm test`](agl.md#module-resolution-and-requirements) does.
- **Python requirements.** `[test.python]` belongs to an editable package's requirements: every
  sync covering it installs them, including the one [`install`](#agm-pkg-install) and
  [`switch`](#agm-pkg-switch) do. [`check`](#agm-pkg-check) reports the unsatisfied ones.
- **At run time.** `[test.python]` is needed only for the companions of test modules. A run that
  would import one while a requirement is unsatisfied fails before running, like a
  [`[python]`](#python) one. The repair is [`sync`](#agm-pkg-sync) when a sync covers the
  editable package, else `agm pkg install --editable <root>`.

### `[commands]`

```toml
[commands]
pr-review = { program = "review-tools/main::review" }

[commands.pr-review.batch] # multi-level command: agm pr-review batch
program = "review-tools/main::batch"
```

Each entry is a command (it names a `program`) or a command group (it does not). How the
registered commands then behave on the command line is described in
[Registered commands](#registered-commands).

**Command paths**

- Nested table components become command words: `[commands.devel.review]` registers `devel
  review`. The equivalent quoted flat form, `[commands."devel review"]`, is also accepted;
  defining one path in both forms is an error.
- A path cannot start with a built-in command or root alias (`wsp`, `wt`), and no word of it may
  start with `-`.
- `pkg check`/`create`/`install` also reject a path (including an `@command` path) starting with
  one of AgM's config sections, like a [package name](#layout). An already-installed registration
  still loads, dispatches, and uninstalls, but one starting with a schema section (`agent`,
  `deps`, `modules`, `packages`, `params`, `warnings`) gets no command-path config table, exact
  or inherited.

**`program`**

- Names the `program def` to run as `<module>::<program>`: `review-tools/main::review` is program
  `review` in module `review-tools/main`, file `review-tools/src/main.agl`.
- The program must belong to this package, take no type parameters, and return unit.
- Its signature arguments and the module and function parameters it reaches, plus the engine
  settings, become the command's host surface.

**`doc`**

- `doc` is the command's prose. A command naming a program never states it: that program's
  source `@doc` supplies it (replacing a `doc` written beside `program`), and an installed
  manifest records the result.
- Command help shows it, then signature options, then one `Parameters of MODULE` section for
  each module declaring a visible reached module or function parameter, then an
  `Execution options` section listing the engine settings and the shared execution options.
  Parameter `@doc` attributes describe their options.

**Command groups**

- Omit `program` for a command group, which must have descendant commands. Its only prose is its
  own `doc` (TOML multiline strings work; a paragraph holding an indented line keeps its layout
  in help).
- Undeclared parent groups work automatically, with generated help listing their descendants.
- A listing shows the opening paragraph of each command's `doc`, falling back to a generated
  summary when there is none.

```toml
[commands.devel]
doc = "Development workflows"

[commands.devel.review]
program = "review-tools/main::review"

[aliases]
dv = "devel"
rev = "devel review"
```

**Help and usage errors**

- `agm devel`, `agm devel --help`, and `agm help devel` show the group's guidance and a
  generated subcommand listing.
- Leaf commands generate usage and option help from their program signatures and reached module
  and function parameters, so authored help is optional.
- Missing program arguments, and values from the command line or the environment that do not
  parse, show that command's usage; a configured value that does not parse is a configuration
  error.

**Registering from source: `@command`**

A program may register its own command instead, via
[`@command`](../agl/reference/attributes.md#command) on the `program def`
([Programs and commands](../agl/reference/packages.md#programs-and-commands)). The following
replaces the `[commands.devel.review]` entry above; the manifest needs entries only for commands
no program claims. Declaring one path in both places is an error whenever the two name different
programs, as is two programs claiming the same path.

```agl
@command("devel review")
@doc("Review changes")
program def review(target: text) -> unit =
  print "reviewing %{target}"
```

### `[aliases]`

Each `[aliases]` key is an alternate command path naming a canonical command or group in this
package (see the example [above](#commands)):

- **Path.** The same restrictions as command paths apply.
- **Target.** A canonical command or group of this package, never another alias. It may be a
  command a program registers via `@command`.
- **No overwriting.** An alias cannot overwrite another command or alias.
- **Groups.** A group alias exposes all canonical descendants: the example supports both
  `agm dv review` and `agm rev`.
- **Elsewhere.** Aliases participate in activation conflicts, project pins, help, and completion
  like commands, and an alias path names config tables like a command path
  ([Command config tables](#command-config-tables)).

A program may declare command aliases as additional `@command` arguments instead. Command groups
are manifest-declared.

### `[config]`

```toml
[config]                          # root leaves: defaults for every program the package owns
trace = true
"std.http.http-timeout" = "30s"   # module or function parameter, bare or dotted spelling

[config.devel]                    # a registered command, group, or alias path: `devel`
timeout = "1h"

[config.devel.review]             # command `devel review`
agent = "claude/opus"
```

Package-author defaults for the programs the package owns.

**Tables**

- Root leaves apply to every program the package owns.
- Each nested table names one of the package's own registered command, group, or alias paths
  (`@command`-registered paths included).

**Leaves**

A leaf is one of:

- an engine setting;
- the bare or dotted spelling of a `@param` binding or `@param` function parameter
  (`"devel.review.refine.max-steps"`);
- the external name of a name-addressable signature argument of a program registered under that
  table's command (or one beneath it; at the root, any command's).

It must be reachable from the package's own import graph: a dependency or `std` module the
package never imports contributes no spelling.

A bare leaf names a `@param` binding or `@param` function parameter of the closure, or a
signature argument that shadows the engine setting's name (the parameter wins, as for flags);
the engine setting is then addressed as `"std.config.NAME"`.

**Validation**

`pkg check`/`create`/`install` reject:

- an unregistered nested table;
- an unknown leaf;
- an engine value that fails to decode;
- a word that is ambiguously both a registered subcommand and a setting spelling.

Validation checks spellings against the whole closure. A leaf in a command's own table that the
selected program does not consume (a parameter outside its import graph, or a bare name a
reserved flag shadows) is ignored with a run-time warning, like an unused config-file key.

**At run time**

- **When it applies.** Whenever the selected program is owned by the package, however it is run:
  as a registered command, an installed reference, or a file path.
- **Within the manifest.** The program's command table beats an inherited group table, which
  beats the root.
- **Against other sources.** The manifest ranks below config-file program, command, and group
  tables, `@inherit` and `@config`, and above `[exec]` and a parameter's declaration route (see
  the [precedence chain](../agl/reference/host-environment.md#precedence)). A program argument
  it sets is beaten by its CLI value, `@opt-env` and those tables.
- **Environment variables.** String values expand `$VAR` and `${VAR}` as in `config.toml`
  ([Environment variables](config.md#environment-variables)), from the environment of each run;
  a distribution keeps the references. Validation expands them from its own environment.
- **Own `Parse`.** A string for a parameter type with its own `Parse` instance is read by it,
  with the package root as its
  [config origin](../agl/reference/host-environment.md#a-types-own-parse).
- **Relative paths.** A relative path-valued setting, such as `trace-file` or a `path`
  parameter, expands a leading `~` and resolves against the package root, else the current
  working directory when that path does not exist there ([Reading
  paths](../agl/reference/types.md#reading-paths)).

## Registered commands

An active package's commands run as `agm COMMAND ...` (longest matching path wins), appear in
`agm help` and shell completion, and support `--help`. A command comes from the manifest's
[`[commands]`](#commands) table, a program's own `@command` attribute, or both merged.

### Host parameters

- **Signature parameters** project onto the command's CLI as for `agm exec`:
  positional-capable parameters fill trailing words in order, name-addressable ones take
  `--name VALUE` (`--name`/`--no-name` for `bool`). See
  [Program arguments](agl.md#program-arguments).
- **Module and function parameters.** Every `@param` binding and `@param` function parameter the
  selected program reaches is a host parameter too: its external name supplies a resolving bare
  flag and dotted qualified flags, including `--no-...` where its type permits. Help groups the
  visible ones by declaring module, and completion offers their resolving spellings. See
  [Host parameters](agl.md#host-parameters).
- **Reserved spellings.** A registered command reserves `--echo`/`--no-echo`,
  `--max-call-depth`, and `-h`/`--help`. Its parameters may reuse other spellings `agm exec`
  reserves, such as `--module-path` or `-p`, which `agm exec` still rejects.

### Run-time options

- `--echo`/`--no-echo` and `--max-call-depth` work as for [`agm exec`](agl.md#agm-exec),
  anywhere after the command path.
- The engine settings (`--strict-json`, `--agent`, `--timeout`, `--trace`, ...) are parameters
  of the command's surface like any other, so a same-named parameter shadows the bare flag and
  `--std.config.NAME` always addresses the setting.
- There is no `--warning` flag: warning levels come from the
  [`[warnings]`](config.md#warnings) config table only.
- Exit codes are [`agm exec`'s](agl.md#exit-codes); the command's `--help` does not list them.

### Command config tables

Omitted signature arguments and engine settings of a registered command come from config tables
on the *program route*. With the `devel`/`dv`/`rev` [example](#commands) above:

| Table | Addresses |
|---|---|
| `[review-tools.main.review]` | The program's qualified table, for `review-tools/main::review` |
| `[devel.review]`, `[dv.review]`, `[rev]` | A registered command or alias path, with dots between path words |
| `[devel]`, `[dv]` | An inherited group table: a proper prefix of a command path |

The program table and every command or alias table address the same program route (signature
arguments, engine settings, and resolving module and function parameters, bare or
dotted-qualified), even via `agm exec`. A group table supplies defaults to it.

**Combining tables**

- Different keys in these tables combine.
- Setting the same key through multiple spellings in one config layer is an ambiguity error. This
  includes the two program tables (qualified and command path), which name the same program
  regardless of how it runs.
- A later config layer overrides an earlier one, and CLI flags still take precedence.

**Group tables**

- A group table supplies defaults to every command beneath it: `[devel]` and, through the
  `dv = "devel"` alias, `[dv]` both feed `devel review`, however it is invoked.
- A command's exact table always wins over an inherited group table, regardless of which config
  layer set either one.
- Among group tables, a deeper one wins. A same-depth pair (an alias and its canonical, or two
  sibling group tables) setting one key in one config layer is an ambiguity error, just like two
  spellings of an exact table.
- A command's own table also feeds every registered command beneath it — `[devel.sub]` feeds
  `devel sub review` when `devel sub` is itself a command — and a key it sets is never reported
  as an unconsumed argument on that ancestor command, since the descendant command may be the
  one that consumes it.

**Diagnostics.** Unused-key diagnostics validate a registered command table against that
command's program route, not a declaration route with the same dotted path.

**Ranking.** How these routes rank against CLI, `@opt-env`, `@inherit`, `@config`, the owning
package's manifest [`[config]`](#config) and `[exec]` is given in
[Precedence](../agl/reference/host-environment.md#precedence); the routes are described in
[Configuration](agl.md#configuration).

### Conflicts and shadowing

- Two active packages of one store cannot own the same command path; install the later one with
  `--shadow` to make it the owner.
- Shadowing is recorded per store tree, so a rebuilt activation index preserves it.
- A package activated without `--shadow` cannot acquire a conflicting command later.
- Inside a project, [project-store](#project-store) commands rank above every global command
  with no `--shadow`.

### Editable packages

- **Live commands.** An editable package re-scans the module tree and re-reads the manifest on
  every dispatch, so command edits — including a program's `@command` — apply without
  reinstalling.
- **Best-effort scan.** A module that cannot be parsed, or a registration that conflicts with
  another in the same package, registers nothing and leaves the manifest's own commands
  standing, so a mid-edit module does not break the rest of the CLI. `check` reports those
  errors.
- **Conflicts still apply.** A command path that collides with another active package's is still
  a conflict, resolved as in [Conflicts and shadowing](#conflicts-and-shadowing).
- **Installed packages differ.** An installed store package or an archive instead carries one
  complete command table, merged at `install` or `create` time; nothing rescans it afterwards.

## Commands

### `agm pkg init`

```text
agm pkg init [--name NAME] [--version VERSION] [--dry-run] [DIR]
```

Creates `DIR` when missing and writes `package.toml` (with no dependencies) plus a starter
`src/main.agl`.

| Option | Meaning |
|---|---|
| `--name NAME` | Package name. Default: the directory name |
| `--version VERSION` | Initial version. Default: `0.1.0` |
| `--dry-run` | Report the files it would create |

- The name must be a valid, unreserved [package name](#layout).
- An existing `src/main.agl` is kept.
- A directory that already holds a manifest is refused.

### `agm pkg check`

```text
agm pkg check [DIR]
```

Validates and compiles a package without modifying anything. It reports the diagnostics
`install` does and, unlike `install` and `create`, also covers the test modules.

**What is validated.** `check` scans the module tree for `@command`-registered programs, merges
them with `[commands]`, then validates:

- the manifest and the `src/` module tree (`src/tests/` and `src/tests.agl` are errors);
- the test modules in `tests/`: their imports and literal `resource` targets, and that they
  register no `@command`;
- command program references;
- literal `resource` targets;
- import visibility;
- `@param` spellings: no two parameters a registered program reaches may share a fully
  qualified spelling;
- `@inherit` addresses (below);
- dependency satisfiability.

It then compiles every module, whether or not a program uses it: types, match exhaustiveness,
and every other static error `agm exec` would report before running. Python companions are not
imported. [Warnings](../agl/reference/warnings.md) are not reported and never fail the check,
whatever level `[warnings]` gives them.

**Dependencies.** The `std` floor is checked against the running AgM; other dependencies
resolve from the store, then a `path`; a `url` counts as satisfiable and is not fetched. The
package's own [`[test.dependencies]`](#test-dependencies) must be satisfiable too, but not
those of its dependencies.

**Python requirements.** Each `[python]` or `[test.python]` requirement AgM's interpreter
environment does not satisfy is reported with its status (as [`info`](#agm-pkg-info) shows it)
and fails the check; `check` never installs it — `sync` does, once the package is active (as an
editable one, for `[test.python]`).

**Tests.** A [`@test`](../agl/reference/attributes.md#test-and-cases) function belongs under
`tests/`; one in a module under `src/` is an error.

**`@inherit` addresses.** An [`@inherit`](../agl/reference/attributes.md#inherit) address must
start with a command or alias path that runs a program and that the package or a declared
dependency registers (a dependency's `@command` registrations count, whether it is installed,
editable, or a `path`). The rest must spell a name-addressable argument of that program, a
`@param` spelling of its module's import closure, or an engine setting name. Loose sources are
checked for address syntax only.

### `agm pkg create`

```text
agm pkg create [-o FILE] [--dry-run] [DIR]
```

Validates the package's *distribution*, then writes a deterministic archive and prints its path.

| Option | Meaning |
|---|---|
| `-o FILE`, `--output FILE` | Archive path. Default: `<name>-<version>.agmpkg` beside `DIR` |
| `--dry-run` | Validate and report the archive path without writing it |

- **Validation** is [`check`](#agm-pkg-check)'s without the test modules, run on the
  distribution after merging the module tree's `@command` registrations into the manifest. The
  archived manifest already carries that merged command table. `[python]` requirements are not
  checked, and test dependencies are not needed.
- **Exclusions.** The distribution excludes the top-level `tests/` directory, hidden paths, VCS
  and cache directories, `.agmpkg` files, and anything matched by `.gitignore` files; a
  resource excluded this way fails creation. The archived manifest has no `[test]` tables.
- **`path` dependencies.** The archived manifest drops `path` sources, so every path-only
  dependency needs a stored version or `url` first.

### `agm pkg install`

```text
agm pkg install [--project] [--editable] [--reinstall] [--shadow] [--dry-run] SRC
```

Installs the package directory or `.agmpkg` archive `SRC` into the store and activates it.

| Option | Meaning |
|---|---|
| `--project` | Use the current project's store, not the global one ([Project store](#project-store)); not for `std` |
| `--editable` | Activate the `SRC` directory in place instead of copying it, with its [test dependencies](#test-dependencies) |
| `--reinstall` | Replace the installation of the same name and version; not with `--editable` |
| `--shadow` | Replace conflicting registered commands instead of failing ([Conflicts and shadowing](#conflicts-and-shadowing)) |
| `--dry-run` | Validate and report; fetches nothing and prints the Python installer command instead of running it |

An install proceeds in this order:

1. **Resolve the dependency closure.** Dependencies resolve from the store first, then a
   declared `path` (installed alongside), then a `url` (fetched and hash-verified; never in
   `--dry-run`). With `--editable`, the closure includes the
   [`[test.dependencies]`](#test-dependencies) of `SRC` itself.
2. **Validate and compile**, as [`check`](#agm-pkg-check) does, but skipping the test modules. A
   package that does not compile is not installed. From a directory source it first merges the
   module tree's `@command` registrations into the manifest, so the stored package carries one
   complete command table.
3. **Store** the distribution in `<AgM-home>/packages/<name>/<version>/` (with `--project`, the
   [project store](#project-store)) with a SHA-256 `RECORD`. Versions are kept side by side, one
   per identity (build metadata included, as [above](#package)).
4. **Install Python requirements** (below).
5. **Activate.** Activation is published atomically only after the resulting selection
   validates; a failed install leaves nothing active.
6. **Prepare the registered commands** of all active packages: their compiled programs and help
   pages are cached, so that already their first use is fast. After a change to AgM, a package, or
   its dependencies, whatever is out of date is rebuilt on its next use.

**Same name and version.** If a package with the same name and version already exists with
different contents, install reports that identity and suggests `--reinstall`. That flag
completely replaces the immutable store tree, restoring the previous tree if activation fails.

**Missing store tree.** A selection whose store directory was deleted outside AgM is not
installed: installing that package (with or without `--reinstall`) re-creates the tree and selects
it again. Until then, every other operation that needs the selection (another install, `switch`,
`sync`, `list`, dispatch) fails and names both remedies: install it again or
[uninstall](#agm-pkg-uninstall) it.

**`--editable`** activates the source directory in place: no copy, no `RECORD`, edits visible
immediately, and its command table is re-derived from source on each dispatch. It is the
development install, so it also installs the [test dependencies](#test-dependencies).

**Python requirements.** Before activation is published, if AgM's interpreter environment does
not satisfy some requirement of a package in the new selection (or of another package a
[`sync`](#agm-pkg-sync) covers), the union of all their requirements is installed into it. A
package's requirements are its `[python]` ones, plus its `[test.python]` ones while it is
editable.

- The installer is `uv pip install --python <interpreter>` (`<interpreter> -m pip install` when
  `uv` is not on `PATH`).
- It resolves the requirements jointly: already satisfied distributions are left alone, and
  conflicting requirements across packages fail the install rather than downgrading one.
- An installer failure or interruption fails the install and leaves the store as it was.
- `--dry-run` prints the installer command instead of running it.
- A `--project` install rebuilds the project's [Python overlay](#python-overlay) instead.

### `agm pkg switch`

```text
agm pkg switch [--project] [--dry-run] NAME@VERSION
```

Selects an exact stored version as active (in the project store with `--project`), and prepares the
registered commands as [`install`](#agm-pkg-install) does.

| Option | Meaning |
|---|---|
| `--project` | Use the current project's store, not the global one; this rebuilds its [Python overlay](#python-overlay), rerunning the installer |
| `--dry-run` | Validate and report without changing the selection |

- Other stored versions stay installed.
- Activation validates package dependencies and registered commands.
- Python requirements are handled as by [`install`](#agm-pkg-install).

### `agm pkg uninstall`

```text
agm pkg uninstall [--project] [--dry-run] NAME[@VERSION]
```

Removes the active package `NAME`, or the exact stored version `NAME@VERSION`.

| Option | Meaning |
|---|---|
| `--project` | Use the current project's store, not the global one; this rebuilds its [Python overlay](#python-overlay), rerunning the installer |
| `--dry-run` | Validate and report the removals without performing them |

- **Steps.** `uninstall` reads the `RECORD`, validates the selection without that package,
  deactivates, and removes the recorded files (plus cache and VCS residue).
- **Unrecorded files.** A package whose store directory holds files that are not part of it is an
  error naming them; the package stays installed. Such files left by an interrupted uninstall are
  moved to a `.kept-…` directory beside the package's versions, with a warning naming it.
- **Editable packages** are only deactivated.
- **Missing store tree.** A selection whose store directory is already gone is only deactivated,
  with a warning naming the directory; exit status 0. A present tree whose `RECORD` is missing
  or malformed is an error.
- **Commands.** Command ownership displaced by the removed package is restored.
- **`NAME@VERSION`** removes that exact stored version; when another version is active,
  activation stays unchanged. A matching active editable package is deactivated.
- **Python distributions.** A global uninstall never removes Python distributions; a `--project`
  one rebuilds the [overlay](#python-overlay) without them.
- **`std`** cannot be uninstalled ([The `std` package](#the-std-package)).

### `agm pkg list`

```text
agm pkg list
```

Shows every stored version as `active` or `installed`, and every active editable package as
`editable`, one `NAME VERSION STATUS` line each.

- **Active** means the store selection a run uses (development checkouts aside): the indexes
  with [`[packages]` pins](#version-pins) applied. A pin to a version that is not installed is
  an error, as at run time.
- **Inside a project** both stores are listed, global first, each line ending in `global` or
  `project`.
- **Shadowed.** An index selection that the effective selection replaces (by a pin, or by the
  other store's selection) stays listed as `active` or `editable` and is marked `(shadowed)`.

### `agm pkg info`

```text
agm pkg info NAME
```

Shows an active package's:

- metadata;
- command aliases, and command registrations with their prose;
- direct dependencies: whether each is active, unsatisfied, or missing, including the inferred
  `std` upper bound;
- `[python]` requirements, as `requires python package SPEC: STATUS`. The status is taken in
  AgM's interpreter environment (a project package's overlay first) and is one of
  `installed VERSION`, `installed VERSION (unsatisfied)`, `missing`, `stale overlay`, or
  `not applicable` (its marker does not hold);
- for an editable package, [test dependencies](#test-dependencies) and test Python
  requirements, reported the same way in `test dependencies:` and `test python requirements:`
  sections. An installed package has none.

It looks the package up in the same effective selection as [`list`](#agm-pkg-list) (indexes,
then pins; inside a project the project's over the global one) and resolves dependency status
against it. A `store: global|project` line names the index selections the package shadows; it is
printed always inside a project, else only when the package shadows one.

### `agm pkg sync`

```text
agm pkg sync [--project] [--dry-run]
```

Restores Python requirements in AgM's interpreter environment.

| Option | Meaning |
|---|---|
| `--project` | Instead rebuild the current project's [Python overlay](#python-overlay) and list every requirement installed into it |
| `--dry-run` | Print the installer command instead of running it |

- **Coverage.** A global sync covers the global index's selection (store or editable packages)
  and the global-store packages that `[packages]` pins from the install-prefix and AgM home
  config layers select ([Version pins](#version-pins)).
- **When something is unsatisfied.** When some requirement (`[python]`, or an editable package's
  `[test.python]`) of a covered package is unsatisfied, the union of every covered package's
  requirements is installed exactly as [`install`](#agm-pkg-install) does, and each requirement
  needing installation is listed.
- **Otherwise** it reports that all are satisfied and runs no installer.
- **Nothing is uninstalled.**
- **Failure.** An installer failure exits non-zero.

## Project store

Inside an AgM project, `--project` makes `install`, `uninstall`, `switch`, and `sync` act on the
project's own store, `<project>/packages` (`$PROJ_DIR/packages` for a split project,
`<repo>/.agm/packages` for an embedded one).

- **Creation.** The first `--project` install creates the directory; `agm init` does not. Until
  then, `uninstall --project` and `switch --project` report the package as not installed,
  `sync --project` finds nothing to install, and none of them creates the store.
- **Where `--project` is an error.** Outside a project, and in a project whose store is the
  global store (the AgM home is the project).
- **Self-contained.** The store has its own activation index, lock, provenance, and `RECORD`s,
  and the same directory, archive, `--editable`, and `--reinstall` installs. Its trees are
  installed packages (their warnings are capped like the global store's) unless editable.
- **`std`** is global-only: `install --project` of it is rejected.

### Selection

- **Inside the project,** package selection layers the stores: the global index, then the
  project index replacing same-named entries, then [`[packages]` pins](#version-pins). A pin
  resolves in the project store first, then the global one.
- **Outside the project,** project packages are not selected at all.
- **Development checkouts** still take precedence over every store.
- **`list` and `info`** show both stores with a store label and mark shadowed selections (see
  [`list`](#agm-pkg-list) and [`info`](#agm-pkg-info)).

### Dependency resolution

- A project install resolves dependencies from the project store, then the global store's active
  selection; a path or URL dependency neither has is installed into the project store.
- A global install never sees project stores.
- A project package selected over a global one of the same name replaces it for every dependency
  check.
- `uninstall`, `switch`, and the install itself validate the resulting effective selection, so a
  project operation cannot leave a package without its dependency.
- Inside a project, `check` and `create` resolve dependencies the same way.
- A global `install`, `uninstall`, or `switch` run inside a project succeeds on its own terms,
  but warns when the project's effective selection no longer validates (for example, a project
  package depending on the global package just removed).

### Project commands and config

- Project packages register commands like global ones, visible only inside the project:
  `agm COMMAND`, help, and completion include them.
- A project command shadows a same-path global command without `--shadow`, and
  `install --project` reports the commands it shadows like `--shadow` does. Conflicts between
  two project packages still need `--shadow`.
- A project package replacing a global one of the same name replaces its commands too.
- A project package's manifest [`[config]`](#config) applies only inside the project, since the
  package is selected only there.

### Python overlay

The `[python]` requirements of project packages are installed into `<project store>/.python`,
never into AgM's own environment.

- **Contents.** The requirements of the project index's active packages (editable ones
  included), plus those of the project-store packages that `[packages]` pins select, are
  installed jointly. `.python` is a link to a generation directory beside it. An empty union
  removes the overlay.
- **Pins.** Pins come from the install-prefix, home, and project config layers only (not from
  a workspace's config or an invocation directory's `.agm/config.toml`), and add to the index's requirements rather than
  replace them. A project package selected only by another layer's pin is outside the overlay:
  a run reports its requirements as missing, and the repair hint says to pin it in the project
  config then run `sync --project`, or select it with `switch --project`.
- **Rebuilds.** Every `--project` `install`, `uninstall`, and `switch` that changes the
  selection rebuilds the overlay from scratch, unless the requirements and the interpreter's
  pins are as the current overlay was built under. `sync --project` always rebuilds and lists
  every requirement installed (pins edited since are picked up then).
- **Atomicity.** The installer (`uv pip install --target`, else `python -m pip install
  --target`) runs first, so a failure or interruption leaves the previous overlay and the
  activation untouched; once the activation is published, one atomic rename switches the
  overlay. Since `uninstall` and `switch` can rerun the installer, they can fail offline.
- **Constraints.** The installer runs under constraints pinning every distribution installed in
  AgM's interpreter, so the overlay never holds another version of anything AgM has; a
  requirement conflicting with one fails the operation.
- **Stale overlay.** If AgM's interpreter changes afterwards so that the overlay holds another
  version of a distribution it has, the overlay is stale: it is not used, every requirement it
  serves reports `stale overlay`, and `sync --project` rebuilds it.
- **At run time.** A run wires the companions of a package that uses the overlay (a project
  package, including a checkout of an active editable one) with the overlay ahead of AgM's
  libraries on `sys.path`. Requirement checks (a run's, `check`'s, and `info`'s) consult it
  before the interpreter. The requirement checks of global and `std` packages never consult it
  directly, but once on `sys.path` it is process-wide; it holds only versions pinned to what
  AgM's interpreter has.
- **Concurrent processes.** A process keeps the generation it first used, protected by a lock: a
  rebuild by another process leaves such a generation in place until a later rebuild, and a
  running process sees a rebuild only on its next start.
- **`--dry-run`** prints the installer command and changes nothing.

## Version pins

Select a stored version per project instead of the globally active one:

```toml
[packages]
review-tools = "1.2.3"
platform-tools = "1.0.0+linux"
```

- **Where.** Pins live in any layered `config.toml` (install prefix, AgM home, project
  `config/config.toml`, the current branch workspace's `config/worktrees/<branch>/config.toml`, then
  `.agm/config.toml`) and merge by name with later layers winning.
- **What.** A pin selects an exact identity that must already be a valid stored version of the
  project store or, failing that, the global one. It never installs or fetches.
- **Effect.** A pin affects module roots, command dispatch, help, and completion for the
  invocation only. The `list` and `info` commands report the effective set, pins included.
- **Development checkouts.** A development checkout of the same name discovered from the
  execution root still takes precedence.
- **`std`** cannot be pinned, and a pin of it is an error.
- **Sync layers.** Global `sync` reads the install-prefix and home layers, and `--project` also
  the project layer; workspace config and the invocation directory are never read.

## The `std` package

The standard library is a managed package at the running AgM's version. Installation accepts
only the shipped source at that version, and the package cannot be uninstalled.

## Limits

- Archives: 10,000 entries, 16 MiB ZIP metadata, 256 path components, 64 MiB per entry, 512 MiB
  total; no ZIP64.
- Downloads: 128 MiB, 30-second inactivity timeout, partial files removed on failure.
