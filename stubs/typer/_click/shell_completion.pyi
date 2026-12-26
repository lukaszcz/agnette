from __future__ import annotations

from collections.abc import MutableMapping
from typing import Protocol


class CompletionItem:
    value: str
    help: str | None
    def __init__(self, value: str, type: str = ..., help: str | None = ...) -> None: ...


class ShellComplete:
    cli: object
    ctx_args: MutableMapping[str, object]
    prog_name: str
    def get_completions(self, args: list[str], incomplete: str) -> list[CompletionItem]: ...
    def get_completion_args(self) -> tuple[list[str], str]: ...
    def format_completion(self, item: CompletionItem) -> str: ...
    def complete(self) -> str: ...


class _Completer(Protocol):
    def shell_complete(self, ctx: object, incomplete: str) -> list[CompletionItem]: ...


class _Command(_Completer, Protocol):
    def get_params(self, ctx: _Context) -> list[_Completer]: ...


class _Context(Protocol):
    command: _Command
    meta: dict[str, object]


def add_completion_class(cls: type[ShellComplete], name: str) -> None: ...
def _is_incomplete_option(ctx: _Context, args: list[str], param: _Completer) -> bool: ...
def _is_incomplete_argument(ctx: _Context, param: _Completer) -> bool: ...
def _resolve_context(
    cli: object, ctx_args: MutableMapping[str, object], prog_name: str, args: list[str]
) -> _Context: ...
def _resolve_incomplete(
    ctx: _Context, args: list[str], incomplete: str
) -> tuple[_Completer, str]: ...
