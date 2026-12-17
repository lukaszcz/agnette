"""Source identity on spans, parse results, syntax errors, and diagnostics.

Covers:
- SourceSpan.source: excluded from equality and hashing.
- parse_program / parse_program_seeded with source=: AST spans carry the
  supplied SourceId; without it, UNKNOWN_SOURCE.
- AglSyntaxError stamped with source when parsing with source=.
- diagnostic_from_span populates source_label from span.source.label.
- format_diagnostic_location / format_diagnostic: a span-sourced label takes
  precedence over source_name.
- Related diagnostics keep their own locations and labels.
"""

from __future__ import annotations

import pytest

from agnette.agl.diagnostics import (
    AglError,
    Diagnostic,
    diagnostic_from_span,
    format_diagnostic,
    format_diagnostic_location,
)
from agnette.agl.parser import AglSyntaxError, parse_program_seeded
from agnette.agl.parser.parser import parse_program
from agnette.agl.syntax.spans import UNKNOWN_SOURCE, SourceId, SourceSpan

# ---------------------------------------------------------------------------
# SourceSpan.source field
# ---------------------------------------------------------------------------


def test_span_source_is_excluded_from_equality_and_hash() -> None:
    """Spans at the same positions in different sources compare and hash equal."""
    span_a = SourceSpan(1, 1, 1, 2, 0, 1, SourceId(label="a.agl"))
    span_b = SourceSpan(1, 1, 1, 2, 0, 1, SourceId(label="b.agl"))
    assert span_a == span_b
    assert hash(span_a) == hash(span_b)


# ---------------------------------------------------------------------------
# parse_program / parse_program_seeded with source= parameter
# ---------------------------------------------------------------------------


class TestParseWithSource:
    def test_parse_program_no_source_gives_unknown(self) -> None:
        """Spans default to UNKNOWN_SOURCE when source= is omitted."""
        prog = parse_program("let x = 1")
        assert prog.span.source is UNKNOWN_SOURCE

    def test_parse_program_with_source_stamps_span(self) -> None:
        """parse_program(source=sid) stamps spans with sid."""
        sid = SourceId(label="/path/to/myfile.agl")
        prog = parse_program("let x = 1", source=sid)
        assert prog.span.source == sid

    def test_parse_program_with_source_stamps_child_spans(self) -> None:
        """Child spans also carry the supplied SourceId."""
        sid = SourceId(label="child_test.agl")
        prog = parse_program("let x = 1\nlet y = 2", source=sid)
        # Program body is a Block; its items are LetDecls.
        for item in prog.body.items:
            assert item.span.source == sid

    def test_parse_program_seeded_with_source_stamps_span(self) -> None:
        """parse_program_seeded(source=sid) stamps spans too."""
        sid = SourceId(label="seeded.agl")
        prog, _next = parse_program_seeded("let a = 42", start_id=0, source=sid)
        assert prog.span.source == sid

    def test_parse_program_seeded_no_source_gives_unknown(self) -> None:
        """parse_program_seeded without source= defaults to UNKNOWN_SOURCE."""
        prog, _next = parse_program_seeded("let a = 42", start_id=0)
        assert prog.span.source is UNKNOWN_SOURCE

    def test_source_none_gives_unknown(self) -> None:
        """Explicitly passing source=None uses UNKNOWN_SOURCE."""
        prog = parse_program("let x = 1", source=None)
        assert prog.span.source is UNKNOWN_SOURCE


# ---------------------------------------------------------------------------
# AglSyntaxError stamped with source
# ---------------------------------------------------------------------------


