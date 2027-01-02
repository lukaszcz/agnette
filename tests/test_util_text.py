"""Unit tests for agnette.util.text."""

from __future__ import annotations

import json
import re
from collections.abc import Callable

import click
import pytest

from agnette.util.text import (
    bounded,
    character_name,
    close_names,
    counted,
    first_paragraph,
    format_description_column,
    index_out_of_range,
    keep_indented_paragraphs,
    keys_clause,
    matching_candidates,
    name_clause,
    normalize_newlines,
    one_of,
    quoted_excerpt,
    quoted_tail,
    sentence_case,
    with_known_names,
)


@pytest.mark.parametrize(
    ("alternatives", "spelled"),
    [(["a"], "a"), (["a", "b"], "a or b"), (["a", "b", "c"], "a, b or c")],
)
def test_one_of_spells_alternatives(alternatives: list[str], spelled: str) -> None:
    assert one_of(alternatives) == spelled


@pytest.mark.parametrize(("count", "spelled"), [(0, "0 items"), (1, "1 item"), (2, "2 items")])
def test_counted_agrees_the_noun_with_its_count(count: int, spelled: str) -> None:
    assert counted(count, "item") == spelled


@pytest.mark.parametrize("name", ["retry_limit", "RETRY-LIMIT", "retry-limits"])
def test_a_mistyped_name_is_answered_with_the_one_meant(name: str) -> None:
    clause = name_clause(name, ["timeout", "retry-limit", "cwd"], "known options")
    assert "'retry-limit'" in clause
    assert "timeout" not in clause


@pytest.mark.parametrize("name", ["zzz", "x" * 1000])
def test_a_name_like_no_known_one_is_answered_with_all_of_them(name: str) -> None:
    clause = name_clause(name, ["timeout", "cwd", "timeout"], "known options")
    assert clause == "known options: 'timeout', 'cwd'"


@pytest.mark.parametrize(
    ("name", "close"),
    [
        ("retry_limit", ["Retry-Limit", "retry-limit"]),
        ("zzz", []),
        ("retry-limit" + "x" * 1000, []),
    ],
)
def test_close_names_are_the_known_ones_spelled_alike(name: str, close: list[str]) -> None:
    known = (known for known in ("retry-limit", "cwd", "Retry-Limit", "retry-limit"))
    assert close_names(name, known) == close


def test_close_names_do_not_depend_on_the_order_of_the_known_ones() -> None:
    known = ["show", "Show", "shown-as"]
    assert close_names("shown", known) == close_names("shown", known[::-1])


def test_only_close_names_are_asked_for_and_those_refused_make_room_for_others() -> None:
    known = ["zzz", *(f"retry-limit{end}" for end in "abcdef")]
    asked: list[str] = []

    def accept(name: str) -> bool:
        asked.append(name)
        return name[-1] not in "df"

    assert close_names("retry-limit", known, accept) == [f"retry-limit{end}" for end in "ecb"]
    assert "zzz" not in asked


def test_a_long_list_of_known_names_is_cut_and_counts_the_rest() -> None:
    clause = name_clause("zzz", [f"option{index}" for index in range(15)], "known options")
    assert "'option11'" in clause
    assert "option12" not in clause
    assert clause.endswith("and 3 more")


def test_fewer_dots_come_first_among_the_known_names_listed() -> None:
    message = with_known_names("no 'zzz'", "zzz", ["a.b.c", "a.b", "top", "a.d"], "known keys")
    assert message.startswith("no 'zzz'")
    assert re.findall(r"'([^']*)'", message) == ["zzz", "top", "a.b", "a.d", "a.b.c"]


def test_a_message_with_no_known_names_stays_as_it_is() -> None:
    assert with_known_names("no 'zzz'", "zzz", [], "known keys") == "no 'zzz'"


