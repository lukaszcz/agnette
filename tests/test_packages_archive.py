"""Tests for deterministic package archive creation and verification."""

from __future__ import annotations

import hashlib
import os
import re
import struct
import tempfile
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path

import pytest

import agnette.packages.archive as package_archive
from agnette.packages.archive import (
    ArchiveError,
    ArchiveMetadata,
    extract_archive,
    validate_archive_source,
    verify_archive_discipline,
    write_archive,
)
from agnette.packages.layout import MODULE_TREE_DIRNAME
from agnette.packages.manifest import CommandSpec, expanded_commands
from agnette.packages.record import RecordEntry, serialize_record
from tests._package_helpers import archive_contents, write_zip
from tests._parse_counts import parse_counts
from tests._proc_helpers import open_fd_count


def _package_tree(tmp_path: Path) -> Path:
    root = tmp_path / "review_tools"
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (root / "package.toml").write_text(
        '[package]\nversion = "1.2.3"\nname = "review_tools"\n', encoding="utf-8"
    )
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        "program def main() -> unit = ()\n", encoding="utf-8"
    )
    return root


def _verify(archive_path: Path) -> ArchiveMetadata:
    """Verify *archive_path* through the production verify-and-extract path."""
    destination = Path(tempfile.mkdtemp(dir=archive_path.parent))
    return extract_archive(archive_path, destination)


def test_write_archive_is_deterministic_and_independent_of_git_directory(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    first = tmp_path / "first.agmpkg"
    second = tmp_path / "second.agmpkg"

    first_metadata = write_archive(root, first)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("different", encoding="utf-8")
    second_metadata = write_archive(root, second)

    assert first.read_bytes() == second.read_bytes()
    assert first_metadata == second_metadata
    with zipfile.ZipFile(first) as archive:
        assert archive.namelist() == [
            "review_tools-1.2.3/RECORD",
            "review_tools-1.2.3/package.toml",
            "review_tools-1.2.3/src/main.agl",
        ]
        assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist())
        assert all((info.external_attr >> 16) == 0o100644 for info in archive.infolist())


@pytest.mark.parametrize("literal", ["1.5", "1e-07", "1e+20", "-0.0"])
def test_extract_existing_archive_with_finite_float_config(tmp_path: Path, literal: str) -> None:
    prefix = "review_tools-1.2.3/"
    contents = {
        "package.toml": (
            '[package]\nname = "review_tools"\nversion = "1.2.3"\n\n'
            f"[config]\ntimeout = {literal}\n"
        ).encode(),
        "src/main.agl": b"program def main() -> unit = ()\n",
    }
    contents["RECORD"] = serialize_record(
        tuple(
            RecordEntry(name, hashlib.sha256(value).hexdigest()) for name, value in contents.items()
        )
    ).encode()
    archive = tmp_path / "existing.agmpkg"
    write_zip(archive, [(prefix + name, value) for name, value in sorted(contents.items())])

    extracted = extract_archive(archive, tmp_path / "extracted")

    assert extracted.manifest.config == {"timeout": Decimal(literal)}


def test_archive_round_trips_exact_decimal_config(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    manifest = root / "package.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + "[config]\np = 1.00000000000000000001\nvalues = [1e400, 1e-400]\n",
        encoding="utf-8",
    )
    archive = tmp_path / "package.agmpkg"

    created = write_archive(root, archive)
    extracted = extract_archive(archive, tmp_path / "extracted")

    assert extracted == created
    assert extracted.manifest.config == {
        "p": Decimal("1.00000000000000000001"),
        "values": [Decimal("1e400"), Decimal("1e-400")],
    }


def test_archive_keeps_environment_references_in_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_DIR", "/private/logs")
    root = _package_tree(tmp_path)
    manifest = root / "package.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + '[config]\ntrace-file = "$LOG_DIR/a.log"\n',
        encoding="utf-8",
    )
    archive = tmp_path / "package.agmpkg"

    write_archive(root, archive)
    extracted = extract_archive(archive, tmp_path / "extracted")

    assert extracted.manifest.config == {"trace-file": "$LOG_DIR/a.log"}


def test_write_archive_excludes_private_vcs_cache_archive_and_ignored_files(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / ".gitignore").write_text("ignored.txt\nnested/ignored.txt\n", encoding="utf-8")
    (root / ".hidden").write_text("hidden", encoding="utf-8")
    (root / "ignored.txt").write_text("ignored", encoding="utf-8")
    (root / "build.agmpkg").write_text("archive", encoding="utf-8")
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "module.pyc").write_text("cache", encoding="utf-8")
    (root / ".hg").mkdir()
    (root / ".hg" / "state").write_text("vcs", encoding="utf-8")
    (root / "nested").mkdir()
    (root / "nested" / "ignored.txt").write_text("ignored", encoding="utf-8")
    (root / "nested" / "kept.txt").write_text("kept", encoding="utf-8")

    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)

    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
    assert names == [
        "review_tools-1.2.3/RECORD",
        "review_tools-1.2.3/nested/kept.txt",
        "review_tools-1.2.3/package.toml",
        "review_tools-1.2.3/src/main.agl",
    ]


def test_archive_discipline_resolves_resources_relative_to_the_package_root(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    (root / "prompts").mkdir()
    (root / "prompts" / "review.md").write_text("prompt", encoding="utf-8")
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        'let prompt = resource("prompts/review.md")\nprogram def main() -> unit = ()\n',
        encoding="utf-8",
    )
    archive_path = tmp_path / "package.agmpkg"

    metadata = write_archive(root, archive_path)

    assert validate_archive_source(root) == metadata.manifest
    assert verify_archive_discipline(archive_path) == metadata


def test_write_archive_bakes_a_source_declared_command_into_the_manifest(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        '@command("tools launch")\n@doc("Launch review")\nprogram def main() -> unit = ()\n',
        encoding="utf-8",
    )
    archive_path = tmp_path / "package.agmpkg"

    metadata = write_archive(root, archive_path)

    expected = {"tools launch": CommandSpec(program="review_tools/main::main", doc="Launch review")}
    assert metadata.manifest.commands == expected
    assert _verify(archive_path).manifest.commands == expected


def test_validate_archive_source_reports_overlapping_manifest_and_source_commands(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    (root / "package.toml").write_text(
        '[package]\nversion = "1.2.3"\nname = "review_tools"\n\n'
        '[commands]\n"tools launch" = { program = "review_tools/other::main" }\n',
        encoding="utf-8",
    )
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        '@command("tools launch")\nprogram def main() -> unit = ()\n', encoding="utf-8"
    )

    with pytest.raises(ArchiveError, match="tools launch"):
        validate_archive_source(root)


