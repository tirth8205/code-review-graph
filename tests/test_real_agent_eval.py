"""The opt-in real-agent evaluation, driven by a fake model client.

``eval --real-agent`` asks a model the rubric's review questions twice, once
with only file tools and once with crg's MCP tools as well, and reports
tokens, cost, time and an answer score for each, losses included. It calls a
paid API, so it must never run by default or in CI, and these tests never
reach the API: every session here talks to a scripted fake client.

Added in PR #1347.
"""

from __future__ import annotations

import asyncio
import csv
import itertools
import json
import re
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


# --- Helpers ---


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
    for args in (("init", "-q"), ("config", "user.email", "test@example.com"),
                 ("config", "user.name", "Test"), ("config", "commit.gpgsign", "false"),
                 ("add", "-A"), ("commit", "-qm", "initial")):
        _git(repo, *args)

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


_USAGE = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
          "output_tokens")


def _response(content: list, stop: str, tokens: tuple[int, int, int, int]) -> dict:
    return {"content": content, "stop_reason": stop, "usage": dict(zip(_USAGE, tokens))}


Step = Callable[[dict], dict]

GOOD_ANSWER = "main() in pkg/main.py calls greet."
WRONG_ANSWER = "Nothing calls it."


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

    def of_arm(self, arm: str) -> list[dict]:
        return [r for r in self.requests if self.arm_of(r) == arm]


def _good_scripts() -> dict[str, list[dict | Step]]:
    """Both arms find the answer; the crg arm in fewer turns and tokens."""
    query = {"pattern": "callers_of", "target": "greet", "repo_root": "/elsewhere"}
    thinking = {"type": "thinking", "thinking": "", "signature": "sig"}
    return {
        ARM_WITHOUT: [
            _response([_tool_use("t1", "search_text", {"pattern": "greet("})], "tool_use",
                      (900, 0, 0, 40)),
            _response([_tool_use("t2", "read_file", {"path": "pkg/main.py"})], "tool_use",
                      (300, 0, 900, 30)),
            _response([_text(GOOD_ANSWER)], "end_turn", (200, 0, 1200, 20)),
        ],
        ARM_WITH: [
            _response([thinking, _tool_use("g1", "query_graph_tool", query)], "tool_use",
                      (800, 0, 0, 30)),
            _response([_text("main in pkg/main.py is the only caller of greet.")], "end_turn",
                      (100, 0, 800, 20)),
        ],
    }


def _fail_with(message: str, *, fatal: bool = False) -> Step:
    def _fail(_request: dict) -> dict:
        raise ModelCallError(message, fatal=fatal)

    return _fail


def _run(repo: Path, client: Any, questions: list[Question] | None = None, **kwargs):
    kwargs.setdefault("model", "test-model")
    return real_agent.run_repo(repo, questions or [_question()], client, **kwargs)


def _row(rows: list[dict], arm: str, qid: str = "demo-greet-callers") -> dict:
    [row] = [r for r in rows if r["arm"] == arm and r["question_id"] == qid]
    return row


# --- Never by default, never in CI ---


def test_not_a_default_benchmark_and_no_workflow_runs_it():
    """``eval --all`` and the weekly CI eval run the registry: it is not there."""
    from code_review_graph.eval.runner import BENCHMARK_REGISTRY

    assert "real_agent" not in BENCHMARK_REGISTRY
    assert all(fn.__module__ != real_agent.__name__ for fn in BENCHMARK_REGISTRY.values())
    for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        for word in ("--real-agent", "real_agent", real_agent.KEY_ENV_VAR):
            assert word not in text, path.name


@pytest.mark.parametrize(
    ("env", "problem"),
    [
        ({"CI": "1", "ANTHROPIC_API_KEY": "sk-test"}, "CI"),
        ({"GITHUB_ACTIONS": "true", "ANTHROPIC_API_KEY": "sk-test"}, "CI"),
        ({"ANTHROPIC_API_KEY": "  "}, "ANTHROPIC_API_KEY"),
    ],
)
def test_opt_in_refuses_in_ci_or_without_a_key(env, problem):
    with pytest.raises(RealAgentEvalError, match=problem):
        real_agent.check_opt_in(env)
    assert real_agent.check_opt_in({"ANTHROPIC_API_KEY": " sk-test ", "CI": "false"}) == "sk-test"


def test_without_a_client_the_gate_runs_before_anything_is_cloned(monkeypatch):
    from code_review_graph.eval import runner

    def _never(*_args, **_kwargs):
        raise AssertionError("nothing may be cloned or built before the opt-in check")

    monkeypatch.setattr(runner, "load_config", _never)
    monkeypatch.setattr(runner, "clone_or_update", _never)
    monkeypatch.setattr(runner, "build_graph", _never)
    with pytest.raises(RealAgentEvalError, match="ANTHROPIC_API_KEY"):
        real_agent.run_real_agent_eval(repos=["flask"], env={})
    with pytest.raises(RealAgentEvalError, match="CI"):
        real_agent.run_real_agent_eval(repos=["flask"], env={"CI": "true"})


# --- The CLI ---


def _cli(monkeypatch, capsys, *argv: str, env: dict[str, str] | None = None):
    from code_review_graph import cli
    from code_review_graph.eval import runner

    monkeypatch.setattr(runner, "clone_or_update", lambda *a, **k: pytest.fail("cloned"))
    monkeypatch.setattr(runner, "build_graph", lambda *a, **k: pytest.fail("built a graph"))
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


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (("--repo", "flask", "--max-turns", "4"),
         ("Model: claude-sonnet-5-5", "Sessions: 4", "at most 16", "nothing was cloned")),
        (("--model", "claude-opus-5-5", "--question", "flask-handle-exception"),
         ("Model: claude-opus-5-5", "Sessions: 2")),
    ],
)
def test_cli_dry_run_needs_no_key_and_sends_nothing(monkeypatch, capsys, argv, expected):
    code, out, _err = _cli(monkeypatch, capsys, "eval", "--real-agent", "--dry-run", *argv)
    assert code == 0
    for text in expected:
        assert text in out


