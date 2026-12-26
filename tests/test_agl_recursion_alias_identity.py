"""Recursive calls in functions with inferred returns must preserve type identity."""

import pytest

from agnette.agl.diagnostics import AglTypeError
from tests.agl.module_graph import resolve_and_check_inline_entry


@pytest.mark.parametrize("call", ["recur::[Id[T]](x, n - 1)", "recur(x as Id[T], n - 1)"])
def test_inferred_return_rejects_recursion_at_an_alias_of_its_parameter(call: str) -> None:
    with pytest.raises(AglTypeError, match="changes its generic type arguments"):
        resolve_and_check_inline_entry(f"""
          type Id[T] = T
          def recur[T](x: T, n: int) =
            if n <= 0 => 0 else => {call}
        """)


def test_inferred_return_rejects_recursion_at_an_alias_in_a_deferred_lambda() -> None:
    with pytest.raises(AglTypeError, match="changes its generic type arguments"):
        resolve_and_check_inline_entry("""
          type Id[T] = T
          def recur[T](x: T, n: int) =
            if n <= 0 => [x]
            else => recur(x, n - 1).map(fn(y) => recur::[Id[T]](y, 0)[0])
        """)


def test_annotated_return_allows_recursion_at_an_alias_of_its_parameter() -> None:
    resolve_and_check_inline_entry("""
      type Id[T] = T
      def recur[T](x: T, n: int) -> int =
        if n <= 0 => 0 else => recur::[Id[T]](x, n - 1)
    """)
