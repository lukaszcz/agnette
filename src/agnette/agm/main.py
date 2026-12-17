"""The ``agm`` executable's entry point."""

from __future__ import annotations


def main() -> None:
    """Run the CLI, its dataclasses served from the compiled-code cache."""
    from agnette.core.dataclass_code import install_code_cache

    install_code_cache()
    from agnette.agm.cli import main as cli_main

    cli_main()