_CI_KEY = {"CI": "true", "ANTHROPIC_API_KEY": "sk-test"}


@pytest.mark.parametrize(
    ("argv", "message", "env"),
    [
        (("eval", "--real-agent", "--repo", "flask"), "ANTHROPIC_API_KEY", {}),
        (("eval", "--real-agent", "--repo", "flask"), "CI", _CI_KEY),
        (("eval", "--model", "x", "--all"), "--model only works with --real-agent", {}),
        (("eval", "--dry-run", "--all"), "--dry-run only works with --real-agent", {}),
        (("eval", "--real-agent", "--all"), "--real-agent runs on its own", {}),
        (("eval", "--real-agent", "--benchmark", "impact_accuracy"), "runs on its own", {}),
        (("eval", "--real-agent", "--dry-run", "--repo", "nope"), "no rubric questions", {}),
        (("eval", "--real-agent", "--dry-run", "--question", "nope"), "unknown question", {}),
        (("eval", "--real-agent", "--dry-run", "--max-turns", "0"), "--max-turns", {}),
    ],
)
def test_cli_refuses_and_rejects_mistakes_in_one_line(monkeypatch, capsys, argv, message, env):
    code, _out, err = _cli(monkeypatch, capsys, *argv, env=env)
    assert code == 1
    assert err.startswith("Error: ") and message in err
    assert "Traceback" not in err


# --- The real client wrapper, against a stand-in SDK module ---


def _fake_sdk(behaviour: Callable[[dict], Any]) -> types.ModuleType:
    sdk = types.ModuleType("anthropic")

    class APIStatusError(Exception):
        pass

    for name in ("AuthenticationError", "PermissionDeniedError", "NotFoundError",
                 "RateLimitError", "BadRequestError"):
        setattr(sdk, name, type(name, (APIStatusError,), {}))
    sdk.APIStatusError = APIStatusError
    sdk.APIConnectionError = type("APIConnectionError", (Exception,), {})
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


@pytest.mark.parametrize(
    ("error", "fatal"),
    [(None, None), ("AuthenticationError", True), ("NotFoundError", True),
     ("RateLimitError", False), ("APIConnectionError", False)],
)
def test_real_client_passes_the_request_and_maps_sdk_errors(monkeypatch, error, fatal):
    sent: dict = {}

    def _call(kwargs):
        sent.update(kwargs)
        if error:
            raise getattr(sdk, error)("nope")
        return "response"

    sdk = _fake_sdk(_call)
    monkeypatch.setitem(sys.modules, "anthropic", sdk)
    client = real_agent.AnthropicModelClient("sk-test")
    assert sdk.seen["client"]["api_key"] == "sk-test"
    request = {"model": "m", "max_tokens": 10, "messages": [], "tools": [], "system": "s"}
    if error is None:
        assert client.create(request) == "response" and sent == request
        return
    with pytest.raises(ModelCallError) as caught:
        client.create(request)
    assert caught.value.fatal is fatal and error in str(caught.value)


def test_missing_sdk_is_a_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(RealAgentEvalError, match="pip install anthropic"):
        real_agent.AnthropicModelClient("sk-test")


# --- Rubric and scoring ---


def test_checked_in_rubric_is_valid_ships_in_the_package_and_covers_every_repo():
    assert real_agent.RUBRIC_PATH.is_relative_to(Path(real_agent.__file__).parent)
    questions = real_agent.load_rubric()
    configs = {p.stem for p in (ROOT / "code_review_graph" / "eval" / "configs").glob("*.yaml")}
    repos = {q.repo for q in questions}
    assert repos == configs
    for repo in repos:
        assert sum(1 for q in questions if q.repo == repo) >= 2, repo


def test_rubric_patterns_match_code_not_plain_english():
    """A pattern for ``get`` or ``reset`` must not score an answer that only
    uses those words in a sentence."""
    prose = (
        "To get the head of the pool, reset and init the options, then watch, "
        "put, post, patch or delete it."
    )
    for question in real_agent.load_rubric():
        for point in question.points:
            for pattern in point.patterns:
                assert not pattern.search(prose), (question.id, point.id, pattern.pattern)
    [httpx] = [q for q in real_agent.load_rubric() if q.id == "httpx-request-callers"]
    code = "Client.get, `head`, options() and def delete(self) call self.request."
    assert real_agent.score_answer(code, httpx.points).points_hit == ["get", "delete", "head",
                                                                      "options"]
    # Short forms of a list of methods are code too: a leading dot, or a slash list.
    all_seven = ["get", "post", "put", "patch", "delete", "head", "options"]
    for answer in (
        "They are `Client.get`, `.post`, `.put`, `.patch`, `.delete`, `.head` and `.options`.",
        "Client.get, .post, .put, .patch, .delete, .head and .options call it.",
        "Client.get/post/put/patch/delete/head/options in httpx/_client.py call it.",
    ):
        assert real_agent.score_answer(answer, httpx.points).points_hit == all_seven, answer
    # A dotted name with no brackets is code too.
    [gin] = [q for q in real_agent.load_rubric() if q.id == "gin-serve-http"]
    for answer in ("It calls Context.reset.", "It calls c.reset.", "It calls `c.reset`."):
        assert "reset" in real_agent.score_answer(answer, gin.points).points_hit, answer
    assert real_agent.score_answer("It calls reset.", gin.points).points_hit == []


