"""Tests for CLI helpers and MCP serve command wiring."""

import io
import json
import logging
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from code_review_graph import cli


def test_main_handles_legacy_stdio_encoding(monkeypatch):
    """Unicode CLI output must not crash when stdio starts as cp1252."""
    raw_stdout = io.BytesIO()
    legacy_stdout = io.TextIOWrapper(raw_stdout, encoding="cp1252")
    raw_stderr = io.BytesIO()
    legacy_stderr = io.TextIOWrapper(raw_stderr, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", legacy_stdout)
    monkeypatch.setattr(sys, "stderr", legacy_stderr)
    monkeypatch.setattr(sys, "argv", ["code-review-graph"])

    cli.main()

    legacy_stdout.flush()
    output = raw_stdout.getvalue().decode(legacy_stdout.encoding)
    assert legacy_stdout.encoding == "utf-8"
    assert legacy_stderr.encoding == "utf-8"
    assert "code-review-graph" in output
    assert "Start:" in output


def test_get_version_falls_back_to_package_attr_when_metadata_missing(
    monkeypatch, caplog,
):
    """When importlib.metadata can't find the dist, fall back to __version__.

    This matters on filesystems where iCloud / OneDrive leave orphan
    dist-info dirs that confuse the metadata lookup. Before v2.3.5 the
    fallback returned the literal string "dev", which produced confusing
    output for installed users whose lookup happened to fail.
    """
    def _raise_package_not_found(_dist_name: str) -> str:
        raise PackageNotFoundError("code-review-graph")

    monkeypatch.setattr(cli, "pkg_version", _raise_package_not_found)

    with caplog.at_level(logging.DEBUG, logger="code_review_graph.cli"):
        version = cli._get_version()

    # Falls back to the package's __version__, not "dev"
    from code_review_graph import __version__ as expected
    assert version == expected
    assert "Package metadata unavailable" in caplog.text


def test_get_version_returns_dev_when_both_sources_fail(monkeypatch, caplog):
    """The literal "dev" fallback still fires when __version__ also fails."""
    def _raise_package_not_found(_dist_name: str) -> str:
        raise PackageNotFoundError("code-review-graph")

    monkeypatch.setattr(cli, "pkg_version", _raise_package_not_found)

    import code_review_graph
    monkeypatch.delattr(code_review_graph, "__version__", raising=False)

    with caplog.at_level(logging.DEBUG, logger="code_review_graph.cli"):
        version = cli._get_version()

    assert version == "dev"


@pytest.fixture
def git_backed_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.delenv("CRG_REPO_ROOT", raising=False)
    subprocess.run(["git", "init", "-q"], cwd=home, check=True)
    (home / "outside.py").write_text("def outside():\n    pass\n", encoding="utf-8")
    return home


class TestDotfilesRepository:
    @staticmethod
    def _run(*args):
        with patch.object(sys, "argv", ["code-review-graph", *args]):
            cli.main()

    def test_build_from_plain_subdirectory(self, git_backed_home, monkeypatch, capsys):
        home = git_backed_home
        project = home / "project"
        project.mkdir()
        (project / "inside.py").write_text("def inside():\n    pass\n", encoding="utf-8")
        (project / "ignored.py").write_text("def ignored():\n    pass\n", encoding="utf-8")
        (home / ".gitignore").write_text("project/ignored.py\n", encoding="utf-8")
        monkeypatch.chdir(project)

        self._run("build", "--skip-postprocess")

        assert (project / ".code-review-graph" / "graph.db").is_file()
        assert not (home / ".code-review-graph").exists()
        assert "Full build: 2 files" in capsys.readouterr().out
        self._run("status", "--json")
        status = json.loads(capsys.readouterr().out)
        assert status["files"] == 2
        assert status["vcs"] == "none"

    def test_status_without_graph_looks_in_plain_subdirectory(
        self, git_backed_home, monkeypatch, capsys,
    ):
        project = git_backed_home / "project"
        project.mkdir()
        monkeypatch.chdir(project)

        with pytest.raises(SystemExit) as exc:
            self._run("status")

        assert exc.value.code == 1
        assert str(project / ".code-review-graph" / "graph.db") in capsys.readouterr().err
        assert not (project / ".code-review-graph").exists()

    def test_build_from_nested_git_subdirectory(self, git_backed_home, monkeypatch, capsys):
        home = git_backed_home
        repo = home / "repo"
        src = repo / "src"
        src.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (src / "inside.py").write_text("def inside():\n    pass\n", encoding="utf-8")
        monkeypatch.chdir(src)

        self._run("build", "--skip-postprocess")
        assert (repo / ".code-review-graph" / "graph.db").is_file()
        assert not (src / ".code-review-graph").exists()
        assert not (home / ".code-review-graph").exists()
        capsys.readouterr()
        self._run("status", "--json")
        status = json.loads(capsys.readouterr().out)
        assert status["files"] == 1
        assert status["vcs"] == "git"

    def test_explicit_home_repo(self, git_backed_home, monkeypatch, capsys):
        home = git_backed_home
        project = home / "project"
        project.mkdir()
        monkeypatch.chdir(project)

        self._run("build", "--repo", str(home), "--skip-postprocess")
        assert (home / ".code-review-graph" / "graph.db").is_file()
        assert not (project / ".code-review-graph").exists()
        capsys.readouterr()
        self._run("status", "--repo", str(home), "--json")
        status = json.loads(capsys.readouterr().out)
        assert status["files"] == 1
        assert status["vcs"] == "git"

    def test_install_from_plain_subdirectory_leaves_home_hooks_alone(
        self, git_backed_home, monkeypatch,
    ):
        home = git_backed_home
        project = home / "project"
        project.mkdir()
        monkeypatch.chdir(project)

        self._run("install", "--platform", "qoder", "--no-skills", "--no-instructions")

        assert (project / ".qoder" / "mcp.json").is_file()
        assert not (home / ".qoder").exists()
        assert not (home / ".git" / "hooks" / "pre-commit").exists()


class TestServeCommand:
    def test_serve_passes_auto_watch_flag(self):
        argv = [
            "code-review-graph",
            "serve",
            "--repo",
            "repo-root",
            "--auto-watch",
        ]
        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.main.main") as mock_serve:
                cli.main()

        mock_serve.assert_called_once_with(
            repo_root=str(Path("repo-root").resolve()),
            auto_watch=True,
            tools=None,
        )

    def test_mcp_alias_maps_to_serve(self):
        argv = [
            "code-review-graph",
            "mcp",
            "--repo",
            "repo-root",
        ]
        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.main.main") as mock_serve:
                cli.main()

        mock_serve.assert_called_once_with(
            repo_root=str(Path("repo-root").resolve()),
            auto_watch=False,
        )

    def test_serve_multi_worktree_uses_router(self):
        argv = [
            "code-review-graph",
            "serve",
            "--repo",
            "repo-root",
            "--multi-worktree",
        ]
        with patch.object(sys, "argv", argv):
            with patch(
                "code_review_graph.multi_worktree.run_multi_worktree_server"
            ) as router:
                cli.main()

        router.assert_called_once_with(
            repo_root=str(Path("repo-root").resolve()),
            auto_watch=False,
            tools=None,
        )

    def test_serve_multi_worktree_rejects_http(self):
        argv = [
            "code-review-graph",
            "serve",
            "--repo",
            "repo-root",
            "--multi-worktree",
            "--http",
        ]
        with patch.object(sys, "argv", argv):
            with patch(
                "code_review_graph.multi_worktree.run_multi_worktree_server"
            ) as router:
                with pytest.raises(SystemExit):
                    cli.main()

        router.assert_not_called()

    @pytest.mark.parametrize("flag,value", [("--port", "5555"), ("--host", "127.0.0.1")])
    def test_serve_multi_worktree_rejects_http_options(self, flag, value):
        argv = ["code-review-graph", "serve", "--repo", "repo-root", "--multi-worktree"]
        with patch.object(sys, "argv", [*argv, flag, value]):
            with patch(
                "code_review_graph.multi_worktree.run_multi_worktree_server"
            ) as router:
                with pytest.raises(SystemExit) as stopped:
                    cli.main()

        assert stopped.value.code == 2
        router.assert_not_called()

    def test_serve_multi_worktree_outside_git_is_one_clear_error(self, tmp_path, capsys):
        argv = ["code-review-graph", "serve", "--repo", str(tmp_path), "--multi-worktree"]
        with patch.object(sys, "argv", argv):
            with pytest.raises(SystemExit) as stopped:
                cli.main()

        assert stopped.value.code == 2
        assert "Git command failed" in capsys.readouterr().err

    def test_serve_multi_worktree_rejects_global_data_dir(self, monkeypatch):
        monkeypatch.setenv("CRG_DATA_DIR", "/tmp/shared-graph")
        argv = [
            "code-review-graph",
            "serve",
            "--repo",
            "repo-root",
            "--multi-worktree",
        ]
        with patch.object(sys, "argv", argv):
            with patch(
                "code_review_graph.multi_worktree.run_multi_worktree_server"
            ) as router:
                with pytest.raises(SystemExit):
                    cli.main()

        router.assert_not_called()


class TestWatchInteraction:
    def test_watch_exits_when_lock_is_held(self):
        argv = ["code-review-graph", "watch", "--repo", "repo-root"]
        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch("code_review_graph.incremental.watch") as mock_watch:
                        mock_watch.side_effect = RuntimeError("watcher already running")
                        with pytest.raises(SystemExit) as exc_info:
                            cli.main()
                        assert exc_info.value.code == 1


def test_visualize_json_uses_local_export(tmp_path, capsys):
    argv = [
        "code-review-graph",
        "visualize",
        "--repo",
        str(tmp_path),
        "--format",
        "json",
    ]
    data_dir = tmp_path / ".code-review-graph"
    data_dir.mkdir()
    # visualize is read-only for missing graphs (#803); the path must exist.
    db_path = data_dir / "graph.db"
    db_path.touch()
    store = MagicMock()

    with patch.object(sys, "argv", argv):
        with patch("code_review_graph.graph.GraphStore", return_value=store):
            with patch(
                "code_review_graph.incremental.get_db_path",
                return_value=db_path,
            ):
                with patch(
                    "code_review_graph.incremental.get_data_dir",
                    return_value=data_dir,
                ):
                    with patch(
                        "code_review_graph.exports.export_json",
                        return_value=data_dir / "graph.json",
                    ) as export_json:
                        cli.main()

    export_json.assert_called_once_with(store, data_dir / "graph.json")
    assert "JSON exported:" in capsys.readouterr().out
    store.close.assert_called_once()


class TestBuildUpdateCommands:
    @pytest.fixture(autouse=True)
    def _repo_root_folder(self, tmp_path, monkeypatch):
        # build and update stop on a --repo path that is not a folder.
        monkeypatch.chdir(tmp_path)
        (tmp_path / "repo-root").mkdir()

    @staticmethod
    def _run_build(result: dict, *extra: str) -> None:
        argv = ["code-review-graph", "build", "--repo", "repo-root", *extra]
        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ):
                        cli.main()

    def test_build_says_what_to_do_next(self, capsys):
        """A new user should not stop at a line of counts (developer-experience review, item 8)."""
        self._run_build({"files_parsed": 3, "total_nodes": 9, "total_edges": 4})

        out = capsys.readouterr().out
        assert "Full build: 3 files" in out
        assert out.rstrip().splitlines()[-1] == (
            "Next: code-review-graph detect-changes --brief, "
            'or ask your assistant "Review my changes".'
        )

    def test_build_of_an_empty_folder_warns_instead_of_suggesting(self, capsys):
        self._run_build({"files_parsed": 0, "total_nodes": 0, "total_edges": 0})

        captured = capsys.readouterr()
        assert "Next:" not in captured.out
        root = Path("repo-root").resolve()
        assert captured.err.strip() == (
            f"Warning: no source files found under {root}. Is this the project root?"
        )

    def test_quiet_build_prints_neither_hint(self, capsys):
        self._run_build({"files_parsed": 0, "total_nodes": 0, "total_edges": 0}, "-q")

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_build_skip_postprocess_does_not_run_extra_cli_postprocess(self):
        argv = [
            "code-review-graph",
            "build",
            "--skip-postprocess",
            "--repo",
            "repo-root",
        ]
        result = {
            "files_parsed": 1,
            "total_nodes": 2,
            "total_edges": 1,
            "postprocess_level": "none",
        }

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ) as mock_build:
                        with patch(
                            "code_review_graph.postprocessing.run_post_processing",
                        ) as mock_postprocess:
                            cli.main()

        mock_build.assert_called_once_with(
            full_rebuild=True,
            recover_corrupt=True,
            repo_root=str(Path("repo-root").resolve()),
            postprocess="none",
            wait_for_lock=False,
        )
        mock_postprocess.assert_not_called()

    def test_update_skip_flows_does_not_run_extra_cli_postprocess(self):
        argv = [
            "code-review-graph",
            "update",
            "--skip-flows",
            "--repo",
            "repo-root",
        ]
        result = {
            "files_updated": 1,
            "total_nodes": 2,
            "total_edges": 1,
            "postprocess_level": "minimal",
        }

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ) as mock_build:
                        with patch(
                            "code_review_graph.postprocessing.run_post_processing",
                        ) as mock_postprocess:
                            cli.main()

        # With no explicit --base, the CLI forwards None so the shared seam
        # can resolve the base to the last-synced commit.
        mock_build.assert_called_once_with(
            full_rebuild=False,
            repo_root=str(Path("repo-root").resolve()),
            base=None,
            postprocess="minimal",
            wait_for_lock=False,
        )
        mock_postprocess.assert_not_called()

    def test_update_forwards_explicit_base_verbatim(self):
        argv = [
            "code-review-graph",
            "update",
            "--base",
            "HEAD~3",
            "--skip-flows",
            "--repo",
            "repo-root",
        ]
        result = {
            "files_updated": 1,
            "total_nodes": 2,
            "total_edges": 1,
            "postprocess_level": "minimal",
        }

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ) as mock_build:
                        with patch(
                            "code_review_graph.postprocessing.run_post_processing",
                        ):
                            cli.main()

        assert mock_build.call_args.kwargs["base"] == "HEAD~3"

    def test_build_forwards_wait_to_the_shared_seam(self):
        """--wait must reach build_or_update_graph, not be swallowed here."""
        argv = ["code-review-graph", "build", "--wait", "--repo", "repo-root"]
        result = {"files_parsed": 1, "total_nodes": 2, "total_edges": 1}

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ) as mock_build:
                        with patch(
                            "code_review_graph.postprocessing.run_post_processing",
                        ):
                            cli.main()

        assert mock_build.call_args.kwargs["wait_for_lock"] is True

    @pytest.mark.parametrize("command", ["build", "update"])
    @pytest.mark.parametrize(("flags", "expected"), [([], None), (["--enrich"], True)])
    def test_enrich_flag_reaches_the_shared_seam(self, command, flags, expected):
        """Review of #823: Jedi runs only on request; no flag defers to the env var."""
        argv = ["code-review-graph", command, *flags, "--repo", "repo-root"]
        result = {"files_parsed": 1, "files_updated": 1, "total_nodes": 2, "total_edges": 1}

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ) as mock_build:
                        with patch(
                            "code_review_graph.postprocessing.run_post_processing",
                        ):
                            cli.main()

        assert mock_build.call_args.kwargs.get("enrich") is expected

    def test_update_that_stood_down_exits_tempfail_and_says_who_owns_the_build(
        self, capsys,
    ):
        """A skipped run is neither a success nor a failure.

        The distinct exit code lets a hook tell an overlap from a broken graph.
        The message names the holder so a stale lock is distinguishable from a
        live one.
        """
        argv = ["code-review-graph", "update", "--repo", "repo-root"]
        result = {
            "status": "contended",
            "skipped": True,
            "build_type": "none",
            "holder_pid": 4242,
            "files_updated": 0,
            "total_nodes": 0,
            "total_edges": 0,
            "summary": (
                "Another code-review-graph build is already running for this "
                "repository (PID 4242); skipped instead of parsing the same "
                "working tree twice."
            ),
        }

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ):
                        with patch(
                            "code_review_graph.postprocessing.run_post_processing",
                        ) as mock_postprocess:
                            with pytest.raises(SystemExit) as excinfo:
                                cli.main()

        assert excinfo.value.code == cli.EXIT_TEMPFAIL
        captured = capsys.readouterr()
        assert "PID 4242" in captured.err
        assert "Incremental:" not in captured.out
        mock_postprocess.assert_not_called()

    def test_build_that_stood_down_does_not_print_a_build_summary(self, capsys):
        argv = ["code-review-graph", "build", "--repo", "repo-root"]
        result = {
            "status": "contended",
            "skipped": True,
            "holder_pid": 7,
            "files_parsed": 0,
            "total_nodes": 0,
            "total_edges": 0,
            "summary": "Another code-review-graph build is already running",
        }

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ):
                        with pytest.raises(SystemExit) as excinfo:
                            cli.main()

        assert excinfo.value.code == cli.EXIT_TEMPFAIL
        assert "Full build:" not in capsys.readouterr().out

    def test_update_reports_full_rebuild_fallback(self, capsys):
        argv = ["code-review-graph", "update", "--repo", "repo-root"]
        # build_or_update_graph falls back to a full rebuild when there is no
        # usable incremental base; the CLI must say so rather than print
        # "Incremental: 0 files updated", which reads as "nothing happened".
        result = {
            "status": "ok",
            "build_type": "full",
            "base_resolved": None,
            "files_parsed": 2,
            "total_nodes": 4,
            "total_edges": 2,
        }

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ):
                        with patch(
                            "code_review_graph.postprocessing.run_post_processing",
                        ):
                            cli.main()

        out = capsys.readouterr().out
        assert "Full rebuild" in out
        assert "Incremental:" not in out


