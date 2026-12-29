"""scripts/unreleased_summary.py lists what has merged since the last release.

It feeds the release rhythm in docs/RELEASING.md: a patch release every 1 to 2
weeks when fixes have merged. Each test builds a small git repository in a
temporary folder, with its own empty git config, and runs the script on it.
Added in PR #1346.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "unreleased_summary.py"

_spec = importlib.util.spec_from_file_location("unreleased_summary", SCRIPT)
assert _spec is not None and _spec.loader is not None
summary = importlib.util.module_from_spec(_spec)
sys.modules["unreleased_summary"] = summary  # @dataclass looks the module up here
_spec.loader.exec_module(summary)

TAG_DAY = "2026-12-01T12:00:00+00:00"
LATER = "2026-12-02T09:00:00+00:00"

CHANGELOG = """# Changelog

## [Unreleased]

### Added

- A widget.

### Fixed

- Nested functions stay in the graph.
- Logs stay in the log folder.

## [1.0.0] - 2026-12-01

### Fixed

- A fix that shipped in 1.0.0.
"""


class Repo:
    """A scratch repository driven with plain git commands."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._count = 0
        config = path.parent / "gitconfig"
        config.touch()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=str(config),
            GIT_CEILING_DIRECTORIES=str(path.parent),
            GIT_AUTHOR_NAME="crg-test",
            GIT_AUTHOR_EMAIL="crg-test@example.invalid",
            GIT_COMMITTER_NAME="crg-test",
            GIT_COMMITTER_EMAIL="crg-test@example.invalid",
        )
        path.mkdir()
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/staging")

    def git(self, *args: str, when: str = LATER) -> str:
        env = {**self.env, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        return subprocess.run(
            ["git", *args], cwd=self.path, env=env, capture_output=True, text=True,
            check=True, timeout=60, stdin=subprocess.DEVNULL,
        ).stdout.strip()

    def commit(self, message: str, files: dict[str, str] | None = None,
               when: str = LATER) -> str:
        self._count += 1
        for name, text in (files or {f"change_{self._count}.txt": message}).items():
            (self.path / name).write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, when=when)
        return self.git("rev-parse", "--short", "HEAD")

    def merge(self, branch: str, message: str) -> str:
        self.git("merge", "-q", "--no-ff", "-m", message, branch)
        return self.git("rev-parse", "--short", "HEAD")

    def pr_branch(self, name: str, message: str) -> None:
        """A branch off the current one with one commit, then back."""
        here = self.git("branch", "--show-current")
        self.git("switch", "-q", "-c", name)
        self.commit(message)
        self.git("switch", "-q", here)


def _new_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    """A scratch repository; in-process calls run git with its config too."""
    repo = Repo(tmp_path / "repo")
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    for key, value in repo.env.items():
        if key.startswith("GIT_"):
            monkeypatch.setenv(key, value)
    return repo


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Repo:
    """v0.9.0, then v1.0.0."""
    repo = _new_repo(tmp_path, monkeypatch)
    repo.commit("chore: start", when="2026-10-01T09:00:00+00:00")
    repo.git("tag", "v0.9.0")
    repo.commit("fix: an old fix (#3)", {"CHANGELOG.md": "## [Unreleased]\n"}, when=TAG_DAY)
    repo.git("tag", "-a", "v1.0.0", "-m", "v1.0.0", when=TAG_DAY)
    return repo


