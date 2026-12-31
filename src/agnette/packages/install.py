"""Directory-package installation, dependency activation, and removal."""

from __future__ import annotations

import fcntl
import hashlib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import mkdtemp
from typing import TYPE_CHECKING

import semver

from agnette import stdlib_locator
from agnette.config import context as config_context
from agnette.core import dry_run, fs
from agnette.core.path import display_path
from agnette.core.pyenv import RequirementInstallError
from agnette.packages.activation import (
    ActivationIndex,
    ActivePackage,
    CommandShadow,
    PackageActivationError,
    checked_provenance_path,
    command_shadow_diagnostics,
    inherited_selection,
    load_activation_index,
    load_package_provenance,
    merge_package_commands,
    missing_store_tree,
    missing_tree_error,
    reconcile_package_commands,
    resolve_indexed_packages,
    store_selection,
    validate_activation_index,
    validate_package_command_conflicts,
    write_activation_index,
    write_package_provenance,
)
from agnette.packages.archive import (
    ArchiveError,
    ArchiveMetadata,
    extract_archive,
    verify_archive,
    verify_archive_discipline,
)
from agnette.packages.distribution import (
    MANIFEST_NAME,
    DistributionError,
    distribution_entries,
    distribution_files,
    is_cache_or_vcs_path,
    manifests_equivalent,
    materialize_distribution,
)
from agnette.packages.errors import DisciplineError, FetchError, error_detail
from agnette.packages.errors import PackageInstallError as PackageInstallError
from agnette.packages.layout import StoreScope
from agnette.packages.manifest import (
    DependencySpec,
    ManifestError,
    PackageManifest,
    distribution_manifest,
    load_installed_manifest,
    load_manifest,
)
from agnette.packages.model import (
    STD_PACKAGE_NAME,
    PackageInfo,
    canonical_package_identity,
    is_std_package_name,
    unmet_std_requirement,
)
from agnette.packages.python_deps import (
    python_dependencies,
    rebuilt_python_overlay,
    sync_python_dependencies,
    synced_packages,
)
from agnette.packages.record import (
    RECORD_NAME,
    RecordEntry,
    RecordError,
    content_hash,
    read_record,
    validate_record_paths,
    verify_record,
    write_record,
)
from agnette.packages.store import (
    PackageStore,
    StoreLayers,
    dependency_cycle,
    describe_store,
    iter_store_package_dirs,
    met_by_tested_package,
    project_flag,
    satisfying_inherited,
    satisfying_installed_package,
    stored_versions,
    unsatisfied_requirement,
)
from agnette.packages.store import (
    installed_packages as installed_packages,
)
from agnette.util.text import with_known_names
from agnette.version import AGM_VERSION

if TYPE_CHECKING:
    # Imported for typing only: agnette.packages.discipline pulls in the AgL
    # frontend, which installation loads lazily at the call sites that need it.
    from agnette.packages.discipline import PackageResolution


@dataclass(frozen=True, slots=True)
class PackageInstallPlan:
    """An installed package and the command shadows its activation produced."""

    package: PackageInfo
    command_shadows: tuple[CommandShadow, ...] = ()


@contextmanager
def _package_operation_lock(store: PackageStore) -> Iterator[None]:
    """Serialize package-store mutations through a persistent advisory lock."""

    if dry_run.enabled():
        yield
        return
    try:
        store.root.mkdir(parents=True, exist_ok=True)
        lock = store.lock_path.open("a+", encoding="utf-8")
    except OSError as exc:
        raise _lock_error(store, exc) from exc
    with lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        except OSError as exc:
            raise _lock_error(store, exc) from exc
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _lock_error(store: PackageStore, exc: OSError) -> PackageInstallError:
    return PackageInstallError(f"cannot lock the {describe_store(store)}: {error_detail(exc)}")


def sync_active_python_dependencies(store: PackageStore) -> tuple[str, ...]:
    """Sync *store*'s active packages' Python requirements; return those installed.

    A global store syncs AgM's interpreter environment and returns the
    requirements that were unsatisfied; a project store rebuilds its overlay and
    returns every requirement installed into it. In dry-run they are only
    reported. An absent store has none. Raises :class:`PackageInstallError`.
    """

    if not store.root.exists():
        return ()
    with _package_operation_lock(store):
        try:
            with _python_requirements(store, store_selection(store), force=True) as installed:
                return installed
        except PackageActivationError as exc:
            raise PackageInstallError(str(exc)) from exc


@contextmanager
def _python_requirements(
    store: PackageStore, packages: tuple[PackageInfo, ...], *, force: bool = False
) -> Iterator[tuple[str, ...]]:
    """Bring *store*'s Python environment in line with *packages*; yield what was installed.

    The requirements are those of *packages* and, added to them, of the packages
    the pins select from the store (:func:`~agnette.packages.python_deps.synced_packages`).
    A project store's overlay is built first and switched to when the body, which
    publishes the activation, completes (see :func:`rebuilt_python_overlay`;
    *force* rebuilds even an up-to-date one).
    """

    try:
        covered = synced_packages(
            store, packages, home=config_context.current_config_context().home
        )
        if store.scope is StoreScope.PROJECT:
            with rebuilt_python_overlay(store, covered, force=force) as installed:
                yield installed
        else:
            yield sync_python_dependencies(python_dependencies(covered))
    except RequirementInstallError as exc:
        raise PackageInstallError(f"cannot install Python requirements: {exc}") from exc


def _validate_managed_stdlib_install(
    manifest: PackageManifest, *, store: PackageStore, source: Path | None, editable: bool
) -> None:
    """Require ``std`` to be the immutable, lockstep shipped package of the global store."""
    if not is_std_package_name(manifest.name):
        return
    if store.scope is StoreScope.PROJECT:
        raise PackageInstallError("the managed std package can only be installed globally")
    if canonical_package_identity(manifest.name, manifest.version) != canonical_package_identity(
        STD_PACKAGE_NAME, semver.Version.parse(AGM_VERSION)
    ):
        raise PackageInstallError(
            f"the managed std package must be version {AGM_VERSION}, the running AgM's; "
            f"got {manifest.version}"
        )
    if editable:
        raise PackageInstallError("the managed std package cannot be installed editable")
    if source is None or source.resolve() != stdlib_locator.shipped_stdlib_root().resolve():
        raise PackageInstallError(
            "the managed std package must be installed from AgM's shipped stdlib"
        )


@dataclass(slots=True)
class _InstallState:
    """One install transaction on ``store``.

    ``inherited`` is the selection of the layer beneath a project store (the
    global store's): it satisfies dependencies and completes requirement
    checks, but its packages are never activated in ``index``.

    ``missing`` holds the selections set aside from ``index`` because their
    store trees are gone: the transaction may select those names again (an
    install re-creates the tree) and may not commit while one is left out.
    """

    store: PackageStore
    index: ActivationIndex
    inherited: tuple[PackageInfo, ...] = ()
    missing: dict[str, ActivePackage] = field(default_factory=dict)
    #: Names by root of the packages whose dependencies are being resolved, outermost first.
    installing: dict[Path, str] = field(default_factory=dict)
    resolved: set[Path] = field(default_factory=set)
    created: list[Path] = field(default_factory=list)
    replaced: list[tuple[Path, Path, Path]] = field(default_factory=list)
    source_digests: dict[Path, bytes | None] = field(default_factory=dict)
    transient_packages: dict[str, PackageInfo] = field(default_factory=dict)
    resource_packages: dict[str, PackageInfo] = field(default_factory=dict)
    installed: tuple[PackageInfo, ...] | None = None
    retained_registration_order: int | None = None
    resolved_active: tuple[PackageInfo, ...] | None = None
    #: The package whose test dependencies are being resolved.
    tested: PackageInfo | None = None


