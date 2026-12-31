"""Filesystem and command discipline for package directories and archives."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, TypeVar

from agnette import stdlib_locator
from agnette.agl.attributes import TEST_ATTRIBUTE
from agnette.agl.diagnostics import AglError, Diagnostic, format_diagnostic_location
from agnette.agl.ir.static_keys import (
    FunctionParamKey,
    StaticBindingKey,
    host_param_label,
    static_binding_key,
)
from agnette.agl.modules.ids import ModuleId
from agnette.agl.modules.loader import ModuleGraph, build_repl_graph
from agnette.agl.modules.roots import RootSet
from agnette.agl.parser.parser import parse_program_seeded
from agnette.agl.recursion import frontend_recursion_boundary
from agnette.agl.scope import (
    BuiltinKind,
    ModuleResolution,
    recognize_program_registration,
    resolve_program,
)
from agnette.agl.syntax.module_constants import ModuleConstants
from agnette.agl.syntax.nodes import (
    Call,
    FuncDef,
    ImportDecl,
    Program,
    scope_names,
    static_function_items,
)
from agnette.agl.syntax.resources import ResourceError, resolve_resource, resource_path
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.syntax.types import UnitT
from agnette.agl.syntax.visitor import walk
from agnette.agl.zones import NAME_ADDRESSABLE_ZONES
from agnette.command_catalog import RESERVED_CONFIG_SECTION_NAMES, invalid_command_path
from agnette.config.claims import display_table_path
from agnette.config.qualified_keys import full_spelling_collision, param_spellings_for
from agnette.core import fs
from agnette.core.path import display_path
from agnette.core.toml import TomlDict, toml_value_text
from agnette.host_params.projection import decode_engine_config_value
from agnette.packages.command_registry import (
    ProgramTarget,
    command_registry,
    split_command_address,
    unsplit_address_reason,
)
from agnette.packages.distribution import MANIFEST_NAME, distribution_files, normalized_manifest
from agnette.packages.errors import DisciplineError as DisciplineError
from agnette.packages.errors import error_detail, with_known_names
from agnette.packages.layout import MODULE_TREE_DIRNAME, TEST_TREE_DIRNAME
from agnette.packages.manifest import (
    PackageManifest,
    describe_unknown_fields,
    distribution_manifest,
    expanded_commands,
    program_reference,
    registered_command_paths,
    split_program_reference,
)
from agnette.packages.model import ModuleTree, PackageInfo, is_std_package_name
from agnette.packages.walk import iter_module_files
from agnette.util.graph import reachable_from, reachable_nodes
from agnette.util.ident import is_identifier
from agnette.util.text import normalize_newlines

if TYPE_CHECKING:
    from agnette.agl.ir.contracts import ParamDecoder

T = TypeVar("T")
_ModuleResolutions = Mapping[ModuleId, ModuleResolution]


def located(exc: AglError) -> str:
    """Render *exc*'s diagnostics as ``path:line:col: message``, notes indented beneath."""

    return _render(exc.diagnostics())


def _render(diagnostics: Iterable[Diagnostic]) -> str:
    """Render *diagnostics* as :func:`located` does."""

    lines: list[str] = []
    for diagnostic in diagnostics:
        location = format_diagnostic_location(diagnostic, source_name=None)
        lines.append(": ".join(filter(None, (location, diagnostic.message))))
        lines.extend(
            f"  {format_diagnostic_location(note, source_name=None)}: note: {note.message}"
            for note in diagnostic.related
        )
    return "\n".join(lines)


def _source_site(module_path: object, span: SourceSpan) -> str:
    """Render the location of *span* in the module at *module_path*."""

    return f"{display_path(Path(str(module_path)))}:{span.start_line}:{span.start_col}"


@dataclass(frozen=True, slots=True)
class PackageResolution:
    """One name resolution of a package's modules, reusable by later checks.

    Validating what a package *ships* needs the same names as validating the
    tree it ships from, so the resolution is handed on rather than recomputed:
    a distribution is that tree minus excluded files, and no module in it is
    ever loaded or resolved twice. ``modules`` are the module tree's, and
    ``test_modules`` the test tree's, empty unless tests were validated.
    ``all_resolutions`` covers every module the graph reached — package,
    dependencies, and ``std``; ``resolutions`` is its restriction to ``modules``.
    """

    package: PackageInfo
    modules: Mapping[ModuleId, Path] = field(default_factory=dict)
    test_modules: Mapping[ModuleId, Path] = field(default_factory=dict)
    all_resolutions: _ModuleResolutions = field(default_factory=dict)
    adjacency: Mapping[ModuleId, tuple[ModuleId, ...]] = field(default_factory=dict)
    # Source-authored edges only: a program's closure, as at run time.
    source_adjacency: Mapping[ModuleId, tuple[ModuleId, ...]] = field(default_factory=dict)
    digests: Mapping[ModuleId, str] = field(default_factory=dict)

    @property
    def resolutions(self) -> _ModuleResolutions:
        """This package's own module resolutions, restricted from ``all_resolutions``."""
        return {module_id: self.all_resolutions[module_id] for module_id in self.modules}

    @property
    def shipped_resolutions(self) -> _ModuleResolutions:
        """Resolutions of ``modules`` and everything they import, without what only tests reach."""
        closure = reachable_from(self.modules, lambda module_id: self.adjacency.get(module_id, ()))
        return {module_id: self.all_resolutions[module_id] for module_id in closure}


