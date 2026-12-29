"""Opt-in real-agent evaluation: the same review questions, with and without crg.

Every other benchmark in this package counts tokens on its own; none asks a
real model a question and checks the answer. This one does. Each question in
the checked-in rubric (``rubrics/real_agent.yaml``) is put to a model twice:

- ``without_crg``: the model gets three plain file tools over the checkout
  (``list_files``, ``read_file``, ``search_text``), like an agent with only
  file access.
- ``with_crg``: the same three tools, plus every read-only tool the
  code-review-graph MCP server registers, called through a real in-memory MCP
  client, and the server's own instructions in the system prompt.

Both arms share the model, the system prompt, the limits and the tool-result
cap, so the only difference is crg. For each session the run records tokens
(as the API reports them), their cost at list price, wall time, tool calls and
an answer score from the rubric, then compares the two arms question by
question. The outcome is judged on the score alone. Questions where crg scored
lower are listed as losses in the summary, not dropped.

**It never runs by default.** It is not in ``runner.BENCHMARK_REGISTRY``, so
``eval --all`` skips it. It needs ``eval --real-agent`` and an API key in
``ANTHROPIC_API_KEY``, and it refuses to start when ``CI`` is set. The tests
drive it with a fake model client; nothing in this repository calls the paid
API. See docs/REPRODUCING.md for how to run it and what it costs.
"""

from __future__ import annotations

import asyncio
import csv
import fnmatch
import json
import logging
import os
import re
import statistics
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from ..errors import CodeReviewGraphError

logger = logging.getLogger(__name__)

#: The model a run uses unless ``--model`` names another.
DEFAULT_MODEL = "claude-sonnet-5-5"
#: The only place the API key is read from. This is the variable's name, not the
#: key; "API_KEY" stays out of the name so code scanning does not take it for one.
KEY_ENV_VAR = "ANTHROPIC_API_KEY"
RUBRIC_PATH = Path(__file__).parent / "rubrics" / "real_agent.yaml"

DEFAULT_MAX_TURNS = 15
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
#: Per-response output cap. Non-streaming requests stay well inside the SDK's
#: HTTP timeout at this size.
MAX_RESPONSE_TOKENS = 16_000
#: Every tool result, from either arm, is cut to this many characters (about
#: 25k tokens, the default MCP output cap of common agent clients).
MAX_TOOL_RESULT_CHARS = 100_000
#: Sessions in a row that fail to reach the API before the run stops.
MAX_CONSECUTIVE_ERRORS = 3

READ_FILE_MAX_LINES = 400
#: Neither read_file nor search_text opens a file bigger than this.
MAX_FILE_BYTES = 2_000_000
SEARCH_MAX_MATCHES = 200
#: search_text looks only at this many characters of each line, so one huge
#: line (minified code) costs little.
SEARCH_MAX_LINE_CHARS = 1_000
LIST_FILES_MAX = 500
_SEARCH_LINE_CHARS = 300

#: Only this many words of an answer are scored; the prompt asks for no more.
MAX_ANSWER_WORDS = 200
#: An answer may name this many code names for each rubric point, plus
#: NAMES_SLACK, without cost. Past that its score shrinks in step: naming
#: twice the allowance halves it. Words the question uses, and tool names,
#: do not count.
NAMES_PER_POINT = 2
NAMES_SLACK = 4

#: List prices in US dollars per million tokens, as of December 2026: input,
#: cache writes (the five-minute cache these requests use), cache reads and
#: output. A model not listed here gets no cost.
PRICES_PER_MILLION: dict[str, tuple[float, float, float, float]] = {
    "claude-sonnet-5-5": (2.00, 2.50, 0.10, 10.00),
    "claude-opus-5-5": (4.00, 5.00, 0.20, 20.00),
    "claude-fable-5-2": (8.00, 10.00, 0.20, 40.00),
}

ARM_WITHOUT = "without_crg"
ARM_WITH = "with_crg"
ARMS = (ARM_WITHOUT, ARM_WITH)

#: Read-only crg tools the with-crg arm does not get. Both read the user's
#: multi-repo registry, outside the repository under test, and would send
#: the paths of the user's other projects to the model API.
EXCLUDED_GRAPH_TOOLS = frozenset({"list_repos_tool", "cross_repo_search_tool"})

#: Folders the file tools never enter. ``.code-review-graph`` holds the graph
#: itself, which the without-crg arm must not read.
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".code-review-graph", "node_modules", "__pycache__",
    ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache",
})
_SKIP_DIRS_FOLDED = frozenset(name.casefold() for name in _SKIP_DIRS)


def _skipped_name(name: str) -> bool:
    """Whether a folder called *name* is one the file tools never enter.

    The name is case-folded: a case-insensitive file system, the default on
    macOS and Windows, opens ``.GIT/config`` as ``.git/config``.
    """
    return name.casefold() in _SKIP_DIRS_FOLDED


FILE_TOOL_NAMES = ("list_files", "read_file", "search_text")
#: Every crg MCP tool (a test keeps this in step with the server). An answer
#: may name these and the file tools for free. Only these names: a free
#: ``*_tool`` word would let ``wsgi_app_tool`` hide ``wsgi_app``.
GRAPH_TOOL_NAMES = frozenset(
    "apply_refactor_tool build_or_update_graph_tool cross_repo_search_tool detect_changes_tool "
    "embed_graph_tool find_large_functions_tool generate_wiki_tool get_affected_flows_tool "
    "get_architecture_overview_tool get_bridge_nodes_tool get_community_tool "
    "get_docs_section_tool get_flow_tool get_hub_nodes_tool get_impact_radius_tool "
    "get_knowledge_gaps_tool get_minimal_context_tool get_review_context_tool "
    "get_suggested_questions_tool get_surprising_connections_tool get_wiki_page_tool "
    "list_communities_tool list_flows_tool list_graph_stats_tool list_repos_tool "
    "query_graph_tool refactor_tool run_postprocess_tool semantic_search_nodes_tool "
    "traverse_graph_tool".split()
)

_SYSTEM_PROMPT = (
    "You are reviewing code in the {repo} repository, which is checked out on "
    "this machine. Answer the user's question about that code. Use the tools "
    "to look at the code before you answer; do not answer from memory. Name "
    "the exact functions, methods and files the question asks for, not every "
    "name you saw. Keep the answer under {words} words: only the first {words} "
    "are read."
)
_GRAPH_PROMPT = (
    "\n\nThe code-review-graph MCP server is connected. Its instructions:\n"
    "{instructions}"
)

CSV_FIELDS = (
    "repo", "question_id", "arm", "model", "status", "error",
    "score", "max_score", "score_pct", "points_hit",
    "answer_words", "names", "names_allowed",
    "turns", "tool_calls", "graph_tool_calls", "tool_errors",
    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
    "output_tokens", "total_tokens", "cost_usd", "seconds", "tool_seconds",
)


class RealAgentEvalError(CodeReviewGraphError):
    """The real-agent evaluation cannot start, or had to stop, and says why."""


class ModelCallError(Exception):
    """One model API call failed.

    ``fatal`` marks failures every later call would repeat (a bad key, an
    unknown model), so the run stops instead of failing each session.
    """

    def __init__(self, message: str, *, fatal: bool = False) -> None:
        super().__init__(message)
        self.fatal = fatal


