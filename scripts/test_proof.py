#!/usr/bin/env python3
"""Put the test files a pull request changes to the proof.

The ``test-proof`` job in ``.github/workflows/ci.yml`` calls this twice:

``order``
    Runs the changed test files three times, in a random order each time (once
    when more than 15 files changed). A test that needs another one to run
    first, or that passes only now and then, fails here. This part blocks. It
    also says which tests did not run, as a skipped test shows nothing.

``old-code``
    Puts back the package and the scripts as they were before the change, runs
    the same files again, and lists each file where nothing failed. For a bug
    fix, such a file does not show the bug. This part only reports, because a
    new test for behaviour that was always right is welcome too.

Each random order prints its seed. To repeat one by hand::

    uv run --with pytest-randomly python scripts/test_proof.py order \\
        --base "$(git merge-base origin/staging HEAD)" --seed 12345

Exit codes: 0 when nothing blocks, 1 when a changed test failed, 2 when the
check could not be made.
"""

from __future__ import annotations

import argparse
import random
import re
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree

RUNS = 3
MANY_FILES = 15
OLD_CODE = ("code_review_graph", "scripts")

# These need a browser, or releases from PyPI. They have jobs of their own.
NOT_HERE = "not browser and not upgrade"

# pytest's exit code when the selection left no test to run.
NO_TESTS = 5

FAILS = "fails"
PASSES = "passes"
NOT_RUN = "not run"


class CheckError(Exception):
    """The check could not be made, so it says nothing about the tests."""


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args], cwd=repo, capture_output=True,
        text=True, encoding="utf-8", errors="replace", check=False,
    )
    if result.returncode != 0:
        raise CheckError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def changed_tests(repo: Path, base: str) -> list[str]:
    """Return the new and changed ``tests/test_*.py`` files, without the fixtures."""
    changed = git(repo, "diff", "--name-only", "--diff-filter=d", base, "HEAD", "--", "tests")
    return sorted(
        path for path in changed.splitlines() if re.fullmatch(r"tests/test_[^/]+\.py", path)
    )


def pytest_command(tests: list[str], workers: str, *extra: str) -> list[str]:
    return [
        sys.executable, "-m", "pytest", "-q", "-n", workers, "--dist", "loadfile",
        "-m", NOT_HERE, *extra, *tests,
    ]


def junit(report: Path) -> list[str]:
    """Return the options that make pytest write *report*, with the file of each test."""
    return [f"--junitxml={report}", "-o", "junit_family=xunit1"]


def cases(report: Path, tests: list[str]) -> Iterator[tuple[str, ElementTree.Element]]:
    """Yield each test in pytest's JUnit *report* with its file, for the files in *tests*."""
    try:
        root = ElementTree.parse(report).getroot()
    except (FileNotFoundError, ElementTree.ParseError) as exc:
        raise CheckError(f"pytest left no report to read: {exc}") from exc
    for case in root.iter("testcase"):
        # A file that does not import has no "file"; its name is the module.
        path = case.get("file") or (case.get("name") or "").replace(".", "/") + ".py"
        path = path.replace("\\", "/")
        if path in tests:
            yield path, case


def add_summary(path: Path | None, text: str) -> None:
    print(text)
    if path:
        with path.open("a", encoding="utf-8") as summary:
            summary.write(text + "\n")


def random_order(
    repo: Path, tests: list[str], seeds: list[int], workers: str, report: Path
) -> list[int]:
    """Run *tests* once per seed and return the seeds that failed.

    *report* is left holding pytest's JUnit report of the last run.
    """
    failed: list[int] = []
    for seed in seeds:
        print(f"\nrandom order, seed {seed}", flush=True)
        command = pytest_command(
            tests, workers, "-p", "randomly", f"--randomly-seed={seed}", "--tb=short",
            *junit(report),
        )
        code = subprocess.run(command, cwd=repo, check=False).returncode
        if code not in (0, 1, NO_TESTS):
            # 1 is "a test failed". Anything else is a file that does not
            # import, or a run that never started.
            print(f"pytest stopped with exit code {code}", flush=True)
        if code not in (0, NO_TESTS):
            failed.append(seed)
    return failed


def not_run(report: Path, tests: list[str]) -> str:
    """Say which of *tests* skipped or were left out, or nothing if all of them ran."""
    total: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    for path, case in cases(report, tests):
        total[path] += 1
        skip = case.find("skipped")
        # A test that is expected to fail did run, but stands here as skipped.
        if skip is not None and skip.get("type") != "pytest.xfail":
            skipped[path] += 1
    text = ""
    if skipped:
        text += (
            f"\n\n{skipped.total()} of {total.total()} tests skipped, "
            "so this says nothing about them:\n"
        )
        for path in sorted(skipped):
            text += f"\n- `{path}`: {skipped[path]} of {total[path]} skipped"
    left_out = [path for path in tests if not total[path]]
    if left_out:
        text += "\n\nLeft out here; these have a job of their own:\n"
        text += "".join(f"\n- `{path}`" for path in left_out)
    return text


