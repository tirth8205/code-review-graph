"""Tests for the incremental graph update module."""

import concurrent.futures
import errno
import hashlib
import io
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, call, patch  # noqa: F401 – used in tests

import pytest

import code_review_graph.constants as constants_module
import code_review_graph.incremental as incremental_module
import code_review_graph.tools as tools_pkg
from code_review_graph.constants import discovery_timeout
from code_review_graph.daemon import DaemonConfig, WatchDaemon, WatchRepo
from code_review_graph.errors import ChangeDiscoveryError
from code_review_graph.event_resolver import _clear_derived_event_data
from code_review_graph.git_runner import git_argv
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    _create_watch_handler,
    _decode_name_status_paths,
    _get_code_parser_cls,
    _is_binary,
    _load_ignore_patterns,
    _parse_single_file,
    _prewarm_parser_probes,
    _should_ignore,
    _single_hop_dependents,
    discover_review_changes,
    ensure_repo_gitignore_excludes_crg,
    find_dependents,
    find_project_root,
    find_repo_root,
    full_build,
    get_all_tracked_files,
    get_changed_files,
    get_db_path,
    get_staged_and_unstaged,
    incremental_update,
    start_watch_thread,
    watch,
)
from code_review_graph.python_resolver import resolve_python_imports
from code_review_graph.spring_resolver import resolve_spring_di_calls
from code_review_graph.temporal_resolver import resolve_temporal_calls