class ToolInputError(ValueError):
    """The model called a file tool with input it cannot act on."""


# ---------------------------------------------------------------------------
# Opt-in gate
# ---------------------------------------------------------------------------


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def check_opt_in(env: Mapping[str, str]) -> str:
    """Return the API key, or refuse to start.

    Called only once ``--real-agent`` was given. Refuses in CI (``CI`` or
    ``GITHUB_ACTIONS`` set) whatever else is set, because every session is a
    paid API call, and refuses without a key in ``ANTHROPIC_API_KEY``.
    """
    if _truthy(env.get("CI")) or _truthy(env.get("GITHUB_ACTIONS")):
        raise RealAgentEvalError(
            "--real-agent does not run in CI: it calls a paid model API. "
            "Run it on your own machine."
        )
    key = (env.get(KEY_ENV_VAR) or "").strip()
    if not key:
        raise RealAgentEvalError(
            f"--real-agent needs an API key in the {KEY_ENV_VAR} environment "
            "variable. It calls a paid model API; docs/REPRODUCING.md says "
            "what a run costs."
        )
    return key


# ---------------------------------------------------------------------------
# Model client
# ---------------------------------------------------------------------------


class ModelClient(Protocol):
    """What the harness needs from a model API: one Messages call."""

    def create(self, request: dict[str, Any]) -> Any:
        """Send one Messages API request and return the response.

        The response needs ``content`` (blocks with ``type``, and ``text`` or
        ``id``/``name``/``input``), ``stop_reason`` and ``usage``. Raise
        :class:`ModelCallError` when the call fails.
        """
        ...


