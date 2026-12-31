"""The facts a failed operation's message gives: what was wrong, and what would be right."""

from __future__ import annotations

import pytest

from agnette.agl.pipeline import PipelineDriver
from agnette.agl.program_host import RunResult
from tests._agl_helpers import agl_roots, run_inline_code

_IMPORTS = "".join(f"import std/{name}\n" for name in ("fs", "json", "time", "toml", "url"))
_TYPES = "record Point\n  x: int\n  y: int\nrecord Unit\nenum Color = Red | Green\n"


def _run(source: str) -> RunResult:
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    return run_inline_code(driver, source, roots=agl_roots())


@pytest.mark.parametrize(
    ("expression", "facts"),
    [
        ("[1, 2, 3][3]", ("index 3", "-3 to 2")),
        ("[1, 2, 3].insert(4, 0)", ("index 4", "-3 to 3")),
        ('{"a": 1, "b": 2}["c"]', ('"c"', '"a", "b"')),
        ('{"a": 1, "b": 2}.get("c")', ('"c"', '"a", "b"')),
        ('json::get(json::parse("{\\"a\\": 1}"), "c")', ('"c"', '"a"')),
        ('json::get(json::parse("[1]"), "c")', ('"c"', "[1]")),
        ('"abc".index-of("z")', ('"z"',)),
        ('"{\\"x\\": 1, \\"y\\": 2, \\"z\\": 3}" as Point', ("'z'", "'x', 'y'")),
        ('"{\\"x\\": 1}" as Point', ("missing field 'y'",)),
        ('"Point(1, 2, 3)" as Point', ("2 arguments", "3")),
        ('"Point(x = 1, y = 2, z = 3)" as Point', ("'z'", "'x', 'y'")),
        ('"Unit(x = 1)" as Unit', ("'x'",)),
        ('"Blue" as Color', ("Red", "Green")),
        ('"5x" as duration', ("5x", "unit")),
        ('time::DurationInternals::raw-duration("5x")', ("5x", "unit")),
        ('time::parse("2020", "%Q")', ("%Q",)),
        ('fs::read("a\\u0000b")', ("NUL",)),
        ('toml::render(json::parse("[1]"))', ("[1]",)),
        ('url::parse("/x")', ("scheme",)),
    ],
)
def test_a_failure_names_what_was_given_and_what_is_accepted(
    expression: str, facts: tuple[str, ...]
) -> None:
    source = f"{_IMPORTS}{_TYPES}program def main() -> unit = ignore({expression})\n"
    result = _run(source)

    assert result.diagnostics == []
    assert result.error is not None
    for fact in facts:
        assert fact in str(result.error.fields["message"])


@pytest.mark.parametrize(("size", "listed"), [(0, "empty"), (2, '"k0", "k1"'), (40, None)])
def test_a_missing_key_message_lists_the_keys_of_a_small_dict(
    size: int, listed: str | None
) -> None:
    entries = ", ".join(f'"k{index}": {index}' for index in range(size))
    result = _run(f'let values: dict[text, int] = {{{entries}}}\nvalues["absent"]\n')

    assert result.error is not None
    message = str(result.error.fields["message"])
    assert '"absent"' in message
    assert "k0" not in message if listed is None else listed in message
