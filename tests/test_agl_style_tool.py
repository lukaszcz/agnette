"""Layout rules of `tools/agl_style.py` for `trait` and `instance` declarations."""

from __future__ import annotations

import pytest

from tools.agl_style import restyle


def _rules(source: str) -> list[str]:
    return [violation.rule for violation in restyle(source)[1]]


_STYLED = """\
trait Show[A]
  def show(x: A) -> text

instance Show[int]
  def show(x) = "%{x}"

instance named: Show[text]
  def show(x) = x
"""


def test_styled_trait_and_instance_layout_is_accepted() -> None:
    assert restyle(_STYLED) == (_STYLED, [])


def test_members_are_indented_one_level_under_the_header() -> None:
    source = "trait Show[A]\n    def show(x: A) -> text\n"
    styled, violations = restyle(source)
    assert styled == "trait Show[A]\n  def show(x: A) -> text\n"
    assert [violation.rule for violation in violations] == ["body-indent"]


def test_a_multi_line_member_shifts_with_its_block() -> None:
    source = 'instance Show[int]\n    def show(x) =\n      "%{x}"\n'
    styled, _ = restyle(source)
    assert styled == 'instance Show[int]\n  def show(x) =\n    "%{x}"\n'


def test_a_blank_line_precedes_and_follows_a_body() -> None:
    source = "def f() = 1\ntrait Show[A]\n  def show(x: A) -> text\ndef g() = 2\n"
    styled, violations = restyle(source)
    assert styled == ("def f() = 1\n\ntrait Show[A]\n  def show(x: A) -> text\n\ndef g() = 2\n")
    assert [violation.rule for violation in violations] == ["body-blank", "body-blank"]


def test_the_blank_line_stays_above_attributes_and_comments() -> None:
    source = 'def f() = 1\n# note\n@doc("d")\ninstance Show[int]\n  def show(x) = x\n'
    assert restyle(source)[0] == (
        'def f() = 1\n\n# note\n@doc("d")\ninstance Show[int]\n  def show(x) = x\n'
    )


def test_a_body_opening_or_closing_a_region_needs_no_blank_line() -> None:
    source = "scope Kit\n  trait Show[A]\n    def show(x: A) -> text\nend Kit\n"
    assert restyle(source) == (source, [])


def test_the_body_inside_a_region_is_still_indented() -> None:
    lines = ("scope Kit", "  trait Show[A]", "      def show(x: A) -> text", "end Kit", "")
    assert _rules("\n".join(lines)) == ["body-indent"]


@pytest.mark.parametrize(
    "source",
    [
        "trait Ordered[A]\ntrait Sortable[A] extends Ordered[A]\n",
        "builtin trait Eq[A]\ninstance def named: Show[int] = x\ndef f() = 1\n",
        "instance def named: Show[int] =\n  x\ndef f() = 1\n",
        "instance Show[int]\n",
    ],
)
def test_bodyless_declarations_are_not_spaced(source: str) -> None:
    assert restyle(source) == (source, [])


def test_a_fragment_ending_mid_header_is_left_alone() -> None:
    assert restyle("trait Show[A]") == ("trait Show[A]", [])
    assert restyle("trait Show[A]\n  ") == ("trait Show[A]\n  ", [])


_RAW = 'def show(x: A) -> text = """\nraw\n"""\n'


def test_the_lines_of_a_multi_line_string_do_not_set_a_body_s_indent() -> None:
    styled = "trait Show[A]\n  " + _RAW
    assert restyle(styled) == (styled, [])
    assert restyle("trait Show[A]\n      " + _RAW)[0] == styled
    deep = 'trait Show[A]\n      def show(x: A) -> text = """\n  raw\n  """\n'
    assert restyle(deep)[0] == 'trait Show[A]\n  def show(x: A) -> text = """\n  raw\n  """\n'


def test_the_lines_of_a_multi_line_string_do_not_set_a_region_s_indent() -> None:
    styled = 'scope K\n  def f() -> text = """\nraw\n"""\nend K\n'
    assert restyle(styled) == (styled, [])
    assert restyle(styled.replace("  def", "    def"))[0] == styled


def test_a_comment_between_a_header_and_its_first_member_is_reindented() -> None:
    source = "trait Show[A]\n# note\n  def show(x: A) -> text\n"
    assert restyle(source)[0] == "trait Show[A]\n  # note\n  def show(x: A) -> text\n"


def test_a_member_level_comment_after_the_last_member_stays_in_the_body() -> None:
    source = "trait Show[A]\n  def show(x: A) -> text\n  # more\n\ndef f() = 1\n"
    assert restyle(source) == (source, [])
    source = "trait Show[A]\n  def show(x: A) -> text\n  # more\ndef f() = 1\n"
    assert (
        restyle(source)[0] == "trait Show[A]\n  def show(x: A) -> text\n  # more\n\ndef f() = 1\n"
    )


def test_a_comment_at_the_header_column_after_a_body_belongs_to_the_next_item() -> None:
    source = "trait Show[A]\n  def show(x: A) -> text\n# next\ndef f() = 1\n"
    assert restyle(source)[0] == (
        "trait Show[A]\n  def show(x: A) -> text\n\n# next\ndef f() = 1\n"
    )


def test_an_attribute_on_the_header_line_does_not_hide_the_body() -> None:
    source = '@doc("d") trait Show[A]\n    def show(x: A) -> text\n'
    assert restyle(source)[0] == '@doc("d") trait Show[A]\n  def show(x: A) -> text\n'
    source = 'def f() = 1\n@doc("d") instance Show[int]\n  def show(x) = x\n'
    assert restyle(source)[0] == 'def f() = 1\n\n@doc("d") instance Show[int]\n  def show(x) = x\n'


def test_a_builtin_trait_with_an_attribute_has_no_body() -> None:
    source = '@doc("d") builtin trait Eq[A]\ndef f() = 1\n'
    assert restyle(source) == (source, [])


def test_tokens_after_a_closing_multi_line_string_do_not_set_a_body_s_indent() -> None:
    styled = 'trait Show[A]\n  def show(x: A) -> text = """\nraw\n""" ++ "x"\n'
    assert restyle(styled) == (styled, [])
    assert restyle(restyle(styled)[0]) == (styled, [])


def test_tokens_after_a_closing_multi_line_string_do_not_set_a_region_s_indent() -> None:
    styled = 'scope K\n  def f() -> text = """\nraw\n""" ++ "x"\nend K\n'
    assert restyle(styled) == (styled, [])
    once = restyle(styled.replace("  def", "    def"))[0]
    assert once == styled
    assert restyle(once)[0] == once
