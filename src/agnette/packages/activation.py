"""Installed-package activation, project pins, and package-root selection."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import semver

from agnette.command_catalog import (
    LEGACY_RESERVED_COMMAND_NAMES,
    has_subcommands,
    invalid_command_path,
)
from agnette.config.claims import config_key_error_message
from agnette.config.context import content_stamp, context_cached, invalidate_context_cache
from agnette.config.general import (
    ConfigKeyError,
    config_file_candidates,
    invalid_config_value,
    load_general_config,
)
from agnette.core.env import resolve_env
from agnette.core.fs import mkdir, write_text_atomic
from agnette.core.path import display_path
from agnette.core.toml import (
    TomlDict,
    TomlError,
    dumps_toml,
    empty_toml_doc,
    load_toml_file,
    new_toml_table,
    toml_dict,
    toml_value_text,
)
from agnette.packages.errors import error_detail
from agnette.packages.layout import MODULE_TREE_DIRNAME, StoreScope
from agnette.packages.manifest import (
    DependencySpec,
    ManifestError,
    PackageManifest,
    expanded_commands,
    load_installed_manifest,
    validate_package_name,
)
from agnette.packages.model import (
    STD_PACKAGE_NAME,
    PackageInfo,
    canonical_package_identity,
    is_std_package_name,
    unmet_std_requirement,
)
from agnette.packages.store import (
    PackageStore,
    StoreLayers,
    context_layers,
    describe_store,
    project_flag,
    stored_versions,
)


class PackageActivationError(ValueError):
    """Raised when activation state, pins, or their requirements are invalid."""


@dataclass(frozen=True, slots=True)
class ActivePackage:
    """One package selection of a store's activation index.

    ``editable`` names a live package root. Otherwise ``version`` identifies
    an immutable tree in the versioned package store. ``registration_order``
    records when this package last claimed its manifest commands.
    """

    version: semver.Version
    editable: Path | None = None
    shadow: bool = False
    registration_order: int = 0

    def __post_init__(self) -> None:
        if self.editable is not None:
            object.__setattr__(self, "editable", self.editable.resolve())


def active_package_version(active: ActivePackage) -> semver.Version:
    """Return an active package's current version from its immutable or editable source."""

    if active.editable is None:
        return active.version
    # Live source: only the version is read, so its command table may still
    # be waiting on the commands its own programs register.
    return load_installed_manifest(
        active.editable / "package.toml",
        commands_complete=False,
    ).version


@dataclass(frozen=True, slots=True)
class CommandRegistration:
    """One installed package command recorded in the activation index.

    ``doc`` is the registered program's own ``@doc``, cached here so a host
    lists the command — in the ``agm`` overview, in its group's help — without
    reading or compiling the program behind it.
    """

    package: str
    program: str | None
    doc: str | None = None


@dataclass(frozen=True, slots=True)
class PackageProvenance:
    """Durable command-priority metadata stored beside an immutable package tree."""

    registration_order: int
    shadow: bool


@dataclass(frozen=True, slots=True)
class CommandShadow:
    """A winning package command and the active package owners it displaces."""

    path_name: str
    displaced_packages: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ActivationIndex:
    """One store's package selection and cached command registry."""

    packages: dict[str, ActivePackage] = field(default_factory=dict)
    commands: dict[str, CommandRegistration] = field(default_factory=dict)


def load_activation_index(store: PackageStore) -> ActivationIndex:
    """Load the activation index, treating an absent index as no selections.

    Several independent entry points read the index within one invocation, so
    the parse is memoized on the file's content.
    """

    path = store.index_path
    return context_cached(
        ("activation-index", path),
        content_stamp((path,)),
        lambda: _read_activation_index(path),
    )


def _read_activation_index(path: Path) -> ActivationIndex:
    if not path.exists():
        return ActivationIndex()
    try:
        raw = load_toml_file(path)
    except (OSError, TomlError) as exc:
        raise PackageActivationError(
            f"cannot load package activation index {display_path(path)}: "
            f"{error_detail(exc, at=path)}"
        ) from exc
    try:
        return _parse_activation_index(raw)
    except PackageActivationError as exc:
        raise PackageActivationError(
            f"invalid package activation index {display_path(path)}: {exc}"
        ) from exc


def activating_store(layers: StoreLayers, package: PackageInfo) -> PackageStore | None:
    """The store whose activation index selects *package*: its name, at its root.

    The layered selection decides (a project entry replaces a global one), so
    a development checkout of an active editable package is found too.
    """

    selection = indexed_selections(layers).get(package.manifest.name)
    if selection is None:
        return None
    store, active = selection
    root = active.editable or store.package_path(package.manifest.name, active.version)
    return store if is_package_tree(package, root) else None


def is_package_tree(package: PackageInfo, root: Path) -> bool:
    """Whether *package* is the tree at *root*, links resolved."""

    return package.root == root.resolve()


def write_activation_index(store: PackageStore, index: ActivationIndex) -> Path:
    """Atomically write a canonical activation index to *store* and return its path."""

    path = store.index_path
    doc = empty_toml_doc()

    packages_table = new_toml_table()
    for name, active in sorted(index.packages.items()):
        _validate_active_package(name, active)
        package_table = new_toml_table()
        package_table["version"] = str(active.version)
        if active.editable is not None:
            package_table["editable"] = str(active.editable)
        if active.shadow:
            package_table["shadow"] = True
        package_table["registration-order"] = active.registration_order
        packages_table[name] = package_table
    doc["packages"] = packages_table

    commands_table = new_toml_table()
    for path_name, command in sorted(index.commands.items()):
        _validate_command_registration(path_name, command, index.packages)
        command_table = new_toml_table()
        command_table["package"] = command.package
        if command.program is not None:
            command_table["program"] = command.program
        if command.doc is not None:
            command_table["doc"] = command.doc
        commands_table[path_name] = command_table
    doc["commands"] = commands_table

    try:
        mkdir(path.parent)
        write_text_atomic(path, dumps_toml(doc))
    except OSError as exc:
        raise PackageActivationError(
            f"cannot write package activation index {display_path(path)}: "
            f"{error_detail(exc, at=path)}"
        ) from exc
    invalidate_context_cache()
    return path


