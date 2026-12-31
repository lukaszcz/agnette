"""Non-mutating package dependency satisfiability checks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from agnette.packages.activation import (
    ActivationIndex,
    PackageActivationError,
    inherited_selection,
    load_activation_index,
)
from agnette.packages.discipline import DisciplineError, validate_package_structure
from agnette.packages.install import PackageInstallError, installed_packages
from agnette.packages.manifest import DependencySpec, ManifestError
from agnette.packages.model import PackageInfo, is_std_package_name, unmet_std_requirement
from agnette.packages.store import (
    PackageStore,
    StoreLayers,
    dependency_cycle,
    met_by_tested_package,
    satisfying_inherited,
    satisfying_installed_package,
    unsatisfied_requirement,
)


class DependencyError(ValueError):
    """Raised when a package's declared dependencies cannot be satisfied."""


@dataclass(slots=True)
class _CheckState:
    store: PackageStore
    inherited: tuple[PackageInfo, ...] = ()
    # The package under test while its test dependencies are checked.
    tested: PackageInfo | None = None
    # Names by root of the packages being checked, outermost first.
    checking: dict[Path, str] = field(default_factory=dict)
    checked: set[Path] = field(default_factory=set)
    resolved: dict[str, PackageInfo] = field(default_factory=dict)
    installed: tuple[PackageInfo, ...] | None = None
    index: ActivationIndex | None = None


def validate_dependencies(
    layers: StoreLayers, package: PackageInfo, *, include_tests: bool = False
) -> tuple[PackageInfo, ...]:
    """Ensure every requirement has a usable store, path, or URL source.

    A requirement the target store does not satisfy may be satisfied by the
    inherited selection (*layers*: see :class:`~agnette.packages.store.StoreLayers`).

    Stored and previously selected versions take precedence, matching
    installation's highest-satisfying-version resolution. When no selected version satisfies a
    requirement, a local path source is recursively checked. A URL with its
    required digest is a satisfiable
    deferred source; validation never fetches it.

    With *include_tests*, *package*'s own test dependencies are required too,
    but never those of the packages it depends on; a requirement on *package*
    reached through them is met by *package* itself. Returns the packages that
    satisfy the requirements, sorted by name; raises :class:`DependencyError`.
    """

    try:
        inherited = inherited_selection(layers)
    except PackageActivationError as exc:
        raise DependencyError(str(exc)) from exc
    state = _CheckState(layers.stores[0], inherited)
    _validate_package_dependencies(package, state, include_tests=include_tests)
    return tuple(state.resolved[name] for name in sorted(state.resolved))


def _validate_package_dependencies(
    package: PackageInfo, state: _CheckState, *, include_tests: bool = False
) -> None:
    # A package reached again through a second path resolves identically, so
    # revisiting it would only re-walk its subtree exponentially.
    root = package.root.resolve()
    if root in state.checking:
        raise DependencyError(dependency_cycle(state.checking, root))
    if root in state.checked:
        return
    state.checking[root] = package.manifest.name
    try:
        _validate_requirements(package, package.manifest.dependencies, state)
        if include_tests:
            state.tested = package
            _validate_requirements(package, package.manifest.test_dependencies, state)
            state.tested = None
    finally:
        del state.checking[root]
    state.checked.add(root)


def _validate_requirements(
    package: PackageInfo, requirements: Mapping[str, DependencySpec], state: _CheckState
) -> None:
    for name, requirement in requirements.items():
        # The standard library is supplied by a compatible running AgM
        # release rather than the package store.
        if is_std_package_name(name):
            unmet = unmet_std_requirement(requirement)
            if unmet is not None:
                raise DependencyError(f"package {package.manifest.name!r} {unmet}")
            continue
        if met_by_tested_package(package, name, requirement, state.tested, DependencyError):
            continue
        selected = _selected_satisfying(name, requirement, state)
        if selected is not None:
            _validate_package_dependencies(selected, state)
        if selected is None and requirement.path is not None:
            selected = _path_package(package, name, requirement, state)
        if selected is None and requirement.url is not None:
            continue
        if selected is None:
            raise DependencyError(
                unsatisfied_requirement(
                    package, name, requirement, stored=_cached_installed_packages(state)
                )
            )
        state.resolved[selected.manifest.name] = selected


def _cached_installed_packages(state: _CheckState) -> tuple[PackageInfo, ...]:
    """Return the store contents, scanned once per dependency check."""

    if state.installed is None:
        state.installed = installed_packages(state.store)
    return state.installed


def _cached_activation_index(state: _CheckState) -> ActivationIndex:
    """Return the activation index, loaded once per dependency check."""

    if state.index is None:
        state.index = load_activation_index(state.store)
    return state.index


def _selected_satisfying(
    name: str, requirement: DependencySpec, state: _CheckState
) -> PackageInfo | None:
    # A name already resolved in this walk stays a candidate: it may have come
    # from a path source that is not in the store, and a diamond must select
    # one package per name across every route to it.
    previously_selected = state.resolved.get(name)
    extra = () if previously_selected is None else (previously_selected,)
    try:
        installed = _cached_installed_packages(state)
        active = _cached_activation_index(state).packages.get(name)
        local = satisfying_installed_package(
            installed, name, requirement, active, extra_candidates=extra
        )
    except (ManifestError, PackageActivationError, PackageInstallError) as exc:
        raise DependencyError(str(exc)) from exc
    if local is not None:
        return local
    return satisfying_inherited(state.inherited, name, requirement, active)


def _path_package(
    requirer: PackageInfo, name: str, requirement: DependencySpec, state: _CheckState
) -> PackageInfo:
    """Load and check the package at *requirer*'s declared path source for *name*."""

    assert requirement.path is not None
    root = requirer.root / requirement.path
    subject = f"path dependency {name!r} of package {requirer.manifest.name!r}"
    if root.is_symlink():
        raise DependencyError(
            f"cannot use {subject}: {root} is a symbolic link; use the directory it points to"
        )
    try:
        # A path source is live source, satisfied on identity and structure.
        selected = PackageInfo.live_source(root.resolve())
        validate_package_structure(selected)
    except (DisciplineError, ManifestError) as exc:
        raise DependencyError(f"cannot validate {subject}: {exc}") from exc
    if selected.manifest.name != name or selected.manifest.version < requirement.version:
        raise DependencyError(unsatisfied_requirement(requirer, name, requirement, source=selected))
    _validate_package_dependencies(selected, state)
    return selected
