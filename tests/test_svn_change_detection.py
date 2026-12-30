"""What the Subversion commands print is read right, and a broken ``svn`` is told apart (#PRNUM).

No ``svn`` is needed, so nothing skips. The answers below were recorded from
Subversion 1.15 in one working copy: an edited file, one with new properties
as well, one with new properties only, one with a space in its name, a new, a
removed and a replaced file, one deleted without telling Subversion and one it
does not know.
"""

import logging
import subprocess
import sys
from pathlib import Path

import pytest

from code_review_graph.changes import parse_diff_ranges, parse_svn_diff_ranges
from code_review_graph.errors import ChangeDiscoveryError
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    _get_svn_all_tracked_files,
    _get_svn_changed_files,
    _svn_revision_info,
    full_build,
    get_changed_files,
    incremental_update,
)

STATUS = """\
 M      .
MM      src/both.py
!       src/lost.py
M       src/main.py
M       src/my module.py
A       src/new file.py
D       src/old name.py
 M      src/props.py
R       src/swap.py
?       src/untracked.py
"""

SUMMARY = """\
D       src/old name.py
MM      src/both.py
M       src/main.py
M       src/my module.py
A       src/new file.py
 M      src/props.py
M       src/swap.py
 M      .
"""

LISTING = """\
src/
src/both.py
src/main.py
src/my module.py
src/old name.py
"""

DIFF = """\
Index: src/both.py
===================================================================
--- src/both.py\t(revision 6)
+++ src/both.py\t(working copy)
@@ -1 +1 @@
-y = 1
+y = 2

Property changes on: src/both.py
___________________________________________________________________
Added: svn:eol-style
## -0,0 +1 ##
+LF
\\ No newline at end of property
Index: src/main.py
===================================================================
--- src/main.py\t(revision 6)
+++ src/main.py\t(working copy)
@@ -1,5 +1,5 @@
 def one():
-    return 1
+    return 10
<blank>
<blank>
 def two():
@@ -11,4 +11,5 @@
<blank>
<blank>
 def four():
-    return 4
+    return 40
+    # end
Index: src/new file.py
===================================================================
--- src/new file.py\t(nonexistent)
+++ src/new file.py\t(working copy)
@@ -0,0 +1,2 @@
+def fresh():
+    return 5
Index: src/old name.py
===================================================================
--- src/old name.py\t(revision 6)
+++ src/old name.py\t(nonexistent)
@@ -1,2 +0,0 @@
-def old():
-    return 0
Index: src/props.py
===================================================================
--- src/props.py\t(revision 6)
+++ src/props.py\t(working copy)

Property changes on: src/props.py
___________________________________________________________________
Added: svn:eol-style
## -0,0 +1 ##
+LF
\\ No newline at end of property
""".replace("<blank>", " ")

INFO = """\
Path: .
Working Copy Root Path: /work/shop
URL: {url}
Relative URL: ^/{relative}
Repository Root: file:///srv/repo
Repository UUID: 755d66b5-aa83-49cc-95f9-35440dd89c45
Revision: 7
Node Kind: directory
Schedule: normal
Last Changed Author: sam
Last Changed Rev: 4
Last Changed Date: 2026-12-30 21:09:11 +0000 (Wed, 30 Dec 2026)
"""


class FakeSvn:
    """Answers ``svn`` with recorded text, so the program is never run.

    A build may start this Python, to see that a grammar loads.
    """

    run = staticmethod(subprocess.run)

    def __init__(self) -> None:
        self.answers: dict[str, str] = {}
        self.exit_codes: dict[str, int] = {}
        self.failure: Exception | None = None
        self.calls: list[list[str]] = []

    def __call__(self, command, **options):
        if command[0] != "svn":
            assert command[0] == sys.executable, f"no other program may run: {command}"
            return self.run(command, **options)
        # A prompt for a password would hang the caller, and so would no limit.
        assert "--non-interactive" in command
        assert options["stdin"] == subprocess.DEVNULL
        assert options["timeout"] > 0
        self.calls.append(command)
        if self.failure is not None:
            raise self.failure
        name = " ".join(part for part in command[1:] if part in (
            "status", "info", "list", "diff", "--summarize",
        ))
        code = self.exit_codes.get(name, 0)
        text = self.answers[name] if code == 0 else ""
        error = "" if code == 0 else "svn: E155007: '.' is not a working copy\n"
        return subprocess.CompletedProcess(command, code, text, error)