class TestParseExecutorSelection:
    def test_stdio_mcp_uses_threads_on_unix(self, monkeypatch):
        monkeypatch.delenv("CRG_PARSE_EXECUTOR", raising=False)
        monkeypatch.setattr(
            incremental_module, "_MCP_STDIO_ACTIVE", True, raising=False,
        )
        monkeypatch.setattr(incremental_module.sys, "platform", "linux")
        monkeypatch.setattr(incremental_module.sys.stdin, "isatty", lambda: False)

        assert incremental_module._select_executor_kind() == "thread"

    def test_non_mcp_unix_automation_keeps_process_default(self, monkeypatch):
        monkeypatch.delenv("CRG_PARSE_EXECUTOR", raising=False)
        monkeypatch.setattr(
            incremental_module, "_MCP_STDIO_ACTIVE", False, raising=False,
        )
        monkeypatch.setattr(incremental_module.sys, "platform", "linux")
        monkeypatch.setattr(incremental_module.sys.stdin, "isatty", lambda: False)

        assert incremental_module._select_executor_kind() == "process"

    def test_windows_nul_stdin_uses_threads(self, monkeypatch):
        # NUL is a character device, so isatty() is True, but it is no console.
        monkeypatch.delenv("CRG_PARSE_EXECUTOR", raising=False)
        monkeypatch.setattr(
            incremental_module, "_MCP_STDIO_ACTIVE", False, raising=False,
        )
        monkeypatch.setattr(incremental_module.sys, "platform", "win32")
        monkeypatch.setattr(incremental_module.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(incremental_module.sys.stdin, "fileno", lambda: 0)
        monkeypatch.setattr(
            incremental_module, "_windows_console_handle", lambda fileno: False,
        )

        assert incremental_module._select_executor_kind() == "thread"

    def test_windows_console_stdin_keeps_process_default(self, monkeypatch):
        monkeypatch.delenv("CRG_PARSE_EXECUTOR", raising=False)
        monkeypatch.setattr(
            incremental_module, "_MCP_STDIO_ACTIVE", False, raising=False,
        )
        monkeypatch.setattr(incremental_module.sys, "platform", "win32")
        monkeypatch.setattr(incremental_module.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(incremental_module.sys.stdin, "fileno", lambda: 0)
        monkeypatch.setattr(
            incremental_module, "_windows_console_handle", lambda fileno: True,
        )

        assert incremental_module._select_executor_kind() == "process"

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows NUL device only")
    def test_real_nul_stdin_is_not_interactive_on_windows(self):
        script = (
            "import sys; "
            "from code_review_graph import incremental as m; "
            "print(sys.stdin.isatty(), m._stdin_is_interactive(), "
            "m._select_executor_kind())"
        )
        env = {k: v for k, v in os.environ.items() if k != "CRG_PARSE_EXECUTOR"}
        result = subprocess.run(
            [sys.executable, "-c", script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            check=True,
            timeout=60,
        )

        assert result.stdout.split() == ["True", "False", "thread"]

    @staticmethod
    def _fake_windows_console(monkeypatch, get_console_mode):
        """Stand in for msvcrt and kernel32 so the console check runs anywhere."""
        import ctypes
        import types

        monkeypatch.setattr(incremental_module.sys, "platform", "win32")
        monkeypatch.setitem(
            sys.modules, "msvcrt",
            types.SimpleNamespace(get_osfhandle=lambda fileno: 1000 + fileno),
        )
        monkeypatch.setattr(
            ctypes, "windll",
            types.SimpleNamespace(
                kernel32=types.SimpleNamespace(GetConsoleMode=get_console_mode),
            ),
            raising=False,
        )

    @pytest.mark.parametrize("console_mode_result, expected", [(1, True), (0, False)])
    def test_console_check_reads_get_console_mode(
        self, monkeypatch, console_mode_result, expected,
    ):
        seen = []

        def get_console_mode(handle, mode):
            seen.append(handle)
            return console_mode_result

        self._fake_windows_console(monkeypatch, get_console_mode)

        assert incremental_module._windows_console_handle(3) is expected
        assert seen == [1003]

    def test_console_check_without_ctypes_or_msvcrt_is_not_a_console(self, monkeypatch):
        # Before the check existed, nothing here could raise; it must not now.
        monkeypatch.setattr(incremental_module.sys, "platform", "win32")
        monkeypatch.setitem(sys.modules, "msvcrt", None)

        assert incremental_module._windows_console_handle(0) is False

    def test_console_check_survives_a_handle_ctypes_cannot_pass(self, monkeypatch):
        import ctypes

        def get_console_mode(handle, mode):
            raise ctypes.ArgumentError("int too long to convert")

        self._fake_windows_console(monkeypatch, get_console_mode)

        assert incremental_module._windows_console_handle(0) is False

    def test_windows_without_stdin_uses_threads(self, monkeypatch):
        # pythonw and some service hosts start with sys.stdin set to None.
        monkeypatch.delenv("CRG_PARSE_EXECUTOR", raising=False)
        monkeypatch.setattr(
            incremental_module, "_MCP_STDIO_ACTIVE", False, raising=False,
        )
        monkeypatch.setattr(incremental_module.sys, "platform", "win32")
        monkeypatch.setattr(incremental_module.sys, "stdin", None)

        assert incremental_module._stdin_is_interactive() is False
        assert incremental_module._select_executor_kind() == "thread"

    def test_http_mcp_uses_threads(self, monkeypatch):
        """Other requests run while a build does; a pool would move the working folder."""
        monkeypatch.delenv("CRG_PARSE_EXECUTOR", raising=False)
        monkeypatch.setattr(incremental_module, "_MCP_STDIO_ACTIVE", False, raising=False)
        monkeypatch.setattr(incremental_module, "_MCP_HTTP_ACTIVE", True, raising=False)
        monkeypatch.setattr(incremental_module.sys, "platform", "linux")

        assert incremental_module._select_executor_kind() == "thread"

    def test_explicit_process_override_wins_in_stdio_mcp(self, monkeypatch):
        monkeypatch.setenv("CRG_PARSE_EXECUTOR", "process")
        monkeypatch.setattr(
            incremental_module, "_MCP_STDIO_ACTIVE", True, raising=False,
        )

        assert incremental_module._select_executor_kind() == "process"


class TestPoolWorkersStartOutsideRepo:
    """Fresh worker interpreters must not start in the repository being parsed."""

    def test_children_that_read_pythonsafepath_need_no_folder_change(
        self, tmp_path, monkeypatch
    ):
        """Children read PYTHONSAFEPATH, so the working folder can stay."""
        monkeypatch.setattr(
            incremental_module, "_new_interpreters_read_safe_path", lambda: True,
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
        with incremental_module._pool_workers_start_outside_repo("spawn") as ready:
            assert ready is True
            assert Path(os.getcwd()).resolve() == tmp_path.resolve()
            assert os.environ["PYTHONSAFEPATH"] == "1"
        assert "PYTHONSAFEPATH" not in os.environ

    def test_new_interpreters_read_safe_path_unless_environment_is_ignored(self):
        expected = bool(sys.flags.safe_path) or not sys.flags.ignore_environment
        assert incremental_module._new_interpreters_read_safe_path() is expected

    def test_spawn_works_from_a_private_empty_folder_then_returns(
        self, tmp_path, monkeypatch
    ):
        """Under ``-E`` children ignore PYTHONSAFEPATH, so the working folder must move."""
        monkeypatch.setattr(
            incremental_module, "_new_interpreters_read_safe_path", lambda: False,
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PYTHONSAFEPATH", "keep-me")
        with incremental_module._pool_workers_start_outside_repo("spawn") as ready:
            assert ready is True
            inside = Path(os.getcwd())
            assert inside.resolve() != tmp_path.resolve()
            assert list(inside.iterdir()) == []
            if os.name == "posix":
                assert inside.stat().st_mode & 0o777 == 0o700
            assert os.environ["PYTHONSAFEPATH"] == "1"
        assert Path(os.getcwd()).resolve() == tmp_path.resolve()
        assert os.environ["PYTHONSAFEPATH"] == "keep-me"
        assert not inside.exists()

    def test_falls_back_to_the_interpreter_folder_without_a_temp_folder(
        self, tmp_path, monkeypatch
    ):
        """A read-only or full temp folder must not stop the build."""
        monkeypatch.setattr(
            incremental_module, "_new_interpreters_read_safe_path", lambda: False,
        )

        def no_temp(*_args, **_kwargs):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(incremental_module.tempfile, "mkdtemp", no_temp)
        monkeypatch.chdir(tmp_path)
        with incremental_module._pool_workers_start_outside_repo("spawn") as ready:
            assert ready is True
            inside = Path(os.getcwd()).resolve()
            assert inside != tmp_path.resolve()
            assert inside == Path(incremental_module._interpreter_folder()).resolve()
        assert Path(os.getcwd()).resolve() == tmp_path.resolve()
        assert inside.is_dir()

    def test_parses_with_threads_when_no_folder_outside_the_repo_is_usable(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            incremental_module, "_new_interpreters_read_safe_path", lambda: False,
        )

        def no_temp(*_args, **_kwargs):
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(incremental_module.tempfile, "mkdtemp", no_temp)
        monkeypatch.setattr(incremental_module, "_interpreter_folder", lambda: None)
        spawn = incremental_module.multiprocessing.get_context("spawn")
        monkeypatch.setattr(
            incremental_module.multiprocessing, "get_context", lambda *_args: spawn,
        )
        monkeypatch.setenv("CRG_PARSE_EXECUTOR", "process")
        monkeypatch.chdir(tmp_path)
        with incremental_module._parse_executor(2) as executor:
            assert isinstance(executor, concurrent.futures.ThreadPoolExecutor)
            assert Path(os.getcwd()).resolve() == tmp_path.resolve()

    def test_restores_after_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            incremental_module, "_new_interpreters_read_safe_path", lambda: False,
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
        with pytest.raises(RuntimeError):
            with incremental_module._pool_workers_start_outside_repo("forkserver"):
                raise RuntimeError("worker failed")
        assert Path(os.getcwd()).resolve() == tmp_path.resolve()
        assert "PYTHONSAFEPATH" not in os.environ

    def test_fork_changes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
        with incremental_module._pool_workers_start_outside_repo("fork"):
            assert Path(os.getcwd()).resolve() == tmp_path.resolve()
            assert "PYTHONSAFEPATH" not in os.environ

    def test_thread_executor_changes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")
        monkeypatch.chdir(tmp_path)
        with incremental_module._parse_executor(2) as executor:
            assert executor.submit(os.getcwd).result() == os.getcwd()
            assert Path(os.getcwd()).resolve() == tmp_path.resolve()


class TestFindRepoRoot:
    def test_finds_git_dir(self, tmp_path):
        (tmp_path / ".git").mkdir()
        assert find_repo_root(tmp_path) == tmp_path

    def test_finds_parent_git_dir(self, tmp_path):
        (tmp_path / ".git").mkdir()
        sub = tmp_path / "a" / "b"
        sub.mkdir(parents=True)
        assert find_repo_root(sub) == tmp_path

    def test_returns_none_without_git(self, tmp_path):
        """No .git between ``sub`` and ``tmp_path`` -> None.

        Bounded with ``stop_at=tmp_path`` so the walk does not climb into
        ancestors outside the test sandbox.  On Windows in particular,
        ``tmp_path`` lives under ``C:/Users/<user>/AppData/Local/Temp/...``
        and if the user has ``git init`` anywhere under their home (dotfiles,
        chezmoi, etc.) the unbounded walk would find that ancestor .git and
        the test would fail for reasons unrelated to the product.  See #241.
        """
        sub = tmp_path / "no_git"
        sub.mkdir()
        assert find_repo_root(sub, stop_at=tmp_path) is None

    def test_stop_at_prevents_escape_to_outer_git(self, tmp_path):
        """Positive regression test for #241: ``stop_at`` must halt the
        walk even when an ancestor *does* contain ``.git``.

        Without ``stop_at`` the walk correctly finds the outer .git; with
        ``stop_at=inner`` the walk is bounded and returns None.
        """
        outer = tmp_path / "outer"
        outer.mkdir()
        (outer / ".git").mkdir()
        inner = outer / "inner"
        inner.mkdir()

        # Unbounded walk finds the ancestor .git (existing behavior).
        assert find_repo_root(inner) == outer

        # Bounded walk stops at ``inner`` and never climbs to ``outer``.
        assert find_repo_root(inner, stop_at=inner) is None

    def test_stop_at_finds_git_at_boundary(self, tmp_path):
        """stop_at does not suppress a .git that lives *at* the boundary."""
        boundary = tmp_path / "boundary"
        boundary.mkdir()
        (boundary / ".git").mkdir()
        inner = boundary / "inner"
        inner.mkdir()

        # The walk examines ``boundary`` and finds the .git before stopping.
        assert find_repo_root(inner, stop_at=boundary) == boundary


class TestFindProjectRoot:
    def test_returns_git_root(self, tmp_path):
        (tmp_path / ".git").mkdir()
        assert find_project_root(tmp_path) == tmp_path

    def test_falls_back_to_start(self, tmp_path, monkeypatch):
        """With no .git and no env override, find_project_root returns ``sub``.

        Bounded with ``stop_at=tmp_path`` to prevent the ancestor walk from
        escaping the test sandbox (see #241), and ``CRG_REPO_ROOT`` is
        cleared so a developer env var cannot shadow the test expectation.
        """
        monkeypatch.delenv("CRG_REPO_ROOT", raising=False)
        sub = tmp_path / "no_git"
        sub.mkdir()
        assert find_project_root(sub, stop_at=tmp_path) == sub

    def test_stop_at_forwarded_to_find_repo_root(self, tmp_path, monkeypatch):
        """Positive regression test for #241: find_project_root must forward
        stop_at to find_repo_root, not silently drop it."""
        monkeypatch.delenv("CRG_REPO_ROOT", raising=False)
        outer = tmp_path / "outer"
        outer.mkdir()
        (outer / ".git").mkdir()
        inner = outer / "inner"
        inner.mkdir()

        # Without stop_at, find_project_root climbs to outer (existing behavior).
        assert find_project_root(inner) == outer

        # With stop_at=inner, the walk is bounded and find_project_root falls
        # back to its third resolution rule (the start path itself).
        assert find_project_root(inner, stop_at=inner) == inner


@pytest.mark.parametrize(
    "find_root,falls_back_to_start", [(find_repo_root, False), (find_project_root, True)],
)
def test_dotfiles_repo_is_not_an_implicit_root(
    tmp_path, monkeypatch, find_root, falls_back_to_start,
):
    home = tmp_path / "home"
    project = home / "project"
    sub = project / "src"
    sub.mkdir(parents=True)
    (home / ".git").mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("CRG_REPO_ROOT", raising=False)

    assert find_root(sub) == (sub if falls_back_to_start else None)
    assert find_root(home) == home
    (project / ".git").mkdir()
    assert find_root(sub) == project


def test_find_project_root_can_explicitly_override_to_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = home / "project"
    project.mkdir(parents=True)
    (home / ".git").mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CRG_REPO_ROOT", str(home))

    assert find_project_root(project) == home


class TestGetDbPath:
    def test_creates_directory_and_db_path(self, tmp_path):
        db_path = get_db_path(tmp_path)
        assert db_path == tmp_path / ".code-review-graph" / "graph.db"
        assert (tmp_path / ".code-review-graph").is_dir()

    def test_creates_gitignore(self, tmp_path):
        get_db_path(tmp_path)
        gi = tmp_path / ".code-review-graph" / ".gitignore"
        assert gi.exists()
        assert "*\n" in gi.read_text(encoding="utf-8")

    def test_migrates_legacy_db(self, tmp_path):
        legacy = tmp_path / ".code-review-graph.db"
        legacy.write_text("legacy data")
        db_path = get_db_path(tmp_path)
        assert db_path.exists()
        assert not legacy.exists()
        assert db_path.read_text() == "legacy data"

    def test_cleans_legacy_side_files(self, tmp_path):
        legacy = tmp_path / ".code-review-graph.db"
        legacy.write_text("data")
        for suffix in ("-wal", "-shm", "-journal"):
            (tmp_path / f".code-review-graph.db{suffix}").write_text("side")
        get_db_path(tmp_path)
        for suffix in ("-wal", "-shm", "-journal"):
            assert not (tmp_path / f".code-review-graph.db{suffix}").exists()

    def test_read_only_resolution_does_not_create_migrate_or_clean(self, tmp_path):
        legacy = tmp_path / ".code-review-graph.db"
        legacy.write_text("legacy data")
        side_files = [
            tmp_path / f".code-review-graph.db{suffix}"
            for suffix in ("-wal", "-shm", "-journal")
        ]
        for side_file in side_files:
            side_file.write_text("side")

        db_path = get_db_path(tmp_path, read_only=True)

        assert db_path == tmp_path / ".code-review-graph" / "graph.db"
        assert not db_path.parent.exists()
        assert legacy.read_text() == "legacy data"
        assert all(side_file.read_text() == "side" for side_file in side_files)


class TestEnsureRepoGitignoreExcludesCrg:
    def test_creates_gitignore_when_missing(self, tmp_path):
        state = ensure_repo_gitignore_excludes_crg(tmp_path)
        assert state == "created"

        gitignore = tmp_path / ".gitignore"
        assert gitignore.exists()
        assert gitignore.read_text() == (
            "# Added by code-review-graph\n"
            ".code-review-graph/\n"
        )

    def test_appends_rule_when_missing(self, tmp_path):
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text("node_modules/\n")

        state = ensure_repo_gitignore_excludes_crg(tmp_path)
        assert state == "updated"
        assert gitignore.read_text() == (
            "node_modules/\n"
            "# Added by code-review-graph\n"
            ".code-review-graph/\n"
        )

    def test_idempotent_when_present(self, tmp_path):
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text(".code-review-graph/\n")

        state = ensure_repo_gitignore_excludes_crg(tmp_path)
        assert state == "already-present"
        assert gitignore.read_text() == ".code-review-graph/\n"

    def test_treats_wildcard_ignore_as_present(self, tmp_path):
        gitignore = tmp_path / ".gitignore"
        gitignore.write_text(".code-review-graph/**\n")

        state = ensure_repo_gitignore_excludes_crg(tmp_path)
        assert state == "already-present"


class TestIgnorePatterns:
    def test_default_patterns_loaded(self, tmp_path):
        patterns = _load_ignore_patterns(tmp_path)
        assert "**/node_modules/**" in patterns
        assert "**/.git/**" in patterns
        assert "**/__pycache__/**" in patterns
        assert "/build/**" in patterns
        assert "pnpm-lock.yaml" in patterns

    def test_custom_ignore_file(self, tmp_path):
        ignore = tmp_path / ".code-review-graphignore"
        ignore.write_text("custom/\n# comment\n\nvendor/**\n")
        patterns = _load_ignore_patterns(tmp_path)
        assert "**/custom/**" in patterns
        assert "**/vendor/**" in patterns
        # Comments and blanks should be skipped
        assert "# comment" not in patterns
        assert "" not in patterns

    def test_should_ignore_matches(self):
        patterns = ["node_modules/**", "*.pyc", ".git/**"]
        assert _should_ignore("node_modules/foo/bar.js", patterns)
        assert _should_ignore("test.pyc", patterns)
        assert _should_ignore(".git/HEAD", patterns)
        assert not _should_ignore("src/main.py", patterns)

    def test_should_ignore_directory_trailing_slash_pattern(self, tmp_path):
        ignore = tmp_path / ".code-review-graphignore"
        ignore.write_text("vendor/\n/generated/\n")

        patterns = _load_ignore_patterns(tmp_path)
        assert "**/vendor/**" in patterns
        assert "/generated/**" in patterns
        assert _should_ignore("vendor/autoload.php", patterns)
        assert _should_ignore("services/api/vendor/autoload.php", patterns)
        assert _should_ignore("generated/code.js", patterns)
        assert not _should_ignore("packages/app/generated/code.js", patterns)
        assert not _should_ignore("src/vendorized/file.php", patterns)

    def test_should_ignore_nested_dependency_dirs(self):
        """Nested node_modules / vendor / .gradle should be ignored (#91)."""
        patterns = [
            "node_modules/**", "vendor/**", ".gradle/**", ".venv/**",
        ]
        # Monorepo: nested node_modules
        assert _should_ignore("packages/app/node_modules/react/index.js", patterns)
        assert _should_ignore("apps/web/node_modules/lodash/index.js", patterns)
        # PHP/Laravel: vendor at any depth
        assert _should_ignore("backend/vendor/autoload.php", patterns)
        # Gradle at any depth
        assert _should_ignore("android/app/.gradle/cache/metadata.bin", patterns)
        # Negative: similarly-named dirs that aren't a match
        assert not _should_ignore("src/node_modules_helper/foo.py", patterns)
        assert not _should_ignore("src/venv_tools/bar.py", patterns)

    def test_should_ignore_framework_defaults(self):
        """Default patterns should cover Laravel, Gradle, Flutter, and caches."""
        from code_review_graph.incremental import DEFAULT_IGNORE_PATTERNS

        patterns = DEFAULT_IGNORE_PATTERNS
        # Laravel/PHP
        assert _should_ignore("vendor/autoload.php", patterns)
        assert _should_ignore("bootstrap/cache/packages.php", patterns)
        # Gradle/Java
        assert _should_ignore(".gradle/caches/jars.bin", patterns)
        assert _should_ignore("build/libs/app.jar", patterns)
        # Flutter/Dart
        assert _should_ignore(".dart_tool/package_config.json", patterns)
        # Coverage/cache
        assert _should_ignore("coverage/lcov.info", patterns)
        assert _should_ignore(".cache/webpack/index.pack", patterns)

    def test_root_output_defaults_do_not_hide_nested_source_directories(self):
        """Reviewed #92 semantics keep ambiguous output names root-relative."""
        from code_review_graph.incremental import DEFAULT_IGNORE_PATTERNS

        patterns = DEFAULT_IGNORE_PATTERNS
        for directory in ("build", "dist", "bin", "obj", "target"):
            assert _should_ignore(f"{directory}/generated/output.js", patterns)
            assert not _should_ignore(
                f"packages/app/{directory}/source.py",
                patterns,
            )

    def test_cdk_output_default_matches_at_any_depth(self):
        """AWS CDK synth output is generated in root and monorepo projects."""
        from code_review_graph.incremental import DEFAULT_IGNORE_PATTERNS

        patterns = DEFAULT_IGNORE_PATTERNS
        assert _should_ignore("cdk.out/manifest.json", patterns)
        assert _should_ignore("packages/infra/cdk.out/asset.js", patterns)
        assert not _should_ignore("packages/infra/cdk.output/source.ts", patterns)

    def test_safe_dependency_defaults_still_match_at_any_depth(self):
        """The monorepo dependency case from #91 remains fixed."""
        from code_review_graph.incremental import DEFAULT_IGNORE_PATTERNS

        patterns = DEFAULT_IGNORE_PATTERNS
        assert _should_ignore("packages/app/node_modules/pkg/index.js", patterns)
        assert _should_ignore("services/api/vendor/pkg/file.php", patterns)
        assert _should_ignore("src/lib/__pycache__/module.pyc", patterns)


class TestDataDir:
    """Tests for get_data_dir / CRG_DATA_DIR / CRG_REPO_ROOT (#155)."""

    def test_a_folder_the_caller_chose_is_the_only_answer(self, tmp_path, monkeypatch):
        from code_review_graph import incremental
        from code_review_graph.registry import Registry

        monkeypatch.setattr(incremental, "_CHOSEN_DATA_DIRS", {})
        repo, other, chosen = (tmp_path / name for name in ("repo", "other", "chosen"))
        for root in (repo, other):
            (root / ".git").mkdir(parents=True)
        (repo / ".code-review-graph.db").write_bytes(b"old")
        Registry().register(str(repo), data_dir=str(tmp_path / "registered"))
        monkeypatch.setenv("CRG_DATA_DIR", str(tmp_path / "from-the-environment"))
        incremental.use_data_dir(repo, chosen)

        assert incremental.get_data_dir(repo, create=False) == chosen
        assert not chosen.exists()
        assert incremental.get_db_path(repo) == chosen / "graph.db"
        assert sorted(p.name for p in repo.iterdir()) == [".code-review-graph.db", ".git"]
        assert incremental.get_data_dir(other).name == "from-the-environment"

    def test_default_uses_repo_subdir(self, tmp_path, monkeypatch):
        """Without CRG_DATA_DIR, graphs live at <repo>/.code-review-graph."""
        monkeypatch.delenv("CRG_DATA_DIR", raising=False)
        from code_review_graph.incremental import get_data_dir
        result = get_data_dir(tmp_path)
        assert result == tmp_path / ".code-review-graph"
        assert result.is_dir()
        # Auto-generated gitignore must exist
        assert (result / ".gitignore").is_file()
        content = (result / ".gitignore").read_text(encoding="utf-8")
        assert content.strip().endswith("*")

    def test_auto_gitignore_is_valid_utf8(self, tmp_path, monkeypatch):
        """Regression guard for #239 bug 1: the auto-generated .gitignore
        must be written as UTF-8 on every platform.

        Before the fix, ``write_text()`` was called without an encoding
        argument.  The header contains an em-dash (U+2014) which Python
        writes using the system default codepage on Windows (cp1252 →
        byte 0x97), producing a file that cannot be decoded as UTF-8.
        """
        monkeypatch.delenv("CRG_DATA_DIR", raising=False)
        from code_review_graph.incremental import get_data_dir
        data_dir = get_data_dir(tmp_path)
        gi = data_dir / ".gitignore"
        assert gi.is_file()

        # The file must be valid UTF-8 — this is what actually broke.
        raw = gi.read_bytes()
        # The em-dash must be stored as the proper UTF-8 sequence (0xE2 0x80 0x94),
        # not as the cp1252 single byte 0x97.
        assert b"\xe2\x80\x94" in raw, (
            "auto-generated .gitignore is missing the UTF-8 em-dash; it was "
            "probably written using the platform default codepage"
        )
        assert b"\x97" not in raw, (
            "auto-generated .gitignore contains cp1252 byte 0x97 — indicates "
            "write_text was called without encoding='utf-8'"
        )

        # And it must round-trip cleanly under strict UTF-8 decoding.
        decoded = raw.decode("utf-8", errors="strict")
        assert "—" in decoded, "em-dash missing from decoded gitignore"

    def test_env_override_replaces_repo_subdir(self, tmp_path, monkeypatch):
        """CRG_DATA_DIR replaces the default <repo>/.code-review-graph."""
        external = tmp_path / "external-graphs"
        repo = tmp_path / "project"
        repo.mkdir()
        monkeypatch.setenv("CRG_DATA_DIR", str(external))
        from code_review_graph.incremental import get_data_dir
        result = get_data_dir(repo)
        assert result == external.resolve()
        assert result.is_dir()
        # The repo itself should NOT have a .code-review-graph dir now
        assert not (repo / ".code-review-graph").exists()

    def test_get_db_path_uses_data_dir(self, tmp_path, monkeypatch):
        """get_db_path should honor CRG_DATA_DIR too."""
        external = tmp_path / "external"
        repo = tmp_path / "project"
        repo.mkdir()
        monkeypatch.setenv("CRG_DATA_DIR", str(external))
        from code_review_graph.incremental import get_db_path
        db_path = get_db_path(repo)
        assert db_path == external.resolve() / "graph.db"
        assert db_path.parent.is_dir()

    def test_find_project_root_env_override(self, tmp_path, monkeypatch):
        """CRG_REPO_ROOT should override normal git-root resolution."""
        from pathlib import Path as PathType
        external_repo = tmp_path / "elsewhere"
        external_repo.mkdir()
        monkeypatch.setenv("CRG_REPO_ROOT", str(external_repo))
        from code_review_graph.incremental import find_project_root
        result = find_project_root(PathType.cwd())
        assert result == external_repo.resolve()

    def test_find_project_root_env_override_missing_dir_falls_through(
        self, tmp_path, monkeypatch,
    ):
        """CRG_REPO_ROOT pointing at a non-existent path falls back to
        the usual resolution rather than crashing."""
        monkeypatch.setenv(
            "CRG_REPO_ROOT", str(tmp_path / "does-not-exist-123"),
        )
        from code_review_graph.incremental import find_project_root
        result = find_project_root(tmp_path)
        # Should NOT equal the bogus env value
        assert result != tmp_path / "does-not-exist-123"


class TestDataDirRegistry:
    """Tests for registry-based data_dir resolution."""

    def test_registry_data_dir_overrides_default(self, tmp_path, monkeypatch):
        """Registry data_dir should override default .code-review-graph."""
        from code_review_graph.incremental import get_data_dir
        from code_review_graph.registry import Registry

        repo = tmp_path / "project"
        repo.mkdir()
        external = tmp_path / "external"

        monkeypatch.delenv("CRG_DATA_DIR", raising=False)

        # Set in registry
        registry = Registry()
        registry.set_data_dir(str(repo), str(external))

        result = get_data_dir(repo)
        assert result == external.resolve()
        assert result.is_dir()
        assert not (repo / ".code-review-graph").exists()

    def test_registry_data_dir_overrides_env_var(self, tmp_path, monkeypatch):
        """Registry data_dir should override CRG_DATA_DIR."""
        from code_review_graph.incremental import get_data_dir
        from code_review_graph.registry import Registry

        repo = tmp_path / "project"
        repo.mkdir()
        registry_dir = tmp_path / "registry-data"
        env_dir = tmp_path / "env-data"

        monkeypatch.setenv("CRG_DATA_DIR", str(env_dir))

        # Set in registry
        registry = Registry()
        registry.set_data_dir(str(repo), str(registry_dir))

        result = get_data_dir(repo)
        # Registry should win over env var
        assert result == registry_dir.resolve()
        assert not env_dir.exists()

    def test_registry_fallback_to_env_var(self, tmp_path, monkeypatch):
        """Fall back to CRG_DATA_DIR when registry has no entry."""
        from code_review_graph.incremental import get_data_dir

        repo = tmp_path / "project"
        repo.mkdir()
        env_dir = tmp_path / "env-data"

        monkeypatch.setenv("CRG_DATA_DIR", str(env_dir))

        # Don't set in registry
        result = get_data_dir(repo)
        assert result == env_dir.resolve()
        assert result.is_dir()

    def test_registry_fallback_to_default(self, tmp_path, monkeypatch):
        """Fall back to default when neither registry nor env var is set."""
        from code_review_graph.incremental import get_data_dir

        repo = tmp_path / "project"
        repo.mkdir()

        monkeypatch.delenv("CRG_DATA_DIR", raising=False)

        # Don't set in registry
        result = get_data_dir(repo)
        assert result == repo / ".code-review-graph"
        assert result.is_dir()

    def test_data_dir_auto_creates_directory(self, tmp_path, monkeypatch):
        """get_data_dir should auto-create the data directory."""
        from code_review_graph.incremental import get_data_dir
        from code_review_graph.registry import Registry

        repo = tmp_path / "project"
        repo.mkdir()
        data_dir = tmp_path / "nonexistent" / "nested" / "path"

        monkeypatch.delenv("CRG_DATA_DIR", raising=False)

        registry = Registry()
        registry.set_data_dir(str(repo), str(data_dir))

        result = get_data_dir(repo)
        assert result.exists()
        assert result.is_dir()
        assert result == data_dir.resolve()


class TestIsBinary:
    def test_text_file_is_not_binary(self, tmp_path):
        f = tmp_path / "text.py"
        f.write_text("print('hello')\n")
        assert not _is_binary(f)

    def test_binary_file_is_binary(self, tmp_path):
        f = tmp_path / "binary.bin"
        f.write_bytes(b"header\x00binary data")
        assert _is_binary(f)

    def test_missing_file_is_binary(self, tmp_path):
        f = tmp_path / "missing.txt"
        assert _is_binary(f)


def test_collect_all_files_skips_undecodable_git_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(incremental_module, "detect_vcs", lambda _root: "git")
    monkeypatch.setattr(
        incremental_module, "get_all_tracked_files", lambda *_args: [],
    )
    monkeypatch.setattr(
        incremental_module,
        "_get_untracked_files",
        lambda *_args, **_kwargs: ["notes-\udcff.txt"],
    )

    assert incremental_module.collect_all_files(tmp_path) == []


def test_collect_all_files_skips_undecodable_filesystem_fallback_paths(
    tmp_path,
    monkeypatch,
):
    invalid_path = tmp_path / "notes-\udcff.txt"
    original_rglob = Path.rglob
    original_is_file = Path.is_file

    def fake_rglob(path, pattern):
        if path == tmp_path:
            return iter([invalid_path])
        return original_rglob(path, pattern)

    def fake_is_file(path):
        if path == invalid_path:
            return True
        return original_is_file(path)

    monkeypatch.setattr(incremental_module, "detect_vcs", lambda _root: "none")
    monkeypatch.setattr(
        incremental_module, "get_all_tracked_files", lambda *_args: [],
    )
    monkeypatch.setattr(Path, "rglob", fake_rglob)
    monkeypatch.setattr(Path, "is_file", fake_is_file)

    assert incremental_module.collect_all_files(tmp_path) == []


class TestGitOperations:
    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_changed_files(self, mock_run, tmp_path):
        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stdout=b"M\0src/a.py\0A\0src/b.py\0",
            ),
            MagicMock(returncode=0, stdout=b""),
        ]
        result = get_changed_files(tmp_path)
        assert result == ["src/a.py", "src/b.py"]
        assert mock_run.call_count == 2
        diff_call = mock_run.call_args_list[0]
        assert "git" in diff_call.args[0]
        assert "-z" in diff_call.args[0]
        assert diff_call.kwargs.get("timeout") == 30
        assert "text" not in diff_call.kwargs
        untracked_call = mock_run.call_args_list[1]
        assert untracked_call.args[0] == git_argv(
            ["ls-files", "--others", "--exclude-standard", "-z"]
        )

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_changed_files_fallback(self, mock_run, tmp_path):
        # A failed base diff falls back to the complete working-tree status.
        mock_run.side_effect = [
            MagicMock(returncode=1, stdout=b""),
            MagicMock(returncode=0, stdout=b" M staged.py\0"),
        ]
        result = get_changed_files(tmp_path)
        assert result == ["staged.py"]
        assert mock_run.call_count == 2
        fallback_call = mock_run.call_args_list[1].args[0]
        assert fallback_call[:len(git_argv(["status"]))] == git_argv(["status"])
        assert "--untracked-files=all" in fallback_call

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_changed_files_includes_untracked_paths(self, mock_run, tmp_path):
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=b"M\0tracked.py\0"),
            MagicMock(returncode=0, stdout=b"new.py\0nested/new.py\0"),
        ]

        assert get_changed_files(tmp_path) == [
            "tracked.py", "new.py", "nested/new.py",
        ]

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_changed_files_strict_failure_does_not_fallback(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=128, stdout=b"")

        with pytest.raises(RuntimeError, match="git diff failed"):
            get_changed_files(tmp_path, strict=True)

        mock_run.assert_called_once()

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_changed_files_rejects_failed_fallback(self, mock_run, tmp_path):
        mock_run.side_effect = [
            MagicMock(returncode=128, stdout=b""),
            MagicMock(returncode=128, stdout=b"A\0misleading.py\0"),
        ]

        assert get_changed_files(tmp_path) == []

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_changed_files_timeout(self, mock_run, tmp_path):
        mock_run.side_effect = subprocess.TimeoutExpired("git", 30)
        result = get_changed_files(tmp_path)
        assert result == []

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_changed_files_rejects_option_like_base(self, mock_run, tmp_path):
        assert get_changed_files(tmp_path, base="--no-index") == []
        mock_run.assert_not_called()

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_staged_and_unstaged(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=(
                b" M src/a.py\0"
                b"?? new.py\0"
                b"R  new_name.py\0old.py\0"
                b"C  copied.py\0source.py\0"
                b" M path -> literal.py\0"
                b" M  leading and trailing.py \0"
            ),
        )
        result = get_staged_and_unstaged(tmp_path)
        assert "src/a.py" in result
        assert "new.py" in result
        assert "new_name.py" in result
        assert "copied.py" in result
        assert "path -> literal.py" in result
        assert " leading and trailing.py " in result
        # Rename/copy sources should NOT be in results (destination-only).
        assert "old.py" not in result
        assert "source.py" not in result
        command = mock_run.call_args.args[0]
        assert "--untracked-files=all" in command

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_staged_and_unstaged_rejects_failed_status(
        self, mock_run, tmp_path
    ):
        mock_run.return_value = MagicMock(
            returncode=128,
            stdout=b"?? misleading.py\0",
            stderr=b"fatal: not a git repository",
        )

        assert get_staged_and_unstaged(tmp_path) == []

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_all_tracked_files(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="a.py\0b.py\0c.go\0",
        )
        result = get_all_tracked_files(tmp_path)
        assert result == ["a.py", "b.py", "c.go"]
        assert "-z" in mock_run.call_args[0][0]

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_all_tracked_files_keeps_paths_git_would_quote(
        self, mock_run, tmp_path
    ):
        """-z means no C-quoting, so odd paths arrive usable.

        Without it core.quotePath makes git answer
        '"src/caf\\303\\251.py"' — quotes and backslashes included — and the
        file is dropped from the inventory because that spelling is not on
        disk. A newline in a path would also end a record.
        """
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="src/caf\u00e9.py\0src/my module.py\0src/two\nlines.py\0",
        )
        assert get_all_tracked_files(tmp_path) == [
            "src/caf\u00e9.py", "src/my module.py", "src/two\nlines.py",
        ]

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_all_tracked_files_recurse_submodules_param(
        self, mock_run, tmp_path
    ):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="a.py\0sub/b.py\0",
        )
        result = get_all_tracked_files(tmp_path, recurse_submodules=True)
        assert result == ["a.py", "sub/b.py"]
        cmd = mock_run.call_args[0][0]
        assert "--recurse-submodules" in cmd

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_all_tracked_files_no_recurse_by_default(
        self, mock_run, tmp_path
    ):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="a.py\0",
        )
        result = get_all_tracked_files(tmp_path)
        assert result == ["a.py"]
        cmd = mock_run.call_args[0][0]
        assert "--recurse-submodules" not in cmd

    @patch("code_review_graph.incremental.subprocess.run")
    @patch("code_review_graph.incremental._RECURSE_SUBMODULES", True)
    def test_get_all_tracked_files_env_var_fallback(
        self, mock_run, tmp_path
    ):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="a.py\0sub/c.py\0",
        )
        # None -> falls back to env var (_RECURSE_SUBMODULES=True)
        result = get_all_tracked_files(tmp_path, recurse_submodules=None)
        assert result == ["a.py", "sub/c.py"]
        cmd = mock_run.call_args[0][0]
        assert "--recurse-submodules" in cmd

    @patch("code_review_graph.incremental.subprocess.run")
    @patch("code_review_graph.incremental._RECURSE_SUBMODULES", True)
    def test_get_all_tracked_files_param_overrides_env(
        self, mock_run, tmp_path
    ):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="a.py\0",
        )
        # Explicit False overrides env var
        result = get_all_tracked_files(tmp_path, recurse_submodules=False)
        assert result == ["a.py"]
        cmd = mock_run.call_args[0][0]
        assert "--recurse-submodules" not in cmd


