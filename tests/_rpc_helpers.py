"""A scripted Pi RPC child for persistent-session tests."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import cast

import pytest

from agnette.agent.session.protocol import BackendSettings
from agnette.agent.session.rpc import PiRpcSessionBackend
from agnette.agent.spec import AgentPi
from tests._agl_helpers import unavailable_sandbox_context
from tests._proc_helpers import wait_for_path, wait_until
from tests._sandbox_helpers import MINIMAL_SETTINGS_JSON

# Without ``--mode`` the stub is Pi's terminal UI: the ``chat`` entry of its script gives the exit
# ``status`` and the script that replaces it ``then``. In RPC mode it plays the script's actions.
# Actions are looked up as ``<command>@<session>`` first, then ``<command>``; the session
# is ``root`` for a fresh process, the resumed id, or ``child`` once a clone succeeded.
_STUB = r"""#!{python}
import fcntl, json, os, sys, time
from pathlib import Path
root = Path(os.environ["PI_RPC_STUB_ROOT"])
settings = json.loads((root / "script.json").read_text())
actions = settings.get("actions", {})
argv = sys.argv[1:]
session = argv[argv.index("--session-id") + 1] if "--session-id" in argv else "root"
def record(name, value):
    with (root / name).open("a") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        out.write(json.dumps(value) + "\n")
        out.flush()
def running(pid):
    try: os.kill(pid, 0)
    except ProcessLookupError: return False
    return True
starts = root / "starts.jsonl"
earlier = starts.read_text().splitlines() if starts.exists() else []
record("starts.jsonl", {
    "pid": os.getpid(), "argv": argv, "session": session,
    "env": dict(os.environ), "cwd": os.getcwd(),
    "beside": [pid for pid in (json.loads(line)["pid"] for line in earlier) if running(pid)],
})
if "--mode" not in argv:
    chat = settings.get("chat", {})
    if "then" in chat:
        (root / "script.json").write_text(json.dumps(chat["then"]))
    sys.exit(chat.get("status", 0))
def expand(value, command):
    if isinstance(value, str):
        return value.replace("$id", command["id"]).replace(
            "$command", command["type"]
        )
    if isinstance(value, list): return [expand(item, command) for item in value]
    if isinstance(value, dict): return {key: expand(item, command) for key, item in value.items()}
    return value
def response(command):
    result = {"id": command["id"], "type": "response", "command": command["type"], "success": True}
    if command["type"] == "get_state":
        result["data"] = {"sessionId": session, "isStreaming": False}
    if command["type"] == "new_session": result["data"] = {"cancelled": False}
    if command["type"] == "clone": result["data"] = {"cancelled": False}
    if command["type"] == "get_session_stats":
        result["data"] = settings.get("stats") or {
            "tokens": {"input": 11, "output": 7},
            "cost": 0.125,
            "contextUsage": {"percent": 3.5},
        }
    return result
def emit(event):
    if "raw" in event:
        sys.stdout.buffer.write(event["raw"].encode("utf-8", "surrogateescape") + b"\n")
    else:
        sys.stdout.buffer.write(json.dumps(event, allow_nan=True).encode() + b"\n")
    sys.stdout.buffer.flush()
for line in sys.stdin.buffer:
    command = json.loads(line)
    record("commands.jsonl", command)
    action = actions.get(command["type"] + "@" + session, actions.get(command["type"]))
    if action == "wait":
        (root / ("waiting-" + command["type"])).touch()
        while not (root / ("release-" + command["type"])).exists(): time.sleep(.01)
    elif action == "exit":
        sys.exit(0)
    events = action if isinstance(action, list) else None
    if events is None:
        if command["type"] == "prompt":
            events = [
                response(command),
                {"type": "message_update", "assistantMessageEvent": {
                    "type": "text_delta", "delta": "answer",
                }},
                {"type": "agent_settled"},
            ]
        else:
            events = [response(command)]
    for event in expand(events, command):
        if "stderr" in event:
            sys.stderr.write(event["stderr"])
            sys.stderr.flush()
            time.sleep(.02)
            continue
        if "gate" in event:
            (root / ("waiting-" + event["gate"])).touch()
            while not (root / ("release-" + event["gate"])).exists(): time.sleep(.01)
            continue
        if event == {"exit": True}: sys.exit(0)
        if event == {"close_stdin": True}:
            # Every later command write fails: the reader is gone.
            os.close(0)
            continue
        if event == {"close_stdout": True}:
            os.close(1)
            continue
        emit(event)
        if (
            command["type"] == "clone"
            and event.get("type") == "response"
            and event.get("success") is True
            and event.get("data", {}).get("cancelled") is False
        ):
            session = "child"
