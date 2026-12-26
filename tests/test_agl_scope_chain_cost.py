"""Resolving a long unknown qualifier chain does work linear in its length."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from agnette.agl.diagnostics import AglError
from agnette.agl.repl.session import ReplSession
from agnette.agl.scope import sources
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


@pytest.mark.parametrize("segment", ["a", "zz"])
def test_unknown_chain_path_reads_are_linear_in_its_length(
    segment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prefix reaching nothing is not read at every longer length, each read copying the path."""
    session = _session()
    segments = 0

    def counting[**P, R](method: Callable[P, R]) -> Callable[P, R]:
        def counted(*args: P.args, **kwargs: P.kwargs) -> R:
            nonlocal segments
            segments += sum(len(arg) for arg in args if isinstance(arg, tuple))
            return method(*args, **kwargs)

        return counted

    for name in (
        "own_at",
        "contributed_at",
        "routed_at",
        "own_origins",
        "contributed_origins",
        "routed_origins",
    ):
        method = getattr(sources.ModuleSources, name)
        monkeypatch.setattr(sources.ModuleSources, name, counting(method))

    def work(length: int) -> int:
        nonlocal segments
        segments = 0
        _entry(session, "::".join([segment] * length))
        return segments

    assert work(200) < 3 * work(100)
