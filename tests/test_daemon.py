"""Tests for daemon config, PID management, WatchDaemon, and CLI."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from code_review_graph.daemon import (
    DaemonConfig,
    WatchDaemon,
    WatchRepo,
    _serialize_toml,
    add_repo_to_config,
    clear_pid,
    is_daemon_running,
    load_config,
    load_state,
    read_pid,
    remove_repo_from_config,
    save_config,
    write_pid,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def sample_config_file(tmp_path):
    """Create a valid watch.toml with temp repos that have .git dirs."""
    repo_a = tmp_path / "repo-a"
    repo_a.mkdir()
    (repo_a / ".git").mkdir()

    repo_b = tmp_path / "repo-b"
    repo_b.mkdir()
    (repo_b / ".git").mkdir()

    config = tmp_path / "watch.toml"
    # as_posix() keeps hand-written TOML valid on Windows, where native
    # backslash paths are invalid basic-string escapes.
    config.write_text(
        f"[daemon]\n"
        f'session_name = "test-session"\n'
        f'log_dir = "{(tmp_path / "logs").as_posix()}"\n'
        f"poll_interval = 5\n"
        f"\n"
        f"[[repos]]\n"
        f'path = "{repo_a.as_posix()}"\n'
        f'alias = "alpha"\n'
        f"\n"
        f"[[repos]]\n"
        f'path = "{repo_b.as_posix()}"\n'
        f'alias = "beta"\n',
        encoding="utf-8",
    )
    return config


@pytest.fixture()
def pid_path(tmp_path):
    """Return a temporary PID file path."""
    return tmp_path / "daemon.pid"


# ===========================================================================
# Config Parsing Tests
# ===========================================================================


class TestConfigParsing:
    def test_load_config_valid(self, sample_config_file, tmp_path):
        """Parse a complete watch.toml from a tmp file."""
        cfg = load_config(sample_config_file)
        assert cfg.session_name == "test-session"
        assert cfg.log_dir == tmp_path / "logs"
        assert cfg.poll_interval == 5
        assert len(cfg.repos) == 2
        assert cfg.repos[0].alias == "alpha"
        assert cfg.repos[1].alias == "beta"

    def test_load_config_defaults(self, tmp_path):
        """Missing config file returns DaemonConfig with defaults."""
        missing = tmp_path / "nonexistent.toml"
        cfg = load_config(missing)
        assert cfg.session_name == "crg-watch"
        assert cfg.poll_interval == 2
        assert cfg.repos == []

    def test_load_config_missing_alias(self, tmp_path):
        """Alias is derived from directory name when not specified."""
        repo = tmp_path / "my-project"
        repo.mkdir()
        (repo / ".git").mkdir()

        config_file = tmp_path / "watch.toml"
        config_file.write_text(
            f'[[repos]]\npath = "{repo.as_posix()}"\n',
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        assert len(cfg.repos) == 1
        assert cfg.repos[0].alias == "my-project"

    def test_load_config_invalid_path(self, tmp_path):
        """Bad repo path is skipped with a warning."""
        config_file = tmp_path / "watch.toml"
        config_file.write_text(
            '[[repos]]\npath = "/no/such/directory/ever"\nalias = "gone"\n',
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        assert len(cfg.repos) == 0

    def test_load_config_duplicate_alias(self, tmp_path):
        """Duplicate aliases are rejected with a warning."""
        repo_a = tmp_path / "aaa"
        repo_a.mkdir()
        (repo_a / ".git").mkdir()

        repo_b = tmp_path / "bbb"
        repo_b.mkdir()
        (repo_b / ".git").mkdir()

        config_file = tmp_path / "watch.toml"
        config_file.write_text(
            f'[[repos]]\npath = "{repo_a.as_posix()}"\nalias = "dup"\n\n'
            f'[[repos]]\npath = "{repo_b.as_posix()}"\nalias = "dup"\n',
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        assert len(cfg.repos) == 1
        assert cfg.repos[0].path == str(repo_a.resolve())

    def test_load_config_no_git_dir(self, tmp_path):
        """Repos without .git or .code-review-graph are skipped."""
        bare = tmp_path / "bare-dir"
        bare.mkdir()

        config_file = tmp_path / "watch.toml"
        config_file.write_text(
            f'[[repos]]\npath = "{bare.as_posix()}"\nalias = "bare"\n',
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        assert len(cfg.repos) == 0

    def test_serialize_roundtrip(self, tmp_path):
        """save then load produces the same config."""
        repo = tmp_path / "roundtrip"
        repo.mkdir()
        (repo / ".git").mkdir()

        original = DaemonConfig(
            session_name="rt-session",
            log_dir=tmp_path / "rt-logs",
            poll_interval=7,
            repos=[WatchRepo(path=str(repo.resolve()), alias="rt")],
        )
        config_file = tmp_path / "roundtrip.toml"
        save_config(original, config_file)
        loaded = load_config(config_file)

        assert loaded.session_name == original.session_name
        assert loaded.log_dir == original.log_dir
        assert loaded.poll_interval == original.poll_interval
        assert len(loaded.repos) == 1
        assert loaded.repos[0].alias == "rt"
        assert loaded.repos[0].path == str(repo.resolve())

    def test_serialize_toml_escapes_backslashes_and_quotes(self):
        """Windows paths and quotes must survive serialize -> parse."""
        import tomllib

        config = DaemonConfig(
            session_name='quo"ted',
            log_dir=Path(r"C:\Users\example\logs"),
            poll_interval=2,
            repos=[WatchRepo(path=r"C:\Users\example\repo", alias="win")],
        )
        parsed = tomllib.loads(_serialize_toml(config))
        assert parsed["daemon"]["session_name"] == 'quo"ted'
        assert parsed["daemon"]["log_dir"] == str(Path(r"C:\Users\example\logs"))
        assert parsed["repos"][0]["path"] == r"C:\Users\example\repo"

    def test_serialize_toml_escapes_control_characters(self):
        """TOML-forbidden control characters must survive serialize -> parse."""
        import tomllib

        weird = "line1\nline2\ttabbed\x01ctrl\x7fdel"
        config = DaemonConfig(
            session_name=weird,
            log_dir=Path("logs"),
            poll_interval=2,
            repos=[WatchRepo(path="repo", alias="a\rb")],
        )
        parsed = tomllib.loads(_serialize_toml(config))
        assert parsed["daemon"]["session_name"] == weird
        assert parsed["repos"][0]["alias"] == "a\rb"

    def test_add_repo_to_config(self, tmp_path):
        """add_repo_to_config adds a repo and saves."""
        repo = tmp_path / "new-repo"
        repo.mkdir()
        (repo / ".git").mkdir()

        config_file = tmp_path / "watch.toml"
        # start empty
        config_file.write_text("[daemon]\n", encoding="utf-8")

        cfg = add_repo_to_config(str(repo), alias="fresh", config_path=config_file)
        assert len(cfg.repos) == 1
        assert cfg.repos[0].alias == "fresh"

        # Verify persisted
        reloaded = load_config(config_file)
        assert len(reloaded.repos) == 1

    def test_add_repo_duplicate(self, tmp_path):
        """Adding an existing repo path is a no-op."""
        repo = tmp_path / "dup-repo"
        repo.mkdir()
        (repo / ".git").mkdir()

        config_file = tmp_path / "watch.toml"
        config_file.write_text("[daemon]\n", encoding="utf-8")

        add_repo_to_config(str(repo), alias="first", config_path=config_file)
        cfg = add_repo_to_config(str(repo), alias="second", config_path=config_file)
        assert len(cfg.repos) == 1
        assert cfg.repos[0].alias == "first"

    def test_add_repo_duplicate_alias(self, tmp_path):
        """Adding a repo with an alias already in use raises ValueError."""
        repo_a = tmp_path / "repo-a"
        repo_a.mkdir()
        (repo_a / ".git").mkdir()

        repo_b = tmp_path / "repo-b"
        repo_b.mkdir()
        (repo_b / ".git").mkdir()

        config_file = tmp_path / "watch.toml"
        config_file.write_text("[daemon]\n", encoding="utf-8")

        add_repo_to_config(str(repo_a), alias="taken", config_path=config_file)
        original_config = config_file.read_text(encoding="utf-8")

        with pytest.raises(ValueError, match="already in use"):
            add_repo_to_config(str(repo_b), alias="taken", config_path=config_file)

        assert config_file.read_text(encoding="utf-8") == original_config

    def test_remove_repo_by_path(self, sample_config_file):
        """Removes a repo by its path."""
        cfg = load_config(sample_config_file)
        path_to_remove = cfg.repos[0].path

        updated = remove_repo_from_config(path_to_remove, config_path=sample_config_file)
        assert len(updated.repos) == 1
        assert updated.repos[0].alias == "beta"

    def test_remove_repo_by_alias(self, sample_config_file):
        """Removes a repo by its alias."""
        updated = remove_repo_from_config("alpha", config_path=sample_config_file)
        assert len(updated.repos) == 1
        assert updated.repos[0].alias == "beta"

    def test_remove_repo_not_found(self, sample_config_file):
        """Removing a non-existent repo is a no-op with warning."""
        original = load_config(sample_config_file)
        updated = remove_repo_from_config("nonexistent", config_path=sample_config_file)
        assert len(updated.repos) == len(original.repos)

    @staticmethod
    def _config_with_offline_repo(tmp_path):
        """watch.toml with comments, a live repo and one on an unmounted drive."""
        for name in ("repo-a", "repo-b"):
            (tmp_path / name / ".git").mkdir(parents=True)
        config = tmp_path / "watch.toml"
        config.write_text(
            "# my watch list\n"
            "[daemon]\n"
            "poll_interval = 5   # slower polling\n"
            "\n"
            "# work repo\n"
            "[[repos]]\n"
            f'path = "{(tmp_path / "repo-a").as_posix()}"\n'
            'alias = "alpha"\n'
            "\n"
            "# external drive, often unmounted\n"
            "[[repos]]\n"
            f'path = "{(tmp_path / "offline").as_posix()}"\n'
            'alias = "mono"\n',
            encoding="utf-8",
        )
        return config

    def test_add_repo_keeps_unloaded_entries_and_comments(self, tmp_path):
        """add only appends; a repo the daemon skips today stays in the file."""
        config = self._config_with_offline_repo(tmp_path)
        before = config.read_text(encoding="utf-8")

        cfg = add_repo_to_config(str(tmp_path / "repo-b"), config_path=config)

        assert [r.alias for r in cfg.repos] == ["alpha", "repo-b"]
        after = config.read_text(encoding="utf-8")
        assert after.startswith(before)
        assert [r["alias"] for r in tomllib.loads(after)["repos"]] == ["alpha", "mono", "repo-b"]

    def test_remove_repo_keeps_unloaded_entries_and_comments(self, tmp_path):
        """remove deletes only its own [[repos]] table and the comment above it."""
        config = self._config_with_offline_repo(tmp_path)

        cfg = remove_repo_from_config("alpha", config_path=config)

        assert cfg.repos == []
        assert config.read_text(encoding="utf-8") == (
            "# my watch list\n"
            "[daemon]\n"
            "poll_interval = 5   # slower polling\n"
            "\n"
            "# external drive, often unmounted\n"
            "[[repos]]\n"
            f'path = "{(tmp_path / "offline").as_posix()}"\n'
            'alias = "mono"\n'
        )

    def test_add_repo_refuses_alias_of_a_skipped_repo(self, tmp_path):
        """A repo the daemon skips today still owns its alias."""
        config = self._config_with_offline_repo(tmp_path)
        before = config.read_text(encoding="utf-8")

        with pytest.raises(ValueError, match="'mono' is already in use"):
            add_repo_to_config(str(tmp_path / "repo-b"), alias="mono", config_path=config)

        assert config.read_text(encoding="utf-8") == before

    def test_add_repo_already_listed_but_skipped_is_not_added_twice(self, tmp_path):
        """A repo skipped for a clashing alias is not written a second time."""
        for name in ("repo-a", "repo-b"):
            (tmp_path / name / ".git").mkdir(parents=True)
        config = tmp_path / "watch.toml"
        config.write_text(
            "[[repos]]\n"
            f'path = "{(tmp_path / "repo-a").as_posix()}"\n'
            'alias = "same"\n'
            "\n"
            "[[repos]]\n"
            f'path = "{(tmp_path / "repo-b").as_posix()}"\n'
            'alias = "same"\n',
            encoding="utf-8",
        )
        before = config.read_text(encoding="utf-8")

        add_repo_to_config(str(tmp_path / "repo-b"), alias="other", config_path=config)

        assert config.read_text(encoding="utf-8") == before

    @pytest.mark.parametrize("by_path", [False, True])
    def test_remove_repo_the_daemon_skips(self, tmp_path, by_path):
        """A repo on a drive that isn't mounted can be removed by alias or path."""
        config = self._config_with_offline_repo(tmp_path)
        target = str(tmp_path / "offline") if by_path else "mono"

        cfg = remove_repo_from_config(target, config_path=config)

        assert [r.alias for r in cfg.repos] == ["alpha"]
        after = config.read_text(encoding="utf-8")
        assert [r["alias"] for r in tomllib.loads(after)["repos"]] == ["alpha"]
        assert "# work repo" in after
        assert "external drive" not in after

    def test_remove_watched_repo_keeps_skipped_repo_with_same_alias(self, tmp_path):
        """Removing the watched 'mono' leaves a skipped entry of that name alone."""
        (tmp_path / "repo-a" / ".git").mkdir(parents=True)
        offline = (tmp_path / "offline").as_posix()
        config = tmp_path / "watch.toml"
        config.write_text(
            "[[repos]]\n"
            f'path = "{offline}"\n'
            'alias = "mono"\n'
            "\n"
            "[[repos]]\n"
            f'path = "{(tmp_path / "repo-a").as_posix()}"\n'
            'alias = "mono"\n',
            encoding="utf-8",
        )

        remove_repo_from_config("mono", config_path=config)

        repos = tomllib.loads(config.read_text(encoding="utf-8"))["repos"]
        assert repos == [{"path": offline, "alias": "mono"}]

    def test_rewrite_of_inline_repos_array_logs_warning(self, tmp_path, caplog):
        """Falling back to a full rewrite says the comments are gone."""
        (tmp_path / "repo-b" / ".git").mkdir(parents=True)
        config = tmp_path / "watch.toml"
        offline = (tmp_path / "offline").as_posix()
        config.write_text(
            f'# mine\nrepos = [{{path = "{offline}", alias = "mono"}}]\n', encoding="utf-8"
        )

        with caplog.at_level(logging.WARNING, logger="code_review_graph.daemon"):
            add_repo_to_config(str(tmp_path / "repo-b"), config_path=config)

        assert "comments" in caplog.text
        assert "# mine" not in config.read_text(encoding="utf-8")

    def test_in_place_edit_logs_no_warning(self, tmp_path, caplog):
        """An edit that keeps the file as written does not warn."""
        config = self._config_with_offline_repo(tmp_path)

        with caplog.at_level(logging.WARNING, logger="code_review_graph.daemon"):
            add_repo_to_config(str(tmp_path / "repo-b"), config_path=config)
            remove_repo_from_config("repo-b", config_path=config)

        assert "comments" not in caplog.text

    def test_add_repo_to_inline_repos_array_keeps_entries(self, tmp_path):
        """A layout that can't be edited in place is rewritten without losing repos."""
        (tmp_path / "repo-b" / ".git").mkdir(parents=True)
        config = tmp_path / "watch.toml"
        offline = (tmp_path / "offline").as_posix()
        config.write_text(f'repos = [{{path = "{offline}", alias = "mono"}}]\n', encoding="utf-8")

        add_repo_to_config(str(tmp_path / "repo-b"), config_path=config)

        repos = tomllib.loads(config.read_text(encoding="utf-8"))["repos"]
        assert [(r["path"], r["alias"]) for r in repos] == [
            (offline, "mono"),
            (str((tmp_path / "repo-b").resolve()), "repo-b"),
        ]


