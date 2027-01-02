#!/usr/bin/env python3
"""List the tests whose answer changed between runs of the suite.

``.github/workflows/nightly.yml`` runs the suite three times, each in another
random order, and hands the three junit reports to this script:

    python scripts/flaky_report.py run-1.xml run-2.xml run-3.xml --summary out.md

A test that passes in one order and fails in another depends on what ran
before it. The report lists each such test with its answer in every run. It
lists apart the tests that failed in every run: those are broken, not flaky.

Exit codes: 0 when every run agrees and nothing failed, 1 when an answer
changed, a test failed, or a run wrote no report or one that holds no test,
2 on a usage problem.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

PASSED = "passed"
FAILED = "failed"
SKIPPED = "skipped"
XFAILED = "xfailed"
ABSENT = "did not run"

# A night with a broken fixture can change thousands of answers. The summary
# page has a size limit, so the lists stop here and say how many are left.
MAX_LISTED = 50


class ReportError(Exception):
    """The junit report is missing or cannot be read."""


def read_report(path: Path) -> dict[str, str]:
    """Return each test in a junit report with its answer.

    A report with a document type is refused, as pytest never writes one and
    it is the only way an entity could reach the parser.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ReportError(f"{path.name} cannot be read: {exc.strerror}") from exc
    lowered = text.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        raise ReportError(f"{path.name} declares a document type")
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as exc:
        raise ReportError(f"{path.name} is not well formed: {exc}") from exc
    answers: dict[str, str] = {}
    for case in root.iter("testcase"):
        name = f"{case.get('classname', '')}::{case.get('name', '')}".strip(":")
        if case.find("failure") is not None or case.find("error") is not None:
            answer = FAILED
        elif (skipped := case.find("skipped")) is not None:
            answer = XFAILED if skipped.get("type") == "pytest.xfail" else SKIPPED
        else:
            answer = PASSED
        # A test can be written twice, once for the call and once for its
        # teardown. A failure in either is a failure.
        if answers.get(name) != FAILED:
            answers[name] = answer
    return answers


@dataclass
class Comparison:
    """What differs between the runs."""

    changed: dict[str, list[str]] = field(default_factory=dict)
    always_failed: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.changed and not self.always_failed


def compare(runs: list[dict[str, str]]) -> Comparison:
    """Sort every test into: agreed, changed its answer, or failed every time."""
    result = Comparison()
    for name in sorted(set().union(*runs)):
        answers = [run.get(name, ABSENT) for run in runs]
        if len(set(answers)) > 1:
            result.changed[name] = answers
        elif answers[0] == FAILED:
            result.always_failed.append(name)
    return result


def _code(name: str) -> str:
    """A test name that cannot close its own code span or start a new line."""
    return "".join(ch for ch in name if ch.isprintable()).replace("`", "'")[:300]


def _listed(lines: list[str]) -> list[str]:
    if len(lines) <= MAX_LISTED:
        return lines
    return [*lines[:MAX_LISTED], f"- and {len(lines) - MAX_LISTED} more"]


def render(
    runs: list[dict[str, str]], result: Comparison, unread: dict[int, str] | None = None
) -> str:
    """The report in Markdown. ``unread`` maps a run's number to why it has no answers."""
    unread = unread or {}
    numbers = [n for n in range(1, len(runs) + len(unread) + 1) if n not in unread]
    lines = [
        f"## The suite in random order, {len(runs) + len(unread)} runs",
        "",
        "| Run | Tests | Passed | Failed | Skipped |",
        "| --- | ----- | ------ | ------ | ------- |",
    ]
    for number, run in zip(numbers, runs, strict=True):
        answers = list(run.values())
        lines.append(
            f"| {number} | {len(answers)} | {answers.count(PASSED)} | {answers.count(FAILED)} "
            f"| {answers.count(SKIPPED)} |"
        )
    lines.append("")
    for number, reason in sorted(unread.items()):
        lines.append(f"Run {number} gave no answers: {_code(reason)}.")
    if unread:
        lines.append("")
    lines += [f"### Tests whose answer changed: {len(result.changed)}", ""]
    lines += _listed(
        [f"- `{_code(name)}`: {', '.join(answers)}" for name, answers in result.changed.items()]
    )
    lines += ["", f"### Tests that failed in every run: {len(result.always_failed)}", ""]
    lines += _listed([f"- `{_code(name)}`" for name in result.always_failed])
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("reports", nargs="+", type=Path, help="one junit report for each run")
    parser.add_argument("--summary", type=Path, help="also add the report to this file")
    args = parser.parse_args(argv)
    if len(args.reports) < 2:
        print("flaky_report: give at least two reports to compare", file=sys.stderr)
        return 2
    runs: list[dict[str, str]] = []
    unread: dict[int, str] = {}
    for number, path in enumerate(args.reports, start=1):
        try:
            answers = read_report(path)
            # pytest writes a report even when it ran nothing, for example
            # when it could not collect the suite. That is not a clean run.
            if not answers:
                raise ReportError(f"{path.name} holds no test")
            runs.append(answers)
        except ReportError as exc:
            unread[number] = str(exc)
    result = compare(runs) if runs else Comparison()
    text = render(runs, result, unread)
    sys.stdout.write(text)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(text)
    return 0 if result.clean and not unread else 1


if __name__ == "__main__":
    sys.exit(main())
