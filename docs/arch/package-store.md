# Package Store and Installation

Installed packages live in a global store under the AgM home ([config.md](config.md)) and, inside a project, optionally in a second, project-local store. An *immutable* installation is a content-hashed copy in the store; an *editable* one mounts a live source tree. Each store selects one version of each package through its activation index.

## The Store Handle

`PackageStore` is the handle every store, activation, and install API takes. It owns every path beneath its root, so each store is self-contained. `context_layers` is the single resolver of which stores apply in a context.

## Distribution

A source directory ships as its *distribution*: a normalized manifest plus the files that belong in a package, without its tests. One module owns that selection, so a directory and its archive install identically and have the same content hash. The normalized manifest includes the commands the package's source registers ([packages.md](packages.md)), so an installed tree is never rescanned; an editable one derives them from live source.

## Installation

- **Transactional.** Installation resolves the dependency closure, stages and verifies the tree, and publishes it by atomic rename under a store lock. A failure before activation rolls back.
- **One target store.** Every operation changes one store. A project operation sees the global selection beneath it; a global operation never sees project stores.
- **Checked before activation.** The package must compile, and command conflicts and Python requirements are settled before a selection is published.
- **Verified at installation.** Each tree carries hashes of its files. Reading or running a package does not verify them again, except for `std`.
- **Prepared commands.** After activation, the `pkg` commands fill the caches that make a command's first use fast ([cli.md](cli.md)); these are disposable and no part of the installation.
- **Development installs.** An editable installation also resolves the package's own test dependencies.

## The Managed `std` Package

The standard library is a managed package of the global store. Only the source shipped with AgM can be installed, and its version must match the running AgM exactly. The store copy is used only while it matches the shipped files; otherwise the shipped tree is used, so an outdated copy never runs. A version mismatch or a broken installation is an error.

## Effective Selection

Inside a project, project-store selections replace same-named global ones, and `[packages]` pins override both. Development packages precede every store. Command registrations layer the same way ([packages.md](packages.md)).

## The Project Python Overlay

A project store's Python requirements never touch AgM's interpreter. They are installed into a per-project overlay directory, constrained so that it cannot shadow anything AgM uses, and only that store's companions see it. Each rebuild creates a new overlay and switches to it atomically, so running processes keep the one they started with.

## Code Entry Points

- `src/agnette/packages/store.py`, `errors.py` — `PackageStore`, enumeration, lifecycle errors (no installation or compiler imports).
- `src/agnette/packages/distribution.py`, `record.py`, `archive.py` — distribution view, integrity records, archives.
- `src/agnette/packages/activation.py`, `install.py`, `fetch.py` — activation and effective selection, lifecycle operations, downloads.
- `src/agnette/packages/python_deps.py` — Python requirements and the project overlay.
- `src/agnette/packages/stdlib.py` — `std` selection; `src/agnette/stdlib_locator.py` — the shipped tree.
- `src/agnette/agm/commands/pkg/` — the package CLI; `src/agnette/agm/cli_support/pkg_store.py` — its store selection.
