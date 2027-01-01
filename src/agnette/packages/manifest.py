"""Package manifest schema and TOML loading."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath, PureWindowsPath

import semver

from agnette.agl.keywords import is_plain_name
from agnette.agl.modules.ids import ModuleId
from agnette.command_catalog import (
    LEGACY_RESERVED_COMMAND_NAMES,
    RESERVED_COMMAND_NAMES,
    has_subcommands,
    invalid_command_path,
    is_subcommand_path,
)
from agnette.config.context import context_cached
from agnette.core.path import display_path
from agnette.core.toml import TomlDict, TomlError, parse_toml, toml_dict, toml_value_text
from agnette.packages.errors import error_detail
from agnette.util.text import normalize_newlines, with_known_names

_SHA256_PREFIXES = ("sha256=", "sha256:", "sha256-")
SHA256_FORM = "'sha256=' followed by 64 hexadecimal digits"
_COMMAND_FIELDS = frozenset({"program", "doc"})


class ManifestError(ValueError):
    """Raised when a package manifest does not satisfy the package schema."""


@dataclass(frozen=True, slots=True)
class DependencySpec:
    """A dependency version floor and its optional development source."""

    version: semver.Version
    path: str | None = None
    url: str | None = None
    hash: str | None = None


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """One manifest command registration.

    ``doc`` is the command's prose. A command naming a program takes it from
    that program's ``@doc`` every time the package's source is read, and an
    installed manifest carries the result so a host lists the command without
    compiling anything (see
    :func:`agnette.packages.source_commands.package_with_source_commands`). A
    command group, which names no program, carries only what the manifest
    states.
    """

    program: str | None = None
    doc: str | None = None


@dataclass(frozen=True, slots=True)
class UnknownField:
    """One manifest key the schema does not define, and where it was found.

    Loading records these rather than refusing the file: a manifest AgM baked
    into its own store may have been written by a build with fields this one
    does not know, and a package that cannot be read at all takes the whole CLI
    down with it. Authored manifests are held to the schema by
    :func:`agnette.packages.discipline.validate_package`, at the boundary where the
    author can act on the error.
    """

    context: str
    name: str
    allowed: tuple[str, ...] = field(default=(), compare=False)


@dataclass(frozen=True, slots=True)
class PackageManifest:
    """Validated contents of a package's ``package.toml`` file."""

    name: str
    version: semver.Version
    description: str | None = None
    license: str | None = None
    authors: tuple[str, ...] = ()
    repository: str | None = None
    keywords: tuple[str, ...] = ()
    dependencies: dict[str, DependencySpec] = field(default_factory=dict)
    commands: dict[str, CommandSpec] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    python_dependencies: tuple[str, ...] = ()
    test_dependencies: dict[str, DependencySpec] = field(default_factory=dict)
    test_python_dependencies: tuple[str, ...] = ()
    #: ``[config]`` as written, for distribution; ``PackageInfo.config`` loads its effective values.
    config: TomlDict = field(default_factory=dict)
    unknown_fields: tuple[UnknownField, ...] = ()

    def required_dependencies(self, include_tests: bool) -> dict[str, DependencySpec]:
        """Return the dependencies, followed by the test dependencies with *include_tests*."""
        if include_tests:
            return {**self.dependencies, **self.test_dependencies}
        return dict(self.dependencies)

    def required_python(self, include_tests: bool) -> tuple[tuple[bool, tuple[str, ...]], ...]:
        """Return the non-empty Python requirement tables, the test one only with *include_tests*.

        Each is paired with whether it is the test table.
        """
        tables = [(False, self.python_dependencies)]
        if include_tests:
            tables.append((True, self.test_python_dependencies))
        return tuple((test, specs) for test, specs in tables if specs)


