"""Behavior tests for dry-run-aware filesystem primitives and the file identity stamp."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Generator
from pathlib import Path

import pytest

from agnette.core import dry_run, fs


@pytest.fixture(autouse=True)
def reset_dry_run() -> Generator[None, None, None]:
    """Keep the global dry-run state isolated between tests."""
    previous = dry_run.enabled()
    dry_run.set_enabled(False)
    yield
    dry_run.set_enabled(previous)


def test_write_text_atomic_replaces_existing_content(tmp_path: Path) -> None:
    path = tmp_path / "index.toml"
    path.write_text("previous\n", encoding="utf-8")

    fs.write_text_atomic(path, "current\n")

    assert path.read_text(encoding="utf-8") == "current\n"
    assert [child.name for child in tmp_path.iterdir()] == ["index.toml"]


def test_write_text_atomic_preserves_existing_permissions(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("SECRET=previous\n", encoding="utf-8")
    path.chmod(0o600)

    fs.write_text_atomic(path, "SECRET=current\n")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_write_text_atomic_leaves_no_temporary_file_when_the_write_fails(
    tmp_path: Path,
) -> None:
    path = tmp_path / "missing-parent" / "index.toml"

    with pytest.raises(OSError):
        fs.write_text_atomic(path, "current\n")

    assert not path.exists()


def test_write_text_atomic_logs_and_does_not_write_when_dry_run_is_enabled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "index.toml"
    dry_run.set_enabled(True)

    fs.write_text_atomic(path, "current\n")

    assert not path.exists()
    assert capsys.readouterr().out == f"dry-run: agm write-file {path}\n"


def test_write_bytes_atomic_writes_every_chunk(tmp_path: Path) -> None:
    path = tmp_path / "out.bin"
    path.write_bytes(b"stale")

    fs.write_bytes_atomic(path, [b"hel", b"lo"])

    assert path.read_bytes() == b"hello"
    assert [child.name for child in tmp_path.iterdir()] == ["out.bin"]


def test_write_bytes_atomic_leaves_the_previous_file_on_a_mid_stream_failure(
    tmp_path: Path,
) -> None:
    path = tmp_path / "out.bin"
    path.write_bytes(b"previous")

    def chunks() -> Generator[bytes, None, None]:
        yield b"partial"
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        fs.write_bytes_atomic(path, chunks())

    assert path.read_bytes() == b"previous"
    assert [child.name for child in tmp_path.iterdir()] == ["out.bin"]


def test_write_bytes_atomic_drains_chunks_without_writing_under_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "out.bin"
    dry_run.set_enabled(True)
    drained = []

    def chunks() -> Generator[bytes, None, None]:
        drained.append(True)
        yield b"data"

    fs.write_bytes_atomic(path, chunks())

    assert drained == [True]
    assert not path.exists()
    assert capsys.readouterr().out == f"dry-run: agm write-file {path}\n"


def test_copy_tree_copies_a_complete_tree(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "modules").mkdir(parents=True)
    (source / "package.toml").write_text("[package]\n", encoding="utf-8")
    (source / "modules" / "main.agl").write_text("program def main() -> unit = ()\n")
    destination = tmp_path / "destination"

    fs.copy_tree(source, destination)

    assert (destination / "package.toml").read_text(encoding="utf-8") == "[package]\n"
    assert (destination / "modules" / "main.agl").read_text(encoding="utf-8") == (
        "program def main() -> unit = ()\n"
    )


def test_copy_tree_preserves_descendant_symlinks(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "outside-package"
    target.write_text("not package contents", encoding="utf-8")
    (source / "linked-file").symlink_to(target)
    destination = tmp_path / "destination"

    fs.copy_tree(source, destination)

    link = destination / "linked-file"
    assert link.is_symlink()
    assert link.readlink() == target


def test_copy_tree_rejects_a_symlink_root(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    source_link = tmp_path / "source-link"
    source_link.symlink_to(source, target_is_directory=True)

    with pytest.raises(ValueError):
        fs.copy_tree(source_link, tmp_path / "destination")


def test_copy_tree_rejects_symlinks_in_an_existing_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "modules").mkdir()
    (source / "modules" / "main.agl").write_text("contents", encoding="utf-8")
    destination = tmp_path / "destination"
    destination.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (destination / "modules").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError):
        fs.copy_tree(source, destination)

    assert not (outside / "main.agl").exists()


def test_copy_tree_rejects_a_symlink_destination_ancestor_before_writing(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "main.agl").write_text("contents", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    destination_parent = tmp_path / "destination-parent"
    destination_parent.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError):
        fs.copy_tree(source, destination_parent / "package")

    assert not (outside / "package").exists()


def test_backup_file_preserves_differing_existing_backups(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    backup = tmp_path / "config.toml.bak"
    older_backup = tmp_path / "config.toml.bak.bak"
    path.write_text("current\n", encoding="utf-8")
    backup.write_text("previous\n", encoding="utf-8")
    older_backup.write_text("older\n", encoding="utf-8")

    fs.backup_file(path)

    assert path.read_text(encoding="utf-8") == "current\n"
    assert backup.read_text(encoding="utf-8") == "current\n"
    assert older_backup.read_text(encoding="utf-8") == "previous\n"
    assert (tmp_path / "config.toml.bak.bak.bak").read_text(encoding="utf-8") == "older\n"


def test_backup_file_preserves_a_same_size_existing_backup(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    backup = tmp_path / "config.toml.bak"
    path.write_text("current\n", encoding="utf-8")
    backup.write_text("earlier\n", encoding="utf-8")

    fs.backup_file(path)

    assert backup.read_text(encoding="utf-8") == "current\n"
    assert (tmp_path / "config.toml.bak.bak").read_text(encoding="utf-8") == "earlier\n"


def test_backup_file_keeps_an_identical_existing_backup(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    backup = tmp_path / "config.toml.bak"
    path.write_text("current\n", encoding="utf-8")
    backup.write_text("current\n", encoding="utf-8")

    fs.backup_file(path)

    assert backup.read_text(encoding="utf-8") == "current\n"
    assert not (tmp_path / "config.toml.bak.bak").exists()


def test_copy_tree_logs_and_does_not_write_when_dry_run_is_enabled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "file.txt").write_text("contents", encoding="utf-8")
    destination = tmp_path / "destination"
    dry_run.set_enabled(True)

    fs.copy_tree(source, destination)

    assert not destination.exists()
    assert capsys.readouterr().out == f"dry-run: agm copy-tree {source} {destination}\n"


@pytest.mark.parametrize(
    ("age_ns", "expected"),
    [(2_000_000_001, True), (2_000_000_000, True), (1_999_999_999, False), (1_500_000_000, False)],
)
def test_settle_window_boundary(age_ns: int, expected: bool) -> None:
    observed = 10_000_000_000

    assert fs.is_settled(observed - age_ns, observed) is expected


def test_identity_stamp_detects_replacement_with_preserved_size_and_mtime(tmp_path: Path) -> None:
    path = tmp_path / "cached.txt"
    path.write_bytes(b"old")
    timestamp = 1_000_000_000
    os.utime(path, ns=(timestamp, timestamp))
    before = fs.identity_stamp(path)
    replacement = tmp_path / "replacement.txt"
    replacement.write_bytes(b"new")
    os.utime(replacement, ns=(timestamp, timestamp))

    replacement.replace(path)

    assert fs.identity_stamp(path) != before


def test_identity_stamp_detects_resize_with_preserved_mtime(tmp_path: Path) -> None:
    path = tmp_path / "cached.txt"
    path.write_bytes(b"old")
    timestamp = 1_000_000_000
    os.utime(path, ns=(timestamp, timestamp))
    before = fs.identity_stamp(path)

    path.write_bytes(b"longer")
    os.utime(path, ns=(timestamp, timestamp))

    assert fs.identity_stamp(path) != before


def test_lstat_reports_the_link_rather_than_its_target(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_bytes(b"data")
    link = tmp_path / "link.txt"
    link.symlink_to(target)

    assert stat.S_ISLNK(fs.lstat(link).st_mode)
    assert stat.S_ISREG(fs.stat(link).st_mode)


def test_write_text_atomic_encodes_utf8(tmp_path: Path) -> None:
    path = tmp_path / "utf8.txt"

    fs.write_text_atomic(path, "café")

    assert path.read_bytes() == b"caf\xc3\xa9"


def test_write_bytes_atomic_keeps_in_progress_contents_private(tmp_path: Path) -> None:
    path = tmp_path / "secret.bin"
    path.write_bytes(b"previous")
    path.chmod(0o644)

    def chunks() -> Generator[bytes, None, None]:
        yield b"secret"
        temporary = next(child for child in tmp_path.iterdir() if child != path)
        assert stat.S_IMODE(temporary.stat().st_mode) == 0o600
        assert path.read_bytes() == b"previous"
        yield b" complete"

    fs.write_bytes_atomic(path, chunks())

    assert path.read_bytes() == b"secret complete"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert list(tmp_path.iterdir()) == [path]


def test_fs_error_message_names_the_operation_and_path() -> None:
    assert fs.fs_error_message("write", "/tmp/x") == "Could not write /tmp/x"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (FileNotFoundError(2, "No such file or directory", "/tmp/x"), "No such file or directory"),
        (ValueError("embedded null byte"), "embedded null byte"),
    ],
)
def test_fs_error_message_gives_the_host_reason(error: Exception, reason: str) -> None:
    assert fs.fs_error_message("read", "/tmp/x", error) == f"Could not read /tmp/x: {reason}"


def test_write_all_handles_partial_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    writes: list[bytes] = []

    def fake_write(_fd: int, chunks: list[memoryview]) -> int:
        data = b"".join(chunks)
        writes.append(data)
        return min(2, len(data))

    monkeypatch.setattr(os, "writev", fake_write)

    fs.write_all(1, b"hello")

    assert writes == [b"hello", b"llo", b"o"]


def test_write_all_stops_if_write_makes_no_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bytes] = []

    def stalled(_fd: int, chunks: list[memoryview]) -> int:
        calls.append(b"".join(chunks))
        return 0

    monkeypatch.setattr(os, "writev", stalled)

    fs.write_all(1, b"hello")

    assert calls == [b"hello"]


def test_write_all_resumes_across_chunk_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    writes: list[bytes] = []

    def fake_writev(_fd: int, chunks: list[memoryview]) -> int:
        data = b"".join(chunks)
        writes.append(data)
        return min(3, len(data))

    monkeypatch.setattr(os, "writev", fake_writev)
    fs.write_all(1, b"", b"ab", b"cdef", b"gh", b"")
    fs.write_all(1)
    assert writes == [b"abcdefgh", b"defgh", b"gh"]


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (PermissionError(13, "Permission denied", "/a/b"), "Permission denied: /a/b"),
        (OSError(18, "Invalid cross-device link", "/a", None, "/b"), "Invalid cross-device link"),
        (OSError(28, "No space left on device"), "No space left on device"),
        (OSError("plain reason"), "plain reason"),
    ],
)
def test_os_error_text_gives_the_reason_and_paths_without_the_errno(
    error: OSError, text: str
) -> None:
    rendered = fs.os_error_text(error)

    assert rendered.startswith(text)
    assert "Errno" not in rendered
    assert rendered.endswith("/a -> /b") is (error.filename2 is not None)


def test_os_error_text_spells_out_undecodable_path_bytes() -> None:
    rendered = fs.os_error_text(FileNotFoundError(2, "No such file or directory", b"/a\xff"))

    assert rendered.encode("utf-8")
    assert "\\udcff" in rendered


def test_is_empty_dir(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert fs.is_empty_dir(empty) is True
    assert fs.is_empty_dir(tmp_path) is False


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda path: path.write_bytes(b"\xff\xfe binary \x00"), id="not-utf8"),
        pytest.param(lambda path: None, id="missing"),
        pytest.param(lambda path: path.mkdir(), id="directory"),
    ],
)
def test_an_unreadable_argument_file_is_reported_by_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], make: Callable[[Path], object]
) -> None:
    path = tmp_path / "prog.agl"
    make(path)

    assert fs.read_text_arg_or_none(path) is None
    first = capsys.readouterr().err
    with pytest.raises(SystemExit) as raised:
        fs.read_text_arg(path)

    assert raised.value.code == 1
    assert capsys.readouterr().err == first
    assert first.count("\n") == 1
    assert str(path) in first


def test_read_text_arg_returns_the_text(tmp_path: Path) -> None:
    path = tmp_path / "prog.agl"
    path.write_text("let x = 1\n", encoding="utf-8")
    assert fs.read_text_arg(path) == "let x = 1\n"


def test_an_os_error_without_a_reason_is_reported_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An OSError with strerror=None must not print 'None' as the reason."""
    path = tmp_path / "prog.agl"

    def fail(self: Path, encoding: str = "utf-8", **_: object) -> str:
        error = OSError("unknown error")
        error.strerror = None
        raise error

    monkeypatch.setattr(Path, "read_text", fail)

    with pytest.raises(SystemExit) as raised:
        fs.read_text_arg(path)
    assert raised.value.code == 1
    assert "None" not in capsys.readouterr().err


