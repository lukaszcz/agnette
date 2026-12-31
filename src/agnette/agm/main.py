"""The ``agm`` executable's entry point."""

from __future__ import annotations

import gc
import os
import sys


def completing() -> bool:
    """Whether this run answers a shell asking for completions."""
    return "_AGM_COMPLETE" in os.environ


def main() -> None:
    """Run the CLI, unless the command line asks for a help page kept by an earlier run.

    The CLI's dataclasses are served from the compiled-code cache.
    """
    from agnette.core.std_streams import open_closed_standard_streams

    open_closed_standard_streams()
    from agnette.agm import help_cache

    if not completing():
        page = help_cache.answer(sys.argv[1:])
        if page is not None:
            print(page, end="")
            raise SystemExit(0)
    from agnette.core.dataclass_code import install_code_cache
    from agnette.core.heap import defer_collection

    defer_collection()
    install_code_cache()
    try:
        from agnette.agm.cli import main as cli_main

        cli_main()
    except KeyboardInterrupt:
        if not completing():
            raise
        # The shell's prompt is waiting: nothing is printed.
        raise SystemExit(130) from None
    finally:
        help_cache.finish()
        # Interpreter teardown otherwise scans the whole heap for cycles, a third of a
        # short run; exit never promised to finalize objects left in cycles.
        gc.freeze()