def checked_provenance_path(store: PackageStore, name: str, version: semver.Version) -> Path:
    """Return the canonical, link-checked sidecar path for one immutable package version.

    Unlike :meth:`PackageStore.provenance_path`, this rejects a path that
    resolves outside the store.
    """

    try:
        return store.canonical_provenance_path(name, version)
    except ValueError as exc:
        raise PackageActivationError(
            f"cannot use the provenance of package {name!r}: {exc}"
        ) from exc


#: What to do about an unreadable provenance sidecar; without one, the package's index entry counts.
_RECORD_REPAIR = "delete the file, which only ranks the package's commands"


def load_package_provenance(
    store: PackageStore, name: str, version: semver.Version
) -> PackageProvenance | None:
    """Load one immutable package's optional command-priority sidecar."""

    path = checked_provenance_path(store, name, version)
    if not path.exists():
        return None
    try:
        raw = load_toml_file(path)
    except (OSError, TomlError) as exc:
        raise PackageActivationError(
            f"cannot load package provenance {display_path(path)}: "
            f"{error_detail(exc, at=path)}; {_RECORD_REPAIR}"
        ) from exc
    return _parse_package_provenance(raw, path)


def write_package_provenance(store: PackageStore, name: str, active: ActivePackage) -> Path:
    """Atomically persist activation priority outside the immutable package payload."""

    _validate_active_package(name, active)
    if active.editable is not None:
        raise PackageActivationError(f"editable package {name!r} has no store provenance")
    path = checked_provenance_path(store, name, active.version)
    doc = empty_toml_doc()
    activation_table = new_toml_table()
    activation_table["registration-order"] = active.registration_order
    activation_table["shadow"] = active.shadow
    doc["activation"] = activation_table
    try:
        mkdir(path.parent)
        write_text_atomic(path, dumps_toml(doc))
    except OSError as exc:
        raise PackageActivationError(
            f"cannot write package provenance {display_path(path)}: {error_detail(exc, at=path)}"
        ) from exc
    invalidate_context_cache()
    return path


def validate_activation_index(
    index: ActivationIndex,
    *,
    packages: tuple[PackageInfo, ...],
    inherited: tuple[PackageInfo, ...] = (),
) -> None:
    """Ensure the commands are consistent and the requirements of the effective selection hold.

    The effective selection is the resolved *packages* of *index* over the
    *inherited* selection of the layer beneath it (a project store's global
    one), so a package replacing an inherited one is checked against that
    layer's other packages too.
    """

    _validate_commands(index)
    _validate_requirements(layered_packages(inherited, packages))


def layered_packages(
    lower: tuple[PackageInfo, ...], upper: tuple[PackageInfo, ...]
) -> tuple[PackageInfo, ...]:
    """Return *lower*'s packages with those of *upper* replacing same-named ones."""

    merged = {package.manifest.name: package for package in lower}
    merged.update((package.manifest.name, package) for package in upper)
    return tuple(merged.values())


def store_selection(store: PackageStore) -> tuple[PackageInfo, ...]:
    """Resolve *store*'s activation index into its selected packages (a read, so tolerant)."""

    return resolve_indexed_packages(
        store, load_activation_index(store), fallback_to_manifest_commands=True
    )


def inherited_selection(layers: StoreLayers) -> tuple[PackageInfo, ...]:
    """Resolve the selection *layers* inherit: ``layers.stores[1:]`` layered, nearest on top."""

    selection: tuple[PackageInfo, ...] = ()
    for store in reversed(layers.stores[1:]):
        selection = layered_packages(selection, store_selection(store))
    return selection


def load_package_pins(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path | None,
    env: Mapping[str, str] | None = None,
) -> dict[str, semver.Version]:
    """Read exact project package-version pins from the merged config layers.

    The layers are those of :func:`~agnette.config.general.config_file_candidates`:
    no *proj_dir* omits the project and workspace layers, no *cwd* the workspace and
    invocation-directory ones.

    Only the ``[packages]`` section is interpreted here.  Other sections stay
    deliberately lenient during general configuration loading.

    The config layers are parsed once per invocation and memoized on their
    content and the environment their strings expand from; the pins themselves
    are returned as a fresh mapping.
    """

    candidates = tuple(config_file_candidates(home=home, proj_dir=proj_dir, cwd=cwd, env=env))
    return dict(
        context_cached(
            ("package-pins", candidates),
            (content_stamp(candidates), frozenset(resolve_env(env).items())),
            lambda: _read_package_pins(home=home, proj_dir=proj_dir, cwd=cwd, env=env),
        )
    )


def _read_package_pins(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path | None,
    env: Mapping[str, str] | None,
) -> dict[str, semver.Version]:
    config = load_general_config(home=home, proj_dir=proj_dir, cwd=cwd, env=env)
    try:
        return _parse_package_pins(config.merged.get("packages"))
    except ConfigKeyError as exc:
        raise PackageActivationError(config_key_error_message(config.locate(exc))) from exc


def _parse_package_pins(raw_pins: object) -> dict[str, semver.Version]:
    if raw_pins is None:
        return {}
    if not isinstance(raw_pins, dict):
        raise invalid_config_value(
            ("packages",), "a table of package names to pinned versions", raw_pins
        )
    pins: dict[str, semver.Version] = {}
    for name, value in toml_dict(raw_pins).items():
        key = ("packages", name)
        try:
            validate_package_name(name)
        except ManifestError as exc:
            raise ConfigKeyError(key, str(exc)) from exc
        if is_std_package_name(name):
            raise ConfigKeyError(
                key, f"{name!r} always has the version of AgM and cannot be pinned; remove the pin"
            )
        version = _complete_version(value)
        if version is None:
            raise invalid_config_value(key, "a version string 'MAJOR.MINOR.PATCH'", value)
        pins[name] = version
    return pins


