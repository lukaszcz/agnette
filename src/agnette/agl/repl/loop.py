"""UI-free interactive core shared by both AgL REPL front ends.

:mod:`agnette.agl.repl.console` (prompt_toolkit) and :mod:`agnette.agl.repl.plain_console`
(plain line-oriented input/output) are thin front ends around the single
read-eval-print loop body defined here (:func:`run_repl_loop`), so meta-command
dispatch, theme-change handling, blank/comment no-ops, entry evaluation, and
result rendering exist exactly once. This module never imports prompt_toolkit;
it provides:

- :data:`PROMPT` / :data:`CONTINUATION` — the prompt spellings both front ends
  print (styled by the console, plain by :mod:`plain_console`);
- :func:`format_banner` — the startup banner;
- :func:`is_incomplete` — the multiline continuation predicate (delegates to
  the parser's structured incompleteness signal), shared so a pasted or
  editor-sent multi-line block accumulates identically on both front ends;
- :func:`run_repl_loop` — the loop itself, parameterized by a reader/writer
  seam and an ``on_setting_change`` hook.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from agnette.agl.lexer import LexedSource, lexed_source
from agnette.agl.parser import (
    has_open_verbatim_block,
    has_unterminated_triple_quoted_string,
    is_incomplete_source,
)
from agnette.agl.repl import meta as meta_mod
from agnette.agl.repl import render as render_mod
from agnette.agl.repl import session as session_mod

if TYPE_CHECKING:
    from agnette.agl.repl.session import ReplSession


# ---------------------------------------------------------------------------
# Prompts and banner
# ---------------------------------------------------------------------------

PROMPT = "agl> "
CONTINUATION = "...> "


def format_banner() -> str:
    """Return the startup banner.

    The first line is always ``AgL REPL …`` (a stable prefix other tooling and
    tests key on); the rest state the prompt, how to get help, and how to quit.
    """
    return "\n".join(
        [
            "AgL REPL — an interactive read-eval-print loop for AgL.",
            f"  Enter AgL at the {PROMPT!r} prompt; a block continues on {CONTINUATION!r}.",
            "  Type :help for the meta-command list; :quit or Ctrl-D to exit.",
        ]
    )


# ---------------------------------------------------------------------------
# Multiline continuation
# ---------------------------------------------------------------------------


def is_incomplete(source: "str | LexedSource") -> bool:
    """Return ``True`` when *source* is a prefix of a valid entry (keep prompting).

    *source* is the current buffer content (no synthetic trailing newline), or its lex.  Blank
    or whitespace-only input force-submits (returns ``False``) so pressing Enter
    on an empty prompt gives a fresh prompt rather than inserting a newline; the
    loop then no-ops the blank entry.  A trailing blank line — the user pressed
    Enter on an empty continuation line, so the buffer ends with ``\\n`` —
    likewise force-submits so the user can always escape a continuation even when
    the buffer is still syntactically incomplete.  Otherwise the structured
    parser signal decides, except that an open `$`-literal block stays open
    until its payload is closed by a blank line or dedent.

    Both front ends drive this same predicate — the prompt_toolkit console from
    its multiline Enter key binding, the plain console from its line-accumulating
    reader — so a pasted or editor-sent multi-line block accumulates identically
    on either.
    """
    lexed = lexed_source(source)
    if not lexed.text.strip():
        return False
    if lexed.text.endswith("\n") and not has_unterminated_triple_quoted_string(lexed):
        return False
    return is_incomplete_source(lexed) or has_open_verbatim_block(lexed)


# ``has_runnable_statements`` (the blank/comment-only-entry predicate) lives in
# the UI-free ``session`` module so ``load_file`` can share it; re-exported here
# under its original name for the shared loop body and both front ends' tests.
has_runnable_statements = session_mod.has_runnable_statements


# ---------------------------------------------------------------------------
# The read-eval-print loop
# ---------------------------------------------------------------------------


def run_repl_loop(
    session: "ReplSession",
    *,
    reader: Callable[[], str | LexedSource],
    writer: Callable[[str], None],
    echo: bool = True,
    echo_unit: bool = False,
    theme: str = "auto",
    on_setting_change: "Callable[[str, str | bool], None] | None" = None,
    highlighted_writer: "Callable[[str, tuple[tuple[int, int], ...]], None] | None" = None,
) -> None:
    """Run the read-eval-print loop against *session*; the core both front ends share.

    *reader* returns the next (possibly multiline) entry, as text or, when it already lexed
    the entry to classify it, as that lex (which the loop then reuses: an entry is lexed
    once from prompt to result); it must raise
    ``EOFError`` on end of input (Ctrl-D, or closed stdin in plain mode) and may
    raise ``KeyboardInterrupt`` to cancel the entry in progress (Ctrl-C) without
    exiting the loop. *writer* prints one block of output text. A rich front
    end may supply *highlighted_writer* for ``:info``'s AgL-shaped output.
    Together they are the
    front end's whole UI seam: the prompt_toolkit console wires
    ``prompt_session.prompt`` and ``print``; the plain console wires a
    line-accumulating reader over plain stdin/stdout and a plain ``print``-alike.

    Ctrl-C aborts the entry or meta-command under way, never the loop.

    A meta line (:func:`agnette.agl.repl.meta.is_meta_line`) is routed to
    :func:`agnette.agl.repl.meta.dispatch_meta`; a blank or comment-only entry is a no-op
    (fresh prompt, no error); any other entry is evaluated and its result rendered via
    :func:`agnette.agl.repl.render.render_entry_result`.

    *echo_unit* selects whether a ``unit``-typed expression/binding entry also
    echoes (off by default); ``:set echo-unit on|off`` toggles it live.

    *theme* selects the initial colour palette. Every meta-command that changes
    a persisted REPL setting (``:theme``, ``:set echo``, ``:set echo-unit``)
    reports the change as ``(key, value)`` via ``MetaOutcome.setting_change``;
    the loop forwards it, once, to *on_setting_change*. The prompt_toolkit
    console swaps ``prompt_session.style`` live for a ``"theme"`` change and
    persists every key; the plain console — which has no styling to swap —
    only persists. A failure to persist is reported and the loop continues.

    The loop is intentionally thin: formatting lives in ``render`` and meta
    handling in ``meta`` so both paths can evolve without touching it.
    """
    ctx = meta_mod.MetaContext(
        session=session,
        echo=echo,
        echo_unit=echo_unit,
        theme=theme,
    )

    def respond(read: str | LexedSource) -> bool:
        """Carry out one entry or meta-command; return whether it ends the loop."""
        entry = read.text if isinstance(read, LexedSource) else read
        if meta_mod.is_meta_line(entry):
            outcome = meta_mod.dispatch_meta(entry, ctx)
            if outcome.text is not None:
                if outcome.highlight_as_agl and highlighted_writer is not None:
                    highlighted_writer(outcome.text, outcome.agl_ranges)
                else:
                    writer(outcome.text)
            if outcome.error is not None:
                outcome.error.end_if_terminated()
            if outcome.setting_change is not None and on_setting_change is not None:
                try:
                    on_setting_change(*outcome.setting_change)
                except (OSError, ValueError) as exc:
                    # The change stands for this session; only persisting it failed.
                    writer(f"error: the {outcome.setting_change[0]} setting was not saved: {exc}")
            return outcome.quit

        # Blank or comment-only entries have nothing to run; give a fresh prompt
        # without invoking the evaluator (whose parser would reject them).
        lexed = lexed_source(read)
        if not has_runnable_statements(lexed):
            return False

        with session.entry_echo(echo=ctx.echo, echo_unit=ctx.echo_unit):
            result = session.eval_entry(entry, lexed=lexed)
        rendered = render_mod.render_entry_result(result, echo=ctx.echo, echo_unit=ctx.echo_unit)
        if rendered is not None:
            writer(rendered)
        if result.error is not None:
            result.error.end_if_terminated()
        return False

    writer(format_banner())
    while True:
        try:
            read = reader()
        except KeyboardInterrupt:
            # Ctrl-C cancels the current entry but never exits the REPL.
            continue
        except EOFError:
            # Ctrl-D (or closed stdin) exits.
            break
        try:
            if respond(read):
                break
        except KeyboardInterrupt:
            # Evaluation reports an interrupt itself; this is one of what surrounds it.
            writer("Interrupted.")