def _rubric(*question_lines: str) -> str:
    return "version: 1\nquestions:\n" + "".join(f"  - {line}\n" for line in question_lines)


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("version: 2\nquestions: []\n", "version: 1"),
        ("version: 1\nquestions: []\n", "non-empty"),
        (_rubric("{id: a, repo: r, question: q, points: []}"), "at least one point"),
        (_rubric("{id: a, repo: r, question: q, points: [{id: p}]}"), "any_of or patterns"),
        (_rubric("{id: a, repo: r, question: q, points: [{id: p, weight: 0, any_of: [x]}]}"),
         "above 0"),
        (_rubric("{id: a, repo: r, question: q, points: [{id: p, patterns: ['(']}]}"),
         "bad pattern"),
        (_rubric("{id: a, repo: r, question: q, points: [{id: p, any_of: [x]}]}",
                 "{id: a, repo: r, question: q, points: [{id: p, any_of: [x]}]}"),
         "duplicate question id"),
        (_rubric("{id: a, question: q, points: [{id: p, any_of: [x]}]}"), "needs repo"),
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
        RubricPoint("verb", 1.0, (), (re.compile(r"\bhead\(", re.I),)),
    )
    # Case does not matter, Windows separators read as "/", and a pattern
    # with word boundaries does not match inside a longer word.
    scored = real_agent.score_answer(r"FULL_DISPATCH_REQUEST in src\flask\app.py: header()",
                                     points)
    assert (scored.score, scored.max_score, scored.points_hit) == (3.0, 4.0, ["caller", "file"])
    assert real_agent.score_answer("", points).score == 0.0


def test_rubric_text_with_a_capital_must_match_its_case():
    """Written in lower case, ``EventEmitter`` does not look like code and so
    costs no name; it must not score either, or an answer could list every
    name that way for free (PR #1347)."""
    [fastapi] = [q for q in real_agent.load_rubric() if q.id == "fastapi-get-dependant-callers"]
    hits = real_agent.score_answer("APIRoute and APIWebSocketRoute", fastapi.points).points_hit
    assert hits == ["api-route", "websocket-route"]
    assert real_agent.score_answer("apiroute and apiwebsocketroute", fastapi.points).points_hit \
        == []
    [gin] = [q for q in real_agent.load_rubric() if q.id == "gin-context-next-callers"]
    names = "handleHTTPRequest serveError LoggerWithConfig CustomRecoveryWithWriter ErrorLoggerT"
    assert len(real_agent.score_answer(names, gin.points).points_hit) == 5
    assert real_agent.score_answer(names.lower(), gin.points).points_hit == []
    # Text with no capital still matches in any case.
    point = RubricPoint("caller", 1.0, ("full_dispatch_request",), ())
    assert point.matches("FULL_DISPATCH_REQUEST")


def test_only_the_first_words_are_scored():
    points = (RubricPoint("caller", 1.0, ("full_dispatch_request",), ()),)
    limit = real_agent.MAX_ANSWER_WORDS
    padded = "word " * limit + "full_dispatch_request"
    scored = real_agent.score_answer(padded, points)
    assert scored.score == 0.0 and scored.words == limit + 1
    assert real_agent.score_answer("word " * (limit - 1) + "full_dispatch_request",
                                   points).score == 1.0


def test_extra_names_cost_and_given_names_do_not():
    points = (
        RubricPoint("caller", 1.0, ("full_dispatch_request",), ()),
        RubricPoint("entry", 1.0, ("wsgi_app",), ()),
    )
    allowed = real_agent.NAMES_PER_POINT * len(points) + real_agent.NAMES_SLACK
    question = "Which method in src/flask/app.py calls Flask.dispatch_request?"
    # The question's own names and tool names are free.
    lean = ("full_dispatch_request calls dispatch_request in app.py; wsgi_app calls "
            "that. query_graph_tool and search_text found it.")
    scored = real_agent.score_answer(lean, points, question)
    assert (scored.score, scored.names, scored.names_allowed) == (2.0, 2, allowed)
    # Twice the allowance in names halves the score.
    extra = " ".join(f"`other_{n}`" for n in range(2 * allowed - 2))
    padded = real_agent.score_answer(f"{lean} {extra}", points, question)
    assert padded.names == 2 * allowed
    assert padded.score == 1.0


