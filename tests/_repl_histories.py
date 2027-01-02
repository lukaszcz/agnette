"""Check many independent REPL histories in the entries of one session."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from itertools import zip_longest
from pathlib import Path

from agnette.agl.diagnostics import AglError
from agnette.agl.semantics.types import BUILTIN_EXCEPTIONS, BUILTIN_PRELUDE_TYPES
from agnette.agl.semantics.values import Value
from agnette.agl.syntax.types import BUILTIN_TYPE_NAMES
from tests._agl_helpers import eval_ok, repl_session


class Accepted(Enum):
    """The outcome of a probe whose value is not compared."""

    ACCEPTED = "accepted"


ACCEPTED = Accepted.ACCEPTED

type Outcome = Value | Accepted | type[AglError]


@dataclass(frozen=True)
class Fails:
    """An entry that raises an exception of the named type as it runs.

    *installed*, unless it is ``None``, are the names the entry reports as installed.
    """

    text: str
    exception: str = "IndexError"
    installed: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Rejected:
    """An entry a static error rejects."""

    text: str


@dataclass(frozen=True)
class History:
    """Entries evaluated in turn, and the outcome of each probe read after them all.

    A probe ends in an expression. Its outcome is the value, or the class of the error that
    rejects it. *modules* are the importable modules the entries read, by name.
    """

    entries: tuple[str | Fails | Rejected, ...]
    probes: Mapping[str, Outcome]
    modules: Mapping[str, str] = field(default_factory=dict)


_NAME = re.compile(r"(?<![\w-])[A-Za-z_](?:[\w-]*\w)?(?![\w-])")
_DECLARED = re.compile(
    r"(?<![\w-])(?:let|var|def|scope|record|enum|type|exception|trait|instance(?:\s+def)?)"
    r"\s+(?:::)?([\w-]+(?:::[\w-]+)*)"
)
_RENAMED = re.compile(r"^\s*(?:import|use)\b.*?\bas\s+([\w-]+)", re.MULTILINE)
_LIBRARY_NAMES = frozenset(
    {
        *BUILTIN_TYPE_NAMES,
        *BUILTIN_EXCEPTIONS,
        *BUILTIN_PRELUDE_TYPES,
        "Option",
        "Self",
        "Some",
        "None",
    }
)
# The library's traits with their members, which a history may declare anew.
_LIBRARY_TRAITS = {
    "Complete": {"Complete", "complete"},
    "Decodable": {"Decodable"},
    "Eq": {"Eq"},
    "Parse": {"Parse", "parse"},
    "Show": {"Show", "show"},
}


def _renamer(history: History, number: int) -> Callable[[str], str]:
    """Number every name of *history*'s own, as no other history spells it."""
    texts = [
        *history.modules.values(),
        *(entry if isinstance(entry, str) else entry.text for entry in history.entries),
        *history.probes,
    ]
    own = {segment for module in history.modules for segment in module.split("/")}
    for text in texts:
        own.update(name for name in _NAME.findall(text) if name[0].isupper())
        for declared in (*_DECLARED.findall(text), *_RENAMED.findall(text)):
            own.update(declared.split("::"))
    own -= _LIBRARY_NAMES
    for trait, names in _LIBRARY_TRAITS.items():
        if not any(re.search(rf"\btrait {trait}\b", text) for text in texts):
            own -= names

    def numbered(name: re.Match[str]) -> str:
        return f"{name[0]}-h{number}" if name[0] in own else name[0]

    return lambda text: _NAME.sub(numbered, text)


def _side_by_side(entries: Iterable[str]) -> str:
    """One entry of *entries*: their root ``import`` and ``use`` lines, then the rest."""
    lines = [line for entry in entries for line in entry.splitlines()]
    header = [line for word in ("import ", "use ") for line in lines if line.startswith(word)]
    return "\n".join([*header, *(line for line in lines if line not in header)])


def _public_class(error: AglError | None) -> type[object]:
    """The most specific class of *error* whose name is not private."""
    return next(cls for cls in type(error).__mro__ if not cls.__name__.startswith("_"))


def assert_histories(
    root: Path, histories: Mapping[str, History], *, library: bool = False
) -> None:
    """Assert what every probe of *histories* gives in one session, started in *root*.

    The histories run side by side: the first entry of the session holds the first one of each,
    and so on. Each history's own names are numbered, so none sees another's. The session has the
    standard library only if *library* is set: every entry costs several times as much with it.
    """
    renamers = {name: _renamer(history, n) for n, (name, history) in enumerate(histories.items())}
    for name, history in histories.items():
        for module, source in history.modules.items():
            path = root / f"{renamers[name](module)}.agl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(renamers[name](source), encoding="utf-8")
    session = repl_session(cwd=root, default_stdlib=library)
    for step in zip_longest(*(history.entries for history in histories.values())):
        entries = list(zip(renamers.values(), step, strict=True))
        together = [rename(entry) for rename, entry in entries if isinstance(entry, str)]
        if together:
            eval_ok(session, _side_by_side(together))
        for rename, entry in entries:
            if isinstance(entry, Fails | Rejected):
                result = session.eval_entry(rename(entry.text))
                raised = None if result.error is None else result.error.type_name
                assert not result.ok, entry
                expected = rename(entry.exception) if isinstance(entry, Fails) else None
                assert raised == expected, entry
                if isinstance(entry, Fails) and entry.installed is not None:
                    assert result.installed == tuple(map(rename, entry.installed)), entry
    probes = [
        (name, probe, renamers[name](probe), outcome)
        for name, history in histories.items()
        for probe, outcome in history.probes.items()
    ]
    accepted = [probe for probe in probes if not isinstance(probe[3], type)]
    if accepted:
        eval_ok(
            session,
            "\n".join(
                f"let probe-{n} =\n  " + text.replace("\n", "\n  ")
                for n, (_, _, text, _) in enumerate(accepted)
            ),
        )
    values = {name: value for name, _type, value in session.bindings()}
    outcomes: dict[tuple[str, str], object] = {
        (name, probe): ACCEPTED if outcome is ACCEPTED else values[f"probe-{n}"]
        for n, (name, probe, _, outcome) in enumerate(accepted)
    }
    for name, probe, text, outcome in probes:
        if isinstance(outcome, type):
            outcomes[name, probe] = _public_class(session.eval_entry(text).failure)
    unexpected = {
        (name, probe): outcomes[name, probe]
        for name, probe, _, outcome in probes
        if outcomes[name, probe] != outcome
    }
    assert not unexpected, unexpected


def assert_histories_apart(root: Path, histories: Mapping[str, History]) -> None:
    """Check *histories* as :func:`assert_histories` does, each in a session of its own.

    The advice on a misspelled member reads every ``use`` of the session for every name in it,
    so histories with such probes are cheaper apart once they hold a few.
    """
    for number, (name, history) in enumerate(histories.items()):
        directory = root / f"history-{number}"
        directory.mkdir()
        assert_histories(directory, {name: history})
