"""A malformed scope closer is reported with the closer to write."""

import pytest

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


@pytest.mark.parametrize("closer", ["end", "end )", "end Inner )", "end 5", "end Inner Inner"])
def test_a_malformed_closer_names_the_innermost_open_scope(closer: str) -> None:
    source = f"scope Outer\n  scope Inner\n    let x = 1\n  {closer}\nend Outer\n"
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(driver, source)

    [diagnostic] = result.diagnostics
    assert diagnostic.line == 4
    assert "end Inner" in diagnostic.message


def test_end_is_a_name_outside_a_scope(capsys: pytest.CaptureFixture[str]) -> None:
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(driver, "let end = 1\nprint end\n")

    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "1\n"
