#!/usr/bin/env python3
"""Check that the tests run the package lines a pull request changes.

The ``changed-lines`` job in ``.github/workflows/ci.yml`` calls this with the
coverage report of the ``test`` job. It fails only when both are true:

* the tests ran under 85% of the changed lines, and
* they missed more than ten of them.

So a small change is never held up by one hard-to-reach branch. Only lines
Python can run count: comments, blank lines and the later lines of a long
statement do not. The report must hold every changed file, or the check could
not be made; ``[tool.coverage.report]`` in ``pyproject.toml`` sees to that.

To run it by hand::

    uv run pytest -n auto --dist loadfile --cov=code_review_graph --cov-report=xml
    python scripts/changed_lines.py --base "$(git merge-base origin/staging HEAD)"

Exit codes: 0 when the change is covered well enough, 1 when it is not, 2 when
the check could not be made.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

PACKAGE = "code_review_graph"
MIN_PERCENT = 85.0
FREE_MISSES = 10

_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class CheckError(Exception):
    """The check could not be made, so it says nothing about the change."""


@dataclass(frozen=True)
class FileResult:
    """What the tests did with the changed lines of one file."""

    path: str
    ran: tuple[int, ...]
    missed: tuple[int, ...]


def parse_diff(text: str) -> dict[str, set[int]]:
    """Return ``{path: new line numbers}`` from ``git diff --unified=0`` output.

    The body of each hunk is skipped by its line count, so a changed line that
    looks like a diff header is never read as one.
    """
    changed: dict[str, set[int]] = {}
    path: str | None = None
    skip = 0
    for line in text.split("\n"):
        if skip and line[:1] in ("+", "-"):
            skip -= 1
            continue
        if line.startswith("+++ "):
            name = line[4:].rstrip("\t")
            path = name[2:] if name.startswith("b/") else None
            continue
        hunk = _HUNK.match(line)
        if hunk is None:
            continue
        old = int(hunk[1]) if hunk[1] is not None else 1
        start = int(hunk[2])
        new = int(hunk[3]) if hunk[3] is not None else 1
        skip = old + new
        if path is not None:
            changed.setdefault(path, set()).update(range(start, start + new))
    return changed


def changed_lines(repo: Path, base: str) -> dict[str, set[int]]:
    """Return the lines of the package that differ between *base* and HEAD."""
    command = [
        "git", "-c", "core.quotePath=false", "diff", "--unified=0", "--no-color",
        "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
        "--diff-filter=d", "--find-renames", base, "HEAD", "--", f"{PACKAGE}/*.py",
    ]
    result = subprocess.run(
        command, cwd=repo, capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False,
    )
    if result.returncode != 0:
        raise CheckError(f"git diff failed: {result.stderr.strip()}")
    return parse_diff(result.stdout)


def read_coverage(report: Path) -> dict[str, dict[int, bool]]:
    """Return ``{path: {line: did it run}}`` from a ``coverage xml`` report."""
    try:
        root = ElementTree.parse(report).getroot()
    except FileNotFoundError as exc:
        raise CheckError(f"there is no coverage report at {report}") from exc
    except ElementTree.ParseError as exc:
        raise CheckError(f"{report} is not a coverage report: {exc}") from exc
    lines: dict[str, dict[int, bool]] = {}
    for entry in root.iter("class"):
        # Names in the report are relative to the package folder.
        path = f"{PACKAGE}/{(entry.get('filename') or '').replace(chr(92), '/')}"
        seen = lines.setdefault(path, {})
        for line in entry.iter("line"):
            seen[int(line.get("number", "0"))] = int(line.get("hits", "0")) > 0
    if not any(lines.values()):
        raise CheckError(f"{report} holds no lines")
    return lines


def compare(
    changed: dict[str, set[int]], coverage: dict[str, dict[int, bool]]
) -> list[FileResult]:
    """Return the result for each file with a changed line that Python can run."""
    unmeasured = sorted(set(changed) - set(coverage))
    if unmeasured:
        raise CheckError(
            f"the coverage report has no data for {', '.join(unmeasured)}, "
            "so nobody can tell whether the tests run it"
        )
    results: list[FileResult] = []
    for path in sorted(changed):
        lines = coverage[path]
        ran = tuple(sorted(n for n in changed[path] if lines.get(n) is True))
        missed = tuple(sorted(n for n in changed[path] if lines.get(n) is False))
        if ran or missed:
            results.append(FileResult(path, ran, missed))
    return results


def ranges(numbers: tuple[int, ...]) -> str:
    """Write line numbers the short way: ``3, 7-9``."""
    parts: list[str] = []
    start = previous = None
    for number in [*numbers, None]:
        if start is not None and previous is not None and number != previous + 1:
            parts.append(str(start) if start == previous else f"{start}-{previous}")
            start = None
        if start is None:
            start = number
        previous = number
    return ", ".join(parts)


def verdict(ran: int, missed: int) -> bool:
    """Whether the change is covered well enough."""
    if missed <= FREE_MISSES:
        return True
    return 100.0 * ran / (ran + missed) >= MIN_PERCENT


def render(results: list[FileResult]) -> tuple[bool, str]:
    """Return the verdict and the report for the job summary, in Markdown."""
    ran = sum(len(result.ran) for result in results)
    missed = sum(len(result.missed) for result in results)
    total = ran + missed
    ok = verdict(ran, missed)
    lines = ["## Changed lines the tests run", ""]
    if not total:
        lines.append("This pull request changes no line of the package that Python runs.")
    else:
        lines.append(
            f"**{'Pass' if ok else 'Fail'}.** The tests run {ran} of the {total} changed "
            f"lines ({100.0 * ran / total:.1f}%) and miss {missed}."
        )
        lines.append("")
        lines.append(
            f"This fails only under {MIN_PERCENT:.0f}% with more than {FREE_MISSES} "
            "lines missed."
        )
    if missed:
        lines += ["", "| File | Lines no test runs |", "| --- | --- |"]
        lines += [
            f"| `{result.path}` | {ranges(result.missed)} |"
            for result in results
            if result.missed
        ]
    return ok, "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="check the changed lines are tested")
    parser.add_argument("--base", default="HEAD^1", help="commit to compare HEAD with")
    parser.add_argument("--coverage", default="coverage.xml", type=Path)
    parser.add_argument("--summary", type=Path, help="also add the report to this file")
    args = parser.parse_args(argv)
    try:
        results = compare(changed_lines(Path.cwd(), args.base), read_coverage(args.coverage))
    except CheckError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 2
    ok, report = render(results)
    print(report)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as summary:
            summary.write(report)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