# ===========================================================================
# PID Management Tests
# ===========================================================================


class TestPIDManagement:
    def test_write_read_pid(self, pid_path):
        """write then read returns the same PID."""
        write_pid(42, pid_path)
        assert read_pid(pid_path) == 42

    def test_read_pid_missing(self, pid_path):
        """Returns None when PID file does not exist."""
        assert read_pid(pid_path) is None

    def test_read_pid_invalid(self, pid_path):
        """Corrupt file returns None."""
        pid_path.write_text("not-a-number", encoding="utf-8")
        assert read_pid(pid_path) is None

    def test_clear_pid(self, pid_path):
        """Removes the PID file."""
        write_pid(99, pid_path)
        assert pid_path.exists()
        clear_pid(pid_path)
        assert not pid_path.exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX os.kill branch")
    @patch("os.kill")
    def test_is_daemon_running_alive(self, mock_kill, pid_path):
        """os.kill(pid, 0) succeeds — daemon is running."""
        write_pid(1234, pid_path)
        mock_kill.return_value = None  # no exception = process exists
        assert is_daemon_running(pid_path) is True
        mock_kill.assert_called_once_with(1234, 0)

    @patch("code_review_graph.daemon.pid_alive", return_value=False)
    def test_is_daemon_running_dead(self, mock_alive, pid_path):
        """A dead PID clears the stale PID file and returns False.

        pid_alive is patched at the module seam rather than os.kill: on
        Windows the liveness check goes through OpenProcess, so an os.kill
        mock is bypassed and the test would probe the runner's real PID
        space, where small PIDs like 9999 are routinely reused (flaked in
        CI). The os.kill mapping itself is covered by TestPidAlive.
        """
        write_pid(9999, pid_path)
        assert is_daemon_running(pid_path) is False
        # Stale PID file should be cleaned up
        assert not pid_path.exists()
        mock_alive.assert_called_once_with(9999)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX os.kill branch")
    @patch("os.kill", side_effect=OSError(87, "The parameter is incorrect"))
    def test_is_daemon_running_oserror_treated_as_not_alive(self, mock_kill, pid_path):
        """Regression #511: a bare OSError must not propagate out.

        On Windows ``os.kill(pid, 0)`` raises OSError(WinError 87) for alive
        PIDs outside the caller's console group; the liveness helper must
        swallow unexpected OSErrors instead of crashing ``daemon status``.
        """
        write_pid(4321, pid_path)
        assert is_daemon_running(pid_path) is False
        # Treated as not-alive — stale PID file cleaned up
        assert not pid_path.exists()


