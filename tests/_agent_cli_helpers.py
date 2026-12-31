"""Fake agent CLIs on ``PATH`` for agent session tests, and a backend opener."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

import pytest

from agnette.agent.session.cli_adapters import open_cli_session
from agnette.agent.session.protocol import SessionOpenRequest
from agnette.agent.spec import AgentSpec, PermissionMode, SessionTransport
from agnette.sandbox.prepare import SandboxContext
from agnette.sandbox.request import SandboxLimits
from tests._agl_helpers import unavailable_sandbox_context, write_transparent_sandbox_shims
from tests._timeouts import OUTLIVES_DEADLOCK

# Variables a shell adds to its own environment.
_SHELL_VARIABLES = frozenset({"PWD", "OLDPWD", "SHLVL", "_"})

_TOOLS = ("bash", "cat", "env", "sh", "sleep", "touch")

_AGENT_CLI = """\
#!/bin/sh
read -r run < '{log}/next'
echo $((run + 1)) > '{log}/next'
'{bin}/env' -0 > '{log}/'$run.env
printf '%s\\0' "${{0##*/}}" "$@" > '{log}/'$run.argv
if [ -t 0 ]; then
  : > '{log}/'$run.terminal
else
  '{bin}/cat' > '{log}/'$run.stdin
fi
for argument; do
  case "$argument" in
    @*) file=${{argument#@}} ;;
    --*=*) file=${{argument#*=}} ;;
    *) file=$argument ;;
  esac
  case "$file" in *.md) '{bin}/cat' "$file" > '{log}/'$run.prompt ;; esac
done
if [ ! -f '{log}/'$run.stdout ]; then
  echo "unscripted agent run" >&2
  exit 99
fi
'{bin}/cat' '{log}/'$run.stderr >&2
'{bin}/cat' '{log}/'$run.stdout
read -r returncode < '{log}/'$run.returncode
[ "$returncode" = hang ] && exec '{bin}/sleep' {hang}
exit "$returncode"
"""


@dataclass(frozen=True)
class AgentOutput:
    """What one run of a fake agent CLI prints, and its exit status; ``None`` hangs instead."""

    stdout: str | bytes = "answer"
    returncode: int | None = 0
    stderr: str | bytes = ""


@dataclass(frozen=True)
class AgentRun:
    """One run of a fake agent CLI, as the process itself saw it.

    *stdin* is empty when nothing was piped in; *prompt* is the text of the attached prompt
    file, and *terminal* tells whether stdin was a terminal.
    """

    argv: list[str]
    stdin: str
    prompt: str | None
    env: dict[str, str]
    terminal: bool


class FakeAgentCli:
    """Agent executables that play *outputs*, one per run in order, and record each run.

    They and a few shell tools are all that is on ``PATH``. A run past the last output fails.
    With *installed* false no agent can start until :meth:`install` is called.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        directory: Path,
        outputs: Sequence[AgentOutput],
        *,
        installed: bool = True,
    ) -> None:
        self.bin = directory / "agent-bin"
        self.bin.mkdir()
        self._log = directory / "agent-runs"
        self._log.mkdir()
        (self._log / "next").write_text("0\n")
        for index, output in enumerate(outputs):
            for name in ("stdout", "stderr"):
                text = getattr(output, name)
                (self._log / f"{index}.{name}").write_bytes(
                    text if isinstance(text, bytes) else text.encode()
                )
            status = "hang" if output.returncode is None else output.returncode
            (self._log / f"{index}.returncode").write_text(f"{status}\n")
        for tool in _TOOLS:
            (self.bin / tool).symlink_to(cast(str, shutil.which(tool)))
        monkeypatch.setenv("PATH", str(self.bin))
        if installed:
            self.install()

    @property
    def env(self) -> dict[str, str]:
        """The least environment in which the agents are found."""
        return {"PATH": os.environ["PATH"]}

    def install(self) -> None:
        script = _AGENT_CLI.format(bin=self.bin, log=self._log, hang=OUTLIVES_DEADLOCK)
        for name in ("claude", "codex", "pi", "runner"):
            executable = self.bin / name
            executable.write_text(script)
            executable.chmod(0o755)

    def install_sandbox(self) -> None:
        """Put pass-through ``systemd-run`` and ``srt`` beside the agents."""
        write_transparent_sandbox_shims(self.bin, log_dir=self._log)

    @property
    def sandbox_settings(self) -> list[Path]:
        """The settings file of each run inside the sandbox, in order."""
        return [Path(value) for value in self._sandbox_options("--settings")]

    @property
    def sandbox_scope(self) -> str:
        """The systemd scope of the only run inside the sandbox."""
        [scope] = self._sandbox_options("--unit")
        return scope

    def _sandbox_options(self, option: str) -> list[str]:
        words = (self._log / "systemd-run").read_text().splitlines()
        return [value for name, value in pairwise(words) if name == option]

    @property
    def calls(self) -> list[AgentRun]:
        return [self._run(index) for index in range(int((self._log / "next").read_text()))]

    def _run(self, index: int) -> AgentRun:
        def recorded(name: str) -> str | None:
            path = self._log / f"{index}.{name}"
            return path.read_text() if path.exists() else None

        variables = (entry.partition("=") for entry in (recorded("env") or "").split("\0") if entry)
        return AgentRun(
            argv=(recorded("argv") or "").split("\0")[:-1],
            stdin=recorded("stdin") or "",
            prompt=recorded("prompt"),
            env={name: value for name, _, value in variables if name not in _SHELL_VARIABLES},
            terminal=recorded("terminal") is not None,
        )


def open_cli_backend(
    agent: AgentSpec,
    *,
    name: str = "",
    single_prompt: bool = False,
    permission_mode: PermissionMode = PermissionMode.NONE,
    sandbox: SandboxLimits | None = None,
    env: dict[str, str] | None = None,
    get_sandbox_context: Callable[[], SandboxContext] = unavailable_sandbox_context,
    idle_timeout: float | None = None,
) -> Any:
    """Open a session backend; *env* defaults to just the current ``PATH``."""
    return open_cli_session(
        SessionOpenRequest(
            agent=agent,
            transport=SessionTransport.CLI,
            name=name,
            single_prompt=single_prompt,
            permission_mode=permission_mode,
            sandbox=sandbox,
            env={"PATH": os.environ["PATH"]} if env is None else env,
        ),
        idle_timeout=idle_timeout,
        get_sandbox_context=get_sandbox_context,
    )