def command_paths_for_program(
    manifest: PackageManifest, reference: str
) -> tuple[tuple[str, ...], ...]:
    """Return the command paths *manifest* registers for a ``MODULE::PROGRAM`` *reference*.

    Each path is returned as its own words, sorted, so a program registered
    under more than one command path yields every one of them.
    """

    return tuple(
        tuple(path.split())
        for path, command in sorted(expanded_commands(manifest).items())
        if command.program == reference
    )


def program_reference(module_segments: Iterable[str], declaration_path: Iterable[str]) -> str:
    """Return the ``MODULE::DECL`` reference of a program in a module."""
    return "::".join(("/".join(module_segments), *declaration_path))


def split_program_reference(reference: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split a ``MODULE::DECL`` *reference* into module segments and declaration path.

    Raises :class:`ValueError` for a malformed module path or a missing declaration.
    """
    module_path, separator, declaration = reference.partition("::")
    if not separator or not declaration:
        raise ValueError(f"program reference {reference!r} has no declaration path")
    return ModuleId.from_path(module_path).segments, tuple(declaration.split("::"))


def expanded_commands(manifest: PackageManifest) -> dict[str, CommandSpec]:
    """Expand aliases against canonical paths, including a group's descendants.

    Alias targets always name the package's own canonical tree. This keeps
    expansion finite and independent of declaration or activation order.
    Assumes *manifest* already satisfies :func:`validate_command_set` — every
    complete manifest does by the time it is loaded or merged, so this only
    builds the expansion rather than re-checking it.
    """
    commands = dict(manifest.commands)
    for alias, target in manifest.aliases.items():
        commands.update(_alias_additions(manifest.commands, alias, target))
    return commands


def _alias_additions(
    commands: dict[str, CommandSpec], alias: str, target: str
) -> dict[str, CommandSpec]:
    """Return the paths *alias* contributes for canonical *target* and its descendants.

    The single statement of what an alias expands to: :func:`expanded_commands`
    applies it and :func:`validate_command_set` checks the result of applying it.
    """

    additions = {alias: commands.get(target, CommandSpec())}
    additions.update(
        (alias + path[len(target) :], spec)
        for path, spec in commands.items()
        if is_subcommand_path(path, target)
    )
    return additions


def validate_command_set(manifest: PackageManifest) -> None:
    """Validate the cross-entry invariants of a finished manifest's command set.

    A command group requiring subcommands, and an alias naming a known,
    non-colliding canonical command, can only be checked once every
    ``@command`` program a package's own source declares has merged into the
    manifest's command table — a manifest's ``[commands]``/``[aliases]``
    tables are otherwise validated per-entry at load time, before those
    registrations are known. A complete manifest (a store tree's, an
    archive's) validates this as part of :func:`load_manifest`; a source
    tree loaded with ``commands_complete=False`` must call this once its
    programs' commands are merged in — see
    :func:`agnette.packages.source_commands.package_with_source_commands`.
    """
    commands = manifest.commands
    for path, spec in commands.items():
        if spec.program is None and not has_subcommands(path, commands):
            # An unknown field is then usually the misspelled 'program'.
            context = f"command {path!r}"
            raise ManifestError(
                describe_unknown_fields(f for f in manifest.unknown_fields if f.context == context)
                or f"{context} names no program and has no subcommands; "
                "give it a 'program' or a subcommand"
            )
    if not manifest.aliases:
        return
    canonical_paths = _canonical_paths(commands)
    added: set[str] = set()
    for alias, target in manifest.aliases.items():
        if target not in canonical_paths:
            message = f"alias {alias!r} names {target!r}, which is"
            aliased = manifest.aliases.get(target)
            if aliased in canonical_paths:
                raise ManifestError(f"{message} itself an alias; name {aliased!r} instead")
            raise ManifestError(
                with_known_names(
                    f"{message} no command of the package",
                    target,
                    sorted(canonical_paths),
                    "its commands",
                )
            )
        for path in _alias_additions(commands, alias, target):
            if path in canonical_paths or path in added:
                raise ManifestError(
                    f"alias {alias!r} registers the command path {path!r}, which another "
                    "command or alias of the package already registers"
                )
            added.add(path)


def registered_command_paths(manifest: PackageManifest) -> frozenset[tuple[str, ...]]:
    """Return every command, group, and alias path *manifest* registers, as word tuples.

    Includes each canonical command's implicit group prefixes and every alias
    path (also expanded to its own descendants), matching
    :func:`validate_command_set`'s view of the command tree. Assumes
    *manifest* is already complete, as :func:`expanded_commands` does.
    """
    return frozenset(tuple(path.split()) for path in _canonical_paths(expanded_commands(manifest)))


def _canonical_paths(commands: dict[str, CommandSpec]) -> set[str]:
    """Return every command path plus each of its ancestor group prefixes."""
    canonical_paths = set(commands)
    for path in commands:
        words = path.split()
        canonical_paths.update(" ".join(words[:length]) for length in range(1, len(words)))
    return canonical_paths


def _validate_alias_syntax(
    aliases: dict[str, str], *, allow_legacy_dev_aliases: bool = False
) -> None:
    """Validate each alias's own path syntax, independent of the command table."""
    reserved = LEGACY_RESERVED_COMMAND_NAMES if allow_legacy_dev_aliases else RESERVED_COMMAND_NAMES
    for alias in aliases:
        invalid = invalid_command_path(alias, reserved=reserved)
        if invalid is not None:
            raise ManifestError(f"alias path {alias!r} {invalid}")


def distribution_manifest(manifest: PackageManifest) -> PackageManifest:
    """Return a publication-safe manifest without test requirements or local dependency sources.

    The source manifest remains untouched, so callers can render this view into
    a distribution without changing a development package tree.
    """

    dependencies = {
        name: replace(dependency, path=None) for name, dependency in manifest.dependencies.items()
    }
    return replace(
        manifest, dependencies=dependencies, test_dependencies={}, test_python_dependencies=()
    )


def load_manifest(path: Path, *, commands_complete: bool = True) -> PackageManifest:
    """Load and validate the ``package.toml`` at *path*.

    ``commands_complete=False`` defers :func:`validate_command_set`'s
    cross-entry invariants for a source-tree caller whose package may
    register further commands through ``@command`` programs that have not
    been merged into the manifest yet; the caller must run that validation
    itself once they have (see
    :func:`agnette.packages.source_commands.package_with_source_commands`) — as
    must a caller that reads only a live tree's identity and never its
    command table. A manifest that is already complete — a store tree's, an
    archive's — must load with the default so a corrupt one is still caught
    here.
    """
    manifest, _ = load_manifest_with_bytes(
        path, commands_complete=commands_complete, accepted=False
    )
    return manifest


def load_installed_manifest(path: Path, *, commands_complete: bool = True) -> PackageManifest:
    """:func:`load_manifest` for an accepted package (store or live tree).

    Accepts aliases that predate AgM's built-in ``dev`` command, and trusts its
    ``[python] dependencies``: they were checked when it was accepted, ``pkg check``
    checks them, and a companion load reports one no package may declare.
    """
    manifest, _ = load_manifest_with_bytes(path, commands_complete=commands_complete, accepted=True)
    return manifest


def load_manifest_with_bytes(
    path: Path, *, commands_complete: bool, accepted: bool
) -> tuple[PackageManifest, bytes]:
    """Load the manifest and return the unmodified bytes it was parsed from.

    One command reads the same few manifests repeatedly, so unchanged text is parsed once; no
    reader may change the result. Every failure names the manifest file. An *accepted*
    package's manifest loads as :func:`load_installed_manifest` describes.
    """
    shown = display_path(path)
    try:
        content = path.read_bytes()
        text = normalize_newlines(content.decode("utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ManifestError(
            f"cannot read package manifest {shown}: {error_detail(exc, at=path)}"
        ) from exc
    try:
        manifest = context_cached(
            ("package-manifest", path, commands_complete, accepted),
            text,
            lambda: _parse_manifest(text, commands_complete=commands_complete, accepted=accepted),
        )
    except TomlError as exc:
        raise ManifestError(f"cannot parse package manifest {shown}: {exc}") from exc
    except ManifestError as exc:
        raise ManifestError(f"invalid package manifest {shown}: {exc}") from exc
    return manifest, content


def load_manifest_text(content: str, *, commands_complete: bool = True) -> PackageManifest:
    """Parse and validate package-manifest text without reading a filesystem path."""

    try:
        return _parse_manifest(content, commands_complete=commands_complete)
    except TomlError as exc:
        raise ManifestError(f"cannot parse package manifest: {exc}") from exc


def _parse_manifest(
    content: str,
    *,
    commands_complete: bool,
    accepted: bool = False,
) -> PackageManifest:
    raw = parse_toml(content)
    unknown = _unknown_keys(
        raw,
        {"package", "dependencies", "test", "commands", "aliases", "python", "config"},
        "manifest",
    )
    package = _required_table(raw, "package")
    unknown += _unknown_keys(
        package,
        {"name", "version", "description", "license", "authors", "repository", "keywords"},
        "[package]",
    )
    name = validate_package_name(_required_str(package, "name", "[package]"))
    aliases = _optional_table(raw, "aliases")
    alias_map = {path: _required_str(aliases, path, "[aliases]") for path in aliases}
    _validate_alias_syntax(alias_map, allow_legacy_dev_aliases=accepted)
    test = _optional_table(raw, "test")
    unknown += _unknown_keys(test, {"dependencies", "python"}, "[test]")
    dependencies = _dependencies(_optional_table(raw, "dependencies"), unknown)
    test_dependencies = _dependencies(
        _optional_table(test, "dependencies", parent="test."), unknown, parent="test."
    )
    if repeated := sorted(dependencies.keys() & test_dependencies.keys()):
        raise ManifestError(
            f"[test.dependencies] repeats {', '.join(map(repr, repeated))} of [dependencies], "
            "which tests may import too; remove the repetition"
        )
    manifest = PackageManifest(
        name=name,
        version=parse_package_version(
            _required_str(package, "version", "[package]"), "[package] version"
        ),
        description=_optional_str(package, "description", "[package]"),
        license=_optional_str(package, "license", "[package]"),
        authors=_optional_str_list(package, "authors", "[package]"),
        repository=_optional_str(package, "repository", "[package]"),
        keywords=_optional_str_list(package, "keywords", "[package]"),
        dependencies=dependencies,
        test_dependencies=test_dependencies,
        commands=_commands(_optional_table(raw, "commands"), unknown),
        aliases=alias_map,
        python_dependencies=_python_dependencies(
            _optional_table(raw, "python"), unknown, checked=not accepted
        ),
        test_python_dependencies=_python_dependencies(
            _optional_table(test, "python", parent="test."),
            unknown,
            checked=not accepted,
            parent="test.",
        ),
        config=_optional_table(raw, "config"),
        unknown_fields=tuple(unknown),
    )
    if commands_complete:
        validate_command_set(manifest)
    return manifest


def validate_package_name(value: str) -> str:
    """Validate a package or dependency name and return it unchanged.

    A name must be a single AgL module-path segment and not a reserved AgL
    keyword. This is the single package-name validation rule; other package
    layers translate ``ManifestError`` into their own error type.
    """
    try:
        module_id = ModuleId.from_path(value)
    except ValueError as exc:
        raise _invalid_package_name(value) from exc
    if len(module_id.segments) != 1:
        raise _invalid_package_name(value)
    if not is_plain_name(value):
        raise ManifestError(f"package name {value!r} is a reserved AgL keyword")
    return value


def _invalid_package_name(value: str) -> ManifestError:
    return ManifestError(
        f"package name {value!r} is not one identifier segment "
        "(a letter or '_', then letters, digits, '_' or '-')"
    )


def _dependencies(
    raw: TomlDict, unknown: list[UnknownField], *, parent: str = ""
) -> dict[str, DependencySpec]:
    """Read the dependency table ``[<parent>dependencies]``."""
    dependencies: dict[str, DependencySpec] = {}
    for name, value in raw.items():
        validate_package_name(name)
        context = f"dependency {name!r}"
        if parent:
            context = f"[{parent}dependencies] {context}"
        if isinstance(value, str):
            dependencies[name] = DependencySpec(_minimum_version(value, f"{context} version"))
        elif isinstance(value, dict):
            dependencies[name] = _dependency_table(toml_dict(value), unknown, context)
        else:
            raise ManifestError(
                f"{context} must be a minimum version string such as '1.2', or a table with one "
                f"under 'version', got {toml_value_text(value)}"
            )
    return dependencies


def _dependency_table(raw: TomlDict, unknown: list[UnknownField], context: str) -> DependencySpec:
    unknown += _unknown_keys(raw, {"version", "path", "url", "hash"}, context)
    version = _minimum_version(_required_str(raw, "version", context), f"{context} version")
    path = _optional_str(raw, "path", context)
    url = _optional_str(raw, "url", context)
    content_hash = _optional_str(raw, "hash", context)
    if path is not None:
        windows_path = PureWindowsPath(path)
        if PurePosixPath(path).root or windows_path.drive or windows_path.root:
            raise ManifestError(
                f"{context} path {path!r} must be relative to the package directory"
            )
    if path is not None and url is not None:
        raise ManifestError(f"{context} cannot specify both path and url")
    if url is not None and content_hash is None:
        raise ManifestError(f"{context} with a url requires a hash ({SHA256_FORM})")
    if content_hash is not None and url is None:
        raise ManifestError(f"{context} hash requires a url")
    if content_hash is not None and parse_sha256(content_hash) is None:
        raise ManifestError(
            f"{context} hash {content_hash!r} is not a SHA-256 digest (expected {SHA256_FORM})"
        )
    return DependencySpec(version, path=path, url=url, hash=content_hash)


def _python_dependencies(
    raw: TomlDict, unknown: list[UnknownField], *, checked: bool, parent: str = ""
) -> tuple[str, ...]:
    """Read ``[<parent>python] dependencies`` verbatim.

    *checked* validates each (:func:`~agnette.core.pyenv.requirement_defect`).
    """
    table = f"[{parent}python]"
    unknown += _unknown_keys(raw, {"dependencies"}, table)
    specs = _optional_str_list(raw, "dependencies", table)
    if not specs or not checked:
        return specs
    from agnette.core.pyenv import requirement_defect

    for spec in specs:
        defect = requirement_defect(spec)
        if defect is not None:
            raise ManifestError(f"{table} dependency {spec!r} {defect}")
    return specs


def parse_sha256(value: str) -> str | None:
    """Return the lowercase digest of a SHA-256 declaration, or ``None``.

    All three conventional separators are accepted so a digest copied from a
    checksum file, a URL fragment, or a subresource-integrity string is
    usable unchanged.
    """

    prefix = next(
        (candidate for candidate in _SHA256_PREFIXES if value.startswith(candidate)), None
    )
    if prefix is None:
        return None
    digest = value[len(prefix) :].lower()
    from agnette.packages.record import is_sha256_hex

    return digest if is_sha256_hex(digest) else None


def _commands(raw: TomlDict, unknown: list[UnknownField]) -> dict[str, CommandSpec]:
    commands: dict[str, CommandSpec] = {}
    _collect_commands(raw, prefix="", commands=commands, unknown=unknown)
    return commands


def _collect_commands(
    raw: TomlDict, *, prefix: str, commands: dict[str, CommandSpec], unknown: list[UnknownField]
) -> None:
    """Flatten nested TOML command tables into space-separated CLI paths.

    ``[commands."a b"]`` denotes the same path as ``[commands.a.b]``; defining both is an error.
    """

    for name, value in raw.items():
        path = f"{prefix} {name}" if prefix else name
        if not isinstance(value, dict):
            raise ManifestError(
                f"command {path!r} must be a table such as {{ program = 'MODULE::PROGRAM' }}, "
                f"got {toml_value_text(value)}"
            )
        command = toml_dict(value)
        metadata = {
            key: field
            for key, field in command.items()
            if key in _COMMAND_FIELDS and not isinstance(field, dict)
        }
        children: TomlDict = {
            key: child for key, child in command.items() if isinstance(child, dict)
        }
        unknown += _unknown_keys(
            {key: field for key, field in command.items() if not isinstance(field, dict)},
            set(_COMMAND_FIELDS),
            f"command {path!r}",
        )
        if not children or metadata:
            if path in commands:
                raise ManifestError(f"command {path!r} is defined more than once")
            commands[path] = CommandSpec(
                program=_optional_str(metadata, "program", f"command {path!r}"),
                doc=_optional_str(metadata, "doc", f"command {path!r}"),
            )
        _collect_commands(children, prefix=path, commands=commands, unknown=unknown)


def parse_package_version(value: str, label: str) -> semver.Version:
    """Parse a complete package version; an error names it as *label*."""
    try:
        return semver.Version.parse(value)
    except ValueError as exc:
        raise ManifestError(
            f"{label} {value!r} is not a complete semantic version (expected MAJOR.MINOR.PATCH)"
        ) from exc


def _minimum_version(value: str, label: str) -> semver.Version:
    try:
        return semver.Version.parse(value, optional_minor_and_patch=True)
    except ValueError as exc:
        raise ManifestError(
            f"{label} {value!r} is not a minimum version "
            "(expected MAJOR[.MINOR[.PATCH]], without an operator)"
        ) from exc


def _required_table(raw: TomlDict, key: str) -> TomlDict:
    value = raw.get(key)
    if not isinstance(value, dict):
        raise ManifestError(f"manifest requires a [{key}] table")
    return toml_dict(value)


def _optional_table(raw: TomlDict, key: str, *, parent: str = "") -> TomlDict:
    if key not in raw:
        return {}
    value = raw[key]
    if not isinstance(value, dict):
        raise ManifestError(
            f"manifest [{parent}{key}] must be a table, got {toml_value_text(value)}"
        )
    return toml_dict(value)


def _required_str(raw: TomlDict, key: str, context: str) -> str:
    if key not in raw:
        raise ManifestError(f"{context} has no {key!r}, a required string")
    value = raw[key]
    if not isinstance(value, str) or not value:
        raise ManifestError(
            f"{context} {key!r} must be a non-empty string, got {toml_value_text(value)}"
        )
    return value


def _optional_str(raw: TomlDict, key: str, context: str) -> str | None:
    if key not in raw:
        return None
    return _required_str(raw, key, context)


def _optional_str_list(raw: TomlDict, key: str, context: str) -> tuple[str, ...]:
    if key not in raw:
        return ()
    value = raw[key]
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ManifestError(
            f"{context} {key!r} must be a list of non-empty strings, got {toml_value_text(value)}"
        )
    return tuple(value)


def _unknown_keys(raw: TomlDict, allowed: set[str], context: str) -> list[UnknownField]:
    accepted = tuple(sorted(allowed))
    return [UnknownField(context, name, accepted) for name in sorted(set(raw).difference(allowed))]


def describe_unknown_fields(fields: Iterable[UnknownField]) -> str:
    """Render *fields* as one message, a clause per context that carries any."""
    by_context: dict[str, tuple[list[str], tuple[str, ...]]] = {}
    for unknown in fields:
        by_context.setdefault(unknown.context, ([], unknown.allowed))[0].append(unknown.name)
    return "; ".join(
        f"{context} has unsupported fields: {', '.join(sorted(names))}"
        f" (accepted: {', '.join(allowed)})"
        for context, (names, allowed) in by_context.items()
    )
