"""The ``agm`` executable's entry point."""

from __future__ import annotations

import gc


def main() -> None:
    """Run the CLI, its dataclasses served from the compiled-code cache."""
    from agnette.core.std_streams import open_closed_standard_streams

    open_closed_standard_streams()
    from agnette.core.dataclass_code import install_code_cache
    from agnette.core.heap import defer_collection

    defer_collection()
    install_code_cache()
    from agnette.agm.cli import main as cli_main

    try:
        cli_main()
    finally:
        # Interpreter teardown otherwise scans the whole heap for cycles, a third of a
        # short run; exit never promised to finalize objects left in cycles.
        gc.freeze()
