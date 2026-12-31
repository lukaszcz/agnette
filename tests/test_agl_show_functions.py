"""Rendering types that hold functions: what a function type mentions is shown only through an
alias with an instance of its own.
"""

from __future__ import annotations

from tests.agl.ir_harness import evaluate_ir_output

_COMPLETIONS_OF_ARGUMENT = """\
type Fn[A] = A -> int

instance[A]{Complete[A]} Show[Fn[A]]
  def show(self) = "%{completions::[A]("")}"

"""


def test_an_aliased_function_field_is_shown_with_the_instances_of_its_arguments() -> None:
    source = """\
type Lazy[A] = () -> A

record Tag

instance Show[Tag]
  def show(self) = "tag"

instance[A] Show[Lazy[A]]
  def show(self) = "lazy %{self()}"

record Holder[A]
  value: Lazy[A]

print(Holder(fn() => Tag))
print([Holder(fn() => 1)])
"""
    assert evaluate_ir_output(source) == 'Holder(value = "lazy tag")\n[Holder(value = "lazy 1")]\n'


def test_a_type_growing_only_within_a_function_type_renders() -> None:
    source = f"""\
{_COMPLETIONS_OF_ARGUMENT}
record Handler[A]
  accept: Fn[A]
  outer: Handler[array[A]] -> int

let handler: Handler[bool] = Handler(fn(x) => 1, fn(x) => 1)
print(handler.accept)
print(show(handler).starts-with("Handler(accept ="))
"""
    assert evaluate_ir_output(source) == '["true", "false"]\ntrue\n'


def test_a_type_argument_only_a_function_mentions_needs_no_rendering() -> None:
    source = f"""\
{_COMPLETIONS_OF_ARGUMENT}
record Growing[A]
  accept: Fn[A]
  next: Option[Growing[array[A]]]

record Tag

instance Show[Tag]
  def show(self) = "tag"

record Consumer[A]
  tag: Tag
  consume: A -> int

let consumer: Consumer[Growing[bool]] = Consumer(Tag, fn(x) => 1)
print(show(consumer).starts-with("Consumer(tag = \\"tag\\""))
"""
    assert evaluate_ir_output(source) == "true\n"


def test_each_function_field_is_shown_with_the_instance_of_its_own_argument() -> None:
    source = f"""\
{_COMPLETIONS_OF_ARGUMENT}
record Handlers[A, B, C]
  first: Fn[A]
  second: Fn[B]
  third: Fn[C]

def described[A, B, C](a: A, b: B, c: C) -> text =
  let first: Fn[A] = fn(x) => 1
  let second: Fn[B] = fn(x) => 1
  let third: Fn[C] = fn(x) => 1
  show(Handlers(first, second, third))

print(described(true, 1, "a"))
print(described(1, true, "a"))
print(described(1, "a", true))
"""
    flags = r'"[\"true\", \"false\"]"'
    assert evaluate_ir_output(source) == (
        f'Handlers(first = {flags}, second = "[]", third = "[]")\n'
        f'Handlers(first = "[]", second = {flags}, third = "[]")\n'
        f'Handlers(first = "[]", second = "[]", third = {flags})\n'
    )
