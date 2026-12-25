"""Minimal Typer core stubs used by AgM's custom command classes."""

from __future__ import annotations

from collections.abc import Callable, MutableMapping

import click
from click.shell_completion import CompletionItem

class TyperOption(click.Option):
    def __init__(
        self,
        *,
        param_decls: list[str],
        default: object = ...,
        callback: Callable[[object, object, bool], None] | None = ...,
        expose_value: bool = ...,
        is_eager: bool = ...,
        is_flag: bool | None = ...,
        help: str | None = ...,
        hidden: bool = ...,
        autocompletion: Callable[[click.Context, list[str], str], list[str]] | None = ...,
    ) -> None: ...

class TyperGroup:
    def _main_shell_completion(
        self,
        ctx_args: MutableMapping[str, object],
        prog_name: str,
        complete_var: str | None = ...,
    ) -> None: ...
    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, TyperCommand | None, list[str]]: ...
    def get_params(self, ctx: click.Context) -> list[click.Parameter]: ...
    def shell_complete(self, ctx: click.Context, incomplete: str) -> list[CompletionItem[str]]: ...

class TyperCommand:
    """Typed façade for Typer's Click command base."""

    params: list[click.Parameter]

    def __init__(
        self,
        *,
        name: str | None = ...,
        context_settings: dict[str, bool | list[str]] | None = ...,
    ) -> None: ...
    def invoke(self, ctx: click.Context) -> None: ...
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]: ...
    def get_params(self, ctx: click.Context) -> list[click.Parameter]: ...
    def shell_complete(self, ctx: click.Context, incomplete: str) -> list[CompletionItem[str]]: ...
