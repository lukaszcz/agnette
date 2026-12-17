"""Resolving a long unknown qualifier chain does work linear in its length."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from agnette.agl.diagnostics import AglError
from agnette.agl.repl.session import ReplSession
from agnette.agl.scope import lookup, sources


def _measure(
    owner: type,
    methods: tuple[str, ...],
    weigh: Callable[[tuple[object, ...]], int],
    run: Callable[[], object],
    monkeypatch: pytest.MonkeyPatch,
) -> int:
    """Sum *weigh* of the positional arguments of every call *run* makes to *owner*'s *methods*."""
    total = 0

    def counting[**P, R](method: Callable[P, R]) -> Callable[P, R]:
        def counted(*args: P.args, **kwargs: P.kwargs) -> R:
            nonlocal total
            total += weigh(tuple(args))
            return method(*args, **kwargs)

        return counted

    with monkeypatch.context() as patch:
        for name in methods:
            patch.setattr(owner, name, counting(getattr(owner, name)))
        run()
    return total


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
    segment: str,
    resolve: Callable[[ReplSession, str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every owner lookup, cache hit or miss, and every full-path reading is counted."""
    session = _session()

    def work(length: int) -> int:
        chain = "::".join([segment] * length)
        return _measure(
            lookup._Walk,
            ("_owners", "_reading"),
            lambda _args: 1,
            lambda: resolve(session, chain),
            monkeypatch,
        )

    assert work(60) < 3 * work(30)


@pytest.mark.parametrize("segment", ["a", "zz"])
def test_unknown_chain_path_reads_are_linear_in_its_length(
    segment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prefix reaching nothing is not read at every longer length, each read copying the path."""
    session = _session()
    reads = (
        "own_at",
        "contributed_at",
        "routed_at",
        "own_origins",
        "contributed_origins",
        "routed_origins",
    )

    def work(length: int) -> int:
        chain = "::".join([segment] * length)
        return _measure(
            sources.ModuleSources,
            reads,
            lambda args: sum(len(arg) for arg in args if isinstance(arg, tuple)),
            lambda: _entry(session, chain),
            monkeypatch,
        )

    assert work(200) < 3 * work(100)
