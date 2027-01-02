"""Package command help, group discovery, and alias configuration workflows."""

from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from agnette.packages.manifest import ManifestError, load_manifest_text
from tests._agm_helpers import invoke_executable
from tests._cli_command import agm_command
from tests._package_helpers import install_directory, write_installed_package

MANIFEST = """[package]
name = "tools"
version = "1.0.0"
[commands]
"devel nested check" = { program = "tools/main::main" }
"devel nested inspect" = { program = "tools/main::main" }
"devel releases" = {}
"devel releases inspect" = { program = "tools/main::main" }
"devel refine" = { program = "tools/main::main" }
[commands.devel]
doc = "Choose a development workflow."
[commands.devel.review]
program = "tools/main::main"
[aliases]
dv = "devel"
rev = "devel review"
"""


@pytest.fixture
def command_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "tools"
    (root / "src").mkdir(parents=True)
    (root / "package.toml").write_text(MANIFEST)
    (root / "src" / "main.agl").write_text(
        "import std/config\n"
        '@doc("Review the selected subject.")\n'
        'program def main(@doc("Subject to inspect.") subject: text) -> unit =\n'
        "  print subject\n"
        "  print std/config::strict-json\n"
    )
    install_directory(root, home=tmp_path / "home")
    return tmp_path / "home" / ".agm" / "config.toml"


def test_group_help_lists_descendants(command_package: Path, subtests: pytest.Subtests) -> None:
    for path in (
        "devel",
        "dv",
        "devel nested",
        "dv nested",
    ):
        for help_form in (
            "bare",
            "flag",
            "help",
        ):
            with subtests.test(path=path, help_form=help_form):
                args = path.split()
                if help_form == "flag":
                    args.append("--help")
                elif help_form == "help":
                    args.insert(0, "help")
                result = CliRunner().invoke(agm_command(), args, catch_exceptions=False)
                assert result.exit_code == 0
                assert "check" in result.output
                assert "Review the selected subject." in result.output
                if "nested" not in path:
                    assert "review" in result.output
                    assert "releases" in result.output
                    assert "Choose a development workflow." in result.output


def test_leaf_help_documents_the_program_behind_the_command(
    command_package: Path, subtests: pytest.Subtests
) -> None:
    for path in (
        "devel review",
        "dv review",
        "rev",
    ):
        with subtests.test(path=path):
            result = CliRunner().invoke(agm_command(), [*path.split(), "--help"])
            assert result.exit_code == 0
            assert "<subject>" in result.output
            assert "Review the selected subject." in result.output
            assert "Subject to inspect." in result.output
            assert path in result.output


def test_registered_command_reports_parameter_errors_as_cli_usage(
    command_package: Path, subtests: pytest.Subtests
) -> None:
    for arguments in (
        [],
        ["against main", "extra"],
    ):
        with subtests.test(arguments=arguments):
            result = CliRunner().invoke(
                agm_command(), ["devel", "review", *arguments], catch_exceptions=False
            )
            assert result.exit_code == 1
            assert "Usage:" in result.output
            assert "agm devel review" in result.output
            assert "<subject>" in result.output
            assert "main.agl:" not in result.output


def test_registered_command_defaults_required_scope_to_positional_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    write_installed_package(
        home,
        "tools",
        source='program def main(@opt-env("REVIEW_SCOPE") scope: text) -> unit = print scope\n',
        commands={"devel review": "tools/main::main"},
    )
    runner = CliRunner()
    result = runner.invoke(agm_command(), ["devel", "review", "against main"])
    assert result.exit_code == 0, result.output
    assert result.output == "against main\n"

    result = runner.invoke(agm_command(), ["devel", "review", "--scope", "against main"])
    assert result.exit_code == 1
    assert "Usage:" in result.output

    result = runner.invoke(agm_command(), ["devel", "review", "--scope", "--no-trace"])
    assert result.exit_code == 1
    assert "Usage:" in result.output

    monkeypatch.setenv("REVIEW_SCOPE", "from environment")
    result = runner.invoke(agm_command(), ["devel", "review", "from CLI"])
    assert result.exit_code == 0, result.output
    assert result.output == "from CLI\n"

    result = runner.invoke(agm_command(), ["devel", "review"])
    assert result.exit_code == 0, result.output
    assert result.output == "from environment\n"


def test_help_command_describes_a_registered_program(command_package: Path) -> None:
    result = CliRunner().invoke(agm_command(), ["help", "devel", "refine"], catch_exceptions=False)

    assert result.exit_code == 0
    assert "agm devel refine" in result.output
    assert "Review the selected subject." in result.output