def validate_package(
    package: PackageInfo,
    *,
    dependency_packages: Iterable[PackageInfo] = (),
    include_tests: bool = False,
) -> PackageResolution:
    """Validate a package's module tree, commands, imports, resources, and references.

    With *include_tests*, its test modules are loaded with the rest, so
    *dependency_packages* must cover its test dependencies too. A package that
    has test modules is also type-checked and match-compiled. Commands, ``[config]``, and
    ``@inherit`` are validated against the module tree alone.

    The resolution it performed is returned so a caller that goes on to check
    this package's distribution reuses it. Raises :class:`DisciplineError`.
    """

    _validate_manifest_schema(package)
    modules = validate_package_structure(package)
    test_modules = package_test_files(package) if include_tests else {}
    dependencies = tuple(dependency_packages)
    resolution = _resolve_package_modules(
        package, modules, test_modules=test_modules, dependency_packages=dependencies
    )
    _validate_inherit_addresses(resolution, modules, dependency_packages=dependencies)

    def exists(relative: str) -> bool:
        return _resource_exists(package.root, relative)

    _validate_resolved_package(package.manifest, modules, resolution, exists=exists)
    _validate_test_modules(resolution, exists=exists)
    return resolution


def _validate_resolved_package(
    manifest: PackageManifest,
    modules: Mapping[ModuleId, object],
    resolution: PackageResolution,
    *,
    exists: Callable[[str], bool],
) -> None:
    """Validate a resolved package's tests, commands, manifest config, and resources."""
    _validate_no_tests(modules, resolution.resolutions)
    _validate_command_programs(manifest, resolution.resolutions)
    _validate_program_param_spellings(manifest, resolution)
    _validate_manifest_config(manifest, resolution)
    _validate_resources(modules, resolution.resolutions, exists=exists)


def _validate_test_modules(resolution: PackageResolution, *, exists: Callable[[str], bool]) -> None:
    """Validate the resources of test modules and that they register no command."""

    for module_id, path in resolution.test_modules.items():
        module = resolution.all_resolutions[module_id]
        constants = ModuleConstants(module.program)
        for function in _program_declarations(module).values():
            if recognize_program_registration(function, constants).command is not None:
                raise DisciplineError(
                    f"{_source_site(path, function.span)}: a test module cannot register "
                    "a command, as tests are not distributed"
                )
    _validate_resources(resolution.test_modules, resolution.all_resolutions, exists=exists)


def _validate_no_tests(modules: Mapping[ModuleId, object], resolutions: _ModuleResolutions) -> None:
    """Reject a ``@test`` function in the module tree, which ships with the package."""
    for module_id, resolution in resolutions.items():
        for function in resolution.test_functions():
            raise DisciplineError(
                f"{_source_site(modules[module_id], function.span)}: "
                f"'@{TEST_ATTRIBUTE}' is not allowed under {MODULE_TREE_DIRNAME}/; "
                f"move the test to a module in {TEST_TREE_DIRNAME}/"
            )


def validate_package_distribution(resolution: PackageResolution) -> None:
    """Validate the filtered distribution produced by a directory package."""

    files = dict(distribution_files(resolution.package.root))
    validate_distribution_view(
        resolution,
        distribution_manifest(resolution.package.manifest),
        distribution_paths=(MANIFEST_NAME, *files),
    )


def validate_staged_distribution(resolution: PackageResolution, staged: PackageInfo) -> None:
    """Validate a staged distribution against the source resolution it came from.

    Staging copies a validated source tree, so what has to be established is
    that the copy is of what was validated rather than of a tree that changed
    underneath it — a content question, answered by comparing digests, not by
    resolving the same modules again.
    """

    files = [path.relative_to(staged.root).as_posix() for path in staged.root.rglob("*")]
    validate_distribution_view(resolution, staged.manifest, distribution_paths=files)
    for module_id, digest in resolution.digests.items():
        # Addressed by the place staging copied it to, not by the staged
        # manifest's own name, which the copy may disagree about.
        relative = resolution.modules[module_id].relative_to(resolution.package.root)
        staged_path = staged.root / relative
        if not staged_path.is_file():
            continue
        if _digest(normalize_newlines(fs.read_text(staged_path))) != digest:
            raise DisciplineError(
                f"package module {resolution.modules[module_id]} changed while the package was "
                "being installed; install it again"
            )


_DISTRIBUTION_FILTER = "hidden files, caches and files .gitignore ignores are left out"


