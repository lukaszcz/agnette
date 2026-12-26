"""Exception metadata only builds the Show plans it uses."""

import pytest

from agnette.agl.lower import program
from tests.agl.ir_harness import lower_ir


def test_exception_fields_do_not_build_discarded_exception_plans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    build = program.host_show_term

    def recording(*args: object) -> object:
        nonlocal calls
        calls += 1
        return build(*args)

    monkeypatch.setattr(program, "host_show_term", recording)
    exceptions = "\n".join(f"exception E{i} extends Exception\n  tag: Tag\n" for i in range(20))
    lower_ir(
        'record Tag\n  value: int\n\ninstance Show[Tag]\n  def show(self) = "tag"\n\n'
        + exceptions
        + '\nprogram def main() -> unit = raise E0(message = "bad", tag = Tag(1))\n'
    )
    assert calls == 0
