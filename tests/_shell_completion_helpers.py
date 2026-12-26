"""Drive the installed completion scripts in real interactive shells on a pseudo-terminal."""

from __future__ import annotations

import json
import os
import select
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import TracebackType

import pytest
import typer
from typer._completion_shared import get_completion_script
from typer.main import get_command

from agnette.agm.cli_dispatch import RegisteredCommandGroup
from agnette.agm.shell_completion import install_script
from tests._completion_helpers import AGM_WITH_AN_AMPLE_LIMIT
from tests._timeouts import DEADLOCK_TIMEOUT

SHELLS = tuple(
    pytest.param(name, marks=pytest.mark.skipif(shutil.which(name) is None, reason=f"no {name}"))
    for name in ("bash", "zsh")
)

# The body of an ``agm`` executable offering given candidates, in place of AgM itself.
OFFERING_AGM = "from tests._shell_completion_helpers import offering_main\noffering_main()\n"
_ITEMS_VARIABLE = "COMPLETION_TEST_ITEMS"

_PROMPT = "ready> "
_BASH_RC = """\
source {script}
PS1='{prompt}'
_dump() {{ printf %s "$READLINE_LINE" > {out}.part; mv {out}.part {out}; READLINE_LINE=; }}
bind -x '"\\C-x\\C-b": _dump'
bind 'set enable-bracketed-paste off'
"""

_ZSH_RC = """\
PS1='{prompt}'
# Without history expansion, zsh spells ``!`` as ``words`` reads it.
unsetopt banghist beep prompt_cr prompt_sp
autoload -Uz compinit && compinit -u -d {out}.dump
source {script}
_dump() {{ print -rn -- "$BUFFER" > {out}.part; mv {out}.part {out}; BUFFER= }}
zle -N _dump
bindkey '^X^B' _dump
"""


def offering(items: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Return the environment under which :func:`offering_main` offers *items*."""
    return {_ITEMS_VARIABLE: json.dumps(items)}


def offering_main() -> None:
    """Run an ``agm`` whose ``go`` argument offers the given (candidate, help) pairs."""
    app = typer.Typer(cls=RegisteredCommandGroup)

    def offered() -> list[tuple[str, str]]:
        return [(value, text) for value, text in json.loads(os.environ[_ITEMS_VARIABLE])]

    @app.callback()
    def root() -> None:
        pass

    @app.command()
    def go(word: str = typer.Argument("", autocompletion=offered)) -> None:
        del word

    get_command(app).main(prog_name="agm")


def shell_setup(
    shell: str, home: Path, env: Mapping[str, str], program: str = AGM_WITH_AN_AMPLE_LIMIT
) -> tuple[Path, dict[str, str]]:
    """Install the completion script and its test executable for a shell."""
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    agm = bin_dir / "agm"
    agm.write_text(f"#!{sys.executable}\n{program}", encoding="utf-8")
    agm.chmod(0o755)
    script = home / f"agm.{shell}"
    install_script()
    script.write_text(
        get_completion_script(prog_name="agm", complete_var="_AGM_COMPLETE", shell=shell),
        encoding="utf-8",
    )
    return script, {
        **env,
        "PATH": os.pathsep.join([str(bin_dir), env.get("PATH", os.defpath)]),
        "PYTHONPATH": str(Path(__file__).parents[1]),
    }


class CompletionShell:
    """An interactive *shell* completing ``agm`` in *cwd* with Typer's installed script.

    The shell's startup files live under *root*; *program* is the ``agm`` it runs.
    """

    def __init__(
        self,
        shell: str,
        root: Path,
        cwd: Path,
        env: Mapping[str, str],
        program: str = AGM_WITH_AN_AMPLE_LIMIT,
    ) -> None:
        self.shell = shell
        self.cwd = cwd
        executable = shutil.which(shell)
        assert executable is not None
        home = root / "shell-home"
        script, env = shell_setup(shell, home, env, program)
        self._out = home / "line"
        template = _BASH_RC if shell == "bash" else _ZSH_RC
        rc = home / (".bashrc" if shell == "bash" else ".zshrc")
        rc.write_text(
            template.format(
                script=shlex.quote(str(script)),
                out=shlex.quote(str(self._out)),
                prompt=_PROMPT,
            ),
            encoding="utf-8",
        )
        self.env = {
            **env,
            "ZDOTDIR": str(home),
            "INPUTRC": os.devnull,
            "TERM": "dumb",
            "LC_ALL": "C.UTF-8",
        }
        argv = (
            [executable, "--noprofile", "--rcfile", str(rc), "-i"]
            if shell == "bash"
            else [executable, "-d", "-i"]
        )
        self._terminal, child = os.openpty()
        self._process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=self.env,
            stdin=child,
            stdout=child,
            stderr=child,
            start_new_session=True,
        )
        os.close(child)
        self.output = b""
        self._await(lambda: _PROMPT.encode() in self.output)

    def __enter__(self) -> CompletionShell:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._process.kill()
        self._process.wait()
        os.close(self._terminal)

    def _await(self, done: Callable[[], bool]) -> None:
        """Read the terminal until *done*, then until nothing is pending."""
        deadline = time.monotonic() + DEADLOCK_TIMEOUT
        finished = False
        while True:
            # Asked before the read, so a finished wait still reads what preceded it.
            finished = finished or done()
            if select.select([self._terminal], [], [], 0 if finished else 0.01)[0]:
                self.output += os.read(self._terminal, 65536)
            elif finished:
                return
            assert time.monotonic() < deadline, self.output.decode(errors="replace")
            assert self._process.poll() is None, self.output.decode(errors="replace")

    def tab(self, line: str, tabs: int = 1, suffix: str = "") -> str:
        """Type *line* and *suffix*, complete between them, and return the command line."""
        self.output = b""
        self._out.unlink(missing_ok=True)
        os.write(
            self._terminal,
            (line + suffix + "\x02" * len(suffix) + "\t" * tabs + "\x18\x02").encode(),
        )
        self._await(self._out.exists)
        return self._out.read_text(encoding="utf-8")

    def words(self, line: str) -> list[str]:
        """Return the words the shell reads from *line*, run in the completion directory."""
        result = subprocess.run(
            [self.shell, "-c", f"printf '%s\\0' {line}"],
            cwd=self.cwd,
            env=self.env,
            capture_output=True,
            check=True,
        )
        return result.stdout.decode().split("\0")[:-1]
