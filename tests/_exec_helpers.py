"""Shared ``agm exec`` test helpers: argument builders and an isolated home config."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from agnette.agm.cli_support.exec_args import ExecArgs
from tests._engine_flags import ENGINE_SETTING_ARGS, engine_flag_tokens, exec_args_with


def exec_file_args(
    agl_file: Path, *, argument_tokens: list[str] | None = None, trace_file: str | None = None
) -> ExecArgs:
    """Build ExecArgs for *agl_file* with all optional flags defaulted."""
    return ExecArgs(
        file=str(agl_file),
        argument_tokens=[*engine_flag_tokens(trace_file=trace_file), *(argument_tokens or [])],
    )


def exec_args_no_trace(agl_file: Path, **overrides: object) -> ExecArgs:
    """Build ``ExecArgs`` with trace logging disabled."""
    engine = {name: overrides.pop(name) for name in list(overrides) if name in ENGINE_SETTING_ARGS}
    return exec_args_with(replace(exec_file_args(agl_file), **overrides), no_trace=True, **engine)


def use_home(monkeypatch: pytest.MonkeyPatch, home: Path, cwd: Path) -> None:
    """Run commands from *cwd* with *home* as the user's home directory."""
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)


def write_home_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: str) -> Path:
    """Make ``tmp_path/home`` the home, holding a ``config.toml`` of *contents*; return it."""
    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text(contents)
    use_home(monkeypatch, home, tmp_path)
    return home


def put_replying_agent_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str) -> str:
    """Put an executable that prints *reply* on ``PATH``; return the AgL agent value running it."""
    agent = tmp_path / "bin" / "probe-agent"
    agent.parent.mkdir()
    agent.write_text(f"#!/bin/sh\necho {reply}\n")
    agent.chmod(0o755)
    monkeypatch.setenv("PATH", f"{agent.parent}{os.pathsep}{os.environ['PATH']}")
    return f'AgentCommand("{agent.name}")'


#: A type whose own ``Parse`` records where each text came from.
ORIGIN_TAG = """\
import std/value::ParseOrigin

record Tag
  text: text

instance Parse[Tag]
  def parse(source, origin) =
    case origin of
      | ParseOrigin::Argument => Tag("argument " ++ source)
      | ParseOrigin::Environment => Tag("environment " ++ source)
      | ParseOrigin::Config(dir) => Tag("config " ++ source ++ " in " ++ dir)
      | ParseOrigin::Program => Tag("program " ++ source)

def show-tag(tag: Option[Tag]) -> text =
  case tag of
    | Some(value) => value.text
    | None => "no tag"

"""