def install_directory_with_plan(
    layers: StoreLayers,
    source: Path,
    *,
    editable: bool = False,
    shadow: bool = False,
    reinstall: bool = False,
) -> PackageInstallPlan:
    """Install a package directory, or activate it as an editable package.

    Dependencies: the highest installed satisfying version is selected first;
    otherwise a declared local path is installed recursively or a URL archive
    is fetched, hash-verified, and installed. An editable install is the
    development install, so it also resolves *source*'s own test dependencies.
    Returns the activation plan.

    *layers*: see :class:`~agnette.packages.store.StoreLayers`. The inherited
    selection satisfies dependencies the target store does not, and completes
    the requirement checks of the effective selection.
    """

    if editable and reinstall:
        raise PackageInstallError("--reinstall cannot be used with --editable")
    return _install_with_plan(
        lambda state: _install_directory(
            source, state=state, editable=editable, shadow=shadow, reinstall=reinstall
        ),
        layers=layers,
        shadow=shadow,
    )


def parse_package_target(target: str) -> tuple[str, semver.Version | None]:
    """Parse a package name with an optional exact installed version."""

    if "@" not in target:
        return target, None
    name, version_text = target.rsplit("@", 1)
    try:
        version = semver.Version.parse(version_text)
    except ValueError as exc:
        raise PackageInstallError(
            f"invalid package version {version_text!r} in {target!r} "
            "(expected NAME@MAJOR.MINOR.PATCH)"
        ) from exc
    if not name or "@" in name:
        raise PackageInstallError(
            f"invalid package target {target!r} (expected NAME or NAME@VERSION)"
        )
    return name, version


def parse_versioned_package_target(target: str) -> tuple[str, semver.Version]:
    """Require a package target with an exact semantic version."""

    name, version = parse_package_target(target)
    if version is None:
        raise PackageInstallError(f"expected NAME@VERSION, got {target!r}")
    return name, version


def activate_installed_package_with_plan(
    layers: StoreLayers, name: str, version: semver.Version
) -> PackageInstallPlan:
    """Activate an exact version already present in the target store (*layers*: see install)."""

    if not layers.stores[0].root.exists():
        raise _not_installed(layers.stores[0], name, version)

    def activate(state: _InstallState) -> PackageInfo:
        if is_std_package_name(name):
            raise PackageInstallError(
                "the AgM-managed std package cannot be switched: it always has the version of AgM"
            )
        package = next(
            (
                package
                for package in _transaction_installed_packages(state)
                if canonical_package_identity(package.manifest.name, package.manifest.version)
                == (name, str(version))
            ),
            None,
        )
        if package is None:
            raise _not_installed(state.store, name, version)
        _activate_package(package, state, editable_root=None, shadow=False)
        return package

    return _install_with_plan(activate, layers=layers, shadow=False)


def _install_with_plan(
    install: Callable[[_InstallState], PackageInfo],
    *,
    layers: StoreLayers,
    shadow: bool,
) -> PackageInstallPlan:
    """Run one locked install transaction, rolling back its changes on failure."""

    store = layers.stores[0]
    with _package_operation_lock(store):
        state = _open_install_state(store, inherited=_load_inherited_selection(layers))
        try:
            package = install(state)
            command_shadows = _commit_install_activation(state, package, report_shadows=shadow)
        except BaseException:
            _rollback_created_trees(state)
            raise
        _cleanup_replaced_trees(state)
        return PackageInstallPlan(package, command_shadows)


def _load_inherited_selection(layers: StoreLayers) -> tuple[PackageInfo, ...]:
    """The selection *layers* inherit, as :class:`PackageInstallError` on unreadable state."""

    try:
        return inherited_selection(layers)
    except PackageActivationError as exc:
        raise PackageInstallError(str(exc)) from exc


def refresh_managed_stdlib(store: PackageStore, source: Path) -> PackageInfo:
    """Safely replace and activate AgM's shipped standard-library package.

    The complete replacement is staged beside its versioned store path while
    holding the package-operation lock. Publication only renames complete
    trees, so readers can never observe files being copied into the active
    package directory.
    """
    from agnette.packages.discipline import validate_package

    with _package_operation_lock(store):
        package, manifest_bytes = _validated_directory_package(source)
        _validate_managed_stdlib_install(
            package.manifest, store=store, source=package.root, editable=False
        )
        _validate_agm_compatibility(package.manifest)
        resolution = validate_package(package)
        try:
            destination = store.canonical_package_path(
                package.manifest.name, package.manifest.version
            )
        except ValueError as exc:
            raise PackageInstallError(
                f"cannot refresh managed std package: {error_detail(exc)}"
            ) from exc
        installed = PackageInfo(destination, package.manifest)
        if dry_run.enabled():
            dry_run.print_operation("refresh-managed-stdlib", str(source))
            return installed

        staging: Path | None = None
        published: tuple[Path, Path | None] | None = None
        digest_backup: tuple[Path, Path | None] | None = None
        try:
            # Replacement invalidates the cached stamps even if cleanup fails.
            with suppress(OSError, ValueError):
                signature_path = store.shipped_signature_path(
                    package.manifest.name, package.manifest.version
                )
                fs.unlink(signature_path, missing_ok=True)
            staging = _stage_directory_package(
                package.root, package, destination, resolution=resolution
            )
            previous = _publish_staged_refresh(staging, destination)
            published = (staging, previous)
            state = _open_install_state(store)
            _deactivate_release_incompatible_packages(state)
            _resolve_dependencies(package, state)
            _activate_package(installed, state, editable_root=None, shadow=False)
            _require_missing_reselected(state)
            digest_path = store.source_manifest_digest_path(
                package.manifest.name, package.manifest.version, for_replacement=True
            )
            digest_backup = digest_path, _quarantine_refresh_digest(digest_path)
            _write_source_manifest_digest(store, package.manifest, manifest_bytes)
            _commit_activation(store, state.index)
            published = None
            _cleanup_previous_refreshes(destination.parent)
            _cleanup_previous_refreshes(digest_path.parent)
            return installed
        except (
            DisciplineError,
            ManifestError,
            OSError,
            PackageInstallError,
            RecordError,
            ValueError,
        ) as exc:
            if published is not None:
                published_staging, previous = published
                try:
                    _rollback_managed_refresh(destination, published_staging, previous)
                    if digest_backup is not None:
                        digest_path, backup = digest_backup
                        fs.unlink(digest_path, missing_ok=True)
                        if backup is not None:
                            backup.replace(digest_path)
                            with suppress(OSError):
                                fs.rmdir(backup.parent)
                except OSError as rollback_exc:
                    raise PackageInstallError(
                        f"cannot refresh managed std package and restore its previous tree: "
                        f"{error_detail(rollback_exc)}"
                    ) from rollback_exc
            raise PackageInstallError(
                f"cannot refresh managed std package: {error_detail(exc)}"
            ) from exc
        finally:
            if staging is not None and staging.exists():
                fs.rmtree(staging)


