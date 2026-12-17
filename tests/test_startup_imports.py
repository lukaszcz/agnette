"""Cold-start import budget: what a trivial ``agm`` run must not import.

Every ``agm`` invocation imports afresh in its own process, so a module a run
never uses is pure startup cost. Each of these is loaded only by the work that
needs it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

# Third-party modules a run imports only for the work that needs them: schema
# validation, format-preserving TOML edits, and Python requirement checks.
_DEFERRED = ("jsonschema", "tomlkit", "packaging")

_RUN = """\
import sys
sys.argv = ["agm", *sys.argv[1:]]
from agnette.agm.cli import main
try:
    main()
except SystemExit as exit:
    assert not exit.code, exit.code
deferred = {deferred!r}
loaded = sorted(name for name in sys.modules if name.split(".")[0] in deferred)
assert not loaded, loaded
"""


@pytest.mark.parametrize("command", [["exec", "-c", 'print "Hello"'], ["--version"]])
def test_a_trivial_run_imports_no_deferred_module(
    tmp_path: Path, env: dict[str, str], command: list[str]
) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _RUN.format(deferred=_DEFERRED), *command],
        cwd=tmp_path,
        env={**env, "XDG_CACHE_HOME": str(tmp_path / "cache")},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