def validate_distribution_view(
    resolution: PackageResolution,
    manifest: PackageManifest,
    *,
    distribution_paths: Iterable[str],
) -> None:
    """Validate what a package ships against the resolution of the tree it ships from.

    Every module a distribution keeps is one *resolution* already covers, so
    nothing here parses or resolves. What the exclusion filter can break is
    what is checked: the module tree must survive it, a retained module may not
    import an excluded one, a referenced resource must ship, and the manifest
    the distribution carries must name programs that ship.
    """

    validate_unreserved_package_name(manifest.name)
    _validate_command_paths(manifest)
    paths = frozenset(distribution_paths)
    module_root = MODULE_TREE_DIRNAME + "/"
    if not any(path.startswith(module_root) for path in paths):
        raise DisciplineError(
            f"package {manifest.name!r} ships no file under its module tree {module_root}, "
            f"as {_DISTRIBUTION_FILTER}"
        )
    root = resolution.package.root
    retained = {
        module_id: path
        for module_id, path in resolution.modules.items()
        if path.relative_to(root).as_posix() in paths
    }
    uses = [
        *(
            (target, f"imported by {display_path(path)}")
            for module_id, path in retained.items()
            for target in resolution.adjacency.get(module_id, ())
        ),
        *(
            (ModuleId(split_program_reference(command.program)[0]), f"of command {name!r}")
            for name, command in manifest.commands.items()
            if command.program is not None
        ),
    ]
    for target, use in uses:
        if target in resolution.modules and target not in retained:
            raise DisciplineError(
                f"module {display_path(resolution.modules[target])} {use} is not in the package "
                f"distribution, as {_DISTRIBUTION_FILTER}"
            )
    _validate_command_programs(
        manifest, {module_id: resolution.resolutions[module_id] for module_id in retained}
    )
    _validate_resources(
        retained,
        resolution.resolutions,
        exists=lambda relative: _archive_resource_exists(relative, paths),
        lacking=f"is not in the package distribution, as {_DISTRIBUTION_FILTER}",
    )


def _validate_manifest_schema(package: PackageInfo) -> None:
    """Reject manifest keys the schema does not define.

    Loading tolerates them so that a store AgM itself baked stays readable
    across builds; a package presented for validation — checked, installed, or
    packaged — is held to the schema here, where a typo is still the author's
    to fix and refusing it strands nothing.
    """

    unknown = package.manifest.unknown_fields
    if unknown:
        shown = display_path(package.root / MANIFEST_NAME)
        raise DisciplineError(
            f"invalid package manifest {shown}: {describe_unknown_fields(unknown)}"
        )


def validate_package_structure(package: PackageInfo) -> dict[ModuleId, Path]:
    """Run the manifest and module-tree checks that read no module source."""

    validate_unreserved_package_name(package.manifest.name)
    _validate_command_paths(package.manifest)
    modules = package_module_files(package)
    tests_directory = package.module_root / TEST_TREE_DIRNAME
    _validate_no_tests_in_module_tree(
        package.manifest.name,
        present=fs.is_dir(tests_directory) or fs.is_file(tests_directory.with_suffix(".agl")),
    )
    return modules


def _validate_no_tests_in_module_tree(name: str, *, present: bool) -> None:
    """Reject a package whose module tree has a ``tests`` directory or module."""

    if present:
        raise DisciplineError(
            f"package {name!r} has {MODULE_TREE_DIRNAME}/{TEST_TREE_DIRNAME}; "
            f"test modules belong in {TEST_TREE_DIRNAME}/, beside {MODULE_TREE_DIRNAME}/"
        )


def _resolve_package_modules(
    package: PackageInfo,
    modules: Mapping[ModuleId, Path],
    *,
    test_modules: Mapping[ModuleId, Path],
    dependency_packages: tuple[PackageInfo, ...],
) -> PackageResolution:
    """Load and name-resolve a package under runtime package-visibility rules.

    A synthetic entry with a wildcard import per non-empty tree pulls all the
    modules into one graph, so every module is parsed exactly once and later
    checks read the compiler's own name resolution instead of re-deriving it.
    With test modules, that graph is statically checked too.
    """

    name = package.manifest.name
    prefixes: list[tuple[str, ...]] = [(name,)] if modules else []
    if test_modules:
        prefixes.append((name, TEST_TREE_DIRNAME))
    if not prefixes:
        return PackageResolution(package)
    entry, next_id = _graph_entry(prefixes, wildcard=True)
    graph, resolved = _load_resolved(
        package,
        dependency_packages,
        entry,
        next_id,
        subject=f"package {name!r}",
        check=bool(test_modules),
    )
    return PackageResolution(
        package,
        modules=dict(modules),
        test_modules=dict(test_modules),
        all_resolutions=resolved,
        adjacency=dict(graph.adjacency),
        source_adjacency=dict(graph.source_adjacency),
        digests={module_id: _digest(graph.modules[module_id].source_text) for module_id in modules},
    )


def _load_resolved(
    package: PackageInfo,
    dependency_packages: tuple[PackageInfo, ...],
    entry: Program,
    next_id: int,
    *,
    subject: str,
    check: bool = False,
) -> tuple[ModuleGraph, dict[ModuleId, ModuleResolution]]:
    """Load and name-resolve *entry*'s graph with *package* and its dependencies mounted.

    With *check*, the graph is type-checked and match-compiled as well. A
    failure is reported as one resolving, or checking, *subject*.
    """

    stdlib_root = (
        package.root
        if is_std_package_name(package.manifest.name)
        else stdlib_locator.shipped_stdlib_root().resolve()
    )
    roots = RootSet(
        roots=frozenset(),
        packages=(package, *dependency_packages),
        stdlib_roots=frozenset({stdlib_root}),
    )
    try:
        with frontend_recursion_boundary():
            graph, _next_id, _loaded = build_repl_graph(
                entry,
                next_id,
                path=None,
                cached={},
                roots=roots,
                source_text="",
            )
            resolved = resolve_program(graph)
    except AglError as exc:
        raise DisciplineError(f"cannot resolve {subject}: {located(exc)}") from exc
    if check:
        from agnette.agl.pipeline import check_resolved_statically

        diagnostics = check_resolved_statically(resolved)
        if diagnostics:
            raise DisciplineError(f"cannot check {subject}: {_render(diagnostics)}")
    return graph, {
        module_id: resolved_module.resolved
        for module_id, resolved_module in resolved.modules.items()
    }