class TestFullBuild:
    def test_full_build_parses_files(self, tmp_path):
        # Create a simple Python file
        py_file = tmp_path / "sample.py"
        py_file.write_text("def hello():\n    pass\n")
        (tmp_path / ".git").mkdir()

        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            mock_target = "code_review_graph.incremental.get_all_tracked_files"
            with patch(mock_target, return_value=["sample.py"]):
                result = full_build(tmp_path, store)
            assert result["files_parsed"] == 1
            assert result["total_nodes"] > 0
            assert result["errors"] == []
            assert store.get_metadata("last_build_type") == "full"
        finally:
            store.close()

    def test_full_build_skips_tracked_symlink_to_unreadable_path(
        self, tmp_path, caplog
    ):
        if sys.platform == "win32" or (
            hasattr(os, "geteuid") and os.geteuid() == 0
        ):
            pytest.skip("chmod 000 does not make the target unreadable here")

        locked = tmp_path / "locked"
        locked.mkdir()
        (locked / "x.sh").write_text("#!/bin/sh\n")
        locked.chmod(0o000)
        try:
            repo = tmp_path / "repo"
            repo.mkdir()
            (repo / "m.py").write_text("def f():\n    return 1\n")
            (repo / "link.sh").symlink_to(locked / "x.sh")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "-qm",
                    "init",
                ],
                cwd=repo,
                check=True,
            )

            store = GraphStore(tmp_path / "graph.db")
            try:
                with caplog.at_level(
                    logging.WARNING,
                    logger="code_review_graph.incremental",
                ):
                    build_error: PermissionError | None = None
                    result = None
                    try:
                        result = full_build(repo, store)
                    except PermissionError as exc:
                        build_error = exc

                    assert build_error is None, (
                        f"full_build aborted on unreadable symlink: {build_error}"
                    )
                    assert result is not None

                assert result["files_parsed"] == 1
                assert store.get_nodes_by_file(str(repo / "m.py"))
                assert str(repo / "link.sh") not in store.get_all_files()
                assert any(
                    record.levelno == logging.WARNING
                    and "link.sh" in record.getMessage()
                    for record in caplog.records
                )
            finally:
                store.close()
        finally:
            locked.chmod(0o700)

    def test_keep_candidate_skips_path_on_permission_error(
        self, tmp_path, monkeypatch, caplog
    ):
        def raise_permission_error(_path: Path) -> bool:
            raise PermissionError(errno.EACCES, "Permission denied", "link.sh")

        monkeypatch.setattr(Path, "is_file", raise_permission_error)
        with caplog.at_level(
            logging.WARNING,
            logger="code_review_graph.incremental",
        ):
            kept = incremental_module._keep_candidate(
                tmp_path,
                "link.sh",
                [],
                MagicMock(),
            )

        assert kept is False
        assert any(
            record.levelno == logging.WARNING and "link.sh" in record.getMessage()
            for record in caplog.records
        )

    def test_full_build_removes_offline_deleted_directory_tree(self, tmp_path):
        package = tmp_path / "package"
        package.mkdir()
        first = package / "first.py"
        second = package / "second.py"
        first.write_text("def first():\n    pass\n")
        second.write_text("def second():\n    pass\n")
        store = GraphStore(tmp_path / "test.db")
        try:
            with patch(
                "code_review_graph.incremental.get_all_tracked_files",
                return_value=["package/first.py", "package/second.py"],
            ):
                full_build(tmp_path, store)
            first.unlink()
            second.unlink()
            package.rmdir()

            with patch(
                "code_review_graph.incremental.get_all_tracked_files",
                return_value=[],
            ):
                result = full_build(tmp_path, store)

            assert result["stale_files_removed"] == 2
            assert store.get_all_files() == []
        finally:
            store.close()

    def test_full_build_wires_jedi_enrichment(self, tmp_path):
        # Regression guard: the [enrichment] extra (jedi) used to be dead
        # code — enrich_jedi_calls was never invoked by any build path.
        # full_build must call it with the store + repo root and surface
        # its stats in the result dict.
        py_file = tmp_path / "sample.py"
        py_file.write_text("def hello():\n    pass\n")
        (tmp_path / ".git").mkdir()

        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            with patch(
                "code_review_graph.incremental.get_all_tracked_files",
                return_value=["sample.py"],
            ), patch(
                "code_review_graph.jedi_resolver.enrich_jedi_calls",
                return_value={"resolved": 3, "files": 1},
            ) as mock_enrich:
                result = full_build(tmp_path, store, enrich=True)
            assert result["jedi_enrichment"] == {"resolved": 3, "files": 1}
            assert mock_enrich.call_count == 1
            assert mock_enrich.call_args[0][0] is store
            assert mock_enrich.call_args[0][1] == tmp_path
        finally:
            store.close()

    def test_full_build_jedi_enrichment_skips_when_disabled(self, tmp_path, monkeypatch):
        # The opt-out must skip enrichment without failing the build and
        # report the skip in the stats.
        py_file = tmp_path / "sample.py"
        py_file.write_text("def hello():\n    pass\n")
        (tmp_path / ".git").mkdir()

        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            monkeypatch.setenv("CRG_DISABLE_ENRICHMENT", "1")
            monkeypatch.setenv("CRG_ENABLE_ENRICHMENT", "1")
            with patch(
                "code_review_graph.incremental.get_all_tracked_files",
                return_value=["sample.py"],
            ):
                result = full_build(tmp_path, store, enrich=True)
            assert result["jedi_enrichment"] == {
                "skipped": True,
                "reason": "disabled via CRG_DISABLE_ENRICHMENT",
            }
        finally:
            store.close()

    def test_full_build_removes_nodes_left_without_a_file_node(self, tmp_path):
        from code_review_graph.parser import EdgeInfo, NodeInfo

        current = tmp_path / "sample.py"
        current.write_text("def hello():\n    pass\n")
        orphan_path = str(tmp_path / "generated" / "orphan.js")
        orphan_edge_path = str(tmp_path / "generated" / "orphan-edge.js")
        store = GraphStore(tmp_path / "test.db")
        try:
            store.upsert_node(
                NodeInfo(
                    kind="Function",
                    name="loadData",
                    file_path=orphan_path,
                    line_start=1,
                    line_end=2,
                    language="javascript",
                )
            )
            store.upsert_edge(
                EdgeInfo(
                    kind="CALLS",
                    source=f"{orphan_edge_path}::caller",
                    target=f"{orphan_edge_path}::target",
                    file_path=orphan_edge_path,
                )
            )
            store.commit()

            with patch(
                "code_review_graph.incremental.get_all_tracked_files",
                return_value=["sample.py"],
            ):
                result = full_build(tmp_path, store)

            assert result["stale_files_removed"] == 2
            assert store.get_nodes_by_file(orphan_path) == []
            assert store._conn.execute(
                "SELECT COUNT(*) FROM edges WHERE file_path = ?",
                (orphan_edge_path,),
            ).fetchone()[0] == 0
        finally:
            store.close()


