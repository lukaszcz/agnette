"""``std/path`` edge cases and host-dependent results, run as AgL programs."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests._agl_helpers import run_program


def _print_lines(body: str, capsys: pytest.CaptureFixture[str]) -> list[str]:
    """Run *body* as the indented body of a ``std/path`` program and return its output lines."""
    result = run_program(f"import std/path\nprogram def main() -> unit =\n{body}")
    assert result.ok, result.error
    return capsys.readouterr().out.splitlines()


def test_path_edge_cases_follow_platform_lexical_semantics(
    capsys: pytest.CaptureFixture[str],
) -> None:
    lines = _print_lines(
        '  print(path::join([]) == "")\n'
        '  print(path::with-extension("one/file", ".bak"))\n'
        '  print(path::with-name("/", "summary.md"))\n'
        '  print(path::with-name("report.txt", "summary.md"))\n'
        '  print(path::stem(".bashrc"))\n'
        '  print(path::stem("") == "")\n'
        '  print(path::is-under("one/two", "one/two"))\n'
        '  print(path::is-under("one/two/../three", "one"))\n'
        '  print(path::is-under("one", "one/two"))\n'
        '  print(path::is-under("onetwo", "one"))\n'
        '  print(path::is-under("/one/two", "one"))\n'
        '  print(path::common-prefix(["one/two"]))\n',
        capsys,
    )

    assert lines == [
        "true",
        "one/file.bak",
        "/summary.md",
        "summary.md",
        ".bashrc",
        "true",
        "true",
        "true",
        "false",
        "false",
        "false",
        'Option::Some(value = "one/two")',
    ]


def test_path_host_lookups_use_the_working_and_home_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)

    lines = _print_lines(
        '  print(path::absolute("one/../two"))\n'
        '  print(path::expand-user("~/notes"))\n'
        '  print(path::expand-user("~"))\n'
        "  print(path::home())\n",
        capsys,
    )

    assert lines == [str(tmp_path / "two"), str(home / "notes"), str(home), str(home)]


@pytest.mark.parametrize(
    ("path", "extension"),
    [("", ".txt"), ("notes.md", "txt"), ("notes.md", ".a/b")],
)
def test_with_extension_rejects_an_unusable_path_or_extension(path: str, extension: str) -> None:
    result = run_program(
        "import std/path\n"
        "program def main() -> unit =\n"
        f'  let _ = path::with-extension("{path}", "{extension}")\n'
    )

    assert result.error is not None
    assert result.error.type_name == "RangeError"


@pytest.mark.parametrize(
    ("call", "raw"),
    [
        ('path::absolute("x")', "/tmp/h\\udcffome/x"),
        ('path::relative("x", "/tmp")', "h\\udcffome/x"),
        ('path::expand-user("~")', "/tmp/h\\udcffome"),
        ("path::home()", "/tmp/h\\udcffome"),
        ('path::AnchorInternals::raw-anchor("absent", "/nonexistent")', "/tmp/h\\udcffome/absent"),
    ],
)
def test_host_paths_that_are_not_valid_unicode_raise_encoding_error(
    monkeypatch: pytest.MonkeyPatch, call: str, raw: str
) -> None:
    monkeypatch.setattr(os, "getcwd", lambda: "/tmp/h\udcffome")
    monkeypatch.setenv("HOME", "/tmp/h\udcffome")

    result = run_program(f"import std/path\nprogram def main() -> unit =\n  let _ = {call}\n")

    assert result.error is not None
    assert result.error.type_name == "EncodingError"
    assert result.error.fields["raw"] == raw