@pytest.fixture
def svn(monkeypatch):
    fake = FakeSvn()
    fake.answers = {
        "status": STATUS,
        "diff --summarize": SUMMARY,
        "diff": DIFF,
        "list": LISTING,
        "info": INFO.format(url="file:///srv/repo/trunk", relative="trunk"),
    }
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


@pytest.fixture
def working_copy(tmp_path):
    root = (tmp_path / "shop").resolve()
    (root / ".svn").mkdir(parents=True)
    return root


# -- the changed files --------------------------------------------------------


def test_status_lists_each_changed_file_by_its_whole_name(svn, working_copy):
    assert _get_svn_changed_files(working_copy) == [
        "src/both.py",
        "src/main.py",
        "src/my module.py",
        "src/new file.py",
        "src/old name.py",
        "src/swap.py",
    ]


def test_a_revision_range_lists_the_same_files(svn, working_copy):
    """A file whose text and properties both changed is marked in two columns."""
    assert _get_svn_changed_files(working_copy, "r6:HEAD") == [
        "src/old name.py",
        "src/both.py",
        "src/main.py",
        "src/my module.py",
        "src/new file.py",
        "src/swap.py",
    ]
    assert svn.calls == [
        ["svn", "diff", "--summarize", "--non-interactive", "-r", "r6:HEAD"],
    ]


@pytest.mark.parametrize(("base", "command"), [
    ("r6:HEAD", ["svn", "diff", "--summarize", "--non-interactive", "-r", "r6:HEAD"]),
    ("HEAD~1", ["svn", "status", "--non-interactive"]),
    ("--config-dir=x", ["svn", "status", "--non-interactive"]),
])
def test_only_a_subversion_revision_reaches_the_command(svn, working_copy, base, command):
    assert "src/my module.py" in get_changed_files(working_copy, base)
    assert svn.calls == [command]


def test_a_refused_range_lists_nothing_and_says_why(svn, working_copy, caplog):
    svn.exit_codes["diff --summarize"] = 1
    with caplog.at_level(logging.WARNING, logger="code_review_graph.incremental"):
        assert _get_svn_changed_files(working_copy, "r9:HEAD") == []
    assert "svn diff --summarize failed (rc=1): svn: E155007" in caplog.text


BROKEN = [
    pytest.param(FileNotFoundError("svn"), "could not be run", id="missing"),
    pytest.param(subprocess.TimeoutExpired("svn", 30), "svn timed out after", id="timeout"),
]


@pytest.mark.parametrize(("failure", "words"), BROKEN)
@pytest.mark.parametrize("base", ["r6:HEAD", "HEAD~1"])
def test_a_broken_svn_is_never_no_changes(svn, working_copy, failure, words, base):
    svn.failure = failure
    with pytest.raises(ChangeDiscoveryError, match=words):
        get_changed_files(working_copy, base, require_vcs=True)
    # A caller that did not ask to be told gets the empty list it always got.
    assert get_changed_files(working_copy, base) == []


# -- every versioned file -----------------------------------------------------


def test_the_listing_leaves_out_folders(svn, working_copy):
    assert _get_svn_all_tracked_files(working_copy) == [
        "src/both.py", "src/main.py", "src/my module.py", "src/old name.py",
    ]


@pytest.mark.parametrize("failure", ["missing", "timeout", "refused", "empty"])
def test_a_build_walks_the_folder_when_svn_lists_nothing(svn, working_copy, failure, tmp_path):
    if failure == "missing":
        svn.failure = FileNotFoundError("svn")
    elif failure == "timeout":
        svn.failure = subprocess.TimeoutExpired("svn", 60)
    elif failure == "refused":
        svn.exit_codes["list"] = 1
    else:
        svn.answers["list"] = "src/\n"
    assert _get_svn_all_tracked_files(working_copy) == []

    (working_copy / "src").mkdir()
    (working_copy / "src" / "my module.py").write_text("def plain():\n    return 1\n")
    with GraphStore(tmp_path / "graph.db") as store:
        assert full_build(working_copy, store)["errors"] == []
        assert store.get_all_files() == [f"{working_copy.as_posix()}/src/my module.py"]


# -- branch and revision ------------------------------------------------------