"""


class RpcStub:
    """A small stateful JSONL Pi child controlled through files in one tmp directory."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        actions: dict[str, object] | None = None,
        *,
        stats: dict[str, object] | None = None,
    ) -> None:
        self.root = tmp_path / "rpc"
        self.root.mkdir()
        self.script(actions, stats=stats)
        pi = self.root / "pi"
        pi.write_text(_STUB.replace("{python}", sys.executable))
        pi.chmod(0o755)
        monkeypatch.setenv("PI_RPC_STUB_ROOT", str(self.root))
        monkeypatch.setenv("PATH", f"{self.root}{os.pathsep}{os.environ['PATH']}")

    def script(
        self,
        actions: dict[str, object] | None,
        *,
        stats: dict[str, object] | None = None,
        chat: dict[str, object] | None = None,
    ) -> None:
        """Script every Pi process started from now on; running ones keep their script."""
        script_actions = dict[str, object]() if actions is None else actions
        script: dict[str, object] = {"actions": script_actions, "stats": stats}
        if chat is not None:
            script["chat"] = chat
        (self.root / "script.json").write_text(json.dumps(script))

    def records(self, name: str) -> list[dict[str, object]]:
        path = self.root / name
        if not path.exists():
            return []
        with path.open() as source:
            # Read only after the stub has flushed its complete JSONL record.
            fcntl.flock(source, fcntl.LOCK_SH)
            return [
                cast(dict[str, object], json.loads(line)) for line in source.read().splitlines()
            ]

    def pids(self, count: int = 1) -> list[int]:
        """The pids of the Pi processes started, in start order, once at least *count* did."""
        return [cast(int, record["pid"]) for record in self.wait_for("starts.jsonl", count)]

    def wait_for(self, name: str, count: int = 1) -> list[dict[str, object]]:
        wait_until(lambda: len(self.records(name)) >= count, f"the stub wrote {count} {name}")
        return self.records(name)

    def wait_for_file(self, name: str) -> None:
        wait_for_path(self.root / name)

    def release(self, command: str) -> None:
        (self.root / f"release-{command}").touch()

    def only_on_path(self) -> dict[str, str]:
        """The process environment with only the stub on ``PATH``: no other ``pi`` is found."""
        return {**os.environ, "PATH": str(self.root)}

    def disable(self) -> None:
        """Make the stub ``pi`` non-executable, so a later start on :meth:`only_on_path` fails."""
        (self.root / "pi").chmod(0o644)


def open_backend(
    *, timeout: float | None = None, env: dict[str, str] | None = None
) -> PiRpcSessionBackend:
    """Open a session on the stub; *env* (default: the process's) is fixed for its lifetime."""
    return PiRpcSessionBackend.open(
        AgentPi("provider", "model", "high"),
        BackendSettings(
            idle_timeout=timeout,
            get_sandbox_context=unavailable_sandbox_context,
            env=dict(os.environ) if env is None else env,
        ),
        name="named",
    )


def option_value(argv: object, option: str) -> str | None:
    """Return the value *option* carries in *argv*, or ``None`` when absent."""
    assert isinstance(argv, list)
    if option not in argv:
        return None
    return str(argv[argv.index(option) + 1])


def command_types(stub: RpcStub) -> list[str]:
    return [str(record["type"]) for record in stub.records("commands.jsonl")]


def assert_exited(pid: int) -> None:
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def assert_alive(pid: int) -> None:
    os.kill(pid, 0)


def merged_settings_tempdir(home: Path, config_cwd: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make sandbox preparation write a merged settings file into a fresh, returned directory.

    Two settings candidates (*home*'s and *config_cwd*'s) are merged into a temporary file,
    which the prepared command must remove once released.
    """
    for directory in (home / ".agm" / "sandbox", config_cwd / ".sandbox"):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "default.json").write_text(MINIMAL_SETTINGS_JSON, encoding="utf-8")
    temp = home.parent / "settings-tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    return temp
