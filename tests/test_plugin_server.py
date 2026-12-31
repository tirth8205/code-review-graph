"""The desktop plugin's server reads only what the user allowed, and says what it read.

The AI app starts this server and the model writes every argument. These tests
drive it through a real MCP client, with real index processes. Only the macOS
window is replaced, by a stand-in that records what it was asked.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

if sys.platform == "win32":
    pytest.skip("the plugin server is for macOS", allow_module_level=True)

from fastmcp import Client

from code_review_graph import plugin_server
from code_review_graph.parser import _parser_load_timeout_seconds
from code_review_graph.plugin_server import (
    Approvals,
    Asker,
    _repository_id,
    create_server,
    main,
    working_state,
)

REPORT = '''def build_report(rows):
    """Assemble the final report."""
    return "\\n".join(str(row) for row in rows)
'''
APP = """from report import build_report


def export(rows):
    return build_report(rows)
"""
TEST = """from report import build_report


def test_build_report():
    assert build_report([1, 2]) == "1\\n2"
"""


def _git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"]
    done = subprocess.run(
        ["git", *identity, *args], cwd=root, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-f", ".")
    _git(root, "commit", "-qm", "baseline")
    return root.resolve()


class FakeAsker(Asker):
    """Stands in for the person at the screen."""

    def __init__(self) -> None:
        super().__init__("chatgpt")
        self.answer = True
        self.picks: Path | None = None
        self.asked: list[Path] = []

    def pick(self) -> Path | None:
        return self.picks

    def confirm(self, root: Path) -> bool:
        self.asked.append(root)
        return self.answer


class Plugin:
    def __init__(self, state: Path, wait: float = 60) -> None:
        self.state = state
        self.asker = FakeAsker()
        self.server = create_server("chatgpt", state, asker=self.asker, index_wait=wait)

    def call(self, tool: str, **arguments):
        async def run():
            async with Client(self.server) as client:
                return await client.call_tool(tool, arguments, raise_on_error=False)

        result = asyncio.run(run())
        text = "".join(part.text for part in result.content)
        return {"error": text} if result.is_error else json.loads(text)

    def tools(self):
        async def run():
            async with Client(self.server) as client:
                return await client.list_tools()

        return asyncio.run(run())

    def allow(self, root: Path) -> str:
        answer = self.call("choose_repository", path=str(root))
        assert answer["status"] == "ready", answer
        return answer["repository"]["repository_id"]


@pytest.fixture
def plugin(tmp_path: Path) -> Plugin:
    return Plugin((tmp_path / "state").resolve())


@pytest.fixture
def alpha(tmp_path: Path) -> Path:
    return _repo(
        tmp_path / "alpha", {"report.py": REPORT, "app.py": APP, "test_report.py": TEST}
    )


@pytest.fixture
def beta(tmp_path: Path) -> Path:
    return _repo(tmp_path / "beta", {"vault.py": "def beta_secret():\n    return 41\n"})


class TestTheToolList:
    def test_every_tool_has_a_title_and_says_what_it_may_change(self, plugin):
        tools = {tool.name: tool for tool in plugin.tools()}
        for tool in tools.values():
            hints = tool.annotations.model_dump(by_alias=True)
            assert tool.title and tool.description
            assert hints["readOnlyHint"] is not None and hints["destructiveHint"] is not None
        writers = {
            name for name, tool in tools.items()
            if not tool.annotations.model_dump(by_alias=True)["readOnlyHint"]
        }
        assert writers == {"choose_repository", "remove_repository"}

    def test_queries_must_name_a_repository(self, plugin):
        unbound = {"list_repositories", "choose_repository"}
        for tool in plugin.tools():
            schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
            assert ("repository_id" in schema.get("required", [])) is (tool.name not in unbound)
            assert "root" not in schema["properties"]

    def test_the_instructions_fit_what_clients_keep(self, plugin):
        assert len(plugin.server.instructions) <= 2048


class TestAnswers:
    def test_the_first_questions(self, plugin, alpha):
        assert plugin.call("list_repositories")["repositories"] == []
        repo = plugin.allow(alpha)
        assert plugin.asker.asked == [alpha]

        found = plugin.call("search", repository_id=repo, query="build_report")
        hit = found["results"][0]
        assert hit["id"] == "report.py::build_report"
        assert (hit["path"], hit["line_start"], hit["line_end"]) == ("report.py", 1, 3)
        assert hit["source"] == REPORT.rstrip("\n")
        assert found["repository"]["commit"] == _git(alpha, "rev-parse", "HEAD")
        assert found["repository"]["uncommitted_files"] == 0

        source = plugin.call("fetch", repository_id=repo, id=hit["id"])
        assert (source["path"], source["source"]) == ("report.py", REPORT.rstrip("\n"))

        callers = plugin.call(
            "relationships", repository_id=repo, id=hit["id"], relation="callers_of"
        )
        assert {row["id"] for row in callers["results"]} == {
            "app.py::export", "test_report.py::test_build_report",
        }
        tests = plugin.call(
            "relationships", repository_id=repo, id=hit["id"], relation="tests_for"
        )
        assert [row["id"] for row in tests["results"]] == ["test_report.py::test_build_report"]
        path = plugin.call(
            "trace_path", repository_id=repo, from_id="app.py::export", to_id=hit["id"]
        )
        assert [hop["to"] for hop in path["results"]] == ["report.py::build_report"]

    def test_a_made_up_symbol_is_reported_as_missing(self, plugin, alpha):
        repo = plugin.allow(alpha)
        found = plugin.call("search", repository_id=repo, query="frobnicate_ledger")
        assert found["results"] == [] and "not found" in found["next_step"]
        missing = plugin.call("fetch", repository_id=repo, id="report.py::frobnicate_ledger")
        assert "not in the index" in missing["error"]

    def test_uncommitted_work_is_seen_and_forgotten(self, plugin, alpha):
        repo = plugin.allow(alpha)
        (alpha / "app.py").write_text(APP + "\n\ndef added_now():\n    return export([])\n")
        found = plugin.call("search", repository_id=repo, query="added_now")
        assert found["results"][0]["id"] == "app.py::added_now"
        assert found["repository"]["uncommitted_files"] == 1
        (alpha / "app.py").write_text(APP)
        assert plugin.call("search", repository_id=repo, query="added_now")["results"] == []

    def test_reviewing_uncommitted_and_committed_changes(self, plugin, alpha):
        repo = plugin.allow(alpha)
        (alpha / "report.py").write_text(REPORT.replace('"\\n"', '", "'))
        review = plugin.call("review_diff", repository_id=repo)
        assert review["compared_with"] == "HEAD"
        assert review["changed_files"] == ["report.py"]
        assert '+    return ", ".join' in review["diff"]
        _git(alpha, "commit", "-qam", "change the separator")
        assert plugin.call("review_diff", repository_id=repo)["compared_with"] == "HEAD~1"
        assert "error" in plugin.call("review_diff", repository_id=repo, base="--output=x")
        impact = plugin.call("change_impact", repository_id=repo, files=["report.py"])
        assert "app.py::export" in {row["id"] for row in impact["impacted_nodes"]}

    def test_overview_flow_and_status(self, plugin, alpha):
        repo = plugin.allow(alpha)
        overview = plugin.call("architecture_overview", repository_id=repo)
        assert overview["files"] == 3 and overview["languages"] == ["python"]
        assert "export" in {flow["name"] for flow in overview["flows"]}
        assert "error" not in plugin.call("get_flow", repository_id=repo, name="export")
        assert plugin.call("graph_status", repository_id=repo)["status"] == "ready"
        assert plugin.call("list_repositories")["repositories"][0]["status"] == "ready"


class TestOnlyWhatTheUserAllowed:
    def test_another_repository_is_refused_until_it_is_allowed(self, plugin, alpha, beta):
        plugin.allow(alpha)
        for named in (_repository_id(beta), str(beta), "beta", "../beta", ""):
            refused = plugin.call("search", repository_id=named, query="beta_secret")
            assert "not available" in refused["error"]
        assert not (plugin.state / "graphs" / _repository_id(beta)).exists()
        found = plugin.call("search", repository_id=plugin.allow(beta), query="beta_secret")
        assert found["results"][0]["id"] == "vault.py::beta_secret"

    def test_saying_no_leaves_nothing_behind(self, plugin, alpha):
        plugin.asker.answer = False
        assert plugin.call("choose_repository", path=str(alpha))["status"] == "not_allowed"
        assert plugin.call("list_repositories")["repositories"] == []
        assert list((plugin.state / "graphs").iterdir()) == []

    def test_the_folder_picker(self, plugin, alpha):
        assert plugin.call("choose_repository")["status"] == "cancelled"
        plugin.asker.picks = alpha
        assert plugin.call("choose_repository")["status"] == "ready"
        assert plugin.asker.asked == []  # Picking the exact folder was the answer.

    def test_picking_a_subfolder_asks_about_the_whole_repository(self, plugin, tmp_path):
        root = _repo(tmp_path / "mono", {"app/main.py": APP, "other/x.py": TEST})
        plugin.asker.picks = root / "app"
        plugin.asker.answer = False
        assert plugin.call("choose_repository")["status"] == "not_allowed"
        assert plugin.asker.asked == [root]

    def test_an_allowed_repository_is_not_asked_about_twice(self, plugin, alpha):
        plugin.allow(alpha)
        plugin.asker.answer = False
        plugin.allow(alpha)
        assert plugin.asker.asked == [alpha]

    def test_removing_takes_effect_and_deletes_the_index(self, plugin, alpha):
        repo = plugin.allow(alpha)
        assert plugin.call("remove_repository", repository_id=repo)["status"] == "removed"
        assert "not available" in plugin.call("search", repository_id=repo, query="x")["error"]
        assert not (plugin.state / "graphs" / repo).exists()
        assert (alpha / "report.py").read_text() == REPORT

    def test_a_folder_swapped_for_a_link_is_refused(self, plugin, alpha, beta):
        repo = plugin.allow(alpha)
        alpha.rename(alpha.with_name("moved"))
        gone = plugin.call("search", repository_id=repo, query="build_report")
        assert "moved or deleted" in gone["error"]
        assert plugin.call("list_repositories")["repositories"][0]["status"] == "unavailable"
        alpha.symlink_to(beta)
        swapped = plugin.call("search", repository_id=repo, query="beta_secret")
        assert "moved or deleted" in swapped["error"]

    @pytest.mark.parametrize("kind", ["home", "above-home", "plain-folder", "relative", "missing"])
    def test_folders_that_are_not_one_project(self, plugin, tmp_path, monkeypatch, kind):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        path = {
            "home": home, "above-home": tmp_path, "plain-folder": home / "notes",
            "relative": Path("alpha"), "missing": home / "gone",
        }[kind]
        if kind in ("home", "above-home"):
            _git(path, "init", "-q")
        elif kind == "plain-folder":
            path.mkdir()
        assert "error" in plugin.call("choose_repository", path=str(path))
        assert plugin.asker.asked == []


class TestWhatLeavesTheMachine:
    def test_links_out_of_the_repository_are_not_followed(self, plugin, tmp_path, beta):
        root = _repo(tmp_path / "linked", {"a.py": "def a():\n    return 1\n"})
        (root / "out.py").symlink_to(beta / "vault.py")
        (root / "dir").symlink_to(beta)
        _git(root, "add", "-f", ".")
        _git(root, "commit", "-qm", "links")
        repo = plugin.allow(root)
        assert plugin.call("search", repository_id=repo, query="beta_secret")["results"] == []
        for name in ("out.py", "dir/vault.py", "../beta/vault.py", str(beta / "vault.py")):
            answer = plugin.call("fetch", repository_id=repo, id=name)
            assert "error" in answer and "41" not in answer["error"]

    def test_links_to_a_private_file_are_not_followed(self, plugin, tmp_path):
        secret = "def hunter_token():\n    return 'hunter2'\n"
        root = _repo(tmp_path / "inside", {
            "a.py": "def a():\n    return 1\n", "secrets.py": secret, ".aws/keys.py": secret,
        })
        (root / "helper.py").symlink_to("secrets.py")
        (root / "again.py").symlink_to("helper.py")
        (root / "shared").symlink_to(".aws")
        (root / "alias.py").symlink_to("a.py")
        _git(root, "add", "-f", ".")
        _git(root, "commit", "-qm", "links")
        repo = plugin.allow(root)
        names = ("helper.py", "again.py", "shared/keys.py", "helper.py::hunter_token")
        answers = [plugin.call("fetch", repository_id=repo, id=name) for name in names]
        assert all("error" in answer for answer in answers), answers
        answers.append(plugin.call("search", repository_id=repo, query="hunter_token"))
        assert "hunter2" not in json.dumps(answers)
        # A link to a file that may be shown still opens.
        assert "return 1" in plugin.call("fetch", repository_id=repo, id="alias.py")["source"]

    def test_private_and_ignored_files_are_kept_back(self, plugin, tmp_path):
        root = _repo(tmp_path / "keys", {
            "a.py": "def a():\n    return 1\n",
            ".env": "TOKEN=hunter2\n",
            "secrets.py": "def hunter_token():\n    return 'hunter2'\n",
            ".gitignore": "local.py\n",
        })
        (root / "local.py").write_text("def ignored_thing():\n    return 'hunter2'\n")
        repo = plugin.allow(root)
        answers = [
            plugin.call("fetch", repository_id=repo, id=name)
            for name in (".env", "secrets.py", "secrets.py::hunter_token", "local.py")
        ]
        assert all("error" in answer for answer in answers)
        answers += [
            plugin.call("search", repository_id=repo, query="hunter_token"),
            plugin.call("search", repository_id=repo, query="ignored_thing"),
            plugin.call("change_impact", repository_id=repo, files=["a.py"]),
        ]
        (root / "secrets.py").write_text("def hunter_token():\n    return 'hunter2 again'\n")
        answers.append(plugin.call("review_diff", repository_id=repo))
        assert "hunter2" not in json.dumps(answers)
        assert "secrets.py" not in json.dumps(answers)

    def test_no_answer_holds_an_absolute_path(self, plugin, alpha):
        repo = plugin.allow(alpha)
        (alpha / "report.py").write_text(REPORT + "\n\ndef extra():\n    return build_report([])\n")
        symbol = {"repository_id": repo, "id": "report.py::build_report"}
        answers = [
            plugin.call("graph_status", repository_id=repo),
            plugin.call("search", repository_id=repo, query="report"),
            plugin.call("relationships", relation="callers_of", **symbol),
            plugin.call("relationships", relation="importers_of", repository_id=repo,
                        id="report.py"),
            plugin.call("trace_path", repository_id=repo, from_id="app.py::export",
                        to_id=symbol["id"]),
            plugin.call("change_impact", repository_id=repo, files=["report.py"]),
            plugin.call("review_diff", repository_id=repo),
            plugin.call("architecture_overview", repository_id=repo),
            plugin.call("get_flow", repository_id=repo, name="export"),
        ]
        assert not [answer for answer in answers if "error" in answer]
        assert str(alpha.parent) not in json.dumps(answers)

    def test_the_checkout_is_not_written_to(self, plugin, alpha):
        repo = plugin.allow(alpha)
        plugin.call("architecture_overview", repository_id=repo)
        assert sorted(p.name for p in alpha.iterdir()) == [
            ".git", "app.py", "report.py", "test_report.py",
        ]
        assert _git(alpha, "status", "--porcelain") == ""
        assert (plugin.state / "graphs" / repo / "graph.db").is_file()


class TestIndexing:
    def test_a_slow_index_says_so_instead_of_timing_out(self, tmp_path, alpha):
        plugin = Plugin((tmp_path / "state").resolve(), wait=0.01)
        first = plugin.call("choose_repository", path=str(alpha))
        assert first["status"] == "indexing"
        for _ in range(600):
            answer = plugin.call("search", repository_id=first["repository_id"], query="export")
            if answer.get("status") != "indexing":
                break
        assert answer["results"][0]["id"] == "app.py::export"

    def test_a_failed_index_is_explained_and_can_recover(self, plugin, alpha, monkeypatch):
        repo = plugin.allow(alpha)
        (alpha / "app.py").write_text(APP + "\n# changed\n")
        real = sys.executable
        monkeypatch.setattr(plugin_server.sys, "executable", "/usr/bin/false")
        failed = plugin.call("search", repository_id=repo, query="export")
        assert "Indexing this repository failed" in failed["error"]
        assert str(alpha.parent) not in failed["error"]
        monkeypatch.setattr(plugin_server.sys, "executable", real)
        assert plugin.call("search", repository_id=repo, query="export")["results"]

    @pytest.mark.parametrize("edited", [False, True], ids=["unchanged files", "edited files"])
    @pytest.mark.parametrize("damage", ["header", "pages", "deleted"])
    def test_a_damaged_index_is_rebuilt(self, plugin, alpha, damage, edited):
        repo = plugin.allow(alpha)
        folder = plugin.state / "graphs" / repo
        graph = folder / "graph.db"
        for extra in folder.glob("graph.db-*"):
            extra.unlink()
        data = bytearray(graph.read_bytes())
        if damage == "deleted":
            graph.unlink()
        elif damage == "header":
            graph.write_bytes(b"not a database" * 500)
        else:
            data[4096:] = b"\xff" * (len(data) - 4096)
            graph.write_bytes(data)
        if edited:
            (alpha / "app.py").write_text(APP + "\n# changed\n")
        answer = plugin.call("search", repository_id=repo, query="export")
        assert answer["results"][0]["id"] == "app.py::export", answer

    def test_a_sound_index_is_never_thrown_away(self, plugin, alpha):
        repo = plugin.allow(alpha)
        graph = plugin.state / "graphs" / repo / "graph.db"
        before = graph.stat().st_ino
        plugin_server._drop_if_damaged(graph)
        assert graph.stat().st_ino == before

    def test_the_damage_check_waits_for_a_build_in_another_chat(self, tmp_path):
        graph = tmp_path / "graph.db"
        graph.write_bytes(b"half written" * 100)
        other = plugin_server.WriteLock(graph)
        assert other.acquire()
        check = threading.Thread(target=plugin_server._drop_if_damaged, args=(graph,))
        check.start()
        check.join(0.5)
        waited = check.is_alive() and graph.exists()
        other.release()
        check.join(10)
        assert waited
        assert not graph.exists()

    def test_an_unavailable_repository_says_why(self, plugin, alpha):
        plugin.allow(alpha)
        alpha.rename(alpha.with_name("elsewhere"))
        listing = plugin.call("list_repositories")
        assert "moved or deleted" in listing["repositories"][0]["problem"]
        assert "search" not in listing["next_step"]

    def test_a_new_server_finds_the_earlier_choice(self, plugin, alpha):
        repo = plugin.allow(alpha)
        again = Plugin(plugin.state)
        assert again.call("list_repositories")["repositories"][0]["status"] == "ready"
        assert again.call("search", repository_id=repo, query="export")["results"]

    def test_the_index_process_refuses_a_repository_nobody_allowed(self, plugin, beta, capsys):
        assert main(["--state", str(plugin.state), "--index", str(beta)]) == 1
        assert "not allowed" in capsys.readouterr().err

    def test_a_slow_first_start_does_not_leave_out_a_language(self, plugin, alpha, monkeypatch):
        plugin.allow(alpha)
        limits = []
        monkeypatch.setattr(
            plugin_server, "build_index",
            lambda *_: limits.append(_parser_load_timeout_seconds()) or 0,
        )
        with patch.dict(os.environ):
            assert main(["--state", str(plugin.state), "--index", str(alpha)]) == 0
        assert limits == [plugin_server._GRAMMAR_SECONDS]

    def test_working_state_changes_with_each_edit(self, alpha):
        seen = {working_state(alpha)["fingerprint"]}
        for text in ("a = 1\n", "a = 22\n"):
            (alpha / "new.py").write_text(text)
            seen.add(working_state(alpha)["fingerprint"])
        (alpha / "new.py").unlink()
        assert len(seen) == 3
        assert working_state(alpha)["fingerprint"] in seen


class TestTheProcess:
    def test_settings_for_other_tools_do_not_reach_the_plugin(self, monkeypatch):
        monkeypatch.setenv("CRG_FOLLOW_SYMLINKS", "1")
        monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
        monkeypatch.setenv("PYTHONPATH", "/elsewhere")
        plugin_server._clear_environment()
        assert not {"CRG_FOLLOW_SYMLINKS", "GIT_DIR", "PYTHONPATH"} & set(os.environ)
        os.environ.pop("PYTHONNOUSERSITE", None)

    def test_approving_from_a_terminal(self, tmp_path, alpha, monkeypatch, capsys):
        for name in ("CRG_HOME", "PYTHONNOUSERSITE"):
            monkeypatch.setenv(name, os.environ.get(name, ""))
        state = (tmp_path / "state").resolve()
        assert main(["--state", str(state), "--approve", str(alpha)]) == 0
        assert Approvals(state).all() == {capsys.readouterr().out.strip(): alpha}
        assert main(["--state", str(state), "--approve", str(tmp_path / "none")]) == 1

    def test_the_window_gets_paths_as_arguments_not_as_script(self, monkeypatch, tmp_path):
        ran: list[list[str]] = []

        def fake_run(command, **_kwargs):
            ran.append(command)
            return subprocess.CompletedProcess(command, 1, b"", b"User canceled. (-128)")

        monkeypatch.setattr(plugin_server.sys, "platform", "darwin")
        monkeypatch.setattr(plugin_server.subprocess, "run", fake_run)
        hostile = tmp_path / 'x" & (do shell script "id") & "'
        assert Asker("chatgpt").confirm(hostile) is False
        script, separator, message = ran[0][2:5]
        assert script == plugin_server._CONFIRM_SCRIPT and separator == "--"
        assert "do shell script" in message and "ChatGPT" in message
