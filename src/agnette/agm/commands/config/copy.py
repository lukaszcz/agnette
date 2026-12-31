"""agm config copy."""

from __future__ import annotations

import sys
from pathlib import Path

from agnette.agm.cli_support.args import ConfigCopyArgs
from agnette.agm.project.layout import copy_config
from agnette.core.path import display_path


def run(args: ConfigCopyArgs) -> None:
    target = Path(args.dirname)
    if not target.is_dir():
        print(f"error: {display_path(target)} is not an existing directory", file=sys.stderr)
        raise SystemExit(1)
    copy_config(target=target)