class TestIncrementalUpdate:
    def test_incremental_with_no_changes(self, tmp_path):
        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            result = incremental_update(tmp_path, store, changed_files=[])
            assert result["files_updated"] == 0
        finally:
            store.close()

    def test_incremental_update_wires_jedi_enrichment(self, tmp_path):
        # Jedi enrichment must re-run when Python files changed, and be
        # skipped entirely when nothing Python-related was updated.
        py_file = tmp_path / "app.py"
        py_file.write_text("def app():\n    pass\n")
        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            with patch(
                "code_review_graph.jedi_resolver.enrich_jedi_calls",
                return_value={"resolved": 1, "files": 1},
            ) as mock_enrich:
                result = incremental_update(
                    tmp_path, store, changed_files=["app.py"], enrich=True,
                )
                assert result["jedi_enrichment"] == {"resolved": 1, "files": 1}
                assert mock_enrich.call_count == 1

                mock_enrich.reset_mock()
                result = incremental_update(
                    tmp_path, store, changed_files=[], enrich=True,
                )
                # Nothing was re-parsed, so the Jedi step does not run.
                assert result.get("jedi_enrichment") is None
                mock_enrich.assert_not_called()
        finally:
            store.close()

    def test_incremental_update_scopes_jedi_to_reparsed_files(self, tmp_path):
        # Review of PR #823: an incremental update must not make Jedi read
        # every Python file again. Only the files re-parsed in this update
        # lost their Jedi edges, so only those are passed to the scan.
        for i in range(5):
            (tmp_path / f"mod{i}.py").write_text(f"def f{i}():\n    pass\n")
        store = GraphStore(tmp_path / "test.db")
        try:
            incremental_update(
                tmp_path, store, changed_files=[f"mod{i}.py" for i in range(5)]
            )
            (tmp_path / "mod2.py").write_text("def f2():\n    return 2\n")
            with patch(
                "code_review_graph.jedi_resolver.enrich_jedi_calls",
                return_value={"resolved": 0, "files": 0},
            ) as mock_enrich:
                incremental_update(
                    tmp_path, store, changed_files=["mod2.py"], enrich=True,
                )
            assert mock_enrich.call_count == 1
            scoped = mock_enrich.call_args.kwargs["files"]
            assert [Path(f).name for f in scoped] == ["mod2.py"]
        finally:
            store.close()

    def test_jedi_scan_reads_only_the_given_files(self, tmp_path):
        # enrich_jedi_calls(files=...) must read only those files from disk.
        pytest.importorskip("jedi")
        from code_review_graph.jedi_resolver import enrich_jedi_calls

        (tmp_path / "svc.py").write_text(
            "class Service:\n    def authenticate(self):\n        return True\n\n"
            "def make():\n    return Service()\n"
        )
        (tmp_path / "app.py").write_text(
            "from svc import make\n\ndef run():\n    s = make()\n"
            "    return s.authenticate()\n"
        )
        for i in range(3):
            (tmp_path / f"other{i}.py").write_text(f"def g{i}():\n    pass\n")
        store = GraphStore(tmp_path / "test.db")
        try:
            with patch.dict(os.environ, {"CRG_DISABLE_ENRICHMENT": "1"}):
                incremental_update(
                    tmp_path, store,
                    changed_files=["svc.py", "app.py"] + [f"other{i}.py" for i in range(3)],
                )
            read: list[str] = []
            real_read_bytes = Path.read_bytes

            def spy(self):
                read.append(self.name)
                return real_read_bytes(self)

            with patch.object(Path, "read_bytes", spy):
                enrich_jedi_calls(store, tmp_path, files=[str(tmp_path / "app.py")])
            assert read == ["app.py"]

            # Without a scope (full build) every Python file is read.
            read.clear()
            with patch.object(Path, "read_bytes", spy):
                enrich_jedi_calls(store, tmp_path)
            assert sorted(read) == sorted(
                ["app.py", "svc.py"] + [f"other{i}.py" for i in range(3)]
            )
        finally:
            store.close()

    def test_empty_change_list_reconciles_offline_deletion_idempotently(self, tmp_path):
        deleted = tmp_path / "offline.py"
        deleted.write_text("def offline():\n    pass\n")
        store = GraphStore(tmp_path / "test.db")
        try:
            incremental_update(tmp_path, store, changed_files=["offline.py"])
            deleted.unlink()

            first = incremental_update(tmp_path, store, changed_files=[])
            second = incremental_update(tmp_path, store, changed_files=[])

            assert first["stale_files_removed"] == 1
            assert first["files_updated"] == 1
            assert second["stale_files_removed"] == 0
            assert second["files_updated"] == 0
            assert store.get_all_files() == []
        finally:
            store.close()

    def test_reconciliation_keeps_existing_untracked_files_in_git_repo(self, tmp_path):
        subprocess.run(
            ["git", "init", "-q"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        tracked = tmp_path / "tracked.py"
        tracked.write_text("def tracked():\n    return 1\n")
        subprocess.run(
            ["git", "add", "tracked.py"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        untracked = tmp_path / "untracked.py"
        untracked.write_text("def untracked():\n    return 2\n")

        store = GraphStore(tmp_path / "test.db")
        try:
            incremental_update(
                tmp_path,
                store,
                changed_files=["tracked.py", "untracked.py"],
            )
            assert store.get_nodes_by_file(str(untracked))

            tracked.write_text("def tracked():\n    return 3\n")
            result = incremental_update(
                tmp_path,
                store,
                changed_files=["tracked.py"],
            )

            assert result["stale_files_removed"] == 0
            assert store.get_nodes_by_file(str(untracked))
        finally:
            store.close()

    def test_incremental_with_changed_file(self, tmp_path):
        py_file = tmp_path / "mod.py"
        py_file.write_text("def greet():\n    return 'hi'\n")

        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            result = incremental_update(
                tmp_path, store, changed_files=["mod.py"]
            )
            assert result["files_updated"] >= 1
            assert result["total_nodes"] > 0
        finally:
            store.close()

    def test_incremental_deleted_file(self, tmp_path):
        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            # Pre-populate with a file
            py_file = tmp_path / "old.py"
            py_file.write_text("x = 1\n")
            result = incremental_update(tmp_path, store, changed_files=["old.py"])
            assert result["total_nodes"] > 0

            # Now delete the file and run incremental
            py_file.unlink()
            incremental_update(tmp_path, store, changed_files=["old.py"])
            # File should have been removed from graph
            nodes = store.get_nodes_by_file(str(tmp_path / "old.py"))
            assert len(nodes) == 0
        finally:
            store.close()

    def test_incremental_update_flow_lifecycle_preserves_live_memberships(
        self, tmp_path,
    ):
        """#569: node replacement must not leave stale flows/dead entry points."""
        from code_review_graph.flows import (
            get_flows,
            incremental_trace_flows,
            store_flows,
            trace_flows,
        )
        from code_review_graph.tools.build import _run_postprocess

        routes = tmp_path / "routes.py"
        services = tmp_path / "services.py"
        routes.write_text(
            "def handler():\n    return service()\n\ndef service():\n    return 1\n"
        )
        services.write_text("def helper():\n    return 2\n")

        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            first = incremental_update(
                tmp_path, store, changed_files=["routes.py", "services.py"],
            )
            assert first["files_updated"] >= 1

            flows = trace_flows(store)
            store_flows(store, flows)
            before = get_flows(store)
            assert before, "expected at least one flow after full trace"
            old_ids = {
                n.id
                for n in store.get_nodes_by_file(str(routes.resolve()))
                if n.kind == "Function"
            }

            # Mutate the entry-point file so hash changes and nodes are replaced.
            routes.write_text(
                "def handler():\n"
                "    return service()\n"
                "\n"
                "def service():\n"
                "    return 1\n"
                "\n"
                "def extra():\n"
                "    return helper()\n"
            )

            result = incremental_update(
                tmp_path, store, changed_files=["routes.py"],
            )
            assert "flow_entry_point_qns" in result

            build_result: dict = {}
            _run_postprocess(
                store,
                build_result,
                "full",
                full_rebuild=False,
                changed_files=result["changed_files"],
                repo_root=str(tmp_path),
                entry_point_qns=result.get("flow_entry_point_qns"),
                communities_were_affected=bool(
                    result.get("communities_were_affected")
                ),
            )
            assert build_result.get("flows_detected", 0) >= 1

            after = get_flows(store)
            assert after
            handler_flows = [f for f in after if f["name"] == "handler"]
            assert len(handler_flows) == 1

            new_ids = {
                n.id
                for n in store.get_nodes_by_file(str(routes.resolve()))
                if n.kind == "Function"
            }
            assert old_ids.isdisjoint(new_ids), "routes.py nodes should be new IDs"

            conn = store._conn
            assert conn.execute(
                "SELECT COUNT(*) FROM flows "
                "WHERE entry_point_id NOT IN (SELECT id FROM nodes)"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM flow_memberships fm "
                "LEFT JOIN nodes n ON n.id = fm.node_id WHERE n.id IS NULL"
            ).fetchone()[0] == 0

            # Relative changed_files alone also finds the new entry point.
            count = incremental_trace_flows(
                store, ["routes.py"], repo_root=tmp_path,
            )
            assert count >= 0
        finally:
            store.close()

    def test_incremental_root_basename_does_not_clear_nested_flows(self, tmp_path):
        """With repo_root, changing util.py must not delete left/util.py flows."""
        from code_review_graph.flows import get_flows, store_flows, trace_flows

        left = tmp_path / "left"
        left.mkdir()
        root_util = tmp_path / "util.py"
        nested_util = left / "util.py"
        root_util.write_text(
            "def root_entry():\n    return root_helper()\n\n"
            "def root_helper():\n    return 1\n"
        )
        nested_util.write_text(
            "def nested_entry():\n    return nested_helper()\n\n"
            "def nested_helper():\n    return 2\n"
        )

        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            incremental_update(
                tmp_path,
                store,
                changed_files=["util.py", "left/util.py"],
            )
            store_flows(store, trace_flows(store))
            before_names = {f["name"] for f in get_flows(store)}
            assert "root_entry" in before_names
            assert "nested_entry" in before_names

            root_util.write_text(
                "def root_entry():\n    return root_helper()\n\n"
                "def root_helper():\n    return 1\n\n"
                "def root_extra():\n    return 3\n"
            )
            # postprocess none: wrongly expanded nested paths would lose flows forever
            incremental_update(
                tmp_path, store, changed_files=["util.py"],
            )
            after_names = {f["name"] for f in get_flows(store)}
            assert "nested_entry" in after_names
        finally:
            store.close()

    def test_failed_replacement_parse_preserves_existing_flows(
        self, tmp_path, monkeypatch,
    ):
        """A failed replacement parse must keep prior flows and nodes."""
        from code_review_graph.flows import get_flows, store_flows, trace_flows
        from code_review_graph.parser import CodeParser

        routes = tmp_path / "routes.py"
        routes.write_text(
            "def handler():\n    return helper()\n\n"
            "def helper():\n    return 1\n"
        )

        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
            full_build(tmp_path, store)
            store_flows(store, trace_flows(store))
            before = get_flows(store)
            assert len(before) >= 1
            before_names = {f["name"] for f in before}
            assert "handler" in before_names
            before_nodes = store.get_nodes_by_file(str(routes.resolve()))
            assert before_nodes

            routes.write_text(
                "def handler():\n    return helper()\n\n"
                "def helper():\n    return 1\n\n"
                "def extra():\n    return 2\n"
            )

            real_parse_bytes = CodeParser.parse_bytes

            def boom(self, path, source):  # noqa: ANN001
                raise RuntimeError("simulated replacement parse failure")

            monkeypatch.setattr(CodeParser, "parse_bytes", boom)
            result = incremental_update(
                tmp_path, store, changed_files=["routes.py"],
            )
            assert result.get("errors")
            after = get_flows(store)
            assert {f["name"] for f in after} == before_names
            after_nodes = store.get_nodes_by_file(str(routes.resolve()))
            assert {n.qualified_name for n in after_nodes} == {
                n.qualified_name for n in before_nodes
            }

            # Recovery: a later successful parse must still be able to replace.
            monkeypatch.setattr(CodeParser, "parse_bytes", real_parse_bytes)
            recovered = incremental_update(
                tmp_path, store, changed_files=["routes.py"],
            )
            assert recovered["files_updated"] >= 1
            assert not recovered.get("errors")
        finally:
            store.close()

    @staticmethod
    def _community_assignment_signature(store) -> list[tuple[tuple[str, str], ...]]:
        """Stable community membership fingerprint (name, kind), ID-independent."""
        from collections import defaultdict

        groups: dict[int, list[tuple[str, str]]] = defaultdict(list)
        for cid, name, kind in store._conn.execute(
            "SELECT community_id, name, kind FROM nodes "
            "WHERE community_id IS NOT NULL AND kind != 'File'"
        ):
            groups[int(cid)].append((name, kind))
        return sorted(tuple(sorted(members)) for members in groups.values())

    def test_incremental_delete_clears_orphan_community_rows(self, tmp_path):
        """Deleting an isolated community file must match a clean rebuild."""
        from code_review_graph.communities import (
            detect_communities,
            get_communities,
            store_communities,
        )
        from code_review_graph.incremental import full_build
        from code_review_graph.tools.build import _run_postprocess

        isolated = tmp_path / "isolated.py"
        isolated.write_text(
            "def alpha():\n    return beta()\n\ndef beta():\n    return 1\n"
        )
        other = tmp_path / "other.py"
        other.write_text("def keep():\n    return 2\n")

        db_path = tmp_path / "test.db"
        store = GraphStore(db_path)
        try:
            incremental_update(
                tmp_path,
                store,
                changed_files=["isolated.py", "other.py"],
                reconcile_stale=False,
            )
            communities = detect_communities(store, min_size=2)
            store_communities(store, communities)
            before = get_communities(store, min_size=0)
            assert any(c["size"] >= 2 for c in before)

            isolated.unlink()
            result = incremental_update(
                tmp_path,
                store,
                changed_files=["isolated.py"],
                reconcile_stale=False,
            )
            assert result.get("communities_were_affected") is True

            build_result: dict = {}
            _run_postprocess(
                store,
                build_result,
                "full",
                full_rebuild=False,
                changed_files=result["changed_files"],
                repo_root=str(tmp_path),
                entry_point_qns=result.get("flow_entry_point_qns"),
                communities_were_affected=True,
            )

            after = get_communities(store, min_size=0)
            for comm in after:
                members = store._conn.execute(
                    "SELECT COUNT(*) FROM nodes WHERE community_id = ?",
                    (comm["id"],),
                ).fetchone()[0]
                assert members == comm["size"]
                assert members > 0

            clean = GraphStore(tmp_path / "clean.db")
            try:
                full_build(tmp_path, clean)
                store_communities(clean, detect_communities(clean, min_size=2))
                assert self._community_assignment_signature(store) == (
                    self._community_assignment_signature(clean)
                )
                assert len(get_communities(store, min_size=0)) == len(
                    get_communities(clean, min_size=0)
                )
            finally:
                clean.close()
        finally:
            store.close()

    def test_incremental_rename_parity_with_full_rebuild(self, tmp_path):
        """Renamed sources: incremental flow/community state matches full rebuild."""
        from code_review_graph.communities import (
            detect_communities,
            get_communities,
            store_communities,
        )
        from code_review_graph.flows import get_flows, store_flows, trace_flows
        from code_review_graph.incremental import full_build
        from code_review_graph.tools.build import _run_postprocess

        src = tmp_path / "old_name.py"
        src.write_text(
            "def entry():\n    return helper()\n\ndef helper():\n    return 1\n"
        )
        db_path = tmp_path / "inc.db"
        store = GraphStore(db_path)
        try:
            incremental_update(
                tmp_path, store, changed_files=["old_name.py"], reconcile_stale=False,
            )
            store_flows(store, trace_flows(store))
            store_communities(store, detect_communities(store, min_size=1))

            new = tmp_path / "new_name.py"
            src.rename(new)
            result = incremental_update(
                tmp_path,
                store,
                changed_files=["old_name.py", "new_name.py"],
                reconcile_stale=False,
            )
            _run_postprocess(
                store,
                {},
                "full",
                full_rebuild=False,
                changed_files=result["changed_files"],
                repo_root=str(tmp_path),
                entry_point_qns=result.get("flow_entry_point_qns"),
                communities_were_affected=bool(
                    result.get("communities_were_affected")
                ),
            )

            assert store.get_nodes_by_file(str(src)) == []
            assert store.get_nodes_by_file(str(tmp_path / "old_name.py")) == []
            assert len(store.get_nodes_by_file(str(new))) > 0

            clean = GraphStore(tmp_path / "clean.db")
            try:
                full_build(tmp_path, clean)
                store_flows(clean, trace_flows(clean))
                store_communities(clean, detect_communities(clean, min_size=1))

                inc_flow_names = sorted(f["name"] for f in get_flows(store))
                clean_flow_names = sorted(f["name"] for f in get_flows(clean))
                assert inc_flow_names == clean_flow_names

                def _live_memberships(s):
                    return s._conn.execute(
                        "SELECT COUNT(*) FROM flow_memberships fm "
                        "JOIN nodes n ON n.id = fm.node_id"
                    ).fetchone()[0]

                assert _live_memberships(store) == _live_memberships(clean)
                assert store._conn.execute(
                    "SELECT COUNT(*) FROM flow_memberships fm "
                    "LEFT JOIN nodes n ON n.id = fm.node_id WHERE n.id IS NULL"
                ).fetchone()[0] == 0

                assert self._community_assignment_signature(store) == (
                    self._community_assignment_signature(clean)
                )
                assert len(get_communities(store, min_size=0)) == len(
                    get_communities(clean, min_size=0)
                )
                assigned_inc = store._conn.execute(
                    "SELECT COUNT(*) FROM nodes WHERE community_id IS NOT NULL"
                ).fetchone()[0]
                assigned_clean = clean._conn.execute(
                    "SELECT COUNT(*) FROM nodes WHERE community_id IS NOT NULL"
                ).fetchone()[0]
                assert assigned_inc == assigned_clean
            finally:
                clean.close()
        finally:
            store.close()


class TestRacingSaveSnapshotCoherence:
    """Regression tests for #746: a file saved while it is being indexed.

    Every parse-and-store path must be a pure function of one byte snapshot:
    the stored ``file_hash`` is the hash of the bytes that were actually
    parsed, and no parse decision may come from a second read of the file.
    Otherwise a save racing the indexer can persist a partial (or empty)
    parse under the final file hash, and the file is silently under-indexed
    until it changes again.
    """

    def test_save_racing_parse_probe_does_not_wipe_extensionless_script(
        self, tmp_path, monkeypatch,
    ):
        """A save racing the parse-stage shebang probe must not wipe an
        extension-less script from the graph.

        Timeline being simulated: the user edits ``tool`` (v1 -> v2); the
        watcher hands the file to ``incremental_update``; the change filter
        still sees the intact file, but by the time ``parse_bytes`` runs its
        shebang probe an editor save (truncate+rewrite) has momentarily
        emptied the file on disk; the save then completes with the same v2
        bytes. Before the fix, the parse-stage probe re-read the empty disk
        file, detected no language, and a complete v2 snapshot parsed to zero
        nodes — leaving the graph silently missing the file while ``status``
        reports it up to date.
        """
        script = tmp_path / "tool"
        v1 = b"#!/usr/bin/env python3\n\ndef damaged():\n    return 0\n"
        v2 = b"#!/usr/bin/env python3\n\ndef damaged_v2():\n    return 1\n"
        script.write_bytes(v1)

        store = GraphStore(tmp_path / "test.db")
        try:
            incremental_update(
                tmp_path, store, changed_files=["tool"], reconcile_stale=False,
            )
            names = {
                n.name
                for n in store.get_nodes_by_file(str(script))
                if n.kind == "Function"
            }
            assert "damaged" in names

            script.write_bytes(v2)  # the user's edit

            # First probe (the change filter) sees the intact file; every
            # later on-disk probe hits the mid-save empty window.
            real_open = Path.open
            probes = {"count": 0}

            def racing_open(path_self, *args, **kwargs):
                if path_self == script and args[:1] == ("rb",):
                    probes["count"] += 1
                    if probes["count"] >= 2:
                        return io.BytesIO(b"")
                return real_open(path_self, *args, **kwargs)

            monkeypatch.setattr(Path, "open", racing_open)
            incremental_update(
                tmp_path, store, changed_files=["tool"], reconcile_stale=False,
            )
            monkeypatch.undo()

            nodes = store.get_nodes_by_file(str(script))
            names = {n.name for n in nodes if n.kind == "Function"}
            assert "damaged_v2" in names, (
                "a save racing the parse-stage shebang probe wiped the "
                "script from the graph"
            )
            # The stored hash is the hash of the bytes actually parsed,
            # which here equal the final on-disk content.
            assert nodes[0].file_hash == hashlib.sha256(v2).hexdigest()
        finally:
            store.close()

    def test_mid_save_read_stores_hash_of_parsed_snapshot(
        self, tmp_path, monkeypatch,
    ):
        """The serial incremental path must store the hash of the bytes it
        actually parsed. When the parse-stage read races a save and captures a
        partial file, the stored hash is the partial content's hash, so the
        file still looks stale against the final on-disk bytes and the next
        update repairs it.
        """
        py = tmp_path / "mod.py"
        prefix = b"def full_one():\n    return 1\n"
        final = prefix + b"\n\ndef full_two():\n    return 2\n"
        py.write_bytes(final)

        store = GraphStore(tmp_path / "test.db")
        try:
            reads = {"count": 0}
            real_read_bytes = Path.read_bytes

            def mid_save_read(path_self):
                if path_self == py:
                    reads["count"] += 1
                    if reads["count"] == 2:  # the parse-stage read
                        return prefix
                return real_read_bytes(path_self)

            monkeypatch.setattr(Path, "read_bytes", mid_save_read)
            incremental_update(tmp_path, store, changed_files=["mod.py"])
            monkeypatch.undo()

            nodes = store.get_nodes_by_file(str(py))
            assert nodes, "racing read must not wipe the file from the graph"
            names = {n.name for n in nodes if n.kind == "Function"}
            assert names == {"full_one"}
            stored_hash = nodes[0].file_hash
            assert stored_hash == hashlib.sha256(prefix).hexdigest()
            assert stored_hash != hashlib.sha256(final).hexdigest()

            # The stale hash makes the next update re-index the file.
            incremental_update(tmp_path, store, changed_files=["mod.py"])
            nodes = store.get_nodes_by_file(str(py))
            names = {n.name for n in nodes if n.kind == "Function"}
            assert names == {"full_one", "full_two"}
            assert nodes[0].file_hash == hashlib.sha256(final).hexdigest()
        finally:
            store.close()


class TestParallelParsing:
    class _TrackedFuture:
        def __init__(self, value=None, error=None):
            self.value = value
            self.error = error
            self.cancelled = False

        def result(self):
            if self.error is not None:
                raise self.error
            return self.value

        def cancel(self):
            self.cancelled = True
            return True

    class _ImmediateExecutor:
        def __init__(self, results=None, errors=None):
            self.results = iter(results or [])
            self.errors = iter(errors or [])
            self.futures = []
            self.submitted = []

        def submit(self, function, chunk):
            self.submitted.extend(rel_path for rel_path, _root in chunk)
            error = next(self.errors, None)
            future = TestParallelParsing._TrackedFuture(
                value=[
                    next(self.results, (rel_path, [], [], None, ""))
                    for rel_path, _root in chunk
                ],
                error=error,
            )
            self.futures.append(future)
            return future

    @pytest.mark.parametrize("operation", ["full", "incremental"])
    def test_parallel_build_bounds_slow_consumer(self, tmp_path, monkeypatch, operation):
        (tmp_path / ".git").mkdir()
        files = [f"mod{i}.py" for i in range(12)]
        for filename in files:
            (tmp_path / filename).write_text("value = 1\n")

        class TrackingFuture:
            def __init__(self, future, executor):
                self.future = future
                self.executor = executor
                self.consumed = False

            def result(self):
                try:
                    return self.future.result()
                finally:
                    if not self.consumed:
                        self.consumed = True
                        self.executor.outstanding -= 1

            def cancel(self):
                return self.future.cancel()

        class TrackingExecutor:
            def __init__(self, max_workers):
                self.pool = incremental_module.concurrent.futures.ThreadPoolExecutor(
                    max_workers=max_workers,
                )
                self.outstanding = 0
                self.max_outstanding = 0
                self.submitted_files = []

            def submit(self, function, args):
                self.outstanding += 1
                self.max_outstanding = max(self.max_outstanding, self.outstanding)
                files_in_task = args if isinstance(args, list) else [args]
                self.submitted_files.extend(rel_path for rel_path, _root in files_in_task)
                return TrackingFuture(self.pool.submit(function, args), self)

            def map(self, function, iterable, chunksize=1):
                futures = [self.submit(function, args) for args in iterable]
                return (future.result() for future in futures)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                self.pool.shutdown(wait=True)

        monkeypatch.setattr(incremental_module, "_MAX_PARSE_WORKERS", 2)
        executors = []

        def make_executor(_max_workers):
            executor = TrackingExecutor(max_workers=2)
            executors.append(executor)
            return executor

        monkeypatch.setattr(incremental_module, "_parse_executor", make_executor)
        monkeypatch.setattr(
            incremental_module,
            "_parse_single_file",
            lambda args: (args[0], [], [], None, "hash"),
        )
        if operation == "full":
            monkeypatch.setattr(
                incremental_module,
                "_collect_files",
                lambda *_args, **_kwargs: (files, [], {}),
            )

        store = GraphStore(tmp_path / f"{operation}.db")
        stored_files = []
        store_file_nodes_edges = store.store_file_nodes_edges

        def slow_store(path, nodes, edges, file_hash):
            time.sleep(0.01)
            stored_files.append(Path(path).name)
            store_file_nodes_edges(path, nodes, edges, file_hash)

        monkeypatch.setattr(store, "store_file_nodes_edges", slow_store)
        try:
            if operation == "full":
                result = full_build(tmp_path, store)
                expected_order = files
            else:
                result = incremental_update(
                    tmp_path,
                    store,
                    changed_files=files,
                    reconcile_stale=False,
                )
                expected_order = executors[0].submitted_files
        finally:
            store.close()

        assert result["errors"] == []
        assert executors[0].max_outstanding <= 4
        assert executors[0].max_outstanding > 1
        assert stored_files == expected_order

    def test_bounded_parse_results_cancels_pending_on_close(self):
        executor = self._ImmediateExecutor()
        results = incremental_module._bounded_parse_results(
            executor,
            [(f"mod{i}.py", "/repo") for i in range(5)],
            max_outstanding=2,
            chunk_size=1,
        )

        assert next(results)[0] == "mod0.py"
        # Taking mod0 refills the window before mod0 is handed out.
        assert executor.submitted == ["mod0.py", "mod1.py", "mod2.py"]
        results.close()

        assert executor.futures[1].cancelled
        assert executor.futures[2].cancelled
        assert executor.submitted == ["mod0.py", "mod1.py", "mod2.py"]

    def test_bounded_parse_results_preserves_parse_errors(self):
        error_result = ("mod0.py", [], [], "parse failed", "")
        executor = self._ImmediateExecutor(results=[error_result])

        results = incremental_module._bounded_parse_results(
            executor,
            [("mod0.py", "/repo")],
            max_outstanding=2,
        )

        assert list(results) == [error_result]

    def test_bounded_parse_results_propagates_future_errors_and_cancels_pending(self):
        executor = self._ImmediateExecutor(errors=[RuntimeError("worker failed")])
        results = incremental_module._bounded_parse_results(
            executor,
            [(f"mod{i}.py", "/repo") for i in range(5)],
            max_outstanding=3,
        )

        with pytest.raises(RuntimeError, match="worker failed"):
            next(results)

        assert all(future.cancelled for future in executor.futures[1:])

    def test_parse_single_file(self, tmp_path):
        py_file = tmp_path / "single.py"
        py_file.write_text("def foo():\n    pass\n")
        rel_path, nodes, edges, error, fhash = _parse_single_file(
            ("single.py", str(tmp_path))
        )
        assert rel_path == "single.py"
        assert error is None
        assert len(nodes) > 0
        assert fhash != ""

    def test_parse_single_file_missing(self, tmp_path):
        rel_path, nodes, edges, error, fhash = _parse_single_file(
            ("missing.py", str(tmp_path))
        )
        assert error is not None
        assert nodes == []
        assert edges == []

    def test_parse_single_file_reuses_parser_in_worker(self, tmp_path):
        (tmp_path / "first.py").write_text("first = 1\n")
        (tmp_path / "second.py").write_text("second = 2\n")

        with patch.object(incremental_module, "CodeParser") as parser_cls:
            parser_cls.return_value.parse_bytes.return_value = ([], [])
            _parse_single_file(("first.py", str(tmp_path)))
            _parse_single_file(("second.py", str(tmp_path)))

        parser_cls.assert_called_once_with(tmp_path)
        assert parser_cls.return_value.parse_bytes.call_count == 2

    def test_parse_single_file_does_not_reuse_parser_across_repos(self, tmp_path):
        first_repo = tmp_path / "first"
        second_repo = tmp_path / "second"
        first_repo.mkdir()
        second_repo.mkdir()
        (first_repo / "mod.py").write_text("first = 1\n")
        (second_repo / "mod.py").write_text("second = 2\n")

        with patch.object(incremental_module, "CodeParser") as parser_cls:
            parser_cls.return_value.parse_bytes.return_value = ([], [])
            _parse_single_file(("mod.py", str(first_repo)))
            _parse_single_file(("mod.py", str(second_repo)))

        assert parser_cls.call_args_list == [
            call(first_repo),
            call(second_repo),
        ]

    def test_parse_single_file_keeps_thread_worker_parsers_isolated(self, tmp_path):
        files = ["first.py", "second.py"]
        for filename in files:
            (tmp_path / filename).write_text(f"name = {filename!r}\n")

        barrier = incremental_module.threading.Barrier(len(files))
        parser_instances = []

        class BlockingParser:
            def __init__(self, repo_root):
                self.repo_root = repo_root
                parser_instances.append(self)

            def parse_bytes(self, path, raw):
                barrier.wait(timeout=5)
                return [], []

        with patch.object(incremental_module, "CodeParser", BlockingParser):
            with incremental_module.concurrent.futures.ThreadPoolExecutor(
                max_workers=len(files)
            ) as executor:
                results = list(
                    executor.map(
                        _parse_single_file,
                        [(filename, str(tmp_path)) for filename in files],
                    )
                )

        assert len(parser_instances) == len(files)
        assert all(result[3] is None for result in results)

    def test_parallel_build_produces_same_results(self, tmp_path):
        """Serial and parallel builds produce identical node/edge counts."""
        (tmp_path / ".git").mkdir()
        # Create several Python files
        for i in range(10):
            (tmp_path / f"mod{i}.py").write_text(
                f"def func_{i}():\n    return {i}\n\n"
                f"class Cls{i}:\n    pass\n"
            )

        tracked = [f"mod{i}.py" for i in range(10)]
        mock_target = "code_review_graph.incremental.get_all_tracked_files"

        # Serial build
        db_serial = tmp_path / "serial.db"
        store_serial = GraphStore(db_serial)
        try:
            with patch(mock_target, return_value=tracked):
                with patch.dict("os.environ", {"CRG_SERIAL_PARSE": "1"}):
                    result_serial = full_build(tmp_path, store_serial)
            serial_nodes = result_serial["total_nodes"]
            serial_edges = result_serial["total_edges"]
            serial_files = result_serial["files_parsed"]
        finally:
            store_serial.close()

        # Parallel build
        db_parallel = tmp_path / "parallel.db"
        store_parallel = GraphStore(db_parallel)
        try:
            with patch(mock_target, return_value=tracked):
                with patch.dict("os.environ", {"CRG_SERIAL_PARSE": ""}):
                    result_parallel = full_build(tmp_path, store_parallel)
            parallel_nodes = result_parallel["total_nodes"]
            parallel_edges = result_parallel["total_edges"]
            parallel_files = result_parallel["files_parsed"]
        finally:
            store_parallel.close()

        assert serial_files == parallel_files
        assert serial_nodes == parallel_nodes
        assert serial_edges == parallel_edges


class TestMultiHopDependents:
    """Tests for N-hop dependent discovery."""

    def _make_chain_store(self, tmp_path):
        """Build A -> B -> C chain in the graph."""
        from code_review_graph.parser import EdgeInfo, NodeInfo

        db_path = tmp_path / "chain.db"
        store = GraphStore(db_path)
        for name, path in [("a", "/a.py"), ("b", "/b.py"), ("c", "/c.py")]:
            store.upsert_node(NodeInfo(
                kind="File", name=path, file_path=path,
                line_start=1, line_end=10, language="python",
            ))
            store.upsert_node(NodeInfo(
                kind="Function", name=f"func_{name}", file_path=path,
                line_start=2, line_end=8, language="python",
            ))
        # A imports B, B imports C
        store.upsert_edge(EdgeInfo(
            kind="IMPORTS_FROM", source="/a.py::func_a",
            target="/b.py::func_b", file_path="/a.py", line=1,
        ))
        store.upsert_edge(EdgeInfo(
            kind="IMPORTS_FROM", source="/b.py::func_b",
            target="/c.py::func_c", file_path="/b.py", line=1,
        ))
        store.commit()
        return store

    def test_single_hop_finds_direct_only(self, tmp_path):
        store = self._make_chain_store(tmp_path)
        try:
            deps = _single_hop_dependents(store, "/c.py")
            assert "/b.py" in deps
            assert "/a.py" not in deps
        finally:
            store.close()

    def test_one_hop_finds_b_not_a(self, tmp_path):
        store = self._make_chain_store(tmp_path)
        try:
            deps = find_dependents(store, "/c.py", max_hops=1)
            assert "/b.py" in deps
            assert "/a.py" not in deps
        finally:
            store.close()

    def test_two_hops_finds_b_and_a(self, tmp_path):
        store = self._make_chain_store(tmp_path)
        try:
            deps = find_dependents(store, "/c.py", max_hops=2)
            assert "/b.py" in deps
            assert "/a.py" in deps
        finally:
            store.close()

    def test_cap_triggers_on_many_files(self, tmp_path):
        """The 500-file cap prevents runaway expansion."""
        from code_review_graph.parser import EdgeInfo, NodeInfo

        db_path = tmp_path / "big.db"
        store = GraphStore(db_path)
        try:
            # Hub node that many files depend on
            store.upsert_node(NodeInfo(
                kind="File", name="/hub.py", file_path="/hub.py",
                line_start=1, line_end=10, language="python",
            ))
            store.upsert_node(NodeInfo(
                kind="Function", name="hub_func", file_path="/hub.py",
                line_start=2, line_end=8, language="python",
            ))
            for i in range(600):
                path = f"/dep{i}.py"
                store.upsert_node(NodeInfo(
                    kind="File", name=path, file_path=path,
                    line_start=1, line_end=10, language="python",
                ))
                store.upsert_node(NodeInfo(
                    kind="Function", name=f"func_{i}", file_path=path,
                    line_start=2, line_end=8, language="python",
                ))
                store.upsert_edge(EdgeInfo(
                    kind="IMPORTS_FROM", source=f"{path}::func_{i}",
                    target="/hub.py::hub_func", file_path=path, line=1,
                ))
            store.commit()

            # Even with high max_hops, cap should limit results
            deps = find_dependents(store, "/hub.py", max_hops=5)
            assert len(deps) <= 500
        finally:
            store.close()

    def test_truncated_flag_set_when_capped(self, tmp_path):
        """Regression test for #261: find_dependents must set
        DependentList.truncated = True when the result is capped."""
        from code_review_graph.parser import EdgeInfo, NodeInfo

        db_path = tmp_path / "trunc.db"
        store = GraphStore(db_path)
        try:
            store.upsert_node(NodeInfo(
                kind="File", name="/hub.py", file_path="/hub.py",
                line_start=1, line_end=10, language="python",
            ))
            store.upsert_node(NodeInfo(
                kind="Function", name="hub_func", file_path="/hub.py",
                line_start=2, line_end=8, language="python",
            ))
            for i in range(600):
                path = f"/dep{i}.py"
                store.upsert_node(NodeInfo(
                    kind="File", name=path, file_path=path,
                    line_start=1, line_end=10, language="python",
                ))
                store.upsert_node(NodeInfo(
                    kind="Function", name=f"func_{i}", file_path=path,
                    line_start=2, line_end=8, language="python",
                ))
                store.upsert_edge(EdgeInfo(
                    kind="IMPORTS_FROM", source=f"{path}::func_{i}",
                    target="/hub.py::hub_func", file_path=path, line=1,
                ))
            store.commit()

            deps = find_dependents(store, "/hub.py", max_hops=5)
            assert len(deps) <= 500
            # The key assertion: truncated flag must be set.
            assert deps.truncated is True, (
                "DependentList.truncated should be True when capped at "
                "_MAX_DEPENDENT_FILES, but it was False"
            )
        finally:
            store.close()

    def test_truncated_flag_false_when_not_capped(self, tmp_path):
        """Regression test for #261: find_dependents must set
        DependentList.truncated = False when the result is complete."""
        store = self._make_chain_store(tmp_path)
        try:
            deps = find_dependents(store, "/c.py", max_hops=2)
            assert deps.truncated is False, (
                "DependentList.truncated should be False when the "
                "expansion completed without hitting the cap"
            )
        finally:
            store.close()


class TestStartWatchThread:
    @patch("code_review_graph.incremental.watch")
    def test_starts_background_thread(self, mock_watch, tmp_path):
        """start_watch_thread returns a running thread when watchdog is available."""
        import threading
        barrier = threading.Event()
        mock_watch.side_effect = lambda *a, **kw: barrier.wait(timeout=5)
        db_path = tmp_path / "graph.db"
        store = GraphStore(db_path)
        try:
            thread = start_watch_thread(tmp_path, store, daemon=True)
            assert thread is not None
            assert thread.daemon is True
            assert thread.is_alive()
        finally:
            barrier.set()
            store.close()


class TestWatchReconciliation:
    @pytest.mark.parametrize(
        "event_factory",
        [
            pytest.param("FileOpenedEvent", id="file-opened"),
            pytest.param("FileClosedEvent", id="file-closed"),
            pytest.param("FileClosedNoWriteEvent", id="file-closed-no-write"),
            pytest.param("DirModifiedEvent", id="directory-modified"),
        ],
    )
    def test_watch_dispatch_ignores_irrelevant_events(self, tmp_path, event_factory):
        from watchdog import events

        # FileClosedNoWriteEvent arrived in watchdog 5. Our code filters on the
        # event_type string, so the watchdog 4 floor is fine at runtime.
        if not hasattr(events, event_factory):
            pytest.skip(f"this watchdog has no {event_factory}")

        store = GraphStore(tmp_path / "graph.db")
        debouncer = MagicMock()
        with patch(
            "code_review_graph.incremental._WatchDebouncer",
            return_value=debouncer,
        ):
            handler = _create_watch_handler(tmp_path, store, None)
        try:
            event_type = getattr(events, event_factory)

            handler.dispatch(event_type(str(tmp_path / "source.py")))

            debouncer.handle_event.assert_not_called()
        finally:
            store.close()

    def test_watch_file_batch_skips_repository_inventory(self, tmp_path):
        source = tmp_path / "source.py"
        source.write_text("def source():\n    return 1\n")
        store = GraphStore(tmp_path / "graph.db")
        handler = _create_watch_handler(tmp_path, store, None)
        try:
            from watchdog.events import FileModifiedEvent

            with patch(
                "code_review_graph.incremental.collect_all_files",
                side_effect=AssertionError("watch batch inventoried repository"),
            ):
                handler.process([FileModifiedEvent(str(source))])

            assert store.get_nodes_by_file(str(source))
        finally:
            store.close()

    def test_watch_reconciles_before_observer_startup(self, tmp_path):
        deleted = tmp_path / "offline.py"
        deleted.write_text("def offline():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        incremental_update(tmp_path, store, changed_files=["offline.py"])
        deleted.unlink()
        callback_count = 0

        def on_files_updated(_store):
            nonlocal callback_count
            callback_count += 1

        stop = threading.Event()
        stop.set()  # the loop ends at its first tick
        try:
            with patch("watchdog.observers.Observer") as observer:
                watch(tmp_path, store, on_files_updated=on_files_updated, stop_event=stop)
            assert callback_count == 1
            assert store.get_all_files() == []
            observer.return_value.start.assert_called_once()
        finally:
            store.close()

    def test_watch_startup_postprocess_warning_stops_observer(self, tmp_path):
        import sqlite3

        from code_review_graph.postprocessing import run_post_processing

        deleted = tmp_path / "offline.py"
        deleted.write_text("def offline():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        incremental_update(tmp_path, store, changed_files=["offline.py"])
        deleted.unlink()
        stop = threading.Event()
        stop.set()  # if startup ever passes, the loop ends at its first tick
        try:
            with (
                patch("watchdog.observers.Observer") as observer,
                # Patch the entry point post-processing calls, not the
                # rebuild underneath it: whether a sync rebuilds or applies
                # a delta depends on how much of the graph moved, and this
                # test is about the warning, not about which path ran.
                patch(
                    "code_review_graph.search.update_fts_index",
                    side_effect=sqlite3.OperationalError("forced FTS failure"),
                ),
                pytest.raises(
                    RuntimeError,
                    match="post-processing reported warnings",
                ),
            ):
                watch(tmp_path, store, on_files_updated=run_post_processing, stop_event=stop)

            # The observer starts before startup work (PR #1108), so failing
            # closed means it is stopped and joined before watch() raises.
            observer.return_value.start.assert_called_once_with()
            observer.return_value.stop.assert_called()
            observer.return_value.join.assert_called()
        finally:
            store.close()

    def test_watch_file_move_runs_one_serialized_callback(self, tmp_path):
        source = tmp_path / "source.py"
        destination = tmp_path / "destination.py"
        source.write_text("def moved():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        incremental_update(tmp_path, store, changed_files=["source.py"])
        callback_count = 0
        def on_files_updated(_store):
            nonlocal callback_count
            callback_count += 1

        handler = _create_watch_handler(tmp_path, store, on_files_updated)
        try:
            from watchdog.events import FileMovedEvent

            source.rename(destination)
            handler.process([FileMovedEvent(str(source), str(destination))])
            assert callback_count == 1
            assert store.get_nodes_by_file(str(source)) == []
            assert store.get_nodes_by_file(str(destination))
        finally:
            store.close()

    def test_watch_noop_batch_does_not_call_callback(self, tmp_path):
        source = tmp_path / "source.py"
        source.write_text("def unchanged():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        incremental_update(tmp_path, store, changed_files=["source.py"])
        callback_count = 0

        def on_files_updated(_store):
            nonlocal callback_count
            callback_count += 1

        handler = _create_watch_handler(tmp_path, store, on_files_updated)
        try:
            from watchdog.events import FileModifiedEvent

            source.touch()
            handler.process([FileModifiedEvent(str(source))])
            assert callback_count == 0
        finally:
            store.close()

    def test_watch_pure_file_deletion_counts_change_and_calls_callback_once(self, tmp_path):
        source = tmp_path / "deleted.py"
        source.write_text("def deleted():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        incremental_update(tmp_path, store, changed_files=["deleted.py"])
        source.unlink()
        callback = MagicMock()
        handler = _create_watch_handler(tmp_path, store, callback)
        try:
            from watchdog.events import FileDeletedEvent

            handler.process([FileDeletedEvent(str(source))])

            callback.assert_called_once_with(store)
            assert store.get_nodes_by_file(str(source)) == []
        finally:
            store.close()

    def test_watch_directory_create_indexes_parseable_descendants(self, tmp_path):
        store = GraphStore(tmp_path / "graph.db")
        handler = _create_watch_handler(tmp_path, store, None)
        package = tmp_path / "package"
        package.mkdir()
        source = package / "created.py"
        source.write_text("def created():\n    pass\n")
        try:
            from watchdog.events import DirCreatedEvent

            handler.process([DirCreatedEvent(str(package))])

            assert store.get_nodes_by_file(str(source))
        finally:
            store.close()

    def test_watch_directory_move_replaces_source_tree(self, tmp_path):
        source_dir = tmp_path / "source"
        source_dir.mkdir()
        source = source_dir / "moved.py"
        source.write_text("def moved():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        incremental_update(tmp_path, store, changed_files=["source/moved.py"])
        destination_dir = tmp_path / "destination"
        source_dir.rename(destination_dir)
        destination = destination_dir / "moved.py"
        handler = _create_watch_handler(tmp_path, store, None)
        try:
            from watchdog.events import DirMovedEvent

            with patch(
                "code_review_graph.incremental.collect_all_files",
                side_effect=AssertionError("directory move inventoried repository"),
            ):
                handler.process([DirMovedEvent(str(source_dir), str(destination_dir))])

            assert store.get_nodes_by_file(str(source)) == []
            assert store.get_nodes_by_file(str(destination))
        finally:
            store.close()

    def test_watch_directory_delete_reconciles_descendants(self, tmp_path):
        package = tmp_path / "package"
        package.mkdir()
        source = package / "deleted.py"
        source.write_text("def deleted():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        incremental_update(tmp_path, store, changed_files=["package/deleted.py"])
        source.unlink()
        package.rmdir()
        handler = _create_watch_handler(tmp_path, store, None)
        try:
            from watchdog.events import DirDeletedEvent

            with patch(
                "code_review_graph.incremental.collect_all_files",
                side_effect=AssertionError("directory delete inventoried repository"),
            ):
                handler.process([DirDeletedEvent(str(package))])

            assert store.get_nodes_by_file(str(source)) == []
        finally:
            store.close()

    def test_watch_symlink_events_are_rejected(self, tmp_path):
        target = tmp_path / "target.py"
        target.write_text("def target():\n    pass\n")
        linked_file = tmp_path / "linked.py"
        try:
            linked_file.symlink_to(target)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink privilege unavailable")
            raise
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        (real_dir / "inside.py").write_text("def inside():\n    pass\n")
        linked_dir = tmp_path / "linked_dir"
        linked_dir.symlink_to(real_dir, target_is_directory=True)
        store = GraphStore(tmp_path / "graph.db")
        handler = _create_watch_handler(tmp_path, store, None)
        try:
            from watchdog.events import DirCreatedEvent, FileCreatedEvent

            handler.process(
                [FileCreatedEvent(str(linked_file)), DirCreatedEvent(str(linked_dir))]
            )

            assert store.get_all_files() == []
        finally:
            store.close()

    def test_watch_rejects_file_below_symlinked_ancestor_outside_repo(self, tmp_path):
        outside = tmp_path.parent / f"{tmp_path.name}-outside"
        outside.mkdir()
        outside_file = outside / "escaped.py"
        outside_file.write_text("def escaped():\n    pass\n")
        linked_dir = tmp_path / "linked"
        try:
            linked_dir.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink privilege unavailable")
            raise
        store = GraphStore(tmp_path / "graph.db")
        callback = MagicMock()
        handler = _create_watch_handler(tmp_path, store, callback)
        try:
            from watchdog.events import DirCreatedEvent, FileCreatedEvent

            handler.process(
                [
                    FileCreatedEvent(str(linked_dir / "escaped.py")),
                    DirCreatedEvent(str(linked_dir)),
                ]
            )

            callback.assert_not_called()
            assert store.get_all_files() == []
        finally:
            store.close()
            outside_file.unlink()
            outside.rmdir()

    def test_watch_update_and_callback_never_overlap(self, tmp_path):
        source = tmp_path / "source.py"
        source.write_text("def source():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        active = False
        phases = []

        def callback(_store):
            nonlocal active
            assert active is False
            phases.append("callback")

        handler = _create_watch_handler(tmp_path, store, callback)
        original_update = incremental_module.incremental_update

        def tracked_update(*args, **kwargs):
            nonlocal active
            assert active is False
            active = True
            phases.append("update")
            try:
                return original_update(*args, **kwargs)
            finally:
                active = False

        try:
            from watchdog.events import FileCreatedEvent

            with patch("code_review_graph.incremental.incremental_update", tracked_update):
                handler.process([FileCreatedEvent(str(source))])

            assert phases == ["update", "callback"]
        finally:
            store.close()

    def test_watch_update_failure_propagates_to_boundary(self, tmp_path):
        broken = tmp_path / "broken.py"
        broken.write_text("def broken():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        handler = _create_watch_handler(tmp_path, store, None)
        try:
            from watchdog.events import FileCreatedEvent

            with patch(
                "code_review_graph.incremental.incremental_update",
                side_effect=RuntimeError("update failed"),
            ):
                handler.process([FileCreatedEvent(str(broken))])

            with pytest.raises(RuntimeError, match="watch update failed"):
                handler.raise_if_failed()
        finally:
            store.close()

    def test_watch_incremental_error_result_propagates_to_boundary(self, tmp_path):
        source = tmp_path / "source.py"
        source.write_text("def source():\n    return 1\n")
        store = GraphStore(tmp_path / "graph.db")
        handler = _create_watch_handler(tmp_path, store, None)
        try:
            from watchdog.events import FileCreatedEvent

            with patch(
                "code_review_graph.incremental.CodeParser.parse_bytes",
                side_effect=RuntimeError("forced parse failure"),
            ):
                handler.process([FileCreatedEvent(str(source))])

            with pytest.raises(RuntimeError, match="watch update failed") as exc_info:
                handler.raise_if_failed()
            assert "source.py: forced parse failure" in str(exc_info.value.__cause__)
        finally:
            store.close()

    def test_watch_callback_failure_propagates_to_boundary(self, tmp_path):
        source = tmp_path / "source.py"
        source.write_text("def source():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")

        def failing_callback(_store):
            raise RuntimeError("callback failed")

        handler = _create_watch_handler(tmp_path, store, failing_callback)
        try:
            from watchdog.events import FileCreatedEvent

            handler.process([FileCreatedEvent(str(source))])

            with pytest.raises(RuntimeError, match="watch update failed"):
                handler.raise_if_failed()
        finally:
            store.close()

    def test_watch_parse_errors_propagate_to_boundary(self, tmp_path):
        broken = tmp_path / "broken.py"
        broken.write_text("def broken():\n    pass\n")
        store = GraphStore(tmp_path / "graph.db")
        handler = _create_watch_handler(tmp_path, store, None)
        result = {
            "files_updated": 0,
            "errors": [{"file": "broken.py", "error": "parse failed"}],
        }
        try:
            from watchdog.events import FileCreatedEvent

            with patch(
                "code_review_graph.incremental.incremental_update",
                return_value=result,
            ):
                handler.process([FileCreatedEvent(str(broken))])

            with pytest.raises(RuntimeError, match="watch update failed"):
                handler.raise_if_failed()
        finally:
            store.close()

    @pytest.mark.parametrize("filename", ["unsupported.txt", "binary.py"])
    def test_watch_unsupported_or_binary_paths_skip_postprocessing(self, tmp_path, filename):
        source = tmp_path / filename
        content = b"plain text" if filename.endswith(".txt") else b"\x00binary"
        source.write_bytes(content)
        store = GraphStore(tmp_path / "graph.db")
        callback = MagicMock()
        handler = _create_watch_handler(tmp_path, store, callback)
        try:
            from watchdog.events import FileCreatedEvent

            handler.process([FileCreatedEvent(str(source))])

            callback.assert_not_called()
            assert store.get_all_files() == []
        finally:
            store.close()

    def test_watch_postprocess_warning_result_propagates_to_boundary(self, tmp_path):
        import sqlite3

        from watchdog.events import FileCreatedEvent

        from code_review_graph.postprocessing import run_post_processing

        source = tmp_path / "source.py"
        source.write_text("def source():\n    return 1\n")
        store = GraphStore(tmp_path / "graph.db")
        handler = _create_watch_handler(tmp_path, store, run_post_processing)
        try:
            with patch(
                "code_review_graph.search.rebuild_fts_index",
                side_effect=sqlite3.OperationalError("forced FTS failure"),
            ):
                handler.process([FileCreatedEvent(str(source))])

            with pytest.raises(RuntimeError, match="watch update failed") as exc_info:
                handler.raise_if_failed()
            assert "FTS index rebuild failed" in str(exc_info.value.__cause__)
        finally:
            store.close()

    def test_returns_none_when_watchdog_unavailable(self, tmp_path):
        """start_watch_thread returns None when watchdog is not installed."""
        db_path = tmp_path / "graph.db"
        store = GraphStore(db_path)
        try:
            with patch.dict("sys.modules", {"watchdog": None}):
                thread = start_watch_thread(tmp_path, store, daemon=True)
            assert thread is None
        finally:
            store.close()


class TestRenamePurgeParity:
    """Issue #684: a rename must purge the old path so an incremental update
    converges to the same graph as a full rebuild."""

    def _git(self, cwd, *args):
        subprocess.run(
            ["git", "-c", "user.email=t@test", "-c", "user.name=t", *args],
            cwd=str(cwd), check=True, capture_output=True,
        )

    def test_decode_name_status_emits_both_rename_paths(self):
        out = b"M\0app.py\0R100\0old.py\0new.py\0A\0added.py\0"
        assert _decode_name_status_paths(out) == ["app.py", "old.py", "new.py", "added.py"]

    def test_decode_name_status_copy_records_and_dedupe(self):
        out = b"C75\0src/a.py\0src/b.py\0M\0src/a.py\0"
        assert _decode_name_status_paths(out) == ["src/a.py", "src/b.py"]

    def test_decode_name_status_empty(self):
        assert _decode_name_status_paths(b"") == []

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_changed_files_reports_both_sides_of_rename(self, mock_run, tmp_path):
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=b"R100\0old.py\0new.py\0"),
            MagicMock(returncode=0, stdout=b""),
        ]
        assert get_changed_files(tmp_path) == ["old.py", "new.py"]

    def test_rename_purges_old_path_end_to_end(self, tmp_path):
        self._git(tmp_path, "init", "-q")
        (tmp_path / ".gitignore").write_text("g.db*\n")
        (tmp_path / "a.py").write_text("def foo():\n    return 1\n")
        self._git(tmp_path, "add", ".")
        self._git(tmp_path, "commit", "-qm", "init")

        store = GraphStore(tmp_path / "g.db")
        try:
            incremental_update(tmp_path, store, changed_files=["a.py"])
            assert store.get_nodes_by_file(str(tmp_path / "a.py"))

            self._git(tmp_path, "mv", "a.py", "b.py")
            self._git(tmp_path, "commit", "-qm", "rename")

            changed = get_changed_files(tmp_path, base="HEAD~1")
            assert set(changed) == {"a.py", "b.py"}

            incremental_update(tmp_path, store, changed_files=changed)
            # Old path fully purged, new path present — full-rebuild parity.
            assert store.get_nodes_by_file(str(tmp_path / "a.py")) == []
            assert store.get_nodes_by_file(str(tmp_path / "b.py"))
        finally:
            store.close()


class TestRevertedContentParity:
    """Issue #817: an edit/revert round trip must not leave ghost nodes."""

    def test_content_scan_runs_only_for_reconciling_updates(self, tmp_path, monkeypatch):
        source = tmp_path / "source.py"
        source.write_text("def foo():\n    return 1\n")
        scan_calls = []

        def fake_content_scan(repo_root, store):
            scan_calls.append(repo_root)
            return [], {}, set()

        monkeypatch.setattr(
            incremental_module,
            "_find_content_mismatches",
            fake_content_scan,
        )

        store = GraphStore(tmp_path / "graph.db")
        try:
            disabled_result = incremental_update(
                tmp_path,
                store,
                changed_files=["source.py"],
                reconcile_stale=False,
            )

            assert disabled_result["files_updated"] == 1
            assert scan_calls == []

            reconciled_result = incremental_update(
                tmp_path,
                store,
                changed_files=[],
                reconcile_stale=True,
            )

            assert reconciled_result["files_updated"] == 0
            assert scan_calls == [tmp_path]
        finally:
            store.close()

    def test_reverted_file_with_empty_diff_is_reparsed(self, tmp_path):
        source = tmp_path / "source.py"
        original = "def foo():\n    return 1\n"
        intermediate = original + "\n\ndef bar():\n    return 2\n"
        source.write_text(original)

        store = GraphStore(tmp_path / "graph.db")
        try:
            incremental_update(tmp_path, store, changed_files=["source.py"])
            function_names = {
                node.name for node in store.get_nodes_by_file(str(source))
                if node.kind == "Function"
            }
            assert function_names == {"foo"}

            source.write_text(intermediate)
            incremental_update(tmp_path, store, changed_files=["source.py"])
            function_names = {
                node.name for node in store.get_nodes_by_file(str(source))
                if node.kind == "Function"
            }
            assert function_names == {"foo", "bar"}

            source.write_text(original)
            result = incremental_update(tmp_path, store, changed_files=[])

            assert result["changed_files"] == ["source.py"]
            assert result["files_updated"] == 1
            function_names = {
                node.name for node in store.get_nodes_by_file(str(source))
                if node.kind == "Function"
            }
            assert function_names == {"foo"}
        finally:
            store.close()

    def test_reverted_file_is_reconciled_alongside_another_change(self, tmp_path):
        source = tmp_path / "source.py"
        other = tmp_path / "other.py"
        original = "def foo():\n    return 1\n"
        intermediate = original + "\n\ndef bar():\n    return 2\n"
        source.write_text(original)
        other.write_text("def other():\n    return 3\n")

        store = GraphStore(tmp_path / "graph.db")
        try:
            incremental_update(
                tmp_path,
                store,
                changed_files=["source.py", "other.py"],
            )

            source.write_text(intermediate)
            incremental_update(tmp_path, store, changed_files=["source.py"])

            source.write_text(original)
            other.write_text("def other():\n    return 4\n")
            result = incremental_update(tmp_path, store, changed_files=["other.py"])

            assert set(result["changed_files"]) == {"other.py", "source.py"}
            assert result["files_updated"] == 2

            source_functions = {
                node.name for node in store.get_nodes_by_file(str(source))
                if node.kind == "Function"
            }
            assert source_functions == {"foo"}
            other_functions = {
                node.name for node in store.get_nodes_by_file(str(other))
                if node.kind == "Function"
            }
            assert other_functions == {"other"}
        finally:
            store.close()


class TestGraphExtraCorruption:
    def test_get_all_files_survives_malformed_extra_and_false_virtual(self, tmp_path):
        """#864: a killed writer can leave extra='' and crash every
        get_all_files caller with SQLite 'malformed JSON'; extra with
        virtual=false must stay visible so reconciliation can purge it."""
        good = tmp_path / "good.py"
        good.write_text("def ok():\n    pass\n")
        store = GraphStore(tmp_path / "test.db")
        try:
            store._conn.execute(
                "INSERT INTO nodes (kind, name, qualified_name, file_path, "
                "extra, updated_at) "
                "VALUES ('Function', 'dead', 'dead', ?, '', 1.0)",
                (str(tmp_path / "killed.py"),),
            )
            store._conn.execute(
                "INSERT INTO nodes (kind, name, qualified_name, file_path, "
                "extra, updated_at) "
                "VALUES ('Class', 'Concrete', 'Concrete', ?, ?, 1.0)",
                (str(tmp_path / "flagged.py"), '{"virtual": false}'),
            )
            store._conn.execute(
                "INSERT INTO nodes (kind, name, qualified_name, file_path, "
                "extra, updated_at) "
                "VALUES ('Event', 'SpringEvent', 'SpringEvent', ?, ?, 1.0)",
                (str(tmp_path / "virtual.py"), '{"virtual": true}'),
            )
            store.commit()

            files = set(store.get_all_files())
            assert str(tmp_path / "killed.py") in files, "malformed extra must not crash"
            assert str(tmp_path / "flagged.py") in files, "virtual=false must remain purgeable"
            assert str(tmp_path / "virtual.py") not in files, "virtual=true stays resolver-managed"
        finally:
            store.close()


# ---------------------------------------------------------------------------
# Change discovery: its own budget (#262 cause 2) and a scoped untracked walk
# (#262 cause 3).
# ---------------------------------------------------------------------------


class TestDiscoveryTimeout:
    """``discovery_timeout`` is the budget for read-only change discovery."""

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        monkeypatch.delenv("CRG_DISCOVERY_TIMEOUT", raising=False)
        # Both variables matter to the precedence below, so neither may leak
        # in from the environment the suite happens to run in.
        monkeypatch.delenv("CRG_GIT_TIMEOUT", raising=False)

    def test_default_is_far_below_the_general_git_budget(self):
        """The point of the variable: discovery cannot inherit 30 seconds.

        Four serial subprocesses at ``CRG_GIT_TIMEOUT`` is a two-minute worst
        case, which is longer than an MCP client will wait (#262).
        """
        assert discovery_timeout() == 5.0
        assert discovery_timeout() < incremental_module._GIT_TIMEOUT

    def test_env_var_is_read_at_call_time_not_import_time(self, monkeypatch):
        """``CRG_GIT_TIMEOUT`` is frozen at import; this one must not be.

        A long-lived MCP server, and any test that sets the variable after
        the module is imported, only sees a value that is read per call.
        """
        monkeypatch.setenv("CRG_DISCOVERY_TIMEOUT", "1.25")
        assert discovery_timeout() == 1.25
        monkeypatch.setenv("CRG_DISCOVERY_TIMEOUT", "0.5")
        assert discovery_timeout() == 0.5

    def test_explicit_override_may_exceed_the_git_budget(self, monkeypatch):
        """An explicit value is an instruction, not a hint; it is not clamped."""
        monkeypatch.setenv("CRG_DISCOVERY_TIMEOUT", "120")
        assert discovery_timeout() == 120.0

    def test_zero_is_honoured_so_a_forced_timeout_stays_testable(
        self, monkeypatch,
    ):
        monkeypatch.setenv("CRG_DISCOVERY_TIMEOUT", "0")
        assert discovery_timeout() == 0.0

    @pytest.mark.parametrize("bad", ["", "   ", "abc", "1.5.2", "-3", "nan"])
    def test_invalid_values_fall_back_instead_of_raising(self, bad, monkeypatch):
        """A bad value inside an MCP tool call must not surface as a crash."""
        monkeypatch.setenv("CRG_DISCOVERY_TIMEOUT", bad)
        assert discovery_timeout() == 5.0

    def test_default_never_exceeds_a_lowered_git_budget(self, monkeypatch):
        """Lowering ``CRG_GIT_TIMEOUT`` still lowers discovery."""
        monkeypatch.setattr(constants_module, "GIT_TIMEOUT", 2)
        assert discovery_timeout() == 2.0

    def test_an_explicitly_raised_git_budget_raises_discovery_too(
        self, monkeypatch,
    ):
        """The documented escape hatch for slow Git must keep working.

        ``CRG_GIT_TIMEOUT`` predates this variable and is what the #262
        reporters were already told to raise. Capping discovery at 5s
        regardless would silently ignore an operator who asked for 120 --
        a knob that stops working is worse than one that never existed.
        """
        monkeypatch.setenv("CRG_GIT_TIMEOUT", "120")
        monkeypatch.setattr(constants_module, "GIT_TIMEOUT", 120)
        assert discovery_timeout() == 120.0

    def test_discovery_variable_still_wins_over_an_explicit_git_budget(
        self, monkeypatch,
    ):
        """The more specific instruction is the one that applies."""
        monkeypatch.setenv("CRG_GIT_TIMEOUT", "120")
        monkeypatch.setattr(constants_module, "GIT_TIMEOUT", 120)
        monkeypatch.setenv("CRG_DISCOVERY_TIMEOUT", "3")
        assert discovery_timeout() == 3.0


class TestDiscoverReviewChanges:
    """The chain a review tool runs when it was not given ``changed_files``."""

    def test_every_step_runs_on_the_discovery_budget(self, tmp_path):
        seen: dict[str, object] = {}

        def fake_resolve(root, base, *, timeout=None, require_vcs=False):
            seen["resolve"] = (timeout, require_vcs)
            return "merge-base-sha"

        def fake_changed(
            root, base, *, timeout=None, strict=False, require_vcs=False,
        ):
            seen["changed"] = (base, timeout, require_vcs)
            return []

        def fake_staged(root, *, timeout=None, require_vcs=False):
            seen["staged"] = (timeout, require_vcs)
            return ["a.py"]

        with (
            patch.object(incremental_module, "resolve_review_base", fake_resolve),
            patch.object(incremental_module, "get_changed_files", fake_changed),
            patch.object(incremental_module, "get_staged_and_unstaged", fake_staged),
        ):
            files, base = discover_review_changes(tmp_path, "origin/main")

        budget = discovery_timeout()
        assert files == ["a.py"]
        assert base == "merge-base-sha"
        # Every step: short budget AND require_vcs. The second is what makes
        # the first safe -- a budget that runs out has to be reported, not
        # rounded down to "nothing changed".
        assert seen["resolve"] == (budget, True)
        # The diff runs against the ref discovery resolved, not the raw input.
        assert seen["changed"] == ("merge-base-sha", budget, True)
        assert seen["staged"] == (budget, True)

    @pytest.mark.parametrize(
        "failing_step",
        ["resolve_review_base", "get_changed_files", "get_staged_and_unstaged"],
    )
    def test_a_step_that_runs_out_of_budget_is_raised_not_swallowed(
        self, failing_step, tmp_path,
    ):
        """The whole reason the budget may be short (#262).

        Shortening a budget whose timeout path returns ``[]`` would only make
        #913's false all-clear easier to hit, and would extend it to the base
        resolution, where a timed-out merge base silently degrades a three-dot
        diff into a two-dot one. Each step therefore reports instead.
        """
        def timing_out(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="git", timeout=5)

        patches = {
            "resolve_review_base": lambda root, base, **kw: base,
            "get_changed_files": lambda root, base, **kw: [],
            "get_staged_and_unstaged": lambda root, **kw: [],
        }
        patches[failing_step] = timing_out

        with (
            patch.object(
                incremental_module, "resolve_review_base",
                patches["resolve_review_base"],
            ),
            patch.object(
                incremental_module, "get_changed_files",
                patches["get_changed_files"],
            ),
            patch.object(
                incremental_module, "get_staged_and_unstaged",
                patches["get_staged_and_unstaged"],
            ),
            pytest.raises(subprocess.TimeoutExpired),
        ):
            discover_review_changes(tmp_path, "HEAD~1")

    def test_a_real_timeout_names_the_budget_that_expired(self, tmp_path):
        """And the knob that governs it, which is not CRG_GIT_TIMEOUT.

        Advice pointing at a variable that does not control the call the user
        just made is worse than none.
        """
        (tmp_path / ".git").mkdir()

        def timing_out(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="git", timeout=5)

        with (
            patch("code_review_graph.incremental.subprocess.run", timing_out),
            pytest.raises(ChangeDiscoveryError) as excinfo,
        ):
            discover_review_changes(tmp_path, "HEAD~1")

        assert "CRG_DISCOVERY_TIMEOUT" in str(excinfo.value)
        assert "CRG_GIT_TIMEOUT" not in str(excinfo.value)

    def test_the_general_git_budget_still_names_its_own_knob(self, tmp_path):
        """A build-side timeout is not a discovery timeout."""
        (tmp_path / ".git").mkdir()

        def timing_out(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="git", timeout=30)

        with (
            patch("code_review_graph.incremental.subprocess.run", timing_out),
            pytest.raises(ChangeDiscoveryError) as excinfo,
        ):
            get_changed_files(tmp_path, "HEAD~1", require_vcs=True)

        assert "CRG_GIT_TIMEOUT" in str(excinfo.value)

    def test_working_tree_fallback_is_skipped_when_the_diff_answered(
        self, tmp_path,
    ):
        """The expensive ``git status`` only runs when the diff is empty."""
        with (
            patch.object(
                incremental_module, "resolve_review_base",
                lambda root, base, **kw: base,
            ),
            patch.object(
                incremental_module, "get_changed_files",
                lambda root, base, **kw: ["app.py"],
            ),
            patch.object(incremental_module, "get_staged_and_unstaged") as staged,
        ):
            files, _ = discover_review_changes(tmp_path, "HEAD~1")

        assert files == ["app.py"]
        staged.assert_not_called()


class TestVcsBudgetsDefaultToTheGitTimeout:
    """Build, update and watch must keep the generous per-command budget."""

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_changed_files_defaults_to_git_timeout(self, mock_run, tmp_path):
        (tmp_path / ".git").mkdir()
        mock_run.return_value = MagicMock(returncode=0, stdout=b"")
        get_changed_files(tmp_path, "HEAD~1")
        assert mock_run.call_args.kwargs["timeout"] == incremental_module._GIT_TIMEOUT

    @patch("code_review_graph.incremental.subprocess.run")
    def test_get_staged_and_unstaged_defaults_to_git_timeout(
        self, mock_run, tmp_path,
    ):
        (tmp_path / ".git").mkdir()
        mock_run.return_value = MagicMock(returncode=0, stdout=b"")
        get_staged_and_unstaged(tmp_path)
        assert mock_run.call_args.kwargs["timeout"] == incremental_module._GIT_TIMEOUT

    @patch("code_review_graph.incremental.subprocess.run")
    def test_explicit_timeout_is_forwarded(self, mock_run, tmp_path):
        (tmp_path / ".git").mkdir()
        mock_run.return_value = MagicMock(returncode=0, stdout=b"")
        get_changed_files(tmp_path, "HEAD~1", timeout=1.5)
        assert mock_run.call_args.kwargs["timeout"] == 1.5

    def test_incremental_update_never_uses_the_discovery_budget(self, tmp_path):
        """A build-side update legitimately takes longer than a review.

        It also never reaches the working-tree fallback at all, which is why
        scoping that fallback's untracked walk cannot affect it.
        """
        (tmp_path / ".git").mkdir()
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        store = GraphStore(tmp_path / "graph.db")
        try:
            with (
                patch.object(
                    incremental_module, "get_changed_files", return_value=[],
                ) as changed,
                patch.object(incremental_module, "get_staged_and_unstaged") as staged,
            ):
                incremental_update(tmp_path, store, base="HEAD~1")
        finally:
            store.close()

        assert changed.called
        assert "timeout" not in changed.call_args.kwargs
        staged.assert_not_called()


class TestUntrackedScope:
    """The working-tree walk stays at ``--untracked-files=all``, on purpose.

    Scoping it down to git's cheaper ``normal`` mode was tried, because that
    mode does not stat every file under an un-ignored ``node_modules``. It was
    reverted: ``normal`` collapses a wholly-untracked directory to a single
    ``dir/`` record, which is not a path any caller can open, so the first
    commit of every new package vanished from every review tool with
    ``status: ok``. These tests exist so that trade is not made again by
    accident.
    """

    @patch("code_review_graph.incremental.subprocess.run")
    def test_the_walk_is_untracked_files_all(self, mock_run, tmp_path):
        """Not a default nobody chose: the review tools depend on it."""
        mock_run.return_value = MagicMock(returncode=0, stdout=b"")
        get_staged_and_unstaged(tmp_path)
        argv = mock_run.call_args.args[0]
        assert "--untracked-files=all" in argv
        assert "--untracked-files=normal" not in argv

    @patch("code_review_graph.incremental.subprocess.run")
    def test_every_record_is_returned_as_a_path(self, mock_run, tmp_path):
        """No record is filtered out on the way back.

        Under ``all`` git never emits a ``dir/`` placeholder, so a path that
        does end in a slash is a real path and is kept. Dropping trailing-slash
        records was how the collapsed-directory bug erased new packages.
        """
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=b"?? brandnew/a.py\0?? pkg/newmod.py\0 M src/a.py\0?? weird/\0",
        )
        assert get_staged_and_unstaged(tmp_path) == [
            "brandnew/a.py", "pkg/newmod.py", "src/a.py", "weird/",
        ]


_JEDI_SERVICES = (
    "class OldService:\n    def authenticate(self):\n        return True\n\n"
    "class NewService:\n    def authenticate(self):\n        return False\n\n"
)
_JEDI_APP = (
    "from svc import make\n\ndef run():\n    s = make()\n    return s.authenticate()\n"
)


def _jedi_repo(root: Path, returned: str = "OldService") -> None:
    (root / ".git").mkdir(exist_ok=True)
    (root / "svc.py").write_text(
        _JEDI_SERVICES + f"def make():\n    return {returned}()\n", encoding="utf-8",
    )
    (root / "app.py").write_text(_JEDI_APP, encoding="utf-8")


def _authenticate_edges(store: GraphStore, root: Path) -> list[tuple[str, dict, str]]:
    import json

    # Match on the file name: on Windows the stored path and ``root.resolve()``
    # can spell the same temp folder differently (short names, drive case).
    rows = store._conn.execute(
        "SELECT file_path, target_qualified, extra, target_resolution FROM edges"
        " WHERE kind = 'CALLS' AND line = 5",
    ).fetchall()
    return [
        (r["target_qualified"].rsplit("/", 1)[-1], json.loads(r["extra"]), r["target_resolution"])
        for r in rows
        if Path(r["file_path"]).name == "app.py"
    ]


class TestJediEnrichment:
    """Review of PR #823: the Jedi step must improve the edges a build stores."""

    def test_build_without_jedi_skips_the_step(self, tmp_path, monkeypatch):
        import sys

        # The enrichment extra is optional: without it a build only notes the skip.
        monkeypatch.setitem(sys.modules, "jedi", None)
        _jedi_repo(tmp_path)
        with GraphStore(tmp_path / "test.db") as store:
            with patch(
                "code_review_graph.incremental.get_all_tracked_files",
                return_value=["svc.py", "app.py"],
            ):
                result = full_build(tmp_path, store, enrich=True)
            assert result["jedi_enrichment"] == {
                "skipped": True, "reason": "jedi not installed",
            }
            [(target, _extra, resolution)] = _authenticate_edges(store, tmp_path)
            assert (target, resolution) == ("authenticate", "unresolved")

    def test_full_build_refines_the_bare_call_edge(self, tmp_path):
        pytest.importorskip("jedi")
        _jedi_repo(tmp_path)
        with GraphStore(tmp_path / "test.db") as store:
            with patch(
                "code_review_graph.incremental.get_all_tracked_files",
                return_value=["svc.py", "app.py"],
            ):
                result = full_build(tmp_path, store, enrich=True)

            assert result["jedi_enrichment"]["resolved"] == 1
            assert result["jedi_enrichment"]["refined"] == 1
            # One edge, now naming the method the factory's object has.
            [(target, extra, resolution)] = _authenticate_edges(store, tmp_path)
            assert target == "svc.py::OldService.authenticate"
            assert extra["call_resolution"] == "jedi"
            assert extra["receiver"] == "s"
            assert resolution == "direct"

    def test_update_refreshes_an_unchanged_dependent(self, tmp_path):
        pytest.importorskip("jedi")
        _jedi_repo(tmp_path)
        with GraphStore(tmp_path / "test.db") as store:
            incremental_update(
                tmp_path, store, changed_files=["svc.py", "app.py"], enrich=True,
            )
            [(target, _extra, _res)] = _authenticate_edges(store, tmp_path)
            assert target == "svc.py::OldService.authenticate"

            # Only svc.py changes; app.py's bytes do not.
            _jedi_repo(tmp_path, returned="NewService")
            result = incremental_update(
                tmp_path, store, changed_files=["svc.py"], enrich=True,
            )

            assert "app.py" in result["dependent_files"]
            [(target, _extra, _res)] = _authenticate_edges(store, tmp_path)
            assert target == "svc.py::NewService.authenticate"

    def test_target_outside_the_graph_keeps_the_bare_edge(self, tmp_path):
        pytest.importorskip("jedi")
        _jedi_repo(tmp_path)
        # svc.py is ignored, so no node answers to what Jedi finds there; an
        # unrelated authenticate() keeps the name among the project's functions.
        (tmp_path / ".code-review-graphignore").write_text("svc.py\n", encoding="utf-8")
        (tmp_path / "other.py").write_text("def authenticate():\n    pass\n", encoding="utf-8")
        with GraphStore(tmp_path / "test.db") as store:
            incremental_update(
                tmp_path, store, changed_files=["svc.py", "app.py", "other.py"],
                enrich=True,
            )
            [(target, extra, _res)] = _authenticate_edges(store, tmp_path)
            assert target == "authenticate"
            assert "call_resolution" not in extra


class TestJediEnrichmentIsOptIn:
    """Review of PR #823: having jedi installed (``[all]``) is not a request."""

    @staticmethod
    def _build(tmp_path, **kwargs):
        _jedi_repo(tmp_path)
        store = GraphStore(tmp_path / "test.db")
        with patch(
            "code_review_graph.incremental.get_all_tracked_files",
            return_value=["svc.py", "app.py"],
        ), patch("code_review_graph.jedi_resolver.enrich_jedi_calls") as mock_enrich:
            mock_enrich.return_value = {"resolved": 0, "files": 0}
            result = full_build(tmp_path, store, **kwargs)
        return store, result, mock_enrich

    def test_not_asked_for_means_jedi_never_runs(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CRG_ENABLE_ENRICHMENT", raising=False)
        monkeypatch.delenv("CRG_DISABLE_ENRICHMENT", raising=False)
        store, result, mock_enrich = self._build(tmp_path)
        try:
            mock_enrich.assert_not_called()
            assert result["jedi_enrichment"] == {"skipped": True, "reason": "not requested"}
            [(target, _extra, _res)] = _authenticate_edges(store, tmp_path)
            assert target == "authenticate"
        finally:
            store.close()

    def test_update_not_asked_for_never_runs(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CRG_ENABLE_ENRICHMENT", raising=False)
        _jedi_repo(tmp_path)
        with GraphStore(tmp_path / "test.db") as store:
            with patch("code_review_graph.jedi_resolver.enrich_jedi_calls") as mock_enrich:
                result = incremental_update(
                    tmp_path, store, changed_files=["svc.py", "app.py"],
                )
            mock_enrich.assert_not_called()
            assert result["jedi_enrichment"] == {"skipped": True, "reason": "not requested"}

    def test_env_var_asks_for_it(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CRG_ENABLE_ENRICHMENT", "1")
        monkeypatch.delenv("CRG_DISABLE_ENRICHMENT", raising=False)
        store, result, mock_enrich = self._build(tmp_path)
        store.close()
        assert mock_enrich.call_count == 1
        assert result["jedi_enrichment"] == {"resolved": 0, "files": 0}

    def test_explicit_false_beats_the_env_var(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CRG_ENABLE_ENRICHMENT", "1")
        store, result, mock_enrich = self._build(tmp_path, enrich=False)
        store.close()
        mock_enrich.assert_not_called()
        assert result["jedi_enrichment"]["reason"] == "not requested"

    def test_disable_overrides_an_explicit_request(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CRG_DISABLE_ENRICHMENT", "1")
        store, result, mock_enrich = self._build(tmp_path, enrich=True)
        store.close()
        mock_enrich.assert_not_called()
        assert result["jedi_enrichment"]["reason"] == "disabled via CRG_DISABLE_ENRICHMENT"


class TestIncrementalDirectHelpers:
    def test_incremental_and_build_helpers_direct(self, tmp_path: Path):
        parser_cls = _get_code_parser_cls()
        assert incremental_module.__getattr__("CodeParser") is parser_cls
        with pytest.raises(AttributeError):
            incremental_module.__getattr__("nonexistent_attr")

        assert callable(tools_pkg.__getattr__("build_or_update_graph"))
        with pytest.raises(AttributeError):
            tools_pkg.__getattr__("nonexistent_tool")

        parser = parser_cls(tmp_path)
        _prewarm_parser_probes(parser, ["a.py", "b.ts"])

        store = GraphStore(tmp_path / "inc.db")
        try:
            deps = _single_hop_dependents(store, "/nonexistent/a.py")
            assert deps == set()

            assert _clear_derived_event_data(store) == (0, 0)
            assert resolve_python_imports(store)["files_indexed"] == 0
            assert isinstance(resolve_spring_di_calls(store), dict)
            assert isinstance(resolve_temporal_calls(store), dict)
        finally:
            store.close()

        daemon = WatchDaemon(
            config=DaemonConfig(repos=[]),
            config_path=tmp_path / "watch.toml",
        )
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["crg"], returncode=0, stdout="", stderr=""
            )
            daemon._initial_build(WatchRepo(path=str(tmp_path), alias="demo"))
            assert mock_run.called
