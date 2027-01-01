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


@pytest.mark.parametrize("call", ["end(x)", "end (x)", "end(x, y = 0)", "::end x", "Ops::end x"])
def test_a_call_of_a_function_named_end_is_no_closer(
    call: str, capsys: pytest.CaptureFixture[str]
) -> None:
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    function = "def end(n: int, y: int = 0) -> unit = print(n + y)\n"

    result = run_inline_code(
        driver, f"{function}scope Ops\n  {function}end Ops\nlet x = 7\n{call}\n"
    )

    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "7\n"


@pytest.mark.parametrize("closer", ["end Outer", "end Outer::Inner"])
def test_a_closer_outside_every_scope_is_stray(closer: str) -> None:
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(driver, f"scope Outer\n  let x = 1\nend Outer\n{closer}\n")

    [diagnostic] = result.diagnostics
    assert diagnostic.line == 4
    assert "Stray 'end'" in diagnostic.message
