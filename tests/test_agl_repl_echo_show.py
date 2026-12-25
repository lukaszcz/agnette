"""REPL echo controls evaluation of custom Show instances."""

from pathlib import Path

import pytest

from agnette.agl.repl.loop import run_repl_loop
from tests.test_agl_repl_session import open_session


@pytest.mark.parametrize("mode", ["quiet", "echo-off", "load"])
def test_repl_does_not_show_values_when_echo_is_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    session = open_session(cwd=tmp_path)
    source = tmp_path / "values.agl"
    source.write_text('let item = Tag("loaded")\n')
    entries = [
        "record Tag\n  label: text",
        'instance Show[Tag]\n  def show(self) =\n    print("SHOW-RAN")\n    self.label',
        *([":set echo off"] if mode != "quiet" else []),
        f":load {source}" if mode == "load" else 'let item = Tag("value")',
        ":set echo on",
        "item",
    ]
    lines = iter(entries)
    output: list[str] = []

    def read() -> str:
        try:
            return next(lines)
        except StopIteration:
            raise EOFError from None

    run_repl_loop(session, reader=read, writer=output.append, echo=mode != "quiet")
    assert capsys.readouterr().out.count("SHOW-RAN") == 1
    assert any("value" in line or "loaded" in line for line in output)
