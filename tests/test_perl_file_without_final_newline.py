"""A Perl file that ends inside a comment is parsed like any other.

After a bare word, the Perl grammar skips a comment by looking for its line
break. With no final newline there is none, so it looked for ever: ``x#`` alone
stopped a build, and Python cannot stop a grammar. Every call that could hang
again runs in a child process with a time limit. See: #1413
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path

_MODULE = b"""package Greeter;

sub greet {
    return "hi";
}

greet();
exit # done"""

_PARSE = """
import json, sys
from pathlib import Path
from code_review_graph.parser import CodeParser

nodes, edges = CodeParser().parse_bytes(Path(sys.argv[1]), bytes.fromhex(sys.argv[2]))
print(json.dumps([
    [[n.kind, n.name, n.parent_name, n.line_start, n.line_end] for n in nodes],
    [[e.kind, e.source, e.target, e.line] for e in edges],
]))
"""

_RENAME = """
import json, sys
from code_review_graph.graph import GraphStore
from code_review_graph.refactor import rename_preview

with GraphStore(sys.argv[1]) as store:
    print(json.dumps(rename_preview(store, "greet", "welcome")["edits"]))
"""


def _run(*args, cwd=None) -> str:
    """Output of a Python child; one that hangs is killed and fails the test."""
    done = subprocess.run(
        [sys.executable, *map(str, args)],
        capture_output=True, text=True, timeout=30, cwd=cwd,
        env={**os.environ, "CRG_SERIAL_PARSE": "1"},
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _parse(name: str, source: bytes):
    return json.loads(_run("-c", _PARSE, f"/repo/{name}", source.hex()))


@pytest.mark.parametrize(("name", "source"), [
    ("run.pl", b"x#"),
    ("Run.pm", b"exit # done"),
    ("run.t", b"__PACKAGE__ # end"),
    ("run.pl", b"x\n\n# a\n#b\r"),
])
def test_a_file_that_ends_inside_a_comment_parses(name, source):
    nodes, _ = _parse(name, source)

    last_line = source.count(b"\n") + 1
    assert nodes == [["File", f"/repo/{name}", None, 1, last_line]]


def test_the_missing_newline_changes_no_symbol_call_or_line():
    without, with_newline = _parse("a.pl", _MODULE), _parse("a.pl", _MODULE + b"\n")

    assert without[1] == with_newline[1]
    assert without[0][1:] == with_newline[0][1:]
    assert ["Function", "greet"] == without[0][2][:2]
    assert without[0][2][3:] == [3, 5]
    # Only the file itself is a line shorter.
    assert (without[0][0][4], with_newline[0][0][4]) == (8, 9)


def test_an_unclosed_sub_ends_on_the_last_line_of_the_file():
    nodes, _ = _parse("a.pl", b"1;\n\nsub f { 1 #")

    assert nodes[1] == ["Function", "f", None, 3, 3]


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "Greeter.pm").write_bytes(_MODULE)
    (tmp_path / "tool.py").write_bytes(b"def main():\n    pass\n")
    return tmp_path


def _build(repo) -> None:
    _run("-m", "code_review_graph", "build", "--repo", repo, cwd=repo)


def test_a_build_over_such_a_file_ends_and_hashes_its_own_bytes(repo):
    _build(repo)

    with GraphStore(get_db_path(repo)) as store:
        perl = store.get_nodes_by_file((repo / "Greeter.pm").as_posix())
        python = store.get_nodes_by_file((repo / "tool.py").as_posix())
    assert {node.name for node in perl if node.kind == "Function"} == {"greet"}
    assert {node.name for node in python if node.kind == "Function"} == {"main"}
    assert {node.file_hash for node in perl} == {hashlib.sha256(_MODULE).hexdigest()}


def test_the_rename_preview_ends_when_the_newline_went_after_the_build(repo):
    module = repo / "Greeter.pm"
    module.write_bytes(_MODULE + b"\n")
    _build(repo)
    module.write_bytes(_MODULE)

    edits = json.loads(_run("-c", _RENAME, get_db_path(repo)))

    assert sorted((edit["line"], edit["new"]) for edit in edits) == [(3, "welcome"), (7, "welcome")]
