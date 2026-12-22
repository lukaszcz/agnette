"""Command-line targets: the files they name, and the tests and cases they select."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from agnette.agl.parser import parser
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.testing.discovery import DiscoveredTest
from agnette.agl.testing.selection import (
    SelectedTest,
    Selection,
    TargetError,
    resolve_targets,
    select_tests,
    target_files,
)

_TEST = "@test\ndef works() -> unit = ()\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path.resolve()


def _write(path: Path, source: str = _TEST) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _package(directory: Path) -> Path:
    _write(directory / "package.toml", '[package]\nname = "my-lib"\nversion = "1.0.0"\n')
    return directory


def _files(root: Path, *texts: str, package_root: Path | None = None) -> tuple[Path, ...]:
    return target_files(resolve_targets(texts, cwd=root, package_root=package_root))


def _test(*path: str, cases: tuple[str, ...] | None = None) -> DiscoveredTest:
    span = SourceSpan(
        start_line=1, start_col=1, end_line=1, end_col=1, start_offset=0, end_offset=0
    )
    return DiscoveredTest(path=path, span=span, doc=None, case_labels=cases)


def _select(
    root: Path,
    texts: Sequence[str],
    discovered: dict[str, tuple[DiscoveredTest, ...]],
) -> Selection:
    targets = resolve_targets(texts, cwd=root, package_root=None)
    return select_tests(targets, {root / name: tests for name, tests in discovered.items()})


def _names(root: Path, selection: Selection) -> list[tuple[str, str, int | None]]:
    return [
        (str(item.file.relative_to(root)), "::".join(item.test.path), item.case)
        for item in selection.tests
    ]


class TestFiles:
    def test_no_target_searches_the_package_tests(self, root: Path) -> None:
        package = _package(root / "pkg")
        found = _write(package / "tests" / "a.agl")
        _write(package / "src" / "b.agl")

        assert _files(root, package_root=package) == (found,)

    def test_no_target_accepts_any_package_path(self, root: Path) -> None:
        package = _package(root / "x.agl::y")
        found = _write(package / "tests" / "a.agl")

        assert _files(root, package_root=package) == (found,)

    def test_package_directory_stands_for_its_tests(self, root: Path) -> None:
        package = _package(root / "pkg")
        found = _write(package / "tests" / "deep" / "a.agl")
        _write(package / "scratch.agl")

        assert _files(root, "pkg") == (found,)

    def test_directory_search_keeps_files_declaring_a_test(self, root: Path) -> None:
        kept = (
            _write(root / "dir" / "plain.agl"),
            _write(
                root / "dir" / "region.agl", "scope s\n  @test\n  def t() -> unit = ()\nend s\n"
            ),
        )
        _write(root / "dir" / "helper.agl", "def helper() -> unit = ()\n")
        _write(root / "dir" / "documented.agl", '@doc("@test")\ndef test() -> unit = ()\n')
        _write(root / "dir" / "notes.txt")

        assert _files(root, "dir") == kept

    @pytest.mark.parametrize(
        "source",
        [
            "@test\nprogram def main() -> unit = ()\n",
            "@test\nextern def f() -> unit\n",
            "@test\nrecord R\n  x: int\n",
            "record R\n  @test\n  x: int\n",
            "def f(@test x: int) -> unit = ()\n",
            "trait Show[T]\n  @test\n  def show(x: T) -> text\n",
            'instance Show[int]\n  @test\n  def show(x: int) -> text = ""\n',
            "scope s\n  @test\n  let x = 1\nend s\n",
            "def f() -> unit =\n  @test\n  let x = 1\n  ()\n",
            "@!test\ndef f() -> unit = ()\n",
        ],
    )
    def test_misplaced_test_is_kept_to_be_reported(self, root: Path, source: str) -> None:
        file = _write(root / "dir" / "a.agl", source)

        assert _files(root, "dir") == (file,)
        assert _files(root, "dir/a.agl") == (file,)

    def test_directory_files_are_ordered_by_path(self, root: Path) -> None:
        nested = _write(root / "dir" / "a" / "z.agl")
        flat = _write(root / "dir" / "b.agl")

        assert _files(root, "dir") == (nested, flat)

    def test_directory_search_skips_nested_packages(self, root: Path) -> None:
        package = _package(root / "pkg")
        found = _write(package / "tests" / "a.agl")
        fixture = _package(package / "tests" / "fixture")
        _write(fixture / "tests" / "b.agl")
        _write(fixture / "c.agl")

        assert _files(root, "pkg") == (found,)
        assert _files(root, "pkg/tests") == (found,)
        assert _files(root, "pkg/tests/fixture") == (fixture / "tests" / "b.agl",)

    def test_search_keeps_unparsable_and_unreadable_files(self, root: Path) -> None:
        broken = _write(root / "dir" / "broken.agl", "def (\n")
        binary = root / "dir" / "bytes.agl"
        binary.write_bytes(b"\xff\xfe")
        locked = _write(root / "dir" / "locked.agl")
        locked.chmod(0)

        assert _files(root, "dir") == (broken, binary, locked)
        assert _files(root, "dir/broken.agl") == (broken,)

    def test_missing_companion_does_not_decide(self, root: Path) -> None:
        extern = "extern def f() -> unit\n"
        _write(root / "dir" / "helper.agl", extern)
        found = _write(root / "dir" / "test.agl", extern + _TEST)

        assert _files(root, "dir") == (found,)
        with pytest.raises(TargetError):
            _files(root, "dir/helper.agl")

    def test_too_deeply_nested_file_is_kept_to_be_reported(self, root: Path) -> None:
        source = _TEST + "let x = " + " + ".join(["1"] * 500) + "\n"
        deep = _write(root / "dir" / "deep.agl", source)

        assert _files(root, "dir") == (deep,)
        assert _files(root, "dir/deep.agl") == (deep,)

    def test_compiling_a_selected_file_does_not_parse_it_again(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(root / "real" / "a.agl")
        (root / "alias").symlink_to(root / "real", target_is_directory=True)
        (file,) = _files(root, "alias")

        def parse_again(*args: object, **kwargs: object) -> None:
            raise AssertionError("the file was parsed again")

        monkeypatch.setattr(parser, "parse_program_seeded", parse_again)

        parsed = PipelineDriver.parse_entry(file.read_text(encoding="utf-8"), entry_path=file)

        assert parsed.program is not None

    def test_files_are_ordered_by_target_and_listed_once(self, root: Path) -> None:
        first = _write(root / "dir" / "a.agl")
        second = _write(root / "dir" / "b.agl")

        assert _files(root, "dir/b.agl", "dir", str(first)) == (second, first)

    def test_symbolic_links_are_identified_by_their_target(self, root: Path) -> None:
        real = _write(root / "real" / "a.agl")
        (root / "dir").mkdir()
        (root / "dir" / "link.agl").symlink_to(real)
        (root / "dir" / "dangling.agl").symlink_to(root / "absent.agl")
        (root / "dir" / "loop").symlink_to(root / "dir", target_is_directory=True)
        (root / "alias").symlink_to(root / "real", target_is_directory=True)

        assert _files(root, "dir", "alias", "real/a.agl") == (real,)

    def test_a_link_is_a_module_file_only_if_its_target_is(self, root: Path) -> None:
        _write(root / "real.txt")
        (root / "dir").mkdir()
        (root / "dir" / "ln.agl").symlink_to(root / "real.txt")

        assert _files(root, "dir") == ()
        with pytest.raises(TargetError):
            _files(root, "dir/ln.agl")
        with pytest.raises(TargetError):
            _files(root, "dir/ln.agl::works")

    def test_directory_without_tests_has_no_files(self, root: Path) -> None:
        _package(root / "pkg")
        (root / "empty").mkdir()

        assert _files(root, "pkg", "empty") == ()


class TestCommandLineErrors:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "absent",
            "absent.agl",
            "absent.agl::works",
            "notes.txt",
            "helper.agl",
            "helper.agl::works",
            "a.agl::",
            "a.agl::[x]",
            "a.agl::scope::",
            "a.agl::::works",
            "a.agl::works[x",
            "a.agl::works[x]y",
            "dir.agl::works",
            "loop",
        ],
    )
    def test_target_is_rejected(self, root: Path, text: str) -> None:
        _write(root / "a.agl")
        _write(root / "notes.txt")
        _write(root / "helper.agl", "def helper() -> unit = ()\n")
        (root / "dir.agl").mkdir()
        (root / "loop").symlink_to(root / "loop")

        with pytest.raises(TargetError):
            _files(root, text)

    def test_no_target_outside_a_package_is_rejected(self, root: Path) -> None:
        with pytest.raises(TargetError):
            _files(root)


class TestSelection:
    def test_file_selects_all_its_tests_and_cases(self, root: Path) -> None:
        _write(root / "a.agl")

        selection = _select(
            root, ["a.agl"], {"a.agl": (_test("one"), _test("s", "two", cases=("x", "y")))}
        )

        assert _names(root, selection) == [
            ("a.agl", "one", None),
            ("a.agl", "s::two", 0),
            ("a.agl", "s::two", 1),
        ]
        assert selection.unmatched == ()

    def test_path_selects_a_test_or_the_tests_of_a_scope(self, root: Path) -> None:
        _write(root / "a.agl")
        tests = (_test("s", "one"), _test("s", "t", "two"), _test("sx"), _test("three"))

        selection = _select(root, ["a.agl::three", "a.agl::s"], {"a.agl": tests})

        assert _names(root, selection) == [
            ("a.agl", "three", None),
            ("a.agl", "s::one", None),
            ("a.agl", "s::t::two", None),
        ]

    @pytest.mark.parametrize("label", ["plain", "a]b", "a::b", "1h#1", "#2", "[0]", ""])
    def test_label_selects_each_case_bearing_it(self, root: Path, label: str) -> None:
        _write(root / "a.agl")
        tests = (_test("s", "t", cases=(label, "other", label)),)

        selection = _select(root, [f"a.agl::s::t[{label}]"], {"a.agl": tests})

        assert _names(root, selection) == [("a.agl", "s::t", 0), ("a.agl", "s::t", 2)]

    def test_file_path_may_contain_brackets(self, root: Path) -> None:
        _write(root / "[x]" / "a.agl")

        selection = _select(root, ["[x]/a.agl::t[y]"], {"[x]/a.agl": (_test("t", cases=("y",)),)})

        assert _names(root, selection) == [("[x]/a.agl", "t", 0)]

    def test_a_test_selected_twice_runs_at_its_first_position(self, root: Path) -> None:
        _write(root / "dir" / "a.agl")
        _write(root / "dir" / "b.agl")
        tests = {
            "dir/a.agl": (_test("one"), _test("two", cases=("x", "y"))),
            "dir/b.agl": (_test("three"),),
        }

        selection = _select(
            root, ["dir/a.agl::two[y]", "dir/b.agl", "dir", "dir/a.agl::one"], tests
        )

        assert _names(root, selection) == [
            ("dir/a.agl", "two", 1),
            ("dir/b.agl", "three", None),
            ("dir/a.agl", "one", None),
            ("dir/a.agl", "two", 0),
        ]
        assert selection.unmatched == ()

    def test_selected_test_carries_the_discovered_test(self, root: Path) -> None:
        file = _write(root / "a.agl")
        test = _test("one")

        selection = _select(root, ["a.agl"], {"a.agl": (test,)})

        assert selection.tests == (SelectedTest(file=file, test=test, case=None),)

    @pytest.mark.parametrize(
        "text",
        [
            "a.agl::absent",
            "a.agl::one::deeper",
            "a.agl::t[absent]",
            "a.agl::one[x]",
            "a.agl::s[x]",
        ],
    )
    def test_target_matching_nothing_is_reported(self, root: Path, text: str) -> None:
        _write(root / "a.agl")
        tests = (_test("one"), _test("t", cases=("x",)), _test("s", "u", cases=("x",)))

        selection = _select(root, [text, "a.agl::one"], {"a.agl": tests})

        assert selection.unmatched == (text,)
        assert _names(root, selection) == [("a.agl", "one", None)]

    def test_directories_without_tests_are_reported(self, root: Path) -> None:
        _package(root / "pkg")
        (root / "empty").mkdir()

        assert _select(root, ["pkg", "empty"], {}).unmatched == ("pkg", "empty")

    def test_package_without_tests_is_reported_when_no_target_is_given(self, root: Path) -> None:
        package = _package(root / "pkg")
        targets = resolve_targets([], cwd=package, package_root=package)

        assert select_tests(targets, {}).unmatched == (str(package),)

    def test_file_that_did_not_compile_is_not_reported(self, root: Path) -> None:
        _write(root / "dir" / "a.agl")
        _write(root / "dir" / "b.agl")

        selection = _select(
            root,
            ["dir/a.agl::absent", "dir", "dir/b.agl::absent"],
            {"dir/b.agl": (_test("one"),)},
        )

        assert selection.unmatched == ("dir/b.agl::absent",)
        assert _names(root, selection) == [("dir/b.agl", "one", None)]