class AnthropicModelClient:
    """The real client: the official Anthropic SDK, imported on first use."""

    def __init__(self, api_key: str, *, max_retries: int = 4) -> None:
        try:
            import anthropic
        except ImportError as exc:
            raise RealAgentEvalError(
                "--real-agent needs the Anthropic SDK: pip install anthropic "
                "(or put 'uv run --with anthropic' before the command)"
            ) from exc
        self._sdk = anthropic
        self._client = anthropic.Anthropic(api_key=api_key, max_retries=max_retries)

    def create(self, request: dict[str, Any]) -> Any:
        sdk = self._sdk
        try:
            return self._client.messages.create(**request)
        except (sdk.AuthenticationError, sdk.PermissionDeniedError, sdk.NotFoundError) as exc:
            raise ModelCallError(f"{type(exc).__name__}: {exc}", fatal=True) from exc
        except sdk.APIStatusError as exc:
            raise ModelCallError(f"{type(exc).__name__}: {exc}") from exc
        except sdk.APIConnectionError as exc:
            raise ModelCallError(f"{type(exc).__name__}: {exc}") from exc


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Read *name* from an SDK object or from a plain dict."""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


# ---------------------------------------------------------------------------
# Rubric
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RubricPoint:
    id: str
    weight: float
    any_of: tuple[str, ...]
    patterns: tuple[re.Pattern[str], ...]

    def matches(self, answer: str) -> bool:
        folded = answer.replace("\\", "/")
        lowered = folded.lower()
        if any(
            text in folded if _has_capital(text) else text.lower() in lowered
            for text in self.any_of
        ):
            return True
        return any(pattern.search(answer) for pattern in self.patterns)


def _has_capital(text: str) -> bool:
    """Whether *text*, escapes such as ``\\b`` aside, has a capital letter.

    Rubric text with a capital must match with the same case: written as
    ``eventemitter`` a name does not look like code, so it would not count as
    a name, and an answer could list many names that way for free.
    """
    return any(c.isupper() for c in re.sub(r"\\.", "", text))


@dataclass(frozen=True)
class Question:
    id: str
    repo: str
    question: str
    points: tuple[RubricPoint, ...]


def _rubric_error(path: Path, where: str, problem: str) -> RealAgentEvalError:
    return RealAgentEvalError(f"{path.name}: {where}: {problem}")


def _load_point(path: Path, qid: str, raw: Any) -> RubricPoint:
    if not isinstance(raw, Mapping):
        raise _rubric_error(path, qid, "each point must be a mapping")
    pid = str(raw.get("id") or "").strip()
    if not pid:
        raise _rubric_error(path, qid, "a point has no id")
    where = f"{qid}/{pid}"
    try:
        weight = float(raw.get("weight", 1))
    except (TypeError, ValueError):
        raise _rubric_error(path, where, "weight must be a number") from None
    if weight <= 0:
        raise _rubric_error(path, where, "weight must be above 0")
    any_of = tuple(str(t) for t in raw.get("any_of") or () if str(t).strip())
    patterns: list[re.Pattern[str]] = []
    for pattern in raw.get("patterns") or ():
        try:
            flags = 0 if _has_capital(str(pattern)) else re.IGNORECASE
            patterns.append(re.compile(str(pattern), flags))
        except re.error as exc:
            raise _rubric_error(path, where, f"bad pattern {pattern!r}: {exc}") from None
    if not any_of and not patterns:
        raise _rubric_error(path, where, "needs any_of or patterns")
    return RubricPoint(pid, weight, any_of, tuple(patterns))


def load_rubric(path: Path = RUBRIC_PATH) -> list[Question]:
    """Load and check the rubric: the questions and how each answer is scored."""
    from .runner import _require_yaml, yaml

    try:
        _require_yaml()
    except ImportError as exc:
        raise RealAgentEvalError(str(exc)) from exc
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RealAgentEvalError(f"cannot read the rubric {path}: {exc}") from exc
    if not isinstance(data, Mapping) or data.get("version") != 1:
        raise _rubric_error(path, "top level", "expected a mapping with version: 1")
    raw_questions = data.get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        raise _rubric_error(path, "top level", "questions must be a non-empty list")

    questions: list[Question] = []
    seen: set[str] = set()
    for raw in raw_questions:
        if not isinstance(raw, Mapping):
            raise _rubric_error(path, "questions", "each question must be a mapping")
        qid = str(raw.get("id") or "").strip()
        if not qid:
            raise _rubric_error(path, "questions", "a question has no id")
        if qid in seen:
            raise _rubric_error(path, qid, "duplicate question id")
        seen.add(qid)
        repo = str(raw.get("repo") or "").strip()
        text = str(raw.get("question") or "").strip()
        if not repo or not text:
            raise _rubric_error(path, qid, "needs repo and question")
        raw_points = raw.get("points")
        if not isinstance(raw_points, list) or not raw_points:
            raise _rubric_error(path, qid, "needs at least one point")
        points = tuple(_load_point(path, qid, p) for p in raw_points)
        if len({p.id for p in points}) != len(points):
            raise _rubric_error(path, qid, "duplicate point id")
        questions.append(Question(qid, repo, text, points))
    return questions


def select_questions(
    questions: Sequence[Question],
    repos: Sequence[str] | None = None,
    question_ids: Sequence[str] | None = None,
) -> list[Question]:
    """Filter the rubric by repo config name and by question id."""
    known_repos = {q.repo for q in questions}
    known_ids = {q.id for q in questions}
    unknown = sorted(set(repos or ()) - known_repos)
    if unknown:
        raise RealAgentEvalError(
            f"no rubric questions for repo(s): {', '.join(unknown)}. "
            f"The rubric covers: {', '.join(sorted(known_repos))}"
        )
    unknown = sorted(set(question_ids or ()) - known_ids)
    if unknown:
        raise RealAgentEvalError(f"unknown question id(s): {', '.join(unknown)}")
    picked = [
        q for q in questions
        if (not repos or q.repo in repos) and (not question_ids or q.id in question_ids)
    ]
    if not picked:
        raise RealAgentEvalError("no rubric question matches both --repo and --question")
    return picked


#: One name: a run of word characters, dotted parts joined, such as
#: ``Client.get``. Any other character (a space, ``/``, ``|``, ``+``, a comma)
#: ends it, and nothing glued on hides it: ``1get_x`` and ``éget_x`` are names.
_IDENTIFIER = re.compile(r"(?<!\w)\w+(?:\.[^\W\d]\w*)*")
#: Words joined by ``/`` or ``\``: a path, or a short list like ``Client.get/post``.
_SLASHED = re.compile(r"[\w.-]+(?:[/\\][\w.-]+)+")
_BACKTICKED = re.compile(r"`[^`\n]+`")
#: A capital inside a word: camelCase, PascalCase such as EventEmitter, APIRoute.
_CAPITAL_INSIDE = re.compile(r"[a-z0-9][A-Z]|[A-Z]{2}[a-z]{2}")
#: A file name with one of these types counts as one name: ``app.py``, not
#: ``app`` and ``py``.
_FILE_TYPES = frozenset(
    "c cc cfg cjs cpp cs css dart ex exs go h hcl hpp html ini ipynb java js json jsx kt kts "
    "lua md mjs php proto py pyi rb rs rst scala sh sql svelte swift tf toml ts tsx txt vue "
    "xml yaml yml".split()
)
#: Keywords, filler and language names (as after a code fence): never a name,
#: even in backticks or in a dotted name.
_NOT_NAMES = frozenset(
    "an and as async await bash be by class cls const def elif else except false finally fn "
    "for from func function go if import in is it javascript js lambda let nil none not null "
    "of on or pass py python raise return self shell the then this to true try ts typescript "
    "var while with yield".split()
)
#: A word after one of these, with only spaces between, is the name being defined.
_DEFINERS = frozenset({"def", "fn", "func"})


def _is_file(name: str) -> bool:
    stem, dot, kind = name.rpartition(".")
    return bool(dot and stem.strip(".")) and kind.lower() in _FILE_TYPES


def _is_path(text: str) -> bool:
    """Whether *text* is a file path such as ``httpx/_client.py``: folders with
    no dot in them, then a file name. ``Client.get/post`` is not one."""
    *folders, name = re.split(r"[/\\]", text)
    return _is_file(name) and all(f in (".", "..") or "." not in f for f in folders)


def _shaped_like_code(word: str) -> bool:
    """Whether *word* has a dot, an underscore or a capital inside. Digits in
    front do not count: ``10MB`` is not code, ``1get_x`` is."""
    word = word.lstrip("0123456789")
    return "." in word or "_" in word or _CAPITAL_INSIDE.search(word) is not None


def _parts(word: str) -> set[str]:
    """The parts of a dotted name that are names: not keywords or filler, and
    not one letter or a number."""
    return {
        part for part in word.lower().split(".")
        if len(part) > 1 and part not in _NOT_NAMES and any(c.isalpha() for c in part)
    }


def _file_names(path: str) -> set[str]:
    """The names a file path or file name holds.

    The path counts once, as does a plain file name such as ``app.py``. So
    packing names into one does not hide them, each folder name that looks
    like code counts too (``get_x`` in ``get_x/a.py``), and so does each part
    of the file name past the first (``get`` in ``Client.get.py``).
    """
    path = path.replace("\\", "/")
    *folders, name = path.split("/")
    names = {path.lower()}
    for folder in folders:
        for match in _IDENTIFIER.finditer(folder):
            if _shaped_like_code(match.group()):
                names |= _parts(match.group())
    stem = name.rpartition(".")[0].lstrip(".")
    return names | _parts(stem.partition(".")[2])


def code_names(text: str) -> set[str]:
    """The distinct code names in *text*, lower-cased.

    Each identifier is a name on its own, so the way a list is written does
    not change its count: ``Client.get/post``, ``Client.get|Client.post``,
    ``.get, .post``, ``get(), post()``, ``def get, def post`` and the two
    words in backticks all hold ``get`` and ``post``. A word counts when it
    looks like code: it has a dot, an underscore or a capital inside, it is
    next to backticks or in them (outside brackets), it follows ``.`` or
    ``def`` (``x.def`` too), it comes before ``(``, or it is joined by ``/``
    to a word that counts. Every part of a dotted name counts, keywords and
    filler aside. A file path or file name counts once, plus the names packed
    into it (see :func:`_file_names`).
    """
    names: set[str] = set()
    paths: list[tuple[int, int]] = []
    slashed: list[tuple[int, int]] = []
    for match in _SLASHED.finditer(text):
        run = match.group().rstrip(".")
        span = (match.start(), match.start() + len(run))
        if _is_path(run):
            names |= _file_names(run)
            paths.append(span)
        else:
            slashed.append(span)
    ticked = [match.span() for match in _BACKTICKED.finditer(text)]

    words: list[tuple[int, int, str]] = []
    code: list[bool] = []
    last_word, last_end = "", 0
    for match in _IDENTIFIER.finditer(text):
        start, end = match.span()
        word = match.group()
        # Only the last part of the word before matters: ``x.def get`` defines get.
        before = last_word.rpartition(".")[2]
        after_definer = before in _DEFINERS or (before == "class" and word[0].isupper())
        looks_like_code = (
            _shaped_like_code(word)
            # After a dot, but not a number's: ``.post``, not ``5s`` in ``0.5s``.
            or (text[start - 1:start] == "." and not word[0].isdigit())
            or text[start - 1:start] == "`" or text[end:end + 1] in ("(", "`")
            # In backticks, but not inside brackets there: ``url`` in
            # ``Client.get(url)`` is an argument, not a name the answer gives.
            or any(
                a < start < b and text.count("(", a, start) <= text.count(")", a, start)
                for a, b in ticked
            )
            or (after_definer and text[last_end:start].isspace())
        )
        last_word, last_end = word.lower(), end
        if not any(a <= start < b for a, b in paths):
            words.append((start, end, word))
            code.append(looks_like_code)
    for a, b in slashed:
        joined = [i for i, (start, end, _) in enumerate(words) if a <= start and end <= b]
        if any(code[i] for i in joined):
            for i in joined:
                code[i] = True

    for (_, _, word), counts in zip(words, code):
        if counts:
            names |= _file_names(word) if _is_file(word) else _parts(word)
    return names


def _first_words(text: str, limit: int) -> str:
    """*text* up to the end of its *limit*-th word, spacing kept."""
    for count, match in enumerate(re.finditer(r"\S+", text), 1):
        if count == limit:
            return text[: match.end()]
    return text


def _is_given(name: str, given: set[str]) -> bool:
    """Whether *name* restates one of *given*: ``app.py`` and ``flask/app.py``
    restate ``src/flask/app.py``."""
    return any(name == g or name.endswith("/" + g) or g.endswith("/" + name) for g in given)


@dataclass(frozen=True)
class AnswerScore:
    score: float
    max_score: float
    points_hit: list[str]
    words: int
    names: int
    names_allowed: int


def score_answer(
    answer: str, points: Sequence[RubricPoint], question: str = "",
) -> AnswerScore:
    """Score *answer* against *points*, the same way for both arms.

    Only the first :data:`MAX_ANSWER_WORDS` words are read. Code names past
    the allowance (words of *question* and tool names aside) shrink the
    score in step, so an answer cannot gain by listing every name it saw.
    """
    scored = _first_words(answer, MAX_ANSWER_WORDS)
    hit = [p for p in points if p.matches(scored)]
    # Any word of the question is free: ``httpx`` and ``Client`` in an answer
    # about ``Client.request`` in httpx restate it.
    given = code_names(question) | {
        match.group().lower() for match in _IDENTIFIER.finditer(question)
        if "." not in match.group()
    }
    names = {
        name for name in code_names(scored)
        if not _is_given(name, given)
        and name not in GRAPH_TOOL_NAMES and name not in FILE_TOOL_NAMES
    }
    allowed = NAMES_PER_POINT * len(points) + NAMES_SLACK
    factor = min(1.0, allowed / len(names)) if names else 1.0
    return AnswerScore(
        score=round(sum(p.weight for p in hit) * factor, 3),
        max_score=sum(p.weight for p in points),
        points_hit=[p.id for p in hit],
        words=len(answer.split()),
        names=len(names),
        names_allowed=allowed,
    )


def session_cost(model: str, result: SessionResult) -> float | None:
    """What a session cost at the model's list price, or ``None`` if unknown."""
    prices = PRICES_PER_MILLION.get(model)
    if prices is None:
        return None
    counts = (
        result.input_tokens, result.cache_creation_input_tokens,
        result.cache_read_input_tokens, result.output_tokens,
    )
    return round(sum(n * price for n, price in zip(counts, prices)) / 1_000_000, 6)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def _clip(text: str) -> str:
    if len(text) <= MAX_TOOL_RESULT_CHARS:
        return text
    cut = len(text) - MAX_TOOL_RESULT_CHARS
    return f"{text[:MAX_TOOL_RESULT_CHARS]}\n[cut: {cut} more characters]"


def _str_arg(args: Mapping[str, Any], name: str, default: str | None = None) -> str:
    value = args.get(name, default)
    if not isinstance(value, str):
        raise ToolInputError(f"{name} must be a string")
    return value


def _int_arg(args: Mapping[str, Any], name: str, default: int | None) -> int | None:
    value = args.get(name, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolInputError(f"{name} must be a whole number")
    return value


def _prop(kind: str, description: str) -> dict[str, str]:
    return {"type": kind, "description": description}


class RepoFiles:
    """Plain file access over one checkout: what an agent without crg has."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    @staticmethod
    def definitions() -> list[dict[str, Any]]:
        return [
            {
                "name": "list_files",
                "description": (
                    "List files in the repository. Paths are relative to the "
                    "repository root. Optionally limit to a folder and a glob "
                    f"pattern such as '*.py'. Returns up to {LIST_FILES_MAX} paths."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "path": _prop("string", "Folder to list (default: the root)."),
                        "pattern": _prop("string", "Glob on the file name or path."),
                    },
                },
            },
            {
                "name": "read_file",
                "description": (
                    "Read a file in the repository, with line numbers. Returns at "
                    f"most {READ_FILE_MAX_LINES} lines per call; use start_line to "
                    "read further."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "path": _prop("string", "File path relative to the root."),
                        "start_line": _prop("integer", "First line (from 1)."),
                        "end_line": _prop("integer", "Last line, inclusive."),
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "search_text",
                "description": (
                    "Search file contents in the repository for plain text, like "
                    "grep -F: the pattern is matched as written, never as a regular "
                    "expression. Returns 'path:line: text' for each matching line, "
                    f"up to {SEARCH_MAX_MATCHES} matches. "
                    f"Only the first {SEARCH_MAX_LINE_CHARS:,} characters of a line "
                    "are searched."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "pattern": _prop("string", "Plain text to find (not a regex)."),
                        "ignore_case": _prop("boolean", "Match case-insensitively (default true)."),
                        "path": _prop("string", "Folder or file to search (default: the root)."),
                    },
                    "required": ["pattern"],
                },
            },
        ]

    def call(self, name: str, args: Mapping[str, Any]) -> str:
        if name == "list_files":
            return self.list_files(_str_arg(args, "path", ""), _str_arg(args, "pattern", ""))
        if name == "read_file":
            return self.read_file(
                _str_arg(args, "path"),
                _int_arg(args, "start_line", 1) or 1,
                _int_arg(args, "end_line", None),
            )
        if name == "search_text":
            if args.get("regex", False) is not False:
                raise ToolInputError(
                    "search_text finds plain text only; it takes no regular expression"
                )
            ignore_case = args.get("ignore_case", True)
            if not isinstance(ignore_case, bool):
                raise ToolInputError("ignore_case must be true or false")
            return self.search_text(
                _str_arg(args, "pattern"), _str_arg(args, "path", ""), ignore_case,
            )
        raise ToolInputError(f"unknown tool: {name}")

    def _resolve(self, rel: str) -> Path:
        try:
            target = (self.root / rel).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            # A NUL byte, or a link loop: RuntimeError before Python 3.13.
            raise ToolInputError(f"bad path {rel!r}: {exc}") from None
        if target != self.root and not target.is_relative_to(self.root):
            raise ToolInputError(f"{rel} is outside the repository")
        if self._in_skipped_folder(target):
            raise ToolInputError(f"{rel} is not part of the source tree")
        return target

    def _in_skipped_folder(self, target: Path) -> bool:
        """Whether *target*, resolved and inside the root, is in a skipped folder."""
        return any(_skipped_name(part) for part in target.relative_to(self.root).parts)

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _walk(self, base: Path) -> Iterator[Path]:
        if base.is_file():
            yield base
            return
        for folder, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if not _skipped_name(d))
            for name in sorted(files):
                path = Path(folder) / name
                if not path.is_file():
                    continue
                # A link counts only if it leads to a file in the source tree:
                # not out of the checkout, and not into .git or the graph.
                real = path.resolve()
                if real.is_relative_to(self.root) and not self._in_skipped_folder(real):
                    yield path

    def list_files(self, rel: str = "", pattern: str = "") -> str:
        base = self._resolve(rel)
        if not base.exists():
            raise ToolInputError(f"{rel} does not exist")
        found: list[str] = []
        for path in self._walk(base):
            shown = self._rel(path)
            if pattern and not (
                fnmatch.fnmatch(path.name, pattern) or fnmatch.fnmatch(shown, pattern)
            ):
                continue
            found.append(shown)
            if len(found) > LIST_FILES_MAX:
                break
        if not found:
            return "No files match."
        if len(found) > LIST_FILES_MAX:
            return "\n".join(found[:LIST_FILES_MAX]) + (
                f"\n[more than {LIST_FILES_MAX} files: narrow path or pattern]"
            )
        return "\n".join(found)

    def read_file(self, rel: str, start_line: int = 1, end_line: int | None = None) -> str:
        path = self._resolve(rel)
        if not path.is_file():
            raise ToolInputError(f"{rel} is not a file")
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise ToolInputError(
                f"{rel} is {size:,} bytes; read_file opens files up to {MAX_FILE_BYTES:,}"
            )
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        if total == 0:
            return f"{self._rel(path)} is empty."
        if start_line < 1 or start_line > total:
            raise ToolInputError(f"start_line must be between 1 and {total}")
        last = min(total, end_line if end_line is not None else total)
        if last < start_line:
            raise ToolInputError("end_line is before start_line")
        last = min(last, start_line + READ_FILE_MAX_LINES - 1)
        body = "\n".join(f"{n}\t{lines[n - 1]}" for n in range(start_line, last + 1))
        head = f"{self._rel(path)} (lines {start_line}-{last} of {total})"
        tail = ""
        if last < total and (end_line is None or end_line > last):
            tail = f"\n[{total - last} more lines: read_file with start_line={last + 1}]"
        return f"{head}\n{body}{tail}"

    def search_text(self, pattern: str, rel: str = "", ignore_case: bool = True) -> str:
        """Find lines holding *pattern* as plain text.

        The pattern comes from the model, so it is never run as a regular
        expression: Python's regex engine has no time limit, and some patterns
        take it exponential time on one line.
        """
        if not pattern:
            raise ToolInputError("pattern must not be empty")
        needle = pattern.casefold() if ignore_case else pattern
        base = self._resolve(rel)
        if not base.exists():
            raise ToolInputError(f"{rel} does not exist")
        matches: list[str] = []
        for path in self._walk(base):
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:8192]:
                continue
            text = data.decode("utf-8", errors="replace")
            for number, line in enumerate(text.splitlines(), 1):
                head = line[:SEARCH_MAX_LINE_CHARS]
                if needle in (head.casefold() if ignore_case else head):
                    shown = line.strip()[:_SEARCH_LINE_CHARS]
                    matches.append(f"{self._rel(path)}:{number}: {shown}")
                    if len(matches) > SEARCH_MAX_MATCHES:
                        break
            if len(matches) > SEARCH_MAX_MATCHES:
                break
        if not matches:
            return "No matches."
        if len(matches) > SEARCH_MAX_MATCHES:
            return "\n".join(matches[:SEARCH_MAX_MATCHES]) + (
                f"\n[more than {SEARCH_MAX_MATCHES} matches: narrow the pattern or path]"
            )
        return "\n".join(matches)


def offered_graph_tool(wire: Mapping[str, Any]) -> bool:
    """Whether the with-crg arm gets this MCP tool (as the wire lists it).

    Only tools that declare ``readOnlyHint: true``: a session must never
    rebuild the graph, embed it, write a wiki or rename code in the checkout.
    """
    annotations = wire.get("annotations") or {}
    return (
        annotations.get("readOnlyHint") is True
        and wire.get("name") not in EXCLUDED_GRAPH_TOOLS
    )


class GraphTools:
    """crg's MCP tools, called through a real in-memory MCP client.

    The model sees each tool's name, description and input schema exactly as
    the server lists them. ``repo_root`` is set to the checkout under test on
    every call that takes it, whatever the model passed. So are ``provider``
    and ``model`` when the graph was embedded with a named provider or model:
    the vectors are stored under that name, and a search under any other name
    finds none.
    """

    def __init__(
        self,
        repo_root: Path,
        *,
        embedding_provider: str | None = None,
        embedding_model: str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self._forced: dict[str, str] = {"repo_root": str(self.repo_root)}
        if embedding_provider:
            self._forced["provider"] = embedding_provider
        if embedding_model:
            self._forced["model"] = embedding_model
        self._client: Any = None
        self._tools: dict[str, dict[str, Any]] = {}

    async def __aenter__(self) -> GraphTools:
        from fastmcp import Client

        from ..main import mcp

        self._client = Client(mcp)
        await self._client.__aenter__()
        for tool in await self._client.list_tools():
            wire = tool.model_dump(by_alias=True, mode="json", exclude_none=True)
            if offered_graph_tool(wire):
                self._tools[wire["name"]] = wire
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        if self._client is not None:
            await self._client.__aexit__(*exc_info)
            self._client = None

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self._tools)

    def definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": name,
                "description": wire.get("description") or "",
                "input_schema": wire.get("inputSchema") or {"type": "object"},
            }
            for name, wire in sorted(self._tools.items())
        ]

    async def call(self, name: str, args: Mapping[str, Any]) -> tuple[str, bool]:
        wire = self._tools.get(name)
        if wire is None:
            return f"unknown tool: {name}", True
        arguments = dict(args)
        properties = (wire.get("inputSchema") or {}).get("properties", {})
        for key, value in self._forced.items():
            if key in properties:
                arguments[key] = value
        result = await self._client.call_tool(name, arguments, raise_on_error=False)
        text = "\n".join(
            str(getattr(block, "text", "")) for block in result.content
            if getattr(block, "type", "") == "text"
        )
        return text, bool(result.is_error)


class Toolbox:
    """The tools one arm offers: the file tools, plus crg's in the crg arm."""

    def __init__(self, files: RepoFiles, graph: GraphTools | None) -> None:
        self.files = files
        self.graph = graph

    def definitions(self) -> list[dict[str, Any]]:
        defs = self.files.definitions()
        if self.graph is not None:
            defs += self.graph.definitions()
        return defs

    async def call(self, name: str, args: Any) -> tuple[str, bool, bool]:
        """Run one tool: ``(text, is_error, is_graph_tool)``."""
        if not isinstance(args, Mapping):
            return "tool input must be an object", True, False
        if name in FILE_TOOL_NAMES:
            try:
                return _clip(self.files.call(name, args)), False, False
            except ToolInputError as exc:
                return str(exc), True, False
            except OSError as exc:
                return f"cannot read: {exc}", True, False
        if self.graph is not None and name in self.graph.names:
            text, is_error = await self.graph.call(name, args)
            return _clip(text), is_error, True
        return f"unknown tool: {name}", True, False


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


@dataclass
class SessionResult:
    status: str = "ok"
    error: str = ""
    answer: str = ""
    turns: int = 0
    tool_calls: int = 0
    graph_tool_calls: int = 0
    tool_errors: int = 0
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    tool_seconds: float = 0.0
    fatal: bool = False
    calls: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens + self.cache_creation_input_tokens
            + self.cache_read_input_tokens + self.output_tokens
        )


def system_prompt(repo: str, with_graph: bool) -> str:
    text = _SYSTEM_PROMPT.format(repo=repo, words=MAX_ANSWER_WORDS)
    if with_graph:
        from ..main import SERVER_INSTRUCTIONS

        # The instructions name the text search tool of common agent clients;
        # here that tool is search_text, which finds plain text only.
        instructions = re.sub(r"\bGrep\b", "search_text (no regex)", SERVER_INSTRUCTIONS)
        text += _GRAPH_PROMPT.format(instructions=instructions)
    return text


def _add_usage(result: SessionResult, usage: Any) -> None:
    for name in (
        "input_tokens", "cache_creation_input_tokens",
        "cache_read_input_tokens", "output_tokens",
    ):
        value = _field(usage, name, 0) if usage is not None else 0
        setattr(result, name, getattr(result, name) + int(value or 0))


def _text_of(content: Sequence[Any]) -> str:
    return "\n".join(
        str(_field(block, "text", "") or "") for block in content
        if _field(block, "type") == "text"
    ).strip()


_STOP_STATUS = {
    "end_turn": "ok",
    "stop_sequence": "ok",
    "refusal": "refused",
    "max_tokens": "max_tokens",
}


async def run_session(
    client: ModelClient,
    *,
    model: str,
    system: str,
    toolbox: Toolbox,
    question: str,
    max_turns: int = DEFAULT_MAX_TURNS,
    effort: str | None = None,
) -> SessionResult:
    """Ask one question and loop over tool calls until the model answers.

    No server-side fallback model is asked for: a refusal is recorded as
    ``status=refused`` and scored like any other answer, because an answer
    from a different model would not measure this one.
    """
    result = SessionResult()
    tools = toolbox.definitions()
    messages: list[dict[str, Any]] = [{"role": "user", "content": question}]
    started = time.perf_counter()
    try:
        for turn in range(1, max_turns + 1):
            request: dict[str, Any] = {
                "model": model,
                "max_tokens": MAX_RESPONSE_TOKENS,
                "system": system,
                "tools": tools,
                "messages": list(messages),
                # The tools and system prompt come first and never change, so
                # every turn after the first reads them from the cache.
                "cache_control": {"type": "ephemeral"},
            }
            if effort:
                request["output_config"] = {"effort": effort}
            try:
                response = await asyncio.to_thread(client.create, request)
            except ModelCallError as exc:
                result.status = "error"
                result.error = str(exc)[:300]
                result.fatal = exc.fatal
                return result
            result.turns += 1
            _add_usage(result, _field(response, "usage"))
            content = list(_field(response, "content", None) or [])
            stop = str(_field(response, "stop_reason", "") or "")
            # Passed back unchanged, thinking blocks included.
            messages.append({"role": "assistant", "content": content})
            tool_uses = [b for b in content if _field(b, "type") == "tool_use"]
            if stop != "tool_use" or not tool_uses:
                result.answer = _text_of(content)
                result.status = _STOP_STATUS.get(stop, f"stopped_{stop or 'unknown'}")
                return result
            if turn == max_turns:
                # No turn is left to show the model what these tools return.
                break

            tool_results = []
            for block in tool_uses:
                name = str(_field(block, "name", ""))
                args = _field(block, "input", {})
                tool_started = time.perf_counter()
                text, is_error, is_graph = await toolbox.call(name, args)
                result.tool_seconds += time.perf_counter() - tool_started
                result.tool_calls += 1
                result.graph_tool_calls += int(is_graph)
                result.tool_errors += int(is_error)
                result.calls.append({
                    "name": name, "input": args, "is_error": is_error, "chars": len(text),
                })
                item: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": _field(block, "id"),
                    "content": text or "(no output)",
                }
                if is_error:
                    item["is_error"] = True
                tool_results.append(item)
            # Every result for one turn goes back in a single user message.
            messages.append({"role": "user", "content": tool_results})

        result.status = "max_turns"
        last = messages[-1]
        result.answer = _text_of(last["content"]) if last["role"] == "assistant" else ""
        return result
    finally:
        result.seconds = time.perf_counter() - started