def pinned_store_packages(
    store: PackageStore,
    *,
    home: Path,
    env: Mapping[str, str] | None = None,
) -> tuple[PackageInfo, ...]:
    """Resolve the packages that pins select from *store*, whether or not its index does.

    Only the layers a sync of *store* covers are read: the install-prefix and
    AgM home layers, and for a project store the project's config too. The
    current workspace's config and the invocation directory's are never read, so
    the result does not depend on where the caller runs. A pin naming a version
    *store* lacks selects nothing here.
    """

    proj_dir = store.project_dir if store.scope is StoreScope.PROJECT else None
    pins = load_package_pins(home=home, proj_dir=proj_dir, cwd=None, env=env)
    selections = {
        name: ActivePackage(version)
        for name, version in pins.items()
        if store.package_path(name, version).is_dir()
    }
    return resolve_indexed_packages(
        store, ActivationIndex(selections), fallback_to_manifest_commands=True
    )


def select_active_packages(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> tuple[PackageInfo, ...]:
    """Return the selected packages: the layered indexes with project pins overlaid, checked.

    Inside a project its index entries replace same-named global ones; a pin
    then resolves its version in the project store first, else the global one.
    A read of activation state: an editable package whose source fails command
    discovery falls back to its manifest's own commands — see
    :func:`resolve_active_package`.
    """

    layers = context_layers(home=home, proj_dir=proj_dir, env=env)
    packages = resolve_selections(
        layers, effective_selections(layers, home=home, proj_dir=proj_dir, cwd=cwd, env=env)
    )
    _validate_requirements(packages)
    return packages


def effective_command_index(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> ActivationIndex:
    """Return the commands of the selected packages, project registrations above global ones.

    The persistent activation indexes cache commands per store. Pins and a
    project's own selection change what is selected, so derive the registry
    from the selected manifests and the persisted registration priority of
    each selected immutable version. A read of activation state: an editable
    package whose source fails command discovery falls back to its manifest's
    own commands — see :func:`resolve_active_package`.
    """

    layers, chosen, pins = _selection_state(home=home, proj_dir=proj_dir, cwd=cwd, env=env)
    selected = resolve_selections(layers, chosen)
    _validate_requirements(selected)
    index, provenance = _command_priorities(layers, chosen, pins)
    return _reconciled_commands(index, selected, provenance=provenance)


def by_command_priority(
    packages: Iterable[PackageInfo],
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> tuple[PackageInfo, ...]:
    """Order *packages* highest command priority first, as :func:`effective_command_index` does.

    A package ranks as the stores' selection of its name, so a development
    checkout stands in for the package it replaces. One no store selects ranks
    below all, keeping its place among its peers.
    """

    layers, chosen, pins = _selection_state(home=home, proj_dir=proj_dir, cwd=cwd, env=env)
    return _ranked(packages, _command_ranks(layers, chosen, pins))


def _command_ranks(
    layers: StoreLayers,
    chosen: Mapping[str, tuple[PackageStore, ActivePackage]],
    pins: Mapping[str, semver.Version],
) -> dict[str, tuple[bool, int, str]]:
    """Rank each of *chosen* by command priority: project over global, then registration order."""
    priorities, _ = _command_priorities(layers, chosen, pins)
    return {
        name: _command_rank(store.scope is StoreScope.PROJECT, priorities.packages[name], name)
        for name, (store, _) in chosen.items()
    }


def _ranked(
    packages: Iterable[PackageInfo], ranks: Mapping[str, tuple[bool, int, str]]
) -> tuple[PackageInfo, ...]:
    """Order *packages* highest rank first; an unranked one ranks below all, in place."""
    return tuple(sorted(packages, key=partial(_package_rank, ranks), reverse=True))


def _selection_state(
    *, home: Path, proj_dir: Path | None, cwd: Path, env: Mapping[str, str] | None
) -> tuple[StoreLayers, dict[str, tuple[PackageStore, ActivePackage]], dict[str, semver.Version]]:
    """Return the context's store layers, effective selections, and the pins applied to them."""
    layers = context_layers(home=home, proj_dir=proj_dir, env=env)
    pins = load_package_pins(home=home, proj_dir=proj_dir, cwd=cwd, env=env)
    return layers, _pinned_selections(layers, pins), pins


def _command_priorities(
    layers: StoreLayers,
    chosen: Mapping[str, tuple[PackageStore, ActivePackage]],
    pins: Mapping[str, semver.Version],
) -> tuple[ActivationIndex, dict[str, ActivePackage | PackageProvenance | None]]:
    """Return the registration priorities of *chosen*: as an index, and as the raw metadata.

    A package keeps the priority its own store's index records; a pinned one
    takes its tree's provenance, else its store's index entry for the name.
    """

    selections: dict[str, ActivePackage] = {}
    provenance: dict[str, ActivePackage | PackageProvenance | None] = {}
    for store in layers.stores:
        index = load_activation_index(store)
        for name, (owner, active) in chosen.items():
            if owner != store:
                continue
            previous = index.packages.get(name)
            retains_selection = previous is not None and name not in pins
            metadata: ActivePackage | PackageProvenance | None
            if retains_selection:
                metadata = previous
            else:
                metadata = load_package_provenance(store, name, active.version)
                if metadata is None:
                    # Without a provenance sidecar, use the package's activation-index
                    # metadata as the registration-priority fallback.
                    metadata = previous
            provenance[name] = metadata
            selections[name] = ActivePackage(
                active.version,
                editable=previous.editable if previous is not None and retains_selection else None,
                shadow=metadata.shadow if metadata is not None else False,
                registration_order=metadata.registration_order if metadata is not None else 0,
            )
    return ActivationIndex(selections), provenance


def select_package_roots(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path,
    development_packages: Iterable[PackageInfo] = (),
    env: Mapping[str, str] | None = None,
) -> tuple[PackageInfo, ...]:
    """Return development roots followed by the active store roots, by command priority.

    Store roots come highest command priority first (see :func:`effective_command_index`),
    so the first package registering a command path owns it.

    Development names are excluded before active or pinned store selections
    are resolved, so a valid development root shadows stale store state.

    This mounts module roots for running code (``agm exec``, ``agm check``,
    ``agm repl``); it never persists a decision, so like the command-registry
    read path it tolerates an editable package's source failing discovery
    rather than failing every invocation over one half-written module — see
    :func:`resolve_active_package`. A development package's command table
    stays incomplete here (mounting a module root never needs it); a command
    host that needs it completes it afterwards (``source_commands.complete_packages``).
    """

    development = tuple(
        package
        for package in development_packages
        if not is_std_package_name(package.manifest.name)
    )
    development_names = {package.manifest.name for package in development}
    # ``std`` is selected exclusively by ``select_stdlib_root`` so an
    # override or source-checkout fallback cannot also mount an active tree.
    excluded_names = {*development_names, STD_PACKAGE_NAME}
    layers, chosen, pins = _selection_state(home=home, proj_dir=proj_dir, cwd=cwd, env=env)
    for name in excluded_names:
        chosen.pop(name, None)
    activated = resolve_selections(layers, chosen)
    selected = (*development, *_ranked(activated, _command_ranks(layers, chosen, pins)))
    _validate_requirements(selected)
    return selected


def effective_selections(
    layers: StoreLayers,
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> dict[str, tuple[PackageStore, ActivePackage]]:
    """Map each package name to the store and activation entry that win in the current layering.

    The stores' selections (see :func:`indexed_selections`) replaced by pins: the
    store selection a run uses (development checkouts aside), and what ``pkg list``
    and ``pkg info`` show.
    """

    return _pinned_selections(
        layers, load_package_pins(home=home, proj_dir=proj_dir, cwd=cwd, env=env)
    )


def _pinned_selections(
    layers: StoreLayers, pins: Mapping[str, semver.Version]
) -> dict[str, tuple[PackageStore, ActivePackage]]:
    """Return the stores' selections (see :func:`indexed_selections`) replaced by *pins*."""
    chosen = indexed_selections(layers)
    for name, version in pins.items():
        chosen[name] = (_pin_store(layers, name, version), ActivePackage(version))
    return chosen


def resolve_selections(
    layers: StoreLayers, chosen: Mapping[str, tuple[PackageStore, ActivePackage]]
) -> tuple[PackageInfo, ...]:
    """Resolve *chosen* selections into packages, ordered by package name.

    Raises :class:`PackageActivationError` for a selection with no stored tree,
    such as a pin to a version that is not installed.
    """

    packages: list[PackageInfo] = []
    for store in layers.stores:
        selections = {name: active for name, (owner, active) in chosen.items() if owner == store}
        packages.extend(
            resolve_indexed_packages(
                store, ActivationIndex(selections), fallback_to_manifest_commands=True
            )
        )
    return tuple(sorted(packages, key=_package_name))


def indexed_selections(layers: StoreLayers) -> dict[str, tuple[PackageStore, ActivePackage]]:
    """Map each package name to the activation entry of the store selecting it.

    A project entry replaces a same-named global one; pins are not applied.
    """

    chosen: dict[str, tuple[PackageStore, ActivePackage]] = {}
    for store in reversed(layers.stores):
        for name, active in load_activation_index(store).packages.items():
            chosen[name] = (store, active)
    return chosen


def _pin_store(layers: StoreLayers, name: str, version: semver.Version) -> PackageStore:
    """The most specific store holding a pinned version's tree, else the global store."""

    return next(
        (store for store in layers.stores if store.package_path(name, version).is_dir()),
        layers.global_store,
    )


def _package_name(package: PackageInfo) -> str:
    return package.manifest.name


def validate_package_command_conflicts(
    manifest: PackageManifest, *, packages: tuple[PackageInfo, ...]
) -> None:
    """Reject a candidate's conflicts with every other resolved active manifest.

    The active command registry contains only each command's winner. Looking
    at manifests instead retains owners previously displaced by ``--shadow``
    when their winner is updated.
    """

    candidate_paths = set(expanded_commands(manifest))
    for package in packages:
        if package.manifest.name == manifest.name:
            continue
        conflicts = sorted(candidate_paths.intersection(expanded_commands(package.manifest)))
        if conflicts:
            raise _command_conflict(conflicts, manifest.name, package.manifest.name)


def _command_conflict(paths: list[str], name: str, owner: str) -> PackageActivationError:
    """Reject the command *paths* of the package *name*, which the active package *owner* has."""

    commands = f"command{'' if len(paths) == 1 else 's'} {', '.join(map(repr, paths))}"
    return PackageActivationError(
        f"{commands} from package {name!r} conflict{'s' if len(paths) == 1 else ''} with "
        f"package {owner!r}; install {name!r} with --shadow to let it take over"
    )


def merge_package_commands(
    index: ActivationIndex, manifest: PackageManifest, *, shadow: bool
) -> ActivationIndex:
    """Replace a package's registrations, rejecting conflicting ownership.

    A package update removes its former registrations before merging its current
    manifest. ``shadow`` permits it to replace a command owned by another
    active package. The complete registry is reconciled from active manifests
    before an activation is written.
    """

    commands = {
        path_name: registration
        for path_name, registration in index.commands.items()
        if registration.package != manifest.name
    }
    for path_name, spec in sorted(expanded_commands(manifest).items()):
        existing = commands.get(path_name)
        if existing is not None and existing.package != manifest.name and not shadow:
            raise _command_conflict([path_name], manifest.name, existing.package)
        commands[path_name] = CommandRegistration(
            package=manifest.name,
            program=spec.program,
            doc=spec.doc,
        )
    updated = ActivationIndex(dict(index.packages), commands)
    _validate_commands(updated)
    return updated


def reconcile_package_commands(
    store: PackageStore,
    index: ActivationIndex,
    *,
    transient_packages: Mapping[str, PackageInfo] | None = None,
    packages: tuple[PackageInfo, ...] | None = None,
) -> ActivationIndex:
    """Derive current command owners from the active package manifests.

    ``packages`` lets a caller that already resolved and verified the active
    package set for ``index`` reuse it instead of re-resolving it here.
    """

    resolved = _resolved_index_packages(
        store, index, packages, transient_packages=transient_packages
    )
    return _reconciled_commands(index, resolved)


def _reconciled_commands(
    index: ActivationIndex,
    packages: Iterable[PackageInfo],
    *,
    provenance: Mapping[str, ActivePackage | PackageProvenance | None] | None = None,
) -> ActivationIndex:
    package_list = tuple(packages)
    _validate_command_conflict_provenance(
        package_list,
        index.packages if provenance is None else provenance,
    )

    commands: dict[str, CommandRegistration] = {}
    for package in sorted(package_list, key=partial(_command_registration_key, index)):
        for path_name, spec in sorted(expanded_commands(package.manifest).items()):
            commands[path_name] = CommandRegistration(
                package.manifest.name,
                spec.program,
                spec.doc,
            )
    reconciled = ActivationIndex(dict(index.packages), commands)
    _validate_commands(reconciled)
    return reconciled


def command_shadow_diagnostics(
    index: ActivationIndex,
    *,
    packages: tuple[PackageInfo, ...],
    inherited: tuple[PackageInfo, ...] = (),
) -> dict[str, tuple[CommandShadow, ...]]:
    """Return active winners and the owners each one shadows among resolved *packages*.

    *inherited* is the selection of the layer beneath a project store: its
    packages not replaced by name register beneath those of *packages*.
    """

    packages = layered_packages(inherited, packages)
    index = ActivationIndex(
        {
            **{
                package.manifest.name: ActivePackage(package.manifest.version)
                for package in inherited
            },
            **index.packages,
        }
    )
    by_path = _command_owners(packages)
    diagnostics: dict[str, list[CommandShadow]] = {}
    for path_name, owners in by_path.items():
        if len(owners) < 2:
            continue
        winner = max(owners, key=partial(_command_registration_key, index))
        displaced = tuple(
            sorted(package.manifest.name for package in owners if package is not winner)
        )
        diagnostics.setdefault(winner.manifest.name, []).append(CommandShadow(path_name, displaced))
    return {
        package: tuple(sorted(shadows, key=_command_shadow_path))
        for package, shadows in diagnostics.items()
    }


def _command_registration_key(
    index: ActivationIndex, package: PackageInfo
) -> tuple[bool, int, str]:
    """Rank a package's command registrations: project over global, then by registration order."""

    name = package.manifest.name
    return _command_rank(package.store_scope is StoreScope.PROJECT, index.packages[name], name)


def _command_rank(project: bool, active: ActivePackage, name: str) -> tuple[bool, int, str]:
    return (project, active.registration_order, name)


_UNRANKED = (False, -1, "")


def _package_rank(
    ranks: Mapping[str, tuple[bool, int, str]], package: PackageInfo
) -> tuple[bool, int, str]:
    return ranks.get(package.manifest.name, _UNRANKED)


def _command_shadow_path(shadow: CommandShadow) -> str:
    return shadow.path_name


def _parse_package_provenance(raw: TomlDict, path: Path) -> PackageProvenance:
    table = toml_dict(raw.get("activation"))
    registration_order = table.get("registration-order")
    shadow = table.get("shadow")
    if (
        set(raw) != {"activation"}
        or set(table) != {"registration-order", "shadow"}
        or not isinstance(registration_order, int)
        or isinstance(registration_order, bool)
        or registration_order < 1
        or not isinstance(shadow, bool)
    ):
        raise PackageActivationError(
            f"invalid package provenance {display_path(path)}: it must hold one "
            "[activation] table of 'registration-order', a positive integer, and 'shadow', "
            f"true or false; {_RECORD_REPAIR}"
        )
    return PackageProvenance(registration_order, shadow)


def _command_owners(packages: Iterable[PackageInfo]) -> dict[str, list[PackageInfo]]:
    owners: dict[str, list[PackageInfo]] = {}
    for package in packages:
        for path_name in expanded_commands(package.manifest):
            owners.setdefault(path_name, []).append(package)
    return owners


def _validate_command_conflict_provenance(
    packages: Iterable[PackageInfo],
    provenance: Mapping[str, ActivePackage | PackageProvenance | None],
) -> None:
    """Reject command collisions without a coherent shadow history."""

    for path_name, owners in _command_owners(packages).items():
        # Only registrations within one store conflict: a project's rank above global ones.
        for same_store in _grouped_by_store(owners):
            if len(same_store) < 2:
                continue
            registered_owners: list[tuple[str, ActivePackage | PackageProvenance]] = []
            for owner in same_store:
                name = owner.manifest.name
                metadata = provenance.get(name)
                if metadata is None:
                    raise PackageActivationError(
                        f"command {path_name!r} is registered by more than one selected "
                        f"package, and package {name!r} has no recorded activation to rank it by; "
                        f"{_conflict_repair(name)}"
                    )
                registered_owners.append((name, metadata))
            registered_owners.sort(key=_command_provenance_order)
            earlier = registered_owners[0][0]
            for name, metadata in registered_owners[1:]:
                if not metadata.shadow:
                    raise PackageActivationError(
                        f"command {path_name!r} is registered by packages {earlier!r} and "
                        f"{name!r}; {name!r} was activated later without --shadow, so it "
                        f"cannot take the command over; {_conflict_repair(name)}"
                    )


def _conflict_repair(name: str) -> str:
    return f"uninstall {name!r}, then install it with --shadow to let it take the command over"


def _grouped_by_store(packages: Iterable[PackageInfo]) -> Iterable[list[PackageInfo]]:
    groups: dict[PackageStore | None, list[PackageInfo]] = {}
    for package in packages:
        groups.setdefault(package.store, []).append(package)
    return groups.values()


def _command_provenance_order(
    owner: tuple[str, ActivePackage | PackageProvenance],
) -> tuple[int, str]:
    return owner[1].registration_order, owner[0]


def _parse_activation_index(raw: TomlDict) -> ActivationIndex:
    unexpected = set(raw).difference({"packages", "commands"})
    if unexpected:
        names = ", ".join(sorted(unexpected))
        raise PackageActivationError(
            f"unsupported sections: {names} (accepted: packages, commands)"
        )
    packages_raw = raw.get("packages", {})
    if not isinstance(packages_raw, dict):
        raise PackageActivationError("[packages] must be a table")

    packages: dict[str, ActivePackage] = {}
    for name, value in toml_dict(packages_raw).items():
        _validate_package_name(name)
        if not isinstance(value, dict):
            raise PackageActivationError(f"activation for package {name!r} must be a table")
        table = toml_dict(value)
        unsupported = set(table).difference({"version", "editable", "shadow", "registration-order"})
        if unsupported:
            raise PackageActivationError(
                f"activation for package {name!r} has unsupported fields: "
                f"{', '.join(sorted(unsupported))} "
                "(accepted: editable, registration-order, shadow, version)"
            )
        version = _complete_version(table.get("version"))
        if version is None:
            raise PackageActivationError(
                f"activation for package {name!r} must have a 'version' string "
                f"'MAJOR.MINOR.PATCH', {_got(table, 'version')}"
            )
        editable_raw = table.get("editable")
        if editable_raw is not None and (
            not isinstance(editable_raw, str)
            or not editable_raw
            or not Path(editable_raw).is_absolute()
        ):
            raise PackageActivationError(
                f"'editable' of package {name!r} must be an absolute path, "
                f"{_got(table, 'editable')}"
            )
        shadow = table.get("shadow", False)
        if not isinstance(shadow, bool):
            raise PackageActivationError(
                f"'shadow' of package {name!r} must be true or false, {_got(table, 'shadow')}"
            )
        registration_order = table.get("registration-order", 0)
        if (
            not isinstance(registration_order, int)
            or isinstance(registration_order, bool)
            or registration_order < 0
        ):
            raise PackageActivationError(
                f"'registration-order' of package {name!r} must be a non-negative integer, "
                f"{_got(table, 'registration-order')}"
            )
        packages[name] = ActivePackage(
            version,
            editable=None if editable_raw is None else Path(editable_raw),
            shadow=shadow,
            registration_order=registration_order,
        )
    commands_raw = raw.get("commands", {})
    if not isinstance(commands_raw, dict):
        raise PackageActivationError("[commands] must be a table")
    commands: dict[str, CommandRegistration] = {}
    for path_name, value in toml_dict(commands_raw).items():
        if not isinstance(value, dict):
            raise PackageActivationError(f"command registration {path_name!r} must be a table")
        # A command registration is derived presentation, rewritten whole by
        # the next install, so a field this build does not know is dropped
        # rather than refused: an index another build wrote costs a summary,
        # never the ability to run the command that rewrites it.
        table = toml_dict(value)
        package = table.get("package")
        program = table.get("program")
        doc = table.get("doc")
        if (
            not isinstance(package, str)
            or (program is not None and (not isinstance(program, str) or not program))
            or not package
        ):
            raise PackageActivationError(
                f"command registration {path_name!r} must name its 'package' and, unless it is a "
                "group, its 'program', as non-empty strings"
            )
        if doc is not None and (not isinstance(doc, str) or not doc):
            raise PackageActivationError(
                f"'doc' of command registration {path_name!r} must be a non-empty string, "
                f"{_got(table, 'doc')}"
            )
        commands[path_name] = CommandRegistration(package, program, doc)
    index = ActivationIndex(packages, commands)
    _validate_commands(index)
    return index


def _got(table: TomlDict, key: str) -> str:
    """Say what *table* sets *key* to."""
    return f"got {toml_value_text(table[key])}" if key in table else "but has none"


def _validate_active_package(name: str, active: ActivePackage) -> None:
    _validate_package_name(name)
    if (
        not isinstance(active.registration_order, int)
        or isinstance(active.registration_order, bool)
        or active.registration_order < 0
    ):
        raise PackageActivationError(
            f"activation registration order for package {name!r} must be a non-negative integer"
        )


def _validate_commands(index: ActivationIndex) -> None:
    for path_name, command in index.commands.items():
        if command.program is None and not has_subcommands(path_name, index.commands):
            raise PackageActivationError(f"command group {path_name!r} requires subcommands")
        _validate_command_registration(path_name, command, index.packages)


def _validate_command_registration(
    path_name: str, command: CommandRegistration, packages: Mapping[str, ActivePackage]
) -> None:
    invalid = invalid_command_path(path_name, reserved=LEGACY_RESERVED_COMMAND_NAMES)
    if invalid is not None:
        raise PackageActivationError(f"command path {path_name!r} {invalid}")
    _validate_package_name(command.package)
    if command.package not in packages:
        raise PackageActivationError(
            f"command path {path_name!r} names inactive package {command.package!r}"
        )
    if command.program == "":
        raise PackageActivationError(f"command path {path_name!r} requires a program reference")
    if command.doc is not None and not command.doc:
        raise PackageActivationError(f"command path {path_name!r} has invalid documentation")


def resolve_active_package(
    store: PackageStore,
    name: str,
    active: ActivePackage,
    *,
    fallback_to_manifest_commands: bool = False,
) -> PackageInfo:
    """Resolve one activation selection into its root and installed manifest.

    An editable selection names its own live root; an immutable one must
    resolve inside the store, and its installed manifest must agree with the
    activated identity. The read path does not verify tree contents against
    ``RECORD``; installation and archive verification own that check.

    An editable root is live, unbuilt source, so its manifest is extended
    here with its own source-declared commands on every resolution — an edit
    to a ``@command`` attribute takes effect without reinstalling. An
    immutable store or archive manifest already has these baked in at
    install time and is never rescanned.

    ``fallback_to_manifest_commands`` governs what happens when that
    discovery fails: pass it for a *read* of the activation state (dispatch,
    listing) where an editable package being actively edited is expected to
    have a half-written module, and discovery falling back to the manifest's
    own declared commands must not break every ``agm`` command. Leave it at
    its strict default for anything that *writes* activation state — an
    install must see the true command set, since it persists decisions based
    on it. A package's syntactic and command-discipline health is
    ``agm pkg check``'s job either way.
    """

    if active.editable is not None:
        root = active.editable
        manifest = _load_installed_manifest(
            root,
            f"editable package {name!r}",
            commands_complete=False,
            remedy="; restore its source directory or run "
            f"`agm pkg uninstall{project_flag(store)} {name}`",
        )
        package = _checked_active_package(
            name, active, root, manifest, store, commands_complete=False
        )
        return _with_editable_source_commands(
            package, fallback_to_manifest_commands=fallback_to_manifest_commands
        )
    try:
        root = store.canonical_package_path(name, active.version)
    except ValueError as exc:
        raise PackageActivationError(f"cannot use active package {name!r}: {exc}") from exc
    if not root.is_dir():
        raise missing_tree_error(store, name, active.version)
    manifest = _load_installed_manifest(root, f"selected package {name!r}")
    return _checked_active_package(name, active, root, manifest, store)


def missing_store_tree(store: PackageStore, name: str, active: ActivePackage) -> Path | None:
    """Return the absent store tree an immutable selection of *name* names, else ``None``."""

    if active.editable is not None:
        return None
    try:
        root = store.canonical_package_path(name, active.version)
    except ValueError:
        return None
    return None if root.exists() else root


def missing_tree_error(
    store: PackageStore, name: str, version: semver.Version
) -> PackageActivationError:
    """Report a selection of *name* whose store tree is missing, with both remedies.

    A selection *store*'s index does not hold is a pin, which no uninstall drops.
    """

    project = project_flag(store)
    indexed = load_activation_index(store).packages.get(name)
    if indexed is None or str(indexed.version) != str(version):
        stored = ", ".join(stored_versions(store, name))
        held = f"only {stored}" if stored else "no version of it"
        return PackageActivationError(
            f"package {name!r} is pinned to version {version} by [packages] in the config, but "
            f"the {describe_store(store)} holds {held}; "
            f"install the pinned version with `agm pkg install{project} SRC` or change the pin"
        )
    return PackageActivationError(
        f"package {name!r} version {version} is selected but not installed in the "
        f"{describe_store(store)}; install it again with `agm pkg install{project} SRC` "
        f"or drop it with `agm pkg uninstall{project} {name}`"
    )


def _with_editable_source_commands(
    package: PackageInfo, *, fallback_to_manifest_commands: bool
) -> PackageInfo:
    """Extend a live editable package's manifest with its own source-declared commands.

    Discovery reads unbuilt source that may be mid-edit. With
    ``fallback_to_manifest_commands`` set, any ``DisciplineError`` (an
    unreadable, undecodable, or unparsable module, a missing module tree, two
    programs claiming one path, or a discovered path conflicting with the
    manifest) falls back to the commands the manifest declares on its own
    instead of failing — the right behavior for a read of activation state,
    never for an operation that persists a decision based on the command set.
    Those commands stand only if they are consistent without the
    registrations that failed to arrive: a manifest group or alias whose
    leaves live only in source leaves the package with no commands at all,
    since half a command tree is worse than none. Without the flag, the
    discovery error is raised as ``PackageActivationError``. ``agm pkg check``
    validates source discipline; this call site must not.
    """
    # Imported lazily so ordinary activation stays independent of the AgL
    # parser unless a caller actually resolves an editable selection.
    from agnette.packages.discipline import DisciplineError
    from agnette.packages.source_commands import (
        package_with_source_commands,
        package_with_source_commands_or_declared,
    )

    if fallback_to_manifest_commands:
        return package_with_source_commands_or_declared(package)
    try:
        return package_with_source_commands(package)
    except DisciplineError as exc:
        raise PackageActivationError(
            f"cannot derive commands for editable package {package.manifest.name!r}: {exc}"
        ) from exc


def _checked_active_package(
    name: str,
    active: ActivePackage,
    root: Path,
    manifest: PackageManifest,
    store: PackageStore,
    *,
    commands_complete: bool = True,
) -> PackageInfo:
    """Return the resolved package, rejecting one whose manifest disagrees with its activation.

    An editable selection is live source; any other is an installed store tree.
    *store* is the selecting store.
    """

    if manifest.name != name:
        raise PackageActivationError(
            f"package {name!r} is selected, but the manifest at {root} names {manifest.name!r}"
        )
    if active.editable is None and canonical_package_identity(
        manifest.name, manifest.version
    ) != canonical_package_identity(name, active.version):
        raise PackageActivationError(
            f"package {name!r} is selected at version {active.version}, but the manifest "
            f"at {root} declares {manifest.version}"
        )
    return PackageInfo(
        root,
        manifest,
        commands_complete=commands_complete,
        installed=active.editable is None,
        store=store,
    )


def _resolved_index_packages(
    store: PackageStore,
    index: ActivationIndex,
    packages: tuple[PackageInfo, ...] | None,
    *,
    transient_packages: Mapping[str, PackageInfo] | None,
) -> tuple[PackageInfo, ...]:
    if packages is not None:
        return packages
    return resolve_indexed_packages(store, index, transient_packages=transient_packages)


def resolve_indexed_packages(
    store: PackageStore,
    index: ActivationIndex,
    *,
    transient_packages: Mapping[str, PackageInfo] | None = None,
    fallback_to_manifest_commands: bool = False,
) -> tuple[PackageInfo, ...]:
    """Resolve and verify every activation selection in *index* into a package.

    ``transient_packages`` supplies validated manifests for selections an
    install has planned but not yet written to the immutable store, standing
    in for a store manifest lookup for just those names.

    ``fallback_to_manifest_commands`` is strict by default because this is
    the function install-time gating calls to see the true command set
    before persisting a decision based on it; pass it only for a read of
    activation state, where an editable package's source failing discovery
    should fall back to its manifest's own commands instead of failing the
    caller. See :func:`resolve_active_package`.

    Four independent entry points resolve the same selection within one
    invocation, so the result is memoized on what it derives from — see
    :func:`_selection_stamp`. A resolution standing in transient manifests for
    an install in progress is not memoized: those selections are not on disk.
    """

    if transient_packages is not None:
        return _resolve_indexed_packages(
            store,
            index,
            transient_packages=transient_packages,
            fallback_to_manifest_commands=fallback_to_manifest_commands,
        )
    return context_cached(
        (
            "indexed-packages",
            store.root,
            tuple(sorted(index.packages)),
            fallback_to_manifest_commands,
        ),
        _selection_stamp(index),
        lambda: _resolve_indexed_packages(
            store,
            index,
            transient_packages=None,
            fallback_to_manifest_commands=fallback_to_manifest_commands,
        ),
    )


def _selection_stamp(index: ActivationIndex) -> tuple[object, ...]:
    """Return everything resolving *index* depends on beyond the immutable store.

    A store tree never changes under the selection that names it, so the
    selection pins its own resolution. An editable selection names live
    source, so the content of its manifest and module tree belongs in the key
    too: reading that source costs far less than rescanning it for the
    commands its programs register.
    """

    return tuple(
        (
            name,
            str(active.version),
            active.editable,
            active.shadow,
            active.registration_order,
            () if active.editable is None else _editable_stamp(active.editable),
        )
        for name, active in sorted(index.packages.items())
    )


def _editable_stamp(root: Path) -> tuple[bytes, ...]:
    """Return a content stamp for a live package root's manifest and module tree."""

    modules = sorted((root / MODULE_TREE_DIRNAME).rglob("*.agl"))
    return content_stamp((root / "package.toml", *modules))


def _resolve_indexed_packages(
    store: PackageStore,
    index: ActivationIndex,
    *,
    transient_packages: Mapping[str, PackageInfo] | None,
    fallback_to_manifest_commands: bool,
) -> tuple[PackageInfo, ...]:
    packages: list[PackageInfo] = []
    for name, active in sorted(index.packages.items()):
        transient = None if transient_packages is None else transient_packages.get(name)
        if transient is None:
            packages.append(
                resolve_active_package(
                    store,
                    name,
                    active,
                    fallback_to_manifest_commands=fallback_to_manifest_commands,
                )
            )
        else:
            packages.append(
                _checked_active_package(name, active, transient.root, transient.manifest, store)
            )
    return tuple(packages)


def _load_installed_manifest(
    root: Path, subject: str, *, commands_complete: bool = True, remedy: str = ""
) -> PackageManifest:
    """Load an active package's manifest; a failure names *subject* and ends in *remedy*.

    A store tree's command table is complete, baked in at install time. An
    editable root's is not — its groups and aliases may be satisfied only by
    the commands its own source registers — so it loads with
    ``commands_complete=False`` and :func:`_with_editable_source_commands`
    validates the command set once that merge has happened.
    """
    try:
        return load_installed_manifest(
            root / "package.toml",
            commands_complete=commands_complete,
        )
    except ManifestError as exc:
        raise PackageActivationError(f"cannot load {subject}: {exc}{remedy}") from exc


def unmet_requirements(
    requirements: Mapping[str, DependencySpec], selected: Mapping[str, PackageInfo]
) -> Iterator[tuple[str, str]]:
    """Yield the name and failing clause of each of *requirements* that *selected* does not meet.

    *selected* maps names to the mounted packages; ``std`` is met by the running
    AgM instead. Callers prefix a clause with their own subject.
    """
    for name, requirement in requirements.items():
        need = f"requires {name!r} >= {requirement.version}"
        if is_std_package_name(name):
            if (unmet := unmet_std_requirement(requirement)) is not None:
                yield name, unmet
        elif (dependency := selected.get(name)) is None:
            yield name, f"{need}, but no version of {name!r} is selected"
        elif dependency.manifest.version < requirement.version:
            yield name, f"{need}, but {name!r} version {dependency.manifest.version} is selected"


def _validate_requirements(packages: tuple[PackageInfo, ...]) -> None:
    selected = {package.manifest.name: package for package in packages}
    for package in packages:
        for _, unmet in unmet_requirements(package.manifest.dependencies, selected):
            raise PackageActivationError(f"selected package {package.manifest.name!r} {unmet}")


def _complete_version(value: object) -> semver.Version | None:
    """Return the version the TOML *value* spells in full, ``None`` when it spells none."""
    if isinstance(value, str) and semver.Version.is_valid(value):
        return semver.Version.parse(value)
    return None


def _validate_package_name(name: str) -> None:
    try:
        validate_package_name(name)
    except ManifestError as exc:
        raise PackageActivationError(str(exc)) from exc