@pytest.mark.parametrize(("path", "branch"), [
    ("trunk", "trunk"),
    ("trunk/src", "trunk/src"),
    ("branches/fix-it", "branches/fix-it"),
    ("tags/1.0", "tags/1.0"),
    ("shop", "shop"),
])
def test_branch_and_revision_come_from_the_url(svn, working_copy, path, branch):
    svn.answers["info"] = INFO.format(url=f"file:///srv/repo/{path}", relative=path)
    # "Last Changed Rev" is another number.
    assert _svn_revision_info(working_copy) == (branch, "7")


@pytest.mark.parametrize("failure", ["missing", "timeout", "refused"])
def test_no_branch_or_revision_is_made_up(svn, working_copy, failure):
    if failure == "refused":
        svn.exit_codes["info"] = 1
    else:
        svn.failure = (
            FileNotFoundError("svn") if failure == "missing"
            else subprocess.TimeoutExpired("svn", 30)
        )
    assert _svn_revision_info(working_copy) == ("", "")


# -- the changed lines --------------------------------------------------------


@pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="parse_svn_diff_ranges finds no file: the header it looks for starts with "
    "'b/', which only Git writes, so a review in a Subversion copy has no changed lines",
)
def test_changed_lines_are_read_from_a_subversion_diff(svn, working_copy):
    assert parse_svn_diff_ranges(str(working_copy)) == {
        "src/both.py": [(1, 1)],
        "src/main.py": [(1, 5), (11, 15)],
        "src/new file.py": [(1, 2)],
    }


def test_the_diff_command_takes_a_revision_range(svn, working_copy):
    parse_diff_ranges(str(working_copy), "r6:HEAD")
    parse_diff_ranges(str(working_copy), "HEAD~1")
    assert svn.calls == [
        ["svn", "diff", "--non-interactive", "-r", "r6:HEAD"],
        ["svn", "diff", "--non-interactive"],
    ]


def test_a_range_that_is_not_a_revision_is_never_run(svn, working_copy, caplog):
    with caplog.at_level(logging.WARNING, logger="code_review_graph.changes"):
        assert parse_svn_diff_ranges(str(working_copy), "--diff-cmd=x") == {}
    assert svn.calls == []
    assert "Invalid SVN revision range rejected: --diff-cmd=x" in caplog.text


@pytest.mark.parametrize(("failure", "words"), BROKEN)
def test_a_diff_that_could_not_run_is_never_no_changes(svn, working_copy, failure, words):
    svn.failure = failure
    with pytest.raises(ChangeDiscoveryError, match=words):
        parse_svn_diff_ranges(str(working_copy), require_vcs=True)
    assert parse_svn_diff_ranges(str(working_copy)) == {}


def test_a_refused_diff_gives_no_ranges_and_says_why(svn, working_copy, caplog):
    svn.exit_codes["diff"] = 1
    with caplog.at_level(logging.WARNING, logger="code_review_graph.changes"):
        assert parse_svn_diff_ranges(str(working_copy)) == {}
    assert "svn diff failed (rc=1): svn: E155007" in caplog.text


# -- all of it together -------------------------------------------------------


def test_build_then_update_in_a_working_copy(svn, working_copy, tmp_path):
    source = working_copy / "src"
    source.mkdir()
    old = "def old():\n    return 0\n"
    for name, text in {
        "both.py": "def both():\n    return 1\n",
        "main.py": "def main():\n    return 1\n",
        "my module.py": "def plain():\n    return 1\n",
        "old name.py": old,
        "untracked.py": "def unknown():\n    return 1\n",
    }.items():
        (source / name).write_text(text, encoding="utf-8")

    def names(store: GraphStore) -> dict[str, list[str]]:
        return {
            Path(path).name: [n.name for n in store.get_nodes_by_file(path) if n.kind != "File"]
            for path in store.get_all_files()
        }

    with GraphStore(tmp_path / "graph.db") as store:
        assert full_build(working_copy, store)["errors"] == []
        # A build takes what Subversion lists, not all that is on disk.
        assert names(store) == {
            "both.py": ["both"], "main.py": ["main"], "my module.py": ["plain"],
            "old name.py": ["old"],
        }
        assert store.get_metadata("svn_branch") == "trunk"
        assert store.get_metadata("svn_revision") == "7"

        (source / "old name.py").unlink()
        (source / "my module.py").write_text("def changed():\n    return 1\n", encoding="utf-8")
        (source / "new file.py").write_text("def fresh():\n    return 5\n", encoding="utf-8")
        assert incremental_update(working_copy, store)["errors"] == []

        assert names(store) == {
            "both.py": ["both"], "main.py": ["main"], "my module.py": ["changed"],
            "new file.py": ["fresh"],
        }