class TestAglSyntaxErrorWithSource:
    def test_syntax_error_without_source_has_unknown(self) -> None:
        """Without source=, a parse error's span has UNKNOWN_SOURCE."""
        with pytest.raises(AglSyntaxError) as exc_info:
            parse_program("x = y")
        err = exc_info.value
        assert err.span is not None
        assert err.span.source is UNKNOWN_SOURCE

    def test_syntax_error_with_source_has_label(self) -> None:
        """With source=sid, a parse error's span is stamped with sid."""
        sid = SourceId(label="/modules/broken.agl")
        with pytest.raises(AglSyntaxError) as exc_info:
            parse_program("x = y", source=sid)
        err = exc_info.value
        assert err.span is not None
        assert err.span.source == sid

    def test_lex_error_with_source_has_label(self) -> None:
        """Lex-level errors (bad characters) also carry the source id."""
        sid = SourceId(label="/modules/broken.agl")
        with pytest.raises(AglSyntaxError) as exc_info:
            parse_program("let x = \x00oops", source=sid)
        err = exc_info.value
        assert err.span is not None
        assert err.span.source == sid

    def test_transformer_error_with_source_has_label(self) -> None:
        """AglSyntaxErrors raised inside the transformer carry the source id.

        Regression: errors raised in the transformer (e.g. "array[] arg count")
        were unwrapped from VisitError and re-raised WITHOUT the source stamp,
        so they reported ``<agl>`` instead of the module path.
        """
        sid = SourceId(label="/mods/broken.agl")
        with pytest.raises(AglSyntaxError) as exc_info:
            # "array[int, text]" triggers an arg-count error inside the
            # AstBuilder transformer, wrapped in a VisitError.
            parse_program("def f() -> array[int, text] = 1", source=sid)
        err = exc_info.value
        assert err.span is not None
        assert err.span.source.label == "/mods/broken.agl"


# ---------------------------------------------------------------------------
# Diagnostic.source_label and format_diagnostic_location / format_diagnostic
# ---------------------------------------------------------------------------


class TestDiagnosticSourceLabel:
    def test_diagnostic_from_span_populates_source_label(self) -> None:
        sid = SourceId(label="/src/mymodule.agl")
        span = SourceSpan(
            start_line=3,
            start_col=5,
            end_line=3,
            end_col=10,
            start_offset=20,
            end_offset=25,
            source=sid,
        )
        d = diagnostic_from_span("something broke", span)
        assert d.source_label == "/src/mymodule.agl"

    def test_diagnostic_from_span_unknown_source_gives_none_label(self) -> None:
        """UNKNOWN_SOURCE yields None source_label (falls back to caller's source_name)."""
        span = SourceSpan(
            start_line=1,
            start_col=1,
            end_line=1,
            end_col=2,
            start_offset=0,
            end_offset=1,
        )
        d = diagnostic_from_span("err", span)
        assert d.source_label is None

    def test_format_diagnostic_location_uses_span_label(self) -> None:
        """When source_label is set on the diagnostic, it overrides source_name."""
        d = Diagnostic(message="oops", line=5, column=3, source_label="/foo/bar.agl")
        loc = format_diagnostic_location(d, source_name="<agl>")
        assert loc == "/foo/bar.agl:5:3"

    def test_format_diagnostic_location_no_source_label_uses_source_name(self) -> None:
        """Without source_label, the source_name argument is used."""
        d = Diagnostic(message="oops", line=5, column=3)
        loc = format_diagnostic_location(d, source_name="<agl>")
        assert loc == "<agl>:5:3"

    def test_format_diagnostic_location_source_label_overrides_none_source_name(self) -> None:
        """Even if source_name=None, source_label still wins."""
        d = Diagnostic(message="oops", line=5, column=3, source_label="/foo/bar.agl")
        loc = format_diagnostic_location(d, source_name=None)
        assert loc == "/foo/bar.agl:5:3"

    def test_format_diagnostic_uses_span_label(self) -> None:
        """format_diagnostic uses span-sourced label."""
        d = Diagnostic(
            message="some error",
            line=3,
            column=5,
            end_line=3,
            end_column=9,
            source_label="/path/to/file.agl",
        )
        result = format_diagnostic(d)
        assert result == "/path/to/file.agl:3:5-8: error: some error"

    def test_format_diagnostic_no_source_label_uses_default_label(self) -> None:
        """Without source_label, format_diagnostic uses the default <agl> label."""
        d = Diagnostic(message="some error", line=3, column=5, end_line=3, end_column=9)
        result = format_diagnostic(d)
        assert result == "<agl>:3:5-8: error: some error"

    def test_format_diagnostic_location_source_name_none_no_label(self) -> None:
        """source_name=None with no source_label still omits the prefix."""
        d = Diagnostic(message="err", line=2, column=1)
        loc = format_diagnostic_location(d, source_name=None)
        assert loc == "2:1"

    def test_format_diagnostic_location_range_with_file_label(self) -> None:
        """Range formatting works correctly with a file-sourced label."""
        d = Diagnostic(
            message="err",
            line=3,
            column=5,
            end_line=3,
            end_column=9,
            source_label="/a/b.agl",
        )
        assert format_diagnostic_location(d) == "/a/b.agl:3:5-8"

    def test_diagnostic_from_span_then_format(self) -> None:
        """Round-trip: parse → span → diagnostic_from_span → format."""
        sid = SourceId(label="/project/src/utils.agl")
        prog = parse_program("let x = 1", source=sid)
        diag = diagnostic_from_span("test message", prog.span)
        result = format_diagnostic(diag)
        assert result == "/project/src/utils.agl:1:1-9: error: test message"

    def test_agl_error_without_source_formats_under_the_default_label(self) -> None:
        span = SourceSpan(2, 1, 2, 5, 10, 14)
        d = AglError("test error", span=span).to_diagnostic()
        assert (d.line, d.column, d.related) == (2, 1, ())
        assert format_diagnostic(d) == "<agl>:2:1-4: error: test error"


