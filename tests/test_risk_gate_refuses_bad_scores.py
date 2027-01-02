"""The risk gate fails on a score that is not a number from 0 to 1.

``scripts/render_pr_comment.py`` reads the report ``detect-changes`` prints
and, with ``--fail-on-risk``, fails the job when the overall risk reaches a
level. These tests hold it to three rules:

- with the gate set, a score that is not a number from 0 to 1 fails the gate
  (exit 3): NaN used to pass it, as NaN is not above any level;
- the comment says the risk is unknown, and never prints ``inf`` or ``nan``;
- a score that is not a number gives that report, not a traceback.

They ran only in the opt-in ``action_e2e`` suite before, as expected
failures. These run in the default suite.
"""

from __future__ import annotations

import importlib.util
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "render_pr_comment.py"

_spec = importlib.util.spec_from_file_location("render_pr_comment_gate", SCRIPT)
assert _spec is not None and _spec.loader is not None
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)

UNKNOWN = "**Overall risk: unknown**"

# JSON text for the score, and why it is not a score. Python's json module
# reads Infinity and NaN, and 1e999 is too large for a float, so it reads as
# infinity too.
BAD_SCORES = [
    pytest.param("NaN", id="nan"),
    pytest.param("Infinity", id="infinity"),
    pytest.param("-Infinity", id="minus-infinity"),
    pytest.param("1e999", id="too-large-for-a-float"),
    pytest.param("1" + "0" * 400, id="too-large-an-integer"),
    pytest.param("1.01", id="just-above-one"),
    pytest.param("7", id="above-one"),
    pytest.param("-0.01", id="just-below-zero"),
    pytest.param("-3", id="below-zero"),
    pytest.param('"0.9"', id="number-as-text"),
    pytest.param('"not-a-number"', id="text"),
    pytest.param("true", id="true"),
    pytest.param("false", id="false"),
    pytest.param("null", id="null"),
    pytest.param("[0.9]", id="list"),
    pytest.param('{"a": 1}', id="object"),
]

GOOD_SCORES = [
    # (JSON text, exit code for --fail-on-risk high, for critical)
    pytest.param("0", 0, 0, id="zero"),
    pytest.param("0.0", 0, 0, id="zero-float"),
    pytest.param("0.69", 0, 0, id="under-high"),
    pytest.param("0.7", 3, 0, id="at-high"),
    pytest.param("0.84", 3, 0, id="under-critical"),
    pytest.param("0.85", 3, 3, id="at-critical"),
    pytest.param("1", 3, 3, id="one"),
    pytest.param("1.0", 3, 3, id="one-float"),
]


def _report_text(score: str | None) -> str:
    """A report as JSON text, with the overall score written as given."""
    rest = (
        '"changed_functions": [], "review_priorities": [], '
        '"test_gaps": [], "affected_flows": []'
    )
    if score is None:
        return "{" + rest + "}"
    return '{"risk_score": ' + score + ", " + rest + "}"


def _run(tmp_path: Path, text: str, *args: str) -> tuple[int, str]:
    """Run the script in this process; return its exit code and the comment."""
    source = tmp_path / "report.json"
    source.write_text(text, encoding="utf-8")
    out = tmp_path / "comment.md"
    code = render.main(["--input", str(source), "--output", str(out), *args])
    return code, out.read_text(encoding="utf-8") if out.exists() else ""


# ---------------------------------------------------------------------------
# Fix 1: the gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["high", "critical"])
@pytest.mark.parametrize("score", BAD_SCORES)
def test_gate_fails_on_a_score_that_is_not_from_0_to_1(
    tmp_path: Path, score: str, level: str
):
    code, _ = _run(tmp_path, _report_text(score), "--fail-on-risk", level, "--quiet")
    assert code == 3


@pytest.mark.parametrize("level", ["high", "critical"])
def test_gate_fails_on_a_report_with_no_score(tmp_path: Path, level: str):
    code, _ = _run(tmp_path, _report_text(None), "--fail-on-risk", level, "--quiet")
    assert code == 3


@pytest.mark.parametrize("score", BAD_SCORES)
def test_gate_says_why_it_failed(tmp_path: Path, score: str, caplog):
    with caplog.at_level("ERROR", logger="render_pr_comment"):
        code, _ = _run(tmp_path, _report_text(score), "--fail-on-risk", "high", "--quiet")
    assert code == 3
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1, messages
    assert messages[0].startswith(
        "Risk gate failed: the overall risk score is not a number from 0 to 1 (got "
    ), messages[0]
    assert "\n" not in messages[0]


