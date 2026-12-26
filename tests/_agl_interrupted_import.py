"""A REPL import that Ctrl-C interrupts while a module's configured parameter is read."""

from __future__ import annotations

from pathlib import Path

from agnette.agl.repl import ReplSession
from tests._agl_helpers import declared_value, repl_session_with_root

#: Declares, in a module that imports ``slow``, the parameter whose first reading is interrupted.
SLOW_PARAMETER = '@param let pending: slow::Slow = slow::Slow("default")\n'

_SLOW = """\
record Slow
  source: text
extern def delay(source: text) -> Slow
instance Parse[Slow]
  def parse(source, origin) = delay(source)
"""


def session_after_interrupted_import(root: Path, entry: str) -> ReplSession:
    """Open a session over *root* and interrupt *entry*, which imports a :data:`SLOW_PARAMETER`."""
    interrupting = root / "interrupting"
    interrupting.touch()
    (root / "slow.agl").write_text(_SLOW)
    (root / "slow.py").write_text(
        "from pathlib import Path\n"
        "from agl import Slow\n\n"
        "def delay(source):\n"
        f"    interrupting = Path({str(interrupting)!r})\n"
        "    if interrupting.exists():\n"
        "        interrupting.unlink()\n"
        "        raise KeyboardInterrupt\n"
        "    return Slow(source=source)\n"
    )
    session = repl_session_with_root(
        root,
        param_seed_resolver=lambda params, _loaded: {
            param.key: declared_value("configured") for param in params if param.name == "pending"
        },
    )
    assert session.open() == ()
    interrupted = session.eval_entry(entry)
    assert not interrupted.ok
    assert not interrupting.exists(), interrupted.diagnostics
    return session
