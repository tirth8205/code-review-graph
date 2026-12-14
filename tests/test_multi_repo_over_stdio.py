"""``serve --multi-repo`` runs over stdio as well as HTTP.

PR #1239 (issue #311). An editor that starts the server at a folder holding
several checkouts can run ``serve --multi-repo`` without ``--http``. The server
then has no default repository: it must not pick the folder it was started in,
and every call that takes ``repo_root`` must name a registered repository.

These tests pin the stdio wiring in-process: the command passes the flag
through, ``main()`` starts the stdio transport with no default repository, and
the options that clash with ``--multi-repo`` are still refused without
``--http``. The real MCP client test lives in ``test_e2e_mcp_client.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastmcp.exceptions import ToolError

from code_review_graph import cli
from code_review_graph import incremental as crg_incremental
from code_review_graph import main as crg_main


def _project(parent: Path, name: str) -> Path:
    root = parent / name
    (root / ".git").mkdir(parents=True)
    return root


class TestServeCommand:
    def test_stdio_multi_repo_is_passed_through(self, monkeypatch):
        monkeypatch.delenv("CRG_DATA_DIR", raising=False)
        argv = ["code-review-graph", "serve", "--multi-repo"]
        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.main.main") as serve:
                cli.main()
        serve.assert_called_once_with(tools=None, multi_repo=True)

    def test_tool_allowlist_is_kept(self, monkeypatch):
        monkeypatch.delenv("CRG_DATA_DIR", raising=False)
        argv = [
            "code-review-graph", "serve", "--multi-repo",
            "--tools", "list_repos_tool,query_graph_tool",
        ]
        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.main.main") as serve:
                cli.main()
        serve.assert_called_once_with(
            tools="list_repos_tool,query_graph_tool", multi_repo=True,
        )

    @pytest.mark.parametrize(
        "extra, message",
        [
            pytest.param(["--auto-watch"], "combined with --auto-watch", id="auto-watch"),
            pytest.param(["--multi-worktree"], "--multi-worktree", id="worktree"),
            pytest.param(["--repo", "x"], "registry", id="repo"),
        ],
    )
    def test_clashing_flags_are_refused_without_http(
        self, monkeypatch, capsys, extra, message,
    ):
        monkeypatch.delenv("CRG_DATA_DIR", raising=False)
        argv = ["code-review-graph", "serve", "--multi-repo", *extra]
        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.main.main") as serve:
                with pytest.raises(SystemExit) as stopped:
                    cli.main()
        assert stopped.value.code == 2
        err = capsys.readouterr().err
        assert message in err
        assert "requires --http" not in err
        serve.assert_not_called()

    def test_a_global_data_dir_is_refused_without_http(self, monkeypatch, capsys):
        monkeypatch.setenv("CRG_DATA_DIR", "/tmp/shared-graph")
        argv = ["code-review-graph", "serve", "--multi-repo"]
        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.main.main") as serve:
                with pytest.raises(SystemExit) as stopped:
                    cli.main()
        assert stopped.value.code == 2
        assert "CRG_DATA_DIR" in capsys.readouterr().err
        serve.assert_not_called()


class TestServeMainOverStdio:
    def _fake_run(self, monkeypatch) -> list[dict]:
        calls: list[dict] = []

        def fake_run(**kwargs):
            calls.append({
                **kwargs,
                "multi_repo": crg_main._multi_repo,
                "default_root": crg_main._default_repo_root,
                "instructions": crg_main.mcp.instructions,
                "stdio_active": crg_incremental._MCP_STDIO_ACTIVE,
            })
            # A call with no repo_root is refused while the server runs.
            with pytest.raises(ToolError, match="repo_root is required"):
                crg_main._resolve_repo_root(None)

        monkeypatch.setattr(crg_main.mcp, "run", fake_run)
        monkeypatch.setattr(crg_main, "_default_repo_root", None)
        monkeypatch.delenv("CRG_TOOLS", raising=False)
        monkeypatch.delenv("CRG_DATA_DIR", raising=False)
        return calls

    def test_runs_stdio_with_no_default_repo(self, monkeypatch, tmp_path):
        calls = self._fake_run(monkeypatch)
        monkeypatch.setenv("CRG_HOME", str(tmp_path / "crg-home"))
        monkeypatch.chdir(_project(tmp_path, "workspace"))

        def no_root_lookup():
            raise AssertionError("multi_repo must not pick the working directory")

        monkeypatch.setattr(crg_main, "find_project_root", no_root_lookup)
        crg_main.main(multi_repo=True)

        assert len(calls) == 1
        assert calls[0]["transport"] == "stdio"
        assert calls[0]["show_banner"] is False
        assert calls[0]["multi_repo"] is True
        assert calls[0]["default_root"] is None
        assert calls[0]["stdio_active"] is True
        assert calls[0]["instructions"].endswith(crg_main.MULTI_REPO_INSTRUCTIONS)
        # Claude Code cuts server instructions off past 2,048 characters.
        assert len(calls[0]["instructions"]) <= 2048
        # Process-wide state is put back for whatever runs next.
        assert crg_main._multi_repo is False
        assert crg_main.mcp.instructions == crg_main.SERVER_INSTRUCTIONS

    @pytest.mark.parametrize(
        "kwargs, message",
        [
            pytest.param({"repo_root": "/srv/a"}, "registry", id="repo-root"),
            pytest.param({"auto_watch": True}, "daemon", id="auto-watch"),
        ],
    )
    def test_clashing_options_are_refused(self, monkeypatch, kwargs, message):
        calls = self._fake_run(monkeypatch)
        with pytest.raises(ValueError, match=message):
            crg_main.main(multi_repo=True, **kwargs)
        assert calls == []
        assert crg_main._multi_repo is False

    def test_a_shared_data_dir_is_refused(self, monkeypatch, tmp_path):
        calls = self._fake_run(monkeypatch)
        monkeypatch.setenv("CRG_DATA_DIR", str(tmp_path / "shared"))
        with pytest.raises(ValueError, match="CRG_DATA_DIR"):
            crg_main.main(multi_repo=True)
        assert calls == []
        assert crg_main._multi_repo is False
