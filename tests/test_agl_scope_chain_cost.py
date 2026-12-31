"""Resolving a long unknown qualifier chain does work linear in its length."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from agnette.agl.diagnostics import AglError
from agnette.agl.repl.session import ReplSession
from tests.agl.loop_steps import assert_linear


def _info(session: ReplSession, chain: str) -> None:
    with pytest.raises(AglError):
        session.info_of(chain)


def _entry(session: ReplSession, chain: str) -> None:
    session.eval_entry(chain)


def _session() -> ReplSession:
    session = ReplSession()
    assert session.eval_entry("scope a\n  def f() -> int = 1\nend a").ok
    return session


@pytest.mark.parametrize("segment", ["a", "zz"])
@pytest.mark.parametrize("resolve", [_info, _entry])
def test_unknown_chain_cost_is_linear(
    segment: str, resolve: Callable[[ReplSession, str], None]
) -> None:
    session = _session()
    assert_linear(lambda length: resolve(session, "::".join([segment] * length)), 50)