def test_validate_archive_source_reports_an_alias_colliding_with_a_source_declared_command(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    (root / "package.toml").write_text(
        '[package]\nversion = "1.2.3"\nname = "review_tools"\n\n'
        '[commands]\nbuild = { program = "review_tools/b::main" }\n\n'
        '[aliases]\nshipit = "build"\n',
        encoding="utf-8",
    )
    (root / MODULE_TREE_DIRNAME / "b.agl").write_text(
        "program def main() -> unit = ()\n", encoding="utf-8"
    )
    (root / MODULE_TREE_DIRNAME / "ship.agl").write_text(
        '@command("shipit")\nprogram def main() -> unit = ()\n', encoding="utf-8"
    )

    with pytest.raises(ArchiveError, match="shipit"):
        validate_archive_source(root)


def test_write_archive_accepts_a_manifest_group_satisfied_only_by_a_program_registered_descendant(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    (root / "package.toml").write_text(
        '[package]\nversion = "1.2.3"\nname = "review_tools"\n\n'
        '[commands.devel]\ndoc = "Development workflows"\n',
        encoding="utf-8",
    )
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        '@command("devel review")\nprogram def review() -> unit = ()\n', encoding="utf-8"
    )
    archive_path = tmp_path / "package.agmpkg"

    metadata = write_archive(root, archive_path)

    assert metadata.manifest.commands["devel"].program is None
    assert metadata.manifest.commands["devel review"].program == "review_tools/main::review"


def test_write_archive_accepts_an_alias_targeting_a_program_registered_command(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    (root / "package.toml").write_text(
        '[package]\nversion = "1.2.3"\nname = "review_tools"\n\n'
        '[commands.devel]\ndoc = "Development workflows"\n\n'
        '[aliases]\nrev = "devel review"\n',
        encoding="utf-8",
    )
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        '@command("devel review")\nprogram def review() -> unit = ()\n', encoding="utf-8"
    )
    archive_path = tmp_path / "package.agmpkg"

    metadata = write_archive(root, archive_path)

    assert expanded_commands(metadata.manifest)["rev"].program == "review_tools/main::review"


def test_write_archive_rejects_a_genuinely_empty_command_group(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / "package.toml").write_text(
        '[package]\nversion = "1.2.3"\nname = "review_tools"\n\n'
        '[commands.devel]\ndoc = "Development workflows"\n',
        encoding="utf-8",
    )

    with pytest.raises(ArchiveError, match="devel"):
        write_archive(root, tmp_path / "package.agmpkg")


def test_write_archive_rejects_an_alias_naming_nothing(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / "package.toml").write_text(
        '[package]\nversion = "1.2.3"\nname = "review_tools"\n\n[aliases]\nrev = "devel review"\n',
        encoding="utf-8",
    )

    with pytest.raises(ArchiveError, match="rev"):
        write_archive(root, tmp_path / "package.agmpkg")


def test_archive_discipline_accepts_a_nonempty_directory_resource(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / "assets").mkdir()
    (root / "assets" / "logo.txt").write_text("logo", encoding="utf-8")
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        'let assets = resource("assets")\nprogram def main() -> unit = ()\n', encoding="utf-8"
    )

    archive_path = tmp_path / "package.agmpkg"

    metadata = write_archive(root, archive_path)

    assert verify_archive_discipline(archive_path) == metadata