@pytest.mark.parametrize("score", BAD_SCORES)
def test_without_the_gate_a_bad_score_does_not_fail_the_step(tmp_path: Path, score: str):
    code, body = _run(tmp_path, _report_text(score))
    assert code == 0
    assert UNKNOWN in body


@pytest.mark.parametrize(("score", "high", "critical"), GOOD_SCORES)
def test_gate_still_reads_every_real_score(
    tmp_path: Path, score: str, high: int, critical: int
):
    text = _report_text(score)
    assert _run(tmp_path, text, "--fail-on-risk", "high", "--quiet")[0] == high
    assert _run(tmp_path, text, "--fail-on-risk", "critical", "--quiet")[0] == critical
    code, body = _run(tmp_path, text)
    assert code == 0
    assert UNKNOWN not in body
    assert f"**Overall risk: {float(score):.2f} (" in body


def test_not_analysed_still_comes_before_the_gate(tmp_path: Path):
    """Output that is not a report is exit 4, whatever the gate is set to."""
    code, _ = _run(tmp_path, "fatal: not a git repository", "--fail-on-risk", "high", "--quiet")
    assert code == 4


def test_a_clean_tree_still_passes_the_gate(tmp_path: Path):
    code, _ = _run(tmp_path, "No changes detected.\n", "--fail-on-risk", "high", "--quiet")
    assert code == 0


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_the_gate_step_fails_as_the_action_runs_it(tmp_path: Path, literal: str):
    """The same check through a child process, as the Action's gate step runs it."""
    source = tmp_path / "report.json"
    source.write_text(_report_text(literal), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT), "--input", str(source),
            "--fail-on-risk", "high", "--quiet",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 3, result.stderr
    assert "Traceback" not in result.stderr
    assert "Risk gate failed: the overall risk score is not a number from 0 to 1" in (
        result.stderr
    )


# ---------------------------------------------------------------------------
# Fix 1 and 2: the comment
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("score", BAD_SCORES)
def test_comment_says_the_risk_is_unknown(tmp_path: Path, score: str):
    code, body = _run(tmp_path, _report_text(score))
    assert code == 0
    lines = body.splitlines()
    assert lines[4].startswith(UNKNOWN + " — 0 changed function(s)/class(es), ")
    assert (
        "> The report's overall risk score is not a number from 0 to 1, so the "
        "risk level is not known. This is not an all-clear."
    ) in lines
    assert "inf" not in body.lower()
    assert "nan" not in body.lower()
    assert "LOW" not in body and "CRITICAL" not in body


def test_score_reads_numbers_from_0_to_1_and_nothing_else():
    assert render._score(0) == 0.0
    assert render._score(1) == 1.0
    assert render._score(0.25) == 0.25
    for bad in (
        None, True, False, "0.5", "", [], {}, math.nan, math.inf, -math.inf,
        -0.0001, 1.0001, 10**400,
    ):
        assert render._score(bad) is None, bad


BAD_ROW_SCORES: list[Any] = [
    "not-a-number", {"a": 1}, [1], True, math.nan, math.inf, -math.inf, 4, -1,
]


@pytest.mark.parametrize("bad", BAD_ROW_SCORES, ids=repr)
def test_a_bad_score_in_a_row_shows_as_a_question_mark(bad: Any):
    entry = {
        "name": "f",
        "qualified_name": "src/a.py::f",
        "file_path": "src/a.py",
        "line_start": 3,
        "risk_score": bad,
    }
    removed = {"qualified_name": "src/a.py::gone", "file": "src/a.py", "risk_score": bad}
    body = render.render_markdown(
        {
            "risk_score": 0.2,
            "changed_functions": [entry],
            "review_priorities": [entry],
            "removed_symbols": [removed],
            "test_gaps": [],
            "affected_flows": [{"name": "flow", "criticality": bad}],
        }
    )
    assert "| ? | ? | src/a.py::f | src/a.py:3 | yes |" in body
    assert "| ? | ? | src/a.py::gone | src/a.py | nothing found |" in body
    assert "- **flow** — criticality n/a, ? node(s) across ? file(s)" in body
    assert "**Overall risk: 0.20 (LOW)**" in body
    assert "inf" not in body.lower()
    assert "nan" not in body.lower()


