"""Tests for the shared portable-relative-path predicate."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.core.path import display_path, is_portable_relative_path


@pytest.mark.parametrize(
    "value",
    [
        "main.agl",
        ".hidden",
        "review_tools/main.agl",
        "review_tools-1.2.3/package.toml",
        "a/b/c.txt",
        "..hidden",
        "prompts/review.md",
    ],
)
def test_portable_relative_paths_are_accepted(value: str) -> None:
    assert is_portable_relative_path(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        ".",
        "./",
        "..",
        "./a",
        "a/.",
        "a/..",
        "../a",
        "a/./b",
        "/absolute",
        "a//b",
        "a/",
        "a\\b",
        "C:/windows",
        "C:windows",
        "\\\\server\\share",
        "a\x00b",
    ],
)
def test_non_portable_relative_paths_are_rejected(value: str) -> None:
    assert not is_portable_relative_path(value)


class TestDisplayPath:
    def test_path_under_cwd_returns_relative(self, tmp_path: Path) -> None:
        path = tmp_path / "sub" / "file.log"
        assert display_path(path, cwd=tmp_path) == str(Path("sub") / "file.log")

    def test_path_equals_cwd_returns_dot(self, tmp_path: Path) -> None:
        assert display_path(tmp_path, cwd=tmp_path) == "."

    def test_path_outside_cwd_returns_absolute(self, tmp_path: Path) -> None:
        other = Path("/tmp/other/place.log")
        assert display_path(other, cwd=tmp_path) == str(other)

    def test_uses_path_cwd_by_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        child = tmp_path / "a.log"
        assert display_path(child) == "a.log"

    def test_nested_directory_under_cwd(self, tmp_path: Path) -> None:
        path = tmp_path / ".agent-files" / "exec-20250101-120000.log"
        result = display_path(path, cwd=tmp_path)
        assert result == str(Path(".agent-files") / "exec-20250101-120000.log")

    def test_path_is_unchanged_once_the_cwd_is_gone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gone = tmp_path / "gone"
        gone.mkdir()
        monkeypatch.chdir(gone)
        gone.rmdir()

        assert display_path(gone / "a.log") == str(gone / "a.log")