def _digest(source_text: str) -> str:
    """Digest one module's normalized source, the form the loader resolved."""

    return hashlib.sha256(source_text.encode()).hexdigest()


def _graph_entry(module_paths: Sequence[tuple[str, ...]], *, wildcard: bool) -> tuple[Program, int]:
    """Build a synthetic entry importing each of *module_paths*, without reparsing the paths.

    A wildcard import is unaliased; a single-module one takes its own alias, so
    modules sharing a last segment do not clash.
    """

    source = "".join(
        "import package_root/*\n" if wildcard else f"import package_root/m as m{n}\n"
        for n in range(len(module_paths))
    )
    program, next_id = parse_program_seeded(source, start_id=0)
    declarations = [item for item in program.body.items if isinstance(item, ImportDecl)]
    imports = tuple(
        replace(declaration, module_path=module_path)
        for declaration, module_path in zip(declarations, module_paths, strict=True)
    )
    return replace(program, body=replace(program.body, items=imports)), next_id


def validate_archive_package(
    manifest: PackageManifest,
    *,
    archive_paths: Iterable[str],
    read_module: Callable[[str], str],
    dependency_packages: Iterable[PackageInfo] = (),
) -> None:
    """Validate archived module content against its resolved dependencies."""

    validate_unreserved_package_name(manifest.name)
    _validate_command_paths(manifest)
    dependencies = tuple(dependency_packages)
    paths = tuple(archive_paths)
    module_root = MODULE_TREE_DIRNAME + "/"
    if not any(path.startswith(module_root) for path in paths):
        raise DisciplineError(
            f"package {manifest.name!r} ships no file under its module tree {MODULE_TREE_DIRNAME!r}"
        )
    tests_directory = module_root + TEST_TREE_DIRNAME
    _validate_no_tests_in_module_tree(
        manifest.name,
        present=any(
            path == f"{tests_directory}.agl" or path.startswith(f"{tests_directory}/")
            for path in paths
        ),
    )
    modules: dict[ModuleId, str] = {}
    for path in paths:
        if not path.startswith(module_root) or not path.endswith(".agl"):
            continue
        relative = PurePosixPath(path.removeprefix(module_root)).with_suffix("").as_posix()
        modules[_package_module_id(manifest.name, relative)] = path
    available_dependencies = {dependency.manifest.name for dependency in dependencies}
    if all(
        is_std_package_name(name) or name in available_dependencies
        for name in manifest.dependencies
    ):
        _validate_archive_content(
            manifest,
            modules,
            archive_paths=frozenset(paths),
            read_module=read_module,
            dependency_packages=dependencies,
        )


def _validate_archive_content(
    manifest: PackageManifest,
    modules: Mapping[ModuleId, str],
    *,
    archive_paths: frozenset[str],
    read_module: Callable[[str], str],
    dependency_packages: tuple[PackageInfo, ...],
) -> None:
    """Materialize the archived manifest and modules to validate them as a package tree."""

    try:
        with TemporaryDirectory(prefix="agm-package-check-") as temporary:
            package = PackageInfo(Path(temporary), manifest)
            (package.root / MANIFEST_NAME).write_bytes(normalized_manifest(manifest))
            materialized: dict[ModuleId, Path] = {}
            for module_id, archive_path in modules.items():
                module_path = package.root / PurePosixPath(archive_path)
                module_path.parent.mkdir(parents=True, exist_ok=True)
                module_path.write_text(read_module(archive_path), encoding="utf-8")
                companion_path = str(PurePosixPath(archive_path).with_suffix(".py"))
                if companion_path in archive_paths:
                    module_path.with_suffix(".py").write_text("", encoding="utf-8")
                materialized[module_id] = module_path
            resolution = _resolve_package_modules(
                package, materialized, test_modules={}, dependency_packages=dependency_packages
            )
            _validate_inherit_addresses(
                resolution, modules, dependency_packages=dependency_packages
            )
            _validate_resolved_package(
                manifest,
                modules,
                resolution,
                exists=lambda relative: _archive_resource_exists(relative, archive_paths),
            )
    except (OSError, UnicodeDecodeError) as exc:
        raise DisciplineError(
            f"cannot load archive package {manifest.name!r}: {error_detail(exc)}"
        ) from exc


def _archive_resource_exists(relative: str, paths: frozenset[str]) -> bool:
    """Return whether an archive contains a file or nonempty directory resource."""
    normalized = PurePosixPath(relative).as_posix()
    return (
        normalized == "."
        or normalized in paths
        or any(path.startswith(normalized + "/") for path in paths)
    )


def _resource_exists(root: Path, relative: str) -> bool:
    """Return whether a resource exists without leaving a package root."""
    try:
        resolve_resource(root, relative)
    except ResourceError:
        return False
    return True