@pytest.fixture
def work(repo) -> tuple[Repo, dict[str, str]]:
    """Work merged on staging after v1.0.0, in each shape it arrives."""
    shas: dict[str, str] = {}
    repo.pr_branch("fix-x", "wip inside the pull request")
    shas["pr12"] = repo.merge(
        "fix-x", "Merge pull request #12 from someone/fix-x\n\nfix(parser): keep nested alive",
    )
    shas["pr13"] = repo.commit("feat: add a widget (#13)")
    repo.pr_branch("fix/issue-15", "a commit with no kind")
    shas["pr15"] = repo.merge(
        "fix/issue-15", "Merge pull request #15 from someone/fix/issue-15\n\nKeep logs in place",
    )
    # A merge batch: pull requests merged on a train branch, which also takes
    # in staging, then the train merged as one pull request.
    repo.git("switch", "-q", "-c", "train/batch")
    repo.pr_branch("fix-a", "inside 20")
    shas["pr20"] = repo.merge("fix-a", "Merge #20: fix: inside a batch")
    repo.git("switch", "-q", "staging")
    shas["pr24"] = repo.commit("chore: bump a pin (#24)")
    repo.git("switch", "-q", "train/batch")
    repo.merge("staging", "Merge staging into train/batch")
    repo.pr_branch("docs-b", "inside 21")
    shas["pr21"] = repo.merge("docs-b", "Merge #21: docs: a page")
    repo.git("switch", "-q", "staging")
    repo.merge(
        "train/batch", "Merge pull request #22 from someone/train/batch\n\nMerge batch: #20, #21",
    )
    repo.pr_branch("misc", "inside 23")
    shas["pr23"] = repo.merge("misc", "Merge pull request #23 from someone/misc\n\nTidy up")
    shas["notes"] = repo.commit("docs: note the widget", {"CHANGELOG.md": CHANGELOG})
    return repo, shas


def _group(text: str, heading: str) -> list[str]:
    """The ``- `` lines under ``### heading (n)`` in the output."""
    match = re.search(rf"^### {re.escape(heading)} \(\d+\)\n\n(.*?)\n\n(?=#)", text, re.M | re.S)
    assert match, f"no {heading!r} group in:\n{text}"
    return [line[2:] for line in match.group(1).splitlines() if line.startswith("- ")]


def test_lists_each_merged_pull_request_by_kind(work):
    repo, s = work
    out = summary.summarise(repo.path, today=date(2026, 12, 10))
    assert out.startswith("# Unreleased on HEAD since v1.0.0\n\n")
    assert "Last release: v1.0.0, 2026-12-01 (9 days ago)." in out
    assert _group(out, "Features") == [f"#13 feat: add a widget ({s['pr13']})"]
    assert _group(out, "Fixes") == [
        f"#20 fix: inside a batch ({s['pr20']})",
        # No kind in the title: the branch name, fix/issue-15, gives it.
        f"#15 Keep logs in place ({s['pr15']})",
        f"#12 fix(parser): keep nested alive ({s['pr12']})",
    ]
    assert _group(out, "Docs") == [
        f"docs: note the widget ({s['notes']})",
        f"#21 docs: a page ({s['pr21']})",
    ]
    assert _group(out, "Chores") == [f"#24 chore: bump a pin ({s['pr24']})"]
    assert _group(out, "Other") == [f"#23 Tidy up ({s['pr23']})"]
    assert "## Merged (8)" in out
    headings = re.findall(r"^### (\w[\w ]*) \(\d+\)$", out, re.M)
    assert headings[-5:] == ["Features", "Fixes", "Docs", "Chores", "Other"]
    assert out.endswith(
        "## Release rhythm\n\nA patch release is due: 3 fixes merged and 2 notes under Fixed"
        " in the CHANGELOG, and v1.0.0 is 9 days old. Ship it by 2026-12-15."
        " Check the 1 change under Other by hand: a fix there is not counted.\n"
    )


def test_a_merge_batch_lists_each_pull_request_in_it(work):
    repo, _ = work
    out = summary.summarise(repo.path)
    assert "#20 fix: inside a batch" in out and "#21 docs: a page" in out
    assert "#22" not in out and "Merge batch" not in out
    # staging merged into the train adds nothing twice.
    assert out.count("#24 ") == 1
    assert "Merge staging" not in out


def test_commits_inside_a_pull_request_or_already_released_are_left_out(work):
    repo, _ = work
    out = summary.summarise(repo.path)
    for text in ("wip inside", "a commit with no kind", "inside 2", "an old fix", "chore: start"):
        assert text not in out


def test_changelog_notes_come_from_the_ref_not_the_working_tree(work):
    repo, _ = work
    (repo.path / "CHANGELOG.md").write_text("## [Unreleased]\n\n- Not committed.\n")
    out = summary.summarise(repo.path)
    notes = out.split("## CHANGELOG [Unreleased]\n\n", 1)[1].split("\n\n## Merged", 1)[0]
    assert notes == CHANGELOG.split("## [Unreleased]\n\n", 1)[1].split("\n\n## [1.0.0]")[0]
    assert "Not committed" not in out