def install_archive_with_plan(
    layers: StoreLayers,
    archive: Path,
    *,
    shadow: bool = False,
    reinstall: bool = False,
) -> PackageInstallPlan:
    """Verify, atomically extract, and activate a portable package archive; return its plan."""

    return _install_with_plan(
        lambda state: _install_archive(archive, state=state, shadow=shadow, reinstall=reinstall),
        layers=layers,
        shadow=shadow,
    )


def uninstall_package(layers: StoreLayers, target: str) -> str | None:
    """Remove an exact stored version, or the active package when unqualified.

    Editable packages have no copied tree or record, so removal only drops
    their activation selection, as it does for a selection whose store tree is
    already gone. A stored tree holding a file it does not record is refused
    unchanged; such files left by an interrupted removal are moved aside. A
    missing tree and moved files each return a warning to report. The remaining
    effective selection is checked over the inherited one (*layers*: see
    :class:`~agnette.packages.store.StoreLayers`).
    """

    store = layers.stores[0]
    if not store.root.exists():
        raise _not_installed(store, *parse_package_target(target))
    with _package_operation_lock(store):
        return _uninstall_package(layers, target)


def _uninstall_package(layers: StoreLayers, target: str) -> str | None:
    store = layers.stores[0]
    inherited = _load_inherited_selection(layers)
    name, version = parse_package_target(target)
    try:
        index = load_activation_index(store)
    except PackageActivationError as exc:
        raise PackageInstallError(str(exc)) from exc
    if is_std_package_name(name):
        raise PackageInstallError("the AgM-managed std package cannot be uninstalled")
    placeholder_version = semver.Version(0, 0, 0)
    try:
        store.package_path(name, placeholder_version)
    except ValueError as exc:
        raise _not_installed(store, name, version) from exc
    try:
        tombstone = store.canonical_package_path(name, placeholder_version).parent / ".uninstalling"
    except ValueError as exc:
        raise PackageInstallError(f"cannot uninstall package {name!r}: {exc}") from exc
    active = index.packages.get(name)
    if version is not None and (active is None or active.version != version):
        return _uninstall_inactive_version(store, name, version)
    if active is None:
        if tombstone.exists():
            return _finish_uninstall(store, name, tombstone)
        raise _not_installed(store, name, None)
    packages = dict(index.packages)
    del packages[name]
    missing = missing_store_tree(store, name, active)
    if missing is not None and not (tombstone / RECORD_NAME).exists():
        _commit_deactivation(store, name, ActivationIndex(packages), inherited)
        if not dry_run.enabled():
            _remove_package_provenance(store, name, active.version)
        return (
            f"package {name!r} version {active.version} was already missing from its store "
            f"directory {display_path(missing)}"
        )
    root: Path | None = None
    entries: tuple[RecordEntry, ...] = ()
    if active.editable is None:
        try:
            root = store.canonical_package_path(name, active.version)
            if not root.exists() and tombstone.exists():
                entries = _read_removable_record(tombstone)
                manifest = load_installed_manifest(tombstone / "package.toml")
                if canonical_package_identity(manifest.name, manifest.version) != (
                    name,
                    str(active.version),
                ):
                    raise RecordError(
                        f"the interrupted uninstall at {tombstone} holds {manifest.name!r} "
                        f"version {manifest.version}, not the active version {active.version}"
                    )
                if dry_run.enabled():
                    root = tombstone
                else:
                    tombstone.replace(root)
            else:
                entries = _read_removable_record(root)
        except (ManifestError, OSError, RecordError, ValueError) as exc:
            raise PackageInstallError(
                f"package integrity check failed for {name!r}: {error_detail(exc)}"
            ) from exc
    if root is None or dry_run.enabled():
        _commit_deactivation(store, name, ActivationIndex(packages), inherited)
        if root is not None:
            _remove_recorded_tree(root, entries)
            _remove_package_provenance(store, name, active.version)
        return None

    leftover = _finish_uninstall(store, name, tombstone) if tombstone.exists() else None
    try:
        root.replace(tombstone)
    except OSError as exc:
        raise PackageInstallError(f"cannot remove package {name!r}: {error_detail(exc)}") from exc
    try:
        _commit_deactivation(store, name, ActivationIndex(packages), inherited)
    except PackageInstallError as activation_error:
        try:
            tombstone.replace(root)
        except OSError as rollback_error:
            raise PackageInstallError(
                f"cannot restore package {name!r} after activation failure: "
                f"{error_detail(rollback_error)}"
            ) from activation_error
        raise
    return _finish_uninstall(store, name, tombstone, version=active.version) or leftover


def _commit_deactivation(
    store: PackageStore, name: str, index: ActivationIndex, inherited: tuple[PackageInfo, ...]
) -> None:
    """Commit *index*, the selection without *name*; a failure says the uninstall was refused."""

    try:
        _commit_activation(store, index, inherited=inherited)
    except PackageInstallError as exc:
        raise PackageInstallError(f"cannot uninstall package {name!r}: {exc}") from exc


def _uninstall_inactive_version(
    store: PackageStore, name: str, version: semver.Version
) -> str | None:
    """Remove an unselected stored tree without changing activation; may return a warning."""

    try:
        root = store.canonical_package_path(name, version)
    except ValueError as exc:
        raise PackageInstallError(f"cannot uninstall package {name!r}: {exc}") from exc
    tombstone = root.parent / f".uninstalling-{version}"
    if tombstone.exists() and not root.exists() and not dry_run.enabled():
        return _finish_uninstall(store, name, tombstone)
    if not root.is_dir():
        raise _not_installed(store, name, version)
    try:
        manifest = load_installed_manifest(root / "package.toml")
        if canonical_package_identity(manifest.name, manifest.version) != (name, str(version)):
            raise RecordError(
                f"the manifest at {root} declares {manifest.name!r} version {manifest.version}"
            )
        _read_removable_record(root)
    except (ManifestError, OSError, RecordError) as exc:
        raise PackageInstallError(
            f"package integrity check failed for {name!r}: {error_detail(exc)}"
        ) from exc
    if dry_run.enabled():
        return None
    leftover = _finish_uninstall(store, name, tombstone) if tombstone.exists() else None
    try:
        root.replace(tombstone)
    except OSError as exc:
        raise PackageInstallError(f"cannot remove package {name!r}: {error_detail(exc)}") from exc
    return _finish_uninstall(store, name, tombstone, version=version) or leftover