class TestDetectChangesCommand:
    def test_churn_flag_is_forwarded_to_analysis(self, tmp_path, capsys):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        argv = [
            "code-review-graph",
            "detect-changes",
            "--repo",
            str(repo),
            "--churn",
        ]

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.incremental.get_changed_files",
                        return_value=["app.py"],
                    ):
                        with patch(
                            "code_review_graph.changes.analyze_changes",
                            return_value={"summary": "with churn"},
                        ) as analyze:
                            cli.main()

        assert json.loads(capsys.readouterr().out)["summary"] == "with churn"
        assert analyze.call_args.kwargs["include_churn"] is True

    def test_branch_base_is_resolved_once_for_detection_and_analysis(
        self, tmp_path, capsys,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        argv = [
            "code-review-graph",
            "detect-changes",
            "--repo",
            str(repo),
            "--base",
            "origin/main",
        ]

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with (
                        patch(
                            "code_review_graph.incremental.resolve_review_base",
                            return_value="merge-base-sha",
                        ) as resolve,
                        patch(
                            "code_review_graph.incremental.get_changed_files",
                            return_value=["app.py"],
                        ) as get_changed,
                        patch(
                            "code_review_graph.changes.analyze_changes",
                            return_value={"summary": "resolved"},
                        ) as analyze,
                    ):
                        cli.main()

        from code_review_graph.constants import discovery_timeout

        budget = discovery_timeout()
        assert json.loads(capsys.readouterr().out)["summary"] == "resolved"
        # Discovery runs on its own short budget, not the 30s CRG_GIT_TIMEOUT
        # that build and update need (#262), and with require_vcs throughout:
        # detect-changes' exit code is a review gate, so a git it could not
        # run -- including one that overran that budget -- must not be
        # reported as "no changes".
        resolve.assert_called_once_with(
            repo.resolve(), "origin/main", timeout=budget, require_vcs=True,
        )
        get_changed.assert_called_once_with(
            repo.resolve(), "merge-base-sha", timeout=budget, require_vcs=True,
        )
        assert budget <= 5.0
        assert analyze.call_args.kwargs["base"] == "merge-base-sha"

    def test_brief_output_includes_token_savings_panel(self, tmp_path, capsys):
        """v2.3.5: --brief output renders a boxed Token Savings panel.

        Replaces the v2.3.4 one-line `Estimated context saved: …` format.
        The panel must include the title, the saved-tokens line, the
        percent suffix, and box borders.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        (repo / "app.py").write_text("x" * 2000, encoding="utf-8")
        argv = [
            "code-review-graph",
            "detect-changes",
            "--repo",
            str(repo),
            "--brief",
        ]

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.incremental.get_changed_files",
                        return_value=["app.py"],
                    ):
                        with patch(
                            "code_review_graph.changes.analyze_changes",
                            return_value={
                                "summary": "summary only",
                                "changed_functions": [{"name": "app.f"}],
                            },
                        ):
                            cli.main()

        output = capsys.readouterr().out
        assert "summary only" in output
        # Panel structure: title, the three core rows, and box borders.
        assert "Token Savings" in output
        assert "Full context would be:" in output
        assert "Graph context used:" in output
        assert "Saved:" in output
        # Box drawing characters from format_context_savings_panel
        assert "┌" in output and "┘" in output

    def test_json_output_includes_compact_savings_metadata(self, tmp_path, capsys):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        (repo / "app.py").write_text("x" * 2000, encoding="utf-8")
        argv = [
            "code-review-graph",
            "detect-changes",
            "--repo",
            str(repo),
        ]

        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.incremental.get_changed_files",
                        return_value=["app.py"],
                    ):
                        with patch(
                            "code_review_graph.changes.analyze_changes",
                            return_value={"summary": "json summary"},
                        ):
                            cli.main()

        result = json.loads(capsys.readouterr().out)
        assert set(result["context_savings"]) == {
            "estimated",
            "saved_tokens",
            "saved_percent",
        }


class TestDetectChangesEndToEnd:
    """Regression test for #528: CLI detect-changes mapped 0 functions.

    The graph stores absolute native paths, but the CLI path let
    analyze_changes parse the diff internally, producing forward-slash
    relative keys that never matched on Windows.  This exercises the full
    pipeline on a real tmp git repo with a committed change.
    """

    @staticmethod
    def _git(repo, *args):
        import subprocess

        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.email=t@example.com",
             "-c", "user.name=Test", "-c", "commit.gpgsign=false", *args],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )

    def _create_repo_with_committed_change(self, tmp_path):
        repo = tmp_path / "repo"
        src = repo / "src"
        src.mkdir(parents=True)

        app = src / "app.py"
        app.write_text(
            "def greet(name):\n"
            "    message = 'hello ' + name\n"
            "    return message\n"
            "\n"
            "def farewell(name):\n"
            "    return 'bye ' + name\n",
            encoding="utf-8",
        )

        self._git(repo, "init", "-q")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-q", "-m", "initial")

        # Commit a change inside greet() so HEAD~1..HEAD touches lines 1-3.
        app.write_text(
            "def greet(name):\n"
            "    message = 'hi there ' + name\n"
            "    return message.upper()\n"
            "\n"
            "def farewell(name):\n"
            "    return 'bye ' + name\n",
            encoding="utf-8",
        )

        self._git(repo, "add", ".")
        self._git(repo, "commit", "-q", "-m", "change greet")

        return repo

    @pytest.mark.parametrize("external", [False, True], ids=["local", "external"])
    def test_detect_changes_maps_committed_change_to_functions(
        self, tmp_path, capsys, monkeypatch, external,
    ):
        monkeypatch.delenv("CRG_DATA_DIR", raising=False)
        monkeypatch.delenv("CRG_REPO_ROOT", raising=False)

        repo = self._create_repo_with_committed_change(tmp_path)

        # Build the graph after the change (stores absolute native paths).
        from code_review_graph.graph import GraphStore
        from code_review_graph.incremental import full_build, get_db_path

        argv = ["code-review-graph", "detect-changes", "--repo", str(repo)]
        if external:
            data_dir = tmp_path / "external graph"
            data_dir.mkdir()
            db_path = data_dir / "graph.db"
            argv.extend(["--data-dir", str(data_dir)])
            monkeypatch.setenv("CRG_HOME", str(tmp_path / "crg-home"))
            monkeypatch.setenv("CRG_DATA_DIR", str(tmp_path / "unused graph"))
        else:
            db_path = get_db_path(repo)

        store = GraphStore(db_path)
        try:
            full_build(repo, store)
        finally:
            store.close()

        with patch.object(sys, "argv", argv):
            cli.main()

        out = capsys.readouterr().out
        result = json.loads(out[out.index("{"):])

        # The diff must map to >0 functions — not silently come up empty.
        names = {f["name"] for f in result["changed_functions"]}
        assert "greet" in names

        # The token-savings metadata must not be the misleading
        # 100%-on-empty case (tiny response because nothing was mapped).
        savings = result["context_savings"]
        assert result["changed_functions"]
        assert savings["saved_percent"] < 100
        if external:
            assert not (tmp_path / "crg-home" / "registry.json").exists()
            assert not (repo / ".code-review-graph").exists()
            assert not (tmp_path / "unused graph").exists()

def _prepare_monorepo_subproject(tmp_path, monkeypatch):
    mono = tmp_path / "mono"
    (mono / ".git").mkdir(parents=True)

    module = mono / "llvm"
    nested = module / "src" / "deep"
    nested.mkdir(parents=True)

    (module / "stream.py").write_text(
        "def raw_stream_lookup():\n    return 1\n",
        encoding="utf-8",
    )

    # Keep registry writes away from the developer's real home.
    state_dir = tmp_path / "state"
    monkeypatch.setenv("CRG_HOME", str(state_dir))

    from code_review_graph import registry as registry_module

    monkeypatch.setattr(
        registry_module,
        "_REGISTRY_PATH",
        state_dir / "registry.json",
        raising=False,
    )
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")

    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import full_build
    from code_review_graph.search import rebuild_fts_index

    db_path = module / ".code-review-graph" / "graph.db"
    db_path.parent.mkdir(parents=True)

    store = GraphStore(db_path)
    try:
        full_build(module, store)
        rebuild_fts_index(store)
    finally:
        store.close()

    return nested

def test_explicit_monorepo_subproject_runs_a_real_graph_search(
    tmp_path,
    monkeypatch,
    capsys,
):

    """The CLI must open the graph at the explicit subproject, not its parent repo."""

    nested = _prepare_monorepo_subproject(tmp_path, monkeypatch)

    argv = [
        "code-review-graph",
        "search",
        "raw_stream_lookup",
        "--repo",
        str(nested),
    ]

    with patch.object(sys, "argv", argv):
        cli.main()

    result = json.loads(capsys.readouterr().out)

    assert result["status"] == "ok"
    assert any(row["name"] == "raw_stream_lookup" for row in result["results"])


class TestGraphToolExplicitRepoResolution:
    """Issue #697: an explicit --repo must win over the upward git-root walk."""

    def _make_monorepo(self, tmp_path):
        mono = tmp_path / "mono"
        (mono / ".git").mkdir(parents=True)
        module = mono / "llvm"
        crg = module / ".code-review-graph"
        crg.mkdir(parents=True)
        (crg / "graph.db").write_bytes(b"")
        return mono, module

    def test_explicit_repo_in_monorepo_uses_subproject_root(self, tmp_path):
        _, module = self._make_monorepo(tmp_path)
        argv = ["code-review-graph", "search", "raw_ostream", "--repo", str(module)]
        with patch.object(sys, "argv", argv):
            with patch.object(cli, "_run_graph_tool_command") as mock_run:
                cli.main()

        mock_run.assert_called_once()
        repo_root = mock_run.call_args.args[1]
        assert repo_root == module.resolve()

    def test_explicit_repo_without_markers_errors_cleanly(self, tmp_path, capsys):
        bare = tmp_path / "not-a-project"
        bare.mkdir()
        argv = ["code-review-graph", "search", "x", "--repo", str(bare)]
        with patch.object(sys, "argv", argv):
            with patch.object(cli, "_run_graph_tool_command") as mock_run:
                with pytest.raises(SystemExit) as exc_info:
                    cli.main()
        assert exc_info.value.code == 1
        mock_run.assert_not_called()
        assert "does not look like a project root" in capsys.readouterr().err

    def test_repo_inside_module_resolves_to_nearest_marker(self, tmp_path):
        _, module = self._make_monorepo(tmp_path)
        nested = module / "src" / "deep"
        nested.mkdir(parents=True)
        argv = ["code-review-graph", "search", "x", "--repo", str(nested)]
        with patch.object(sys, "argv", argv):
            with patch.object(cli, "_run_graph_tool_command") as mock_run:
                cli.main()

        assert mock_run.call_args.args[1] == module.resolve()