def _row(question: Question, arm: str, model: str, result: SessionResult) -> dict[str, Any]:
    measured = result.status != "error"
    scored = score_answer(result.answer, question.points, question.question)
    score, max_score = scored.score, scored.max_score
    cost = session_cost(model, result)
    return {
        "repo": question.repo,
        "question_id": question.id,
        "arm": arm,
        "model": model,
        "status": result.status,
        "error": result.error,
        "score": score if measured else "",
        "max_score": max_score,
        "score_pct": round(score / max_score, 3) if measured and max_score else "",
        "points_hit": ";".join(scored.points_hit) if measured else "",
        "answer_words": scored.words,
        "names": scored.names,
        "names_allowed": scored.names_allowed,
        "turns": result.turns,
        "tool_calls": result.tool_calls,
        "graph_tool_calls": result.graph_tool_calls,
        "tool_errors": result.tool_errors,
        "input_tokens": result.input_tokens,
        "cache_creation_input_tokens": result.cache_creation_input_tokens,
        "cache_read_input_tokens": result.cache_read_input_tokens,
        "output_tokens": result.output_tokens,
        "total_tokens": result.total_tokens,
        "cost_usd": "" if cost is None else cost,
        "seconds": round(result.seconds, 2),
        "tool_seconds": round(result.tool_seconds, 2),
    }


