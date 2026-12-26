"""Result context supplies generic arguments carried only by aliases."""

from tests.agl.module_graph import resolve_and_check_inline_entry


def test_result_context_infers_phantom_alias_argument() -> None:
    resolve_and_check_inline_entry("""
      type Tag[T] = text
      def tag[T]() -> Tag[T] = "tag"
      def probe() -> Tag[int] = tag()
    """)


def test_result_context_preserves_alias_identity_in_nested_arguments() -> None:
    resolve_and_check_inline_entry("""
      type Name = text
      type Tag[T] = text
      type Wrapped[T] = Tag[T]
      trait Marker[T]
        def get(self) -> T

      def tags[T]() -> array[Tag[Marker[T]]] = []
      def probe() -> array[Wrapped[Marker[Name]]] = tags()
    """)