def _not_installed(
    store: PackageStore, name: str, version: semver.Version | None
) -> PackageInstallError:
    """Say that *store* lacks *name* (at *version*, else any active version), naming what it has."""

    where = f"in the {describe_store(store)}"
    stored = ", ".join(stored_versions(store, name))
    if version is not None:
        subject = f"package {name!r} version {version}"
        if stored:
            return PackageInstallError(
                f"{subject} is not installed {where}; installed versions: {stored}"
            )
    elif stored:
        return PackageInstallError(
            f"package {name!r} has no active version {where}; remove a stored one with "
            f"`agm pkg uninstall{project_flag(store)} {name}@VERSION` (stored: {stored})"
        )
    else:
        subject = f"package {name!r}"
    # The index adds the editable packages, which have no directory in the store.
    installed = {path.name for path in iter_store_package_dirs(store)}
    installed.update(load_activation_index(store).packages)
    return PackageInstallError(
        with_known_names(
            f"{subject} is not installed {where}",
            name,
            sorted(installed - {name, STD_PACKAGE_NAME}),
            "installed packages",
        )
    )


def _quarantine_refresh_digest(path: Path) -> Path | None:
    """Move aside the old digest entry without opening it or following a leaf link."""

    try:
        path.lstat()
    except FileNotFoundError:
        return None
    backup_dir = Path(mkdtemp(prefix=".agm-previous-", dir=path.parent))
    return path.replace(backup_dir / path.name)


def _snapshot_source_manifest_digest(path: Path) -> bytes | None:
    """Capture the prior digest for rollback without opening nonregular files."""

    try:
        fs.regular_file_stat(path)
    except FileNotFoundError:
        return None
    return path.read_bytes()


def _write_source_manifest_digest(
    store: PackageStore, manifest: PackageManifest, manifest_bytes: bytes
) -> None:
    path = store.source_manifest_digest_path(manifest.name, manifest.version)
    fs.mkdir(path.parent)
    fs.write_text_atomic(path, hashlib.sha256(manifest_bytes).hexdigest())


def _validated_directory_package(source: Path) -> tuple[PackageInfo, bytes]:
    """Load and validate one package source directory.

    The returned manifest's commands already include the package's own
    source-declared registrations (:mod:`agnette.packages.source_commands`), so
    every caller downstream — staging, hashing, activation — reads one
    complete command table.
    """
    from agnette.packages.discipline import validate_package_structure
    from agnette.packages.source_commands import package_with_source_commands

    if source.is_symlink():
        raise PackageInstallError(
            f"cannot install package from {source}: the package root is a symbolic link; "
            "use the directory it points to"
        )
    root = source.resolve()
    try:
        package, manifest_bytes = PackageInfo.live_source_with_manifest_bytes(root)
        validate_package_structure(package)
        package = package_with_source_commands(package)
    except (ManifestError, DisciplineError, OSError) as exc:
        raise PackageInstallError(
            f"cannot install package from {source}: {error_detail(exc)}"
        ) from exc
    return package, manifest_bytes


def _stage_directory_package(
    source: Path,
    package: PackageInfo,
    destination: Path,
    *,
    resolution: "PackageResolution",
) -> Path:
    """Stage and fully validate a package distribution in a sibling directory.

    The staged tree is the same distribution an archive of *source* would
    carry — its normalized manifest and its selected files — so a package has
    one stored shape and one content hash however it reaches the store. It is
    validated against *resolution*, the source tree's own, since staging copies
    that tree's modules unchanged.
    """
    from agnette.packages.discipline import validate_staged_distribution

    source_root = source.resolve()
    staging_parent = destination.parent.resolve()
    if staging_parent == source_root or staging_parent.is_relative_to(source_root):
        raise PackageInstallError(
            f"the package store directory {staging_parent} is inside the package source "
            f"directory {source_root}"
        )
    fs.mkdir(staging_parent)
    staging = Path(mkdtemp(prefix=".agm-package-", dir=staging_parent))
    try:
        distribution = distribution_manifest(package.manifest)
        materialize_distribution(source_root, distribution, staging)
        staged = PackageInfo(staging, load_manifest(staging / MANIFEST_NAME))
        validate_staged_distribution(resolution, staged)
        if canonical_package_identity(
            staged.manifest.name, staged.manifest.version
        ) != canonical_package_identity(
            package.manifest.name, package.manifest.version
        ) or not manifests_equivalent(staged.manifest, distribution):
            raise PackageInstallError("staged package manifest changed after source validation")
        write_record(staging)
        return staging
    except (DisciplineError, ManifestError, OSError, PackageInstallError, RecordError, ValueError):
        fs.rmtree(staging)
        raise


def _publish_staged_refresh(staging: Path, destination: Path) -> Path | None:
    """Publish a complete replacement, restoring the old tree if publication fails."""

    previous: Path | None = None
    if destination.exists():
        previous = Path(mkdtemp(prefix=".agm-previous-", dir=destination.parent))
        fs.rmdir(previous)
        destination.replace(previous)
    try:
        staging.replace(destination)
    except OSError:
        if previous is not None:
            previous.replace(destination)
        raise
    return previous


def _cleanup_previous_refreshes(parent: Path) -> None:
    """Best-effort cleanup after a managed refresh has committed."""
    try:
        previous_paths = tuple(parent.glob(".agm-previous-*"))
    except OSError:
        return
    for previous in previous_paths:
        try:
            fs.rmtree(previous)
        except OSError:
            continue


def _rollback_managed_refresh(destination: Path, staging: Path, previous: Path | None) -> None:
    """Restore the tree displaced by a refresh whose activation failed."""

    if previous is None:
        fs.rmtree(destination)
        return
    destination.replace(staging)
    previous.replace(destination)