@dataclass
class RepoRun:
    rows: list[dict[str, Any]]
    transcripts: list[dict[str, Any]]
    abort_reason: str | None = None


async def _run_repo(
    repo_path: Path,
    questions: Sequence[Question],
    client: ModelClient,
    *,
    model: str,
    max_turns: int,
    effort: str | None,
    embedding_provider: str | None = None,
    embedding_model: str | None = None,
) -> RepoRun:
    run = RepoRun([], [])
    files = RepoFiles(repo_path)
    errors_in_a_row = 0
    graph_tools = GraphTools(
        repo_path, embedding_provider=embedding_provider, embedding_model=embedding_model,
    )
    async with graph_tools as graph:
        for index, question in enumerate(questions):
            # Alternate which arm goes first so neither always meets a warm
            # cache or a quieter API.
            order = ARMS if index % 2 == 0 else ARMS[::-1]
            for arm in order:
                with_graph = arm == ARM_WITH
                logger.info("  %s [%s]", question.id, arm)
                result = await run_session(
                    client,
                    model=model,
                    system=system_prompt(question.repo, with_graph),
                    toolbox=Toolbox(files, graph if with_graph else None),
                    question=question.question,
                    max_turns=max_turns,
                    effort=effort,
                )
                run.rows.append(_row(question, arm, model, result))
                run.transcripts.append({
                    "repo": question.repo,
                    "question_id": question.id,
                    "arm": arm,
                    "model": model,
                    "status": result.status,
                    "question": question.question,
                    "answer": result.answer,
                    "tool_calls": result.calls,
                })
                errors_in_a_row = errors_in_a_row + 1 if result.status == "error" else 0
                if result.fatal or errors_in_a_row >= MAX_CONSECUTIVE_ERRORS:
                    run.abort_reason = (
                        f"stopped: the model API call failed ({result.error})"
                    )
                    return run
    return run