def test_alias_config_applies_to_every_invocation(
    command_package: Path, subtests: pytest.Subtests
) -> None:
    for section in (
        "rev",
        "dv.review",
        "devel.review",
    ):
        for path in (
            "rev",
            "dv review",
            "devel review",
            "exec tools/main::main",
        ):
            with subtests.test(section=section, path=path):
                command_package.write_text(
                    f'[{section}]\nsubject = "configured"\nstrict-json = true\n'
                )
                result = CliRunner().invoke(agm_command(), path.split(), catch_exceptions=False)
                assert result.exit_code == 0, result.output
                assert result.output == "configured\ntrue\n"


@pytest.mark.parametrize(
    "extra",
    [
        '[aliases]\ndv = "absent"',
        "[aliases]\ndv = 1",
        '[aliases]\ndev = "devel review"',
        '[aliases]\nhelp = "devel review"',
        '[aliases]\n"bad  path" = "devel review"',
        '[aliases]\ndevel = "devel review"',
        '[aliases]\ndv = "rev"\nrev = "dv"',
        "[commands.lonely]",
    ],
)
def test_invalid_aliases_and_empty_groups_are_rejected(extra: str) -> None:
    base = MANIFEST.split("[commands]")[0]
    base += '[commands]\n"devel review" = { program = "tools/main::main" }\n'
    with pytest.raises(ManifestError):
        load_manifest_text(base + extra)


def test_alias_config_conflicts_and_layer_precedence(command_package: Path) -> None:
    command_package.write_text('[rev]\nsubject = "home"\nstrict-json = true\n')
    local = Path.cwd() / ".agm"
    local.mkdir()
    (local / "config.toml").write_text('[devel.review]\nsubject = "workspace"\n')
    runner = CliRunner()
    result = runner.invoke(agm_command(), ["rev"], catch_exceptions=False)
    assert result.exit_code == 0
    assert result.output == "workspace\ntrue\n"
    (local / "config.toml").write_text(
        '[rev]\nsubject = "alias"\n[devel.review]\nsubject = "canonical"\n'
    )
    result = runner.invoke(agm_command(), ["rev"], catch_exceptions=False)
    assert result.exit_code != 0


def test_alias_metadata_survives_distribution(command_package: Path) -> None:
    from agnette.packages.distribution import normalized_manifest

    manifest = load_manifest_text(MANIFEST)
    assert load_manifest_text(normalized_manifest(manifest).decode()) == manifest
    result = CliRunner().invoke(agm_command(), ["pkg", "info", "tools"])
    assert result.exit_code == 0
    assert "dv: devel" in result.output
    assert "rev: devel review" in result.output


def test_group_rejects_unknown_arguments(command_package: Path, subtests: pytest.Subtests) -> None:
    for argument, named in (
        ("nestd", "did you mean 'nested'"),
        ("--verbose", "'--verbose'"),
    ):
        with subtests.test(argument=argument, named=named):
            result = invoke_executable("dv", argument)
            assert result.exit_code == 1
            assert named in result.stderr


def test_group_help_remains_available_when_source_is_missing(command_package: Path) -> None:
    (command_package.parent / "packages" / "tools" / "1.0.0" / "src" / "main.agl").unlink()
    result = CliRunner().invoke(agm_command(), ["dv", "--help"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "nested check" in result.output
    assert "review" in result.output
    assert "Choose a development workflow." in result.output
    assert "Review the selected subject." in result.output


def test_group_option_completion(command_package: Path, subtests: pytest.Subtests) -> None:
    from agnette.agm.completion import registered_command_param_completion

    root = click.Context(agm_command())
    for prefix, expected in (
        ("--h", ["--help"]),
        ("--x", []),
    ):
        with subtests.test(prefix=prefix):
            completions = registered_command_param_completion(["dv"], prefix, root)
            assert [item.value for item in completions] == expected


def test_unknown_command_help_is_rejected(command_package: Path) -> None:
    result = CliRunner().invoke(agm_command(), ["help", "absent"])
    assert result.exit_code != 0


def test_alias_can_target_an_implicit_group() -> None:
    from agnette.packages.manifest import command_paths_for_program, expanded_commands

    manifest = load_manifest_text(
        '[package]\nname = "tools"\nversion = "1.0.0"\n'
        '[commands]\n"devel review" = { program = "tools/main::main" }\n'
        '[aliases]\ndv = "devel"\n'
    )
    assert expanded_commands(manifest)["dv"].program is None
    assert command_paths_for_program(manifest, "tools/main::main") == (
        ("devel", "review"),
        ("dv", "review"),
    )
