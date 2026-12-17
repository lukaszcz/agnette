"""Tests for agnette.agm.project.workspace_shell."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agnette.agm.project.workspace_shell import (
    SHELL_SUBDIR,
    WRAPPER_NAME,
    _sanitize_session_key,
    ensure_workspace_shell,
    regenerate_workspace_shell,
    remove_workspace_shell,
    workspace_shell_dir,
    workspace_shell_root,
)


class TestWorkspaceShellRoot:
    def test_honors_xdg_cache_home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        assert workspace_shell_root() == tmp_path / "cache" / "agm" / SHELL_SUBDIR

    def test_falls_back_to_home_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        assert workspace_shell_root() == tmp_path / "home" / ".cache" / "agm" / SHELL_SUBDIR


class TestSanitizeSessionKey:
    @pytest.mark.parametrize("name", ["proj/feat/test", "", "...weird...", "a/../b", ".hidden"])
    def test_key_is_a_single_visible_path_component(self, name: str) -> None:
        key = _sanitize_session_key(name)
        assert key
        assert "/" not in key
        assert not key.startswith(".")

    def test_distinct_names_get_distinct_keys(self) -> None:
        names = ["proj/feat", "proj/other", "proj__feat", "proj_feat", "", "."]
        assert len({_sanitize_session_key(name) for name in names}) == len(names)


def _sh() -> str:
    sh = shutil.which("sh")
    assert sh is not None
    return sh


def _bash() -> str:
    bash = shutil.which("bash")
    assert bash is not None
    return bash


def _wrapped_shell(wrapper: Path, tmp_path: Path) -> str:
    """The real shell *wrapper* runs when its caller's environment names none."""
    result = subprocess.run(
        [str(wrapper), "-c", 'printf %s "$AGM_REAL_SHELL"'],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return result.stdout


class TestEnsureWorkspaceShell:
    def _setup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        return workspace_shell_dir("s")

    def test_real_shell_is_the_users_shell(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._setup(tmp_path, monkeypatch)
        wrapper = ensure_workspace_shell("s", env={"SHELL": _bash()})
        assert _wrapped_shell(wrapper, tmp_path) == _bash()

    @pytest.mark.parametrize("shell_is_wrapper", [False, True])
    def test_real_shell_falls_back_to_sh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell_is_wrapper: bool
    ) -> None:
        """With no usable $SHELL — unset, or the wrapper itself — the wrapper runs /bin/sh."""
        shell_dir = self._setup(tmp_path, monkeypatch)
        env = {"SHELL": str(shell_dir / WRAPPER_NAME)} if shell_is_wrapper else {}
        wrapper = ensure_workspace_shell("s", env=env)
        assert _wrapped_shell(wrapper, tmp_path) == "/bin/sh"

    @pytest.mark.parametrize("shell_is_wrapper", [False, True])
    def test_real_shell_prefers_agm_real_shell(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell_is_wrapper: bool
    ) -> None:
        """A nested open keeps the outer workspace's real shell, preserved in $AGM_REAL_SHELL."""
        shell_dir = self._setup(tmp_path, monkeypatch)
        shell = str(shell_dir / WRAPPER_NAME) if shell_is_wrapper else _bash()
        wrapper = ensure_workspace_shell("s", env={"SHELL": shell, "AGM_REAL_SHELL": _sh()})
        assert _wrapped_shell(wrapper, tmp_path) == _sh()

    def test_real_shell_ignores_agm_real_shell_pointing_at_wrapper(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A corrupt $AGM_REAL_SHELL naming the wrapper falls through to $SHELL, never loops."""
        shell_dir = self._setup(tmp_path, monkeypatch)
        env = {"SHELL": _bash(), "AGM_REAL_SHELL": str(shell_dir / WRAPPER_NAME)}
        wrapper = ensure_workspace_shell("s", env=env)
        assert _wrapped_shell(wrapper, tmp_path) == _bash()

    def test_wrapper_captures_user_zdotdir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The zsh branch must save the user's real ZDOTDIR before overwriting it,
        # mirroring the sh AGM_USER_ENV capture, so the user's own zsh config dir
        # is replayed (and preserved across nested opens).
        self._setup(tmp_path, monkeypatch)
        wrapper = ensure_workspace_shell("s", env={"SHELL": "/bin/zsh"})
        text = wrapper.read_text(encoding="utf-8")
        assert 'export AGM_USER_ZDOTDIR="${ZDOTDIR:-$HOME}"' in text

    def test_rc_files_restore_explicit_workspace_identity_before_config_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._setup(tmp_path, monkeypatch)
        project_dir = tmp_path / "project dir"
        workspace_dir = project_dir / "worktrees" / "feat"

        ensure_workspace_shell(
            "s",
            project_dir=project_dir,
            workspace_dir=workspace_dir,
            env={"SHELL": "/bin/bash"},
        )

        shell_dir = workspace_shell_dir("s")
        for rc_path in (
            shell_dir / "zsh" / ".zshrc",
            shell_dir / "bash" / "bashrc",
            shell_dir / "sh" / "shrc",
        ):
            text = rc_path.read_text(encoding="utf-8")
            project_export = f"export PROJ_DIR='{project_dir}'"
            workspace_export = f"export REPO_DIR='{workspace_dir}'"
            assert project_export in text
            assert workspace_export in text
            assert text.index(project_export) < text.index('eval "$(agm config env)"')
            assert text.index(workspace_export) < text.index('eval "$(agm config env)"')


class TestWorkspaceShellSessions:
    """Wrapper placement, regeneration and the rc files a running shell sources."""

    def _setup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, session_name: str = "s"
    ) -> tuple[Path, Path, Path, Path]:
        cache = tmp_path / "cache"
        home = tmp_path / "home"
        bin_dir = tmp_path / "bin"
        monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
        home.mkdir()
        bin_dir.mkdir()
        return cache, home, bin_dir, workspace_shell_dir(session_name)

    def _fake_agm(self, bin_dir: Path) -> Path:
        agm = bin_dir / "agm"
        agm.write_text(
            "\n".join(
                [
                    "#!/bin/sh",
                    'if [ "$1" = config ] && [ "$2" = env ]; then',
                    '  printf "export HOLDIR=%s/hold\\n" "$PWD"',
                    "  exit 0",
                    "fi",
                    "exit 64",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        agm.chmod(0o755)
        return agm

    def test_writes_wrapper_under_cache_dir_not_agent_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache, _home, _bin_dir, shell_dir = self._setup(tmp_path, monkeypatch)
        wrapper = ensure_workspace_shell("s")

        assert wrapper == shell_dir / "shell"
        assert shell_dir.is_relative_to(cache)
        assert wrapper.stat().st_mode & 0o111 != 0
        # Nothing is written under any .agent-files directory.
        assert ".agent-files" not in str(wrapper)

    def test_recreate_cleans_stale_files_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _cache, _home, _bin_dir, shell_dir = self._setup(tmp_path, monkeypatch)
        shell_dir.mkdir(parents=True)
        (shell_dir / "stale-marker").write_text("gone\n", encoding="utf-8")

        ensure_workspace_shell("s")

        assert not (shell_dir / "stale-marker").exists()
        assert (shell_dir / "shell").exists()

    def test_bash_runs_user_bashrc_then_agm_env_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("bash is required")

        _cache, home, bin_dir, _shell_dir = self._setup(tmp_path, monkeypatch)
        self._fake_agm(bin_dir)
        (home / ".bashrc").write_text("export USERRC_RAN=1\nexport HOLDIR=user\n", encoding="utf-8")
        wrapper = ensure_workspace_shell("s", env={"SHELL": bash})

        result = subprocess.run(
            [str(wrapper)],
            input="\n".join(
                [
                    'printf "userrc:%s holdir:%s\n" "$USERRC_RAN" "$HOLDIR"',
                    "exit",
                    "",
                ]
            ),
            cwd=tmp_path,
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SHELL": bash,
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0
        assert "userrc:1" in result.stdout
        # agm env (HOLDIR=<cwd>/hold) overrides the user rc (HOLDIR=user).
        assert f"holdir:{tmp_path}/hold" in result.stdout

    def test_bash_restart_refreshes_workspace_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("bash is required")

        _cache, home, bin_dir, _shell_dir = self._setup(tmp_path, monkeypatch)
        self._fake_agm(bin_dir)
        (home / ".bashrc").write_text("export USERRC_RAN=1\n", encoding="utf-8")
        wrapper = ensure_workspace_shell("s", env={"SHELL": bash})

        result = subprocess.run(
            [str(wrapper)],
            input="\n".join(
                [
                    'printf "first:%s\n" "$HOLDIR"',
                    "export HOLDIR=broken",
                    'if [ "${AGM_RESTARTED:-}" != 1 ]; then',
                    "  export AGM_RESTARTED=1",
                    '  exec "$SHELL"',
                    "fi",
                    'printf "second:%s\n" "$HOLDIR"',
                    'printf "shell:%s\n" "$SHELL"',
                    "exit",
                    "",
                ]
            ),
            cwd=tmp_path,
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SHELL": bash,
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0
        assert f"first:{tmp_path}/hold" in result.stdout
        assert f"second:{tmp_path}/hold" in result.stdout
        assert f"shell:{wrapper}" in result.stdout

    def test_self_heals_after_cache_dir_deletion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("bash is required")

        _cache, home, bin_dir, shell_dir = self._setup(tmp_path, monkeypatch)
        self._fake_agm(bin_dir)
        (home / ".bashrc").write_text("export USERRC_RAN=1\n", encoding="utf-8")
        wrapper = ensure_workspace_shell("s", env={"SHELL": bash})

        # Simulate partial deletion from inside a running pane: the rc
        # subdirectories are removed, then `exec $SHELL` re-runs the wrapper.
        # The wrapper self-heals via `agm workspace shell-regen` before exec'ing.
        result = subprocess.run(
            [str(wrapper)],
            input="\n".join(
                [
                    # Delete only the rc subdirs, leaving the wrapper intact.
                    f"rm -rf {shell_dir / 'zsh'} {shell_dir / 'bash'} {shell_dir / 'sh'}",
                    'if [ "${AGM_HEALED:-}" != 1 ]; then',
                    "  export AGM_HEALED=1",
                    '  exec "$SHELL"',
                    "fi",
                    'printf "healed:%s\n" "$HOLDIR"',
                    "exit",
                    "",
                ]
            ),
            cwd=tmp_path,
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SHELL": bash,
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0
        assert f"healed:{tmp_path}/hold" in result.stdout
        assert wrapper.exists()


class TestRegenerateWorkspaceShell:
    def test_rewrites_rc_files_into_existing_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        shell_dir = workspace_shell_dir("s")
        shell_dir.mkdir(parents=True)
        # Remove the rc subdirs so regeneration has to recreate them.
        regenerate_workspace_shell(shell_dir)
        assert (shell_dir / "zsh" / ".zshrc").is_file()
        assert (shell_dir / "bash" / "bashrc").is_file()
        assert (shell_dir / "sh" / "shrc").is_file()
        assert (shell_dir / WRAPPER_NAME).is_file()

    def test_preserves_current_workspace_identity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        project_dir = tmp_path / "project dir"
        workspace_dir = project_dir / "repo"
        monkeypatch.setenv("PROJ_DIR", str(project_dir))
        monkeypatch.setenv("REPO_DIR", str(workspace_dir))
        shell_dir = workspace_shell_dir("s")
        shell_dir.mkdir(parents=True)

        regenerate_workspace_shell(shell_dir)

        bashrc = (shell_dir / "bash" / "bashrc").read_text(encoding="utf-8")
        assert f"export PROJ_DIR='{project_dir}'" in bashrc
        assert f"export REPO_DIR='{workspace_dir}'" in bashrc

    def test_uses_agm_real_shell_when_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        monkeypatch.setenv("AGM_REAL_SHELL", "/bin/zsh")
        shell_dir = workspace_shell_dir("s")
        shell_dir.mkdir(parents=True)
        regenerate_workspace_shell(shell_dir)
        text = (shell_dir / WRAPPER_NAME).read_text(encoding="utf-8")
        assert "AGM_REAL_SHELL=/bin/zsh" in text

    def test_errors_when_dir_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        shell_dir = workspace_shell_dir("missing")
        with pytest.raises(SystemExit):
            regenerate_workspace_shell(shell_dir)


class TestRemoveWorkspaceShell:
    def test_removes_existing_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        ensure_workspace_shell("s", env={"SHELL": "/bin/bash"})
        shell_dir = workspace_shell_dir("s")
        assert shell_dir.exists()
        remove_workspace_shell("s")
        assert not shell_dir.exists()

    def test_missing_dir_is_noop(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        # Should not raise when nothing exists.
        remove_workspace_shell("never-opened")


class TestShellRegenCommand:
    def test_run_invokes_regenerate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        shell_dir = workspace_shell_dir("s")
        shell_dir.mkdir(parents=True)
        from agnette.agm.commands.workspace import shell_regen as cmd

        cmd.run(str(shell_dir))
        assert (shell_dir / WRAPPER_NAME).is_file()


class TestShPathDoesNotRecurse:
    def test_shrc_does_not_source_itself(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The sh rc must not source ``$ENV`` (which points back at itself).

        Regression test: the wrapper exports ``ENV`` pointing at the agm ``shrc``
        before exec'ing ``sh -i``.  If ``shrc`` then sources ``$ENV`` it sources
        itself recursively, exhausting file descriptors ("Too many open files").
        """

        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        shell_dir = workspace_shell_dir("s")
        ensure_workspace_shell("s", env={"SHELL": "/bin/sh"})
        shrc = (shell_dir / "sh" / "shrc").read_text(encoding="utf-8")
        assert '. "$ENV"' not in shrc

    def test_sh_wrapper_terminates_without_fd_exhaustion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sh = shutil.which("sh")
        if sh is None:
            pytest.skip("sh is required")

        cache = tmp_path / "cache"
        home = tmp_path / "home"
        bin_dir = tmp_path / "bin"
        monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
        home.mkdir()
        bin_dir.mkdir()
        # The user's original $ENV startup file — must be sourced exactly once.
        user_env = home / ".userenv"
        user_env.write_text("export USERENV_RAN=1\n", encoding="utf-8")
        agm = bin_dir / "agm"
        agm.write_text(
            "\n".join(
                [
                    "#!/bin/sh",
                    'if [ "$1" = config ] && [ "$2" = env ]; then',
                    "  exit 0",
                    "fi",
                    "exit 64",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        agm.chmod(0o755)

        wrapper = ensure_workspace_shell("s", env={"SHELL": sh})

        result = subprocess.run(
            [str(wrapper)],
            input='printf "ran:%s\\n" "${USERENV_RAN:-0}"\nexit\n',
            cwd=tmp_path,
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SHELL": sh,
                "ENV": str(user_env),
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert "Too many open files" not in result.stderr
        assert result.returncode == 0
        # The user's original $ENV file was replayed exactly once.
        assert "ran:1" in result.stdout


def _fake_agm(bin_dir: Path) -> None:
    """Write a fake ``agm`` whose ``config env`` is a no-op."""

    agm = bin_dir / "agm"
    agm.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                'if [ "$1" = config ] && [ "$2" = env ]; then',
                "  exit 0",
                "fi",
                "exit 64",
                "",
            ]
        ),
        encoding="utf-8",
    )
    agm.chmod(0o755)


class TestNestedOpen:
    """A workspace shell opened from within another must load normal config.

    Inside a workspace shell ``$SHELL`` points at our wrapper and the real shell
    is preserved as ``$AGM_REAL_SHELL``.  A second ``agm open`` must resolve the
    real shell from ``$AGM_REAL_SHELL`` (not degrade to ``/bin/sh``) so the
    user's ``~/.bashrc``/``~/.zshrc`` is sourced as usual.
    """

    def test_inner_wrapper_resolves_real_shell_from_agm_real_shell(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("bash is required")

        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        outer = ensure_workspace_shell("outer", env={"SHELL": bash})
        # Emulate the environment a workspace bash shell exports: SHELL rewritten
        # to the wrapper, the real shell preserved in AGM_REAL_SHELL.
        inner_env = {"SHELL": str(outer), "AGM_REAL_SHELL": bash}
        inner = ensure_workspace_shell("inner", env=inner_env)
        text = inner.read_text(encoding="utf-8")
        assert f"AGM_REAL_SHELL={bash}" in text

    def test_nested_open_sources_user_bashrc(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("bash is required")

        cache = tmp_path / "cache"
        home = tmp_path / "home"
        bin_dir = tmp_path / "bin"
        monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
        home.mkdir()
        bin_dir.mkdir()
        (home / ".bashrc").write_text("export USERRC_RAN=1\n", encoding="utf-8")
        _fake_agm(bin_dir)

        outer = ensure_workspace_shell("outer", env={"SHELL": bash})
        # The inner open runs with the workspace shell's leaked environment.
        inner_env = {"SHELL": str(outer), "AGM_REAL_SHELL": bash}
        inner = ensure_workspace_shell("inner", env=inner_env)

        result = subprocess.run(
            [str(inner)],
            input='printf "ran:%s\\n" "${USERRC_RAN:-0}"\nexit\n',
            cwd=tmp_path,
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SHELL": str(outer),
                "AGM_REAL_SHELL": bash,
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0
        # The nested shell is a real bash that sourced ~/.bashrc.
        assert "ran:1" in result.stdout

    def test_nested_open_sources_user_env_for_sh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sh = shutil.which("sh")
        if sh is None:
            pytest.skip("sh is required")

        cache = tmp_path / "cache"
        home = tmp_path / "home"
        bin_dir = tmp_path / "bin"
        monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
        home.mkdir()
        bin_dir.mkdir()
        # The user's original $ENV startup file — the sh "rc".
        user_env = home / ".userenv"
        user_env.write_text("export USERENV_RAN=1\n", encoding="utf-8")
        _fake_agm(bin_dir)

        outer = ensure_workspace_shell("outer", env={"SHELL": sh})
        outer_shrc = workspace_shell_dir("outer") / "sh" / "shrc"
        # Emulate the environment a workspace sh shell exports after the outer
        # open: SHELL -> wrapper, real shell preserved, ENV pointing at the outer
        # shrc, and the user's original $ENV saved as AGM_USER_ENV.
        inner_env = {
            "SHELL": str(outer),
            "AGM_REAL_SHELL": sh,
            "ENV": str(outer_shrc),
            "AGM_USER_ENV": str(user_env),
        }
        inner = ensure_workspace_shell("inner", env=inner_env)

        result = subprocess.run(
            [str(inner)],
            input='printf "ran:%s\\n" "${USERENV_RAN:-0}"\nexit\n',
            cwd=tmp_path,
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SHELL": str(outer),
                "AGM_REAL_SHELL": sh,
                "ENV": str(outer_shrc),
                "AGM_USER_ENV": str(user_env),
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert "Too many open files" not in result.stderr
        assert result.returncode == 0
        # The nested sh still replays the user's original $ENV exactly.
        assert "ran:1" in result.stdout


class TestZshCustomZdotdir:
    """Wrapper correctly sources user shell config across shells.

    bash and sh cases run unconditionally (these shells are always available).
    The zsh case covers the ZDOTDIR save/replay branch and is skipped only when
    zsh is genuinely absent.
    """

    @pytest.mark.parametrize(
        ("shell_name", "expected"),
        [
            ("bash", "ran:1"),
            ("sh", "ran:1"),
            pytest.param(
                "zsh",
                "custom:1 home:0",
                marks=pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh not available"),
            ),
        ],
    )
    def test_wrapper_sources_user_rc(
        self,
        shell_name: str,
        expected: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Wrapper sources the correct user rc for each shell.

        bash: sources ``~/.bashrc``; sh: sources the user ``$ENV`` file;
        zsh: sources the custom ZDOTDIR's ``.zshrc``, NOT ``$HOME/.zshrc``.
        """
        shell = shutil.which(shell_name)
        assert shell is not None, f"{shell_name} must be available on this machine"

        home = tmp_path / "home"
        bin_dir = tmp_path / "bin"
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        home.mkdir()
        bin_dir.mkdir()
        _fake_agm(bin_dir)

        extra_run_env: dict[str, str] = {}

        if shell_name == "bash":
            (home / ".bashrc").write_text("export CUSTOMRC_RAN=1\n", encoding="utf-8")
            input_cmd = 'printf "ran:%s\\n" "${CUSTOMRC_RAN:-0}"\nexit\n'
        elif shell_name == "sh":
            user_env_file = home / ".userenv"
            user_env_file.write_text("export CUSTOMRC_RAN=1\n", encoding="utf-8")
            extra_run_env["ENV"] = str(user_env_file)
            input_cmd = 'printf "ran:%s\\n" "${CUSTOMRC_RAN:-0}"\nexit\n'
        else:  # zsh — ZDOTDIR save/replay branch
            zdot = home / "zdot"
            zdot.mkdir()
            # Custom ZDOTDIR's rc; $HOME/.zshrc must NOT be sourced.
            (zdot / ".zshrc").write_text("export CUSTOMRC_RAN=1\n", encoding="utf-8")
            (home / ".zshrc").write_text("export HOMERC_RAN=1\n", encoding="utf-8")
            extra_run_env["ZDOTDIR"] = str(zdot)
            input_cmd = (
                'printf "custom:%s home:%s\\n" "${CUSTOMRC_RAN:-0}" "${HOMERC_RAN:-0}"\nexit\n'
            )

        wrapper = ensure_workspace_shell("s", env={"SHELL": shell})

        result = subprocess.run(
            [str(wrapper)],
            input=input_cmd,
            cwd=tmp_path,
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SHELL": shell,
                **extra_run_env,
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0
        assert expected in result.stdout


class TestSelfHealE2E:
    def test_wrapper_recreates_rc_files_after_partial_deletion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("bash is required")

        cache = tmp_path / "cache"
        home = tmp_path / "home"
        bin_dir = tmp_path / "bin"
        monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
        home.mkdir()
        bin_dir.mkdir()
        (home / ".bashrc").write_text("export USERRC_RAN=1\n", encoding="utf-8")
        agm = bin_dir / "agm"
        agm.write_text(
            "\n".join(
                [
                    "#!/bin/sh",
                    'if [ "$1" = config ] && [ "$2" = env ]; then',
                    '  printf "export HOLDIR=%s/hold\\n" "$PWD"',
                    "  exit 0",
                    "fi",
                    "exit 64",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        agm.chmod(0o755)

        shell_dir = workspace_shell_dir("s")
        wrapper = ensure_workspace_shell("s", env={"SHELL": bash})

        # Delete only the rc subdirectories, leaving the wrapper file intact.
        shutil.rmtree(shell_dir / "zsh")
        shutil.rmtree(shell_dir / "bash")
        shutil.rmtree(shell_dir / "sh")
        assert not (shell_dir / "bash" / "bashrc").exists()

        result = subprocess.run(
            [str(wrapper)],
            input='printf "healed:%s\\n" "$HOLDIR"\\nexit\\n',
            cwd=tmp_path,
            env={
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SHELL": bash,
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0
        assert f"healed:{tmp_path}/hold" in result.stdout
        # The wrapper regenerated the rc files in place.
        assert (shell_dir / "bash" / "bashrc").exists()
        assert (shell_dir / "zsh" / ".zshrc").exists()
        assert (shell_dir / "sh" / "shrc").exists()

    def test_self_heal_restores_rc_files_for_path_with_heredoc_delimiter_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sh = shutil.which("sh")
        if sh is None:
            pytest.skip("sh is required")

        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        project_dir = tmp_path / "odd\nAGM_EOF\nproject"
        workspace_dir = project_dir / "repo"
        shell_dir = workspace_shell_dir("s")
        wrapper = ensure_workspace_shell(
            "s", project_dir=project_dir, workspace_dir=workspace_dir, env={"SHELL": sh}
        )
        rc_paths = (
            shell_dir / "zsh" / ".zshrc",
            shell_dir / "bash" / "bashrc",
            shell_dir / "sh" / "shrc",
        )
        written = [path.read_text(encoding="utf-8").rstrip("\n") for path in rc_paths]
        for subdir in ("zsh", "bash", "sh"):
            shutil.rmtree(shell_dir / subdir)
        home = tmp_path / "home"
        home.mkdir()

        subprocess.run(
            [str(wrapper)],
            input="exit\n",
            cwd=tmp_path,
            env={**os.environ, "HOME": str(home), "SHELL": sh, "ENV": ""},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert [path.read_text(encoding="utf-8").rstrip("\n") for path in rc_paths] == written


class TestCommandArguments:
    """A wrapper invoked with arguments must run them, not an interactive shell.

    AgM registers the wrapper as ``$SHELL``, so every ``$SHELL -c COMMAND``
    caller — a compilation command from an editor, ``xargs -S``, git — reaches
    it.  Dropping the arguments and exec'ing an interactive shell instead left
    those callers with a shell prompt and no command run.
    """

    def _wrapper_for(
        self, real_shell: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Path:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        return ensure_workspace_shell("s", env={"SHELL": real_shell})

    def _run(
        self, wrapper: Path, args: list[str], tmp_path: Path
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(wrapper), *args],
            input="",
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    @pytest.mark.parametrize("shell_name", ["sh", "bash", "zsh"])
    def test_dash_c_runs_the_command(
        self, shell_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_shell = shutil.which(shell_name)
        if real_shell is None:
            pytest.skip(f"{shell_name} is required")

        wrapper = self._wrapper_for(real_shell, tmp_path, monkeypatch)
        result = self._run(wrapper, ["-c", "printf 'ran:%s\\n' ok"], tmp_path)

        assert result.returncode == 0
        assert "ran:ok" in result.stdout

    @pytest.mark.parametrize("shell_name", ["sh", "bash", "zsh"])
    def test_dash_c_propagates_exit_status(
        self, shell_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_shell = shutil.which(shell_name)
        if real_shell is None:
            pytest.skip(f"{shell_name} is required")

        wrapper = self._wrapper_for(real_shell, tmp_path, monkeypatch)
        result = self._run(wrapper, ["-c", "exit 3"], tmp_path)

        assert result.returncode == 3

    def test_dash_c_keeps_the_caller_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The command inherits the caller's environment, workspace vars included."""

        sh = shutil.which("sh")
        if sh is None:
            pytest.skip("sh is required")

        wrapper = self._wrapper_for(sh, tmp_path, monkeypatch)
        result = subprocess.run(
            [str(wrapper), "-c", 'printf "proj:%s\\n" "$PROJ_DIR"'],
            input="",
            cwd=tmp_path,
            env={**os.environ, "PROJ_DIR": str(tmp_path / "proj")},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0
        assert f"proj:{tmp_path}/proj" in result.stdout

    def test_arguments_run_without_the_agm_binary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No rc file runs on this path, so nothing needs `agm` on PATH."""

        sh = shutil.which("sh")
        if sh is None:
            pytest.skip("sh is required")

        wrapper = self._wrapper_for(sh, tmp_path, monkeypatch)
        result = subprocess.run(
            [str(wrapper), "-c", "printf 'ran:%s\\n' ok"],
            input="",
            cwd=tmp_path,
            env={**os.environ, "PATH": str(tmp_path / "empty-bin")},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0
        assert "ran:ok" in result.stdout