def _validate_resources(
    modules: Mapping[ModuleId, T],
    resolutions: _ModuleResolutions,
    *,
    exists: Callable[[str], bool],
    lacking: str = "names no file or directory inside the package",
) -> None:
    """Verify that every literal resource target in package modules is present.

    *lacking* says what is wrong with one that *exists* denies.
    """

    for module_id, module_path in modules.items():
        for call, kind in _resource_calls(resolutions[module_id]):
            try:
                relative = resource_path(call, is_directory=kind is BuiltinKind.RESOURCE_DIR)
            except ResourceError as exc:
                raise DisciplineError(
                    f"invalid resource call at {_source_site(module_path, call.span)}: {exc}"
                ) from exc
            if relative is not None and not exists(relative):
                raise DisciplineError(
                    f"resource {relative!r} referenced at {_source_site(module_path, call.span)} "
                    f"{lacking}"
                )


def _resource_calls(resolution: ModuleResolution) -> list[tuple[Call, BuiltinKind]]:
    """Return the calls the scope pass resolved to a resource builtin, in source order."""

    calls: list[tuple[Call, BuiltinKind]] = []

    def collect(node: object) -> None:
        if not isinstance(node, Call):
            return
        kind = resolution.builtin_calls.get(node.node_id)
        if kind is BuiltinKind.RESOURCE or kind is BuiltinKind.RESOURCE_DIR:
            calls.append((node, kind))

    walk(resolution.program, collect)
    return calls


def validate_unreserved_package_name(name: str) -> None:
    """Reject a package name that AgM's own commands or config sections reserve."""

    if name in RESERVED_CONFIG_SECTION_NAMES:
        raise DisciplineError(f"package name {name!r} is reserved by AgM")


def package_module_files(package: PackageInfo) -> dict[ModuleId, Path]:
    """Return every ``.agl`` file under *package*'s module tree, keyed by module id."""
    module_root = package.module_root
    if not module_root.is_relative_to(package.root):
        raise DisciplineError(
            f"{MODULE_TREE_DIRNAME}/ of package {package.manifest.name!r} is a symbolic link "
            "leading outside the package"
        )
    if not fs.is_dir(module_root):
        raise DisciplineError(
            f"package {package.manifest.name!r} has no module tree: "
            f"{display_path(package.root / MODULE_TREE_DIRNAME)} is not a directory"
        )

    files = (path for path in sorted(fs.rglob(module_root, "*.agl")) if fs.is_file(path))
    return _tree_modules(package.manifest.name, package.module_trees[0], files)


def package_test_files(package: PackageInfo) -> dict[ModuleId, Path]:
    """Return every ``.agl`` file under *package*'s test tree, keyed by module id.

    Nested packages keep their files, and a package without a test tree has
    none. Raises :class:`DisciplineError` for a file or tree that escapes, or a
    path that names no module.
    """
    test_root = package.test_root
    if not test_root.is_relative_to(package.root):
        raise DisciplineError(
            f"{TEST_TREE_DIRNAME}/ of package {package.manifest.name!r} is a symbolic link "
            "leading outside the package"
        )
    return _tree_modules(
        package.manifest.name, package.module_trees[1], iter_module_files(test_root)
    )


def _tree_modules(name: str, tree: ModuleTree, files: Iterable[Path]) -> dict[ModuleId, Path]:
    """Key each of *files*, found under *tree*, by its module id in package *name*."""
    modules: dict[ModuleId, Path] = {}
    for path in files:
        relative = path.relative_to(tree.root).with_suffix("").as_posix()
        target = path.resolve()
        if not target.is_relative_to(tree.root):
            raise DisciplineError(
                f"package module {display_path(path)} leads outside {display_path(tree.root)} "
                "through a symbolic link"
            )
        modules[_package_module_id(name, relative, tree.segments)] = target
    return modules


def _package_module_id(name: str, relative: str, segments: tuple[str, ...] = ()) -> ModuleId:
    """Build the module id a package gives a relative path of one of its trees."""

    try:
        return ModuleId.from_path("/".join((name, *segments, relative)))
    except ValueError as exc:
        directory = "/".join(segments) or MODULE_TREE_DIRNAME
        raise DisciplineError(
            f"invalid module path {directory}/{relative}.agl: every path "
            "component must be an identifier (a letter or '_', then letters, digits, "
            "'_' or '-')"
        ) from exc


def _validate_command_paths(manifest: PackageManifest) -> None:
    """Hold command and alias paths to every reserved name, config sections included.

    Loading tolerates a path that only collides with a config section, so an
    installed package stays runnable; a validated package may not register one.
    """
    for kind, paths in (("command", manifest.commands), ("alias", manifest.aliases)):
        for path in paths:
            invalid = invalid_command_path(path, reserved=RESERVED_CONFIG_SECTION_NAMES)
            if invalid is not None:
                raise DisciplineError(f"{kind} path {path!r} {invalid}")


def _validate_command_programs(manifest: PackageManifest, resolutions: _ModuleResolutions) -> None:
    for command in manifest.commands.values():
        if command.program is not None:
            _validate_program_reference(manifest, command.program, resolutions)