def test_starts_from_the_newest_release_tag_by_version_number(repo):
    # Names that sort wrongly as text, and tags that are not releases.
    for tag in ("v1.0.9", "v1.0.10", "v1.0.10.1", "vscode-v9.9.9", "v2.0.0rc1", "v3.0"):
        repo.git("tag", tag)
    assert summary.last_release_tag(repo.path) == "v1.0.10.1"


def test_since_picks_another_starting_point(work):
    repo, _ = work
    out = summary.summarise(repo.path, since="v0.9.0")
    assert out.startswith("# Unreleased on HEAD since v0.9.0\n")
    assert "#3 fix: an old fix" in out


def test_promotion_merges_list_the_pull_requests_they_bring_in(work):
    repo, _ = work
    on_staging = summary.summarise(repo.path, ref="staging")
    repo.git("switch", "-q", "-c", "testing", "v1.0.0")
    repo.merge("staging", "Merge pull request #30 from someone/staging\n\nPromote")
    repo.git("switch", "-q", "-c", "main", "v1.0.0")
    repo.merge("testing", "Merge pull request #31 from someone/testing\n\nPromote")
    on_main = summary.summarise(repo.path, ref="main")
    assert on_main.replace("on main", "on staging", 1) == on_staging


def test_a_pull_request_from_a_forks_main_stays_one_entry(repo):
    repo.git("switch", "-q", "-c", "fork-main")
    for message in ("fix: handle empty input", "wip", "fix tests", "address review"):
        repo.commit(message)
    repo.git("switch", "-q", "staging")
    sha = repo.merge("fork-main", "Merge pull request #50 from someone/main\n\nAdd a cache")
    out = summary.summarise(repo.path, today=date(2026, 12, 10))
    assert "## Merged (1)" in out
    assert _group(out, "Other") == [f"#50 Add a cache ({sha})"]
    for text in ("fix: handle empty input", "wip", "fix tests", "address review"):
        assert text not in out
    assert "No fixes have merged since v1.0.0" in out


def test_without_a_release_tag_every_commit_is_listed(tmp_path, monkeypatch):
    repo = _new_repo(tmp_path, monkeypatch)
    repo.commit("feat: first (#1)")
    repo.commit("fix: second (#2)")
    out = summary.summarise(repo.path)
    assert out.startswith("# Unreleased on HEAD\n")
    assert "#2 fix: second" in out and "#1 feat: first" in out
    assert "## CHANGELOG [Unreleased]\n\n(none: git could not read CHANGELOG.md in HEAD)\n" in out
    assert out.endswith("No vX.Y.Z tag was found. Run `git fetch origin --tags` and try again.\n")


@pytest.mark.parametrize(
    ("today", "words"),
    [
        (date(2026, 12, 5), "Not due yet: 2 fixes merged and 1 note under Fixed in the CHANGELOG. "
                            "v1.0.0 is 4 days old: ship between 2026-12-08 and 2026-12-15."),
        (date(2026, 12, 8), "A patch release is due: 2 fixes merged"),
        (date(2026, 12, 15), "v1.0.0 is 14 days old. Ship it by 2026-12-15."),
        (date(2026, 12, 16), "A patch release is overdue: 2 fixes merged"),
    ],
)
def test_rhythm_says_when_a_patch_release_is_due(today, words):
    assert words in summary.rhythm("v1.0.0", date(2026, 12, 1), 2, 1, 0, today)


def test_rhythm_needs_no_release_when_nothing_was_fixed():
    assert summary.rhythm("v1.0.0", date(2026, 12, 1), 0, 0, 0, date(2026, 12, 30)) == (
        "No fixes have merged since v1.0.0, so no patch release is needed yet."
    )


def test_rhythm_asks_to_check_changes_that_name_no_kind():
    message = summary.rhythm("v1.0.0", date(2026, 12, 1), 0, 0, 2, date(2026, 12, 30))
    assert message.endswith("Check the 2 changes under Other by hand: a fix there is not counted.")