def _install_directory(
    source: Path,
    *,
    state: _InstallState,
    editable: bool,
    shadow: bool,
    reinstall: bool = False,
) -> PackageInfo:
    from agnette.packages.discipline import validate_package, validate_package_distribution

    package, manifest_bytes = _validated_directory_package(source)
    root = package.root

    _validate_managed_stdlib_install(
        package.manifest, store=state.store, source=root, editable=editable
    )
    _validate_agm_compatibility(package.manifest, include_tests=editable)
    _resolve_dependencies(package, state, include_tests=editable)
    # A test dependency may require the package itself, which is not its own dependency.
    dependency_packages = tuple(
        dependency
        for name, dependency in state.resource_packages.items()
        if name != package.manifest.name
    )
    try:
        resolution = validate_package(package, dependency_packages=dependency_packages)
    except DisciplineError as exc:
        raise PackageInstallError(f"cannot install package from {source}: {exc}") from exc

    if editable:
        installed = replace(package, store=state.store)
    else:
        try:
            destination = state.store.canonical_package_path(
                package.manifest.name, package.manifest.version
            )
        except ValueError as exc:
            raise PackageInstallError(
                f"cannot install package {package.manifest.name!r}: {exc}"
            ) from exc
        installed = PackageInfo(destination, package.manifest, store=state.store)
        if destination.exists():
            distribution = distribution_manifest(package.manifest)
            if reinstall:
                if dry_run.enabled():
                    try:
                        validate_record_paths(relative for relative, _ in distribution_files(root))
                        validate_package_distribution(resolution)
                    except (DisciplineError, DistributionError, OSError, RecordError) as exc:
                        raise PackageInstallError(
                            f"cannot install package {package.manifest.name!r}: {error_detail(exc)}"
                        ) from exc
                    dry_run.print_operation("reinstall-package", str(destination))
                else:
                    replacement_staging: Path | None = None
                    try:
                        replacement_staging = _stage_directory_package(
                            root, package, destination, resolution=resolution
                        )
                        previous = _publish_staged_refresh(replacement_staging, destination)
                        if previous is None:
                            _record_created_tree(state, destination)
                        else:
                            _record_replaced_tree(state, replacement_staging, destination, previous)
                    except (
                        DisciplineError,
                        ManifestError,
                        OSError,
                        PackageInstallError,
                        RecordError,
                        ValueError,
                    ) as exc:
                        raise PackageInstallError(
                            f"cannot reinstall package {package.manifest.name!r}: "
                            f"{error_detail(exc)}"
                        ) from exc
                    finally:
                        if replacement_staging is not None and replacement_staging.exists():
                            fs.rmtree(replacement_staging)
            else:
                try:
                    package_hash = content_hash(distribution_entries(root, distribution))
                except (DistributionError, OSError, RecordError) as exc:
                    raise PackageInstallError(
                        f"cannot install package {package.manifest.name!r}: {error_detail(exc)}"
                    ) from exc
                _verify_existing_install(destination, distribution, package_hash)
        elif not dry_run.enabled():
            staging: Path | None = None
            try:
                staging = _stage_directory_package(
                    root,
                    package,
                    destination,
                    resolution=resolution,
                )
                staging.replace(destination)
                _record_created_tree(state, destination)
                staging = None
            except (
                DisciplineError,
                ManifestError,
                OSError,
                PackageInstallError,
                RecordError,
                ValueError,
            ) as exc:
                raise PackageInstallError(
                    f"cannot install package {package.manifest.name!r}: {error_detail(exc)}"
                ) from exc
            finally:
                if staging is not None and staging.exists():
                    fs.rmtree(staging)
        else:
            try:
                validate_record_paths(relative for relative, _ in distribution_files(root))
                validate_package_distribution(resolution)
            except (DisciplineError, DistributionError, OSError, RecordError) as exc:
                raise PackageInstallError(
                    f"cannot install package {package.manifest.name!r}: {error_detail(exc)}"
                ) from exc
            fs.mkdir(destination.parent)
            fs.copy_tree(root, destination)

    if package.manifest.name == "std" and not dry_run.enabled():
        try:
            digest_path = state.store.source_manifest_digest_path(
                package.manifest.name, package.manifest.version
            )
            state.source_digests.setdefault(
                digest_path, _snapshot_source_manifest_digest(digest_path)
            )
            _write_source_manifest_digest(state.store, package.manifest, manifest_bytes)
        except (OSError, ValueError) as exc:
            raise PackageInstallError(
                f"cannot install package from {source}: {error_detail(exc)}"
            ) from exc

    # Dependents see what a package actually ships: the published store tree,
    # which carries only its distribution. An editable package is its own live
    # source, and a dry run publishes nothing, so both keep the source tree.
    state.resource_packages[package.manifest.name] = (
        package if editable or dry_run.enabled() else installed
    )
    _activate_package(installed, state, editable_root=root if editable else None, shadow=shadow)
    return installed


def _install_archive(
    archive: Path, *, state: _InstallState, shadow: bool, reinstall: bool = False
) -> PackageInfo:
    """Extract an archive from one verified open ZIP stream and activate it."""
    from agnette.packages.discipline import validate_package, validate_package_structure

    archive_path = archive.resolve()
    if dry_run.enabled():
        try:
            metadata = verify_archive(archive_path)
            _validate_managed_stdlib_install(
                metadata.manifest, store=state.store, source=None, editable=False
            )
            _validate_agm_compatibility(metadata.manifest)
            destination = state.store.canonical_package_path(
                metadata.manifest.name, metadata.manifest.version
            )
            if destination.exists() and not reinstall:
                _verify_existing_install(destination, metadata.manifest, metadata.package_hash)
            elif destination.exists():
                dry_run.print_operation("reinstall-package", str(destination))
        except PackageInstallError:
            # Self-explanatory, and unwrapped by the real run too.
            raise
        except (ArchiveError, ValueError) as exc:
            raise PackageInstallError(f"cannot install package archive {archive}: {exc}") from exc
        dry_run.print_operation("install-package-archive", str(archive))
        installed = PackageInfo(destination, metadata.manifest, store=state.store)
    else:
        prepared: list[tuple[Path, Path]] = []

        def prepare_staging(metadata: ArchiveMetadata) -> Path:
            """Create staging beside the canonical destination once identity is verified."""

            _validate_managed_stdlib_install(
                metadata.manifest, store=state.store, source=None, editable=False
            )
            _validate_agm_compatibility(metadata.manifest)
            destination = state.store.canonical_package_path(
                metadata.manifest.name, metadata.manifest.version
            )
            fs.mkdir(destination.parent)
            staging = Path(mkdtemp(prefix=".agm-package-", dir=destination.parent))
            prepared.append((destination, staging))
            return staging

        try:
            # Verification, destination selection, and extraction share one
            # ZipFile instance, binding accepted data to the extracted tree.
            metadata = extract_archive(archive_path, prepare_staging)
            destination, staging = prepared[-1]
            package = PackageInfo(staging, metadata.manifest)
            validate_package_structure(package)
            destination_exists = destination.exists()
            if destination_exists and not reinstall:
                _verify_existing_install(destination, metadata.manifest, metadata.package_hash)
            try:
                _resolve_dependencies(package, state)
                validate_package(package, dependency_packages=state.resource_packages.values())
            except (DisciplineError, PackageInstallError, ValueError) as exc:
                raise PackageInstallError(
                    f"cannot install package archive {archive}: {exc}"
                ) from exc
            if not destination_exists:
                fs.mkdir(destination.parent)
                staging.replace(destination)
                _record_created_tree(state, destination)
            elif reinstall:
                previous = _publish_staged_refresh(staging, destination)
                if previous is None:
                    _record_created_tree(state, destination)
                else:
                    _record_replaced_tree(state, staging, destination, previous)
            installed = PackageInfo(destination, package.manifest, store=state.store)
            state.resource_packages[installed.manifest.name] = installed
        except PackageInstallError:
            raise
        except (ArchiveError, DisciplineError, RecordError, OSError, ValueError) as exc:
            raise PackageInstallError(
                f"cannot install package archive {archive}: {error_detail(exc)}"
            ) from exc
        finally:
            for _, staging in prepared:
                if staging.exists():
                    fs.rmtree(staging)

    try:
        if dry_run.enabled():
            _resolve_dependencies(installed, state)
            revalidated = verify_archive_discipline(
                archive_path,
                dependency_packages=state.resource_packages.values(),
            )
            if revalidated != metadata:
                raise PackageInstallError("the archive changed while it was being validated")
        _activate_package(installed, state, editable_root=None, shadow=shadow)
        return installed
    except (ArchiveError, DisciplineError, PackageInstallError, ValueError) as exc:
        raise PackageInstallError(f"cannot install package archive {archive}: {exc}") from exc


def _validate_agm_compatibility(manifest: PackageManifest, *, include_tests: bool = False) -> None:
    """Reject packages outside their ``std`` requirement's AgM release line.

    With *include_tests*, the requirement may be a test dependency.
    """
    requirement = manifest.required_dependencies(include_tests).get(STD_PACKAGE_NAME)
    if requirement is None:
        return
    unmet = unmet_std_requirement(requirement)
    if unmet is not None:
        raise PackageInstallError(f"package {manifest.name!r} {unmet}")