def _validate_program_reference(
    manifest: PackageManifest, reference: str, resolutions: _ModuleResolutions
) -> None:
    module_path, separator, declaration_path = reference.partition("::")
    if not separator or not module_path or not declaration_path:
        raise DisciplineError(
            f"program reference {reference!r} must have the form MODULE::PROGRAM "
            f"(such as {manifest.name}/main::run)"
        )
    try:
        module_id = ModuleId.from_path(module_path)
    except ValueError as exc:
        raise DisciplineError(
            f"program reference {reference!r} has an invalid module path"
        ) from exc
    declaration = tuple(declaration_path.split("::"))
    if not all(is_identifier(segment) for segment in declaration):
        raise DisciplineError(
            f"program reference {reference!r} has an invalid program path {declaration_path!r} "
            "(expected an identifier, after its scopes if any: PROGRAM or SCOPE::PROGRAM)"
        )
    if module_id.segments[0] != manifest.name:
        raise DisciplineError(
            f"program reference {reference!r} is outside package {manifest.name!r}: "
            f"its module path must begin with '{manifest.name}/'"
        )
    resolution = resolutions.get(module_id)
    if resolution is None:
        raise DisciplineError(
            with_known_names(
                f"program reference {reference!r} names no module of package {manifest.name!r} "
                f"(expected file {MODULE_TREE_DIRNAME}/{'/'.join(module_id.segments[1:])}.agl)",
                module_path,
                (module.path_str() for module in resolutions),
                "its modules",
            )
        )

    programs = _program_declarations(resolution)
    function = programs.get(declaration)
    if function is None:
        raise DisciplineError(
            with_known_names(
                f"program reference {reference!r} names no 'program def' in module {module_path!r}",
                declaration_path,
                ("::".join(path) for path in programs),
                "its programs",
            )
        )
    if function.type_param_slots or (
        function.return_type is not None and not isinstance(function.return_type, UnitT)
    ):
        raise DisciplineError(
            f"registered program {reference!r} must take no type parameters and return unit"
        )


def _validate_program_param_spellings(
    manifest: PackageManifest, package: PackageResolution
) -> None:
    """Reject a registered program whose closure has parameters sharing a full spelling.

    The closure is the program's module and the modules it imports, transitively
    (those, not the whole package, are what a host addresses together). Only
    named modules are checked, as at run time (``colliding_declarations``).
    """
    for command in manifest.commands.values():
        if command.program is None:
            continue
        entry = ModuleId(split_program_reference(command.program)[0])
        closure = _import_closure(entry, package.source_adjacency)
        collision = full_spelling_collision(
            declaration
            for module_id in closure
            for declaration in _param_declarations(module_id, package.all_resolutions[module_id])
        )
        if collision is not None:
            raise DisciplineError(f"program {command.program!r}: {collision}")


def _import_closure(
    entry: ModuleId, adjacency: Mapping[ModuleId, tuple[ModuleId, ...]]
) -> tuple[ModuleId, ...]:
    """Return *entry* and every module it imports in source, transitively.

    *adjacency* holds source-authored edges only (``ModuleGraph.source_adjacency``),
    so the closure is the run-time one (``ModuleGraph.source_reachable_modules``).
    """
    return reachable_nodes(entry, lambda module_id: adjacency.get(module_id, ()))


def _resolution_params(
    module_id: ModuleId, resolution: ModuleResolution
) -> Iterator[tuple[tuple[str, ...], str, StaticBindingKey | FunctionParamKey]]:
    """Yield ``(declaration route, name, key)`` for each host parameter *resolution* declares.

    A function parameter's route is its function's qualified route.
    """
    for binding in resolution.param_bindings():
        key = static_binding_key(module_id, binding.scope_path, binding.cli.name)
        for name in binding.cli.names:
            yield binding.scope_path, name, key
    for function_binding in resolution.function_param_bindings():
        function = function_binding.function.name
        function_key = FunctionParamKey(
            module_id, function_binding.scope_path, function, function_binding.cli.name
        )
        for name in function_binding.cli.names:
            yield (*function_binding.scope_path, function), name, function_key


def _param_declarations(
    module_id: ModuleId, resolution: ModuleResolution
) -> Iterator[tuple[str, str]]:
    """Yield ``(full spelling, label)`` for each host parameter *resolution* declares."""
    for route, name, key in _resolution_params(module_id, resolution):
        spelling = param_spellings_for(module_id.segments, route, name, is_entry=False)[-1]
        yield spelling, host_param_label(key)


def _program_declarations(resolution: ModuleResolution) -> dict[tuple[str, ...], FuncDef]:
    """Return *resolution*'s ``program def`` items by scope-qualified declaration path."""
    return {
        scope_names(function.scope_path) + (function.name,): function
        for function in static_function_items(resolution.program.body.items)
        if function.is_program
    }


def _command_argument_spellings(
    manifest: PackageManifest, resolutions: _ModuleResolutions
) -> dict[tuple[str, ...], frozenset[str]]:
    """Return, per registered command path (aliases expanded), its name-addressable arguments.

    A program's argument is addressed in a config table by its ``cli.name``,
    exactly as the run-time reader does for the zones of ``NAME_ADDRESSABLE_ZONES``.
    """
    spellings: dict[tuple[str, ...], frozenset[str]] = {}
    for path, command in expanded_commands(manifest).items():
        if command.program is None:
            continue
        module_segments, declaration = split_program_reference(command.program)
        resolution = resolutions[ModuleId(module_segments)]
        function = _program_declarations(resolution)[declaration]
        spellings[tuple(path.split())] = _program_argument_spellings(resolution, function)
    return spellings