def test_rhythm_matches_the_releasing_doc():
    releasing = (REPO_ROOT / "docs" / "RELEASING.md").read_text(encoding="utf-8")
    match = re.search(r"^## Release rhythm\n(.*?)(?=^## )", releasing, re.M | re.S)
    assert match, "docs/RELEASING.md has no '## Release rhythm' section"
    section = match.group(1)
    assert (summary.RHYTHM_MIN_DAYS, summary.RHYTHM_MAX_DAYS) == (7, 14)
    for words in ("every 1 to 2 weeks", "scripts/unreleased_summary.py", "sign-off", "promotion"):
        assert words in section
    # Every option the doc names is one the script takes.
    options = set(re.findall(r"`(--[a-z-]+)", section))
    assert options and options <= {"--ref", "--since", "--repo"}


def test_the_real_changelog_has_an_unreleased_section():
    text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert summary.unreleased_section(text) is not None


def test_runs_as_a_program(work):
    repo, _ = work
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo.path), "--ref", "staging"],
        env=repo.env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("# Unreleased on staging since v1.0.0\n")


def test_it_runs_only_read_only_git_commands(work, monkeypatch):
    repo, _ = work
    before = (repo.git("status", "--porcelain"), repo.git("for-each-ref"))
    seen: list[str] = []
    real_run = subprocess.run

    def recording_run(command, *args, **kwargs):
        config = [part for item in summary.GIT_CONFIG for part in ("-c", item)]
        assert command[0] == "git" and command[1 : len(config) + 1] == config
        assert "protocol.allow=never" in config and kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1"
        seen.append(command[len(config) + 1])
        return real_run(command, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(summary.subprocess, "run", recording_run)
        assert summary.main(["--repo", str(repo.path)]) == 0
    assert seen and set(seen) <= summary.READ_ONLY_GIT
    assert (repo.git("status", "--porcelain"), repo.git("for-each-ref")) == before


def test_a_partial_clone_never_fetches_the_changelog(work):
    repo, _ = work
    repo.git("config", "uploadpack.allowFilter", "true")
    part = repo.path.parent / "part"
    repo.git("clone", "-q", "--filter=blob:none", "--no-checkout", repo.path.as_uri(), str(part))

    def run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=part, env=repo.env, capture_output=True, text=True,
            check=check, timeout=60, stdin=subprocess.DEVNULL,
        )

    def missing() -> int:
        out = run("rev-list", "--objects", "--missing=print", "HEAD").stdout
        return sum(line.startswith("?") for line in out.splitlines())

    before = missing()
    out = summary.summarise(part)
    assert missing() == before
    assert "(none: git could not read CHANGELOG.md in HEAD)" in out
    assert "#13 feat: add a widget" in out
    # Plain git would have fetched it, so the check above means something.
    assert run("cat-file", "blob", "HEAD:CHANGELOG.md").returncode == 0
    assert missing() < before


@pytest.mark.parametrize("subcommand", ["tag", "push", "merge", "commit", "fetch", "update-ref"])
def test_git_helper_refuses_anything_that_writes(tmp_path, subcommand):
    with pytest.raises(summary.SummaryError, match="only reads"):
        summary.git(tmp_path, subcommand)


@pytest.mark.parametrize(
    ("option", "value", "message"),
    [
        ("--ref", "no-such-branch", "Error: 'no-such-branch' does not name a commit in "),
        ("--since", "v9.9.9", "Error: 'v9.9.9' does not name a commit in "),
        ("--ref", "--output=x", "Error: '--output=x' is not a git ref"),
    ],
)
def test_a_bad_ref_is_one_error_line(work, capsys, option, value, message):
    repo, _ = work
    assert summary.main(["--repo", str(repo.path), f"{option}={value}"]) == 2
    err = capsys.readouterr().err
    assert err.startswith(message) and err.count("\n") == 1


def test_control_characters_never_reach_the_output(work):
    repo, _ = work
    repo.commit("fix: red\x1b[31m text\x07 (#40)")
    out = summary.summarise(repo.path)
    assert "\x1b" not in out and "\x07" not in out
    assert "#40 fix: red [31m text" in out
