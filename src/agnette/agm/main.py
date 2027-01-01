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

    The CLI's dataclasses get their methods at first use, from the compiled-code cache.
    """
    from agnette.core.std_streams import open_closed_standard_streams

    open_closed_standard_streams()
    from agnette.agm import help_cache

    if not completing():
        page = help_cache.answer(sys.argv[1:])
        if page is not None:
            print(page, end="")
            raise SystemExit(0)
    from agnette.core.deferred_modules import RARELY_USED, defer_modules

    defer_modules(RARELY_USED)
    from agnette.core.dataclass_code import install_code_cache
    from agnette.core.heap import defer_collection
    from agnette.core.lazy_dataclasses import install_lazy_methods

    defer_collection()
    install_code_cache()
    install_lazy_methods()
    try:
        from agnette.agm.cli_errors import error_boundary
        from agnette.agm.registered_commands import run_registered_command

        with error_boundary():
            if not completing() and run_registered_command(sys.argv[1:]):
                raise SystemExit(0)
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