# ===========================================================================
# pid_alive Tests (#511)
# ===========================================================================


class TestPidAlive:
    def test_pid_alive_for_live_pid(self):
        """The current process is always alive."""
        from code_review_graph.daemon import pid_alive

        assert pid_alive(os.getpid()) is True

    def test_pid_alive_for_dead_pid(self):
        """A reaped child process is reported dead."""
        import subprocess

        from code_review_graph.daemon import pid_alive

        proc = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc.wait(timeout=30)
        assert pid_alive(proc.pid) is False

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX os.kill branch")
    @patch("os.kill", side_effect=PermissionError)
    def test_pid_alive_permission_error_means_alive(self, mock_kill):
        """EPERM means the process exists but is owned by another user."""
        from code_review_graph.daemon import pid_alive

        assert pid_alive(12345) is True

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX os.kill branch")
    @patch("os.kill", side_effect=OSError(87, "The parameter is incorrect"))
    def test_pid_alive_unexpected_oserror_means_not_alive(self, mock_kill):
        """Regression #511: unexpected OSError is not-alive-safe, no crash."""
        from code_review_graph.daemon import pid_alive

        assert pid_alive(12345) is False


class _FakeKernel32:
    """Drives the win32 liveness logic without a real kernel32."""

    def __init__(self, handle=0, wait_result=0x102, last_error=0):
        self._handle = handle
        self._wait_result = wait_result
        self._last_error = last_error
        self.open_calls: list[tuple] = []
        self.wait_calls: list[tuple] = []
        self.closed: list = []

    def OpenProcess(self, access, inherit, pid):  # noqa: N802 - Win32 name
        self.open_calls.append((access, inherit, pid))
        return self._handle

    def WaitForSingleObject(self, handle, timeout_ms):  # noqa: N802
        self.wait_calls.append((handle, timeout_ms))
        return self._wait_result

    def CloseHandle(self, handle):  # noqa: N802
        self.closed.append(handle)
        return 1

    def GetLastError(self):  # noqa: N802
        return self._last_error


class TestPidAliveWindows:
    """Unit tests for the factored win32 branch (runs on any platform)."""

    def test_alive_when_wait_times_out(self):
        """Valid handle + WAIT_TIMEOUT (0x102) means the process is alive."""
        from code_review_graph.daemon import _pid_alive_windows

        kernel32 = _FakeKernel32(handle=1234, wait_result=0x102)
        assert _pid_alive_windows(4242, kernel32) is True
        # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, no inherit, the pid
        assert kernel32.open_calls == [(0x1000 | 0x00100000, False, 4242)]
        assert kernel32.wait_calls == [(1234, 0)]
        # The handle must always be closed
        assert kernel32.closed == [1234]

    def test_dead_when_handle_is_signaled(self):
        """Valid handle + WAIT_OBJECT_0 (0x0) means the process exited."""
        from code_review_graph.daemon import _pid_alive_windows

        kernel32 = _FakeKernel32(handle=1234, wait_result=0x0)
        assert _pid_alive_windows(4242, kernel32) is False
        assert kernel32.closed == [1234]

    def test_alive_when_wait_fails(self, caplog):
        """WAIT_FAILED cannot prove death, and records the Win32 error."""
        from code_review_graph.daemon import _pid_alive_windows

        kernel32 = _FakeKernel32(handle=1234, wait_result=0xFFFFFFFF, last_error=6)
        with caplog.at_level("DEBUG", logger="code_review_graph.daemon"):
            assert _pid_alive_windows(4242, kernel32) is True
        assert "WaitForSingleObject on PID 4242 failed (error 6)" in caplog.text
        assert kernel32.closed == [1234]

    def test_pid_alive_declares_win32_function_prototypes(self, monkeypatch):
        """ctypes uses pointer-width HANDLEs and unsigned DWORD wait results."""
        import ctypes
        from ctypes import wintypes

        from code_review_graph.daemon import pid_alive

        kernel32 = MagicMock()
        kernel32.OpenProcess.return_value = 1234
        kernel32.WaitForSingleObject.return_value = 0x102
        kernel32.CloseHandle.return_value = 1
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(ctypes, "WinDLL", MagicMock(return_value=kernel32), raising=False)
        monkeypatch.setattr(ctypes, "get_last_error", MagicMock(return_value=0), raising=False)

        assert pid_alive(4242) is True
        assert kernel32.OpenProcess.argtypes == (
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        )
        assert kernel32.OpenProcess.restype is wintypes.HANDLE
        assert kernel32.WaitForSingleObject.argtypes == (wintypes.HANDLE, wintypes.DWORD)
        assert kernel32.WaitForSingleObject.restype is wintypes.DWORD
        assert kernel32.CloseHandle.argtypes == (wintypes.HANDLE,)
        assert kernel32.CloseHandle.restype is wintypes.BOOL

    def test_alive_on_access_denied(self):
        """NULL handle + ERROR_ACCESS_DENIED (5) means alive (other user)."""
        from code_review_graph.daemon import _pid_alive_windows

        kernel32 = _FakeKernel32(handle=0, last_error=5)
        assert _pid_alive_windows(4242, kernel32) is True
        # Nothing to close when OpenProcess failed
        assert kernel32.closed == []

    def test_dead_on_other_open_error(self):
        """NULL handle + ERROR_INVALID_PARAMETER (87) means the PID is gone."""
        from code_review_graph.daemon import _pid_alive_windows

        kernel32 = _FakeKernel32(handle=0, last_error=87)
        assert _pid_alive_windows(4242, kernel32) is False
        assert kernel32.closed == []

    def test_injected_get_last_error_wins(self):
        """An explicit get_last_error callable overrides kernel32.GetLastError."""
        from code_review_graph.daemon import _pid_alive_windows

        kernel32 = _FakeKernel32(handle=0, last_error=87)
        assert _pid_alive_windows(4242, kernel32, get_last_error=lambda: 5) is True


# ===========================================================================
# WatchDaemon Tests (mock subprocess.Popen)
# ===========================================================================


