"""Several independent AgL programs as one, each in a scope of its own."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from textwrap import indent

from agnette.agl.modules.loader import parse_entry_module
from agnette.agl.syntax.nodes import Block, FuncDef, Item


def _as_function(source: str) -> str:
    """The declarations of *source*, then its statements as the body of a function ``run``."""
    items = parse_entry_module(source, entry_path=None, inline_code=True).program.body.items
    main = next((i for i in items if isinstance(i, FuncDef) and i.is_synthetic), None)
    statements = main.body.items if main is not None and isinstance(main.body, Block) else ()

    def text(parts: Iterable[Item]) -> str:
        return "\n".join(source[part.span.start_offset : part.span.end_offset] for part in parts)

    declarations = text(item for item in items if item is not main)
    return f"{declarations}\ndef run() =\n{indent(text(statements) or '()', '  ')}"


def case_scopes(sources: Iterable[str]) -> str:
    """One scope ``Case<n>`` per source, holding its declarations and its statements.

    The statements are the body of a function ``run`` of the scope, whose result is the value of
    the last one.
    """
    return "".join(
        f"scope Case{index}\n{indent(_as_function(source), '  ')}\nend Case{index}\n"
        for index, source in enumerate(sources)
    )


_END = "-- end --"


def printed_by_case(
    run: Callable[[str], str], sources: Iterable[str], *, before: str = ""
) -> dict[str, str]:
    """What each of *sources* prints, all in one program that *run* takes and gives the output of.

    The statement *before* precedes the run of each source. Names are shown without the scope of
    their case.
    """
    sources = list(sources)
    runs = "".join(
        f'{before}\nCase{index}::run()\nprint("{_END}")\n' for index in range(len(sources))
    )
    printed = run(case_scopes(f"{source}\n()" for source in sources) + runs)
    shown = re.sub(r"\bCase\d+::", "", printed).split(f"{_END}\n")[:-1]
    return dict(zip(sources, shown, strict=True))