def test_short_method_lists_cost_as_many_names_as_long_ones():
    """However a list of methods is written, each method costs one name, so a
    short spelling cannot escape the cost of a long list (PR #1347)."""
    [httpx] = [q for q in real_agent.load_rubric() if q.id == "httpx-request-callers"]
    methods = [
        "get", "post", "put", "patch", "delete", "head", "options", "send", "stream",
        "build_request", "close", "_send_handling_auth", "_send_handling_redirects",
        "_send_single_request", "_build_redirect_request", "_redirect_method",
        "_redirect_url", "_redirect_headers", "_redirect_stream", "_merge_url",
        "_merge_cookies", "_merge_headers", "_merge_queryparams", "_transport_for_url",
        "_init_transport", "_init_proxy_transport", "_set_timeout", "__enter__", "__exit__",
    ]
    rest = methods[1:]
    forms = (
        ", ".join(f"Client.{m}" for m in methods),
        "Client.get, " + ", ".join(f".{m}" for m in rest),
        "Client.get\n" + "\n".join(f"- .{m}" for m in rest),
        "Client.get " + " ".join(f"(.{m})" for m in rest),
        "Client.get\u00a0" + "\u00a0".join(f".{m}" for m in rest),
        ", ".join(f"{m}()" for m in methods),
        " ".join(f"self.{m}(url)" for m in methods),
        ", ".join(f"`{m}`" for m in methods),
        " ".join(f"`{m}" for m in methods),
        ", ".join(f"def {m}" for m in methods),
        ", ".join(f"`def {m}`" for m in methods),
        ", ".join(f"`async def {m}`" for m in methods),
        "```python\n" + "\n".join(f"def {m}(self):" for m in methods) + "\n```",
        "Client." + "/".join(methods),
        "self." + "/".join(methods),
        "httpx.Client." + "/".join(methods),
        "httpx/Client." + "/".join(methods),
        "(Client." + "/".join(methods) + ").",
        "`Client." + "/".join(methods) + "`",
        "/".join(f"Client.{m}" for m in methods),
        "Client.get/" + "/".join(f"self.{m}" for m in rest),
        "`" + "/".join(f"Client.{m}" for m in methods) + "`",
        "`" + "|".join(f"Client.{m}" for m in methods) + "`",
        "`" + "+".join(f"Client.{m}" for m in methods) + "`",
        "|".join(f"Client.{m}" for m in methods),
        "`" + ", ".join(f"Client.{m}" for m in methods) + "`",
        "`Client.get, " + ", ".join(f".{m}" for m in rest) + "`",
        "`Client.get`" + "".join(f",`.{m}`" for m in rest),
        ", ".join(f"x.def {m}" for m in methods),
        ", ".join(f"Client.def {m}" for m in methods),
        " ".join(f"self.def {m}" for m in methods),
    )
    scores = [
        real_agent.score_answer(f"{form} call it.", httpx.points, httpx.question)
        for form in forms
    ]
    assert [(s.names, len(s.points_hit)) for s in scores] == [(29, 7)] * len(forms)
    assert len({s.score for s in scores}) == 1
    # A method still counts when it is not the last part of a dotted name.
    tail = ", ".join(f"Client.{m}.zz" for m in methods)
    scored = real_agent.score_answer(tail, httpx.points, httpx.question)
    assert (scored.names, len(scored.points_hit)) == (30, 7)
    # Packing every method into one file name or path hides none of them: each
    # costs a name, and the file name one more.
    for packed in (
        "Client." + ".self.".join(methods) + ".py",
        "x/Client." + ".self.".join(methods) + ".py",
        "`Client." + ".Client.".join(methods) + ".ts`",
    ):
        scored = real_agent.score_answer(f"{packed} call it.", httpx.points, httpx.question)
        assert (scored.names, len(scored.points_hit)) == (30, 7), packed
    # Each part of a dotted name counts, and so does a name before a slash list.
    assert real_agent.code_names("Client.get/post in httpx/_client.py") == {
        "client", "get", "post", "httpx/_client.py",
    }
    assert real_agent.code_names("AsyncClient/Client.get/post") == {
        "asyncclient", "client", "get", "post",
    }
    # A path or a file name is one name; "and/or" is not code, and nor is an
    # argument in backticks.
    assert real_agent.code_names(
        r"src/flask/app.py, src\flask\cli.py, app.py and/or `Client.request(url)`"
    ) == {"src/flask/app.py", "src/flask/cli.py", "app.py", "client", "request"}
    # A folder that looks like code, or a part of a file name past the first,
    # is a name packed into the path.
    assert real_agent.code_names("x/get_url/send_all/a.py and Client.get.py") == {
        "x/get_url/send_all/a.py", "get_url", "send_all", "client.get.py", "get",
    }
    assert real_agent.code_names("src/flask/app.py, config/.eslintrc.js, __init__.py") == {
        "src/flask/app.py", "config/.eslintrc.js", "__init__.py",
    }


def test_code_names_skip_prose():
    names = real_agent.code_names(
        "The Client.get() method, e.g. in src/app.py, calls `send` and handleHTTPRequest "
        "or EventEmitter or APIRoute; reset(w) runs. Plain words, URLs and IDs are not "
        "names, nor is the class that calls it, nor `the` or `self`."
    )
    assert names == {"client", "get", "src/app.py", "send", "handlehttprequest",
                     "eventemitter", "apiroute", "reset"}


def test_nothing_glued_to_a_name_hides_it():
    """A digit or a letter outside A-Z in front of a name still leaves a name
    the rubric can match, so it must still count (PR #1347)."""
    [fastapi] = [q for q in real_agent.load_rubric() if q.id == "fastapi-get-dependant-callers"]
    for prefix in ("1", "\u00e9"):
        answer = " ".join(
            prefix + name for name in ("get_parameterless_sub_dependant", "solve_dependencies",
                                       "APIWebSocketRoute")
        )
        scored = real_agent.score_answer(answer, fastapi.points, fastapi.question)
        assert (scored.names, len(scored.points_hit)) == (3, 3), prefix
    # Numbers, versions and sizes are still not names.
    assert real_agent.code_names("Python 3.11, v2.4.0, 10MB, 0.5s, 1_000, e.g. 2xx") == set()


def test_only_real_tool_names_are_free():
    """crg's tool names and the file tools cost nothing, but ``_tool`` on the
    end of any name does not make it free (PR #1347)."""
    [flask] = [q for q in real_agent.load_rubric() if q.id == "flask-dispatch-request-callers"]
    scored = real_agent.score_answer(
        "full_dispatch_request_tool and wsgi_app_tool, by query_graph_tool and search_text.",
        flask.points, flask.question,
    )
    assert (scored.names, scored.points_hit) == (2, ["direct-caller", "wsgi-entry"])


def test_free_tool_names_are_the_servers_tools():
    from code_review_graph import main

    registered = {tool.name for tool in asyncio.run(main.mcp.list_tools())}
    assert real_agent.GRAPH_TOOL_NAMES == registered


def test_session_cost_uses_the_price_of_each_token_kind():
    result = real_agent.SessionResult(
        input_tokens=1_000_000, cache_creation_input_tokens=1_000_000,
        cache_read_input_tokens=1_000_000, output_tokens=1_000_000,
    )
    assert real_agent.session_cost("claude-sonnet-5-5", result) == 2.00 + 2.50 + 0.10 + 10.00
    assert real_agent.session_cost("claude-opus-5-5", result) == 4.00 + 5.00 + 0.20 + 20.00
    assert real_agent.session_cost("no-such-model", result) is None


