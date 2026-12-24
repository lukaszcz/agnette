# Package Store and Installation

Installed packages live in a store under the AgM home ([config.md](config.md)), and inside a project optionally in a second, project-local store. An *immutable* installation is a content-hashed tree copied into the store; an *editable* installation mounts a live source tree. Each store's activation index selects one version of each package; project `[packages]` pins override the selection per invocation. Dependency installation and validation share the same selection rule.

## The Store Handle

`PackageStore(root, scope)` is the handle every store, activation, and install API takes; it owns every path beneath its root (activation index, operation lock, package trees, provenance, per-tree `RECORD`s), so each store is self-contained. `context_layers` is the single resolver of a context's `StoreLayers`: the project store over the global one, or the global one alone outside a project.

## Distribution

A source directory ships as its *distribution*: the normalized manifest, without `[test]`, plus the files surviving gitignore and standard exclusions, `tests/` among the latter. One module (`distribution.py`) owns that selection, so archives, store staging, and the content hash agree, and a directory and its archive install identically. The normalized manifest includes `@command` registrations ([packages.md](packages.md)), so an immutable installation carries a complete command table; an editable one re-derives its commands from live source.

## Install and Uninstall

- **Development install.** An editable install also resolves the installed directory's own `[test.dependencies]` (a requirement on it reached through them is met by itself); activation and runs never check them. `[test.python]` is among the requirements of every package that is not a store tree, in every sync; a run needs them only for test modules' companions.
- **Transaction.** Installation resolves the dependency closure, stages the distribution beside its final path, verifies it, and publishes by atomic rename. A store lock serializes store and index changes; a failure before activation rolls back; dry runs validate without persisting.
- **Activation gates.** Before activation is published, command shadowing is checked and the Python requirements of the store's selection are synced as one union (`python_deps.py`): a global store syncs into AgM's interpreter, a project store rebuilds its overlay.
- **One target store.** Every operation targets one store (`--project` selects the project store). A project operation sees the global selection beneath it for dependency satisfaction; a global operation never sees project stores. `std` is global-only.
- **Integrity.** Each installed tree carries a SHA-256 `RECORD` of the files the install created; uninstall removes those and nothing a user added. Reading or running a package never re-hashes it, `std` selection excepted.
- **Sources.** Archives (`.agmpkg`) are deterministic ZIPs read with bounded metadata, sizes, and depth. URL dependencies download through the shared HTTP seam ([core.md](core.md)) with digest check and size cap.
- **Switching.** `pkg switch NAME@VERSION` activates an existing tree without copying.

## The Managed `std` Package

The standard library ships as a managed store package whose version must exactly match the running AgM; only the shipped source can be installed, and it cannot be uninstalled. Selection order: the `AGM_STDLIB` override, a development `std` checkout containing the anchored path, the store copy, then the shipped tree (`agnette.stdlib_locator`). The store copy is served only while it verifiably matches the shipped distribution (a signature sidecar skips re-hashing unchanged trees); a missing or mismatching same-version copy falls back to the shipped tree, while an invalid activation, a broken installed tree or manifest, or a version mismatch is a resolution error. `just install` refreshes the store copy. The selection carries its origin: store and shipped trees are installed; a development checkout and `AGM_STDLIB` are local.

## Effective Selection

Inside a project the selection layers the stores: global index entries, then project index entries replacing same-named ones, then `[packages]` pins, each resolved in the project store first; development packages precede all. Every store-selected `PackageInfo` carries the store that selected it. Command registrations layer the same way ([packages.md](packages.md)), and `pkg list` and `pkg info` show this same effective selection.

## The Project Python Overlay

A project store's requirements never touch AgM's interpreter. `<project store>/.python` links to a generation directory holding the joint install of the project store's selection, rebuilt on project activation changes and by `pkg sync --project`. A new generation is built first and switched in by one atomic rename after activation is published; a running process keeps the generation it started with. Constraints pin every distribution of AgM's interpreter, so the overlay cannot shadow anything AgM has; an overlay that no longer matches the interpreter is *stale* and unused until re-synced. At run time only the companions of project-store packages put the overlay on `sys.path`.

## Code Entry Points

- `src/agnette/packages/store.py`, `errors.py` — `PackageStore`, enumeration, lifecycle errors (no installation or compiler imports).
- `src/agnette/packages/distribution.py`, `record.py`, `archive.py` — distribution view, integrity records, archives.
- `src/agnette/packages/activation.py`, `install.py`, `fetch.py` — activation and effective selection, lifecycle operations, downloads.
- `src/agnette/packages/python_deps.py` — Python-requirement union, sync, and the project overlay.
- `src/agnette/packages/stdlib.py` — anchor-aware `std` selection; `src/agnette/stdlib_locator.py` — shipped fallback.
- `src/agnette/agm/commands/pkg/` — the package CLI; `src/agnette/agm/cli_support/pkg_store.py` — its store selection.