# ---------------------------------------------------------------------------
# Related diagnostics
# ---------------------------------------------------------------------------


class TestRelatedDiagnostics:
    """Format caller-supplied sentinel messages independently of production prose."""

    def test_one_related_location_is_rendered_after_primary(self) -> None:
        primary = SourceSpan(1, 1, 1, 2, 0, 1, SourceId("/main.agl"))
        previous = SourceSpan(4, 5, 4, 9, 20, 24, SourceId("/main.agl"))

        diagnostic = AglError(
            "sentinel-primary", span=primary, related=(("sentinel-related", previous),)
        ).to_diagnostic()

        assert format_diagnostic(diagnostic) == (
            "/main.agl:1:1: error: sentinel-primary\n  /main.agl:4:5-8: note: sentinel-related"
        )

    def test_multiple_related_locations_preserve_input_order(self) -> None:
        primary = SourceSpan(1, 1, 1, 2, 0, 1)
        first = SourceSpan(2, 1, 2, 2, 2, 3)
        second = SourceSpan(3, 1, 3, 2, 4, 5)

        diagnostic = AglError(
            "sentinel-primary",
            span=primary,
            related=(("sentinel-first", first), ("sentinel-second", second)),
        ).to_diagnostic()

        assert [note.message for note in diagnostic.related] == [
            "sentinel-first",
            "sentinel-second",
        ]
        assert format_diagnostic(diagnostic).splitlines()[1:] == [
            "  <agl>:2:1: note: sentinel-first",
            "  <agl>:3:1: note: sentinel-second",
        ]

    def test_multiline_related_location_uses_range_formatting(self) -> None:
        primary = SourceSpan(1, 1, 1, 2, 0, 1)
        multiline = SourceSpan(2, 3, 4, 5, 4, 20)

        diagnostic = AglError(
            "sentinel-primary", span=primary, related=(("sentinel-multiline", multiline),)
        ).to_diagnostic()

        assert format_diagnostic(diagnostic).splitlines()[-1] == (
            "  <agl>:2:3-4:5: note: sentinel-multiline"
        )

    def test_related_location_from_another_module_keeps_its_source_label(self) -> None:
        primary = SourceSpan(1, 1, 1, 2, 0, 1, SourceId("/entry.agl"))
        imported = SourceSpan(7, 2, 7, 3, 30, 31, SourceId("/library/types.agl"))

        diagnostic = AglError(
            "sentinel-primary", span=primary, related=(("sentinel-imported", imported),)
        ).to_diagnostic()

        assert diagnostic.related[0].source_label == "/library/types.agl"
        assert format_diagnostic(diagnostic).splitlines()[-1] == (
            "  /library/types.agl:7:2: note: sentinel-imported"
        )