def _transaction_installed_packages(state: _InstallState) -> tuple[PackageInfo, ...]:
    """Return the store contents, scanned once per transaction.

    Only this transaction publishes trees while it holds the store lock, so
    the scan is reused until it does.
    """

    if state.installed is None:
        state.installed = installed_packages(state.store)
    return state.installed


def _record_created_tree(state: _InstallState, destination: Path) -> None:
    """Track a published tree for rollback and invalidate the cached store scan."""

    state.created.append(destination)
    state.installed = None


def _record_replaced_tree(
    state: _InstallState, staging: Path, destination: Path, previous: Path
) -> None:
    """Track a replacement until activation commits or the prior tree is restored."""

    state.replaced.append((staging, destination, previous))
    state.installed = None


def _cleanup_replaced_trees(state: _InstallState) -> None:
    """Discard replaced trees after activation commits."""

    for _, _, previous in state.replaced:
        try:
            fs.rmtree(previous)
        except OSError:
            continue


def _transaction_resolved_packages(state: _InstallState) -> tuple[PackageInfo, ...]:
    """Return the transaction's active package set, resolved once and cached.

    Reused by every activation-conflict and command-shadow check within one
    locked install transaction until its activation index or transient
    selections change.
    """

    if state.resolved_active is None:
        state.resolved_active = resolve_indexed_packages(
            state.store, state.index, transient_packages=state.transient_packages
        )
    return state.resolved_active


def _set_transaction_index(state: _InstallState, index: ActivationIndex) -> None:
    """Reassign the transaction's activation index, invalidating its resolved-package cache."""

    state.index = index
    state.resolved_active = None


def _deactivate_release_incompatible_packages(state: _InstallState) -> None:
    """Drop selections that cannot remain active after an AgM release-line change."""

    packages = _transaction_resolved_packages(state)
    deactivated = {
        package.manifest.name
        for package in packages
        if (requirement := package.manifest.dependencies.get(STD_PACKAGE_NAME)) is not None
        and unmet_std_requirement(requirement) is not None
    }
    while True:
        dependents = {
            package.manifest.name
            for package in packages
            if package.manifest.name not in deactivated
            and any(name in deactivated for name in package.manifest.dependencies)
        }
        if not dependents:
            break
        deactivated.update(dependents)
    if deactivated:
        _set_transaction_index(
            state,
            ActivationIndex(
                {
                    name: active
                    for name, active in state.index.packages.items()
                    if name not in deactivated
                }
            ),
        )


def _record_transient_package(state: _InstallState, name: str, package: PackageInfo) -> None:
    """Register a transient package selection, invalidating the resolved-package cache."""

    state.transient_packages[name] = package
    state.resolved_active = None


def _resolve_dependencies(
    package: PackageInfo, state: _InstallState, *, include_tests: bool = False
) -> None:
    # Resolving a package is idempotent within a transaction, so a shared
    # dependency reached again through another path needs no second traversal.
    # Without this a diamond-shaped graph would be walked exponentially.
    root = package.root.resolve()
    if root in state.installing:
        raise PackageInstallError(dependency_cycle(state.installing, root))
    if root in state.resolved:
        return
    state.installing[root] = package.manifest.name
    try:
        _resolve_dependency_requirements(package, package.manifest.dependencies, state)
        if include_tests:
            state.tested = package
            _resolve_dependency_requirements(package, package.manifest.test_dependencies, state)
            state.tested = None
    finally:
        del state.installing[root]
    state.resolved.add(root)


def _resolve_dependency_requirements(
    package: PackageInfo, requirements: Mapping[str, DependencySpec], state: _InstallState
) -> None:
    for name, requirement in requirements.items():
        # ``std`` is an AgM compatibility contract, already checked before
        # dependency resolution. It is not a package-store dependency.
        if is_std_package_name(name):
            continue
        tested = state.tested
        if tested is not None and met_by_tested_package(
            package, name, requirement, tested, PackageInstallError
        ):
            # Not installed again, but its dependents are validated against it.
            state.resource_packages.setdefault(name, tested)
            continue
        selected = _installed_satisfying(name, requirement, state)
        inherited = selected is not None and selected in state.inherited
        if selected is None and requirement.path is not None:
            selected = _install_directory(
                package.root / requirement.path, state=state, editable=False, shadow=False
            )
        if selected is None and requirement.url is not None and requirement.hash is not None:
            selected = _fetch_archive_install(
                name,
                str(requirement.version),
                url=requirement.url,
                expected_hash=requirement.hash,
                state=state,
            )
        if selected is None:
            raise PackageInstallError(
                unsatisfied_requirement(
                    package, name, requirement, stored=_transaction_installed_packages(state)
                )
            )
        _resolve_dependencies(selected, state)
        if selected.manifest.name != name or selected.manifest.version < requirement.version:
            raise PackageInstallError(
                unsatisfied_requirement(package, name, requirement, source=selected)
            )
        state.resource_packages.setdefault(name, selected)
        if inherited:
            continue
        current = state.index.packages.get(name)
        if current is not None and current.editable == selected.root:
            if canonical_package_identity(name, current.version) != canonical_package_identity(
                selected.manifest.name, selected.manifest.version
            ):
                packages = dict(state.index.packages)
                packages[name] = ActivePackage(
                    selected.manifest.version,
                    editable=current.editable,
                    shadow=current.shadow,
                    registration_order=current.registration_order,
                )
                _set_transaction_index(state, ActivationIndex(packages, state.index.commands))
            _record_transient_package(state, name, selected)
        elif (
            current is None
            or canonical_package_identity(name, current.version)
            != canonical_package_identity(selected.manifest.name, selected.manifest.version)
            or current.editable is not None
        ):
            _activate_package(selected, state, editable_root=None, shadow=False)
        else:
            _record_transient_package(state, name, selected)


def _activate_package(
    package: PackageInfo,
    state: _InstallState,
    *,
    editable_root: Path | None,
    shadow: bool,
) -> None:
    """Select a package, register its commands, and retain it for this install."""

    try:
        # ``shadow`` skips conflict resolution entirely, so the active set is
        # resolved only when needed.
        if not shadow:
            validate_package_command_conflicts(
                package.manifest, packages=_transaction_resolved_packages(state)
            )
        packages = dict(state.index.packages)
        packages[package.manifest.name] = ActivePackage(
            package.manifest.version,
            editable=editable_root,
            shadow=shadow,
            registration_order=_next_registration_order(state),
        )
        # Registering the commands can fail on its own, so the selection is
        # only adopted once the whole activation holds; the install then
        # reports the failure and rolls back the trees it created.
        merged = merge_package_commands(
            ActivationIndex(packages, state.index.commands), package.manifest, shadow=shadow
        )
    except PackageActivationError as exc:
        raise PackageInstallError(str(exc)) from exc
    _set_transaction_index(state, merged)
    _record_transient_package(state, package.manifest.name, package)


