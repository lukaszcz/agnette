from __future__ import annotations

from typer._click.shell_completion import ShellComplete


class BashComplete(ShellComplete): ...


class ZshComplete(ShellComplete): ...


class FishComplete(ShellComplete): ...


class PowerShellComplete(ShellComplete): ...