def run_repo(
    repo_path: Path,
    questions: Sequence[Question],
    client: ModelClient,
    *,
    model: str = DEFAULT_MODEL,
    max_turns: int = DEFAULT_MAX_TURNS,
    effort: str | None = None,
    embedding_provider: str | None = None,
    embedding_model: str | None = None,
) -> RepoRun:
    """Run every question against one prepared checkout, both arms.

    Give *embedding_provider* and *embedding_model* when the graph was
    embedded with them, so the crg arm's searches use those vectors.
    """
    run = asyncio.run(
        _run_repo(
            repo_path, questions, client, model=model, max_turns=max_turns, effort=effort,
            embedding_provider=embedding_provider, embedding_model=embedding_model,
        )
    )
    arm_order = {arm: i for i, arm in enumerate(ARMS)}
    question_order = {q.id: i for i, q in enumerate(questions)}

    def key(item: Mapping[str, Any]) -> tuple[int, int]:
        return question_order[item["question_id"]], arm_order[item["arm"]]

    run.rows.sort(key=key)
    run.transcripts.sort(key=key)
    return run


# ---------------------------------------------------------------------------
# Comparison and summary
# ---------------------------------------------------------------------------


def _sign(delta: float, smaller: str, same: str, larger: str) -> str:
    if delta < 0:
        return smaller
    if delta > 0:
        return larger
    return same


