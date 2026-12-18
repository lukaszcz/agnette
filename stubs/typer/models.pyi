from typing import Protocol

from typer import Context as Context
from typer import Typer

class _Callback(Protocol):
    @property
    def __name__(self) -> str: ...

class CommandInfo:
    name: str | None
    callback: _Callback | None

class TyperInfo:
    # An unnamed group's name is Typer's default placeholder, never a string.
    name: object
    typer_instance: Typer | None