class TestWatchDaemon:
    @pytest.fixture()
    def daemon_env(self, tmp_path, monkeypatch):
        """Set up a WatchDaemon with temp repos and graph.db stubs."""
        # start() watches the config file. The native observer (FSEvents on
        # macOS) can crash with SIGBUS when tests start and stop it back to
        # back, so use the polling one, which needs no native code.
        from watchdog.observers.polling import PollingObserver

        monkeypatch.setattr(
            "watchdog.observers.Observer", lambda: PollingObserver(timeout=0.05)
        )

        repo_a = tmp_path / "repo-a"
        repo_a.mkdir()
        (repo_a / ".git").mkdir()
        (repo_a / ".code-review-graph").mkdir()
        # Create graph.db so _initial_build is skipped
        (repo_a / ".code-review-graph" / "graph.db").touch()

        repo_b = tmp_path / "repo-b"
        repo_b.mkdir()
        (repo_b / ".git").mkdir()
        (repo_b / ".code-review-graph").mkdir()
        (repo_b / ".code-review-graph" / "graph.db").touch()

        config = DaemonConfig(
            session_name="test-sess",
            log_dir=tmp_path / "logs",
            poll_interval=1,
            repos=[
                WatchRepo(path=str(repo_a), alias="alpha"),
                WatchRepo(path=str(repo_b), alias="beta"),
            ],
        )
        config_file = tmp_path / "watch.toml"
        save_config(config, config_file)

        daemon = WatchDaemon(config=config, config_path=config_file)
        if daemon._windows_job is not None:
            daemon._windows_job.close()
            daemon._windows_job = None

        return {
            "daemon": daemon,
            "config": config,
            "tmp_path": tmp_path,
            "repo_a": repo_a,
            "repo_b": repo_b,
            "config_file": config_file,
        }

    def test_sigterm_handler_stops_daemon_and_exits(self, daemon_env):
        daemon = daemon_env["daemon"]
        handlers = {}

        with (
            patch(
                "code_review_graph.daemon.signal.signal",
                side_effect=lambda sig, handler: handlers.__setitem__(sig, handler),
            ),
            patch.object(daemon, "stop") as stop,
        ):
            daemon._setup_signal_handlers()
            with pytest.raises(SystemExit) as exc_info:
                handlers[signal.SIGTERM](signal.SIGTERM, None)

        assert exc_info.value.code == 0
        stop.assert_called_once_with()

    @patch("code_review_graph.daemon.subprocess.Popen")
    @patch("code_review_graph.registry.Registry")
    def test_start_watches_the_config_with_the_polling_observer(
        self, mock_registry_cls, mock_popen, daemon_env
    ):
        """The native observer (FSEvents on macOS) crashed the suite with
        SIGBUS when tests started and stopped it back to back (crg-799)."""
        from watchdog.observers.polling import PollingObserver

        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc

        daemon = daemon_env["daemon"]
        daemon.start()
        try:
            assert isinstance(daemon._config_watcher._observer, PollingObserver)
        finally:
            daemon.stop()

    @patch("code_review_graph.daemon.subprocess.Popen")
    @patch("code_review_graph.registry.Registry")
    def test_start_spawns_children(self, mock_registry_cls, mock_popen, daemon_env):
        """start() spawns a Popen child per repo."""
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc

        daemon = daemon_env["daemon"]
        daemon.start()
        try:
            # One Popen call per repo
            assert mock_popen.call_count == 2
            # Children are tracked
            assert len(daemon._children) == 2
            assert "alpha" in daemon._children
            assert "beta" in daemon._children
        finally:
            daemon.stop()

    @patch("code_review_graph.daemon.subprocess.Popen")
    @patch("code_review_graph.registry.Registry")
    def test_start_assigns_children_to_windows_job(self, mock_registry_cls, mock_popen, daemon_env):
        """Windows watcher children are attached before they are tracked."""
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc

        daemon = daemon_env["daemon"]
        job = MagicMock()
        daemon._windows_job = job

        daemon.start()
        try:
            assert job.assign.call_count == 2
            assert [call.args[0] for call in job.assign.call_args_list] == [
                mock_proc,
                mock_proc,
            ]
        finally:
            daemon.stop()

    @patch("code_review_graph.daemon.subprocess.Popen")
    def test_start_watcher_assignment_failure_terminates_alive_process(
        self, mock_popen, daemon_env
    ):
        """A live watcher is terminated when Windows Job assignment fails."""
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc

        daemon = daemon_env["daemon"]
        daemon._windows_job = MagicMock()
        daemon._windows_job.assign.side_effect = OSError("job assignment failed")

        daemon._start_watcher(daemon_env["config"].repos[0])

        mock_proc.terminate.assert_called_once_with()
        mock_proc.wait.assert_called_once_with(timeout=5)
        assert "alpha" not in daemon._children

    @patch("code_review_graph.daemon.subprocess.Popen")
    def test_health_loop_continues_after_assignment_cleanup_os_errors(self, mock_popen, daemon_env):
        """Cleanup errors do not stop later health checks or leak the log handle."""
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        mock_proc.terminate.side_effect = PermissionError("access denied")
        mock_proc.kill.side_effect = OSError("kill failed")
        mock_popen.return_value = mock_proc

        daemon = daemon_env["daemon"]
        repo = daemon_env["config"].repos[0]
        daemon._current_repos = {repo.alias: repo}
        daemon._windows_job = MagicMock()
        daemon._windows_job.assign.side_effect = OSError("job assignment failed")
        daemon._health_stop = MagicMock()
        daemon._health_stop.is_set.side_effect = [False, False, False, False, False, True]
        log_fd = MagicMock()

        with (
            patch("builtins.open", return_value=log_fd),
            patch.object(daemon, "_save_state"),
            patch.object(daemon, "_check_health", wraps=daemon._check_health) as check_health,
        ):
            daemon._health_loop()

        mock_proc.terminate.assert_called_once_with()
        mock_proc.kill.assert_called_once_with()
        log_fd.close.assert_called_once_with()
        assert check_health.call_count == 2
        assert "alpha" not in daemon._children

    @patch("code_review_graph.daemon.subprocess.Popen")
    def test_start_watcher_assignment_failure_kills_after_terminate_timeout(
        self, mock_popen, daemon_env
    ):
        """A watcher is killed when graceful cleanup times out."""
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        mock_proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="watcher", timeout=5),
            None,
        ]
        mock_popen.return_value = mock_proc

        daemon = daemon_env["daemon"]
        daemon._windows_job = MagicMock()
        daemon._windows_job.assign.side_effect = OSError("job assignment failed")

        daemon._start_watcher(daemon_env["config"].repos[0])

        mock_proc.terminate.assert_called_once_with()
        mock_proc.kill.assert_called_once_with()
        assert mock_proc.wait.call_count == 2
        assert all(call.kwargs == {"timeout": 5} for call in mock_proc.wait.call_args_list)
        assert "alpha" not in daemon._children

    @patch("code_review_graph.daemon.subprocess.Popen")
    def test_start_watcher_assignment_failure_does_not_terminate_dead_process(
        self, mock_popen, daemon_env
    ):
        """A watcher that already exited is not terminated after assignment failure."""
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = 1
        mock_popen.return_value = mock_proc

        daemon = daemon_env["daemon"]
        daemon._windows_job = MagicMock()
        daemon._windows_job.assign.side_effect = OSError("job assignment failed")

        daemon._start_watcher(daemon_env["config"].repos[0])

        mock_proc.terminate.assert_not_called()
        assert "alpha" not in daemon._children

    @patch("code_review_graph.daemon.subprocess.Popen")
    def test_start_watcher_assignment_failure_handles_kill_wait_timeout(
        self, mock_popen, daemon_env, caplog
    ):
        """A second cleanup timeout after kill does not escape watcher startup."""
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None
        mock_proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="watcher", timeout=5),
            subprocess.TimeoutExpired(cmd="watcher", timeout=5),
        ]
        mock_popen.return_value = mock_proc

        daemon = daemon_env["daemon"]
        daemon._windows_job = MagicMock()
        daemon._windows_job.assign.side_effect = OSError("job assignment failed")
        log_fd = MagicMock()

        with patch("builtins.open", return_value=log_fd):
            daemon._start_watcher(daemon_env["config"].repos[0])

        mock_proc.terminate.assert_called_once_with()
        mock_proc.kill.assert_called_once_with()
        assert mock_proc.wait.call_count == 2
        assert "alpha" not in daemon._children
        log_fd.close.assert_called_once_with()
        assert "remained alive after SIGKILL" in caplog.text

    @patch("code_review_graph.daemon.subprocess.Popen")
    @patch("code_review_graph.registry.Registry")
    def test_start_registers_repos(self, mock_registry_cls, mock_popen, daemon_env):
        """start() calls Registry.register for each repo."""
        mock_proc = MagicMock()
        mock_proc.pid = 100
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc

        daemon = daemon_env["daemon"]
        mock_registry = mock_registry_cls.return_value

        daemon.start()
        try:
            assert mock_registry.register.call_count == 2
            aliases = {c.kwargs["alias"] for c in mock_registry.register.call_args_list}
            assert aliases == {"alpha", "beta"}
        finally:
            daemon.stop()

    def test_reconcile_add(self, daemon_env):
        """New repo in config is registered, built if needed, and spawned."""
        daemon = daemon_env["daemon"]
        config = daemon_env["config"]
        daemon._state_path = daemon_env["tmp_path"] / "daemon-state.json"

        # Simulate initial state with only alpha
        mock_alpha = MagicMock()
        mock_alpha.pid = 100
        mock_alpha.poll.return_value = None
        daemon._current_repos = {"alpha": config.repos[0]}
        daemon._children = {"alpha": mock_alpha}

        # Remove graph.db for beta so _initial_build is triggered
        beta_db = Path(config.repos[1].path) / ".code-review-graph" / "graph.db"
        beta_db.unlink()

        with (
            patch("code_review_graph.daemon.subprocess.Popen") as mock_popen,
            patch("code_review_graph.daemon.subprocess.run") as mock_run,
            patch("code_review_graph.registry.Registry") as mock_registry_cls,
        ):
            mock_new = MagicMock()
            mock_new.pid = 999
            mock_popen.return_value = mock_new

            mock_run.return_value = MagicMock(returncode=0)
            mock_registry = mock_registry_cls.return_value

            # Reconcile with full config (alpha + beta)
            daemon.reconcile(config)

            # beta should have been registered in the registry
            mock_registry.register.assert_called_once_with(config.repos[1].path, alias="beta")

            # beta should have been built (no graph.db)
            assert mock_run.call_count == 1

            # beta should have been spawned
            assert mock_popen.call_count == 1
            assert "beta" in daemon._children

    def test_reconcile_add_skips_build_when_db_exists(self, daemon_env):
        """New repo with existing graph.db is registered and spawned without building."""
        daemon = daemon_env["daemon"]
        config = daemon_env["config"]
        daemon._state_path = daemon_env["tmp_path"] / "daemon-state.json"

        # Simulate initial state with only alpha
        mock_alpha = MagicMock()
        mock_alpha.pid = 100
        mock_alpha.poll.return_value = None
        daemon._current_repos = {"alpha": config.repos[0]}
        daemon._children = {"alpha": mock_alpha}

        # beta already has graph.db (from fixture) — build should be skipped

        with (
            patch("code_review_graph.daemon.subprocess.Popen") as mock_popen,
            patch("code_review_graph.daemon.subprocess.run") as mock_run,
            patch("code_review_graph.registry.Registry") as mock_registry_cls,
        ):
            mock_new = MagicMock()
            mock_new.pid = 999
            mock_popen.return_value = mock_new

            mock_registry = mock_registry_cls.return_value

            # Reconcile with full config (alpha + beta)
            daemon.reconcile(config)

            # beta should have been registered
            mock_registry.register.assert_called_once_with(config.repos[1].path, alias="beta")

            # No build should have been triggered (graph.db exists)
            mock_run.assert_not_called()

            # beta should have been spawned
            assert mock_popen.call_count == 1
            assert "beta" in daemon._children

    def test_reconcile_remove(self, daemon_env):
        """Removed repo from config terminates the child process."""
        daemon = daemon_env["daemon"]
        config = daemon_env["config"]
        daemon._state_path = daemon_env["tmp_path"] / "daemon-state.json"

        # Current state has both repos
        mock_alpha = MagicMock()
        mock_alpha.pid = 100
        mock_alpha.poll.return_value = None
        mock_beta = MagicMock()
        mock_beta.pid = 200
        mock_beta.poll.return_value = None
        daemon._current_repos = {r.alias: r for r in config.repos}
        daemon._children = {"alpha": mock_alpha, "beta": mock_beta}

        # Reconcile with only alpha
        new_config = DaemonConfig(
            session_name=config.session_name,
            log_dir=config.log_dir,
            poll_interval=config.poll_interval,
            repos=[config.repos[0]],
        )
        daemon.reconcile(new_config)

        mock_beta.terminate.assert_called_once()
        assert "beta" not in daemon._children
        assert "beta" not in daemon._current_repos

    def test_reconcile_noop(self, daemon_env):
        """No changes means no processes started or stopped."""
        daemon = daemon_env["daemon"]
        config = daemon_env["config"]
        daemon._state_path = daemon_env["tmp_path"] / "daemon-state.json"

        mock_alpha = MagicMock()
        mock_alpha.pid = 100
        mock_alpha.poll.return_value = None
        mock_beta = MagicMock()
        mock_beta.pid = 200
        mock_beta.poll.return_value = None
        daemon._current_repos = {r.alias: r for r in config.repos}
        daemon._children = {"alpha": mock_alpha, "beta": mock_beta}

        with patch("code_review_graph.daemon.subprocess.Popen") as mock_popen:
            daemon.reconcile(config)
            mock_popen.assert_not_called()
            mock_alpha.terminate.assert_not_called()
            mock_beta.terminate.assert_not_called()

    @staticmethod
    def _prepare_reconcile_path_change(daemon_env, tmp_path):
        daemon = daemon_env["daemon"]
        config = daemon_env["config"]
        daemon._state_path = daemon_env["tmp_path"] / "daemon-state.json"

        mock_alpha = MagicMock()
        mock_alpha.pid = 100
        mock_alpha.poll.return_value = None

        mock_beta = MagicMock()
        mock_beta.pid = 200
        mock_beta.poll.return_value = None

        daemon._current_repos = {r.alias: r for r in config.repos}
        daemon._children = {"alpha": mock_alpha, "beta": mock_beta}

        # A new repo directory for alpha with a different path (no graph.db).
        new_repo = tmp_path / "repo-a-v2"
        new_repo.mkdir()
        (new_repo / ".git").mkdir()

        updated_config = DaemonConfig(
            session_name=config.session_name,
            log_dir=config.log_dir,
            poll_interval=config.poll_interval,
            repos=[
                WatchRepo(path=str(new_repo), alias="alpha"),
                config.repos[1],
            ],
        )

        return daemon, mock_alpha, new_repo, updated_config

    def test_reconcile_update_path(self, daemon_env, tmp_path):
        """Same alias but different path = register, build if needed, terminate + new child."""
        daemon, mock_alpha, new_repo, updated_config = (
            self._prepare_reconcile_path_change(daemon_env, tmp_path)
        )

        with (
            patch("code_review_graph.daemon.subprocess.Popen") as mock_popen,
            patch("code_review_graph.daemon.subprocess.run") as mock_run,
            patch("code_review_graph.registry.Registry") as mock_registry_cls,
        ):
            mock_new = MagicMock()
            mock_new.pid = 777
            mock_popen.return_value = mock_new

            mock_run.return_value = MagicMock(returncode=0)
            mock_registry = mock_registry_cls.return_value

            daemon.reconcile(updated_config)

            # alpha should be registered at the new path
            mock_registry.register.assert_called_once_with(
                str(new_repo), alias="alpha"
            )

            # alpha should be built (new path has no graph.db)
            assert mock_run.call_count == 1

            # alpha should be terminated then respawned
            mock_alpha.terminate.assert_called_once()
            assert mock_popen.call_count == 1
            assert daemon._children["alpha"] is mock_new

    def test_status_with_children(self, daemon_env):
        """status() returns correct dict with child process info."""
        daemon = daemon_env["daemon"]
        config = daemon_env["config"]

        mock_alpha = MagicMock()
        mock_alpha.pid = 111
        mock_alpha.poll.return_value = None  # alive
        mock_beta = MagicMock()
        mock_beta.pid = 222
        mock_beta.poll.return_value = 1  # dead

        daemon._current_repos = {r.alias: r for r in config.repos}
        daemon._children = {"alpha": mock_alpha, "beta": mock_beta}

        result = daemon.status()
        assert result["session_name"] == "test-sess"
        assert result["running"] is True
        assert len(result["repos"]) == 2

        repo_map = {r["alias"]: r for r in result["repos"]}
        assert repo_map["alpha"]["alive"] is True
        assert repo_map["alpha"]["pid"] == 111
        assert repo_map["beta"]["alive"] is False
        assert repo_map["beta"]["pid"] == 222

    def test_check_health_restarts_dead(self, daemon_env):
        """_check_health restarts a child whose poll() returns non-None."""
        daemon = daemon_env["daemon"]
        config = daemon_env["config"]
        daemon._state_path = daemon_env["tmp_path"] / "daemon-state.json"

        mock_alpha = MagicMock()
        mock_alpha.pid = 100
        mock_alpha.poll.return_value = 1  # dead
        mock_beta = MagicMock()
        mock_beta.pid = 200
        mock_beta.poll.return_value = None  # alive

        daemon._current_repos = {r.alias: r for r in config.repos}
        daemon._children = {"alpha": mock_alpha, "beta": mock_beta}

        with patch("code_review_graph.daemon.subprocess.Popen") as mock_popen:
            mock_new = MagicMock()
            mock_new.pid = 555
            mock_popen.return_value = mock_new

            daemon._check_health()

            # alpha should be restarted, beta untouched
            assert mock_popen.call_count == 1
            assert daemon._children["alpha"] is mock_new
            assert daemon._children["beta"] is mock_beta

    def test_stop_terminates_all_children(self, daemon_env):
        """stop() calls terminate on all children."""
        daemon = daemon_env["daemon"]
        config = daemon_env["config"]

        mock_alpha = MagicMock()
        mock_alpha.poll.return_value = None
        mock_beta = MagicMock()
        mock_beta.poll.return_value = None

        daemon._current_repos = {r.alias: r for r in config.repos}
        daemon._children = {"alpha": mock_alpha, "beta": mock_beta}

        daemon.stop()

        mock_alpha.terminate.assert_called_once()
        mock_beta.terminate.assert_called_once()
        assert len(daemon._children) == 0
        assert len(daemon._current_repos) == 0

    def test_stop_closes_windows_job_when_child_termination_fails(self, daemon_env):
        """Job Object cleanup runs even when child termination raises."""
        daemon = daemon_env["daemon"]
        daemon._windows_job = MagicMock()
        daemon._terminate_child = MagicMock(side_effect=RuntimeError("cleanup failure"))
        daemon._children = {"alpha": MagicMock()}

        with pytest.raises(RuntimeError, match="cleanup failure"):
            daemon.stop()

        daemon._windows_job.close.assert_called_once_with()

    @patch("code_review_graph.daemon.subprocess.Popen")
    @patch("code_review_graph.registry.Registry")
    def test_start_persists_state(self, mock_registry_cls, mock_popen, daemon_env):
        """start() writes child PIDs to the state file on disk."""
        mock_proc_a = MagicMock()
        mock_proc_a.pid = 1001
        mock_proc_a.poll.return_value = None
        mock_proc_b = MagicMock()
        mock_proc_b.pid = 1002
        mock_proc_b.poll.return_value = None
        mock_popen.side_effect = [mock_proc_a, mock_proc_b]

        daemon = daemon_env["daemon"]
        state_path = daemon_env["tmp_path"] / "daemon-state.json"
        daemon._state_path = state_path

        daemon.start()
        try:
            state = load_state(state_path)
            assert state["alpha"]["pid"] == 1001
            assert state["beta"]["pid"] == 1002
        finally:
            daemon.stop()

    def test_health_check_updates_state(self, daemon_env):
        """_check_health persists updated PIDs after restarting a dead child."""
        daemon = daemon_env["daemon"]
        config = daemon_env["config"]
        state_path = daemon_env["tmp_path"] / "daemon-state.json"
        daemon._state_path = state_path

        mock_alpha = MagicMock()
        mock_alpha.pid = 2001
        mock_alpha.poll.return_value = 1  # dead
        mock_beta = MagicMock()
        mock_beta.pid = 2002
        mock_beta.poll.return_value = None  # alive

        daemon._current_repos = {r.alias: r for r in config.repos}
        daemon._children = {"alpha": mock_alpha, "beta": mock_beta}

        with patch("code_review_graph.daemon.subprocess.Popen") as mock_popen:
            mock_new = MagicMock()
            mock_new.pid = 3001
            mock_popen.return_value = mock_new

            daemon._check_health()

            state = load_state(state_path)
            assert state["alpha"]["pid"] == 3001
            assert state["beta"]["pid"] == 2002

    def test_status_from_state_reports_alive(self, daemon_env, tmp_path):
        """A fresh WatchDaemon can report status from persisted state file."""
        config = daemon_env["config"]
        state_path = tmp_path / "daemon-state.json"

        import json
        import os

        # Simulate a running daemon that persisted state with our own PID
        # (so os.kill(pid, 0) will succeed)
        our_pid = os.getpid()
        state = {
            "alpha": {"pid": our_pid, "path": config.repos[0].path},
            "beta": {"pid": our_pid, "path": config.repos[1].path},
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

        # Create a *fresh* WatchDaemon (like _handle_status does) with
        # the state path pointing to our persisted file
        fresh_daemon = WatchDaemon(config=config, config_path=daemon_env["config_file"])
        fresh_daemon._state_path = state_path

        result = fresh_daemon.status()
        repo_map = {r["alias"]: r for r in result["repos"]}

        # Bug: without the fix, both would show alive=False because
        # _children is empty on the fresh daemon instance
        assert repo_map["alpha"]["alive"] is True
        assert repo_map["beta"]["alive"] is True
        assert repo_map["alpha"]["pid"] == our_pid
        assert repo_map["beta"]["pid"] == our_pid


# ===========================================================================
# CLI Handler Tests
# ===========================================================================


class TestDaemonCLI:
    def test_handle_add_success(self, tmp_path):
        """_handle_add adds a repo and prints confirmation."""
        from code_review_graph.daemon_cli import _handle_add

        repo = tmp_path / "cli-repo"
        repo.mkdir()
        (repo / ".git").mkdir()

        args = MagicMock()
        args.path = str(repo)
        args.alias = "cli-alias"

        with (
            patch(
                "code_review_graph.daemon.add_repo_to_config",
            ) as mock_add,
            patch(
                "code_review_graph.daemon.is_daemon_running",
                return_value=False,
            ),
            patch("builtins.print") as mock_print,
        ):
            _handle_add(args)
            mock_add.assert_called_once_with(str(repo), alias="cli-alias")
            # Verify confirmation printed
            printed = " ".join(str(c) for c in mock_print.call_args_list)
            assert "cli-alias" in printed

    def test_handle_remove_success(self):
        """_handle_remove removes a repo and prints confirmation."""
        from code_review_graph.daemon_cli import _handle_remove

        args = MagicMock()
        args.path_or_alias = "some-alias"

        with (
            patch(
                "code_review_graph.daemon.repo_entry_count",
                side_effect=[1, 0],
            ),
            patch(
                "code_review_graph.daemon.remove_repo_from_config",
                return_value=DaemonConfig(repos=[]),
            ),
            patch(
                "code_review_graph.daemon.is_daemon_running",
                return_value=False,
            ),
            patch("builtins.print") as mock_print,
        ):
            _handle_remove(args)
            printed = " ".join(str(c) for c in mock_print.call_args_list)
            assert "some-alias" in printed

    def test_handle_remove_removes_a_repo_the_daemon_skips(self, tmp_path, monkeypatch):
        """A repo whose folder is gone can be removed, and the CLI says so."""
        from code_review_graph.daemon_cli import _handle_remove

        monkeypatch.setenv("CRG_HOME", str(tmp_path))
        config = tmp_path / "watch.toml"
        gone = (tmp_path / "gone").as_posix()
        config.write_text(f'[[repos]]\npath = "{gone}"\nalias = "old"\n', encoding="utf-8")
        args = MagicMock()
        args.path_or_alias = "old"

        with (
            patch("code_review_graph.daemon.is_daemon_running", return_value=False),
            patch("builtins.print") as mock_print,
        ):
            _handle_remove(args)

        assert "Removed repository: old" in str(mock_print.call_args_list)
        assert tomllib.loads(config.read_text(encoding="utf-8")).get("repos", []) == []

    def test_handle_remove_no_match_exits_1(self, tmp_path, monkeypatch):
        """A name that matches no entry leaves the file alone and exits 1."""
        from code_review_graph.daemon_cli import _handle_remove

        monkeypatch.setenv("CRG_HOME", str(tmp_path))
        config = tmp_path / "watch.toml"
        text = f'# keep me\n[[repos]]\npath = "{(tmp_path / "gone").as_posix()}"\n'
        config.write_text(text, encoding="utf-8")
        args = MagicMock()
        args.path_or_alias = "nope"

        with patch("builtins.print"), pytest.raises(SystemExit) as exc_info:
            _handle_remove(args)

        assert exc_info.value.code == 1
        assert config.read_text(encoding="utf-8") == text

    def test_handle_stop_not_running(self):
        """_handle_stop exits when daemon is not running."""
        from code_review_graph.daemon_cli import _handle_stop

        args = MagicMock()

        with (
            patch(
                "code_review_graph.daemon.is_daemon_running",
                return_value=False,
            ),
            patch("builtins.print"),
            pytest.raises(SystemExit) as exc_info,
        ):
            _handle_stop(args)

        assert exc_info.value.code == 1

    def test_handle_stop_retains_pid_when_forced_signal_does_not_kill(self):
        """Successful signal delivery is not proof that the daemon exited."""
        from code_review_graph.daemon_cli import _handle_stop

        args = MagicMock()
        pid = 4242
        windows_signal = MagicMock(spec=["SIGTERM"])
        windows_signal.SIGTERM = signal.SIGTERM

        with (
            patch("code_review_graph.daemon.is_daemon_running", return_value=True),
            patch("code_review_graph.daemon.read_pid", return_value=pid),
            patch(
                "code_review_graph.daemon.pid_alive",
                return_value=True,
            ) as mock_alive,
            patch("code_review_graph.daemon.clear_pid") as mock_clear_pid,
            patch("code_review_graph.daemon_cli.signal", windows_signal),
            patch("code_review_graph.daemon_cli.os.kill") as mock_kill,
            patch("code_review_graph.daemon_cli.time.sleep"),
            pytest.raises(SystemExit) as exc_info,
        ):
            _handle_stop(args)

        assert [entry.args for entry in mock_kill.call_args_list] == [
            (pid, signal.SIGTERM),
            (pid, signal.SIGTERM),
        ]
        assert mock_alive.call_count == 100
        mock_clear_pid.assert_not_called()
        assert exc_info.value.code == 1

    def test_handle_restart_windows_starts_after_process_exits(self):
        """A Windows restart continues to start after the old process exits."""
        from code_review_graph.daemon_cli import _handle_restart

        args = MagicMock()
        pid = 4242
        windows_signal = MagicMock(spec=["SIGTERM"])
        windows_signal.SIGTERM = signal.SIGTERM

        with (
            patch("code_review_graph.daemon.is_daemon_running", return_value=True),
            patch("code_review_graph.daemon.read_pid", return_value=pid),
            patch("code_review_graph.daemon.pid_alive", return_value=False) as mock_alive,
            patch("code_review_graph.daemon.clear_pid") as mock_clear_pid,
            patch("code_review_graph.daemon_cli.signal", windows_signal),
            patch("code_review_graph.daemon_cli.os.kill") as mock_kill,
            patch("code_review_graph.daemon_cli.time.sleep") as mock_sleep,
            patch("code_review_graph.daemon_cli._handle_start") as mock_start,
        ):
            _handle_restart(args)

        mock_kill.assert_called_once_with(pid, signal.SIGTERM)
        mock_alive.assert_called_once_with(pid)
        mock_sleep.assert_not_called()
        mock_clear_pid.assert_called_once_with()
        mock_start.assert_called_once_with(args)

    def test_handle_stop_keeps_pid_if_forced_stop_does_not_kill(self):
        """A still-live daemon must retain its PID file after failed escalation."""
        from code_review_graph.daemon_cli import _handle_stop

        args = MagicMock()
        pid = 4242

        with (
            patch("code_review_graph.daemon.is_daemon_running", return_value=True),
            patch("code_review_graph.daemon.read_pid", return_value=pid),
            patch("code_review_graph.daemon.pid_alive", return_value=True),
            patch("code_review_graph.daemon.clear_pid") as mock_clear_pid,
            patch(
                "code_review_graph.daemon_cli.os.kill",
                side_effect=[None, OSError("forced stop failed")],
            ),
            patch("code_review_graph.daemon_cli.time.sleep"),
            pytest.raises(OSError, match="forced stop failed"),
        ):
            _handle_stop(args)

        mock_clear_pid.assert_not_called()

    def test_handle_status_not_running(self):
        """_handle_status displays 'not running' when daemon is down."""
        from code_review_graph.daemon_cli import _handle_status

        args = MagicMock()
        cfg = DaemonConfig(repos=[])

        with (
            patch(
                "code_review_graph.daemon.is_daemon_running",
                return_value=False,
            ),
            patch(
                "code_review_graph.daemon.load_config",
                return_value=cfg,
            ),
            patch(
                "code_review_graph.daemon.read_pid",
                return_value=None,
            ),
            patch("builtins.print") as mock_print,
        ):
            _handle_status(args)
            printed = " ".join(str(c) for c in mock_print.call_args_list)
            assert "not running" in printed

    def test_handle_status_shows_alive_for_running_watchers(self, tmp_path):
        """_handle_status reports 'alive' for watchers whose PIDs are running.

        Regression test: previously _handle_status created a fresh WatchDaemon
        with an empty _children dict, so all repos appeared dead even when
        watcher processes were running.
        """
        import os

        from code_review_graph.daemon_cli import _handle_status

        repo = tmp_path / "my-repo"
        repo.mkdir()
        (repo / ".git").mkdir()

        args = MagicMock()
        our_pid = os.getpid()
        cfg = DaemonConfig(
            repos=[WatchRepo(path=str(repo), alias="myrepo")],
            log_dir=tmp_path / "logs",
        )

        state = {"myrepo": {"pid": our_pid, "path": str(repo)}}

        with (
            patch(
                "code_review_graph.daemon.is_daemon_running",
                return_value=True,
            ),
            patch(
                "code_review_graph.daemon.load_config",
                return_value=cfg,
            ),
            patch(
                "code_review_graph.daemon.read_pid",
                return_value=our_pid,
            ),
            patch(
                "code_review_graph.daemon.load_state",
                return_value=state,
            ),
            patch("builtins.print") as mock_print,
        ):
            _handle_status(args)
            printed = " ".join(str(c) for c in mock_print.call_args_list)
            assert "alive" in printed
            assert "dead" not in printed

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX os.kill branch")
    def test_handle_status_survives_oserror_from_liveness_check(self, tmp_path):
        """Regression #511: 'daemon status' must not crash on OSError.

        Before the fix, the child-liveness loop used bare ``os.kill(pid, 0)``
        catching only ProcessLookupError/PermissionError, so the OSError
        (WinError 87) Windows raises for alive PIDs crashed the command.
        """
        from code_review_graph.daemon_cli import _handle_status

        repo = tmp_path / "my-repo"
        repo.mkdir()
        (repo / ".git").mkdir()

        args = MagicMock()
        cfg = DaemonConfig(
            repos=[WatchRepo(path=str(repo), alias="myrepo")],
            log_dir=tmp_path / "logs",
        )
        state = {"myrepo": {"pid": 4242, "path": str(repo)}}

        with (
            patch(
                "code_review_graph.daemon.is_daemon_running",
                return_value=True,
            ),
            patch(
                "code_review_graph.daemon.load_config",
                return_value=cfg,
            ),
            patch(
                "code_review_graph.daemon.read_pid",
                return_value=os.getpid(),
            ),
            patch(
                "code_review_graph.daemon.load_state",
                return_value=state,
            ),
            patch(
                "os.kill",
                side_effect=OSError(87, "The parameter is incorrect"),
            ),
            patch("builtins.print") as mock_print,
        ):
            _handle_status(args)  # must not raise
            printed = " ".join(str(c) for c in mock_print.call_args_list)
            # OSError is not-alive-safe on POSIX, so the child shows dead
            assert "dead" in printed

    def test_handle_start_already_running(self):
        """_handle_start exits with error when daemon is already running."""
        from code_review_graph.daemon_cli import _handle_start

        args = MagicMock()
        args.foreground = False

        with (
            patch(
                "code_review_graph.daemon.is_daemon_running",
                return_value=True,
            ),
            patch("builtins.print"),
            pytest.raises(SystemExit) as exc_info,
        ):
            _handle_start(args)

        assert exc_info.value.code == 1

    def test_handle_start_foreground_sets_lifecycle_before_children(self):
        """Foreground mode owns a PID and handlers before spawning threads."""
        from code_review_graph.daemon_cli import _handle_start

        args = MagicMock(foreground=True)
        daemon = MagicMock()
        events: list[str] = []
        daemon._setup_signal_handlers.side_effect = lambda: events.append("signals")
        daemon.start.side_effect = lambda: events.append("start")
        daemon.run_forever.side_effect = lambda: events.append("run")
        daemon.stop.side_effect = lambda: events.append("stop")

        with (
            patch("code_review_graph.daemon.is_daemon_running", return_value=False),
            patch("code_review_graph.daemon.load_config", return_value=DaemonConfig()),
            patch("code_review_graph.daemon.WatchDaemon", return_value=daemon),
            patch(
                "code_review_graph.daemon.write_pid",
                side_effect=lambda: events.append("pid"),
            ),
        ):
            _handle_start(args)

        assert events == ["pid", "signals", "start", "run", "stop"]
        daemon.daemonize.assert_not_called()

    def test_handle_start_daemonizes_before_spawning_children(self):
        """POSIX daemonization must happen before watcher/background threads."""
        from code_review_graph.daemon_cli import _handle_start

        args = MagicMock(foreground=False)
        daemon = MagicMock()
        events: list[str] = []
        daemon.daemonize.side_effect = lambda: events.append("daemonize")
        daemon.start.side_effect = lambda: events.append("start")
        daemon.run_forever.side_effect = lambda: events.append("run")
        daemon.stop.side_effect = lambda: events.append("stop")

        with (
            patch("code_review_graph.daemon.is_daemon_running", return_value=False),
            patch("code_review_graph.daemon.load_config", return_value=DaemonConfig()),
            patch("code_review_graph.daemon.WatchDaemon", return_value=daemon),
        ):
            _handle_start(args)

        assert events == ["daemonize", "start", "run", "stop"]

    def test_handle_start_cleans_up_pid_when_startup_fails(self):
        from code_review_graph.daemon_cli import _handle_start

        args = MagicMock(foreground=True)
        daemon = MagicMock()
        daemon.start.side_effect = RuntimeError("watcher startup failed")

        with (
            patch("code_review_graph.daemon.is_daemon_running", return_value=False),
            patch("code_review_graph.daemon.load_config", return_value=DaemonConfig()),
            patch("code_review_graph.daemon.WatchDaemon", return_value=daemon),
            patch("code_review_graph.daemon.write_pid"),
            pytest.raises(RuntimeError, match="watcher startup failed"),
        ):
            _handle_start(args)

        daemon.stop.assert_called_once_with()

    def test_handle_logs_missing_file(self, tmp_path):
        """_handle_logs exits when log file does not exist."""
        from code_review_graph.daemon_cli import _handle_logs

        args = MagicMock()
        args.repo = None
        args.follow = False
        args.lines = 50

        cfg = DaemonConfig(log_dir=tmp_path / "no-logs")

        with (
            patch(
                "code_review_graph.daemon.load_config",
                return_value=cfg,
            ),
            patch("builtins.print"),
            pytest.raises(SystemExit) as exc_info,
        ):
            _handle_logs(args)

        assert exc_info.value.code == 1

    def test_handle_logs_reads_lines(self, tmp_path):
        """_handle_logs reads last N lines from log file."""
        from code_review_graph.daemon_cli import _handle_logs

        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        log_file = log_dir / "daemon.log"
        log_file.write_text("line1\nline2\nline3\nline4\nline5\n", encoding="utf-8")

        args = MagicMock()
        args.repo = None
        args.follow = False
        args.lines = 3

        cfg = DaemonConfig(log_dir=log_dir)

        with (
            patch(
                "code_review_graph.daemon.load_config",
                return_value=cfg,
            ),
            patch("builtins.print") as mock_print,
        ):
            _handle_logs(args)
            # Should have printed last 3 lines
            assert mock_print.call_count == 3
            printed_lines = [str(c.args[0]) for c in mock_print.call_args_list]
            assert printed_lines == ["line3", "line4", "line5"]


class TestStopClearsWatcherHealth:
    """A watcher killed outright cannot clear its own health file. See: #925, #1160

    That is every watcher on Windows, where ``crg-daemon stop`` ends the daemon
    with ``TerminateProcess`` and the Job Object takes the children with it, so
    none of the shutdown code runs. These use real processes so that the
    ``windows-native`` CI job drives the real Windows paths: a plain sleeping
    child has no signal handler, so killing one runs no cleanup anywhere.
    """

    @staticmethod
    def _dead_pid() -> int:
        proc = subprocess.Popen([sys.executable, "-c", ""])
        proc.wait(timeout=30)
        return proc.pid

    @staticmethod
    def _publish_health(repo: Path, pid: int) -> Path:
        """What a watch child publishes: its own PID and a fresh heartbeat."""
        from code_review_graph.daemon import watch_health_path

        path = watch_health_path(repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"pid": pid, "updated_at": time.time(), "observer_alive": True}),
            encoding="utf-8",
        )
        return path

    def _left_behind_by(self, tmp_path: Path, pid: int) -> tuple[Path, Path]:
        """A state file and a frozen health file for one watcher."""
        from code_review_graph.daemon import default_state_path

        repo = tmp_path / "repo"
        repo.mkdir()
        state = default_state_path()
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(
            json.dumps({"repo": {"pid": pid, "path": str(repo)}}), encoding="utf-8",
        )
        return self._publish_health(repo, pid), state

    def test_stop_clears_health_when_the_daemon_is_killed_outright(self, tmp_path, capsys):
        from code_review_graph.daemon import write_pid
        from code_review_graph.daemon_cli import _handle_stop

        health, state = self._left_behind_by(tmp_path, self._dead_pid())
        daemon = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            write_pid(daemon.pid)
            # Reap concurrently: an unreaped zombie reads as alive on POSIX.
            reaper = threading.Thread(target=daemon.wait, daemon=True)
            reaper.start()
            with patch("code_review_graph.daemon.is_daemon_running", return_value=True):
                _handle_stop(MagicMock())
            reaper.join(timeout=30)
        finally:
            if daemon.poll() is None:
                daemon.kill()
                daemon.wait()

        assert not health.exists()
        assert not state.exists()
        assert "Daemon stopped." in capsys.readouterr().out

    def test_stop_clears_health_when_the_daemon_is_already_gone(self, tmp_path, capsys):
        from code_review_graph.daemon import write_pid
        from code_review_graph.daemon_cli import _handle_stop

        health, state = self._left_behind_by(tmp_path, self._dead_pid())
        write_pid(self._dead_pid())
        with patch("code_review_graph.daemon.is_daemon_running", return_value=True):
            _handle_stop(MagicMock())

        assert not health.exists()
        assert not state.exists()
        assert "already gone" in capsys.readouterr().out

    def test_stop_stops_a_live_watcher_when_the_daemon_is_already_gone(self, tmp_path, capsys):
        from code_review_graph.daemon import write_pid
        from code_review_graph.daemon_cli import _handle_stop

        watcher = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            reaper = threading.Thread(target=watcher.wait, daemon=True)
            reaper.start()
            health, _state = self._left_behind_by(tmp_path, watcher.pid)
            write_pid(self._dead_pid())
            with (
                patch("code_review_graph.daemon.is_daemon_running", return_value=True),
                patch("code_review_graph.daemon.is_our_watcher", return_value=True),
            ):
                _handle_stop(MagicMock())
            reaper.join(timeout=30)
            assert watcher.poll() is not None
        finally:
            if watcher.poll() is None:
                watcher.kill()
                watcher.wait()

        assert not health.exists()
        assert "outlived the daemon" in capsys.readouterr().out

    def test_stop_with_no_daemon_clears_what_a_dead_one_left(self, tmp_path, capsys):
        from code_review_graph.daemon_cli import _handle_stop

        health, state = self._left_behind_by(tmp_path, self._dead_pid())

        with pytest.raises(SystemExit) as caught:
            _handle_stop(MagicMock())

        assert caught.value.code == 1
        assert "not running" in capsys.readouterr().out
        assert not health.exists()
        assert not state.exists()

    def test_health_is_cleared_after_the_watcher_stops_not_before(self, tmp_path):
        """A heartbeat published on the way down must not survive the reap."""
        from code_review_graph import daemon as daemon_module

        repo = tmp_path / "repo"
        health, _state = self._left_behind_by(tmp_path, os.getpid())

        def last_heartbeat(_pid, *, timeout):
            self._publish_health(repo, os.getpid())
            return True

        with (
            patch.object(daemon_module, "is_our_watcher", return_value=True),
            patch.object(daemon_module, "_signal_until_dead", side_effect=last_heartbeat),
        ):
            reaped = daemon_module.reap_orphaned_watchers()

        assert [orphan["pid"] for orphan in reaped] == [os.getpid()]
        assert not health.exists()

    def test_a_stranger_on_a_recycled_pid_is_left_alone_but_the_file_goes(self, tmp_path):
        """The recorded PID now names someone else, so our watcher is gone."""
        from code_review_graph import daemon as daemon_module

        health, state = self._left_behind_by(tmp_path, os.getpid())

        with (
            patch.object(daemon_module, "is_our_watcher", return_value=False),
            patch.object(daemon_module, "_signal_until_dead") as signalled,
        ):
            reaped = daemon_module.reap_orphaned_watchers()

        assert reaped == []
        signalled.assert_not_called()
        assert not health.exists()
        assert not state.exists()

    def test_health_of_a_watcher_the_daemon_never_ran_is_left_alone(self, tmp_path):
        """``code-review-graph watch`` run by hand publishes health too."""
        from code_review_graph import daemon as daemon_module

        hand_run = tmp_path / "hand-run"
        hand_run.mkdir()
        other = self._publish_health(hand_run, os.getpid())
        self._left_behind_by(tmp_path, self._dead_pid())

        daemon_module.reap_orphaned_watchers()

        assert other.exists()

    def test_a_live_replacement_on_the_same_repo_keeps_its_health(self, tmp_path):
        """A watcher started by hand after ours died publishes to the same file.

        Deleting it would let the next ``start`` miss that watcher and launch a
        second writer on the same database.
        """
        from code_review_graph import daemon as daemon_module

        repo = tmp_path / "repo"
        repo.mkdir()
        replacement = subprocess.Popen(
            [
                sys.executable, "-c", "import time; time.sleep(60)",
                "code-review-graph", "watch", "--repo", str(repo),
            ]
        )
        try:
            reaper = threading.Thread(target=replacement.wait, daemon=True)
            reaper.start()
            state = daemon_module.default_state_path()
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(
                json.dumps({"repo": {"pid": self._dead_pid(), "path": str(repo)}}),
                encoding="utf-8",
            )
            health = self._publish_health(repo, replacement.pid)

            reaped = daemon_module.reap_orphaned_watchers()

            assert reaped == []
            assert replacement.poll() is None
            assert health.exists()
            assert not state.exists()
        finally:
            if replacement.poll() is None:
                replacement.kill()
            replacement.wait()