def test_select_questions_filters_and_rejects_unknown_names():
    questions = real_agent.load_rubric()
    picked = real_agent.select_questions(questions, ["flask"], None)
    assert picked and all(q.repo == "flask" for q in picked)
    one = real_agent.select_questions(questions, None, ["flask-handle-exception"])
    assert [q.id for q in one] == ["flask-handle-exception"]
    with pytest.raises(RealAgentEvalError, match="both"):
        real_agent.select_questions(questions, ["httpx"], ["flask-handle-exception"])


# --- File tools (both arms) ---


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
    assert files.search_text("def ", "pkg").count("\n") == 1
    assert files.search_text("GREET", ignore_case=False) == "No matches."
    assert "pkg/helper.py:1: def greet(name):" in files.search_text("GREET")


def test_search_text_matches_plain_text_never_a_regex(tmp_path):
    """The model writes the pattern, and Python's regex engine has no time
    limit, so search_text never runs it as a regular expression (PR #1347)."""
    (tmp_path / "slow.py").write_text(
        "a" * 5_000 + "b\n" + "rx = '(a+)+$'\n", encoding="utf-8",
    )
    files = RepoFiles(tmp_path)
    # As a regex this would take exponential time on the first line; as text
    # it only finds the line that holds it.
    assert files.search_text("(a+)+$").splitlines() == ["slow.py:2: rx = '(a+)+$'"]
    assert files.search_text(r"def \w+\(") == "No matches."
    # Only the first SEARCH_MAX_LINE_CHARS characters of a line are searched.
    assert files.search_text("ab") == "No matches."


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


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("read_file", {"path": ".GIT/config"}),
        ("list_files", {"path": ".Git"}),
        ("search_text", {"pattern": "core", "path": ".GIT"}),
        ("read_file", {"path": ".Code-Review-Graph/graph.db"}),
        ("search_text", {"pattern": "x", "path": "pkg/../.CODE-REVIEW-GRAPH"}),
    ],
)
def test_file_tools_skip_git_and_the_graph_in_any_case(built_repo, name, args):
    """macOS and Windows open .GIT as .git, so the skipped folders are
    matched whatever their case (PR #1347)."""
    with pytest.raises(ToolInputError, match="not part of the source tree"):
        RepoFiles(built_repo).call(name, args)


def test_file_tools_skip_links_into_git_and_the_graph(built_repo):
    """A link inside the tree that leads into .git or the graph folder is not
    read, listed or searched, so the without-crg arm cannot read the graph
    (PR #1347)."""
    (built_repo / ".git" / "marker").write_text("TOKEN_GIT\n", encoding="utf-8")
    (built_repo / ".code-review-graph" / "marker").write_text("TOKEN_CRG\n", encoding="utf-8")
    links = {
        "git.txt": "../.git/marker",
        "crg.txt": "../.code-review-graph/marker",
        "git_case.txt": "../.GIT/marker",  # dangling where case matters
        "gitdir": "../.git",
    }
    try:
        for link, target in links.items():
            (built_repo / "pkg" / link).symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    files = RepoFiles(built_repo)

    assert files.search_text("TOKEN_") == "No matches."
    assert files.search_text("TOKEN_", "pkg") == "No matches."
    assert files.list_files("pkg").splitlines() == ["pkg/helper.py", "pkg/main.py"]
    for path in ("pkg/git.txt", "pkg/crg.txt", "pkg/gitdir/marker"):
        with pytest.raises(ToolInputError):
            files.read_file(path)


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("read_file", {"path": "pkg/loop_a"}),
        ("list_files", {"path": "pkg/loop_a"}),
        ("search_text", {"pattern": "x", "path": "pkg/loop_a"}),
    ],
)
def test_file_tools_refuse_a_link_loop(built_repo, name, args):
    """Python 3.11 and 3.12 raise RuntimeError, not OSError, on a link loop.
    It must be a tool error, not a crash that loses the run (PR #1347)."""
    try:
        (built_repo / "pkg" / "loop_a").symlink_to("loop_b")
        (built_repo / "pkg" / "loop_b").symlink_to("loop_a")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    files = RepoFiles(built_repo)
    with pytest.raises(ToolInputError):
        files.call(name, args)
    assert files.list_files("pkg").splitlines() == ["pkg/helper.py", "pkg/main.py"]


def test_long_files_are_read_in_pages_and_huge_ones_not_at_all(tmp_path, monkeypatch):
    (tmp_path / "big.py").write_text(
        "".join(f"x{n} = {n}\n" for n in range(1, 1001)), encoding="utf-8",
    )
    page = RepoFiles(tmp_path).read_file("big.py")
    assert page.startswith(f"big.py (lines 1-{real_agent.READ_FILE_MAX_LINES} of 1000)")
    assert f"start_line={real_agent.READ_FILE_MAX_LINES + 1}" in page

    monkeypatch.setattr(real_agent, "MAX_FILE_BYTES", 100)
    with pytest.raises(ToolInputError, match="read_file opens files up to 100"):
        RepoFiles(tmp_path).read_file("big.py")


