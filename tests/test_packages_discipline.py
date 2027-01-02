"""Package ownership and naming-discipline validation."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import semver

import agnette.agm.commands.pkg.check as check_command
import agnette.stdlib_locator as stdlib_locator
from agnette.agm.cli_support.args import PkgCheckArgs
from agnette.core.path import display_path
from agnette.packages.discipline import (
    DisciplineError,
    validate_archive_package,
    validate_package,
)
from agnette.packages.layout import MODULE_TREE_DIRNAME, TEST_TREE_DIRNAME
from agnette.packages.manifest import (
    CommandSpec,
    DependencySpec,
    PackageManifest,
    expanded_commands,
    load_manifest,
)
from agnette.packages.model import PackageInfo, owning_package
from agnette.packages.source_commands import package_with_source_commands
from tests._light_package_env import use_small_stdlib, use_whole_stdlib, write_small_stdlib
from tests._package_helpers import install_directory, package_info, write_tree
from tests._timeouts import fail_if_slow

FIXTURES = Path(__file__).parent / "agl" / "packages"


@pytest.fixture(autouse=True)
def small_stdlib(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    use_small_stdlib(monkeypatch, tmp_path_factory)


def _package(name: str) -> PackageInfo:
    root = FIXTURES / name
    return package_info(root)


def _custom_package(
    tmp_path: Path,
    *,
    command_path: str | None = None,
    program: str = "custom/main::main",
    dependencies: dict[str, DependencySpec] | None = None,
) -> PackageInfo:
    root = tmp_path / "package"
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    commands = {} if command_path is None else {command_path: CommandSpec(program)}
    return PackageInfo(
        root=root,
        manifest=PackageManifest(
            "custom",
            semver.Version.parse("1.0.0"),
            commands=commands,
            dependencies=dependencies or {},
        ),
    )


class TestPackageDiscipline:
    def test_accepts_well_disciplined_package(self, monkeypatch: pytest.MonkeyPatch) -> None:
        use_whole_stdlib(monkeypatch)
        validate_package(_package("valid"))

    def test_accepts_kebab_case_package_name_and_command_reference(self, tmp_path: Path) -> None:
        """A package name is an AgL name, and AgL names are kebab-case."""
        root = tmp_path / "package"
        module_root = root / MODULE_TREE_DIRNAME
        module_root.mkdir(parents=True)
        (module_root / "main.agl").write_text("program def review() -> unit = ()\n")
        package = PackageInfo(
            root=root,
            manifest=PackageManifest(
                "review-tools",
                semver.Version.parse("1.0.0"),
                commands={"pr-review": CommandSpec("review-tools/main::review")},
            ),
        )

        validate_package(package)

    @pytest.mark.parametrize("fixture", ("tree_mismatch", "reserved_name"))
    def test_rejects_invalid_module_tree_or_reserved_name(self, fixture: str) -> None:
        with pytest.raises(DisciplineError):
            validate_package(_package(fixture))

    @pytest.mark.parametrize(
        "source",
        [
            "@test\ndef check() -> unit = ()\n",
            "scope inner\n  @test\n  @cases([1])\n  def check(n: int) -> unit = ()\nend inner\n",
        ],
    )
    def test_rejects_a_test_in_the_module_tree(self, tmp_path: Path, source: str) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text(source)

        with pytest.raises(DisciplineError, match="main.agl"):
            validate_package(package)

    def test_accepts_a_test_in_the_test_tree(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text("def value() -> int = 1\n")
        tests = package.root / TEST_TREE_DIRNAME
        tests.mkdir()
        (tests / "checks.agl").write_text("@test\ndef check() -> unit = ()\n")

        validate_package(package, include_tests=True)

    def test_rejects_a_test_in_an_archived_module(self) -> None:
        modules = {f"{MODULE_TREE_DIRNAME}/main.agl": "@test\ndef check() -> unit = ()\n"}
        manifest = PackageManifest("custom", semver.Version.parse("1.0.0"))

        with pytest.raises(DisciplineError, match="main.agl"):
            validate_archive_package(
                manifest, archive_paths=modules, read_module=modules.__getitem__
            )

    def test_rejects_unresolvable_command_program_reference(self) -> None:
        with pytest.raises(DisciplineError):
            validate_package(_package("missing_program"))

    def test_rejects_import_of_missing_package_module(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text("import custom/missing\n")

        with pytest.raises(DisciplineError, match=r"main\.agl:1:1"):
            validate_package(package)

    def test_rejects_undeclared_import_from_mounted_dependency(self, tmp_path: Path) -> None:
        dependency_root = tmp_path / "dependency"
        dependency = PackageInfo(
            dependency_root,
            PackageManifest("helpers", semver.Version.parse("1.0.0")),
        )
        dependency.module_root.mkdir(parents=True)
        (dependency.module_root / "api.agl").write_text("let value = 1\n")
        consumer = _custom_package(tmp_path / "consumer")
        (consumer.module_root / "main.agl").write_text("import helpers/api\n")

        with pytest.raises(DisciplineError):
            validate_package(consumer, dependency_packages=(dependency,))

    def test_accepts_import_from_declared_dependency(self, tmp_path: Path) -> None:
        dependency_root = tmp_path / "dependency"
        dependency = PackageInfo(
            dependency_root,
            PackageManifest("helpers", semver.Version.parse("1.0.0")),
        )
        dependency.module_root.mkdir(parents=True)
        (dependency.module_root / "api.agl").write_text("let value = 1\n")
        consumer_root = tmp_path / "consumer"
        consumer = PackageInfo(
            consumer_root,
            PackageManifest(
                "consumer",
                semver.Version.parse("1.0.0"),
                dependencies={
                    "helpers": DependencySpec(semver.Version.parse("1.0.0")),
                },
            ),
        )
        consumer.module_root.mkdir(parents=True)
        (consumer.module_root / "main.agl").write_text("import helpers/api\n")

        validate_package(consumer, dependency_packages=(dependency,))

    def test_rejects_missing_import_used_by_registered_command(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path, command_path="start")
        (package.module_root / "main.agl").write_text(
            "import custom/missing\nprogram def main() -> unit = ()\n"
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_archive_import_of_missing_package_module(self) -> None:
        modules = {f"{MODULE_TREE_DIRNAME}/main.agl": "import custom/missing\n"}
        manifest = PackageManifest("custom", semver.Version.parse("1.0.0"))

        with pytest.raises(DisciplineError):
            validate_archive_package(
                manifest,
                archive_paths=modules,
                read_module=modules.__getitem__,
            )

    def test_archive_import_validation_accepts_a_bundled_extern_companion(self) -> None:
        files = {
            f"{MODULE_TREE_DIRNAME}/main.agl": "extern def execute() -> unit\n",
            f"{MODULE_TREE_DIRNAME}/main.py": "def execute():\n    return None\n",
        }
        manifest = PackageManifest("custom", semver.Version.parse("1.0.0"))

        validate_archive_package(
            manifest,
            archive_paths=files,
            read_module=files.__getitem__,
        )

    def test_an_archive_may_hold_only_nested_modules(self) -> None:
        files = {
            f"{MODULE_TREE_DIRNAME}/tools/text/words.agl": 'def word() -> text = "hello"\n',
            f"{MODULE_TREE_DIRNAME}/tools/text/lines.agl": (
                "import custom/tools/text/words\ndef line() -> text = words::word()\n"
            ),
        }

        validate_archive_package(
            PackageManifest("custom", semver.Version.parse("1.0.0")),
            archive_paths=files,
            read_module=files.__getitem__,
        )

    def test_archive_materialization_oserror_is_a_discipline_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        modules = {f"{MODULE_TREE_DIRNAME}/main.agl": "let value = 1\n"}
        manifest = PackageManifest("custom", semver.Version.parse("1.0.0"))

        def fail_to_create_temporary_directory(*, prefix: str) -> object:
            raise OSError(f"temporary directory unavailable for {prefix}")

        monkeypatch.setattr(
            "agnette.packages.discipline.TemporaryDirectory",
            fail_to_create_temporary_directory,
        )

        with pytest.raises(DisciplineError) as raised:
            validate_archive_package(
                manifest,
                archive_paths=modules,
                read_module=modules.__getitem__,
            )

        assert isinstance(raised.value.__cause__, OSError)

    @pytest.mark.parametrize("fixture", ("malformed_command", "reserved_command"))
    def test_rejects_malformed_or_reserved_command_path(self, fixture: str) -> None:
        with pytest.raises(DisciplineError):
            validate_package(_package(fixture))

    @pytest.mark.parametrize("alias", ("wsp", "wt"))
    def test_rejects_command_path_starting_with_a_builtin_alias(
        self, tmp_path: Path, alias: str
    ) -> None:
        package = _custom_package(tmp_path, command_path=f"{alias} launch")
        (package.module_root / "main.agl").write_text("program def main() -> unit = ()\n")

        with pytest.raises(DisciplineError):
            validate_package(package)

    @pytest.mark.parametrize("builtin", ["dev", "test"])
    def test_rejects_a_new_alias_using_a_name_older_packages_registered(
        self, tmp_path: Path, builtin: str
    ) -> None:
        package = _custom_package(tmp_path, command_path="devel")
        package = PackageInfo(
            package.root,
            PackageManifest(
                "custom",
                semver.Version.parse("1.0.0"),
                commands={"devel": CommandSpec("custom/main::main")},
                aliases={builtin: "devel"},
            ),
        )
        (package.module_root / "main.agl").write_text("program def main() -> unit = ()\n")

        with pytest.raises(DisciplineError):
            validate_package(package)

    @pytest.mark.parametrize("command", ("cp", "copy"))
    def test_accepts_command_path_matching_a_config_subcommand(
        self, tmp_path: Path, command: str
    ) -> None:
        package = _custom_package(tmp_path, command_path=command)
        (package.module_root / "main.agl").write_text("program def main() -> unit = ()\n")

        validate_package(package)

    @pytest.mark.parametrize("command_path", ("--launch", "tools --help", "tools --dry-run"))
    def test_rejects_command_path_containing_an_option(
        self, tmp_path: Path, command_path: str
    ) -> None:
        package = _custom_package(tmp_path, command_path=command_path)
        (package.module_root / "main.agl").write_text("program def main() -> unit = ()\n")

        with pytest.raises(DisciplineError):
            validate_package(package)

    @pytest.mark.parametrize(
        ("reference", "named"),
        (
            ("custom/main", "MODULE::PROGRAM"),
            ("1custom/main::main", "1custom"),
            ("custom/main::invalid/path", "'invalid/path'"),
            ("outside/main::main", "'custom/'"),
            ("custom/missing::main", r"src/missing\.agl.*'custom/main'"),
            ("custom/mian::main", "did you mean 'custom/main'"),
            ("custom/main::mian", "did you mean 'main'"),
        ),
    )
    def test_rejects_malformed_or_unavailable_program_references(
        self, tmp_path: Path, reference: str, named: str
    ) -> None:
        package = _custom_package(tmp_path, command_path="start", program=reference)
        (package.module_root / "main.agl").write_text("program def main() -> unit = ()\n")

        with pytest.raises(DisciplineError, match=named):
            validate_package(package)

    @pytest.mark.parametrize(
        "declaration",
        (
            "program def main[T]() -> unit = ()",
            "program def main() -> int = 1",
        ),
    )
    def test_rejects_registered_program_with_invalid_entry_signature(
        self, tmp_path: Path, declaration: str
    ) -> None:
        package = _custom_package(tmp_path, command_path="start")
        (package.module_root / "main.agl").write_text(f"{declaration}\n")

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_accepts_registered_program_with_inferred_unit_result(self, tmp_path: Path) -> None:
        """A registered program may leave its unit result to inference.

        ``program def`` is unit-only in the language whether the result is
        written or inferred, so an unannotated entry is a legal command target.
        """
        package = _custom_package(tmp_path, command_path="start")
        (package.module_root / "main.agl").write_text("program def main() = ()\n")

        validate_package(package)

    def test_accepts_registered_program_with_value_parameters(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path, command_path="start")
        (package.module_root / "main.agl").write_text("program def main(value: int) -> unit = ()\n")

        validate_package(package)

    def test_rejects_module_without_referenced_program(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path, command_path="start")
        (package.module_root / "main.agl").write_text("def main() -> unit = ()\n")

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_unparseable_module_and_invalid_module_filename(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path, command_path="start")
        (package.module_root / "main.agl").write_text("program def\n")

        with pytest.raises(DisciplineError):
            validate_package(package)

        (package.module_root / "main.agl").unlink()
        (package.module_root / "9invalid.agl").write_text("program def main() -> unit = ()\n")
        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_ignores_non_file_agl_matches(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "cache.agl").mkdir()

        validate_package(package)

    def test_a_path_without_packages_has_no_owner(self, tmp_path: Path) -> None:
        assert owning_package(tmp_path / "main.agl", ()) is None

    def test_maps_only_module_tree_files_to_their_owning_package(self) -> None:
        package = _package("valid")
        module = package.module_root / "review.agl"

        assert owning_package(module.parent / "nested" / ".." / "review.agl", (package,)) == package
        assert owning_package(package.root / "prompts" / "review.md", (package,)) is None
        assert (
            owning_package(
                FIXTURES / "missing_program" / "missing_program" / "main.agl", (package,)
            )
            is None
        )

    def test_prefers_the_most_specific_nested_package(self, tmp_path: Path) -> None:
        outer = PackageInfo(
            tmp_path,
            PackageManifest("outer", semver.Version.parse("1.0.0")),
        )
        inner_root = tmp_path / "outer" / "vendor"
        inner = PackageInfo(
            inner_root,
            PackageManifest("inner", semver.Version.parse("1.0.0")),
        )
        module = inner.module_root / "main.agl"
        module.parent.mkdir(parents=True)
        module.touch()

        assert owning_package(module, (outer, inner)) == inner

    def test_rejects_symlinked_module_file_escaping_module_tree(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path, command_path="start")
        outside = tmp_path / "outside.agl"
        outside.write_text("program def main() -> unit = ()\n")
        (package.module_root / "main.agl").symlink_to(outside)

        with pytest.raises(DisciplineError, match="symbolic link"):
            validate_package(package)

    def test_maps_files_under_a_symlinked_module_tree_to_their_owning_package(
        self, tmp_path: Path
    ) -> None:
        package = _custom_package(tmp_path)
        target = tmp_path / "target"
        target.mkdir()
        package.module_root.rmdir()
        package.module_root.symlink_to(target, target_is_directory=True)
        module = target / "main.agl"
        module.write_text("program def main() -> unit = ()\n")

        assert owning_package(module, (package,)) == package
        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_accepts_nonexpanding_resource_reexport_cycle(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "a.agl").write_text(
            "export std/prelude::{resource}\nexport custom/b\n"
        )
        (package.module_root / "b.agl").write_text("export custom/a\n")

        validate_package(package)

    def test_rejects_cyclic_scoped_resource_reexports_without_hanging(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "a.agl").write_text(
            "export std/prelude::{resource}\n"
            "export custom/c\n"
            "\n"
            "scope Loop\n"
            "  export custom/b\n"
            "end Loop\n"
        )
        (package.module_root / "b.agl").write_text("scope Loop\n  export custom/a\nend Loop\n")
        (package.module_root / "c.agl").write_text("let value = 1\n")

        with (
            fail_if_slow("resource re-export resolution did not terminate"),
            pytest.raises(DisciplineError),
        ):
            validate_package(package)

    def test_rejects_missing_resource_through_a_scoped_using_alias(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text(
            "scope Assets\n"
            "  import std/prelude::{resource as asset, resource-dir as assets}\n"
            "  let root = assets()\n"
            '  let prompt = asset("prompts/missing.md")\n'
            "end Assets\n"
            "\n"
            "program def main() -> unit = ()\n"
        )

        with pytest.raises(DisciplineError, match=r"main\.agl:4:16"):
            validate_package(package)

    def test_rejects_missing_resource_through_an_open_alias(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text(
            "use Assets::asset as load\n"
            "\n"
            "scope Assets\n"
            "  import std/prelude::{resource as asset}\n"
            "end Assets\n"
            "\n"
            'let prompt = load("prompts/missing.md")\n'
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    @pytest.mark.parametrize(
        "use_declaration",
        (
            "use Assets::*",
            "use Assets::* hiding directories",
            "use Assets::{absent, asset as load}",
        ),
    )
    def test_resource_use_selection_modes_are_tracked(
        self, tmp_path: Path, use_declaration: str
    ) -> None:
        package = _custom_package(tmp_path)
        called = "asset" if use_declaration != "use Assets::{absent, asset as load}" else "load"
        (package.module_root / "main.agl").write_text(
            f"{use_declaration}\n"
            "scope Assets\n"
            "  import std/prelude::{resource as asset, resource-dir as directories}\n"
            "end Assets\n"
            f'let prompt = {called}("prompts/missing.md")\n'
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_resource_open_without_resource_members_is_ignored(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text(
            "use Empty::*\n\nscope Empty\n  def value() -> unit = ()\nend Empty\n"
        )

        validate_package(package)

    @pytest.mark.parametrize(
        ("declaration", "call", "inherited"),
        (
            ("scope S\n  record resource\n    value: text\nend S", "S::resource", ""),
            ("enum Value | resource(value: text)", "Value::resource", ""),
            (
                "scope S\n  exception resource\n    value: text\nend S",
                "S::resource",
                ', message = "m"',
            ),
            ("scope S\n  record resource-dir\n    value: text\nend S", "S::resource-dir", ""),
            ("enum Value | resource-dir(value: text)", "Value::resource-dir", ""),
            (
                "scope S\n  exception resource-dir\n    value: text\nend S",
                "S::resource-dir",
                ', message = "m"',
            ),
        ),
    )
    def test_accepts_qualified_constructor_named_like_resource_builtin(
        self, tmp_path: Path, declaration: str, call: str, inherited: str
    ) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text(
            f'{declaration}\nlet value = {call}(value = "not/a/resource"{inherited})\n'
        )

        validate_package(package)

    def test_accepts_resource_alias_shadowed_by_a_function_parameter(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text(
            "import std/prelude::{resource as asset}\n"
            'def use(asset: (text) -> text) -> text = asset("not/a/resource")\n'
        )

        validate_package(package)

    @pytest.mark.parametrize("binding", ("let", "var"))
    def test_accepts_resource_alias_shadowed_by_a_local_binding(
        self, tmp_path: Path, binding: str
    ) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text(
            "import std/prelude::{resource as asset}\n"
            "def main() -> text =\n"
            f"  {binding} asset = fn(path: text) => path\n"
            '  asset("not/a/resource")\n'
        )

        validate_package(package)

    def test_accepts_resource_alias_shadowed_inside_a_nested_block(self, tmp_path: Path) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text(
            "import std/prelude::{resource as asset}\n"
            "def load(path: text) -> text = path\n"
            "program def main() -> unit =\n"
            "  if true =>\n"
            "    let asset = load\n"
            '    std/prelude::print(asset("not/a/resource"))\n'
            "  else => ()\n"
        )

        validate_package(package)

    def test_accepts_qualified_function_declared_with_a_resource_builtin_name(
        self, tmp_path: Path
    ) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text("def resource(path: text) -> text = path\n")

        validate_package(package)

    def test_accepts_scoped_enum_constructor_shadowing_resource_import(
        self, tmp_path: Path
    ) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "main.agl").write_text(
            "scope Types\n"
            "\n"
            "  scope Value\n"
            "    import std/prelude::{resource}\n"
            "  end Value\n"
            "\n"
            "  enum Value | resource(value: text)\n"
            "end Types\n"
            "\n"
            'let value = Types::Value::resource(value = "not/a/resource")\n'
        )

        validate_package(package)

    def test_rejects_missing_resource_reexported_by_dependency(self, tmp_path: Path) -> None:
        dependency_root = tmp_path / "dependency"
        (dependency_root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        dependency = PackageInfo(
            dependency_root,
            PackageManifest("helpers", semver.Version.parse("1.0.0")),
        )
        (dependency.module_root / "assets.agl").write_text(
            "export std/prelude::{resource as asset}\n"
        )
        consumer = _custom_package(
            tmp_path / "consumer",
            dependencies={"helpers": DependencySpec(semver.Version.parse("1.0.0"))},
        )
        (consumer.module_root / "main.agl").write_text(
            'import helpers/assets::{asset as load}\nlet prompt = load("prompts/missing.md")\n'
        )

        with pytest.raises(DisciplineError, match="missing.md"):
            validate_package(consumer, dependency_packages=(dependency,))

    def test_rejects_unparseable_dependency_module_reached_by_an_import(
        self, tmp_path: Path
    ) -> None:
        dependency_root = tmp_path / "dependency"
        (dependency_root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        dependency = PackageInfo(
            dependency_root,
            PackageManifest("helpers", semver.Version.parse("1.0.0")),
        )
        (dependency.module_root / "assets.agl").write_text("export ???\n")
        consumer = _custom_package(
            tmp_path / "consumer",
            dependencies={"helpers": DependencySpec(semver.Version.parse("1.0.0"))},
        )
        (consumer.module_root / "main.agl").write_text("import helpers/assets\n")

        with pytest.raises(DisciplineError):
            validate_package(consumer, dependency_packages=(dependency,))

    def test_rejects_missing_resource_through_a_scoped_alias_reexport_chain(
        self, tmp_path: Path
    ) -> None:
        package = _custom_package(tmp_path)
        (package.module_root / "resources.agl").write_text(
            "scope Assets\n  export std/prelude::{resource as asset}\nend Assets\n"
        )
        (package.module_root / "facade.agl").write_text(
            "export custom/resources::{Assets::asset}\n"
        )
        (package.module_root / "main.agl").write_text(
            "import custom/facade::{Assets::asset as load}\n"
            'let prompt = load("prompts/missing.md")\n'
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    @pytest.mark.parametrize(
        "manifest",
        (
            '[package]\nname = "custom"\nversion = "1.0.0"\nrelease-channel = "beta"\n',
            'unexpected = true\n\n[package]\nname = "custom"\nversion = "1.0.0"\n',
            (
                '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
                '[dependencies]\nhelpers = { version = "1.0.0", optional = true }\n'
            ),
            (
                '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
                '[commands]\nlaunch = { program = "custom/main::main", summary = "Launch" }\n'
            ),
        ),
    )
    def test_rejects_a_manifest_field_the_schema_does_not_define(
        self, tmp_path: Path, manifest: str
    ) -> None:
        """An authored manifest is input: a field AgM cannot act on is an error."""
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(manifest, encoding="utf-8")
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            "program def main() -> unit = ()\n", encoding="utf-8"
        )
        package = package_info(root)

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_invalid_utf8_referenced_source_fixture(self) -> None:
        with pytest.raises(DisciplineError):
            validate_package(_package("invalid_utf8_source"))


def _use_temp_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run ``agm pkg check`` from *tmp_path*, outside any project, with an empty home."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)


class TestPackageCheckCommand:
    """``agm pkg check`` must apply full package discipline, not only structure."""

    def test_accepts_a_package_that_satisfies_discipline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "custom/main::main" }\n',
            encoding="utf-8",
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            "program def main() -> unit = ()\n", encoding="utf-8"
        )
        _use_temp_home(monkeypatch, tmp_path)

        check_command.run(PkgCheckArgs(directory=str(root)))

    def test_reports_a_manifest_field_the_schema_does_not_define(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "custom/main::main", summary = "Launch" }\n',
            encoding="utf-8",
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            "program def main() -> unit = ()\n", encoding="utf-8"
        )
        _use_temp_home(monkeypatch, tmp_path)

        with pytest.raises(SystemExit) as raised:
            check_command.run(PkgCheckArgs(directory=str(root)))

        assert raised.value.code == 1

    def test_accepts_a_source_declared_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n', encoding="utf-8"
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            '@command("launch")\nprogram def main() -> unit = ()\n', encoding="utf-8"
        )
        _use_temp_home(monkeypatch, tmp_path)

        check_command.run(PkgCheckArgs(directory=str(root)))

    def test_accepts_an_alias_targeting_a_program_registered_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands.devel]\ndoc = "Development workflows"\n\n'
            '[aliases]\nrev = "devel review"\n',
            encoding="utf-8",
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            '@command("devel review")\nprogram def review() -> unit = ()\n', encoding="utf-8"
        )
        _use_temp_home(monkeypatch, tmp_path)

        check_command.run(PkgCheckArgs(directory=str(root)))

        package = PackageInfo(
            root=root, manifest=load_manifest(root / "package.toml", commands_complete=False)
        )
        merged = package_with_source_commands(package)
        assert expanded_commands(merged.manifest)["rev"].program == "custom/main::review"

    def test_rejects_a_genuinely_empty_command_group(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands.devel]\ndoc = "Development workflows"\n',
            encoding="utf-8",
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            "program def main() -> unit = ()\n", encoding="utf-8"
        )
        _use_temp_home(monkeypatch, tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(PkgCheckArgs(directory=str(root)))

        assert exc_info.value.code == 1

    def test_rejects_a_command_path_declared_by_both_manifest_and_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "custom/other::main" }\n',
            encoding="utf-8",
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            '@command("launch")\nprogram def main() -> unit = ()\n', encoding="utf-8"
        )
        _use_temp_home(monkeypatch, tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(PkgCheckArgs(directory=str(root)))

        assert exc_info.value.code == 1

    def test_rejects_a_command_program_the_package_does_not_define(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        package = _custom_package(tmp_path, command_path="launch")
        (package.root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "custom/main::main" }\n',
            encoding="utf-8",
        )
        (package.module_root / "main.agl").write_text(
            "program def other() -> unit = ()\n", encoding="utf-8"
        )
        _use_temp_home(monkeypatch, tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(PkgCheckArgs(directory=str(package.root)))

        assert exc_info.value.code == 1

    def test_rejects_a_module_importing_a_package_module_that_is_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        package = _custom_package(tmp_path)
        (package.root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n', encoding="utf-8"
        )
        (package.module_root / "main.agl").write_text("import custom/missing\n", encoding="utf-8")
        _use_temp_home(monkeypatch, tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(PkgCheckArgs(directory=str(package.root)))

        assert exc_info.value.code == 1


class TestManifestConfigDiscipline:
    """The manifest ``[config]`` table: registered command tables and leaves."""

    @staticmethod
    def _write(root: Path, manifest: str, module_source: str) -> PackageInfo:
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(manifest, encoding="utf-8")
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(module_source, encoding="utf-8")
        return package_info(root)

    def test_accepts_a_root_engine_leaf_and_a_bare_param_spelling(self, tmp_path: Path) -> None:
        """A module-level binding that is not a ``@param`` contributes no spelling."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            "[config]\ntrace = true\nverbose = false\n",
            "let internal = 1\n@param let verbose: bool = false\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_accepts_a_group_and_command_table(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands.devel]\ndoc = "Development workflows"\n\n'
            '[commands."devel review"]\nprogram = "custom/main::main"\n\n'
            '[config.devel]\ntimeout = "1h"\n\n'
            "[config.devel.review]\nverbose = true\n",
            "@param let verbose: bool = false\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_accepts_an_alias_path_table(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands.devel]\ndoc = "Development workflows"\n\n'
            '[commands."devel review"]\nprogram = "custom/main::main"\n\n'
            '[aliases]\nrev = "devel review"\n\n'
            "[config.rev]\nverbose = true\n",
            "@param let verbose: bool = false\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_accepts_a_source_registered_command_table(self, tmp_path: Path) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands.devel]\ndoc = "Development workflows"\n\n'
            "[config.devel.review]\nverbose = true\n",
            encoding="utf-8",
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            "@param let verbose: bool = false\n"
            '@command("devel review")\n'
            "program def review() -> unit = ()\n",
            encoding="utf-8",
        )
        package = PackageInfo(
            root=root, manifest=load_manifest(root / "package.toml", commands_complete=False)
        )
        merged = package_with_source_commands(package)

        validate_package(merged)

    def test_accepts_an_inline_table_leaf_naming_a_param(self, tmp_path: Path) -> None:
        """A dict-shaped leaf is not mistaken for a nested command table."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            "[config]\noptions = { retries = 3 }\n",
            "@param let options: json = {}\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_accepts_a_dependency_or_std_param_spelling(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_whole_stdlib(monkeypatch)
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\n"http-timeout" = "30s"\n"http.http-timeout" = "30s"\n'
            '"std.http.http-timeout" = "30s"\n',
            "import std/http\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    @pytest.mark.parametrize(
        "leaf",
        ["steps", "main.refine.steps", "custom.main.refine.steps"],
        ids=["bare", "module_suffix", "full"],
    )
    def test_accepts_a_function_param_spelling(self, tmp_path: Path, leaf: str) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            f'[config]\n"{leaf}" = 3\n',
            "def refine(@param steps: int = 1) -> int = steps\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_accepts_a_scoped_function_param_spelling(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\n"main.Sc.deep.depth" = 3\n',
            "scope Sc\n  def deep(@param depth: int = 1) -> int = depth\nend Sc\n\n"
            "program def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_accepts_every_parameter_kind_in_one_config(self, tmp_path: Path) -> None:
        """Program argument, module and function ``@param``, and engine names all validate."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands."launch it"]\nprogram = "custom/main::main"\n\n'
            '[config.launch.it]\ntarget = "x"\n\n'
            '[config]\nverbose = true\nsteps = 2\ntimeout = "1h"\n',
            "@param let verbose: bool = false\n"
            "def refine(@param steps: int = 1) -> int = steps\n"
            'program def main(target: text = "") -> unit = ()\n',
        )

        validate_package(package)

    def test_rejects_an_unknown_leaf_beside_function_params(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\n"refine.bogus" = 3\n',
            "def refine(@param steps: int = 1) -> int = steps\nprogram def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_the_function_name_alone_as_a_qualifier(self, tmp_path: Path) -> None:
        """``refine.steps`` is no spelling: the module path precedes the function path."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\n"refine.steps" = 3\n',
            "def refine(@param steps: int = 1) -> int = steps\nprogram def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_a_function_route_table(self, tmp_path: Path) -> None:
        """A function route is not a registered command, so it is no nested table."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            "[config.refine]\nsteps = 3\n",
            "def refine(@param steps: int = 1) -> int = steps\nprogram def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_accepts_the_documented_config_example(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ``[config]`` example in ``docs/commands/pkg.md`` validates as written."""
        use_whole_stdlib(monkeypatch)
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands.devel]\ndoc = "Development workflows"\n\n'
            '[commands."devel review"]\nprogram = "custom/main::main"\n\n'
            "[config]\n"
            "trace = true\n"
            '"std.http.http-timeout" = "30s"\n\n'
            "[config.devel]\n"
            'timeout = "1h"\n\n'
            "[config.devel.review]\n"
            'agent = "claude/opus"\n',
            "import std/http\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_rejects_an_unregistered_nested_table(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config.missing]\ntimeout = "1h"\n',
            "program def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_a_word_that_is_both_a_command_and_an_engine_key(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands.timeout]\ndoc = "Timeout tools"\n\n'
            '[commands."timeout run"]\nprogram = "custom/main::main"\n\n'
            '[config]\ntimeout = "1h"\n',
            "program def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_validates_engine_values_with_environment_variables_expanded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\ntimeout = "$TASK_TIMEOUT"\n',
            "program def main() -> unit = ()\n",
        )

        monkeypatch.setenv("TASK_TIMEOUT", "1h")
        validate_package(package)

        monkeypatch.setenv("TASK_TIMEOUT", "not-a-duration")
        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_a_bad_timeout_value(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\ntimeout = "not-a-duration"\n',
            "program def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    @pytest.mark.parametrize(("value", "valid"), [("0", True), ("3", True), ("-1", False)])
    def test_parse_error_retries_must_not_be_negative(
        self, tmp_path: Path, value: str, valid: bool
    ) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            f"[config]\nparse-error-retries = {value}\n",
            "program def main() -> unit = ()\n",
        )

        if valid:
            validate_package(package)
        else:
            with pytest.raises(DisciplineError):
                validate_package(package)

    def test_accepts_numeric_and_blank_timeout_values(self, tmp_path: Path) -> None:
        """A manifest ``timeout`` leaf follows the host's config-file normalization.

        A positive int/float is a duration in seconds; a blank string, like a
        non-positive number, is treated as absent -- neither is an error.
        """
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            "[config]\ntimeout = 60\n",
            "program def main() -> unit = ()\n",
        )
        validate_package(package)

        package = self._write(
            tmp_path / "package_float",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            "[config]\ntimeout = 1.5\n",
            "program def main() -> unit = ()\n",
        )
        validate_package(package)

        package = self._write(
            tmp_path / "package_blank",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\ntimeout = ""\n',
            "program def main() -> unit = ()\n",
        )
        validate_package(package)

    @pytest.mark.parametrize(
        ("leaf", "valid"),
        [
            ("timeout = 0", True),
            ("timeout = -5", True),
            ('trace-file = "  "', True),
            ('sandbox = "Native"', True),
            ('sandbox = "native"', True),
            ('agent = "claude"', True),
            ('sandbox = "NoSuchSandbox"', False),
            ('timeout = "not-a-duration"', False),
            ('timeout = "0"', False),
        ],
    )
    def test_manifest_engine_leaves_follow_config_file_decoding(
        self, tmp_path: Path, leaf: str, valid: bool
    ) -> None:
        """Non-positive/blank ``Option[text]`` leaves are absent; enum-typed ones decode."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            f"[config]\n{leaf}\n",
            "program def main() -> unit = ()\n",
        )

        if valid:
            validate_package(package)
        else:
            with pytest.raises(DisciplineError):
                validate_package(package)

    @pytest.mark.parametrize(
        "leaf",
        ["timeout = true", "timeout = [1]", "timeout = { a = 1 }", "trace-file = true"],
    )
    def test_rejects_a_mistyped_option_text_leaf(self, tmp_path: Path, leaf: str) -> None:
        """A non-string, non-numeric ``timeout``/``trace-file`` is an error, not absence."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            f"[config]\n{leaf}\n",
            "program def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_a_bad_agent_value(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\nagent = { agent = "claude" }\n',
            "program def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_an_unknown_leaf(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            "[config]\nnot-a-known-setting = 1\n",
            "program def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError, match="known keys: 'start'"):
            validate_package(package)

    def test_accepts_a_program_argument_at_every_level_it_is_reached_from(
        self, tmp_path: Path
    ) -> None:
        """An argument's name is a leaf of its command's, its groups' and the root table."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands."tools review"]\nprogram = "custom/main::main"\n\n'
            "[config]\nlimit = 1\n\n[config.tools]\nlimit = 2\n\n"
            "[config.tools.review]\nlimit = 3\n",
            "program def main(limit: int = 1) -> unit = ()\n",
        )

        validate_package(package)

    def test_an_argument_spelling_shadows_an_engine_setting_leaf(self, tmp_path: Path) -> None:
        """A value only the argument can decode is not decoded as the engine setting."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            "[config]\nagent = 5\n",
            "program def main(agent: int = 1) -> unit = ()\n",
        )

        validate_package(package)

    def test_accepts_an_argument_under_its_opt_name_spelling(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            "[config]\nmax-items = 5\n",
            'program def main(@opt-name("max-items") n: int = 1) -> unit = ()\n',
        )

        validate_package(package)

    def test_rejects_an_argument_leaf_outside_the_commands_that_reach_it(
        self, tmp_path: Path
    ) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n'
            'other = { program = "custom/main::other" }\n\n'
            "[config.other]\nlimit = 1\n",
            "program def main(limit: int = 1) -> unit = ()\nprogram def other() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_a_positional_only_argument_leaf(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            "[config]\nvalue = 1\n",
            "program def main(@arg-pos value: int) -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_a_word_that_is_both_a_command_and_a_param_spelling(
        self, tmp_path: Path
    ) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands."verbose sub"]\nprogram = "custom/main::main"\n\n'
            "[config]\nverbose = true\n",
            "@param let verbose: bool = false\nprogram def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_a_param_spelling_shadows_an_engine_setting_leaf(self, tmp_path: Path) -> None:
        """A word a ``@param`` spells is decoded per program, not as the engine setting."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\ntimeout = "never"\n',
            '@param let timeout: text = "x"\nprogram def main() -> unit = ()\n',
        )

        validate_package(package)

    def test_accepts_the_qualified_engine_setting_spelling(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\n"std.config.timeout" = "5s"\n',
            "program def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_rejects_an_invalid_value_for_the_qualified_engine_setting_spelling(
        self, tmp_path: Path
    ) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\n"std.config.timeout" = "not-a-duration"\n',
            "program def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_accepts_the_packages_own_dotted_param_spellings(self, tmp_path: Path) -> None:
        """A package's own module addresses its ``@param`` bindings by dotted spelling too."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\n"main.verbose" = true\n"custom.main.verbose" = true\n',
            "@param let verbose: bool = false\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_accepts_an_implicit_group_table(self, tmp_path: Path) -> None:
        """A group with no manifest entry of its own, implied by a descendant command."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands."devel review"]\nprogram = "custom/main::main"\n\n'
            "[config.devel]\nverbose = true\n",
            "@param let verbose: bool = false\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_accepts_an_alias_to_a_group_descendant_table(self, tmp_path: Path) -> None:
        """An alias to a group addresses that group's descendants too."""
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands.devel]\ndoc = "Development workflows"\n\n'
            '[commands."devel review"]\nprogram = "custom/main::main"\n\n'
            '[aliases]\ndv = "devel"\n\n'
            "[config.dv.review]\nverbose = true\n",
            "@param let verbose: bool = false\nprogram def main() -> unit = ()\n",
        )

        validate_package(package)

    def test_rejects_an_unregistered_table_nested_under_a_registered_group(
        self, tmp_path: Path
    ) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands.devel]\ndoc = "Development workflows"\n\n'
            '[commands."devel review"]\nprogram = "custom/main::main"\n\n'
            "[config.devel.missing]\nverbose = true\n",
            "@param let verbose: bool = false\nprogram def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_a_registered_command_word_with_a_non_table_value(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\ndevel = { program = "custom/main::main" }\n\n'
            "[config]\ndevel = true\n",
            "program def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_rejects_an_unimported_std_modules_param_spelling(self, tmp_path: Path) -> None:
        package = self._write(
            tmp_path / "package",
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::main" }\n\n'
            '[config]\n"http-timeout" = "30s"\n',
            "program def main() -> unit = ()\n",
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_archive_validation_rejects_a_bad_config_leaf(self) -> None:
        modules = {f"{MODULE_TREE_DIRNAME}/main.agl": "program def main() -> unit = ()\n"}
        manifest = PackageManifest(
            "custom",
            semver.Version.parse("1.0.0"),
            commands={"start": CommandSpec("custom/main::main")},
            config={"not-a-known-setting": 1},
        )

        with pytest.raises(DisciplineError):
            validate_archive_package(
                manifest,
                archive_paths=modules,
                read_module=modules.__getitem__,
            )


class TestParamSpellingCollisions:
    """Named-module ``@param``s of one registered program's closure share no full spelling."""

    _MANIFEST = (
        '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
        '[commands]\nstart = { program = "custom/main::main" }\n'
    )

    @classmethod
    def _write(cls, root: Path, main: str, a: str) -> PackageInfo:
        modules = {"main": main, "a": a, "a/refine": "@param let x: int = 2\n"}
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(cls._MANIFEST, encoding="utf-8")
        for module, source in modules.items():
            path = root / MODULE_TREE_DIRNAME / f"{module}.agl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        return package_info(root)

    @pytest.mark.parametrize(
        "colliding",
        [
            "def refine(@param x: int = 1) -> int = x\n",
            "scope refine\n  @param let x: int = 1\nend refine\n",
        ],
        ids=["function", "scope"],
    )
    def test_rejects_colliding_routes_reached_by_a_registered_program(
        self, tmp_path: Path, colliding: str
    ) -> None:
        package = self._write(
            tmp_path / "package",
            "import custom/a\nimport custom/a/refine\nprogram def main() -> unit = ()\n",
            colliding,
        )

        with pytest.raises(DisciplineError):
            validate_package(package)

    def test_accepts_colliding_routes_no_registered_program_reaches_together(
        self, tmp_path: Path
    ) -> None:
        package = self._write(
            tmp_path / "package",
            "import custom/a\nprogram def main() -> unit = ()\n",
            "def refine(@param x: int = 1) -> int = x\n",
        )

        validate_package(package)

    def test_archive_validation_rejects_colliding_routes(self) -> None:
        modules = {
            f"{MODULE_TREE_DIRNAME}/main.agl": (
                "import custom/a\nimport custom/a/refine\nprogram def main() -> unit = ()\n"
            ),
            f"{MODULE_TREE_DIRNAME}/a.agl": "def refine(@param x: int = 1) -> int = x\n",
            f"{MODULE_TREE_DIRNAME}/a/refine.agl": "@param let x: int = 2\n",
        }
        manifest = PackageManifest(
            "custom",
            semver.Version.parse("1.0.0"),
            commands={"start": CommandSpec("custom/main::main")},
        )

        with pytest.raises(DisciplineError):
            validate_archive_package(
                manifest, archive_paths=modules, read_module=modules.__getitem__
            )


class TestInheritAddressDiscipline:
    """``@inherit`` addresses resolve against visible commands and the target's spellings."""

    _TARGET = (
        "import custom/helpers\n"
        "@param let rounds: int = 1\n"
        "def refine(@param steps: int = 1) -> int = steps\n"
        "program def review(limit: int = 1) -> unit = ()\n"
    )
    _HELPERS = "@param let depth: int = 1\n"
    _UNRELATED = "@param let elsewhere: int = 1\n"
    _TOOLS = {
        "tools": CommandSpec(doc="Tools"),
        "tools review": CommandSpec("custom/target::review"),
    }

    @staticmethod
    def _inheriting(address: str) -> str:
        return f'program def start(@inherit("{address}") value: int = 1) -> unit = ()\n'

    @staticmethod
    def _tree(
        root: Path,
        name: str,
        modules: dict[str, str],
        *,
        commands: dict[str, CommandSpec] | None = None,
        dependencies: tuple[str, ...] = (),
    ) -> PackageInfo:
        package = PackageInfo(
            root,
            PackageManifest(
                name,
                semver.Version.parse("1.0.0"),
                commands=commands or {},
                dependencies={
                    dependency: DependencySpec(semver.Version.parse("1.0.0"))
                    for dependency in dependencies
                },
            ),
        )
        package.module_root.mkdir(parents=True)
        for module, source in modules.items():
            (package.module_root / f"{module}.agl").write_text(source, encoding="utf-8")
        return package

    def _own(self, tmp_path: Path, address: str) -> PackageInfo:
        return self._tree(
            tmp_path / "custom",
            "custom",
            {
                "main": self._inheriting(address),
                "target": self._TARGET,
                "helpers": self._HELPERS,
                "unrelated": self._UNRELATED,
            },
            commands={**self._TOOLS, "start": CommandSpec("custom/main::start")},
        )

    def _dependency(self, tmp_path: Path, *, target: str | None = None) -> PackageInfo:
        modules = {"target": target or self._TARGET.replace("custom/", "tools-pkg/")}
        modules |= {"helpers": self._HELPERS, "unrelated": self._UNRELATED}
        return self._tree(
            tmp_path / "tools-pkg",
            "tools-pkg",
            modules,
            commands={
                "tools": CommandSpec(doc="Tools"),
                "tools review": CommandSpec("tools-pkg/target::review"),
            },
        )

    def _consumer(
        self,
        tmp_path: Path,
        address: str,
        *,
        imports: str = "",
        dependencies: tuple[str, ...] = ("tools-pkg",),
    ) -> PackageInfo:
        return self._tree(
            tmp_path / "consumer",
            "consumer",
            {"main": imports + self._inheriting(address)},
            commands={"start": CommandSpec("consumer/main::start")},
            dependencies=dependencies,
        )

    @pytest.mark.parametrize(
        "leaf",
        [
            "limit",
            "rounds",
            "target.rounds",
            "custom.target.rounds",
            "steps",
            "target.refine.steps",
            "depth",
            "helpers.depth",
            "timeout",
            "agent",
        ],
        ids=lambda leaf: leaf,
    )
    def test_accepts_every_member_of_the_targets_superset(self, tmp_path: Path, leaf: str) -> None:
        validate_package(self._own(tmp_path, f"tools.review.{leaf}"))

    @pytest.mark.parametrize(
        "address",
        ["tools.review.bogus", "tools.review.elsewhere", "tools.review.value"],
        ids=["unknown", "outside_the_target_closure", "other_programs_argument"],
    )
    def test_rejects_a_leaf_outside_the_targets_superset(
        self, tmp_path: Path, address: str
    ) -> None:
        with pytest.raises(DisciplineError, match="'limit'"):
            validate_package(self._own(tmp_path, address))

    @pytest.mark.parametrize("leaf", ["knob", "std.knob.knob"], ids=["bare", "qualified"])
    def test_rejects_a_param_only_the_injected_prelude_reaches(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        leaf: str,
    ) -> None:
        # A run-time closure follows source imports only, so a std module the
        # prelude exports declares no parameter of the target program.
        stdlib = write_small_stdlib(tmp_path / "stdlib")
        modules = stdlib / MODULE_TREE_DIRNAME
        (modules / "knob.agl").write_text("@param let knob: int = 1\n", encoding="utf-8")
        prelude = modules / "prelude.agl"
        prelude.write_text(
            prelude.read_text(encoding="utf-8") + "export std/knob\n", encoding="utf-8"
        )
        monkeypatch.setattr(stdlib_locator, "shipped_stdlib_root", lambda: stdlib)
        validate_package(self._own(tmp_path / "control", "tools.review.limit"))

        with pytest.raises(DisciplineError):
            validate_package(self._own(tmp_path, f"tools.review.{leaf}"))

    @pytest.mark.parametrize(
        "address",
        ["nope.limit", "tools.reveiw.limit", "tools.limit", "tools.review"],
        ids=["unregistered", "mistyped", "group_only", "no_leaf"],
    )
    def test_rejects_an_address_without_a_registered_program_prefix(
        self, tmp_path: Path, address: str
    ) -> None:
        with pytest.raises(DisciplineError):
            validate_package(self._own(tmp_path, address))

    @pytest.mark.parametrize(
        "address",
        ["nope.limit", "tools.review.bogus"],
        ids=["unregistered_command", "unknown_leaf"],
    )
    def test_locates_a_rejected_address_at_its_argument(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, address: str
    ) -> None:
        monkeypatch.chdir(tmp_path)

        with pytest.raises(DisciplineError) as error:
            validate_package(self._own(tmp_path, address))

        assert str(error.value).startswith(f"custom/{MODULE_TREE_DIRNAME}/main.agl:1:28: ")

    def test_accepts_an_alias_path_prefix(self, tmp_path: Path) -> None:
        package = self._own(tmp_path, "rev.limit")
        manifest = replace(package.manifest, aliases={"rev": "tools review"})

        validate_package(replace(package, manifest=manifest))

    @pytest.mark.parametrize("imported", [False, True], ids=["not_imported", "imported"])
    @pytest.mark.parametrize(
        "leaf", ["limit", "rounds", "tools-pkg.target.rounds", "steps", "depth", "timeout"]
    )
    def test_accepts_a_declared_dependencys_command(
        self, tmp_path: Path, leaf: str, imported: bool
    ) -> None:
        imports = "import tools-pkg/target\n" if imported else ""
        consumer = self._consumer(tmp_path, f"tools.review.{leaf}", imports=imports)

        validate_package(consumer, dependency_packages=(self._dependency(tmp_path),))

    @pytest.mark.parametrize("imported", [False, True], ids=["not_imported", "imported"])
    @pytest.mark.parametrize("leaf", ["bogus", "elsewhere"])
    def test_rejects_a_leaf_outside_a_dependency_targets_superset(
        self, tmp_path: Path, leaf: str, imported: bool
    ) -> None:
        imports = "import tools-pkg/target\n" if imported else ""
        consumer = self._consumer(tmp_path, f"tools.review.{leaf}", imports=imports)

        with pytest.raises(DisciplineError):
            validate_package(consumer, dependency_packages=(self._dependency(tmp_path),))

    def test_rejects_the_command_of_a_mounted_but_undeclared_dependency(
        self, tmp_path: Path
    ) -> None:
        consumer = self._consumer(tmp_path, "tools.review.limit", dependencies=())

        with pytest.raises(DisciplineError):
            validate_package(consumer, dependency_packages=(self._dependency(tmp_path),))

    def test_rejects_a_dependency_program_that_does_not_exist(self, tmp_path: Path) -> None:
        dependency = self._dependency(tmp_path, target="program def other() -> unit = ()\n")
        consumer = self._consumer(tmp_path, "tools.review.limit")

        with pytest.raises(DisciplineError, match="tools-pkg") as error:
            validate_package(consumer, dependency_packages=(dependency,))

        main = consumer.module_root / "main.agl"
        assert str(error.value).startswith(f"{display_path(main)}:1:28: ")
        assert "tools.review.limit" in str(error.value)

    def test_attributes_an_unresolvable_dependency_target_to_the_dependency(
        self, tmp_path: Path
    ) -> None:
        dependency = self._dependency(
            tmp_path, target="program def review(limit: int = 1) -> unit = missing_name\n"
        )
        consumer = self._consumer(tmp_path, "tools.review.limit")

        with pytest.raises(DisciplineError, match="'tools-pkg'"):
            validate_package(consumer, dependency_packages=(dependency,))

    def test_accepts_several_addresses_naming_one_program(self, tmp_path: Path) -> None:
        consumer = self._consumer(tmp_path, "tools.review.limit")
        main = consumer.module_root / "main.agl"
        main.write_text(
            'program def start(@inherit("tools.review.limit", "tools.review.depth") v: int = 1) '
            "-> unit = ()\n"
            'program def stop(@inherit("tools.review.rounds") w: int = 1) -> unit = ()\n',
            encoding="utf-8",
        )

        validate_package(consumer, dependency_packages=(self._dependency(tmp_path),))

    @pytest.mark.parametrize("address", ["tools.limit", "tools.review"], ids=["group", "command"])
    def test_rejects_an_address_without_a_program_command_and_key(
        self, tmp_path: Path, address: str
    ) -> None:
        with pytest.raises(DisciplineError, match="tools"):
            validate_package(self._own(tmp_path, address))

    def test_archive_validation_checks_the_addresses(self) -> None:
        def validate(address: str) -> None:
            modules = {
                f"{MODULE_TREE_DIRNAME}/main.agl": self._inheriting(address),
                f"{MODULE_TREE_DIRNAME}/target.agl": self._TARGET,
                f"{MODULE_TREE_DIRNAME}/helpers.agl": self._HELPERS,
            }
            manifest = PackageManifest(
                "custom",
                semver.Version.parse("1.0.0"),
                commands={**self._TOOLS, "start": CommandSpec("custom/main::start")},
            )
            validate_archive_package(
                manifest, archive_paths=modules, read_module=modules.__getitem__
            )

        validate("tools.review.depth")
        for address in ("tools.review.bogus", "nope.limit"):
            with pytest.raises(DisciplineError) as error:
                validate(address)
            # Located in the archive, not in the temporary tree it is checked from.
            assert str(error.value).startswith(f"{MODULE_TREE_DIRNAME}/main.agl:1:28: ")

    def test_pkg_check_rejects_an_unregistered_address(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        package = self._own(tmp_path, "nope.limit")
        (package.root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nstart = { program = "custom/main::start" }\n',
            encoding="utf-8",
        )
        _use_temp_home(monkeypatch, tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(PkgCheckArgs(directory=str(package.root)))

        assert exc_info.value.code == 1


class TestManifestConfigCheckCommand:
    """``agm pkg check`` applies ``[config]`` discipline end to end."""

    def test_accepts_a_package_with_valid_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "custom/main::main" }\n\n'
            "[config]\ntrace = true\n",
            encoding="utf-8",
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            "program def main() -> unit = ()\n", encoding="utf-8"
        )
        _use_temp_home(monkeypatch, tmp_path)

        check_command.run(PkgCheckArgs(directory=str(root)))

    def test_accepts_config_leaves_of_every_parameter_kind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "custom/main::main" }\n\n'
            '[config]\ntrace = true\nverbose = false\nsteps = 2\n"main.refine.steps" = 3\n'
            '\n[config.launch]\ntarget = "x"\n',
            encoding="utf-8",
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            "@param let verbose: bool = false\n"
            "def refine(@param steps: int = 1) -> int = steps\n"
            'program def main(target: text = "") -> unit = ()\n',
            encoding="utf-8",
        )
        _use_temp_home(monkeypatch, tmp_path)

        check_command.run(PkgCheckArgs(directory=str(root)))

    def test_rejects_a_package_with_an_unknown_config_leaf(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "package"
        (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (root / "package.toml").write_text(
            '[package]\nname = "custom"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "custom/main::main" }\n\n'
            "[config]\nnot-a-known-setting = 1\n",
            encoding="utf-8",
        )
        (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
            "program def main() -> unit = ()\n", encoding="utf-8"
        )
        _use_temp_home(monkeypatch, tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(PkgCheckArgs(directory=str(root)))

        assert exc_info.value.code == 1


def test_an_unknown_manifest_field_names_the_manifest(tmp_path: Path) -> None:
    root = tmp_path / "package"
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        "program def main() -> unit = ()\n", encoding="utf-8"
    )
    manifest = root / "package.toml"
    manifest.write_text(
        '[package]\nname = "custom"\nversion = "1.0.0"\nbogus = 1\n', encoding="utf-8"
    )

    with pytest.raises(DisciplineError) as error:
        validate_package(package_info(root))

    assert display_path(manifest) in str(error.value)


_UNIT_PROGRAM = "program def main() -> unit = ()\n"
_DEEP_SOURCE = f"def deep() -> int = {' + '.join(['1'] * 600)}\n"


def _tested_package(tmp_path: Path, files: dict[str, str], manifest: str = "") -> Path:
    """Write package ``custom``, with a ``helper`` path package beside it, and return its root."""
    write_tree(
        tmp_path / "helper",
        {
            "package.toml": '[package]\nname = "helper"\nversion = "1.0.0"\n'
            '\n[test.dependencies]\nabsent = "1"\n',
            "src/main.agl": "@param let helper-depth: int = 1\ndef one() -> int = 1\n",
        },
    )
    root = tmp_path / "package"
    write_tree(
        root,
        {
            "package.toml": f'[package]\nname = "custom"\nversion = "1.0.0"\n{manifest}',
            "src/main.agl": _UNIT_PROGRAM,
            **files,
        },
    )
    return root


_HELPER_TEST_DEPENDENCY = '\n[test.dependencies]\nhelper = { version = "1", path = "../helper" }\n'


def _check(root: Path) -> int:
    """Run ``agm pkg check`` on *root* and return its exit status."""
    try:
        check_command.run(PkgCheckArgs(directory=str(root)))
    except SystemExit as exit_:
        assert isinstance(exit_.code, int)
        return exit_.code
    return 0


class TestPackageCheckTestModules:
    """``agm pkg check`` validates a package's test modules along with ``src/``."""

    @pytest.fixture(autouse=True)
    def _home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _use_temp_home(monkeypatch, tmp_path)

    def test_accepts_valid_test_modules_using_a_test_dependency(self, tmp_path: Path) -> None:
        root = _tested_package(
            tmp_path,
            {
                "tests/helpers.agl": "import helper/main::*\ndef two() -> int = one() + one()\n",
                "tests/nested/entry.agl": "import custom/main\nimport custom/tests/helpers::*\n"
                'def data() -> path = resource("tests/data.txt")\n'
                "def four() -> int = two() + two()\n",
                "tests/data.txt": "data",
                "tests/fixture/package.toml": '[package]\nname = "fixture"\nversion = "1.0.0"\n',
                "tests/fixture/src/broken.agl": "def broken( = \n",
            },
            _HELPER_TEST_DEPENDENCY,
        )

        assert _check(root) == 0

    def test_accepts_test_modules_of_a_package_without_source_modules(self, tmp_path: Path) -> None:
        root = _tested_package(tmp_path, {"tests/entry.agl": _UNIT_PROGRAM})
        (root / "src" / "main.agl").unlink()

        assert _check(root) == 0

    @pytest.mark.parametrize(
        ("files", "reported"),
        [
            pytest.param(
                {"tests/entry.agl": 'def f() -> int = "text"\n'}, "entry.agl", id="type-error"
            ),
            pytest.param(
                {"tests/entry.agl": "import helper/main\n"}, "helper", id="missing-dependency"
            ),
            pytest.param(
                {"tests/entry.agl": '@command("run-it")\nprogram def entry() -> unit = ()\n'},
                "entry.agl:1",
                id="command",
            ),
            pytest.param(
                {"tests/entry.agl": 'def data() -> path = resource("absent.txt")\n'},
                "absent.txt",
                id="missing-resource",
            ),
            pytest.param(
                {
                    "tests/entry.agl": "def f(flag: bool) -> int =\n"
                    "  case flag of\n    | true => 1\n"
                },
                "entry.agl:2",
                id="non-exhaustive-case",
            ),
            pytest.param({"tests/entry.agl": _DEEP_SOURCE}, "custom", id="deep-test-module"),
            pytest.param({"src/main.agl": _DEEP_SOURCE}, "custom", id="deep-source-module"),
            pytest.param({"tests/bad name.agl": ""}, "tests/bad name.agl", id="module-path"),
            pytest.param({"src/tests/entry.agl": ""}, "src/", id="src-tests-directory"),
            pytest.param({"src/tests.agl": ""}, "src/", id="src-tests-module"),
        ],
    )
    def test_reports_an_invalid_package(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        files: dict[str, str],
        reported: str,
    ) -> None:
        root = _tested_package(tmp_path, files)

        assert _check(root) == 1
        assert reported in capsys.readouterr().err

    def test_reports_a_test_module_escaping_the_test_tree(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _tested_package(tmp_path, {"tests/entry.agl": "", "outside.agl": ""})
        (root / "tests" / "linked.agl").symlink_to(root / "outside.agl")

        assert _check(root) == 1
        assert "linked" in capsys.readouterr().err

    def test_reports_a_test_tree_escaping_the_package(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _tested_package(tmp_path, {})
        write_tree(tmp_path / "elsewhere", {"entry.agl": ""})
        (root / "tests").symlink_to(tmp_path / "elsewhere", target_is_directory=True)

        assert _check(root) == 1
        assert "symbolic link" in capsys.readouterr().err

    def test_a_test_dependency_is_not_one_of_the_shipped_modules_dependencies(
        self, tmp_path: Path
    ) -> None:
        root = _tested_package(
            tmp_path, {"src/main.agl": "import helper/main\n"}, _HELPER_TEST_DEPENDENCY
        )

        assert _check(root) == 1

    @pytest.mark.parametrize("key", ["test-rounds", "helper-depth", "limit"])
    def test_config_keys_cover_the_shipped_modules_only(self, tmp_path: Path, key: str) -> None:
        root = _tested_package(
            tmp_path,
            {
                "tests/entry.agl": "import helper/main\n@param let test-rounds: int = 1\n"
                "program def entry(limit: int = 1) -> unit = ()\n"
            },
            _HELPER_TEST_DEPENDENCY + f"\n[config]\n{key} = 2\n",
        )

        assert _check(root) == 1

    def test_a_command_cannot_name_a_test_module_program(self, tmp_path: Path) -> None:
        root = _tested_package(
            tmp_path,
            {"tests/entry.agl": "program def entry() -> unit = ()\n"},
            '\n[commands]\nrun-it = { program = "custom/tests/entry::entry" }\n',
        )

        assert _check(root) == 1

    def test_inherit_addresses_cover_the_shipped_modules_only(self, tmp_path: Path) -> None:
        root = _tested_package(
            tmp_path,
            {
                "tests/entry.agl": "program def entry(\n"
                '    @inherit("no.such") n: int = 1\n) -> unit = ()\n'
            },
        )

        assert _check(root) == 0

    def test_test_modules_are_held_apart_from_the_shipped_modules(self, tmp_path: Path) -> None:
        root = _tested_package(tmp_path, {"tests/entry.agl": _UNIT_PROGRAM})

        resolution = validate_package(package_info(root), include_tests=True)

        assert [m.path_str() for m in resolution.modules] == ["custom/main"]
        assert [m.path_str() for m in resolution.test_modules] == ["custom/tests/entry"]
        assert resolution.resolutions.keys() == resolution.modules.keys()
        assert not resolution.test_modules.keys() & resolution.shipped_resolutions.keys()

    @pytest.mark.parametrize("stored", [False, True], ids=["path", "store"])
    def test_accepts_a_test_dependency_depending_back_on_the_package(
        self, tmp_path: Path, stored: bool
    ) -> None:
        root = _tested_package(
            tmp_path,
            {"tests/entry.agl": "import testing/main::*\ndef f() -> int = two()\n"},
            '\n[test.dependencies]\ntesting = { version = "1", path = "../testing" }\n',
        )
        write_tree(
            tmp_path / "testing",
            {
                "package.toml": '[package]\nname = "testing"\nversion = "1.0.0"\n'
                '\n[dependencies]\ncustom = { version = "1", path = "../package" }\n',
                "src/main.agl": "import custom/main\ndef two() -> int = 2\n",
            },
        )
        if stored:
            home = tmp_path / "home"
            install_directory(root, home=home)
            install_directory(tmp_path / "testing", home=home)
            manifest = root / "package.toml"
            manifest.write_text(manifest.read_text().replace('"1.0.0"', '"1.1.0"'))

        assert _check(root) == 0

    def test_tests_are_ignored_by_default(self, tmp_path: Path) -> None:
        root = _tested_package(tmp_path, {"tests/entry.agl": 'def f() -> int = "text"\n'})

        assert not validate_package(package_info(root)).test_modules


@pytest.mark.parametrize("entry", ["tests/entry.agl", "tests.agl"])
def test_an_archive_with_tests_under_src_is_rejected(tmp_path: Path, entry: str) -> None:
    manifest = PackageManifest("custom", semver.Version.parse("1.0.0"))
    paths = ("src/main.agl", f"src/{entry}")

    with pytest.raises(DisciplineError, match="src/"):
        validate_archive_package(manifest, archive_paths=paths, read_module=lambda _path: "")
