"""Tests for the shared path helpers."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agnette.core.path import anchor_path, display_path, is_portable_relative_path, path_candidates
from tests._exec_helpers import use_home
from tests._fs_helpers import make_undecodable_file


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


class TestPathCandidates:
    @pytest.fixture()
    def work(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        home = tmp_path / "home"
        (home / "notes").mkdir(parents=True)
        (home / "todo.txt").write_text("")
        (home / ".profile").write_text("")
        work = tmp_path / "work"
        (work / "src" / "api").mkdir(parents=True)
        (work / "src" / "app.py").write_text("")
        (work / "src" / ".env").write_text("")
        (work / ".git").mkdir()
        (work / "setup.cfg").write_text("")
        use_home(monkeypatch, home, work)
        return work

    @pytest.mark.parametrize(
        ("incomplete", "expected"),
        [
            ("", ["setup.cfg", "src/"]),
            ("s", ["setup.cfg", "src/"]),
            ("src/a", ["src/api/", "src/app.py"]),
            ("src/api/", []),
            ("./se", ["./setup.cfg"]),
            ("src/../se", ["src/../setup.cfg"]),
            ("~/", ["~/notes/", "~/todo.txt"]),
            ("~/t", ["~/todo.txt"]),
            ("~/.", ["~/.profile"]),
            (".", [".git/"]),
            ("src/.", ["src/.env"]),
            ("missing/", []),
            ("setup.cfg/", []),
        ],
    )
    def test_lists_entries_as_typed(self, work: Path, incomplete: str, expected: list[str]) -> None:
        assert path_candidates(incomplete) == expected

    def test_keeps_an_absolute_prefix(self, work: Path) -> None:
        assert path_candidates(f"{work}/src/ap") == [f"{work}/src/api/", f"{work}/src/app.py"]

    def test_unreadable_directory_gives_nothing(self, work: Path) -> None:
        locked = work / "locked"
        locked.mkdir(mode=0)
        try:
            if os.access(locked, os.R_OK):
                pytest.skip("permissions are not enforced")
            assert path_candidates("locked/") == []
        finally:
            locked.chmod(0o755)

    def test_deleted_working_directory_gives_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gone = tmp_path / "gone"
        gone.mkdir()
        monkeypatch.chdir(gone)
        gone.rmdir()

        assert path_candidates("") == []

    @pytest.mark.parametrize("break_", ["\n", "\r"])
    def test_drops_names_with_line_breaks(self, work: Path, break_: str) -> None:
        (work / f"s{break_}plit").write_text("")

        assert path_candidates("s") == ["setup.cfg", "src/"]

    def test_drops_candidates_under_a_directory_with_a_line_break(self, work: Path) -> None:
        (work / "x\ny" / "in").mkdir(parents=True)

        assert path_candidates("x\ny/") == []

    def test_drops_names_that_are_not_utf8(self, work: Path) -> None:
        make_undecodable_file(work, b"s\xff")

        assert path_candidates("s") == ["setup.cfg", "src/"]

    def test_directory_with_a_nul_gives_nothing(self, work: Path) -> None:
        assert path_candidates("a\0b/") == []


class TestAnchorPath:
    def test_a_relative_path_resolves_against_the_config_directory_when_it_exists_there(
        self, tmp_path: Path
    ) -> None:
        config_dir, cwd = tmp_path / "cfg", tmp_path / "cwd"
        config_dir.mkdir()
        (config_dir / "data.txt").write_text("", encoding="utf-8")

        assert anchor_path("data.txt", config_dir, cwd) == str(config_dir / "data.txt")

    def test_a_relative_path_missing_there_resolves_against_cwd(self, tmp_path: Path) -> None:
        assert anchor_path("a/../b", tmp_path / "cfg", tmp_path) == str(tmp_path / "b")

    def test_a_leading_tilde_is_expanded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))

        assert anchor_path("~/x", tmp_path / "cfg", tmp_path / "cwd") == str(tmp_path / "x")

    @pytest.mark.parametrize("text", ["", "  ", "/abs/x"])
    def test_blank_and_absolute_text_are_kept(self, text: str, tmp_path: Path) -> None:
        assert anchor_path(text, tmp_path, tmp_path) == text