@pytest.mark.parametrize(
    ("name", "args", "problem"),
    [
        ("read_file", {}, "path"),
        ("read_file", {"path": "pkg/main.py", "start_line": "1"}, "whole number"),
        ("read_file", {"path": "pkg/main.py", "start_line": 99}, "between 1 and 5"),
        ("search_text", {"pattern": "("}, None),
        ("search_text", {"pattern": "(a+)+$"}, None),
        ("search_text", {"pattern": "a" * 2_000}, None),
        ("search_text", {"pattern": "(", "regex": True}, "plain text only"),
        ("search_text", {"pattern": "x", "ignore_case": "yes"}, "true or false"),
        ("search_text", {"pattern": ""}, "empty"),
        ("list_files", {"path": "nope"}, "does not exist"),
        ("read_file", {"path": "pkg/\x00main.py"}, "bad path"),
        # The file tools stay inside the source tree.
        ("read_file", {"path": "../outside.txt"}, "outside the repository"),
        ("read_file", {"path": "/etc/hosts"}, "outside the repository"),
        ("read_file", {"path": ".git/config"}, "not part of the source tree"),
        ("search_text", {"pattern": "x", "path": ".code-review-graph"}, "not part of"),
        ("read_file", ["not", "an", "object"], "must be an object"),
        ("no_such_tool", {}, "unknown tool"),
    ],
)
def test_bad_tool_input_is_an_error_result_not_a_crash(built_repo, name, args, problem):
    toolbox = Toolbox(RepoFiles(built_repo), None)
    text, is_error, is_graph = asyncio.run(toolbox.call(name, args))
    assert is_graph is False
    if problem is None:  # a "(" or "(a+)+$" is plain text, so a fine search
        assert is_error is False
    else:
        assert is_error is True
        assert problem in text


def test_tool_results_are_capped_the_same_for_both_arms(monkeypatch):
    monkeypatch.setattr(real_agent, "MAX_TOOL_RESULT_CHARS", 10)
    assert real_agent._clip("x" * 25) == "x" * 10 + "\n[cut: 15 more characters]"
    assert real_agent._clip("short") == "short"


# --- crg's tools, through a real in-memory MCP client ---


def test_crg_arm_gets_every_read_only_tool_and_nothing_that_writes(built_repo):
    from fastmcp import Client

    from code_review_graph.main import mcp

    async def _list():
        async with Client(mcp) as client:
            listed = await client.list_tools()
        async with real_agent.GraphTools(built_repo) as graph:
            bad = await graph.call("query_graph_tool", {"pattern": "callers_of"})
            writer = await graph.call("build_or_update_graph_tool", {})
            return listed, graph.names, graph.definitions(), bad, writer

    listed, names, definitions, bad, writer = asyncio.run(_list())
    registered = {
        wire["name"]: wire
        for wire in (t.model_dump(by_alias=True, mode="json", exclude_none=True) for t in listed)
    }
    # A renamed tool must not slip out of the exclusion list unnoticed.
    assert real_agent.EXCLUDED_GRAPH_TOOLS <= set(registered)
    read_only = {
        name for name, wire in registered.items()
        if (wire.get("annotations") or {}).get("readOnlyHint") is True
    }
    assert names == read_only - real_agent.EXCLUDED_GRAPH_TOOLS
    for name in ("build_or_update_graph_tool", "apply_refactor_tool", "embed_graph_tool",
                 "generate_wiki_tool", "run_postprocess_tool"):
        assert name not in names
    assert writer == ("unknown tool: build_or_update_graph_tool", True)
    assert bad[1] is True  # a bad call is an error result, not a crash
    # The model sees each tool exactly as the server lists it.
    [query] = [d for d in definitions if d["name"] == "query_graph_tool"]
    assert query["description"] == registered["query_graph_tool"]["description"]
    assert query["input_schema"] == registered["query_graph_tool"]["inputSchema"]


# --- Sessions, end to end with the fake client ---


def test_both_arms_run_with_the_same_settings_and_get_tool_results(built_repo):
    client = ScriptedClient(_good_scripts())
    run = _run(built_repo, client)

    assert run.abort_reason is None
    without, with_crg = client.of_arm(ARM_WITHOUT), client.of_arm(ARM_WITH)
    assert len(without) == 3 and len(with_crg) == 2
    for request in client.requests:
        assert request["model"] == "test-model"
        assert request["max_tokens"] == real_agent.MAX_RESPONSE_TOKENS
        assert request["cache_control"] == {"type": "ephemeral"}
        # Nothing that changes how the model works between arms, and nothing
        # the current models reject.
        for key in ("tool_choice", "temperature", "top_p", "top_k", "thinking",
                    "output_config", "fallbacks", "betas"):
            assert key not in request
        assert request["messages"][0] == {"role": "user", "content": _question().question}

    without_tools = [t["name"] for t in without[0]["tools"]]
    with_tools = [t["name"] for t in with_crg[0]["tools"]]
    assert without_tools == list(real_agent.FILE_TOOL_NAMES)
    assert with_tools[:3] == list(real_agent.FILE_TOOL_NAMES)
    assert "query_graph_tool" in with_tools

    # Same system prompt, plus the server's own instructions for the crg arm,
    # which name this harness's search tool, not a client's.
    from code_review_graph.main import SERVER_INSTRUCTIONS

    assert with_crg[0]["system"].startswith(without[0]["system"])
    assert SERVER_INSTRUCTIONS.split("\n", 1)[0] in with_crg[0]["system"]
    assert SERVER_INSTRUCTIONS.split("\n", 1)[0] not in without[0]["system"]
    assert "Grep" not in with_crg[0]["system"]
    assert "use search_text (no regex)" in with_crg[0]["system"]

    # The assistant turn goes back unchanged, thinking block included, and
    # every tool result for one turn in a single user message. The crg call
    # named another repo_root; the checkout under test answered.
    last = with_crg[-1]["messages"]
    assert last[1]["content"][0]["type"] == "thinking"
    [result] = last[2]["content"]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "g1"
    assert "is_error" not in result
    assert json.loads(result["content"])["status"] == "ok"
    assert "main" in result["content"]
    [search] = without[1]["messages"][2]["content"]
    assert search["tool_use_id"] == "t1" and "pkg/main.py:5:" in search["content"]