def test_the_keys_of_a_small_container_are_listed() -> None:
    clause = keys_clause("dict", 2, iter(["'a'", "x" * 100]))
    assert "'a'" in clause
    assert "x" * 60 in clause
    assert "x" * 61 not in clause


def test_an_empty_container_is_told_from_one_too_large_to_list() -> None:
    assert keys_clause("dict", 0, []) != ""
    assert "k11" in keys_clause("dict", 12, [f"k{index}" for index in range(12)])
    assert keys_clause("dict", 13, [f"k{index}" for index in range(13)]) == ""


@pytest.mark.parametrize(
    ("length", "last", "numbers"),
    [(3, None, [7, 3, -3, 2]), (3, 3, [7, 3, -3, 3]), (1, None, [7, 1, -1, 0]), (0, None, [7, 0])],
)
def test_a_missed_index_is_answered_with_the_valid_ones(
    length: int, last: int | None, numbers: list[int]
) -> None:
    message = index_out_of_range("array", 7, length, last=last)
    assert [int(number) for number in re.findall(r"-?\d+", message)] == numbers


@pytest.mark.parametrize(("text", "message"), [("bad URL", "Bad URL"), ("", ""), ("éa", "Éa")])
def test_a_message_begins_with_a_capital(text: str, message: str) -> None:
    assert sentence_case(text) == message


def test_candidates_match_a_prefix_and_fit_on_one_line() -> None:
    candidates = ["alpha", "beta", "al\npha", "al\rpha", "al"]
    assert matching_candidates(candidates, "al") == ("alpha", "al")


@pytest.mark.parametrize(
    ("character", "name"), [("a", "'a'"), (" ", "U+0020"), ("\u00a0", "U+00A0"), ("\x01", "U+0001")]
)
def test_only_a_visible_character_names_itself(character: str, name: str) -> None:
    assert character_name(character) == name


def test_an_unknown_name_with_nothing_known_gets_no_clause() -> None:
    assert name_clause("zzz", [], "known options") == ""


def test_a_short_payload_is_quoted_whole() -> None:
    text = 'say "hi"\nnow'
    assert json.loads(quoted_excerpt(text)) == text


def test_a_long_payload_is_cut_and_counts_what_it_drops() -> None:
    excerpt = quoted_excerpt("ab" * 300, limit=10)
    quoted, _, note = excerpt.partition(" ... ")
    assert json.loads(quoted) == "ab" * 5
    assert "590" in note


def test_bounded_keeps_short_text_and_cuts_long_text() -> None:
    assert bounded("short", limit=10) == "short"
    cut = bounded("x" * 30, limit=10)
    assert cut.startswith("x" * 10 + " ")
    assert "x" * 11 not in cut
    assert "20" in cut


def test_quoted_tail_quotes_the_end_of_text_on_one_line() -> None:
    assert quoted_tail("  \n") == ""
    assert quoted_tail("a\nb\n") == '"a\\nb"'
    assert quoted_tail("0123456789", limit=10) == '"0123456789"'
    assert quoted_tail("0123456789", limit=9).endswith('"123456789"')
    assert "1 " in quoted_tail("0123456789", limit=9)
    long = quoted_tail("x" * 300 + "end", limit=10)
    assert long.endswith('"xxxxxxxend"')
    assert "293" in long


@pytest.mark.parametrize("excerpt", [bounded, quoted_excerpt, quoted_tail])
def test_an_excerpt_spells_out_a_lone_surrogate(excerpt: Callable[[str], str]) -> None:
    spelled = excerpt("a\udc00b")
    assert spelled.encode("utf-8")
    assert "\\udc00" in spelled


