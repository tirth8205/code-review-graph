#!/usr/bin/env python3
"""List what has merged since the last release, for the release rhythm.

    git fetch origin --tags
    uv run python scripts/unreleased_summary.py --ref origin/staging

It prints Markdown you can paste into the release pull request:

* the ``## [Unreleased]`` notes in ``CHANGELOG.md``, as the file is in ``--ref``;
* each pull request on the first-parent line of ``LAST_TAG..REF``, grouped by
  the kind of change its title names (``fix:``, ``feat:`` and so on), or else
  by the first part of its branch name (``fix/...``). A merge batch, a
  promotion (a merge from ``staging``, ``testing`` or ``main`` that brings in
  pull requests), or a merge that names no pull request is opened up, so what
  it brings in is listed in its place;
* whether a patch release is due, by the rhythm in docs/RELEASING.md.

The last tag is the newest ``vX.Y.Z`` or ``vX.Y.Z.W`` tag by version number;
``--since`` picks another one. The script only reads: it runs read-only git
commands and never fetches (not even a file a partial clone lacks), tags,
merges or writes. It exits 2 when a ref is wrong or git fails.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# The rhythm in docs/RELEASING.md: a patch release 1 to 2 weeks after the last one.
RHYTHM_MIN_DAYS = 7
RHYTHM_MAX_DAYS = 14

# The only git subcommands this script runs. None of them writes.
READ_ONLY_GIT = frozenset({"cat-file", "for-each-ref", "log", "rev-parse"})
# No transport may be used, as in code_review_graph/git_runner.py, so a partial
# clone never fetches a missing object: git fails instead. A repository's own
# protocol.<name>.allow wins over protocol.allow, so each transport is named.
_TRANSPORTS = ("file", "git", "ssh", "http", "https", "ftp", "ftps", "ext")
GIT_CONFIG = (
    "log.showSignature=false",
    "protocol.allow=never",
    *(f"protocol.{name}.allow=never" for name in _TRANSPORTS),
)

RELEASE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?$")
_MERGE_PR = re.compile(r"^Merge pull request #(\d+) from [^/\s]+/(\S+)")
_MERGE_SHORT = re.compile(r"^Merge #(\d+):\s*(.+)$")  # one pull request inside a merge batch
_SQUASHED = re.compile(r"^(.+?)\s+\(#(\d+)\)$")
_KIND = re.compile(r"^(\w+)(?:\([^)]*\))?!?:\s")
_BATCH = re.compile(r"^Merge batch\b", re.IGNORECASE)
_UNRELEASED = re.compile(r"^##\s+\[?Unreleased\]?", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

LONG_LIVED = frozenset({"staging", "testing", "main"})
GROUPS = {
    "feat": "Features", "fix": "Fixes", "perf": "Speed", "docs": "Docs", "test": "Tests",
    "build": "Build and CI", "ci": "Build and CI", "chore": "Chores", "refactor": "Chores",
    "revert": "Reverts", "release": "Releases",
}
OTHER = "Other"
ORDER = [*dict.fromkeys(GROUPS.values()), OTHER]


class SummaryError(Exception):
    """A problem printed as one ``Error:`` line, with exit code 2."""


@dataclass
class Entry:
    """One merged pull request, or one commit made straight on the branch."""

    pr: int | None
    title: str
    short: str
    group: str


def clean(text: str) -> str:
    """One line with no control characters."""
    return " ".join(_CONTROL.sub(" ", text).split())


def plural(count: int, word: str, words: str | None = None) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {words or word + 's'}"


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a read-only git command in ``repo``."""
    if not args or args[0] not in READ_ONLY_GIT:
        raise SummaryError(f"refusing to run git {args[:1]}: this script only reads")
    try:
        result = subprocess.run(
            ["git", *(part for item in GIT_CONFIG for part in ("-c", item)), *args],
            cwd=repo,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SummaryError(f"git {args[0]} failed: {exc}") from exc
    if check and result.returncode != 0:
        raise SummaryError(f"git {args[0]} failed: {clean(result.stderr)}")
    return result


def resolve(repo: Path, ref: str) -> str:
    """The commit id ``ref`` names."""
    if not ref or ref.startswith("-"):
        raise SummaryError(f"{ref!r} is not a git ref")
    result = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if result.returncode != 0 or not result.stdout.strip():
        raise SummaryError(f"{ref!r} does not name a commit in {repo}")
    return result.stdout.strip()


def last_release_tag(repo: Path) -> str | None:
    """The newest ``vX.Y.Z`` or ``vX.Y.Z.W`` tag by version number."""
    names = git(repo, "for-each-ref", "--format=%(refname:strip=2)", "refs/tags").stdout
    tags = []
    for name in names.split():
        match = RELEASE_TAG.match(name)
        if match:
            tags.append((tuple(int(part or 0) for part in match.groups()), name))
    return max(tags)[1] if tags else None


def parse(subject: str, body: str) -> tuple[int | None, str, str | None]:
    """The pull request number, title and branch a first-parent commit names."""
    subject = clean(subject)
    first_line = next((clean(line) for line in body.splitlines() if line.strip()), "")
    if match := _MERGE_PR.match(subject):
        return int(match[1]), first_line or match[2], match[2]
    if match := _MERGE_SHORT.match(subject):
        return int(match[1]), match[2], None
    if match := _SQUASHED.match(subject):
        return int(match[2]), match[1], None
    return None, subject, None


def group_of(title: str, branch: str | None) -> str:
    """The group a title's kind names, or else the first part of its branch name."""
    match = _KIND.match(title)
    if match:
        return GROUPS.get(match[1].lower(), OTHER)
    if branch:
        return GROUPS.get(branch.split("/", 1)[0].lower(), OTHER)
    return OTHER


def merged(repo: Path, since: str | None, ref: str) -> list[Entry]:
    """The pull requests and commits on the first-parent line of ``since..ref``.

    A merge that is a batch or names no pull request is opened up: what it
    brings in is listed in its place, less what the line already has. So is a
    merge from a ``staging``, ``testing`` or ``main`` branch that brings in
    pull requests: that is a promotion. One that brings in only plain commits
    is a pull request from a fork's ``main``, so it stays one entry.
    """

    def walk(start: str, stop: list[str]) -> list[Entry]:
        entries: list[Entry] = []
        out = git(
            repo, "log", "--first-parent", "--no-color", "-z",
            "--format=%h%x1f%P%x1f%s%x1f%b", start, *stop, "--",
        ).stdout
        for record in filter(None, out.split("\x00")):
            short, parents, subject, body = record.strip("\n").split("\x1f", 3)
            pr, title, branch = parse(subject, body)
            heads = parents.split()
            opened = pr is None or bool(_BATCH.match(title))
            if len(heads) > 1 and (opened or branch in LONG_LIVED):
                inner = walk(heads[1], [*stop, f"^{heads[0]}"])
                if opened or any(entry.pr is not None for entry in inner):
                    entries += inner
                    continue
            entries.append(Entry(pr, title, short, group_of(title, branch)))
        return entries

    return walk(ref, [f"^{since}"] if since else [])


def unreleased_section(text: str) -> str | None:
    """The text under ``## [Unreleased]``, or ``None`` when there is no such heading."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if _UNRELEASED.match(line)), None)
    if start is None:
        return None
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines)
    )
    return "\n".join(lines[start + 1 : end]).strip()


def fixed_notes(section: str) -> int:
    """How many list items the ``### Fixed`` heading holds."""
    count, in_fixed = 0, False
    for line in section.splitlines():
        if line.startswith("### "):
            in_fixed = line[4:].strip().lower().startswith("fix")
        elif in_fixed and line.startswith(("- ", "* ")):
            count += 1
    return count


def rhythm(
    tag: str | None, made: date | None, fixes: int, notes: int, others: int, today: date
) -> str:
    """Whether a patch release is due, by the rhythm in docs/RELEASING.md."""
    if tag is None or made is None:
        return "No vX.Y.Z tag was found. Run `git fetch origin --tags` and try again."
    days = max(0, (today - made).days)
    due_from = made + timedelta(days=RHYTHM_MIN_DAYS)
    due_by = made + timedelta(days=RHYTHM_MAX_DAYS)
    found = (
        f"{plural(fixes, 'fix', 'fixes')} merged and "
        f"{plural(notes, 'note')} under Fixed in the CHANGELOG"
    )
    age = f"{tag} is {plural(days, 'day')} old"
    if not fixes and not notes:
        message = f"No fixes have merged since {tag}, so no patch release is needed yet."
    elif days < RHYTHM_MIN_DAYS:
        message = f"Not due yet: {found}. {age}: ship between {due_from} and {due_by}."
    elif days <= RHYTHM_MAX_DAYS:
        message = f"A patch release is due: {found}, and {age}. Ship it by {due_by}."
    else:
        message = (
            f"A patch release is overdue: {found}, and {age}, "
            "past the 2 weeks the rhythm allows."
        )
    if others:
        message += (
            f" Check the {plural(others, 'change')} under {OTHER} by hand:"
            " a fix there is not counted."
        )
    return message


def summarise(repo: Path, ref: str = "HEAD", since: str | None = None,
              today: date | None = None) -> str:
    """The summary as Markdown."""
    ref_sha = resolve(repo, ref)
    tag = since if since is not None else last_release_tag(repo)
    since_sha = resolve(repo, tag) if tag else None
    made = None
    if since_sha:
        made = datetime.fromisoformat(
            git(repo, "log", "-1", "--format=%cI", since_sha, "--").stdout.strip()
        ).astimezone(timezone.utc).date()
    entries = merged(repo, since_sha, ref_sha)
    # In a partial clone the file may not be here; git then fails, as it may not fetch.
    blob = git(repo, "cat-file", "blob", f"{ref_sha}:CHANGELOG.md", check=False)
    section = unreleased_section(blob.stdout) if blob.returncode == 0 else None
    today = today or datetime.now(timezone.utc).date()

    lines = [f"# Unreleased on {ref}" + (f" since {tag}" if tag else ""), ""]
    if made is not None:
        days = max(0, (today - made).days)
        lines += [f"Last release: {tag}, {made} ({plural(days, 'day')} ago).", ""]
    else:
        lines += [f"No vX.Y.Z tag was found: every commit on {ref} is listed.", ""]
    notes_text = section or (
        "(none)" if blob.returncode == 0 else f"(none: git could not read CHANGELOG.md in {ref})"
    )
    lines += ["## CHANGELOG [Unreleased]", "", notes_text, ""]

    lines += [f"## Merged ({len(entries)})", ""]
    for name in ORDER:
        group = [entry for entry in entries if entry.group == name]
        if not group:
            continue
        lines += [f"### {name} ({len(group)})", ""]
        if name == OTHER:
            lines += ["These name no kind of change: check them for fixes.", ""]
        for entry in group:
            number = f"#{entry.pr} " if entry.pr is not None else ""
            lines.append(f"- {number}{entry.title} ({entry.short})")
        lines.append("")

    fixes = sum(1 for entry in entries if entry.group == GROUPS["fix"])
    others = sum(1 for entry in entries if entry.group == OTHER)
    notes = fixed_notes(section or "")
    lines += ["## Release rhythm", "", rhythm(tag, made, fixes, notes, others, today)]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="unreleased_summary.py",
        description="List what has merged since the last release tag. Reads only.",
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="the git repository")
    parser.add_argument("--ref", default="HEAD", help="the branch to summarise (default: HEAD)")
    parser.add_argument("--since", help="the tag to start from (default: the newest vX.Y.Z)")
    args = parser.parse_args(argv)
    try:
        print(summarise(args.repo, args.ref, args.since), end="")
    except SummaryError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
