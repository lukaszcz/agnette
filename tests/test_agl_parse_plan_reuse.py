"""Repeated parse sites reuse compilation work, not runtime readings."""

from collections.abc import Callable

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.lower.lowerer import _Lowerer
from agnette.agl.semantics.evidence import EvidenceTerm, ParseDefinitionEv, _Group
from tests._agl_helpers import run_inline_code


@pytest.mark.parametrize("custom_root", [False, True])
def test_repeated_closed_parse_sites_share_planning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], custom_root: bool
) -> None:
    lengths: list[int] = []
    opened: list[int] = []
    close = _Group.close
    open_definitions = _Lowerer._open_definitions

    def counted_close(self: _Group, root: Callable[[], EvidenceTerm]) -> EvidenceTerm:
        result = close(self, root)
        lengths.append(len(self._definitions))
        return result

    def counted_open(self: _Lowerer, definitions: dict[object, ParseDefinitionEv]) -> set[object]:
        opened.append(len(definitions))
        return open_definitions(self, definitions)

    monkeypatch.setattr(_Group, "close", counted_close)
    monkeypatch.setattr(_Lowerer, "_open_definitions", counted_open)
    declarations = "\n".join(
        f"record R{i}\n  value: {'Tag' if i == 0 else f'R{i - 1}'}" for i in range(12)
    )
    value = '"#x"'
    for _ in range(12):
        value = '{"value": ' + value + "}"
    sites = "\n".join(f"let _ = parse::[R11]('{value}')" for _ in range(12))
    root_instance = (
        """\
instance Parse[R11]
  def parse(source: text, origin) =
    raise CastError(message = "fallback", source-type = "text", target-type = "R11", raw = source)
"""
        if custom_root
        else ""
    )
    source = f"""\
record Tag
  value: text
var readings = 0
instance Parse[Tag]
  def parse(source: text, origin) =
    readings := readings + 1
    Tag(source)
{declarations}
{root_instance}
{sites}
print(readings)
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert result.ok, result.error
    assert capsys.readouterr().out == "12\n"
    assert sum(n for n in lengths if n >= 12) < 40
    assert sum(n for n in opened if n >= 12) < 40
