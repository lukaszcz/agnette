"""An invalid trace path refuses the invocation before custom parameter code runs."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from tests._agl_helpers import write_file_program
from tests._exec_helpers import write_home_config
from tests.test_cli_registered_commands import invoke


@pytest.mark.parametrize("prefix", ["/", ""])
def test_a_trace_path_with_a_nul_is_rejected_before_parameter_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    home = write_home_config(
        tmp_path, monkeypatch, f'[exec]\ntrace-file = "{prefix}bad\\u0000path"\n'
    )
    program = tmp_path / "entry.agl"
    write_file_program(
        program,
        "record Tag\n"
        "  label: text\n"
        "instance Parse[Tag]\n"
        "  def parse(source, origin) =\n"
        '    print("parser ran")\n'
        "    Tag(source)\n"
        "program def main(value: Tag) = print(value.label)\n",
    )

    result = invoke(CliRunner(), ["exec", str(program), "hello"])

    assert result.exit_code == 1
    assert "exec.trace-file" in result.output
    assert str((home / ".agm" / "config.toml").relative_to(tmp_path)) in result.output
    assert "parser ran" not in result.output
