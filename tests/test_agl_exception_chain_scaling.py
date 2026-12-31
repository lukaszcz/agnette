"""A chain of exception declarations costs work linear in its length."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agm.cli_support.args import CheckArgs
from agnette.agm.commands import check as check_command
from tests.agl.loop_steps import assert_linear


@pytest.mark.usefixtures("self_validation_disabled")
@pytest.mark.parametrize("members", [False, True], ids=("memberless", "with-members"))
def test_checking_a_chain_costs_work_linear_in_its_length(tmp_path: Path, members: bool) -> None:
    def check(length: int) -> None:
        chain = "".join(
            f"exception E{i} extends E{i - 1}\n"
            + (f"  f{i}: int\ndef E{i}::m{i}(self) -> int = {i}\n" if members else "")
            for i in range(1, length)
        )
        entry = tmp_path / f"chain{length}.agl"
        entry.write_text(f"exception E0\n{chain}def r() -> int = 1\n", encoding="utf-8")
        check_command.run(CheckArgs(files=[str(entry)]))

    assert_linear(check, 60)