def _cost(value: Any) -> float | None:
    return None if value in ("", None) else float(value)


def compare(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Pair the two arms of each question and say how crg did.

    The outcome for crg comes from the score alone: a loss when its answer
    scored lower, a win when it scored higher, a tie when the scores match.
    Tokens, cost and time are reported beside it, not folded in. A session
    that never reached the API is not a measurement, so its question is
    listed as not compared.
    """
    paired: dict[tuple[str, str], dict[str, Mapping[str, Any]]] = {}
    for row in rows:
        paired.setdefault((row["repo"], row["question_id"]), {})[row["arm"]] = row
    out: list[dict[str, Any]] = []
    for (repo, qid), arms in paired.items():
        base, crg = arms.get(ARM_WITHOUT), arms.get(ARM_WITH)
        entry: dict[str, Any] = {"repo": repo, "question_id": qid}
        if base is None or crg is None:
            entry.update(compared=False, reason="one arm did not run")
            out.append(entry)
            continue
        failed = [r["arm"] for r in (base, crg) if r["status"] == "error"]
        if failed:
            entry.update(compared=False, reason=f"API error in {', '.join(failed)}")
            out.append(entry)
            continue
        score_delta = round(float(crg["score_pct"]) - float(base["score_pct"]), 3)
        token_delta = int(crg["total_tokens"]) - int(base["total_tokens"])
        seconds_delta = round(float(crg["seconds"]) - float(base["seconds"]), 2)
        cost_without, cost_with = _cost(base.get("cost_usd")), _cost(crg.get("cost_usd"))
        cost_delta = (
            None if cost_without is None or cost_with is None
            else round(cost_with - cost_without, 6)
        )
        entry.update(
            compared=True,
            score_without=base["score_pct"],
            score_with=crg["score_pct"],
            score_delta=score_delta,
            tokens_without=base["total_tokens"],
            tokens_with=crg["total_tokens"],
            token_delta=token_delta,
            cost_without=cost_without,
            cost_with=cost_with,
            cost_delta=cost_delta,
            seconds_without=base["seconds"],
            seconds_with=crg["seconds"],
            seconds_delta=seconds_delta,
            score=_sign(score_delta, "worse", "same", "better"),
            tokens=_sign(token_delta, "fewer", "same", "more"),
            cost=None if cost_delta is None else _sign(cost_delta, "less", "same", "more"),
            time=_sign(seconds_delta, "faster", "same", "slower"),
            outcome=_sign(score_delta, "loss", "tie", "win"),
        )
        out.append(entry)
    return out


def aggregate(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Totals per arm, and how many questions crg won, tied and lost.

    Scores, tokens, cost, seconds and tool calls are summed over the compared
    questions only, so both arms are totalled over the same questions. The
    session counts cover every session; the CSV has the cost of each one.
    """
    comparisons = compare(rows)
    compared = [c for c in comparisons if c["compared"]]
    compared_keys = {(c["repo"], c["question_id"]) for c in compared}
    out: dict[str, Any] = {"arms": {}}
    for arm in ARMS:
        arm_rows = [r for r in rows if r["arm"] == arm]
        paired = [r for r in arm_rows if (r["repo"], r["question_id"]) in compared_keys]
        costs = [_cost(r.get("cost_usd")) for r in paired]
        out["arms"][arm] = {
            "sessions": len(arm_rows),
            "measured": sum(1 for r in arm_rows if r["status"] != "error"),
            "answered": sum(1 for r in arm_rows if r["status"] == "ok"),
            "mean_score_pct": (
                round(statistics.mean(float(r["score_pct"]) for r in paired), 3)
                if paired else None
            ),
            "total_tokens": sum(int(r["total_tokens"]) for r in paired),
            "output_tokens": sum(int(r["output_tokens"]) for r in paired),
            "cost_usd": (
                round(sum(c for c in costs if c is not None), 4)
                if paired and None not in costs else None
            ),
            "median_seconds": (
                round(statistics.median(float(r["seconds"]) for r in paired), 2)
                if paired else None
            ),
            "tool_calls": sum(int(r["tool_calls"]) for r in paired),
        }
    out["questions"] = len(comparisons)
    out["compared"] = len(compared)
    out["not_compared"] = len(comparisons) - len(compared)
    for outcome, key in (("win", "wins"), ("tie", "ties"), ("loss", "losses")):
        out[key] = sum(1 for c in compared if c["outcome"] == outcome)
    return out


def _fmt(value: Any) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return str(value)


def _usd(value: float | None) -> str:
    return "-" if value is None else f"${value:.4f}"


def render_summary(
    rows: Sequence[Mapping[str, Any]],
    *,
    model: str,
    day: str,
    build_seconds: Mapping[str, float] | None = None,
) -> str:
    """The markdown summary of a run. Losses get their own section."""
    agg = aggregate(rows)
    comparisons = compare(rows)
    prices = PRICES_PER_MILLION.get(model)
    if prices is None:
        cost_note = f"No list price is known for `{model}`, so cost is left blank."
    else:
        cost_note = (
            "Cost weighs each kind of token by its list price per million: input "
            f"${prices[0]:.2f}, cache writes ${prices[1]:.2f}, cache reads "
            f"${prices[2]:.2f}, output ${prices[3]:.2f}."
        )
    lines = [
        f"# Real-agent evaluation, {day}",
        "",
        f"Model: `{model}`. Answers scored with "
        "`code_review_graph/eval/rubrics/real_agent.yaml`. "
        "Tokens are the API's own counts: input, cache writes, cache reads and "
        f"output, added up. {cost_note}",
        "",
        f"Questions: {agg['questions']}. Compared: {agg['compared']}. "
        f"crg won {agg['wins']}, tied {agg['ties']} and lost {agg['losses']}, "
        "judged on the score alone.",
        "",
        "## Totals by arm",
        "",
        f"Scores, tokens, cost, seconds and tool calls cover the {agg['compared']} "
        "compared questions only, so both arms are totalled over the same questions.",
        "",
        "| Arm | Sessions | Answered | Mean score | Total tokens | Output tokens "
        "| Cost | Median seconds | Tool calls |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm in ARMS:
        a = agg["arms"][arm]
        lines.append(
            f"| {arm} | {a['sessions']} | {a['answered']} | {_fmt(a['mean_score_pct'])} "
            f"| {_fmt(a['total_tokens'])} | {_fmt(a['output_tokens'])} "
            f"| {_usd(a['cost_usd'])} | {_fmt(a['median_seconds'])} "
            f"| {_fmt(a['tool_calls'])} |"
        )
    if build_seconds:
        lines += [
            "",
            "## Graph build",
            "",
            "The with-crg arm needs the graph built once for each checkout; the "
            "without-crg arm does not. That time is not in the seconds above. "
            "It leaves out the clone or fetch, which both arms need.",
            "",
        ]
        lines += [f"- {repo}: {secs:.1f} seconds" for repo, secs in build_seconds.items()]
    lines += [
        "",
        "## Each question",
        "",
        "| Repo | Question | Score without | Score with | Tokens without | Tokens with "
        "| Cost without | Cost with | Seconds without | Seconds with | Outcome for crg |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for c in comparisons:
        if not c["compared"]:
            lines.append(
                f"| {c['repo']} | {c['question_id']} | - | - | - | - | - | - | - | - "
                f"| not compared: {c['reason']} |"
            )
            continue
        lines.append(
            f"| {c['repo']} | {c['question_id']} | {c['score_without']} | {c['score_with']} "
            f"| {_fmt(c['tokens_without'])} | {_fmt(c['tokens_with'])} "
            f"| {_usd(c['cost_without'])} | {_usd(c['cost_with'])} "
            f"| {c['seconds_without']} | {c['seconds_with']} | {c['outcome']} |"
        )
    losses = [c for c in comparisons if c.get("outcome") == "loss"]
    lines += ["", "## Losses", ""]
    if not losses:
        lines.append("None in this run.")
    for c in losses:
        lines.append(
            f"- {c['repo']} / {c['question_id']}: lower score. Score {c['score_without']} "
            f"without crg, {c['score_with']} with. Tokens {_fmt(c['tokens_without'])} "
            f"without, {_fmt(c['tokens_with'])} with."
        )
    statuses = sorted({
        f"{r['repo']} / {r['question_id']} [{r['arm']}]: {r['status']}"
        for r in rows if r["status"] != "ok"
    })
    if statuses:
        lines += ["", "## Sessions that did not end in a normal answer", ""]
        lines += [f"- {s}" for s in statuses]
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def plan(questions: Sequence[Question], *, model: str, max_turns: int) -> str:
    """What a run would do, for ``--dry-run``: no clone, no API call."""
    sessions = len(questions) * len(ARMS)
    repos = sorted({q.repo for q in questions})
    lines = [
        f"Model: {model}",
        f"Repos: {', '.join(repos)}",
        f"Questions: {len(questions)} ({', '.join(q.id for q in questions)})",
        f"Sessions: {sessions} (each question once without crg, once with)",
        f"Model API calls: at most {sessions * max_turns} "
        f"({max_turns} turns per session)",
        f"Needs: --real-agent, {KEY_ENV_VAR}, and the anthropic package",
    ]
    return "\n".join(lines)


def _write_csv(rows: Sequence[Mapping[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(CSV_FIELDS))
        writer.writeheader()
        writer.writerows(rows)


def _write_jsonl(items: Sequence[Mapping[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")


def validate_settings(model: str, max_turns: int, effort: str | None) -> None:
    if not model or not model.strip():
        raise RealAgentEvalError("--model must name a model")
    if max_turns < 1:
        raise RealAgentEvalError("--max-turns must be 1 or more")
    if effort is not None and effort not in EFFORT_LEVELS:
        raise RealAgentEvalError(f"--effort must be one of {', '.join(EFFORT_LEVELS)}")


def run_real_agent_eval(
    *,
    repos: Sequence[str] | None = None,
    question_ids: Sequence[str] | None = None,
    model: str = DEFAULT_MODEL,
    max_turns: int = DEFAULT_MAX_TURNS,
    effort: str | None = None,
    output_dir: str | Path | None = None,
    embed: bool = False,
    embedding_provider: str | None = None,
    embedding_model: str | None = None,
    client: ModelClient | None = None,
    env: Mapping[str, str] | None = None,
    rubric_path: Path = RUBRIC_PATH,
    day: str | None = None,
) -> dict[str, Any]:
    """Run the real-agent evaluation and write its results.

    Without *client* this builds the real one, which first checks the opt-in
    (no CI, a key in ``ANTHROPIC_API_KEY``) before anything is cloned or
    built. Tests pass a fake *client* and never reach the API.

    Writes ``<repo>_real_agent_<day>.csv`` (one row per question and arm),
    ``<repo>_real_agent_<day>.jsonl`` (each question, answer and tool call)
    and ``real_agent_summary_<day>.md``, which also gives how long each graph
    took to build. The clone or fetch is left out: both arms need it.
    """
    from . import runner

    validate_settings(model, max_turns, effort)
    if embed:
        from ..embeddings import tool_model_refusal

        # The crg arm searches through the MCP tools, which may not pick the
        # local model, so a run that names another one would search without
        # the vectors it built and charged to crg.
        refusal = tool_model_refusal(embedding_provider, embedding_model)
        if refusal:
            raise RealAgentEvalError(f"--embed-model {embedding_model}: {refusal}")
    questions = select_questions(load_rubric(rubric_path), repos, question_ids)
    if client is None:
        client = AnthropicModelClient(check_opt_in(os.environ if env is None else env))

    out_dir = Path(output_dir) if output_dir else runner.DEFAULT_OUTPUT
    day = day or date.today().isoformat()
    all_rows: list[dict[str, Any]] = []
    build_seconds: dict[str, float] = {}
    abort_reason: str | None = None
    by_repo: dict[str, list[Question]] = {}
    for question in questions:
        by_repo.setdefault(question.repo, []).append(question)

    for repo_name, repo_questions in by_repo.items():
        logger.info("Real-agent evaluation of %s...", repo_name)
        config = runner.load_config(repo_name)
        # Both arms need the checkout, so only the graph build is timed.
        repo_path = runner.clone_or_update(config).resolve()
        started = time.perf_counter()
        store = runner.build_graph(
            repo_path,
            embed=embed,
            embedding_provider=embedding_provider,
            embedding_model=embedding_model,
        )
        build_seconds[repo_name] = round(time.perf_counter() - started, 2)
        # The crg tools open the graph themselves, as a running server would.
        store.close()
        # Searches must name the provider and model the vectors were made with.
        run = run_repo(
            repo_path, repo_questions, client, model=model, max_turns=max_turns, effort=effort,
            embedding_provider=embedding_provider if embed else None,
            embedding_model=embedding_model if embed else None,
        )
        _write_csv(run.rows, out_dir / f"{repo_name}_real_agent_{day}.csv")
        _write_jsonl(run.transcripts, out_dir / f"{repo_name}_real_agent_{day}.jsonl")
        all_rows.extend(run.rows)
        if run.abort_reason:
            abort_reason = run.abort_reason
            break

    summary_path = out_dir / f"real_agent_summary_{day}.md"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(
        render_summary(all_rows, model=model, day=day, build_seconds=build_seconds),
        encoding="utf-8",
    )
    if abort_reason:
        raise RealAgentEvalError(
            f"{abort_reason}. Results so far are in {summary_path.parent}."
        )
    return {
        "rows": all_rows,
        "comparisons": compare(all_rows),
        "aggregate": aggregate(all_rows),
        "build_seconds": build_seconds,
        "summary_path": summary_path,
    }