def _program_argument_spellings(resolution: ModuleResolution, function: FuncDef) -> frozenset[str]:
    """Return the name-addressable argument spellings of *function*, a program of *resolution*."""
    attributes = resolution.attributes
    return frozenset(
        name
        for param in function.params
        if attributes.param_zones[param.node_id] in NAME_ADDRESSABLE_ZONES
        for name in attributes.program_options[param.node_id].names
    )


def _level_argument_spellings(
    commands: Mapping[tuple[str, ...], frozenset[str]], prefix: tuple[str, ...]
) -> frozenset[str]:
    """Return the argument spellings a ``[config]`` table at *prefix* may set.

    As at run time, a command's table, its group tables and the root all reach
    its program's arguments.
    """
    return frozenset(
        spelling
        for path, spellings in commands.items()
        if path[: len(prefix)] == prefix
        for spelling in spellings
    )


def _validate_manifest_config(manifest: PackageManifest, resolution: PackageResolution) -> None:
    """Validate ``[config]``'s nested command tables and leaves.

    A nested table's key names a registered command, group, or alias path
    (*manifest*'s own, ``@command`` merged in); every other leaf spells an
    engine setting, a ``@param`` binding or ``@param`` function parameter in the
    package's resolved dependency closure (*resolution*: package, dependencies,
    and ``std``, without what only tests reach) or, at a level a command's
    program is reached from, one of that program's arguments.
    Per-program reachability, precedence and cross-route ambiguity are a run-time
    concern: a leaf the selected program does not consume is warned about there.
    """
    if not manifest.config:
        return
    from agnette.agl.type_schema import engine_setting_decoders
    from agnette.agl.typecheck.builtin_contracts import loaded_builtin_names

    resolutions = resolution.shipped_resolutions
    registered = registered_command_paths(manifest)
    param_spellings = _closure_param_spellings(resolutions)
    arguments = _command_argument_spellings(manifest, resolutions)
    # A word a ``@param`` spells shadows the engine setting of that spelling for
    # some programs; its value is then decoded per program at run time.
    engine_spellings = _engine_spellings(excluding=param_spellings)
    _validate_config_level(
        resolution.package.config(),
        (),
        registered,
        param_spellings,
        arguments,
        engine_spellings,
        engine_setting_decoders(loaded_builtin_names(resolutions)),
    )


def _validate_manifest_engine_leaf(
    name: str, raw: object, decoders: "Mapping[str, ParamDecoder]"
) -> object:
    """Decode one manifest ``[config]`` engine leaf as a config table does, raising ``ValueError``.

    Unlike a config file, which reads a non-scalar optional setting as absent, a manifest
    rejects a value that is neither a string nor a number.
    """
    from agnette.config.engine_keys import OPTION_ENGINE_KEYS

    if name in OPTION_ENGINE_KEYS and (
        isinstance(raw, bool) or not isinstance(raw, (str, int, float, Decimal))
    ):
        raise ValueError(f"expected a string or number, got {toml_value_text(raw)}")
    return decode_engine_config_value(name, raw, decoders)


def _validate_config_level(
    table: TomlDict,
    prefix: tuple[str, ...],
    registered: frozenset[tuple[str, ...]],
    param_spellings: frozenset[str],
    arguments: Mapping[tuple[str, ...], frozenset[str]],
    engine_spellings: Mapping[str, str],
    decoders: "Mapping[str, ParamDecoder]",
) -> None:
    level_arguments = _level_argument_spellings(arguments, prefix)
    for key, value in table.items():
        path = (*prefix, key)
        is_command_word = path in registered
        is_leaf_spelling = (
            key in engine_spellings or key in param_spellings or key in level_arguments
        )
        if is_command_word and is_leaf_spelling:
            raise DisciplineError(
                f"manifest config key {display_table_path(path)!r} is ambiguous between a "
                "registered command and a parameter or engine-setting spelling"
            )
        if is_command_word:
            if not isinstance(value, dict):
                raise DisciplineError(
                    f"manifest config key {display_table_path(path)!r} names a registered "
                    "command, so it must be a table of that command's settings, "
                    f"got {toml_value_text(value)}"
                )
            nested: TomlDict = value
            _validate_config_level(
                nested,
                path,
                registered,
                param_spellings,
                arguments,
                engine_spellings,
                decoders,
            )
            continue
        if key in engine_spellings and key not in level_arguments:
            try:
                _validate_manifest_engine_leaf(engine_spellings[key], value, decoders)
            except ValueError as exc:
                raise DisciplineError(
                    f"manifest config key {display_table_path(path)!r}: {exc}"
                ) from exc
            continue
        if key not in param_spellings and key not in level_arguments:
            commands = (command[len(prefix)] for command in registered if command[:-1] == prefix)
            raise DisciplineError(
                with_known_names(
                    f"manifest config key {display_table_path(path)!r} names neither a registered "
                    "command nor a known argument, parameter or engine setting",
                    key,
                    (
                        name
                        for names in (commands, level_arguments, engine_spellings, param_spellings)
                        for name in sorted(names)
                    ),
                    "known keys",
                )
            )


def _closure_param_spellings(resolutions: _ModuleResolutions) -> frozenset[str]:
    """Return every bare or dotted spelling of a module or function ``@param`` in *resolutions*."""
    return frozenset(
        spelling
        for module_id, resolution in resolutions.items()
        for route, name, _key in _resolution_params(module_id, resolution)
        for spelling in param_spellings_for(
            module_id.segments, route, name, is_entry=module_id.is_entry
        )
    )