def test_rows_add_up_tokens_cost_time_turns_tools_and_score(built_repo, monkeypatch):
    # A clock that moves on one second each time it is read.
    clock = types.SimpleNamespace(perf_counter=itertools.count(10.0).__next__)
    monkeypatch.setattr(real_agent, "time", clock)
    run = _run(built_repo, ScriptedClient(_good_scripts()), model="claude-sonnet-5-5")

    base, crg = _row(run.rows, ARM_WITHOUT), _row(run.rows, ARM_WITH)
    assert [r["arm"] for r in run.rows] == [ARM_WITHOUT, ARM_WITH]
    assert base["status"] == crg["status"] == "ok"
    assert (base["turns"], base["tool_calls"], base["graph_tool_calls"]) == (3, 2, 0)
    assert (crg["turns"], crg["tool_calls"], crg["graph_tool_calls"]) == (2, 1, 1)
    assert (base["input_tokens"], base["cache_read_input_tokens"]) == (1400, 2100)
    assert base["output_tokens"] == 90
    assert base["total_tokens"] == 1400 + 2100 + 90
    assert crg["total_tokens"] == 900 + 800 + 50
    # Each kind of token at its own price, not a plain sum.
    assert base["cost_usd"] == pytest.approx((1400 * 2.00 + 2100 * 0.10 + 90 * 10.00) / 1e6)
    assert crg["cost_usd"] == pytest.approx((900 * 2.00 + 800 * 0.10 + 50 * 10.00) / 1e6)
    assert base["score"] == crg["score"] == 3.0
    assert base["score_pct"] == crg["score_pct"] == 1.0
    assert crg["points_hit"] == "caller;file"
    assert crg["answer_words"] == 9 and crg["names"] == 1
    # Read at the start and end of the session and of each tool call.
    assert (base["seconds"], base["tool_seconds"]) == (5.0, 2.0)
    assert (crg["seconds"], crg["tool_seconds"]) == (3.0, 1.0)

    [transcript] = [t for t in run.transcripts if t["arm"] == ARM_WITH]
    assert transcript["answer"].startswith("main in pkg/main.py")
    assert [c["name"] for c in transcript["tool_calls"]] == ["query_graph_tool"]


@pytest.mark.parametrize(
    ("base_answer", "crg_answer", "crg_tokens", "outcome", "score"),
    [
        (GOOD_ANSWER, WRONG_ANSWER, (100, 0, 0, 5), "loss", "worse"),
        # Same score with far more tokens is a tie: tokens and cost are shown
        # beside the outcome, not folded into it.
        (GOOD_ANSWER, GOOD_ANSWER, (100_000, 0, 0, 5), "tie", "same"),
        (WRONG_ANSWER, GOOD_ANSWER, (100, 0, 0, 5), "win", "better"),
    ],
)
def test_outcome_is_judged_on_the_score_alone(
    built_repo, base_answer, crg_answer, crg_tokens, outcome, score,
):
    scripts = _good_scripts()
    scripts[ARM_WITHOUT][-1] = _response([_text(base_answer)], "end_turn", (200, 0, 1200, 20))
    scripts[ARM_WITH][-1] = _response([_text(crg_answer)], "end_turn", crg_tokens)
    run = _run(built_repo, ScriptedClient(scripts), model="claude-sonnet-5-5")

    [comparison] = real_agent.compare(run.rows)
    assert (comparison["outcome"], comparison["score"]) == (outcome, score)
    if outcome == "tie":
        assert comparison["tokens"] == comparison["cost"] == "more"
    agg = real_agent.aggregate(run.rows)
    assert agg[{"win": "wins", "tie": "ties", "loss": "losses"}[outcome]] == 1

    summary = real_agent.render_summary(run.rows, model="claude-sonnet-5-5", day="2026-12-17")
    losses = summary.split("## Losses", 1)[1]
    if outcome == "loss":
        assert "demo-greet-callers: lower score" in losses
    else:
        assert "None in this run." in losses
    assert "cache reads $0.10" in summary
    assert f"| {comparison['outcome']} |" in summary


def test_hitting_the_turn_limit_counts_against_that_arm_and_runs_no_more_tools(built_repo):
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
    # The last turn's tool call is never run: no turn is left to read it.
    assert crg["tool_calls"] == 2
    assert crg["score_pct"] == 0.0
    [comparison] = real_agent.compare(run.rows)
    assert comparison["outcome"] == "loss"
    assert "[with_crg]: max_turns" in real_agent.render_summary(run.rows, model="m", day="d")


def test_refusals_are_scored_effort_is_sent_and_arms_take_turns(built_repo):
    scripts = _good_scripts()
    scripts[ARM_WITHOUT] = [_response([], "refusal", (10, 0, 0, 0))]
    client = ScriptedClient(scripts)
    run = _run(built_repo, client, [_question("q1"), _question("q2")], effort="medium")
    base = _row(run.rows, ARM_WITHOUT, "q1")
    assert (base["status"], base["score_pct"]) == ("refused", 0.0)
    assert all(r["output_config"] == {"effort": "medium"} for r in client.requests)
    # Neither arm always meets a warm cache or a quieter API.
    firsts = [
        client.arm_of(r) for r in client.requests
        if sum(1 for m in r["messages"] if m["role"] == "assistant") == 0
    ]
    assert firsts == [ARM_WITHOUT, ARM_WITH, ARM_WITH, ARM_WITHOUT]


def test_an_api_error_is_not_a_measurement(built_repo):
    scripts = _good_scripts()
    scripts[ARM_WITH] = [_fail_with("RateLimitError: slow down")]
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


@pytest.mark.parametrize(
    ("step", "requests"),
    [
        (_fail_with("APIConnectionError: offline"), real_agent.MAX_CONSECUTIVE_ERRORS),
        (_fail_with("AuthenticationError: bad key", fatal=True), 1),
    ],
)
def test_api_errors_stop_the_run(built_repo, step, requests):
    client = ScriptedClient({ARM_WITHOUT: [step], ARM_WITH: [step]})
    run = _run(built_repo, client, [_question(f"q{n}") for n in range(5)])
    assert run.abort_reason and "stopped" in run.abort_reason
    assert len(client.requests) == len(run.rows) == requests