class TestPerUserStateLocation:
    """Daemon state must follow $CRG_HOME, not a frozen Path.home()."""

    def test_defaults_live_under_crg_home(self, tmp_path, monkeypatch):
        from code_review_graph import daemon

        monkeypatch.setenv("CRG_HOME", str(tmp_path / "state"))

        assert daemon.default_config_path() == tmp_path / "state" / "watch.toml"
        assert daemon.default_pid_path() == tmp_path / "state" / "daemon.pid"
        assert daemon.default_state_path() == tmp_path / "state" / "daemon-state.json"
        assert daemon.default_log_dir() == tmp_path / "state" / "logs"

    def test_defaults_are_not_frozen_at_import(self, tmp_path, monkeypatch):
        """The original bug: a module constant captured $HOME at import time.

        The autouse conftest fixture sets CRG_HOME before any test runs, so a
        constant would already hold the wrong value and no later override
        could move it.
        """
        from code_review_graph import daemon

        monkeypatch.setenv("CRG_HOME", str(tmp_path / "first"))
        first = daemon.default_pid_path()
        monkeypatch.setenv("CRG_HOME", str(tmp_path / "second"))

        assert daemon.default_pid_path() != first
        assert daemon.default_pid_path() == tmp_path / "second" / "daemon.pid"

    def test_legacy_constant_names_still_resolve(self, tmp_path, monkeypatch):
        """CONFIG_PATH/PID_PATH/STATE_PATH kept working via the PEP 562 shim."""
        from code_review_graph import daemon

        monkeypatch.setenv("CRG_HOME", str(tmp_path / "state"))

        assert daemon.CONFIG_PATH == tmp_path / "state" / "watch.toml"
        assert daemon.PID_PATH == tmp_path / "state" / "daemon.pid"
        assert daemon.STATE_PATH == tmp_path / "state" / "daemon-state.json"

    def test_unknown_attribute_still_raises(self):
        from code_review_graph import daemon

        with pytest.raises(AttributeError, match="no attribute 'NOPE'"):
            _ = daemon.NOPE

    def test_bare_daemon_config_logs_under_crg_home(self, tmp_path, monkeypatch):
        """DaemonConfig()'s default_factory must not point at the real home."""
        from code_review_graph.daemon import DaemonConfig

        monkeypatch.setenv("CRG_HOME", str(tmp_path / "state"))

        assert DaemonConfig().log_dir == tmp_path / "state" / "logs"

    def test_legacy_names_are_visible_to_dir(self):
        """__getattr__ alone leaves the names invisible to introspection."""
        from code_review_graph import daemon

        names = dir(daemon)
        assert "CONFIG_PATH" in names
        assert "PID_PATH" in names
        assert "STATE_PATH" in names
        # The real module globals are still there too.
        assert "WatchDaemon" in names

    def test_legacy_names_work_through_from_import(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CRG_HOME", str(tmp_path / "state"))
        from code_review_graph.daemon import CONFIG_PATH

        assert CONFIG_PATH == tmp_path / "state" / "watch.toml"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object integration")
def test_windows_job_close_terminates_watcher():
    """Closing the daemon job terminates a watcher it owns."""
    from code_review_graph.daemon import _WindowsJob

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"]
    )
    job = _WindowsJob()
    try:
        job.assign(process)
        job.close()
        process.wait(timeout=10)
        assert process.returncode is not None
    finally:
        job.close()
        if process.poll() is None:
            process.kill()
            process.wait()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object integration")
