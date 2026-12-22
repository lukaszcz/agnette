# Packages

A package is a portable, versioned AgL module collection: a `package.toml` manifest plus a module tree in `src/`, mounted under the package name, and optionally test modules in `tests/`, mounted under `<name>/tests`. A manifest may declare version-floor dependencies (with `[test]` counterparts seen by test modules only), PEP 508 requirements for its Python companions, CLI commands backed by `program def` entries, and default config. `agm pkg init` scaffolds a development package. The store, installation, and the managed `std` package are covered in [package-store.md](package-store.md).

## Package Model

- **Identity** is the package name plus its complete canonical version; semantic precedence governs minimums and highest-version selection.
- **Dependencies** are floors: installation picks the highest installed version meeting each floor (else installs its path or URL source), and activation keeps one version per name. A `std` floor must fall within the running AgM release line.
- **Origin.** A package is *installed* (an immutable store tree) or *local* (a development checkout or editable selection); this decides whether its warnings are reported ([agl/hosting.md](agl/hosting.md)).
- **Development packages** are live checkouts found as the nearest ancestor `package.toml` of the entry file (or working directory); discovery mounts the checkout and its path dependencies, and the rest come from the active selection.
- **Import visibility** is enforced by the AgL module loader ([agl/modules.md](agl/modules.md)): a package module may import only its own package, its declared dependencies, and the standard library.
- **Test modules** are the files of the test tree (`PackageInfo.is_test_module`, whatever their id). Only they see `[test.dependencies]`, and among package modules only their own package's test modules may import them.
- **Manifest `[config]`** holds package-author defaults for programs the package owns, keyed by root and by registered command paths ([config.md](config.md)).
- **Python requirements** are checked against, and installed into, AgM's own interpreter — for project-store packages, a per-project overlay instead ([package-store.md](package-store.md)); an unsatisfied one fails a run before its companions import (`[test.python]`: the companions of test modules). `agm test` additionally checks a tested package's dependencies and Python requirements before compiling its files.

## Discipline Validation

`agm pkg check` validates a development package without modifying it; `pkg create` and `pkg install` run the same validation (`discipline.py`). Source-free manifest and tree checks come first; the module graph is then loaded and name-resolved under runtime visibility to check imports, command programs, resources, parameter spellings, `[config]` keys, and `@inherit` addresses. Unknown manifest keys are rejected when validating but tolerated when loading, so stored packages stay manageable. A distribution is validated against the source tree it ships from. Only `pkg check` includes the test modules, in the same graph, and type-checks a package that has them; commands, `[config]`, and `@inherit` see `src/` only.

## Registered Commands

Commands come from two equivalent sources:

- The manifest `[commands]` hierarchy maps nested tables to CLI path words, naming a program or describing a group; `[aliases]` maps alternate paths.
- `@command` on a `program def` ([agl/frontend/scope.md](agl/frontend/scope.md)). A parse-only scan (`source_commands.py`) merges these registrations into the manifest wherever a command table is needed; it needs no module graph.

Each invocation derives its command registry from the selected manifests, so project pins and the project store affect dispatch, help, and completion. The registry is layered: project-store registrations shadow same-path global ones, inside the project only. `exec` builds its own registry (for `@inherit`) by the same priorities, so it cannot disagree with dispatch. A command path may not start with a reserved AgM name (`command_catalog.py`), and activation rejects path conflicts between packages of one store unless installed with `--shadow`. Dispatch runs the program through the same host as `agm exec` ([cli.md](cli.md)).

## Code Entry Points

- `src/agnette/packages/manifest.py` — manifest schema, alias expansion, distribution-manifest view.
- `src/agnette/packages/model.py`, `development.py`, `dependencies.py` — identity and version selection, development-package discovery, dependency closure.
- `src/agnette/packages/discipline.py` — package validation; `source_commands.py` — `@command` scan and merge; `command_registry.py` — command and alias paths to their registering package.
- `src/agnette/packages/layout.py` — pure layout constants; `walk.py` — test-tree enumeration, skipping nested packages.
- `src/agnette/agl/modules/roots.py`, `loader.py` — package-root mounting and import visibility.
- `src/agnette/agm/commands/pkg/` — the package CLI; `src/agnette/agm/cli_dispatch.py`, `commands/exec_program.py` — registered-command dispatch and execution.
- `packages/` — the bundled packages: `stdlib/`, `devel/` (development workflows), and `sysone/` (the `sysone/jev` package, outside the coverage gates).