@pytest.fixture()
def demo_eval(built_repo, tmp_path, monkeypatch):
    """run_real_agent_eval over the demo repo, with a one-question rubric."""
    from code_review_graph.eval import runner
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import get_db_path

    rubric = tmp_path / "rubric.yaml"
    rubric.write_text(
        _rubric(
            "{id: demo-greet-callers, repo: demo, "
            "question: 'Which function calls greet, and in which file?', points: "
            "[{id: caller, weight: 2, any_of: [main]}, {id: file, any_of: [pkg/main.py]}]}"
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(runner, "load_config", lambda name: {"name": name})
    monkeypatch.setattr(runner, "clone_or_update", lambda _config: built_repo)
    monkeypatch.setattr(
        runner, "build_graph", lambda repo_path, **_kwargs: GraphStore(get_db_path(repo_path)),
    )
    out_dir = tmp_path / "results"

    def _eval(client: ScriptedClient, **kwargs):
        return real_agent.run_real_agent_eval(
            client=client, env={}, rubric_path=rubric, output_dir=out_dir,
            model="test-model", day="2026-12-17", **kwargs,
        )

    return _eval, out_dir


def test_full_run_writes_csv_transcript_and_summary(demo_eval):
    run_eval, out_dir = demo_eval
    result = run_eval(ScriptedClient(_good_scripts()))

    with open(out_dir / "demo_real_agent_2026-12-17.csv", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["arm"] for r in rows] == [ARM_WITHOUT, ARM_WITH]
    assert list(rows[0]) == list(real_agent.CSV_FIELDS)
    assert rows[1]["graph_tool_calls"] == "1"
    assert rows[1]["cost_usd"] == ""  # no price is known for test-model

    lines = (out_dir / "demo_real_agent_2026-12-17.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["arm"] for line in lines] == [ARM_WITHOUT, ARM_WITH]

    assert result["summary_path"] == out_dir / "real_agent_summary_2026-12-17.md"
    summary = result["summary_path"].read_text(encoding="utf-8")
    assert "Model: `test-model`" in summary
    assert "No list price is known for `test-model`" in summary
    assert "## Losses" in summary
    # The graph build is a cost only the crg arm has, so it is reported.
    assert set(result["build_seconds"]) == {"demo"}
    assert "## Graph build" in summary and "- demo: " in summary
    assert result["aggregate"]["compared"] == 1

    # The reporter picks the CSV up like any other benchmark's.
    from code_review_graph.eval.reporter import generate_full_report

    assert "## Real Agent" in generate_full_report(out_dir)


def test_build_time_leaves_out_the_clone(demo_eval, monkeypatch):
    """Both arms need the checkout, so a slow clone is not charged to crg."""
    from code_review_graph.eval import runner

    run_eval, _ = demo_eval
    now = [0.0]
    monkeypatch.setattr(real_agent, "time", types.SimpleNamespace(perf_counter=lambda: now[0]))
    clone, build = runner.clone_or_update, runner.build_graph

    def _clone(config):
        now[0] += 1000.0
        return clone(config)

    def _build(repo_path, **kwargs):
        now[0] += 2.0
        return build(repo_path, **kwargs)

    monkeypatch.setattr(runner, "clone_or_update", _clone)
    monkeypatch.setattr(runner, "build_graph", _build)
    result = run_eval(ScriptedClient(_good_scripts()))
    assert result["build_seconds"] == {"demo": 2.0}
    assert "- demo: 2.0 seconds" in result["summary_path"].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("embed", "searched_with"),
    [(True, ("voyage", "voyage-code-3")), (False, ("local", None))],
)
def test_crg_searches_use_the_embedding_provider_of_the_build(
    demo_eval, monkeypatch, embed, searched_with,
):
    """Vectors are stored under their provider and model. A search under any
    other name finds none, so the crg arm must search under the same ones."""
    from code_review_graph import main

    seen = []

    def _search(**kwargs):
        seen.append((kwargs["provider"], kwargs["model"]))
        return {"status": "ok", "results": []}

    monkeypatch.setattr(main, "semantic_search_nodes", _search)
    scripts = _good_scripts()
    search = _tool_use("g1", "semantic_search_nodes_tool", {"query": "greet", "provider": "local"})
    scripts[ARM_WITH][0] = _response([search], "tool_use", (800, 0, 0, 30))
    run_eval, _ = demo_eval
    run_eval(ScriptedClient(scripts), embed=embed, embedding_provider="voyage",
             embedding_model="voyage-code-3")
    assert seen == [searched_with]


def test_a_local_embed_model_the_crg_tools_cannot_use_is_refused(demo_eval, monkeypatch):
    """MCP tools only use the local model CRG_EMBEDDING_MODEL names, so the
    crg arm could not search the vectors such a run builds."""
    from code_review_graph.eval import runner

    monkeypatch.delenv("CRG_EMBEDDING_MODEL", raising=False)
    monkeypatch.setattr(runner, "clone_or_update", lambda *a, **k: pytest.fail("cloned"))
    run_eval, _ = demo_eval
    with pytest.raises(RealAgentEvalError, match="CRG_EMBEDDING_MODEL"):
        run_eval(ScriptedClient({}), embed=True, embedding_provider="local",
                 embedding_model="someone/other-model")


def test_an_aborted_run_still_writes_what_it_has(demo_eval):
    run_eval, out_dir = demo_eval
    fail = _fail_with("NotFoundError: no such model", fatal=True)
    with pytest.raises(RealAgentEvalError, match="no such model"):
        run_eval(ScriptedClient({ARM_WITHOUT: [fail], ARM_WITH: [fail]}))
    assert (out_dir / "demo_real_agent_2026-12-17.csv").is_file()
    assert (out_dir / "real_agent_summary_2026-12-17.md").is_file()