def _installed_satisfying(
    name: str, requirement: DependencySpec, state: _InstallState
) -> PackageInfo | None:
    # A dry run never publishes, so planned installs stand in for store
    # trees; they were already validated when they were planned.
    planned = (
        [
            package
            for package in state.transient_packages.values()
            if package.manifest.name == name and package.manifest.version >= requirement.version
        ]
        if dry_run.enabled()
        else []
    )
    active = state.index.packages.get(name)
    try:
        local = satisfying_installed_package(
            _transaction_installed_packages(state),
            name,
            requirement,
            active,
            extra_candidates=planned,
        )
    except ManifestError as exc:
        raise PackageInstallError(f"cannot load active editable package {name!r}: {exc}") from exc
    if local is not None:
        return local
    return satisfying_inherited(state.inherited, name, requirement, active)


def _fetch_archive_install(
    name: str, version: str, *, url: str, expected_hash: str, state: _InstallState
) -> PackageInfo:
    """Fetch a content-addressed archive and install it in the current transaction."""
    from agnette.packages.fetch import fetch_archive

    requirement = f"{name} >= {version}"
    if dry_run.enabled():
        dry_run.print_operation("fetch-package", url)
        raise PackageInstallError(
            f"a dry run downloads nothing, so it cannot check the dependency {requirement} "
            f"from {url}; install that package first"
        )
    scratch = state.store.root
    try:
        fs.mkdir(scratch)
    except OSError as exc:
        error = FetchError(f"fetch failed for {requirement} from {url}: {error_detail(exc)}")
        raise PackageInstallError(str(error)) from error
    try:
        return fetch_archive(
            requirement=requirement,
            url=url,
            expected_hash=expected_hash,
            handoff=lambda archive: _install_archive(archive, state=state, shadow=False),
            scratch_dir=scratch,
        )
    except (FetchError, PackageInstallError) as exc:
        raise PackageInstallError(str(exc)) from exc


def _verify_existing_install(root: Path, manifest: PackageManifest, package_hash: str) -> None:
    """Check an existing install matches *manifest*.

    RECORD is unsigned and lives inside the tree it describes, so verifying it only proves
    self-consistency; trust comes from comparing the content hash to *package_hash*.
    """
    try:
        installed = load_installed_manifest(root / "package.toml")
        if canonical_package_identity(
            installed.name, installed.version
        ) != canonical_package_identity(
            manifest.name, manifest.version
        ) or not manifests_equivalent(installed, manifest):
            raise _already_installed_error(manifest)
        entries = verify_record(root)
        if content_hash(entries) != package_hash:
            raise _already_installed_error(manifest)
    except (ManifestError, RecordError) as exc:
        raise PackageInstallError(
            f"installed package {manifest.name!r} version {manifest.version} failed its "
            f"integrity check: {exc}; use --reinstall to replace it"
        ) from exc


def _already_installed_error(manifest: PackageManifest) -> PackageInstallError:
    """Describe a store identity collision and how an explicit replacement is requested."""

    return PackageInstallError(
        f"package {manifest.name!r} version {manifest.version} is already installed "
        "with different contents; use --reinstall to replace it"
    )


def _open_install_state(
    store: PackageStore, *, inherited: tuple[PackageInfo, ...] = ()
) -> _InstallState:
    """Open an install transaction on *store*, setting aside selections whose tree is gone."""

    try:
        index = load_activation_index(store)
        missing = {
            name: active
            for name, active in index.packages.items()
            if missing_store_tree(store, name, active) is not None
        }
        present = ActivationIndex(
            {name: active for name, active in index.packages.items() if name not in missing},
            index.commands,
        )
        for name, active in present.packages.items():
            if active.editable is None:
                load_package_provenance(store, name, active.version)
        reconciled = reconcile_package_commands(store, present)
    except PackageActivationError as exc:
        raise PackageInstallError(str(exc)) from exc
    return _InstallState(store, index=reconciled, inherited=inherited, missing=missing)


def _require_missing_reselected(state: _InstallState) -> None:
    """Refuse to commit while a selection set aside for its missing tree is left out."""

    for name, active in state.missing.items():
        if name not in state.index.packages:
            raise PackageInstallError(str(missing_tree_error(state.store, name, active.version)))


def _next_registration_order(state: _InstallState) -> int:
    """Allocate after active and retained immutable registration provenance.

    Sidecars are only rewritten when the transaction publishes, so the
    retained high-water mark is read once and reused for every activation.
    """

    if state.retained_registration_order is None:
        retained = 0
        for package in _transaction_installed_packages(state):
            provenance = load_package_provenance(
                state.store,
                package.manifest.name,
                package.manifest.version,
            )
            if provenance is not None:
                retained = max(retained, provenance.registration_order)
        state.retained_registration_order = retained
    active = max(
        (package.registration_order for package in state.index.packages.values()), default=0
    )
    return max(active, state.retained_registration_order) + 1


def _commit_install_activation(
    state: _InstallState, package: PackageInfo, *, report_shadows: bool
) -> tuple[CommandShadow, ...]:
    """Compute install diagnostics from one locked plan, sync Python requirements, publish it."""

    # A real install has already published its trees, so activation is
    # (re)validated straight from the store; only a dry run stands its
    # transient plan in for the store, matching the cached resolution below.
    _require_missing_reselected(state)
    transient_packages = state.transient_packages if dry_run.enabled() else None
    prepare_packages = _transaction_resolved_packages(state) if dry_run.enabled() else None
    try:
        reconciled = _prepare_activation(
            state.store,
            state.index,
            transient_packages=transient_packages,
            packages=prepare_packages,
            inherited=state.inherited,
        )
        command_shadows = (
            command_shadow_diagnostics(
                reconciled,
                packages=_transaction_resolved_packages(state),
                inherited=state.inherited,
            ).get(package.manifest.name, ())
            if report_shadows or state.inherited
            else ()
        )
        # Reconciling never changes the selection, so the resolved set is reconciled's.
        with _python_requirements(state.store, _transaction_resolved_packages(state)):
            _publish_activation(state.store, reconciled)
        return command_shadows
    except PackageActivationError as exc:
        raise PackageInstallError(str(exc)) from exc


def _commit_activation(
    store: PackageStore, index: ActivationIndex, *, inherited: tuple[PackageInfo, ...] = ()
) -> ActivationIndex:
    """Validate and atomically publish a complete activation selection.

    A project store's Python overlay is rebuilt around the publication.
    """

    try:
        resolved = resolve_indexed_packages(store, index)
        reconciled = _prepare_activation(
            store, index, transient_packages=None, packages=resolved, inherited=inherited
        )
        with (
            _python_requirements(store, resolved)
            if store.scope is StoreScope.PROJECT
            else nullcontext()
        ):
            _publish_activation(store, reconciled)
        return reconciled
    except PackageActivationError as exc:
        raise PackageInstallError(str(exc)) from exc