class TestNormalizeNewlines:
    def test_crlf_converted(self) -> None:
        assert normalize_newlines("a\r\nb") == "a\nb"

    def test_lone_cr_converted(self) -> None:
        assert normalize_newlines("a\rb") == "a\nb"

    def test_mixed_crlf_and_lone_cr(self) -> None:
        assert normalize_newlines("a\r\nb\rc\nd") == "a\nb\nc\nd"

    def test_already_lf_unchanged(self) -> None:
        assert normalize_newlines("x\ny") == "x\ny"

    def test_empty_string(self) -> None:
        assert normalize_newlines("") == ""

    def test_only_crlf(self) -> None:
        assert normalize_newlines("\r\n") == "\n"

    def test_only_lone_cr(self) -> None:
        assert normalize_newlines("\r") == "\n"

    def test_idempotent(self) -> None:
        text = "line1\nline2\nline3"
        assert normalize_newlines(normalize_newlines(text)) == normalize_newlines(text)


class TestFirstParagraph:
    def test_a_single_line_is_its_own_summary(self) -> None:
        assert first_paragraph("Review changes") == "Review changes"

    def test_wrapped_lines_fold_into_one(self) -> None:
        assert first_paragraph("Review the tree and\nreport findings.") == (
            "Review the tree and report findings."
        )

    def test_later_paragraphs_are_dropped(self) -> None:
        assert first_paragraph("Summary line.\n\nFurther detail.") == "Summary line."

    def test_indentation_and_surrounding_blanks_are_stripped(self) -> None:
        assert first_paragraph("\n  Summary\n  line\n\n  detail\n") == "Summary line"

    def test_prose_without_a_paragraph_is_empty(self) -> None:
        assert first_paragraph("  \n\n  ") == ""


class TestFormatDescriptionColumn:
    def test_entries_align_on_the_description_column(self) -> None:
        lines = format_description_column((("open", "Open a workspace"), ("x", "Do it")), width=40)

        assert lines == ["  open  Open a workspace", "  x     Do it"]

    def test_a_long_description_wraps_under_itself(self) -> None:
        lines = format_description_column((("review", "one two three four five"),), width=24)

        assert lines == ["  review  one two three", "          four five"]

    def test_an_empty_listing_renders_nothing(self) -> None:
        assert format_description_column((), width=40) == []

    def test_an_entry_without_a_description_lists_its_name_alone(self) -> None:
        entries = (("bare", ""), ("open", "Open it"))
        assert format_description_column(entries, width=40) == ["  bare", "  open  Open it"]

    def test_a_name_wider_than_the_width_keeps_one_word_per_line(self) -> None:
        lines = format_description_column((("verylongname", "alpha beta"),), width=10)

        assert lines == ["  verylongname  alpha", "                beta"]


def _wrapped(text: str, width: int = 40) -> str:
    """Render *text* as Click's help formatter lays out a paragraph block."""
    return click.formatting.wrap_text(
        keep_indented_paragraphs(text), width, preserve_paragraphs=True
    )


class TestKeepIndentedParagraphs:
    def test_an_indented_block_keeps_its_line_breaks(self) -> None:
        text = "Examples:\n  agm devel refine main\n  agm devel refine tip"

        assert _wrapped(text) == text

    def test_the_transform_is_idempotent(self) -> None:
        once = keep_indented_paragraphs("Examples:\n  agm exec main\n\nProse.")

        assert keep_indented_paragraphs(once) == once

    def test_prose_paragraphs_still_rewrap(self) -> None:
        assert _wrapped("Runs a loop\nuntil done.\n\nThen stops.") == (
            "Runs a loop until done.\n\nThen stops."
        )

    def test_the_common_indentation_of_a_docstring_is_removed(self) -> None:
        text = "\n    Run.\n\n    Examples:\n      agm exec\n      agm exec tip\n"

        assert _wrapped(text) == "Run.\n\nExamples:\n  agm exec\n  agm exec tip"

    def test_a_whitespace_only_line_separates_paragraphs(self) -> None:
        text = "Run\nthis.\n   \nExamples:\n  agm exec\n  agm exec tip"

        assert _wrapped(text) == "Run this.\n\nExamples:\n  agm exec\n  agm exec tip"