def test_windows_job_close_terminates_watcher_children(tmp_path):
    """Closing a job terminates an assigned parent and children it creates."""
    from code_review_graph.daemon import _WindowsJob, pid_alive

    start_file = tmp_path / "start"
    child_file = tmp_path / "children"
    child_code = "import time; time.sleep(60)"
    parent_code = (
        "import os, pathlib, subprocess, sys, time\n"
        f"start = pathlib.Path({str(start_file)!r})\n"
        f"children = pathlib.Path({str(child_file)!r})\n"
        "while not start.exists():\n    time.sleep(0.01)\n"
        f"procs = [subprocess.Popen([sys.executable, '-c', {child_code!r}]) for _ in range(2)]\n"
        "partial = children.with_suffix('.tmp')\n"
        "partial.write_text('\\n'.join(str(proc.pid) for proc in procs))\n"
        "os.replace(partial, children)\n"
        "time.sleep(60)"
    )
    compile(parent_code, "<parent>", "exec")
    process = subprocess.Popen([sys.executable, "-c", parent_code])
    job = _WindowsJob()
    child_pids: list[int] = []
    try:
        job.assign(process)
        start_file.touch()
        deadline = time.monotonic() + 10
        while not child_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        child_pids = [int(pid) for pid in child_file.read_text().splitlines()]
        assert len(child_pids) == 2

        job.close()
        process.wait(timeout=10)
        assert process.returncode is not None

        deadline = time.monotonic() + 10
        while any(pid_alive(pid) for pid in child_pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert all(not pid_alive(pid) for pid in child_pids)
    finally:
        job.close()
        if process.poll() is None:
            process.kill()
            process.wait()