def _prepare_activation(
    store: PackageStore,
    index: ActivationIndex,
    *,
    transient_packages: Mapping[str, PackageInfo] | None,
    packages: tuple[PackageInfo, ...] | None = None,
    inherited: tuple[PackageInfo, ...] = (),
) -> ActivationIndex:
    """Return the validated activation snapshot that is ready for publication.

    ``inherited`` is the selection beneath a project store that completes the
    requirement checks.

    ``packages`` lets a caller that already resolved and verified *index*'s
    active package set under the same ``transient_packages`` reuse it.
    Reconciling commands and assigning registration orders never change
    which packages are selected, so the same resolution also validates the
    reconciled snapshot below without a second resolve.
    """

    resolved = (
        packages
        if packages is not None
        else resolve_indexed_packages(store, index, transient_packages=transient_packages)
    )
    reconciled = _assign_missing_registration_orders(
        reconcile_package_commands(
            store,
            index,
            transient_packages=transient_packages,
            packages=resolved,
        )
    )
    validate_activation_index(reconciled, packages=resolved, inherited=inherited)
    return reconciled


def _publish_activation(store: PackageStore, index: ActivationIndex) -> None:
    """Atomically publish one already validated activation snapshot."""

    provenance = _snapshot_package_provenance(store, index)
    try:
        for name, active in index.packages.items():
            if active.editable is None:
                write_package_provenance(store, name, active)
        write_activation_index(store, index)
    except PackageActivationError:
        _restore_package_provenance(provenance)
        raise


def _snapshot_package_provenance(
    store: PackageStore, index: ActivationIndex
) -> dict[Path, bytes | None]:
    """Capture immutable-package sidecars before publishing an activation."""

    try:
        return {
            path: path.read_bytes() if path.exists() else None
            for name, active in index.packages.items()
            if active.editable is None
            for path in (checked_provenance_path(store, name, active.version),)
        }
    except OSError as exc:
        raise PackageActivationError(
            f"cannot read package provenance: {error_detail(exc)}"
        ) from exc


def _restore_package_provenance(provenance: Mapping[Path, bytes | None]) -> None:
    """Restore sidecars changed by an activation that could not be published."""

    try:
        for path, content in provenance.items():
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
    except OSError as exc:
        raise PackageActivationError(
            f"cannot restore package provenance: {error_detail(exc)}"
        ) from exc


def _assign_missing_registration_orders(index: ActivationIndex) -> ActivationIndex:
    """Assign unique durable priorities to selections with no registration order."""

    next_order = max((active.registration_order for active in index.packages.values()), default=0)
    packages: dict[str, ActivePackage] = {}
    for name, active in sorted(index.packages.items()):
        if active.registration_order == 0:
            next_order += 1
            packages[name] = ActivePackage(
                active.version,
                editable=active.editable,
                shadow=active.shadow,
                registration_order=next_order,
            )
        else:
            packages[name] = active
    return ActivationIndex(packages, dict(index.commands))


def _rollback_created_trees(state: _InstallState) -> None:
    """Restore sidecars and replaced trees; discard trees created by a failed install."""

    if dry_run.enabled():
        return
    for staging, destination, previous in reversed(state.replaced):
        _rollback_managed_refresh(destination, staging, previous)
        fs.rmtree(staging)
    for root in reversed(state.created):
        fs.rmtree(root)
    _restore_package_provenance(state.source_digests)


def _finish_uninstall(
    store: PackageStore,
    name: str,
    tombstone: Path,
    *,
    version: semver.Version | None = None,
) -> str | None:
    """Finish cleanup of a hidden immutable tree, including after an interrupted attempt.

    Return a warning when it held files the package does not record, which are moved aside.
    """

    if tombstone.is_symlink() or not tombstone.is_dir():
        raise PackageInstallError(
            f"cannot remove package {name!r}: {tombstone}, left by an interrupted uninstall, "
            "is not a plain directory"
        )
    if version is None and (tombstone / "package.toml").is_file():
        try:
            manifest = load_installed_manifest(tombstone / "package.toml")
        except ManifestError as exc:
            raise PackageInstallError(f"cannot remove package {name!r}: {exc}") from exc
        version = manifest.version
    if version is not None:
        _remove_package_provenance(store, name, version)
    try:
        entries = read_record(tombstone) if (tombstone / RECORD_NAME).exists() else ()
        kept = _remove_recorded_tree(tombstone, entries)
    except (OSError, RecordError) as exc:
        raise PackageInstallError(f"cannot remove package {name!r}: {error_detail(exc)}") from exc
    if kept is None:
        return None
    return f"files that are not part of package {name!r} were kept in {display_path(kept)}"


def _remove_package_provenance(store: PackageStore, name: str, version: semver.Version) -> None:
    """Remove one immutable package's activation, source-manifest and signature sidecars."""

    try:
        fs.unlink(checked_provenance_path(store, name, version), missing_ok=True)
        fs.unlink(store.source_manifest_digest_path(name, version), missing_ok=True)
        fs.unlink(store.shipped_signature_path(name, version), missing_ok=True)
    except (OSError, PackageActivationError, ValueError) as exc:
        raise PackageInstallError(
            f"cannot remove package provenance for {name!r}: {error_detail(exc)}"
        ) from exc


def _read_removable_record(root: Path) -> tuple[RecordEntry, ...]:
    """Read *root*'s record, rejecting a tree with a file its removal would not cover."""

    entries = read_record(root)
    unrecorded = _unrecorded_files(root, entries)
    if unrecorded:
        names = ", ".join(path.relative_to(root).as_posix() for path in unrecorded)
        raise RecordError(
            f"{display_path(root)} holds files that are not part of the package: {names}; "
            "move or delete them first"
        )
    return entries


def _unrecorded_files(root: Path, entries: tuple[RecordEntry, ...]) -> list[Path]:
    """Return the files below *root* that are neither recorded nor cache or VCS residue."""

    recorded = {RECORD_NAME, *(entry.path for entry in entries)}
    return [
        path
        for path in sorted(fs.rglob(root, "*"))
        if (path.is_symlink() or not path.is_dir())
        and (relative := path.relative_to(root).as_posix()) not in recorded
        and not is_cache_or_vcs_path(relative)
    ]


def _remove_recorded_tree(root: Path, entries: tuple[RecordEntry, ...]) -> Path | None:
    """Idempotently remove a verified or partially removed immutable tree.

    Files it does not record are moved, with their directories, to the returned sibling.
    """

    unrecorded = _unrecorded_files(root, entries)
    for entry in entries:
        fs.unlink(root / entry.path, missing_ok=True)
    fs.unlink(root / RECORD_NAME, missing_ok=True)
    _remove_cache_residue(root)
    needed = {parent for path in unrecorded for parent in path.parents}
    directories = (path for path in fs.rglob(root, "*") if path.is_dir() and not path.is_symlink())
    for directory in sorted({root, *directories} - needed, reverse=True):
        fs.rmdir(directory)
    if not unrecorded:
        return None
    if dry_run.enabled():
        return root
    return root.replace(mkdtemp(prefix=".kept-", dir=root.parent))


def _remove_cache_residue(root: Path) -> None:
    """Remove tool-cache and VCS residue a package never records.

    A ``RECORD`` describes exactly the files an install created, so removal
    would otherwise strand a tree that acquired unrecorded content while it was
    installed. Only content no package distributes is cleared here.
    """

    for path in fs.rglob(root, "*"):
        if not is_cache_or_vcs_path(path.relative_to(root).as_posix()):
            continue
        if path.is_dir() and not path.is_symlink():
            fs.rmtree(path)
        else:
            fs.unlink(path, missing_ok=True)
