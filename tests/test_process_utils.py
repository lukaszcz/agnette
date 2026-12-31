"""Comprehensive tests for agnette.core.process utilities."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, cast

import pytest

from agnette.core import dry_run
from agnette.core.process import (
    CapturedOutput,
    capture_or_exit,
    end_subprocesses_by,
    exit_for_command_failure,
    foreground_or_exit,
    kill_group,
    kill_process_group,
    require_capture,
    require_success,
    run_capture,
    run_capture_result,
    run_foreground,
    run_subprocess,
    spawn_error_message,
    stop_process,
    terminate_process,
    terminating_signals_exit,
    terminating_signals_raise_interrupt,
)
from tests._proc_helpers import (
    SLEEP_UNTIL_SIGNALLED_SNIPPET,
    process_alive,
    signal_when_sleeping_script,
    wait_for_path,
    wait_until,
    wait_until_dead,
)
from tests._timeouts import DEADLOCK_TIMEOUT, OUTLIVES_DEADLOCK

# ---------------------------------------------------------------------------
# exit_for_command_failure / spawn_error_message
# ---------------------------------------------------------------------------


class TestExitForCommandFailure:
    def test_forwards_output_then_names_the_command_and_its_status(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            exit_for_command_failure(
                ["git", "fetch", "a b"], 3, cwd=tmp_path, stdout="out\n", stderr="err\n"
            )
        assert exc_info.value.code == 3
        captured = capsys.readouterr()
        assert captured.out == "out\n"
        tool_output, _, report = captured.err.partition("\n")
        assert tool_output == "err"
        assert "git fetch 'a b'" in report
        assert str(tmp_path) in report

    def test_reports_a_signal_rather_than_a_negative_status(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            exit_for_command_failure(["sleep", "9"], -15)
        err = capsys.readouterr().err
        assert "15" in err
        assert "-15" not in err


class TestSpawnErrorMessage:
    @pytest.mark.parametrize(
        "error",
        [
            FileNotFoundError(2, "No such file or directory", "tmux"),
            FileNotFoundError(2, "No such file or directory"),
        ],
    )
    def test_an_absent_bare_program_is_named_without_the_os_reason(
        self, error: FileNotFoundError
    ) -> None:
        message = spawn_error_message(["tmux", "ls"], error)
        assert message.startswith("tmux ")
        assert "No such file" not in message
        assert "[Errno" not in message

    def test_a_program_path_keeps_the_os_reason_without_repeating_the_path(self) -> None:
        message = spawn_error_message(
            ["./tool"], PermissionError(13, "Permission denied", "./tool")
        )
        assert message.count("./tool") == 1
        assert message.endswith("Permission denied")

    def test_a_failing_working_directory_is_named(self, tmp_path: Path) -> None:
        missing = tmp_path / "gone"
        with pytest.raises(FileNotFoundError) as raised:
            run_capture([sys.executable, "-c", "pass"], cwd=missing)
        message = spawn_error_message([sys.executable], raised.value)
        assert str(missing) in message
        assert "not installed" not in message


class TestCommandsThatCannotStart:
    """A CLI helper reports an absent program instead of raising."""

    @pytest.mark.parametrize("run", [capture_or_exit, foreground_or_exit, require_success])
    def test_absent_program_exits_with_one_error_line(
        self, run: Callable[[list[str]], object], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            run(["agm-test-no-such-program"])
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert err.startswith("error: agm-test-no-such-program")
        assert err.count("\n") == 1

    def test_require_capture_reports_an_absent_program(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            require_capture(["agm-test-no-such-program"])
        assert exc_info.value.code == 1
        assert "agm-test-no-such-program" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# terminate_process
# ---------------------------------------------------------------------------


class TestTerminateProcess:
    def test_terminates_running_process(self) -> None:
        proc = subprocess.Popen(
            ["sleep", "30"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert proc.poll() is None
            terminate_process(proc)
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_is_noop_for_already_exited_process(self) -> None:
        proc = subprocess.Popen(
            ["true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc.wait()
        assert proc.poll() is not None
        # Should not raise
        terminate_process(proc)

    def test_handles_process_that_exits_quickly_after_sigterm(self) -> None:
        # A process that responds quickly to SIGTERM
        sigterm_script = (
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, lambda *a: exit(0))\n" + SLEEP_UNTIL_SIGNALLED_SNIPPET
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", sigterm_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert proc.poll() is None
            terminate_process(proc)
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_kills_process_that_ignores_sigterm(self) -> None:
        # Simulate a process that ignores SIGTERM by having wait always time out.
        class FakeProcess:
            _killed = False

            def poll(self) -> int | None:
                return -9 if self._killed else None

            def terminate(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None:
                    raise subprocess.TimeoutExpired([], timeout)
                return -9

            def kill(self) -> None:
                self._killed = True

        fake = FakeProcess()
        terminate_process(cast(subprocess.Popen[bytes], fake))
        assert fake._killed

    def test_an_interrupted_wait_kills_and_reaps_the_process(self) -> None:
        interrupt = KeyboardInterrupt()

        class FakeProcess:
            killed = False
            reaped = False

            def poll(self) -> int | None:
                return None

            def terminate(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None:
                    raise interrupt
                assert self.killed
                self.reaped = True
                return -signal.SIGKILL

            def kill(self) -> None:
                self.killed = True

        fake = FakeProcess()
        with pytest.raises(KeyboardInterrupt) as raised:
            terminate_process(cast(subprocess.Popen[bytes], fake))
        assert raised.value is interrupt
        assert fake.reaped

    def test_handles_process_lookup_error_on_terminate(self) -> None:
        class FakeProcess:
            def poll(self) -> int | None:
                return None

            def terminate(self) -> None:
                raise ProcessLookupError

        terminate_process(cast(subprocess.Popen[bytes], FakeProcess()))

    def test_handles_process_lookup_error_on_kill(self) -> None:
        class FakeProcess:
            def poll(self) -> int | None:
                return None

            def terminate(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None:
                    raise subprocess.TimeoutExpired([], timeout)
                return -9

            def kill(self) -> None:
                raise ProcessLookupError

        terminate_process(cast(subprocess.Popen[bytes], FakeProcess()))


# ---------------------------------------------------------------------------
# kill_process_group
# ---------------------------------------------------------------------------


def test_kill_group_signals_a_group_by_id_and_reports_whether_it_existed() -> None:
    proc = subprocess.Popen(["sleep", str(OUTLIVES_DEADLOCK)], start_new_session=True)
    assert kill_group(proc.pid)
    proc.wait(timeout=DEADLOCK_TIMEOUT)
    assert not kill_group(proc.pid)


class TestKillProcessGroup:
    def test_kills_process_group_of_running_process(self) -> None:
        proc = subprocess.Popen(
            ["sleep", "30"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            assert proc.poll() is None
            kill_process_group(proc)
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_is_noop_for_already_exited_process(self) -> None:
        proc = subprocess.Popen(
            ["true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc.wait()
        assert proc.poll() is not None
        # Should not raise
        kill_process_group(proc)

    def test_handles_process_lookup_error_on_killpg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class FakeProcess:
            pid = 99999

            def poll(self) -> int | None:
                return None

        def fake_killpg(pgid: int, sig: signal.Signals) -> None:
            raise ProcessLookupError

        monkeypatch.setattr(os, "killpg", fake_killpg)
        kill_process_group(cast(subprocess.Popen[bytes], FakeProcess()))

    def test_sends_sigkill_when_process_survives_sigterm(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        signals_sent: list[signal.Signals] = []

        class FakeProcess:
            pid = 99999

            def poll(self) -> int | None:
                return None

            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None and signal.SIGTERM in signals_sent:
                    raise subprocess.TimeoutExpired([], timeout)
                return -9

        def fake_killpg(pgid: int, sig: signal.Signals) -> None:
            signals_sent.append(sig)

        monkeypatch.setattr(os, "killpg", fake_killpg)
        kill_process_group(cast(subprocess.Popen[bytes], FakeProcess()))

        assert signal.SIGTERM in signals_sent
        assert signal.SIGKILL in signals_sent

    @pytest.mark.parametrize("when", ["sigterm", "wait"])
    def test_interrupted_teardown_kills_the_group_and_reaps_the_child(
        self, monkeypatch: pytest.MonkeyPatch, when: str
    ) -> None:
        signals_sent: list[signal.Signals] = []
        interrupt = KeyboardInterrupt()

        class FakeProcess:
            pid = 99999
            reaped = False

            def poll(self) -> int | None:
                return None

            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None:
                    assert when == "wait"
                    raise interrupt
                assert signals_sent[-1] == signal.SIGKILL
                self.reaped = True
                return -signal.SIGKILL

        def killpg(pgid: int, sig: signal.Signals) -> None:
            signals_sent.append(sig)
            if sig == signal.SIGTERM and when == "sigterm":
                raise interrupt

        monkeypatch.setattr(os, "killpg", killpg)
        process = FakeProcess()
        with pytest.raises(KeyboardInterrupt) as raised:
            kill_process_group(cast(subprocess.Popen[bytes], process))

        assert raised.value is interrupt
        assert signals_sent == [signal.SIGTERM, signal.SIGKILL]
        assert process.reaped

    def test_handles_process_lookup_error_on_sigkill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        call_count = 0

        class FakeProcess:
            pid = 99999

            def poll(self) -> int | None:
                return None

            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None:
                    raise subprocess.TimeoutExpired([], timeout)
                return -9

        def fake_killpg(pgid: int, sig: signal.Signals) -> None:
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                raise ProcessLookupError

        monkeypatch.setattr(os, "killpg", fake_killpg)
        kill_process_group(cast(subprocess.Popen[bytes], FakeProcess()))

    def test_handles_vanished_group_after_process_already_exited(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A group that dies from the SIGTERM leaves nothing for the follow-up SIGKILL."""
        signals_sent: list[signal.Signals] = []

        class FakeProcess:
            pid = 99999

            def poll(self) -> int | None:
                return -15

        def fake_killpg(pgid: int, sig: signal.Signals) -> None:
            signals_sent.append(sig)
            if sig != signal.SIGTERM:
                raise ProcessLookupError

        monkeypatch.setattr(os, "killpg", fake_killpg)
        kill_process_group(cast(subprocess.Popen[bytes], FakeProcess()))

        assert signals_sent == [signal.SIGTERM, 0, signal.SIGKILL]

    def test_sends_sigkill_to_group_when_process_already_exited(self, tmp_path: Path) -> None:
        """When the main process has already exited, still kill orphaned group members."""
        child_pid_file = tmp_path / "child.pid"
        script = (
            f"#!/bin/bash\n(sleep {OUTLIVES_DEADLOCK}) &\n"
            f'printf "%s\\n" "$!" > "{child_pid_file}"\n'
        )
        script_file = tmp_path / "parent.sh"
        script_file.write_text(script)
        script_file.chmod(script_file.stat().st_mode | 0o111)

        proc = subprocess.Popen(
            [str(script_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        proc.wait()
        assert proc.poll() is not None

        # The parent shell exited, but the background sleep child is alive.
        child_pid = int(child_pid_file.read_text().strip())
        # The orphan sleeps far longer than the test, so it is alive by construction.
        assert process_alive(child_pid)

        try:
            kill_process_group(proc)

            wait_until_dead(child_pid)
        finally:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def test_sends_sigkill_to_group_after_prompt_exit(self, tmp_path: Path) -> None:
        """A straggler that survives SIGTERM is still reaped after the leader exits.

        The leader honours SIGTERM but takes a moment to go, so teardown follows
        the "process exited promptly" path; the straggler ignores SIGTERM
        outright, so only the follow-up SIGKILL can remove it.
        """
        child_pid_file = tmp_path / "child.pid"
        child_ready = tmp_path / "child.ready"
        leader_ready = tmp_path / "leader.ready"

        straggler_source = (
            "import os, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "open(sys.argv[1], 'w').close()\n"
            f"time.sleep({OUTLIVES_DEADLOCK})\n"
        )
        leader_source = (
            "import os, signal, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
            "while not os.path.exists(sys.argv[2]):\n"
            "    time.sleep(0.005)\n"
            "open(sys.argv[3], 'w').write(str(child.pid))\n"
            "signal.signal(signal.SIGTERM, lambda *_a: (time.sleep(0.05), os._exit(0)))\n"
            "open(sys.argv[4], 'w').close()\n" + SLEEP_UNTIL_SIGNALLED_SNIPPET
        )

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                leader_source,
                straggler_source,
                str(child_ready),
                str(child_pid_file),
                str(leader_ready),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        child_pid = -1
        try:
            # Once the leader is ready its SIGTERM handler is installed and the
            # straggler is already ignoring SIGTERM — no timing assumptions left.
            wait_for_path(leader_ready)
            child_pid = int(child_pid_file.read_text().strip())
            assert proc.poll() is None
            assert process_alive(child_pid)

            kill_process_group(proc)

            assert not process_alive(proc.pid)
            wait_until_dead(child_pid)
        finally:
            for pid in (child_pid, proc.pid):
                if pid > 0:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
            proc.wait()


# ---------------------------------------------------------------------------
# run_subprocess
# ---------------------------------------------------------------------------


class TestRunSubprocess:
    def test_returns_non_zero_returncode(self) -> None:
        result = run_subprocess([sys.executable, "-c", "raise SystemExit(7)"])
        assert result.returncode == 7

    def test_passes_custom_env_to_process(self) -> None:
        custom_env = os.environ.copy()
        custom_env["_AGM_SUBPROCESS_TEST"] = "42"
        result = run_subprocess(
            [
                sys.executable,
                "-c",
                "import os; raise SystemExit(os.environ.get('_AGM_SUBPROCESS_TEST') != '42')",
            ],
            env=custom_env,
        )
        assert result.returncode == 0


# ---------------------------------------------------------------------------
# run_foreground
# ---------------------------------------------------------------------------


class TestRunForeground:
    def test_returns_zero_for_successful_command(self) -> None:
        rc = run_foreground([sys.executable, "-c", "pass"])
        assert rc == 0

    def test_returns_non_zero_for_failing_command(self) -> None:
        rc = run_foreground([sys.executable, "-c", "raise SystemExit(5)"])
        assert rc == 5

    def test_passes_cwd(self, tmp_path: Path) -> None:
        # Use a real check: write a file from the subprocess using relative path
        rc = run_foreground(
            [sys.executable, "-c", "open('marker', 'w').close()"],
            cwd=tmp_path,
        )
        assert rc == 0
        assert (tmp_path / "marker").exists()


# ---------------------------------------------------------------------------
# run_capture
# ---------------------------------------------------------------------------


class TestRunCapture:
    def test_captures_stdout_and_stderr(self) -> None:
        rc, stdout, stderr = run_capture(
            [
                sys.executable,
                "-c",
                "import sys; print('hello'); print('world', file=sys.stderr)",
            ]
        )
        assert rc == 0
        assert stdout == "hello\n"
        assert stderr == "world\n"

    def test_returns_empty_strings_when_no_output(self) -> None:
        rc, stdout, stderr = run_capture([sys.executable, "-c", "pass"])
        assert rc == 0
        assert stdout == ""
        assert stderr == ""

    def test_returns_non_zero_returncode(self) -> None:
        rc, _, _ = run_capture([sys.executable, "-c", "raise SystemExit(3)"])
        assert rc == 3


# ---------------------------------------------------------------------------
# require_success
# ---------------------------------------------------------------------------


class TestRequireSuccess:
    def test_executes_a_successful_command(self, tmp_path: Path) -> None:
        output = tmp_path / "output.txt"
        require_success(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('done')",
                str(output),
            ]
        )
        assert output.read_text() == "done"

    def test_raises_system_exit_when_command_fails(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            require_success([sys.executable, "-c", "raise SystemExit(11)"])
        assert exc_info.value.code == 11
        assert sys.executable in capsys.readouterr().err

    def test_dry_run_prints_the_command_instead_of_running_it(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        dry_run.set_enabled(True)
        sentinel = tmp_path / "ran"
        require_success(["touch", str(sentinel)], cwd=tmp_path)
        assert not sentinel.exists()
        out = capsys.readouterr().out
        assert str(tmp_path) in out
        assert f"touch {sentinel}" in out

    def test_passes_env(self) -> None:
        env = {**os.environ, "_AGM_REQ_SUCCESS": "yes"}
        require_success(
            [
                sys.executable,
                "-c",
                "import os, sys; sys.exit(os.environ.get('_AGM_REQ_SUCCESS') != 'yes')",
            ],
            env=env,
        )


# ---------------------------------------------------------------------------
# require_capture
# ---------------------------------------------------------------------------


class TestRequireCapture:
    def test_returns_stdout_on_success(self) -> None:
        result = require_capture([sys.executable, "-c", "print('captured')"])
        assert result == "captured\n"

    def test_raises_system_exit_on_non_zero_returncode(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            require_capture(
                [
                    sys.executable,
                    "-c",
                    "import sys; print('out'); print('err', file=sys.stderr); sys.exit(4)",
                ]
            )
        assert exc_info.value.code == 4

    def test_forwards_stdout_on_failure(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            require_capture(
                [
                    sys.executable,
                    "-c",
                    "import sys; print('fail-out'); sys.exit(1)",
                ]
            )
        captured = capsys.readouterr()
        assert "fail-out" in captured.out

    def test_forwards_stderr_on_failure(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            require_capture(
                [
                    sys.executable,
                    "-c",
                    "import sys; print('fail-err', file=sys.stderr); sys.exit(2)",
                ]
            )
        captured = capsys.readouterr()
        assert captured.err.splitlines()[0] == "fail-err"
        assert sys.executable in captured.err.splitlines()[-1]

    def test_passes_cwd(self, tmp_path: Path) -> None:
        result = require_capture(
            [sys.executable, "-c", "import os; print(os.getcwd())"],
            cwd=tmp_path,
        )
        assert result == f"{tmp_path.resolve()}\n"

    def test_passes_env(self) -> None:
        custom_env = os.environ.copy()
        custom_env["_AGM_REQ_CAP_TEST"] = "yes"
        result = require_capture(
            [
                sys.executable,
                "-c",
                "import os; print(os.environ.get('_AGM_REQ_CAP_TEST', ''))",
            ],
            env=custom_env,
        )
        assert result.strip() == "yes"


class TestCaptureResultDrain:
    def test_final_decoder_flush_reaches_the_stdout_callback(self) -> None:
        """A trailing incomplete sequence is flushed to the callback as a replacement char."""
        chunks: list[str] = []
        script = 'import sys\nsys.stdout.buffer.write(b"\\xc3")\nsys.stdout.buffer.flush()\n'
        result = run_capture_result([sys.executable, "-c", script], stdout_callback=chunks.append)
        assert result.stdout.data == b"\xc3"
        assert any("\ufffd" in c for c in chunks)

    def test_final_decoder_flush_reaches_the_stderr_callback(self) -> None:
        chunks: list[str] = []
        script = 'import sys\nsys.stderr.buffer.write(b"\\xc3")\nsys.stderr.buffer.flush()\n'
        result = run_capture_result([sys.executable, "-c", script], stderr_callback=chunks.append)
        assert result.stderr.data == b"\xc3"
        assert any("\ufffd" in c for c in chunks)

    def test_flush_without_pending_data_emits_nothing_extra(self) -> None:
        chunks: list[str] = []
        script = "import sys\nsys.stdout.write('hello\\n')\nsys.stdout.flush()\n"
        result = run_capture_result([sys.executable, "-c", script], stdout_callback=chunks.append)
        assert result.stdout.text() == "hello\n"
        assert "".join(chunks) == "hello\n"

    def test_a_stream_without_callback_is_captured_while_the_other_streams(self) -> None:
        chunks: list[str] = []
        script = "import sys; sys.stderr.buffer.write(b'\\xc3'); sys.stdout.write('ok')"
        result = run_capture_result([sys.executable, "-c", script], stdout_callback=chunks.append)
        assert result.stderr.data == b"\xc3"
        assert "".join(chunks) == "ok"


class TestCapturedOutput:
    """CapturedOutput: raw bytes, decoded strictly only when text() is called."""

    def test_text_decodes_clean_utf8(self) -> None:
        out = CapturedOutput(data="héllo".encode(), truncated=False)
        assert out.text() == "héllo"

    def test_text_raises_on_invalid_bytes_with_byte_offset(self) -> None:
        out = CapturedOutput(data=b"ab\xffcd", truncated=False)
        with pytest.raises(UnicodeDecodeError) as exc_info:
            out.text()
        assert exc_info.value.start == 2

    def test_text_drops_incomplete_trailing_sequence_when_truncated(self) -> None:
        # 0xc3 starts a 2-byte sequence that never got its continuation byte.
        out = CapturedOutput(data=b"ok\xc3", truncated=True)
        assert out.text() == "ok"

    def test_text_still_raises_on_invalid_bytes_when_truncated(self) -> None:
        out = CapturedOutput(data=b"ok\xff", truncated=True)
        with pytest.raises(UnicodeDecodeError):
            out.text()

    def test_text_does_not_drop_incomplete_tail_when_not_truncated(self) -> None:
        out = CapturedOutput(data=b"ok\xc3", truncated=False)
        with pytest.raises(UnicodeDecodeError):
            out.text()

    def test_text_drops_orphaned_leading_continuation_bytes_when_head_truncated(self) -> None:
        # Dropping the head of a stream can strand the continuation bytes of a
        # character whose lead byte went with it.
        out = CapturedOutput(data="é".encode()[-1:] + b"ok", truncated=False, head_truncated=True)
        assert out.text() == "ok"

    def test_text_keeps_a_character_the_dropped_head_left_whole(self) -> None:
        out = CapturedOutput(data="éa".encode(), truncated=False, head_truncated=True)
        assert out.text() == "éa"

    def test_text_of_only_orphaned_continuation_bytes_is_empty(self) -> None:
        out = CapturedOutput(data=b"\x80\x80", truncated=False, head_truncated=True)
        assert out.text() == ""

    def test_text_does_not_drop_a_leading_continuation_byte_when_head_is_intact(self) -> None:
        out = CapturedOutput(data=b"\x80ok", truncated=False)
        with pytest.raises(UnicodeDecodeError):
            out.text()

    def test_text_reports_offsets_within_the_retained_bytes(self) -> None:
        out = CapturedOutput(data=b"\x80ok\xff", truncated=False, head_truncated=True)
        with pytest.raises(UnicodeDecodeError) as exc_info:
            out.text()
        assert exc_info.value.start == 2

    def test_display_uses_backslashreplace(self) -> None:
        out = CapturedOutput(data=b"ok\xff", truncated=False)
        assert out.display() == "ok\\xff"


class TestRunCaptureResultCapturedBytes:
    """run_capture_result returns CapturedOutput streams, decoded only on demand."""

    def test_stdout_and_stderr_are_captured_output(self) -> None:
        result = run_capture_result(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"]
        )
        assert isinstance(result.stdout, CapturedOutput)
        assert isinstance(result.stderr, CapturedOutput)
        assert result.stdout.data == b"out\n"
        assert result.stderr.data == b"err\n"
        assert result.stdout.text() == "out\n"

    def test_multi_byte_char_split_across_chunks_decodes_correctly(self) -> None:
        script = (
            "import sys, time\n"
            'sys.stdout.buffer.write(b"\\xc3")\n'
            "sys.stdout.buffer.flush()\n"
            "time.sleep(0.1)\n"
            'sys.stdout.buffer.write(b"\\xa9")\n'
            "sys.stdout.buffer.flush()\n"
        )
        result = run_capture_result([sys.executable, "-c", script])
        assert result.stdout.data == "é".encode()
        assert result.stdout.text() == "é"

    def test_invalid_bytes_raise_with_byte_offset(self) -> None:
        script = "import sys; sys.stdout.buffer.write(b'ab\\xffcd'); sys.stdout.flush()"
        result = run_capture_result([sys.executable, "-c", script])
        with pytest.raises(UnicodeDecodeError) as exc_info:
            result.stdout.text()
        assert exc_info.value.start == 2

    def test_truncated_stream_drops_only_incomplete_trailing_sequence(
        self, pass_time: Callable[[float], None]
    ) -> None:
        script = (
            f'import os, time\nos.write(1, b"initial\\n\\xc3")\ntime.sleep({OUTLIVES_DEADLOCK})\n'
        )
        result = run_capture_result(
            [sys.executable, "-c", script],
            stdout_callback=lambda _text: pass_time(DEADLOCK_TIMEOUT),
            idle_timeout=DEADLOCK_TIMEOUT,
        )
        assert result.timed_out is True
        assert result.stdout.truncated is True
        assert result.stdout.text() == "initial\n"

    @pytest.mark.parametrize("completed", [1, 2])
    def test_completed_stream_remains_untruncated_after_an_idle_timeout(
        self, pass_time: Callable[[float], None], tmp_path: Path, completed: int
    ) -> None:
        received = tmp_path / "received"
        # Output handled after time has passed would restart the idle time.
        script = (
            "import os, time\n"
            f'os.write({completed}, b"x\\xc3")\n'
            f"os.close({completed})\n"
            f"while not os.path.exists({str(received)!r}):\n"
            "    time.sleep(0.01)\n"
            f'os.write({3 - completed}, b"closed")\n'
            f"time.sleep({OUTLIVES_DEADLOCK})\n"
        )
        threads = threading.active_count()

        def idle_once_the_other_is_read(_text: str) -> None:
            # Only the reader of the open stream is left.
            wait_until(lambda: threading.active_count() == threads + 1, "one reader is done")
            pass_time(DEADLOCK_TIMEOUT)

        callbacks = (lambda _text: received.touch(), idle_once_the_other_is_read)
        on_stdout, on_stderr = callbacks if completed == 1 else reversed(callbacks)
        result = run_capture_result(
            [sys.executable, "-c", script],
            stdout_callback=on_stdout,
            stderr_callback=on_stderr,
            idle_timeout=DEADLOCK_TIMEOUT,
        )

        assert result.timed_out is True
        streams = (result.stdout, result.stderr)
        closed, still_open = streams if completed == 1 else reversed(streams)
        assert closed.truncated is False
        assert still_open.truncated is True
        with pytest.raises(UnicodeDecodeError):
            closed.text()


class TestTerminationSignalsReachCleanup:
    """A signalled AgM must still release what it registered for cleanup.

    An outer AgM cleans up by signalling the process group of the runner it
    spawned.  A nested ``agm run`` in that group owns a transient systemd scope
    that only its cleanup command removes, so dying on the default SIGTERM
    disposition left the scope — and everything still running inside it — alive.
    """

    def test_sigterm_inside_the_guard_becomes_an_interrupt(self) -> None:
        with pytest.raises(KeyboardInterrupt):
            with terminating_signals_raise_interrupt():
                os.kill(os.getpid(), signal.SIGTERM)

    def test_sighup_inside_the_guard_becomes_an_interrupt(self) -> None:
        with pytest.raises(KeyboardInterrupt):
            with terminating_signals_raise_interrupt():
                os.kill(os.getpid(), signal.SIGHUP)

    def test_a_cleanup_command_leaves_the_outer_exit_guard_its_status(self) -> None:
        with pytest.raises(SystemExit) as exc_info:
            with terminating_signals_exit():
                run_subprocess(
                    ["sh", "-c", f"kill -TERM {os.getpid()}; exec sleep 30"],
                    interrupt_cleanup_cmd=["true"],
                )

        assert exc_info.value.code == 128 + signal.SIGTERM

    @pytest.mark.parametrize("signum", (signal.SIGTERM, signal.SIGHUP))
    def test_a_signal_inside_the_exit_guard_exits_with_its_conventional_status(
        self, signum: signal.Signals
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            with terminating_signals_exit():
                os.kill(os.getpid(), signum)

        assert exc_info.value.code == 128 + signum

    @pytest.mark.parametrize(
        "guard", (terminating_signals_raise_interrupt, terminating_signals_exit)
    )
    def test_the_guard_restores_the_previous_dispositions(
        self, guard: Callable[[], AbstractContextManager[None]]
    ) -> None:
        before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP))

        with guard():
            pass

        assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)) == before

    @pytest.mark.parametrize(
        "guard", (terminating_signals_raise_interrupt, terminating_signals_exit)
    )
    def test_the_guard_is_a_no_op_off_the_main_thread(
        self, guard: Callable[[], AbstractContextManager[None]]
    ) -> None:
        errors: list[BaseException] = []

        def enter_guard() -> None:
            try:
                with guard():
                    pass
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=enter_guard)
        thread.start()
        thread.join()

        assert errors == []

    def test_existing_sigterm_handler_does_not_skip_default_sighup_cleanup(
        self, tmp_path: Path
    ) -> None:
        record = tmp_path / "cleaned"
        script = (
            "import os, signal\n"
            "from agnette.core.process import run_subprocess\n"
            "signal.signal(signal.SIGTERM, lambda *_: None)\n"
            "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
            "try:\n"
            "    run_subprocess(['sh', '-c', f'kill -HUP {os.getpid()}; exec sleep 30'], "
            f"interrupt_cleanup_cmd=['touch', {str(record)!r}])\n"
            "except KeyboardInterrupt:\n"
            "    pass\n"
        )
        result = subprocess.run([sys.executable, "-c", script], timeout=10, check=False)
        assert result.returncode == 0
        assert record.exists()

    @pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
    def test_a_registered_cleanup_command_receives_a_termination_signal(
        self, tmp_path: Path, unhurried_cleanup: None, signum: signal.Signals
    ) -> None:
        pid_file, record = tmp_path / "pid", tmp_path / "record"
        with pytest.raises(KeyboardInterrupt):
            run_subprocess(
                _signalling_child(pid_file, signum),
                interrupt_cleanup_cmd=_liveness_record(pid_file, record),
            )
        assert record.read_text(encoding="utf-8") == "alive\n"
        wait_until_dead(int(pid_file.read_text(encoding="utf-8")))

    @pytest.mark.parametrize("cleanup", [None, ["true"]])
    def test_termination_signals_are_caught_only_for_a_cleanup_command(
        self, tmp_path: Path, cleanup: list[str] | None
    ) -> None:
        """Without a cleanup command SIGTERM keeps its disposition while the child runs."""
        seen = tmp_path / "seen"
        probe = f'sed -n "s/^SigCgt:[[:space:]]*//p" /proc/{os.getpid()}/status > "{seen}"'
        before = _sigterm_caught(Path("/proc/self/status").read_text(encoding="utf-8"))

        run_subprocess(["sh", "-c", probe], interrupt_cleanup_cmd=cleanup)

        caught = int(seen.read_text(encoding="utf-8"), 16) >> (signal.SIGTERM - 1) & 1
        assert caught == (1 if cleanup else before)


def _sigterm_caught(status: str) -> int:
    mask = next(line for line in status.splitlines() if line.startswith("SigCgt:"))
    return int(mask.split()[1], 16) >> (signal.SIGTERM - 1) & 1


def _signalling_child(pid_file: Path, signum: int) -> list[str]:
    """A child that records its pid, sends *signum* here once this process waits, then sleeps."""
    return [
        "sh",
        "-c",
        f'echo $$ > "{pid_file}"\n'
        + signal_when_sleeping_script(os.getpid(), signum)
        + f"exec sleep {OUTLIVES_DEADLOCK}\n",
    ]


def _liveness_record(pid_file: Path, record: Path) -> list[str]:
    """A cleanup command recording whether the child is still alive when it runs."""
    return ["sh", "-c", f'kill -0 "$(cat "{pid_file}")" && echo alive > "{record}"']


_INTERRUPTIBLE_RUNS = [
    pytest.param(
        lambda cmd, cleanup: run_subprocess(cmd, interrupt_cleanup_cmd=cleanup), id="foreground"
    ),
    pytest.param(
        lambda cmd, cleanup: run_subprocess(
            cmd, interrupt_cleanup_cmd=cleanup, isolate_process_group=True
        ),
        id="isolated",
    ),
    pytest.param(
        lambda cmd, cleanup: run_capture_result(cmd, interrupt_cleanup_cmd=cleanup), id="capture"
    ),
]


@pytest.mark.parametrize("run", _INTERRUPTIBLE_RUNS)
def test_an_interrupt_runs_the_cleanup_command_before_stopping_the_child(
    tmp_path: Path,
    default_sigint: None,
    unhurried_cleanup: None,
    run: Callable[[list[str], list[str]], object],
) -> None:
    """Whoever interrupted us may SIGKILL before teardown ends: cleanup must get out first."""
    pid_file, record = tmp_path / "pid", tmp_path / "record"
    with pytest.raises(KeyboardInterrupt):
        run(_signalling_child(pid_file, signal.SIGINT), _liveness_record(pid_file, record))
    assert record.read_text(encoding="utf-8") == "alive\n"
    wait_until_dead(int(pid_file.read_text(encoding="utf-8")))


def test_a_process_out_of_time_still_runs_the_cleanup_command(
    tmp_path: Path, unhurried_cleanup: None
) -> None:
    record = tmp_path / "record"
    child = subprocess.Popen(["sleep", "60"], start_new_session=True)
    end_subprocesses_by(time.monotonic())
    try:
        stop_process(
            child,
            isolate_process_group=True,
            interrupt_cleanup_cmd=["sh", "-c", f'echo cleaned > "{record}"'],
            cwd=None,
            env=None,
        )
    finally:
        end_subprocesses_by(None)
    assert record.read_text(encoding="utf-8") == "cleaned\n"
    assert child.returncode is not None


def test_a_cleanup_timeout_warns_and_still_stops_the_child(
    tmp_path: Path,
    default_sigint: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scope = "agm-run-test.scope"
    cleanup = ["systemctl", "--user", "--no-block", "stop", scope]

    def time_out(cmd: list[str], *, timeout: float, **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", time_out)
    pid_file = tmp_path / "pid"
    with pytest.raises(KeyboardInterrupt):
        run_subprocess(
            _signalling_child(pid_file, signal.SIGINT),
            isolate_process_group=True,
            interrupt_cleanup_cmd=cleanup,
        )
    assert scope in capsys.readouterr().err
    wait_until_dead(int(pid_file.read_text(encoding="utf-8")))
