"""The opt-in real-agent evaluation, driven by a fake model client.

``eval --real-agent`` asks a model the rubric's review questions twice, once
with only file tools and once with crg's MCP tools as well, and reports
tokens, time and an answer score for each, losses included. It calls a paid
API, so it must never run by default or in CI, and these tests never reach
the API: every session here talks to a scripted fake client.
"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from code_review_graph.eval import real_agent
from code_review_graph.eval.real_agent import (
    ARM_WITH,
    ARM_WITHOUT,
    ModelCallError,
    Question,
    RealAgentEvalError,
    RepoFiles,
    RubricPoint,
    Toolbox,
    ToolInputError,
)

ROOT = Path(__file__).parents[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(repo), capture_output=True, check=True)


@pytest.fixture()
def built_repo(tmp_path: Path) -> Path:
    """A small Python project with a built graph: main.main calls helper.greet."""
    repo = tmp_path / "demo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "helper.py").write_text(
        'def greet(name):\n    return f"Hello {name}"\n', encoding="utf-8",
    )
    (repo / "pkg" / "main.py").write_text(
        "from pkg.helper import greet\n\n\ndef main():\n    print(greet('world'))\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial")

    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import full_build, get_db_path
    from code_review_graph.postprocessing import run_post_processing

    store = GraphStore(get_db_path(repo))
    try:
        full_build(repo.resolve(), store)
        run_post_processing(store)
    finally:
        store.close()
    return repo.resolve()


def _question(qid: str = "demo-greet-callers", repo: str = "demo") -> Question:
    return Question(
        id=qid,
        repo=repo,
        question="Which function calls greet, and in which file?",
        points=(
            RubricPoint("caller", 2.0, ("main",), ()),
            RubricPoint("file", 1.0, ("pkg/main.py",), ()),
        ),
    )


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _tool_use(tool_id: str, name: str, args: dict) -> dict:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": args}


def _response(content: list, stop: str, tokens: tuple[int, int, int, int]) -> dict:
    inp, write, read, out = tokens
    return {
        "content": content,
        "stop_reason": stop,
        "usage": {
            "input_tokens": inp,
            "cache_creation_input_tokens": write,
            "cache_read_input_tokens": read,
            "output_tokens": out,
        },
    }


Step = Callable[[dict], dict]


class ScriptedClient:
    """A fake model: replies from a per-arm script, one step per turn.

    The arm is told apart by the tools in the request, as a real model would
    see them; the turn by how many assistant messages the request carries.
    Every request is kept so tests can check what would have been sent.
    """

    def __init__(self, scripts: dict[str, list[dict | Step]]):
        self.scripts = scripts
        self.requests: list[dict] = []

    @staticmethod
    def arm_of(request: dict) -> str:
        names = {tool["name"] for tool in request["tools"]}
        return ARM_WITH if any(n.endswith("_tool") for n in names) else ARM_WITHOUT

    def create(self, request: dict) -> dict:
        self.requests.append(request)
        script = self.scripts[self.arm_of(request)]
        turn = sum(1 for m in request["messages"] if m["role"] == "assistant")
        step = script[min(turn, len(script) - 1)]
        return step(request) if callable(step) else step


def _good_scripts() -> dict[str, list[dict | Step]]:
    """Both arms find the answer; the crg arm in fewer turns and tokens."""
    return {
        ARM_WITHOUT: [
            _response(
                [_tool_use("t1", "search_text", {"pattern": "greet("})],
                "tool_use", (900, 0, 0, 40),
            ),
            _response(
                [_tool_use("t2", "read_file", {"path": "pkg/main.py"})],
                "tool_use", (300, 0, 900, 30),
            ),
            _response(
                [_text("main() in pkg/main.py calls greet.")],
                "end_turn", (200, 0, 1200, 20),
            ),
        ],
        ARM_WITH: [
            _response(
                [
                    {"type": "thinking", "thinking": "", "signature": "sig"},
                    _tool_use(
                        "g1", "query_graph_tool",
                        {"pattern": "callers_of", "target": "greet", "repo_root": "/elsewhere"},
                    ),
                ],
                "tool_use", (800, 0, 0, 30),
            ),
            _response(
                [_text("main in pkg/main.py is the only caller of greet.")],
                "end_turn", (100, 0, 800, 20),
            ),
        ],
    }


def _run(repo: Path, client: Any, questions: list[Question] | None = None, **kwargs):
    return real_agent.run_repo(
        repo, questions or [_question()], client, model="test-model", **kwargs,
    )


def _row(rows: list[dict], arm: str, qid: str = "demo-greet-callers") -> dict:
    [row] = [r for r in rows if r["arm"] == arm and r["question_id"] == qid]
    return row


# ---------------------------------------------------------------------------
# Never by default, never in CI
# ---------------------------------------------------------------------------


def test_not_a_default_benchmark():
    """``eval --all`` and the weekly CI eval run the registry: it is not there."""
    from code_review_graph.eval.runner import BENCHMARK_REGISTRY

    assert "real_agent" not in BENCHMARK_REGISTRY
    assert all(fn.__module__ != real_agent.__name__ for fn in BENCHMARK_REGISTRY.values())


def test_no_workflow_runs_it_or_holds_its_key():
    for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        assert "--real-agent" not in text, path.name
        assert "real_agent" not in text, path.name
        assert real_agent.API_KEY_ENV not in text, path.name


@pytest.mark.parametrize(
    "env",
    [
        {"CI": "true", "ANTHROPIC_API_KEY": "sk-test"},
        {"CI": "1", "ANTHROPIC_API_KEY": "sk-test"},
        {"GITHUB_ACTIONS": "true", "ANTHROPIC_API_KEY": "sk-test"},
    ],
)
def test_opt_in_refuses_in_ci_even_with_a_key(env):
    with pytest.raises(RealAgentEvalError, match="CI"):
        real_agent.check_opt_in(env)


@pytest.mark.parametrize("env", [{}, {"ANTHROPIC_API_KEY": ""}, {"ANTHROPIC_API_KEY": "  "}])
def test_opt_in_needs_the_key(env):
    with pytest.raises(RealAgentEvalError, match="ANTHROPIC_API_KEY"):
        real_agent.check_opt_in(env)


def test_opt_in_returns_the_key():
    assert real_agent.check_opt_in({"ANTHROPIC_API_KEY": " sk-test ", "CI": "false"}) == "sk-test"


def test_default_model_is_the_latest_sonnet():
    assert real_agent.DEFAULT_MODEL == "claude-sonnet-5-5"


def test_without_a_client_the_gate_runs_before_anything_is_cloned(monkeypatch):
    from code_review_graph.eval import runner

    def _never(*_args, **_kwargs):
        raise AssertionError("nothing may be cloned or built before the opt-in check")

    monkeypatch.setattr(runner, "load_config", _never)
    monkeypatch.setattr(runner, "prepare_graph", _never)
    with pytest.raises(RealAgentEvalError, match="ANTHROPIC_API_KEY"):
        real_agent.run_real_agent_eval(repos=["flask"], env={})
    with pytest.raises(RealAgentEvalError, match="CI"):
        real_agent.run_real_agent_eval(repos=["flask"], env={"CI": "true"})


# ---------------------------------------------------------------------------
# The CLI
# ---------------------------------------------------------------------------


def _cli(monkeypatch, capsys, *argv: str, env: dict[str, str] | None = None):
    from code_review_graph import cli

    for name in ("ANTHROPIC_API_KEY", "CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["code-review-graph", *argv])
    code = 0
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    out = capsys.readouterr()
    return code, out.out, out.err


def test_cli_without_the_key_stops_with_one_line(monkeypatch, capsys, tmp_path):
    from code_review_graph.eval import runner

    monkeypatch.setattr(runner, "prepare_graph", lambda *a, **k: pytest.fail("built a graph"))
    code, _out, err = _cli(
        monkeypatch, capsys, "eval", "--real-agent", "--repo", "flask",
        "--output-dir", str(tmp_path),
    )
    assert code == 1
    assert err.startswith("Error: ") and "ANTHROPIC_API_KEY" in err
    assert "Traceback" not in err
    assert list(tmp_path.iterdir()) == []


def test_cli_refuses_in_ci(monkeypatch, capsys):
    code, _out, err = _cli(
        monkeypatch, capsys, "eval", "--real-agent", "--repo", "flask",
        env={"CI": "true", "ANTHROPIC_API_KEY": "sk-test"},
    )
    assert code == 1
    assert "CI" in err


def test_cli_dry_run_needs_no_key_and_sends_nothing(monkeypatch, capsys):
    from code_review_graph.eval import runner

    monkeypatch.setattr(runner, "prepare_graph", lambda *a, **k: pytest.fail("built a graph"))
    code, out, _err = _cli(
        monkeypatch, capsys, "eval", "--real-agent", "--dry-run", "--repo", "flask",
        "--max-turns", "4",
    )
    assert code == 0
    assert "claude-sonnet-5-5" in out
    assert "Sessions: 4" in out
    assert "at most 16" in out
    assert "nothing was cloned" in out


def test_cli_model_flag_reaches_the_plan(monkeypatch, capsys):
    code, out, _err = _cli(
        monkeypatch, capsys, "eval", "--real-agent", "--dry-run", "--model", "claude-opus-5-5",
        "--question", "flask-handle-exception",
    )
    assert code == 0
    assert "Model: claude-opus-5-5" in out
    assert "Sessions: 2" in out


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("eval", "--model", "x", "--all"), "--model only works with --real-agent"),
        (("eval", "--dry-run", "--all"), "--dry-run only works with --real-agent"),
        (("eval", "--real-agent", "--all"), "--real-agent runs on its own"),
        (("eval", "--real-agent", "--benchmark", "impact_accuracy"), "runs on its own"),
        (("eval", "--real-agent", "--dry-run", "--repo", "nope"), "no rubric questions"),
        (("eval", "--real-agent", "--dry-run", "--question", "nope"), "unknown question"),
        (("eval", "--real-agent", "--dry-run", "--max-turns", "0"), "--max-turns"),
    ],
)
def test_cli_rejects_mistakes_in_one_line(monkeypatch, capsys, argv, message):
    code, _out, err = _cli(monkeypatch, capsys, *argv)
    assert code == 1
    assert message in err
    assert "Traceback" not in err


def test_missing_sdk_is_a_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(RealAgentEvalError, match="pip install anthropic"):
        real_agent.AnthropicModelClient("sk-test")


# ---------------------------------------------------------------------------
# The real client wrapper, against a stand-in SDK module
# ---------------------------------------------------------------------------


def _fake_sdk(behaviour: Callable[[dict], Any]) -> types.ModuleType:
    sdk = types.ModuleType("anthropic")

    class APIError(Exception):
        pass

    class APIStatusError(APIError):
        pass

    class APIConnectionError(APIError):
        pass

    for name in ("AuthenticationError", "PermissionDeniedError", "NotFoundError",
                 "RateLimitError", "BadRequestError"):
        setattr(sdk, name, type(name, (APIStatusError,), {}))
    sdk.APIStatusError = APIStatusError
    sdk.APIConnectionError = APIConnectionError
    sdk.seen = {}

    class _Messages:
        def create(self, **kwargs):
            return behaviour(kwargs)

    class Anthropic:
        def __init__(self, **kwargs):
            sdk.seen["client"] = kwargs
            self.messages = _Messages()

    sdk.Anthropic = Anthropic
    return sdk


def test_real_client_passes_the_key_and_the_request(monkeypatch):
    sent: dict = {}
    sdk = _fake_sdk(lambda kwargs: sent.update(kwargs) or "response")
    monkeypatch.setitem(sys.modules, "anthropic", sdk)

    client = real_agent.AnthropicModelClient("sk-test")
    request = {"model": "m", "max_tokens": 10, "messages": [], "tools": [], "system": "s"}
    assert client.create(request) == "response"
    assert sent == request
    assert sdk.seen["client"]["api_key"] == "sk-test"


@pytest.mark.parametrize(
    ("error", "fatal"),
    [
        ("AuthenticationError", True),
        ("PermissionDeniedError", True),
        ("NotFoundError", True),
        ("RateLimitError", False),
        ("BadRequestError", False),
        ("APIConnectionError", False),
    ],
)
def test_real_client_maps_sdk_errors(monkeypatch, error, fatal):
    holder: dict = {}

    def _raise(_kwargs):
        raise getattr(holder["sdk"], error)("nope")

    holder["sdk"] = _fake_sdk(_raise)
    monkeypatch.setitem(sys.modules, "anthropic", holder["sdk"])
    client = real_agent.AnthropicModelClient("sk-test")
    with pytest.raises(ModelCallError) as caught:
        client.create({"model": "m"})
    assert caught.value.fatal is fatal
    assert error in str(caught.value)


# ---------------------------------------------------------------------------
# Rubric and scoring
# ---------------------------------------------------------------------------


def test_checked_in_rubric_is_valid_and_covers_every_repo_config():
    questions = real_agent.load_rubric()
    configs = {p.stem for p in (ROOT / "code_review_graph" / "eval" / "configs").glob("*.yaml")}
    repos = {q.repo for q in questions}
    assert repos == configs
    for repo in repos:
        assert sum(1 for q in questions if q.repo == repo) >= 2, repo
    assert len({q.id for q in questions}) == len(questions)
    for q in questions:
        assert q.points
        assert all(p.weight > 0 and (p.any_of or p.patterns) for p in q.points), q.id


def test_rubric_ships_inside_the_package():
    assert real_agent.RUBRIC_PATH.is_file()
    assert real_agent.RUBRIC_PATH.is_relative_to(Path(real_agent.__file__).parent)


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("version: 2\nquestions: []\n", "version: 1"),
        ("version: 1\nquestions: []\n", "non-empty"),
        ("version: 1\nquestions:\n  - id: a\n    repo: r\n    question: q\n    points: []\n",
         "at least one point"),
        ("version: 1\nquestions:\n  - id: a\n    repo: r\n    question: q\n    points:\n"
         "      - id: p\n", "any_of or patterns"),
        ("version: 1\nquestions:\n  - id: a\n    repo: r\n    question: q\n    points:\n"
         "      - id: p\n        weight: 0\n        any_of: [x]\n", "above 0"),
        ("version: 1\nquestions:\n  - id: a\n    repo: r\n    question: q\n    points:\n"
         "      - id: p\n        patterns: ['(']\n", "bad pattern"),
        ("version: 1\nquestions:\n"
         "  - id: a\n    repo: r\n    question: q\n    points: [{id: p, any_of: [x]}]\n"
         "  - id: a\n    repo: r\n    question: q\n    points: [{id: p, any_of: [x]}]\n",
         "duplicate question id"),
        ("version: 1\nquestions:\n  - id: a\n    question: q\n    points: [{id: p, any_of: [x]}]\n",
         "needs repo"),
    ],
)
def test_rubric_rejects_bad_entries(tmp_path, body, problem):
    path = tmp_path / "rubric.yaml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(RealAgentEvalError, match=problem):
        real_agent.load_rubric(path)


def test_score_answer_weights_and_matching():
    points = (
        RubricPoint("caller", 2.0, ("full_dispatch_request",), ()),
        RubricPoint("file", 1.0, ("src/flask/app.py",), ()),
        RubricPoint("verb", 1.0, (), (real_agent.re.compile(r"\bhead\b", real_agent.re.I),)),
    )
    # Case does not matter, Windows separators read as "/", and a pattern
    # with word boundaries does not match inside a longer word.
    answer = r"FULL_DISPATCH_REQUEST in src\flask\app.py sets a header"
    score, max_score, hit = real_agent.score_answer(answer, points)
    assert (score, max_score, hit) == (3.0, 4.0, ["caller", "file"])
    assert real_agent.score_answer("", points) == (0.0, 4.0, [])


def test_select_questions_filters_and_rejects_unknown_names():
    questions = real_agent.load_rubric()
    picked = real_agent.select_questions(questions, ["flask"], None)
    assert picked and all(q.repo == "flask" for q in picked)
    one = real_agent.select_questions(questions, None, ["flask-handle-exception"])
    assert [q.id for q in one] == ["flask-handle-exception"]
    with pytest.raises(RealAgentEvalError, match="both"):
        real_agent.select_questions(questions, ["httpx"], ["flask-handle-exception"])


# ---------------------------------------------------------------------------
# File tools (both arms)
# ---------------------------------------------------------------------------


def test_file_tools_read_list_and_search(built_repo):
    files = RepoFiles(built_repo)

    listed = files.list_files()
    assert "pkg/main.py" in listed.splitlines()
    assert files.list_files("pkg", "*.py").splitlines() == ["pkg/helper.py", "pkg/main.py"]
    # The graph itself and git internals are not part of the source tree.
    assert ".code-review-graph" not in listed
    assert ".git/" not in listed

    read = files.read_file("pkg/main.py", 4, 5)
    assert read.startswith("pkg/main.py (lines 4-5 of 5)")
    assert "4\tdef main():" in read

    hits = files.search_text("greet(", "")
    assert "pkg/main.py:5: print(greet('world'))" in hits.splitlines()
    assert files.search_text(r"def \w+\(", "pkg", regex=True).count("\n") == 1
    assert files.search_text("GREET", ignore_case=False) == "No matches."


@pytest.mark.parametrize(
    "path", ["../outside.txt", "/etc/hosts", ".git/config", ".code-review-graph/graph.db"],
)
def test_file_tools_stay_inside_the_source_tree(built_repo, path):
    with pytest.raises(ToolInputError):
        RepoFiles(built_repo).read_file(path)


def test_file_tools_skip_links_that_leave_the_checkout(built_repo, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOKEN_ABC\n", encoding="utf-8")
    try:
        (built_repo / "leak.txt").symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    files = RepoFiles(built_repo)
    assert "TOKEN_ABC" not in files.search_text("TOKEN_ABC")
    assert "leak.txt" not in files.list_files()
    with pytest.raises(ToolInputError):
        files.read_file("leak.txt")


def test_long_files_are_read_in_pages(tmp_path):
    (tmp_path / "big.py").write_text(
        "".join(f"x{n} = {n}\n" for n in range(1, 1001)), encoding="utf-8",
    )
    page = RepoFiles(tmp_path).read_file("big.py")
    assert page.startswith(f"big.py (lines 1-{real_agent.READ_FILE_MAX_LINES} of 1000)")
    assert f"start_line={real_agent.READ_FILE_MAX_LINES + 1}" in page


@pytest.mark.parametrize(
    ("name", "args", "problem"),
    [
        ("read_file", {}, "path"),
        ("read_file", {"path": "pkg/main.py", "start_line": "1"}, "whole number"),
        ("read_file", {"path": "pkg/main.py", "start_line": 99}, "between 1 and 5"),
        ("search_text", {"pattern": "("}, None),
        ("search_text", {"pattern": "(", "regex": True}, "regular expression"),
        ("search_text", {"pattern": ""}, "empty"),
        ("list_files", {"path": "nope"}, "does not exist"),
        ("read_file", {"path": "pkg/\x00main.py"}, "bad path"),
        ("read_file", ["not", "an", "object"], "must be an object"),
        ("no_such_tool", {}, "unknown tool"),
    ],
)
def test_bad_tool_input_is_an_error_result_not_a_crash(built_repo, name, args, problem):
    import asyncio

    toolbox = Toolbox(RepoFiles(built_repo), None)
    text, is_error, is_graph = asyncio.run(toolbox.call(name, args))
    assert is_graph is False
    if problem is None:  # a literal "(" is a fine search, not an error
        assert is_error is False
    else:
        assert is_error is True
        assert problem in text


def test_tool_results_are_capped_the_same_for_both_arms(monkeypatch):
    monkeypatch.setattr(real_agent, "MAX_TOOL_RESULT_CHARS", 10)
    assert real_agent._clip("x" * 25) == "x" * 10 + "\n[cut: 15 more characters]"
    assert real_agent._clip("short") == "short"


# ---------------------------------------------------------------------------
# crg's tools, through a real in-memory MCP client
# ---------------------------------------------------------------------------


def _registered_tools() -> dict[str, dict]:
    import asyncio

    from fastmcp import Client

    from code_review_graph.main import mcp

    async def _list():
        async with Client(mcp) as client:
            return [
                t.model_dump(by_alias=True, mode="json", exclude_none=True)
                for t in await client.list_tools()
            ]

    return {wire["name"]: wire for wire in asyncio.run(_list())}


def test_crg_arm_gets_every_read_only_tool_and_nothing_that_writes(built_repo):
    import asyncio

    registered = _registered_tools()
    # A renamed tool must not slip out of the exclusion list unnoticed.
    assert real_agent.EXCLUDED_GRAPH_TOOLS <= set(registered)

    async def _names():
        async with real_agent.GraphTools(built_repo) as graph:
            return graph.names, graph.definitions()

    names, definitions = asyncio.run(_names())
    read_only = {
        name for name, wire in registered.items()
        if (wire.get("annotations") or {}).get("readOnlyHint") is True
    }
    assert names == read_only - real_agent.EXCLUDED_GRAPH_TOOLS
    for writer in ("build_or_update_graph_tool", "apply_refactor_tool", "embed_graph_tool",
                   "generate_wiki_tool", "run_postprocess_tool"):
        assert writer not in names
    assert "query_graph_tool" in names
    # The model sees each tool exactly as the server lists it.
    [query] = [d for d in definitions if d["name"] == "query_graph_tool"]
    assert query["description"] == registered["query_graph_tool"]["description"]
    assert query["input_schema"] == registered["query_graph_tool"]["inputSchema"]


def test_crg_tool_calls_answer_for_the_checkout_under_test(built_repo):
    import asyncio

    async def _call():
        async with real_agent.GraphTools(built_repo) as graph:
            good = await graph.call(
                "query_graph_tool",
                # Whatever root the model names, the checkout under test is used.
                {"pattern": "callers_of", "target": "greet", "repo_root": "/elsewhere"},
            )
            bad = await graph.call("query_graph_tool", {"pattern": "callers_of"})
            writer = await graph.call("build_or_update_graph_tool", {})
            return good, bad, writer

    (text, is_error), (_bad_text, bad_error), (writer_text, writer_error) = asyncio.run(_call())
    assert is_error is False
    payload = json.loads(text)
    assert payload["status"] == "ok"
    assert "main" in text
    assert bad_error is True
    assert writer_error is True and "unknown tool" in writer_text


# ---------------------------------------------------------------------------
# Sessions, end to end with the fake client
# ---------------------------------------------------------------------------


def test_both_arms_run_with_the_same_settings(built_repo):
    client = ScriptedClient(_good_scripts())
    run = _run(built_repo, client)

    assert run.abort_reason is None
    without = [r for r in client.requests if client.arm_of(r) == ARM_WITHOUT]
    with_crg = [r for r in client.requests if client.arm_of(r) == ARM_WITH]
    assert len(without) == 3 and len(with_crg) == 2

    for request in client.requests:
        assert request["model"] == "test-model"
        assert request["max_tokens"] == real_agent.MAX_RESPONSE_TOKENS
        assert request["cache_control"] == {"type": "ephemeral"}
        # Nothing that changes how the model works between arms, and nothing
        # the current models reject.
        for key in ("tool_choice", "temperature", "top_p", "top_k", "thinking"):
            assert key not in request
        assert "output_config" not in request
        assert request["messages"][0] == {
            "role": "user", "content": _question().question,
        }

    without_tools = [t["name"] for t in without[0]["tools"]]
    with_tools = [t["name"] for t in with_crg[0]["tools"]]
    assert without_tools == list(real_agent.FILE_TOOL_NAMES)
    assert with_tools[:3] == list(real_agent.FILE_TOOL_NAMES)
    assert "query_graph_tool" in with_tools
    assert not any(name.endswith("_tool") for name in without_tools)

    # Same system prompt, plus the server's own instructions for the crg arm.
    from code_review_graph.main import SERVER_INSTRUCTIONS

    assert with_crg[0]["system"].startswith(without[0]["system"])
    assert SERVER_INSTRUCTIONS in with_crg[0]["system"]
    assert SERVER_INSTRUCTIONS not in without[0]["system"]


def test_tool_results_go_back_to_the_model(built_repo):
    client = ScriptedClient(_good_scripts())
    _run(built_repo, client)

    with_crg = [r for r in client.requests if client.arm_of(r) == ARM_WITH]
    last = with_crg[-1]["messages"]
    # The assistant turn goes back unchanged, thinking block included.
    assert last[1]["role"] == "assistant"
    assert last[1]["content"][0]["type"] == "thinking"
    [result] = last[2]["content"]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "g1"
    assert "is_error" not in result
    assert json.loads(result["content"])["status"] == "ok"

    without = [r for r in client.requests if client.arm_of(r) == ARM_WITHOUT]
    [search] = without[1]["messages"][2]["content"]
    assert search["tool_use_id"] == "t1"
    assert "pkg/main.py:5:" in search["content"]


def test_rows_add_up_tokens_turns_tools_and_score(built_repo):
    run = _run(built_repo, ScriptedClient(_good_scripts()))

    base = _row(run.rows, ARM_WITHOUT)
    crg = _row(run.rows, ARM_WITH)
    assert [r["arm"] for r in run.rows] == [ARM_WITHOUT, ARM_WITH]
    assert base["status"] == crg["status"] == "ok"
    assert (base["turns"], base["tool_calls"], base["graph_tool_calls"]) == (3, 2, 0)
    assert (crg["turns"], crg["tool_calls"], crg["graph_tool_calls"]) == (2, 1, 1)
    assert base["input_tokens"] == 1400
    assert base["cache_read_input_tokens"] == 2100
    assert base["output_tokens"] == 90
    assert base["total_tokens"] == 1400 + 2100 + 90
    assert crg["total_tokens"] == 900 + 800 + 50
    assert base["score"] == crg["score"] == 3.0
    assert base["score_pct"] == crg["score_pct"] == 1.0
    assert crg["points_hit"] == "caller;file"
    assert crg["seconds"] >= 0 and crg["tool_seconds"] >= 0

    [transcript] = [t for t in run.transcripts if t["arm"] == ARM_WITH]
    assert transcript["answer"].startswith("main in pkg/main.py")
    assert [c["name"] for c in transcript["tool_calls"]] == ["query_graph_tool"]


def test_a_crg_loss_is_reported_not_hidden(built_repo):
    scripts = _good_scripts()
    # The crg arm now answers wrongly.
    scripts[ARM_WITH][-1] = _response([_text("Nothing calls it.")], "end_turn", (100, 0, 0, 5))
    run = _run(built_repo, ScriptedClient(scripts))

    [comparison] = real_agent.compare(run.rows)
    assert comparison["outcome"] == "loss"
    assert comparison["score"] == "worse"
    assert comparison["score_delta"] == -1.0

    agg = real_agent.aggregate(run.rows)
    assert (agg["wins"], agg["ties"], agg["losses"]) == (0, 0, 1)

    summary = real_agent.render_summary(run.rows, model="test-model", day="2026-12-17")
    losses = summary.split("## Losses", 1)[1]
    assert "demo-greet-callers: lower score" in losses
    assert "crg won 0, tied 0 and lost 1" in summary


def test_same_score_with_more_tokens_is_a_loss(built_repo):
    scripts = _good_scripts()
    scripts[ARM_WITH][-1] = _response(
        [_text("main in pkg/main.py calls greet.")], "end_turn", (100_000, 0, 0, 5),
    )
    run = _run(built_repo, ScriptedClient(scripts))
    [comparison] = real_agent.compare(run.rows)
    assert comparison["score"] == "same"
    assert comparison["tokens"] == "more"
    assert comparison["outcome"] == "loss"
    summary = real_agent.render_summary(run.rows, model="m", day="d")
    assert "same score, more tokens" in summary


def test_a_crg_win_is_a_win(built_repo):
    run = _run(built_repo, ScriptedClient(_good_scripts()))
    [comparison] = real_agent.compare(run.rows)
    assert comparison["score"] == "same"
    assert comparison["tokens"] == "fewer"
    assert comparison["outcome"] == "win"
    assert "None in this run." in real_agent.render_summary(run.rows, model="m", day="d")


def test_hitting_the_turn_limit_counts_against_that_arm(built_repo):
    scripts = _good_scripts()
    scripts[ARM_WITH] = [
        _response([_tool_use("g", "query_graph_tool", {"pattern": "callers_of",
                                                       "target": "greet"})],
                  "tool_use", (10, 0, 0, 1)),
    ]
    run = _run(built_repo, ScriptedClient(scripts), max_turns=3)  # the file-only arm needs all 3
    crg = _row(run.rows, ARM_WITH)
    assert crg["status"] == "max_turns"
    assert crg["turns"] == 3
    assert crg["score_pct"] == 0.0
    [comparison] = real_agent.compare(run.rows)
    assert comparison["outcome"] == "loss"
    assert "[with_crg]: max_turns" in real_agent.render_summary(run.rows, model="m", day="d")


def test_a_refusal_is_scored_not_retried_on_another_model(built_repo):
    scripts = _good_scripts()
    scripts[ARM_WITHOUT] = [_response([], "refusal", (10, 0, 0, 0))]
    client = ScriptedClient(scripts)
    run = _run(built_repo, client)
    base = _row(run.rows, ARM_WITHOUT)
    assert base["status"] == "refused"
    assert base["score_pct"] == 0.0
    assert all("fallbacks" not in r and "betas" not in r for r in client.requests)


def test_effort_is_sent_only_when_asked(built_repo):
    client = ScriptedClient(_good_scripts())
    _run(built_repo, client, effort="medium")
    assert all(r["output_config"] == {"effort": "medium"} for r in client.requests)


def test_an_api_error_is_not_a_measurement(built_repo):
    scripts = _good_scripts()

    def _fail(_request):
        raise ModelCallError("RateLimitError: slow down")

    scripts[ARM_WITH] = [_fail]
    run = _run(built_repo, ScriptedClient(scripts))
    crg = _row(run.rows, ARM_WITH)
    assert crg["status"] == "error"
    assert "slow down" in crg["error"]
    assert crg["score"] == crg["score_pct"] == ""
    [comparison] = real_agent.compare(run.rows)
    assert comparison["compared"] is False
    agg = real_agent.aggregate(run.rows)
    assert agg["not_compared"] == 1 and agg["losses"] == 0
    assert agg["arms"][ARM_WITH]["measured"] == 0
    # Totals cover compared questions only, so the arm that did answer is not
    # totalled over a question the other arm never got to.
    assert agg["arms"][ARM_WITHOUT]["measured"] == 1
    assert agg["arms"][ARM_WITHOUT]["total_tokens"] == 0
    assert agg["arms"][ARM_WITHOUT]["mean_score_pct"] is None


def test_repeated_api_errors_stop_the_run(built_repo):
    def _fail(_request):
        raise ModelCallError("APIConnectionError: offline")

    client = ScriptedClient({ARM_WITHOUT: [_fail], ARM_WITH: [_fail]})
    questions = [_question(f"q{n}") for n in range(5)]
    run = _run(built_repo, client, questions)
    assert run.abort_reason and "offline" in run.abort_reason
    assert len(run.rows) == real_agent.MAX_CONSECUTIVE_ERRORS
    assert len(client.requests) == real_agent.MAX_CONSECUTIVE_ERRORS


def test_a_fatal_api_error_stops_at_once(built_repo):
    def _fail(_request):
        raise ModelCallError("AuthenticationError: bad key", fatal=True)

    client = ScriptedClient({ARM_WITHOUT: [_fail], ARM_WITH: [_fail]})
    run = _run(built_repo, client, [_question("q1"), _question("q2")])
    assert run.abort_reason and "bad key" in run.abort_reason
    assert len(client.requests) == 1


def test_arms_take_turns_going_first(built_repo):
    client = ScriptedClient(_good_scripts())
    _run(built_repo, client, [_question("q1"), _question("q2")])
    firsts = [
        client.arm_of(r) for r in client.requests
        if sum(1 for m in r["messages"] if m["role"] == "assistant") == 0
    ]
    assert firsts == [ARM_WITHOUT, ARM_WITH, ARM_WITH, ARM_WITHOUT]


def test_full_run_writes_csv_transcript_and_summary(built_repo, tmp_path, monkeypatch):
    from code_review_graph.eval import runner

    rubric = tmp_path / "rubric.yaml"
    rubric.write_text(
        "version: 1\nquestions:\n"
        "  - id: demo-greet-callers\n    repo: demo\n"
        "    question: Which function calls greet, and in which file?\n"
        "    points:\n"
        "      - {id: caller, weight: 2, any_of: [main]}\n"
        "      - {id: file, weight: 1, any_of: [pkg/main.py]}\n",
        encoding="utf-8",
    )

    def _prepare(config, **_kwargs):
        from code_review_graph.graph import GraphStore
        from code_review_graph.incremental import get_db_path

        assert config["name"] == "demo"
        return built_repo, GraphStore(get_db_path(built_repo))

    monkeypatch.setattr(runner, "load_config", lambda name: {"name": name})
    monkeypatch.setattr(runner, "prepare_graph", _prepare)
    out_dir = tmp_path / "results"

    result = real_agent.run_real_agent_eval(
        client=ScriptedClient(_good_scripts()),
        env={},  # no key needed: the fake client is passed in
        rubric_path=rubric,
        output_dir=out_dir,
        model="test-model",
        day="2026-12-17",
    )

    csv_path = out_dir / "demo_real_agent_2026-12-17.csv"
    with open(csv_path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["arm"] for r in rows] == [ARM_WITHOUT, ARM_WITH]
    assert list(rows[0]) == list(real_agent.CSV_FIELDS)
    assert rows[1]["graph_tool_calls"] == "1"

    lines = (out_dir / "demo_real_agent_2026-12-17.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["arm"] for line in lines] == [ARM_WITHOUT, ARM_WITH]

    summary = result["summary_path"].read_text(encoding="utf-8")
    assert result["summary_path"] == out_dir / "real_agent_summary_2026-12-17.md"
    assert "Model: `test-model`" in summary
    assert "## Losses" in summary
    assert result["aggregate"]["compared"] == 1

    # The reporter picks the CSV up like any other benchmark's.
    from code_review_graph.eval.reporter import generate_full_report

    assert "## Real Agent" in generate_full_report(out_dir)


def test_an_aborted_run_still_writes_what_it_has(built_repo, tmp_path, monkeypatch):
    from code_review_graph.eval import runner

    def _prepare(config, **_kwargs):
        from code_review_graph.graph import GraphStore
        from code_review_graph.incremental import get_db_path

        return built_repo, GraphStore(get_db_path(built_repo))

    def _fail(_request):
        raise ModelCallError("NotFoundError: no such model", fatal=True)

    rubric = tmp_path / "rubric.yaml"
    rubric.write_text(
        "version: 1\nquestions:\n"
        "  - {id: q1, repo: demo, question: 'Who calls it', points: [{id: p, any_of: [main]}]}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runner, "load_config", lambda name: {"name": name})
    monkeypatch.setattr(runner, "prepare_graph", _prepare)

    with pytest.raises(RealAgentEvalError, match="no such model"):
        real_agent.run_real_agent_eval(
            client=ScriptedClient({ARM_WITHOUT: [_fail], ARM_WITH: [_fail]}),
            rubric_path=rubric,
            output_dir=tmp_path / "out",
            day="2026-12-17",
        )
    assert (tmp_path / "out" / "demo_real_agent_2026-12-17.csv").is_file()
    assert (tmp_path / "out" / "real_agent_summary_2026-12-17.md").is_file()