def _engine_spellings(*, excluding: frozenset[str] = frozenset()) -> dict[str, str]:
    """Map each engine-setting spelling not in *excluding* to its setting's name."""
    from agnette.agl.runtime.engine_config import engine_setting_params

    return {
        spelling: param.name
        for param in engine_setting_params()
        for spelling in param.declared_spellings
        if spelling not in excluding
    }


def _validate_inherit_addresses(
    package: PackageResolution,
    modules: Mapping[ModuleId, object],
    *,
    dependency_packages: tuple[PackageInfo, ...],
) -> None:
    """Validate each ``@inherit`` address in the package's modules at scope level.

    As for manifest ``[config]``, only static facts count. An address splits at
    the longest command or alias path that runs a program and that the package
    or a declared dependency registers (the packages its imports may name, not
    every installed one); its leaf must then be in the target program's
    spelling superset: its arguments, the ``@param`` spellings of its module
    closure, and the engine settings. A rejection is located at the address in
    the module file *modules* maps its module to.
    """
    addresses = [
        (_source_site(modules[module_id], span), address)
        for module_id, resolution in package.resolutions.items()
        for node_id, written in resolution.attributes.inherits.items()
        for address, span in zip(written, resolution.attributes.inherit_spans[node_id], strict=True)
    ]
    if not addresses:
        return
    # Deferred: source discovery itself imports this module.
    from agnette.packages.source_commands import complete_packages

    manifest = package.package.manifest
    declared = (dep for dep in dependency_packages if dep.manifest.name in manifest.dependencies)
    registry = command_registry(complete_packages((package.package, *declared)))
    targets: list[tuple[str, str, ProgramTarget, str]] = []
    for site, address in addresses:
        split = split_command_address(address, registry)
        if split is None:
            reason = unsplit_address_reason(
                address, registry, "registered by the package or its declared dependencies"
            )
            raise DisciplineError(f"{site}: @inherit address {address!r} {reason}")
        targets.append((site, address, *split))
    resolutions, adjacency = _target_resolutions(
        package, dependency_packages, {_target_module(target) for _, _, target, _ in targets}
    )
    engine = _engine_spellings()
    # Each program's spellings are computed once, however many addresses name it.
    spellings: dict[tuple[tuple[str, ...], tuple[str, ...]], tuple[str, ...] | None] = {}
    for site, address, target, leaf in targets:
        where = f"{site}: @inherit address {address!r}"
        key = (target.module_segments, target.declaration_path)
        if key not in spellings:
            spellings[key] = _target_spellings(target, resolutions, adjacency, engine)
        accepted = spellings[key]
        if accepted is None:
            reference = program_reference(target.module_segments, target.declaration_path)
            raise DisciplineError(
                f"{where}: command program {reference!r} of package "
                f"{target.package.manifest.name!r} names no program declaration"
            )
        if leaf not in accepted:
            raise DisciplineError(
                with_known_names(
                    f"{where}: {leaf!r} is no argument, parameter or engine setting "
                    "of the target program",
                    leaf,
                    accepted,
                    "it has",
                )
            )


def _target_module(target: ProgramTarget) -> ModuleId:
    """Return the module declaring *target*'s program."""
    return ModuleId(target.module_segments)


def _target_resolutions(
    package: PackageResolution,
    dependency_packages: tuple[PackageInfo, ...],
    modules: set[ModuleId],
) -> tuple[_ModuleResolutions, Mapping[ModuleId, tuple[ModuleId, ...]]]:
    """Return resolutions and source import adjacency covering *modules* and their closures.

    The package's own graph covers its modules and what they import; a
    dependency module it never imports is loaded, with its closure, in one
    further graph per owning package, so a failure is attributed to that
    package (modules already parsed or resolved are reused from the shared
    caches).
    """
    resolutions = dict(package.all_resolutions)
    adjacency = dict(package.source_adjacency)
    missing: dict[str, list[tuple[str, ...]]] = {}
    for module in sorted((m for m in modules if m not in resolutions), key=str):
        missing.setdefault(module.segments[0], []).append(module.segments)
    for owner, module_paths in missing.items():
        entry, next_id = _graph_entry(module_paths, wildcard=False)
        graph, loaded = _load_resolved(
            package.package,
            dependency_packages,
            entry,
            next_id,
            subject=f"package {owner!r} (an @inherit target of {package.package.manifest.name!r})",
        )
        resolutions.update(loaded)
        adjacency.update(graph.source_adjacency)
    return resolutions, adjacency


def _target_spellings(
    target: ProgramTarget,
    resolutions: _ModuleResolutions,
    adjacency: Mapping[ModuleId, tuple[ModuleId, ...]],
    engine: Iterable[str],
) -> tuple[str, ...] | None:
    """Return the leaves an ``@inherit`` address may name on *target*'s program, its own first.

    ``None`` when its module declares no such program.
    """
    module_id = _target_module(target)
    function = _program_declarations(resolutions[module_id]).get(target.declaration_path)
    if function is None:
        return None
    closure = _import_closure(module_id, adjacency)
    param_spellings = _closure_param_spellings({m: resolutions[m] for m in closure})
    arguments = _program_argument_spellings(resolutions[module_id], function)
    return tuple(name for names in (arguments, engine, param_spellings) for name in sorted(names))
