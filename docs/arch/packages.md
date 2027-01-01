# Packages

A package is a portable, versioned AgL module collection: a `package.toml` manifest plus a module tree in `src/`, mounted under the package name, and optionally test modules in `tests/`. A manifest may declare dependencies, Python requirements for its companions, CLI commands backed by `program def` entries, and default config; its format is in [the command reference](../commands/pkg.md). The store, installation, and the managed `std` package are covered in [package-store.md](package-store.md).

## Package Model

- **Dependencies** are version floors. Installation picks the highest installed version meeting each floor, and activation keeps one version per name.
- **Origin.** A package is *installed* (an immutable store tree or the shipped `std`) or *local* (live source). This decides whether its warnings are reported ([agl/hosting.md](agl/hosting.md)).
- **Development packages** are live checkouts found from the entry file or working directory; they take precedence over installed packages of the same name.
- **Import visibility** is enforced by the AgL module loader ([agl/modules.md](agl/modules.md)): a package module may import only its own package, its declared dependencies, and the standard library.
- **Test modules** are the only modules that see the manifest's `[test]` dependencies. No other package module may import them, and a distribution leaves them out.
- **Python requirements** are checked before the companions that need them are imported.

## Discipline Validation

`agm pkg check`, `pkg create`, and `pkg install` share one validation: manifest and tree checks first, then the package's module graph is loaded and name-resolved once, under the visibility rules that apply at run time. Commands, resources, config keys, and imports are all checked against that resolution, which is then compiled up to the linked program, so an installed package has no static errors. Warnings never fail validation. Only `pkg check` includes test modules.

Unknown manifest keys are rejected when validating but tolerated when loading, so stored packages stay manageable across AgM versions.

## Registered Commands

A command comes from the manifest's `[commands]` table or from `@command` on a `program def`. A parse-only scan, kept until a module file changes, merges the latter into the manifest, so every consumer reads one complete command table.

Each invocation derives its command registry from the packages selected for it, so dispatch, help, and completion follow the current project. Project-store registrations shadow global ones; within one store, conflicting paths are rejected unless installed with `--shadow`. A command path may not start with a name AgM reserves. Dispatch runs the program through the same host as `agm exec` ([cli.md](cli.md)).

## Code Entry Points

- `src/agnette/packages/manifest.py` — manifest schema, aliases, the distribution manifest.
- `src/agnette/packages/model.py`, `development.py`, `dependencies.py` — identity, development-package discovery, dependency closure.
- `src/agnette/packages/discipline.py` — package validation; `source_commands.py`, `source_scan.py` — `@command` merge and scan; `command_registry.py` — command and alias paths to their registering package.
- `src/agnette/packages/layout.py` — store layout constants; `walk.py` — test-tree enumeration.
- `src/agnette/agl/modules/roots.py`, `loader.py` — package mounting and import visibility.
- `src/agnette/agm/commands/pkg/` — the package CLI; `src/agnette/agm/registered_commands.py`, `commands/exec_program.py` — registered-command dispatch and execution.
- `packages/` — the bundled packages: `stdlib/`, `devel/` (development workflows), and `sysone/` (the `sysone/jev` package).