def test_a_row_with_no_score_still_shows_zero():
    entry = {"qualified_name": "src/a.py::f", "file_path": "src/a.py"}
    body = render.render_markdown(
        {"risk_score": 0.1, "changed_functions": [entry], "review_priorities": [entry]}
    )
    assert "| 0.00 | low | src/a.py::f | src/a.py | yes |" in body


@pytest.mark.parametrize("bad", BAD_ROW_SCORES, ids=repr)
def test_a_bad_score_in_the_details_does_not_stop_the_comment(bad: Any):
    report = {
        "risk_score": 0.2,
        "details": {
            "risk": [
                {
                    "qualified_name": "src/a.py::f",
                    "risk_score": bad,
                    "signals": {
                        "flows": {"score": bad, "count": 2},
                        "tests": {"score": 0.25, "count": 0},
                    },
                }
            ]
        },
    }
    body = render.render_markdown(report, details=("risk",))
    assert "- **src/a.py::f** (?): no tests +0.25" in body
    assert "inf" not in body.lower()
    assert "nan" not in body.lower()


@pytest.mark.parametrize(
    "savings",
    [
        {"saved_tokens": "many", "saved_percent": 10},
        {"saved_tokens": 100, "saved_percent": "ten"},
        {"saved_tokens": math.inf, "saved_percent": 10},
        {"saved_tokens": 100, "saved_percent": math.nan},
        {"extra_tokens": [1], "extra_percent": 10},
    ],
    ids=repr,
)
def test_token_counts_that_are_not_numbers_are_left_out(savings: dict[str, Any]):
    body = render.render_markdown({"risk_score": 0.1, "context_savings": savings})
    assert "Token savings" not in body
    assert "Token overhead" not in body
    assert "**Overall risk: 0.10 (LOW)**" in body


def test_real_token_counts_are_still_shown():
    body = render.render_markdown(
        {"risk_score": 0.1, "context_savings": {"saved_tokens": 1234.0, "saved_percent": 56}}
    )
    assert "**Token savings:** this graph-backed report used ~1,234 fewer tokens (~56%)" in body


def test_a_zero_with_a_minus_sign_shows_as_zero(tmp_path: Path):
    code, body = _run(tmp_path, _report_text("-0.0"), "--fail-on-risk", "high")
    assert code == 0
    assert "**Overall risk: 0.00 (LOW)**" in body
    assert "-0.00" not in body


@pytest.mark.parametrize(
    "text",
    [
        _report_text("1" * 5000),
        '{"risk_score": 0.1, "deep": ' + "[" * 100_000 + "]" * 100_000 + "}",
    ],
    ids=["a-score-of-5000-digits", "nested-100000-deep"],
)
@pytest.mark.parametrize("level", ["none", "high"])
def test_a_report_too_large_to_read_counts_as_not_analysed(
    tmp_path: Path, text: str, level: str
):
    """These ended in a traceback; exit code 4 says the risk is not known."""
    assert render.load_report(text) is None
    code, body = _run(tmp_path, text, "--fail-on-risk", level)
    assert code == 4
    assert body == render._artifact_text(render.render_not_analyzed(text))


def test_a_row_that_is_not_an_object_is_left_out():
    entry = {
        "qualified_name": "src/a.py::f", "file": "src/a.py", "line_start": 1,
        "risk_score": 0.2,
    }
    flow = {"name": "flow", "criticality": 0.5, "node_count": math.nan, "file_count": {"a": 1}}
    body = render.render_markdown(
        {
            "risk_score": 0.2,
            "changed_functions": [entry, "text", None],
            "review_priorities": ["text", 3, entry, [entry]],
            "test_gaps": [None, "text"],
            "affected_flows": [7, flow, {"name": "two", "node_count": 2.0, "file_count": True}],
        }
    )
    assert "**Overall risk: 0.20 (LOW)** — 1 changed function(s)/class(es)" in body
    assert body.count("| src/a.py::f |") == 1
    assert "- **flow** — criticality 0.50, ? node(s) across ? file(s)" in body
    assert "- **two** — criticality n/a, 2 node(s) across ? file(s)" in body
    assert "nan" not in body and "{'a': 1}" not in body


def test_the_report_fixture_is_valid_json_with_a_score():
    """Teeth: the good path above reads a real score out of a real report."""
    fixture = REPO_ROOT / "tests" / "fixtures" / "detect_changes_sample.json"
    report = json.loads(fixture.read_text(encoding="utf-8"))
    assert render._score(report["risk_score"]) == report["risk_score"]