class TestFsWriteNormal:
    def test_mkdir_creates_directory(self, tmp_path: Path) -> None:
        d = tmp_path / "new_dir"
        fs.mkdir(d)
        assert d.is_dir()

    def test_mkdir_creates_missing_parents(self, tmp_path: Path) -> None:
        d = tmp_path / "a" / "b" / "c"
        fs.mkdir(d)
        assert d.is_dir()

    def test_mkdir_tolerates_an_existing_directory(self, tmp_path: Path) -> None:
        existing = tmp_path / "existing.txt"
        existing.write_text("keep", encoding="utf-8")
        fs.mkdir(tmp_path)
        assert existing.read_text(encoding="utf-8") == "keep"

    @pytest.mark.parametrize("below", [False, True])
    def test_mkdir_names_the_file_in_its_way(self, tmp_path: Path, below: bool) -> None:
        file = tmp_path / "afile"
        file.touch()
        with pytest.raises(NotADirectoryError, match="afile"):
            fs.mkdir(file / "sub" if below else file)

    def test_write_text_creates_file(self, tmp_path: Path) -> None:
        f = tmp_path / "out.txt"
        fs.write_text(f, "content")
        assert f.read_text(encoding="utf-8") == "content"

    def test_write_text_overwrites(self, tmp_path: Path) -> None:
        f = tmp_path / "out.txt"
        f.write_text("old", encoding="utf-8")
        fs.write_text(f, "new")
        assert f.read_text(encoding="utf-8") == "new"

    def test_chmod_changes_mode(self, tmp_path: Path) -> None:
        f = tmp_path / "script.sh"
        f.write_text("#!/bin/sh\n", encoding="utf-8")
        fs.chmod(f, 0o755)
        mode = f.stat().st_mode & 0o777
        assert mode == 0o755

    def test_append_text_appends_content(self, tmp_path: Path) -> None:
        f = tmp_path / "log.txt"
        f.write_text("line1\n", encoding="utf-8")
        fs.append_text(f, "line2\n")
        assert f.read_text(encoding="utf-8") == "line1\nline2\n"

    def test_append_text_creates_file_if_missing(self, tmp_path: Path) -> None:
        f = tmp_path / "new.txt"
        fs.append_text(f, "hello")
        assert f.read_text(encoding="utf-8") == "hello"

    def test_rmtree_removes_directory_tree(self, tmp_path: Path) -> None:
        d = tmp_path / "tree"
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "file.txt").write_text("x", encoding="utf-8")
        fs.rmtree(d)
        assert not d.exists()

    def test_rmdir_removes_empty_directory(self, tmp_path: Path) -> None:
        d = tmp_path / "empty"
        d.mkdir()
        fs.rmdir(d)
        assert not d.exists()

    def test_unlink_removes_file(self, tmp_path: Path) -> None:
        f = tmp_path / "del.txt"
        f.write_text("bye", encoding="utf-8")
        fs.unlink(f)
        assert not f.exists()

    def test_unlink_missing_ok(self, tmp_path: Path) -> None:
        sibling = tmp_path / "sibling.txt"
        sibling.write_text("keep", encoding="utf-8")
        fs.unlink(tmp_path / "ghost.txt", missing_ok=True)
        assert list(tmp_path.iterdir()) == [sibling]
        assert sibling.read_text(encoding="utf-8") == "keep"

    def test_unlink_missing_raises_by_default(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            fs.unlink(tmp_path / "ghost.txt")


class TestFsWriteDryRun:
    def test_mkdir_dry_run_prints_and_skips(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        d = tmp_path / "new_dir"
        dry_run.set_enabled(True)
        fs.mkdir(d)
        assert not d.exists()
        captured = capsys.readouterr()
        assert "dry-run: agm mkdir" in captured.out
        assert str(d) in captured.out

    def test_write_text_dry_run_prints_and_skips(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        f = tmp_path / "out.txt"
        dry_run.set_enabled(True)
        fs.write_text(f, "should not write")
        assert not f.exists()
        captured = capsys.readouterr()
        assert "dry-run: agm write-file" in captured.out
        assert str(f) in captured.out

    def test_chmod_dry_run_prints_and_skips(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        f = tmp_path / "script.sh"
        f.write_text("#!/bin/sh\n", encoding="utf-8")
        original_mode = f.stat().st_mode & 0o777
        dry_run.set_enabled(True)
        fs.chmod(f, 0o755)
        assert (f.stat().st_mode & 0o777) == original_mode
        captured = capsys.readouterr()
        assert "dry-run: agm chmod" in captured.out
        assert "0o755" in captured.out
        assert str(f) in captured.out

    def test_append_text_dry_run_prints_and_skips(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        f = tmp_path / "log.txt"
        f.write_text("original\n", encoding="utf-8")
        dry_run.set_enabled(True)
        fs.append_text(f, "extra")
        assert f.read_text(encoding="utf-8") == "original\n"
        captured = capsys.readouterr()
        assert "dry-run: agm append-file" in captured.out
        assert str(f) in captured.out

    def test_rmtree_dry_run_prints_and_skips(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        d = tmp_path / "tree"
        d.mkdir()
        (d / "file.txt").write_text("x", encoding="utf-8")
        dry_run.set_enabled(True)
        fs.rmtree(d)
        assert d.exists()
        captured = capsys.readouterr()
        assert "dry-run: agm remove-tree" in captured.out
        assert str(d) in captured.out

    def test_rmdir_dry_run_prints_and_skips(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        d = tmp_path / "empty"
        d.mkdir()
        dry_run.set_enabled(True)
        fs.rmdir(d)
        assert d.exists()
        captured = capsys.readouterr()
        assert "dry-run: agm rmdir" in captured.out
        assert str(d) in captured.out

    def test_unlink_dry_run_prints_and_skips(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        f = tmp_path / "keep.txt"
        f.write_text("keep me", encoding="utf-8")
        dry_run.set_enabled(True)
        fs.unlink(f)
        assert f.exists()
        captured = capsys.readouterr()
        assert "dry-run: agm unlink" in captured.out
        assert str(f) in captured.out
