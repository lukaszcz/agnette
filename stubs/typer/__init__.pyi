from __future__ import annotations

from collections.abc import Callable
from typing import ParamSpec, TypeVar

from typer.core import TyperCommand, TyperGroup
from typer.models import CommandInfo, TyperInfo

CommandParam = ParamSpec("CommandParam")
CommandReturn = TypeVar("CommandReturn")
OptionValue = TypeVar("OptionValue")
ArgumentValue = TypeVar("ArgumentValue")


class Context:
    resilient_parsing: bool
    invoked_subcommand: str | None
    info_name: str | None
    parent: Context | None
    args: list[str]
    command: object
    def find_root(self) -> Context: ...


class Exit(Exception):
    def __init__(self, code: int | None = ...) -> None: ...


class Typer:
    registered_commands: list[CommandInfo]
    registered_groups: list[TyperInfo]
    def __init__(
        self,
        *,
        add_completion: bool = ...,
        cls: type[TyperGroup] | None = ...,
        context_settings: dict[str, bool | list[str]] | None = ...,
        invoke_without_command: bool = ...,
    ) -> None: ...
    def callback(
        self,
        *,
        invoke_without_command: bool = ...,
    ) -> Callable[
        [Callable[CommandParam, CommandReturn]],
        Callable[CommandParam, CommandReturn],
    ]: ...
    def command(
        self,
        name: str | None = ...,
        *,
        cls: type[TyperCommand] | None = ...,
        context_settings: dict[str, bool | list[str]] | None = ...,
    ) -> Callable[
        [Callable[CommandParam, CommandReturn]],
        Callable[CommandParam, CommandReturn],
    ]: ...
    def add_typer(self, typer_instance: Typer, *, name: str) -> None: ...
    def __call__(self, *, standalone_mode: bool = ...) -> object: ...


def Option(
    default: OptionValue,
    *param_decls: str,
    callback: Callable[[Context, object, OptionValue], object] | None = ...,
    expose_value: bool = ...,
    is_eager: bool = ...,
    min: int | None = ...,
    metavar: str | None = ...,
    help: str | None = ...,
    hidden: bool = ...,
    autocompletion: Callable[..., object] | None = ...,
) -> OptionValue: ...


def Argument(
    default: ArgumentValue,
    *,
    callback: Callable[[Context, object, ArgumentValue], object] | None = ...,
    metavar: str | None = ...,
    expose_value: bool = ...,
    is_eager: bool = ...,
    help: str | None = ...,
    autocompletion: Callable[..., object] | None = ...,
) -> ArgumentValue: ...
