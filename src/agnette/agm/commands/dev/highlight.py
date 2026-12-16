"""Export portable AgL highlighting definitions."""

import sys
from pathlib import Path

from agnette.agl.highlight.targets import TARGETS
from agnette.agm.cli_support.args import DevHighlightArgs
from agnette.core import fs
from agnette.core.path import display_path


def run(args: DevHighlightArgs) -> None:
    """Generate a target on demand and write it to stdout or a UTF-8 file.

    An unwritable output path exits 1.
    """
    from agnette.agl.highlight.agl_grammar import AGL_GRAMMAR

    rendered = TARGETS[args.target](AGL_GRAMMAR)
    if args.output is None:
        sys.stdout.write(rendered)
    else:
        output = Path(args.output)
        try:
            fs.mkdir(output.parent)
            fs.write_text(output, rendered)
        except OSError as exc:
            detail = exc.strerror or exc
            print(f"error: cannot write {display_path(output)}: {detail}", file=sys.stderr)
            raise SystemExit(1) from exc