def order(repo: Path, args: argparse.Namespace) -> int:
    tests = changed_tests(repo, args.base)
    title = "## Changed tests in random order\n\n"
    if not tests:
        add_summary(args.summary, title + "No test file changed.")
        return 0
    runs = RUNS if len(tests) <= MANY_FILES else 1
    seeds = args.seed or [random.SystemRandom().randrange(1, 2**31) for _ in range(runs)]
    with tempfile.TemporaryDirectory(prefix="crg-test-proof-") as scratch:
        report = Path(scratch) / "junit.xml"
        failed = random_order(repo, tests, seeds, args.workers, report)
        skips = not_run(report, tests) if report.is_file() else ""
    shown = ", ".join(f"{seed} ({'fail' if seed in failed else 'pass'})" for seed in seeds)
    add_summary(
        args.summary, f"{title}{len(tests)} changed test file(s). Seeds: {shown}.{skips}"
    )
    if failed:
        print(
            f"::error::a changed test fails in random order; repeat it with --seed {failed[0]}"
        )
        return 1
    return 0


def swap_code(repo: Path, out: str, commit: str) -> None:
    """Take out the package and script files of *out* and put in those of *commit*."""
    for path in git(repo, "ls-tree", "-r", "--name-only", out, "--", *OLD_CODE).splitlines():
        (repo / path).unlink(missing_ok=True)
    for folder in OLD_CODE:
        if git(repo, "ls-tree", "--name-only", commit, "--", folder):
            git(repo, "restore", f"--source={commit}", "--worktree", "--", folder)


def file_results(report: Path, tests: list[str]) -> dict[str, str]:
    """Return what happened to each test file, from pytest's JUnit report."""
    counts: dict[str, Counter[str]] = {path: Counter() for path in tests}
    for path, case in cases(report, tests):
        if case.find("failure") is not None or case.find("error") is not None:
            counts[path][FAILS] += 1
        elif case.find("skipped") is None:
            counts[path][PASSES] += 1
    return {
        path: FAILS if seen[FAILS] else PASSES if seen[PASSES] else NOT_RUN
        for path, seen in counts.items()
    }


def run_on_old_code(repo: Path, tests: list[str], base: str, workers: str) -> dict[str, str]:
    """Run *tests* on the code at *base*, then put the new code back."""
    if git(repo, "status", "--porcelain", "--", *OLD_CODE).strip():
        raise CheckError(f"commit your changes to {' and '.join(OLD_CODE)} first")
    with tempfile.TemporaryDirectory(prefix="crg-test-proof-") as scratch:
        report = Path(scratch) / "junit.xml"
        try:
            swap_code(repo, "HEAD", base)
            command = pytest_command(
                tests, workers, "-p", "no:randomly", "--tb=no", "--continue-on-collection-errors",
                *junit(report),
            )
            subprocess.run(command, cwd=repo, check=False)
        finally:
            swap_code(repo, base, "HEAD")
        return file_results(report, tests)


def old_code(repo: Path, args: argparse.Namespace) -> int:
    title = "## Changed tests on the old code\n\n"
    tests = changed_tests(repo, args.base)
    if not tests:
        add_summary(args.summary, title + "No test file changed.")
        return 0
    if not git(repo, "diff", "--name-only", args.base, "HEAD", "--", *OLD_CODE):
        add_summary(args.summary, title + "Only tests changed, so there is no old code to run.")
        return 0
    results = run_on_old_code(repo, tests, args.base, args.workers)
    groups = (
        (FAILS, "Fail without the change, as the test for a fix should:"),
        (PASSES, "Pass without the change too. For a bug fix, such a file does not show the bug:"),
        (NOT_RUN, "Not run here; these have a job of their own:"),
    )
    parts = []
    for kind, heading in groups:
        files = [f"- `{path}`" for path, result in results.items() if result == kind]
        if files:
            parts.append("\n".join([heading, "", *files]))
    add_summary(args.summary, title + "\n\n".join(parts))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="put the changed tests to the proof")
    parser.add_argument("part", choices=("order", "old-code"))
    parser.add_argument("--base", default="HEAD^1", help="commit to compare HEAD with")
    parser.add_argument("--seed", type=int, action="append", help="repeat this order")
    parser.add_argument("--workers", default="auto", help="pytest-xdist workers")
    parser.add_argument("--summary", type=Path, help="also add the result to this file")
    args = parser.parse_args(argv)
    try:
        return (order if args.part == "order" else old_code)(Path.cwd(), args)
    except CheckError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