def test_write_archive_materializes_source_symlinks_and_rejects_casefolding_collisions(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    (root / "linked.agl").symlink_to(root / MODULE_TREE_DIRNAME / "main.agl")
    archive_path = tmp_path / "linked.agmpkg"

    descriptors = open_fd_count()
    write_archive(root, archive_path)
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    extract_archive(archive_path, extracted)

    assert open_fd_count() == descriptors
    assert (extracted / "linked.agl").read_text(encoding="utf-8") == (
        "program def main() -> unit = ()\n"
    )
    assert not (extracted / "linked.agl").is_symlink()

    (root / "linked.agl").unlink()
    (root / "README").write_text("one", encoding="utf-8")
    (root / "readme").write_text("two", encoding="utf-8")
    with pytest.raises(ArchiveError):
        write_archive(root, tmp_path / "collision.agmpkg")


@pytest.mark.skipif(os.name != "posix", reason="requires Unix FIFO support")
def test_archive_source_operations_reject_a_fifo(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    os.mkfifo(root / "pipe")

    with pytest.raises(ArchiveError):
        validate_archive_source(root)
    with pytest.raises(ArchiveError):
        write_archive(root, tmp_path / "package.agmpkg")


def test_extraction_returns_the_written_archive_metadata(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    metadata = write_archive(root, archive_path)

    extracted = tmp_path / "extracted"
    extracted.mkdir()
    read_metadata = extract_archive(archive_path, extracted)

    assert read_metadata == metadata
    assert read_metadata.manifest.name == "review_tools"
    assert str(read_metadata.manifest.version) == "1.2.3"
    assert (extracted / MODULE_TREE_DIRNAME / "main.agl").is_file()


def test_archive_verification_rejects_a_record_that_does_not_match_its_contents(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    prefix = "review_tools-1.2.3/"
    with zipfile.ZipFile(archive_path) as source:
        contents = {info.filename: source.read(info) for info in source.infolist()}
    contents[prefix + "src/main.agl"] = b"changed"
    write_zip(archive_path, list(contents.items()))

    with pytest.raises(ArchiveError, match="RECORD") as rejected:
        _verify(archive_path)

    assert "src/main.agl" in str(rejected.value)
    assert "package.toml" not in str(rejected.value)


def test_write_archive_refuses_destinations_inside_the_source_tree(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    manifest = root / "package.toml"
    original_manifest = manifest.read_bytes()

    with pytest.raises(ArchiveError):
        write_archive(root, manifest)

    assert manifest.read_bytes() == original_manifest


def test_write_archive_refuses_symlink_destination_aliasing_the_source_tree(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    manifest = root / "package.toml"
    original_manifest = manifest.read_bytes()
    destination = tmp_path / "package.agmpkg"
    destination.symlink_to(manifest)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert manifest.read_bytes() == original_manifest
    assert destination.is_symlink()


def test_write_archive_refuses_hard_link_destination_aliasing_a_source_file(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    source = root / MODULE_TREE_DIRNAME / "main.agl"
    original_source = source.read_bytes()
    destination = tmp_path / "package.agmpkg"
    destination.hardlink_to(source)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert source.read_bytes() == original_source
    assert destination.read_bytes() == original_source


def test_write_archive_atomically_replaces_a_destination_hardlinked_at_replace_seam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    source = root / MODULE_TREE_DIRNAME / "main.agl"
    original_source = source.read_bytes()
    destination = tmp_path / "package.agmpkg"
    destination.write_text("previous archive", encoding="utf-8")
    replace = os.rename

    def replace_destination(
        temporary: str,
        target: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        assert target == destination.name
        assert src_dir_fd is not None
        assert os.stat(temporary, dir_fd=src_dir_fd).st_mode & 0o777 == 0o600
        destination.unlink()
        destination.hardlink_to(source)
        replace(temporary, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(package_archive.os, "rename", replace_destination)

    metadata = write_archive(root, destination)

    assert source.read_bytes() == original_source
    assert destination.stat().st_ino != source.stat().st_ino
    assert _verify(destination) == metadata


def test_write_archive_enforces_the_archive_entry_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRIES", 2)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert not destination.exists()


@pytest.mark.parametrize("limit_name", ["MAX_ARCHIVE_ENTRY_SIZE", "MAX_ARCHIVE_TOTAL_SIZE"])
def test_write_archive_enforces_verifier_size_limits_before_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit_name: str
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"
    destination.write_bytes(b"existing archive")
    monkeypatch.setattr(package_archive, limit_name, 1)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert destination.read_bytes() == b"existing archive"


def test_write_archive_rejects_oversized_source_before_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    payload = root / MODULE_TREE_DIRNAME / "large.bin"
    payload.write_bytes(b"x" * 2048)
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRY_SIZE", 1024)
    original_read_bytes = Path.read_bytes

    def read_bytes(path: Path) -> bytes:
        if path == payload:
            raise AssertionError("oversized payload was read")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)

    with pytest.raises(ArchiveError):
        write_archive(root, tmp_path / "package.agmpkg")


def _after_source_stat(
    monkeypatch: pytest.MonkeyPatch, payload: Path, change: Callable[[], None]
) -> None:
    """Run *change* right after *payload*'s size is inspected for the archive."""
    original_stat = Path.stat
    changed: list[Path] = []

    def stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        result = original_stat(path, follow_symlinks=follow_symlinks)
        if path == payload and not changed:
            changed.append(path)
            change()
        return result

    monkeypatch.setattr(Path, "stat", stat)


def test_write_archive_reports_source_stat_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    payload = root / MODULE_TREE_DIRNAME / "payload.bin"
    payload.write_bytes(b"payload")
    original_stat = Path.stat

    def stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == payload:
            raise OSError("denied")
        return original_stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", stat)

    with pytest.raises(ArchiveError, match="payload.bin"):
        write_archive(root, tmp_path / "package.agmpkg")
    assert not (tmp_path / "package.agmpkg").exists()


@pytest.mark.parametrize("limit", ["MAX_ARCHIVE_ENTRY_SIZE", "MAX_ARCHIVE_TOTAL_SIZE"])
def test_write_archive_rejects_a_source_that_grows_past_a_limit_after_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    root = _package_tree(tmp_path)
    payload = root / MODULE_TREE_DIRNAME / "payload.bin"
    payload.write_bytes(b"small")
    monkeypatch.setattr(package_archive, limit, 4096)
    _after_source_stat(monkeypatch, payload, lambda: payload.write_bytes(b"x" * 8192))

    with pytest.raises(ArchiveError):
        write_archive(root, tmp_path / "package.agmpkg")
    assert not (tmp_path / "package.agmpkg").exists()


def test_write_archive_counts_every_file_towards_the_total_after_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file that grew fits the limit alone, but not beside its neighbour."""
    root = _package_tree(tmp_path)
    (root / "neighbour.bin").write_bytes(b"x" * 3000)
    payload = root / "payload.bin"
    payload.write_bytes(b"small")
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_TOTAL_SIZE", 4096)
    _after_source_stat(monkeypatch, payload, lambda: payload.write_bytes(b"x" * 3000))

    with pytest.raises(ArchiveError):
        write_archive(root, tmp_path / "package.agmpkg")
    assert not (tmp_path / "package.agmpkg").exists()


def test_write_archive_reports_a_source_removed_after_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    payload = root / MODULE_TREE_DIRNAME / "payload.bin"
    payload.write_bytes(b"payload")
    _after_source_stat(monkeypatch, payload, payload.unlink)

    with pytest.raises(ArchiveError, match="payload.bin"):
        write_archive(root, tmp_path / "package.agmpkg")
    assert not (tmp_path / "package.agmpkg").exists()


def test_write_archive_replaces_a_destination_symlink_without_writing_its_target(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    target = tmp_path / "unrelated.txt"
    target.write_text("unrelated", encoding="utf-8")
    destination = tmp_path / "package.agmpkg"
    destination.symlink_to(target)

    metadata = write_archive(root, destination)

    assert target.read_text(encoding="utf-8") == "unrelated"
    assert not destination.is_symlink()
    assert _verify(destination) == metadata


def test_write_archive_keeps_publication_in_opened_parent_after_parent_symlink_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination_parent = tmp_path / "output"
    destination_parent.mkdir()
    destination = destination_parent / "package.agmpkg"
    destination.write_text("previous archive", encoding="utf-8")
    displaced_parent = tmp_path / "displaced-output"
    replace = os.rename

    def replace_destination(
        temporary: str,
        target: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        replace(destination_parent, displaced_parent)
        destination_parent.symlink_to(root, target_is_directory=True)
        replace(temporary, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(package_archive.os, "rename", replace_destination)

    metadata = write_archive(root, destination)

    assert not (root / "package.agmpkg").exists()
    assert _verify(displaced_parent / "package.agmpkg") == metadata


def test_write_archive_rejects_source_root_rebound_to_publication_parent_after_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination_parent = tmp_path / "output"
    destination = destination_parent / "package.agmpkg"
    open_directory = os.open

    def rebind_source_before_opening_parent(
        path: str | Path, flags: int, *args: object, **kwargs: object
    ) -> int:
        if path == destination_parent:
            root.rename(destination_parent)
            root.mkdir()
        return open_directory(path, flags, *args, **kwargs)

    monkeypatch.setattr(package_archive.os, "open", rebind_source_before_opening_parent)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert not destination.exists()


def test_write_archive_rejects_parent_moved_into_source_after_initial_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    source = root / MODULE_TREE_DIRNAME / "main.agl"
    original_source = source.read_bytes()
    destination_parent = tmp_path / "output"
    destination_parent.mkdir()
    destination = destination_parent / "package.agmpkg"
    link = os.link

    def move_parent_into_source_after_writing(source: str, target: str, **kwargs: object) -> None:
        destination_parent.rename(root / "output")
        link(source, target, **kwargs)

    monkeypatch.setattr(package_archive.os, "link", move_parent_into_source_after_writing)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert source.read_bytes() == original_source
    assert not (root / "output" / destination.name).exists()
    assert not list((root / "output").glob(".package.agmpkg.*"))


@pytest.mark.parametrize("existing_destination", [False, True])
def test_write_archive_reports_and_rolls_back_a_detected_parent_move_into_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_destination: bool
) -> None:
    """Concurrent namespace mutation is unsupported but reported when detected."""

    root = _package_tree(tmp_path)
    source = root / MODULE_TREE_DIRNAME / "main.agl"
    original_source = source.read_bytes()
    root_collision = root / "package.agmpkg"
    root_collision.write_bytes(b"root source collision")
    collision = root / "nested" / "package.agmpkg"
    collision.parent.mkdir()
    collision.write_bytes(b"nested source collision")
    destination_parent = tmp_path / "output"
    destination_parent.mkdir()
    destination = destination_parent / "package.agmpkg"
    if existing_destination:
        destination.write_bytes(b"previous archive")
    replace = os.rename
    moved = False

    def move_parent_then_replace(
        temporary: str,
        target: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal moved
        if not moved:
            moved = True
            replace(destination_parent, root / "published-output")
        replace(temporary, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(package_archive.os, "rename", move_parent_then_replace)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert source.read_bytes() == original_source
    assert root_collision.read_bytes() == b"root source collision"
    assert collision.read_bytes() == b"nested source collision"
    published = root / "published-output" / destination.name
    if existing_destination:
        assert published.read_bytes() == b"previous archive"
    else:
        assert not published.exists()


def test_write_archive_reports_a_containment_error_when_rollback_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination_parent = tmp_path / "output"
    destination_parent.mkdir()
    destination = destination_parent / "package.agmpkg"
    replace = os.rename
    unlink = os.unlink
    moved = False

    def move_parent_then_replace(
        temporary: str,
        target: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal moved
        if not moved:
            moved = True
            replace(destination_parent, root / "published-output")
        replace(temporary, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    def fail_published_unlink(path: str, *, dir_fd: int | None = None) -> None:
        if path == destination.name:
            raise OSError("denied")
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(package_archive.os, "rename", move_parent_then_replace)
    monkeypatch.setattr(package_archive.os, "unlink", fail_published_unlink)

    with pytest.raises(ArchiveError) as error:
        write_archive(root, destination)

    assert getattr(error.value, "__notes__", [])


def test_write_archive_rejects_parent_swapped_to_source_before_opening_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination_parent = tmp_path / "output"
    destination_parent.mkdir()
    destination = destination_parent / "package.agmpkg"
    displaced_parent = tmp_path / "displaced-output"
    open_directory = os.open

    def swap_parent_before_open(
        path: str | Path, flags: int, *args: object, **kwargs: object
    ) -> int:
        if path == destination_parent:
            destination_parent.rename(displaced_parent)
            destination_parent.symlink_to(root, target_is_directory=True)
        return open_directory(path, flags, *args, **kwargs)

    monkeypatch.setattr(package_archive.os, "open", swap_parent_before_open)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert not (root / "package.agmpkg").exists()


@pytest.mark.parametrize("fail_after_open", [False, True])
def test_write_archive_reports_uninspectable_source_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_after_open: bool
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"
    open_directory = os.open
    source_fd: int | None = None
    fstat = os.fstat

    def open_source_root(path: str | Path, flags: int, *args: object, **kwargs: object) -> int:
        nonlocal source_fd
        if path == root and not fail_after_open:
            raise OSError("denied")
        fd = open_directory(path, flags, *args, **kwargs)
        if path == root:
            source_fd = fd
        return fd

    def fail_source_stat(fd: int) -> os.stat_result:
        if fail_after_open and fd == source_fd:
            raise OSError("denied")
        return fstat(fd)

    monkeypatch.setattr(package_archive.os, "open", open_source_root)
    monkeypatch.setattr(package_archive.os, "fstat", fail_source_stat)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert not destination.exists()


def test_write_archive_reports_uninspectable_opened_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"

    def fail_duplicate(_: int) -> int:
        raise OSError("denied")

    monkeypatch.setattr(package_archive.os, "dup", fail_duplicate)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)


def test_write_archive_fails_closed_when_directory_publication_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    manifest = root / "package.toml"
    original_manifest = manifest.read_bytes()
    destination_parent = tmp_path / "output"
    destination_parent.mkdir()
    destination = destination_parent / "package.toml"
    displaced_parent = tmp_path / "displaced-output"
    named_temporary = tempfile.NamedTemporaryFile
    monkeypatch.delattr(package_archive.os, "O_DIRECTORY")

    def swap_parent_before_temporary(*args: object, **kwargs: object) -> object:
        destination_parent.rename(displaced_parent)
        destination_parent.symlink_to(root, target_is_directory=True)
        return named_temporary(*args, **kwargs)

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", swap_parent_before_temporary)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert manifest.read_bytes() == original_manifest
    assert not list(root.glob(".package.toml.*.tmp"))


@pytest.mark.parametrize("operation", [os.open, os.rename, os.unlink, os.link])
def test_write_archive_fails_closed_before_publication_without_a_required_dir_fd_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: object
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"
    supported = os.supports_dir_fd - {operation}
    monkeypatch.setattr(package_archive.os, "supports_dir_fd", supported)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert not destination.exists()
    assert not list(tmp_path.glob(".package.agmpkg.*"))


def test_write_archive_removes_temporary_file_when_replacement_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"

    def fail_replace(_: str, __: str, **___: object) -> None:
        raise OSError("denied")

    monkeypatch.setattr(package_archive.os, "rename", fail_replace)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert not list(tmp_path.glob(".package.agmpkg.*"))


def test_write_archive_cleans_up_temporary_file_when_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"

    def interrupt_replace(_: str, __: str, **___: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(package_archive.os, "rename", interrupt_replace)

    with pytest.raises(KeyboardInterrupt):
        write_archive(root, destination)

    assert not list(tmp_path.glob(".package.agmpkg.*"))


def test_write_archive_tolerates_a_temporary_file_removed_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"

    def remove_temporary_then_fail(
        temporary: str, _: str, *, src_dir_fd: int | None = None, **__: object
    ) -> None:
        assert src_dir_fd is not None
        os.unlink(temporary, dir_fd=src_dir_fd)
        raise OSError("denied")

    monkeypatch.setattr(package_archive.os, "rename", remove_temporary_then_fail)

    with pytest.raises(ArchiveError):
        write_archive(root, destination)


def test_write_archive_retains_the_write_error_when_temporary_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"
    unlink = os.unlink

    # Patching os.unlink reaches every caller in the process, not just the
    # archive writer, so only the archive's own temporary fails here.
    def fail_temporary_unlink(path: str | Path, *, dir_fd: int | None = None) -> None:
        if str(path).startswith(".package.agmpkg."):
            raise OSError("denied")
        unlink(path, dir_fd=dir_fd)

    def fail_replace(_: str, __: str, **___: object) -> None:
        raise OSError("denied")

    with monkeypatch.context() as patch:
        patch.setattr(package_archive.os, "unlink", fail_temporary_unlink)
        patch.setattr(package_archive.os, "rename", fail_replace)
        with pytest.raises(ArchiveError) as error:
            write_archive(root, destination)

    assert getattr(error.value.__cause__, "__notes__", [])
    for temporary in tmp_path.glob(".package.agmpkg.*"):
        temporary.unlink()


def test_write_archive_reports_uninspectable_destination_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    destination = tmp_path / "package.agmpkg"
    original_stat = Path.stat

    def fail_destination_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == destination:
            raise OSError("denied")
        return original_stat(path, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", fail_destination_stat)
        with pytest.raises(ArchiveError):
            write_archive(root, destination)

    destination.write_text("archive", encoding="utf-8")
    source = root / MODULE_TREE_DIRNAME / "main.agl"

    def fail_source_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == source and follow_symlinks:
            raise OSError("denied")
        return original_stat(path, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", fail_source_stat)
        with pytest.raises(ArchiveError):
            write_archive(root, destination)


def test_write_archive_reports_invalid_roots_manifests_and_destinations(tmp_path: Path) -> None:
    with pytest.raises(ArchiveError, match="does not exist"):
        write_archive(tmp_path / "missing", tmp_path / "package.agmpkg")

    package = _package_tree(tmp_path)
    linked = tmp_path / "linked"
    linked.symlink_to(package, target_is_directory=True)
    with pytest.raises(ArchiveError):
        write_archive(linked, tmp_path / "package.agmpkg")

    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ArchiveError):
        write_archive(root, tmp_path / "package.agmpkg")

    with pytest.raises(ArchiveError):
        write_archive(package, tmp_path / "missing" / "package.agmpkg")


def test_write_archive_reports_unreadable_source_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    unreadable = root / "unreadable"
    unreadable.mkdir()
    destination = tmp_path / "package.agmpkg"
    original_iterdir = Path.iterdir

    def fail_unreadable_directory(path: Path) -> Iterator[Path]:
        if path == unreadable:
            raise OSError("denied")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", fail_unreadable_directory)
    with pytest.raises(ArchiveError):
        write_archive(root, destination)

    assert not destination.exists()


def test_write_archive_reports_uninspectable_source_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    source = root / MODULE_TREE_DIRNAME / "main.agl"
    original_lstat = Path.lstat

    def fail_source_lstat(path: Path) -> os.stat_result:
        if path == source:
            raise OSError("denied")
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", fail_source_lstat)
    with pytest.raises(ArchiveError):
        write_archive(root, tmp_path / "package.agmpkg")


def test_write_archive_rejects_unreadable_source_files_and_gitignores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    source = root / "source.txt"
    source.write_text("source", encoding="utf-8")
    original_open = Path.open

    def fail_source_read(path: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
        if path == source and mode == "rb":
            raise PermissionError("denied")
        return original_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_source_read)
        with pytest.raises(ArchiveError, match="source.txt"):
            write_archive(root, tmp_path / "package.agmpkg")

    (root / ".gitignore").write_bytes(b"\xff")
    with pytest.raises(ArchiveError):
        write_archive(root, tmp_path / "package.agmpkg")


def test_write_archive_normalizes_complete_manifest_and_nested_gitignore(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / "package.toml").write_text(
        """[package]
name = "review_tools"
version = "1.2.3"
description = "A review"
license = "MIT"
authors = ["Ada"]
repository = "https://example.test/review"
keywords = ["review"]

[dependencies]
alpha = "1"
tools = { version = "2", path = "../tools" }
remote = { version = "3", url = "https://example.test/remote.agmpkg", hash = "sha256:<HASH>" }

[commands]
"review all" = { program = "review_tools/main::main", doc = "Review all" }
quick = { program = "review_tools/main::main" }
""".replace("<HASH>", "a" * 64),
        encoding="utf-8",
    )
    nested = root / "nested"
    nested.mkdir()
    (nested / ".gitignore").write_text("/ignored.txt\n!kept.txt\n", encoding="utf-8")
    (nested / "ignored.txt").write_text("ignored", encoding="utf-8")
    (nested / "kept.txt").write_text("kept", encoding="utf-8")
    (root / "RECORD").write_text("old", encoding="utf-8")

    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)

    contents = archive_contents(archive_path)
    prefix = "review_tools-1.2.3/"
    assert 'path = "../tools"' in (root / "package.toml").read_text(encoding="utf-8")
    assert prefix + "nested/ignored.txt" not in contents
    assert prefix + "nested/kept.txt" in contents
    assert contents[prefix + "package.toml"] == (
        b"[package]\n"
        b'name = "review_tools"\n'
        b'version = "1.2.3"\n'
        b'description = "A review"\n'
        b'license = "MIT"\n'
        b'repository = "https://example.test/review"\n'
        b'authors = ["Ada"]\n'
        b'keywords = ["review"]\n\n'
        b"[dependencies]\n"
        b'alpha = "1.0.0"\n'
        b'remote = { version = "3.0.0", url = "https://example.test/remote.agmpkg", '
        + b'hash = "sha256:'
        + b"a" * 64
        + b'" }\n'
        b'tools = "2.0.0"\n\n'
        b"[commands]\n"
        b'quick = { program = "review_tools/main::main" }\n'
        b'"review all" = { program = "review_tools/main::main", doc = "Review all" }\n'
    )


def test_write_archive_quotes_unicode_command_keys_in_normalized_manifest(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / "package.toml").write_text(
        """[package]
name = "review_tools"
version = "1.2.3"

[commands]
"café" = { program = "review_tools/main::main" }
""",
        encoding="utf-8",
    )
    archive_path = tmp_path / "package.agmpkg"

    metadata = write_archive(root, archive_path)

    contents = archive_contents(archive_path)
    assert (
        b'"caf\xc3\xa9" = { program = "review_tools/main::main" }'
        in contents["review_tools-1.2.3/package.toml"]
    )
    assert _verify(archive_path) == metadata


def test_nested_gitignore_preserves_basename_wildcard_and_negation_semantics(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    nested = root / "nested"
    (nested / "deeper" / "assets").mkdir(parents=True)
    (nested / "assets").mkdir()
    (nested / ".gitignore").write_text(
        "# note.txt\n\n*.tmp\n!kept.tmp\n!/anchored.tmp\nassets/*.dat\n", encoding="utf-8"
    )
    for relative in (
        "# note.txt",
        "drop.tmp",
        "kept.tmp",
        "anchored.tmp",
        "deeper/drop.tmp",
        "deeper/kept.tmp",
        "deeper/anchored.tmp",
        "assets/drop.dat",
        "deeper/assets/drop.dat",
    ):
        (nested / relative).write_text(relative, encoding="utf-8")

    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)

    names = archive_contents(archive_path)
    prefix = "review_tools-1.2.3/nested/"
    assert prefix + "drop.tmp" not in names
    assert prefix + "deeper/drop.tmp" not in names
    assert prefix + "assets/drop.dat" not in names
    assert prefix + "deeper/anchored.tmp" not in names
    assert prefix + "# note.txt" in names
    assert prefix + "kept.tmp" in names
    assert prefix + "anchored.tmp" in names
    assert prefix + "deeper/kept.tmp" in names
    assert prefix + "deeper/assets/drop.dat" in names


def test_nested_gitignore_cannot_reinclude_a_file_in_an_ignored_parent(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    nested = root / "nested"
    nested.mkdir()
    (root / ".gitignore").write_text("nested/\n", encoding="utf-8")
    (nested / ".gitignore").write_text("!kept.txt\n", encoding="utf-8")
    (nested / "kept.txt").write_text("kept", encoding="utf-8")

    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)

    assert "review_tools-1.2.3/nested/kept.txt" not in archive_contents(archive_path)


@pytest.mark.parametrize(
    "contents",
    [
        [],
        [("review_tools-1.2.3/RECORD", b"")],
        [
            ("review_tools-1.2.3/package.toml", b""),
            ("review_tools-1.2.3/RECORD", b""),
        ],
        [
            ("other/file", b""),
            ("review_tools-1.2.3/RECORD", b""),
            ("review_tools-1.2.3/package.toml", b""),
        ],
        [
            ("review_tools-1.2.3/../escape", b""),
            ("review_tools-1.2.3/RECORD", b""),
            ("review_tools-1.2.3/package.toml", b""),
        ],
        [
            ("review_tools-1.2.3/RECORD", b""),
            ("review_tools-1.2.3/README", b""),
            ("review_tools-1.2.3/package.toml", b""),
            ("review_tools-1.2.3/readme", b""),
        ],
    ],
)
def test_archive_verification_rejects_unsafe_layouts(
    tmp_path: Path, contents: list[tuple[str, bytes]]
) -> None:
    archive_path = tmp_path / "invalid.agmpkg"
    write_zip(archive_path, contents)

    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_verification_rejects_a_current_directory_entry(tmp_path: Path) -> None:
    """A ``"."`` entry names no path component, so it has no directory prefix."""

    archive_path = tmp_path / "dot.agmpkg"
    write_zip(archive_path, [(".", b"")])

    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_verification_rejects_file_descendant_conflicts(tmp_path: Path) -> None:
    archive_path = tmp_path / "conflict.agmpkg"
    write_zip(
        archive_path,
        [
            ("review_tools-1.2.3/RECORD", b""),
            ("review_tools-1.2.3/package.toml", b""),
            ("review_tools-1.2.3/src/custom", b""),
            ("review_tools-1.2.3/src/custom/main.agl", b""),
        ],
    )

    with pytest.raises(ArchiveError, match=r"src/custom' .*src/custom/main\.agl"):
        _verify(archive_path)


def test_archive_verification_rejects_repeated_entries(tmp_path: Path) -> None:
    archive_path = tmp_path / "duplicate.agmpkg"
    with pytest.warns(UserWarning, match="Duplicate name"):
        write_zip(
            archive_path,
            [
                ("review_tools-1.2.3/RECORD", b""),
                ("review_tools-1.2.3/package.toml", b""),
                ("review_tools-1.2.3/package.toml", b""),
            ],
        )

    with pytest.raises(ArchiveError, match=r"package\.toml"):
        _verify(archive_path)


def test_archive_verification_rejects_a_symlink_entry(tmp_path: Path) -> None:
    archive_path = tmp_path / "symlink.agmpkg"
    with zipfile.ZipFile(archive_path, "w") as archive:
        record = zipfile.ZipInfo("review_tools-1.2.3/RECORD")
        record.external_attr = 0o120777 << 16
        archive.writestr(record, b"")
        archive.writestr("review_tools-1.2.3/package.toml", b"")

    with pytest.raises(ArchiveError, match="RECORD"):
        _verify(archive_path)


def test_archive_readers_wrap_unreadable_archives(tmp_path: Path) -> None:
    missing = tmp_path / "missing.agmpkg"

    with pytest.raises(ArchiveError):
        _verify(missing)


def test_archive_reader_rejects_manifest_prefix_and_record_errors(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    prefix = "review_tools-1.2.3/"

    contents[prefix + "package.toml"] = b"[package\n"
    write_zip(archive_path, list(contents.items()))
    with pytest.raises(ArchiveError, match=r"package\.toml"):
        _verify(archive_path)

    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    contents[prefix + "RECORD"] = b"\xff"
    write_zip(archive_path, list(contents.items()))
    with pytest.raises(ArchiveError, match="RECORD"):
        _verify(archive_path)

    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    contents[prefix + "RECORD"] = contents[prefix + "RECORD"].replace(b"\n", b"\r\n")
    write_zip(archive_path, list(contents.items()))
    with pytest.raises(ArchiveError):
        _verify(archive_path)


@pytest.mark.parametrize("missing", ["package.toml", "RECORD"])
def test_archive_reader_rejects_a_tree_without_its_manifest_or_its_record(
    tmp_path: Path, missing: str
) -> None:
    """Neither bookkeeping file may be left out, whichever one it is."""
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    del contents["review_tools-1.2.3/" + missing]
    write_zip(archive_path, list(contents.items()))

    with pytest.raises(ArchiveError, match=f"no .*{missing}"):
        _verify(archive_path)


def test_archive_reader_rejects_unsorted_record_and_mismatched_prefix(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    prefix = "review_tools-1.2.3/"
    record = contents[prefix + "RECORD"].decode().splitlines()
    contents[prefix + "RECORD"] = ("\n".join(reversed(record)) + "\n").encode()
    write_zip(archive_path, list(contents.items()))
    with pytest.raises(ArchiveError):
        _verify(archive_path)

    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    renamed = {name.replace(prefix, "other-1.2.3/"): value for name, value in contents.items()}
    write_zip(archive_path, list(renamed.items()))
    with pytest.raises(ArchiveError):
        _verify(archive_path)


@pytest.mark.parametrize(
    "component", ["CON", "aux.txt", "lpt1", "trailing.", "trailing ", "bad?.txt", "bad\tname.txt"]
)
def test_write_archive_rejects_windows_portability_invalid_components(
    tmp_path: Path, component: str
) -> None:
    root = _package_tree(tmp_path)
    (root / component).write_text("bad", encoding="utf-8")

    with pytest.raises(ArchiveError, match=re.escape(repr(component))):
        write_archive(root, tmp_path / "package.agmpkg")


def test_an_archive_path_component_has_at_most_255_characters(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / ("a" * 255)).write_text("longest", encoding="utf-8")
    archive_path = tmp_path / "package.agmpkg"

    metadata = write_archive(root, archive_path)
    assert _verify(archive_path) == metadata

    contents = archive_contents(archive_path)
    prefix = "review_tools-1.2.3/"
    contents[prefix + "a" * 256] = contents.pop(prefix + "a" * 255)
    _write_recorded_zip(archive_path, prefix, dict(sorted(contents.items())))
    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_write_archive_rejects_excessive_path_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_PATH_COMPONENTS", 3)
    nested = root / "one" / "two" / "three"
    nested.mkdir(parents=True)
    (nested / "value.txt").write_text("bad", encoding="utf-8")

    with pytest.raises(ArchiveError):
        write_archive(root, tmp_path / "package.agmpkg")


@pytest.mark.parametrize(
    "offset",
    [
        pytest.param(4, id="create-version"),
        pytest.param(5, id="create-system"),
        pytest.param(6, id="extract-version"),
        pytest.param(7, id="reserved"),
        pytest.param(8, id="flags"),
        pytest.param(12, id="time"),
        pytest.param(34, id="disk"),
        pytest.param(36, id="internal-attributes"),
        pytest.param(38, id="external-attributes"),
    ],
)
def test_archive_readers_reject_a_noncanonical_zip_entry_field(tmp_path: Path, offset: int) -> None:
    archive_path = tmp_path / "package.agmpkg"
    write_archive(_package_tree(tmp_path), archive_path)
    raw = bytearray(archive_path.read_bytes())
    raw[raw.index(b"PK\x01\x02") + offset] ^= 0x01
    archive_path.write_bytes(raw)

    with pytest.raises(ArchiveError):
        _verify(archive_path)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("extra", b"\xfe\xca\x00\x00"),
        ("comment", b"note"),
        ("compress_type", zipfile.ZIP_STORED),
    ],
)
def test_archive_readers_reject_noncanonical_zip_entry_data(
    tmp_path: Path, field: str, value: object
) -> None:
    archive_path = tmp_path / "package.agmpkg"
    write_archive(_package_tree(tmp_path), archive_path)
    with zipfile.ZipFile(archive_path) as source:
        entries = [(info, source.read(info)) for info in source.infolist()]
    setattr(entries[0][0], field, value)
    with zipfile.ZipFile(archive_path, "w") as archive:
        for info, content in entries:
            archive.writestr(info, content)

    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_readers_reject_zip_archive_comments(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    with zipfile.ZipFile(archive_path, "a") as archive:
        archive.comment = b"noncanonical"

    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_readers_reject_windows_invalid_names_and_record_paths(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    prefix = "review_tools-1.2.3/"
    contents[prefix + "CON"] = b"invalid"
    write_zip(archive_path, list(contents.items()))

    with pytest.raises(ArchiveError):
        _verify(archive_path)

    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    contents[prefix + "RECORD"] = ("CON,sha256=" + "0" * 64 + "\n").encode()
    write_zip(archive_path, list(contents.items()))

    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_extraction_streams_entries_without_zipfile_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    (root / "large.agl").write_bytes(b"x" * 100_000)
    archive_path = tmp_path / "package.agmpkg"
    metadata = write_archive(root, archive_path)

    def fail_read(*_: object, **__: object) -> bytes:
        pytest.fail("verification must stream entries rather than ZipFile.read")

    monkeypatch.setattr(zipfile.ZipFile, "read", fail_read)

    assert _verify(archive_path) == metadata


def test_archive_readers_enforce_explicit_entry_and_size_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRIES", 2)
    with pytest.raises(ArchiveError):
        _verify(archive_path)

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRIES", 10_000)
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_CENTRAL_DIRECTORY_SIZE", 1)
    with pytest.raises(ArchiveError):
        _verify(archive_path)

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_CENTRAL_DIRECTORY_SIZE", 16 * 1024 * 1024)
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRY_SIZE", 1)
    with pytest.raises(ArchiveError):
        _verify(archive_path)

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRY_SIZE", 64 * 1024 * 1024)
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_TOTAL_SIZE", 1)
    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_limit_preflight_ignores_invalid_end_records(tmp_path: Path) -> None:
    archive_path = tmp_path / "invalid.agmpkg"
    for content in (b"PK\x05\x06" + b"\0" * 16 + b"\x01\0", b"not a ZIP", b"PK\x05\x06"):
        archive_path.write_bytes(content)
        with pytest.raises(ArchiveError):
            _verify(archive_path)


def test_archive_preflight_rejects_zip64_before_zipfile_loads_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    raw = archive_path.read_bytes()
    end_offset = raw.rindex(b"PK\x05\x06")
    entries = int.from_bytes(raw[end_offset + 10 : end_offset + 12], "little")
    directory_size = int.from_bytes(raw[end_offset + 12 : end_offset + 16], "little")
    directory_offset = int.from_bytes(raw[end_offset + 16 : end_offset + 20], "little")
    zip64_end = b"".join(
        (
            b"PK\x06\x06",
            (44).to_bytes(8, "little"),
            (45).to_bytes(2, "little") * 2,
            (0).to_bytes(4, "little") * 2,
            entries.to_bytes(8, "little") * 2,
            directory_size.to_bytes(8, "little"),
            directory_offset.to_bytes(8, "little"),
        )
    )
    zip64_locator = b"".join(
        (
            b"PK\x06\x07",
            (0).to_bytes(4, "little"),
            end_offset.to_bytes(8, "little"),
            (1).to_bytes(4, "little"),
        )
    )
    archive_path.write_bytes(raw[:end_offset] + zip64_end + zip64_locator + raw[end_offset:])

    def fail_open(*_: object, **__: object) -> zipfile.ZipFile:
        pytest.fail("ZIP64 must be rejected before loading the central directory")

    monkeypatch.setattr(zipfile, "ZipFile", fail_open)
    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_metadata_preflight_and_zip_parsing_share_one_open_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    replacement = tmp_path / "replacement.agmpkg"
    original_metadata = write_archive(root, archive_path)
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        "program def changed() -> unit = ()\n", encoding="utf-8"
    )
    write_archive(root, replacement)
    original_open = Path.open

    def replace_path_after_opening(
        path: Path, mode: str = "r", *args: object, **kwargs: object
    ) -> object:
        opened = original_open(path, mode, *args, **kwargs)
        if path == archive_path and replacement.exists():
            os.replace(replacement, archive_path)
        return opened

    monkeypatch.setattr(Path, "open", replace_path_after_opening)

    assert _verify(archive_path) == original_metadata
    assert not replacement.exists()


def test_archive_entry_limit_is_checked_before_zipfile_loads_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRIES", 2)

    def fail_open(*_: object, **__: object) -> zipfile.ZipFile:
        pytest.fail("the ZIP central directory must not be loaded before rejecting its entry count")

    monkeypatch.setattr(zipfile, "ZipFile", fail_open)
    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_entry_limit_preflight_counts_records_instead_of_trusting_end_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    raw = bytearray(archive_path.read_bytes())
    end_offset = raw.rindex(b"PK\x05\x06")
    raw[end_offset + 8 : end_offset + 12] = (1).to_bytes(2, "little") * 2
    archive_path.write_bytes(raw)
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRIES", 2)

    def fail_open(*_: object, **__: object) -> zipfile.ZipFile:
        pytest.fail("the ZIP central directory must not be loaded before its records are counted")

    monkeypatch.setattr(zipfile, "ZipFile", fail_open)
    with pytest.raises(ArchiveError):
        _verify(archive_path)


@pytest.mark.parametrize("corruption", ("start", "signature", "length", "count"))
def test_archive_preflight_rejects_malformed_central_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corruption: str
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    raw = bytearray(archive_path.read_bytes())
    end_offset = raw.rindex(b"PK\x05\x06")
    directory_size = int.from_bytes(raw[end_offset + 12 : end_offset + 16], "little")
    directory_start = end_offset - directory_size
    if corruption == "start":
        raw[end_offset + 12 : end_offset + 16] = (end_offset + 1).to_bytes(4, "little")
    elif corruption == "signature":
        raw[directory_start] = 0
    elif corruption == "length":
        raw[directory_start + 28 : directory_start + 30] = (0xFFFF).to_bytes(2, "little")
    else:
        raw[end_offset + 8 : end_offset + 12] = (0).to_bytes(2, "little") * 2
    archive_path.write_bytes(raw)

    def fail_open(*_: object, **__: object) -> zipfile.ZipFile:
        pytest.fail("malformed central directory must be rejected before ZipFile construction")

    monkeypatch.setattr(zipfile, "ZipFile", fail_open)
    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_readers_reject_directory_entries(tmp_path: Path) -> None:
    archive_path = tmp_path / "directory.agmpkg"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("review_tools-1.2.3/directory/", b"")

    with pytest.raises(ArchiveError, match="directory/"):
        _verify(archive_path)


def _overstate_declared_size(archive_path: Path, name: str) -> None:
    """Make the central directory declare one byte more for entry *name* than it holds."""
    data = bytearray(archive_path.read_bytes())
    offset = data.index(b"PK\x01\x02")
    while True:
        name_length, extra_length, comment_length = struct.unpack_from("<HHH", data, offset + 28)
        if data[offset + 46 : offset + 46 + name_length] == name.encode():
            (size,) = struct.unpack_from("<I", data, offset + 24)
            struct.pack_into("<I", data, offset + 24, size + 1)
            break
        offset += 46 + name_length + extra_length + comment_length
    archive_path.write_bytes(bytes(data))


def test_archive_verification_rejects_an_entry_shorter_than_its_declared_size(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    _overstate_declared_size(archive_path, f"review_tools-1.2.3/{MODULE_TREE_DIRNAME}/main.agl")

    with pytest.raises(ArchiveError, match="main.agl"):
        _verify(archive_path)


def _write_recorded_zip(archive_path: Path, prefix: str, contents: dict[str, bytes]) -> None:
    """Write *contents*, entries under *prefix*, with a RECORD that matches them."""
    entries = tuple(
        RecordEntry(name.removeprefix(prefix), hashlib.sha256(value).hexdigest())
        for name, value in sorted(contents.items())
        if name != prefix + "RECORD"
    )
    contents[prefix + "RECORD"] = serialize_record(entries).encode()
    write_zip(archive_path, list(contents.items()))


def test_archive_discipline_rejects_a_command_named_like_a_config_section(tmp_path: Path) -> None:
    """Only the installed copy of an older package may keep such a command."""
    root = _package_tree(tmp_path)
    (root / "package.toml").write_text(
        '[package]\nversion = "1.2.3"\nname = "review_tools"\n\n'
        '[commands]\nlaunch = { program = "review_tools/main::main" }\n',
        encoding="utf-8",
    )
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    prefix = "review_tools-1.2.3/"
    manifest = contents[prefix + "package.toml"]
    contents[prefix + "package.toml"] = manifest.replace(b"launch", b"agent")
    _write_recorded_zip(archive_path, prefix, contents)
    assert _verify(archive_path).manifest.commands.keys() == {"agent"}

    with pytest.raises(ArchiveError, match="agent"):
        verify_archive_discipline(archive_path)


def test_archive_verification_rejects_a_non_normalized_manifest_with_a_matching_record(
    tmp_path: Path,
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    write_archive(root, archive_path)
    contents = archive_contents(archive_path)
    prefix = "review_tools-1.2.3/"
    manifest_name = prefix + "package.toml"
    contents[manifest_name] = b'[package]\nversion = "1.2.3"\nname = "review_tools"\n'
    _write_recorded_zip(archive_path, prefix, contents)

    with pytest.raises(ArchiveError):
        _verify(archive_path)


def _entry_sizes(archive_path: Path) -> list[int]:
    """Return the uncompressed size of every entry in a written archive."""
    with zipfile.ZipFile(archive_path) as archive:
        return [info.file_size for info in archive.infolist()]


def _central_directory_size(archive_path: Path) -> int:
    """Return the central-directory byte size recorded in an archive's end record."""
    raw = archive_path.read_bytes()
    end = raw.rindex(b"PK\x05\x06")
    return int.from_bytes(raw[end + 12 : end + 16], "little")


def test_archive_entry_count_limit_admits_exactly_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    baseline = tmp_path / "baseline.agmpkg"
    expected = write_archive(root, baseline)
    entries = len(_entry_sizes(baseline))

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRIES", entries)
    accepted = tmp_path / "accepted.agmpkg"
    assert write_archive(root, accepted) == expected
    assert _verify(accepted) == expected

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRIES", entries - 1)
    rejected = tmp_path / "rejected.agmpkg"
    with pytest.raises(ArchiveError):
        write_archive(root, rejected)
    with pytest.raises(ArchiveError):
        _verify(baseline)
    assert not rejected.exists()


def test_archive_entry_size_limit_admits_exactly_the_largest_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    (root / MODULE_TREE_DIRNAME / "payload.bin").write_bytes(b"x" * 4096)
    baseline = tmp_path / "baseline.agmpkg"
    expected = write_archive(root, baseline)
    largest = max(_entry_sizes(baseline))
    assert largest == 4096

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRY_SIZE", largest)
    accepted = tmp_path / "accepted.agmpkg"
    assert write_archive(root, accepted) == expected
    assert _verify(accepted) == expected

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_ENTRY_SIZE", largest - 1)
    rejected = tmp_path / "rejected.agmpkg"
    with pytest.raises(ArchiveError):
        write_archive(root, rejected)
    with pytest.raises(ArchiveError):
        _verify(baseline)
    assert not rejected.exists()


def test_archive_total_size_limit_admits_exactly_the_expanded_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    baseline = tmp_path / "baseline.agmpkg"
    expected = write_archive(root, baseline)
    total = sum(_entry_sizes(baseline))

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_TOTAL_SIZE", total)
    accepted = tmp_path / "accepted.agmpkg"
    assert write_archive(root, accepted) == expected
    assert _verify(accepted) == expected

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_TOTAL_SIZE", total - 1)
    rejected = tmp_path / "rejected.agmpkg"
    with pytest.raises(ArchiveError):
        write_archive(root, rejected)
    with pytest.raises(ArchiveError):
        _verify(baseline)
    assert not rejected.exists()


def test_archive_central_directory_limit_admits_exactly_the_recorded_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    archive_path = tmp_path / "package.agmpkg"
    expected = write_archive(root, archive_path)
    directory_size = _central_directory_size(archive_path)

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_CENTRAL_DIRECTORY_SIZE", directory_size)
    assert _verify(archive_path) == expected

    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_CENTRAL_DIRECTORY_SIZE", directory_size - 1)
    with pytest.raises(ArchiveError):
        _verify(archive_path)


def test_archive_path_depth_limit_admits_exactly_the_deepest_component_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _package_tree(tmp_path)
    monkeypatch.setattr(package_archive, "MAX_ARCHIVE_PATH_COMPONENTS", 3)
    accepted = tmp_path / "accepted.agmpkg"
    expected = write_archive(root, accepted)
    assert _verify(accepted) == expected

    nested = root / "one" / "two"
    nested.mkdir(parents=True)
    (nested / "value.txt").write_text("deep", encoding="utf-8")
    rejected = tmp_path / "rejected.agmpkg"
    with pytest.raises(ArchiveError):
        write_archive(root, rejected)
    assert not rejected.exists()


def test_validate_archive_source_rejects_a_resource_the_distribution_excludes(
    tmp_path: Path,
) -> None:
    """A resource present in the source tree but ignored out of the distribution.

    Source-tree validation passes — the file is there — so only the archive
    view catches that the shipped package would reach for a file it does not
    carry.
    """
    root = _package_tree(tmp_path)
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        'program def main() -> unit =\n  print(resource("prompts/review.md"))\n',
        encoding="utf-8",
    )
    prompts = root / "prompts"
    prompts.mkdir()
    (prompts / "review.md").write_text("review", encoding="utf-8")
    (root / ".gitignore").write_text("prompts/\n", encoding="utf-8")

    with pytest.raises(ArchiveError, match="gitignore"):
        validate_archive_source(root)


def test_validate_archive_source_parses_each_module_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source tree and its distribution share one resolution.

    A distribution is its source tree minus excluded files, so validating it
    reuses the names already resolved for the tree rather than resolving a
    copy of the same modules again.
    """
    root = _package_tree(tmp_path)
    (root / MODULE_TREE_DIRNAME / "helper.agl").write_text(
        "def twice(x: int) -> int = x + x\n", encoding="utf-8"
    )

    with parse_counts(monkeypatch) as counts:
        validate_archive_source(root)

    # By file name, so a second parse of a copy staged elsewhere counts too.
    by_name: Counter[str] = Counter()
    for path, count in counts.items():
        by_name[Path(path).name] += count
    assert by_name["main.agl"] == 1
    assert by_name["helper.agl"] == 1


def test_validate_archive_source_rejects_a_module_the_distribution_excludes(tmp_path: Path) -> None:
    """An ignored module still imported by one that ships, or run by a command."""
    root = _package_tree(tmp_path)
    (root / MODULE_TREE_DIRNAME / "helper.agl").write_text(
        "def twice(x: int) -> int = x + x\n", encoding="utf-8"
    )
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        "import review_tools/helper\nprogram def main() -> unit = ()\n", encoding="utf-8"
    )
    (root / ".gitignore").write_text("helper.agl\n", encoding="utf-8")

    with pytest.raises(ArchiveError, match=r"helper\.agl.*main\.agl.*gitignore"):
        validate_archive_source(root)

    (root / ".gitignore").write_text("main.agl\n", encoding="utf-8")
    with (root / "package.toml").open("a", encoding="utf-8") as manifest:
        manifest.write('[commands]\nreview = { program = "review_tools/main::main" }\n')
    with pytest.raises(ArchiveError, match=r"main\.agl of command .*gitignore"):
        validate_archive_source(root)


def test_validate_archive_source_rejects_an_excluded_module_tree(tmp_path: Path) -> None:
    """A distribution that ships no module tree at all."""
    root = _package_tree(tmp_path)
    (root / ".gitignore").write_text(f"{MODULE_TREE_DIRNAME}/\n", encoding="utf-8")

    with pytest.raises(ArchiveError):
        validate_archive_source(root)


def test_the_test_tree_and_test_dependencies_never_reach_an_archive(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    plain = tmp_path / "plain.agmpkg"
    plain_metadata = write_archive(root, plain)

    manifest = root / "package.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + '\n[test.dependencies]\nabsent = "1"\n\n[test.python]\ndependencies = ["pytest"]\n',
        encoding="utf-8",
    )
    (root / "tests").mkdir()
    (root / "tests" / "main.agl").write_text("not even AgL (", encoding="utf-8")
    tested = tmp_path / "tested.agmpkg"
    tested_metadata = write_archive(root, tested)

    assert tested.read_bytes() == plain.read_bytes()
    assert tested_metadata == plain_metadata
    assert validate_archive_source(root) == plain_metadata.manifest


def test_validate_archive_source_rejects_a_source_resource_in_the_test_tree(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / "tests").mkdir()
    (root / "tests" / "data.txt").write_text("test data", encoding="utf-8")
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        'let data = resource("tests/data.txt")\nprogram def main() -> unit = ()\n',
        encoding="utf-8",
    )

    with pytest.raises(ArchiveError):
        validate_archive_source(root)
