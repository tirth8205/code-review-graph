"""Rules the input checks keep for any input, not only the ones we thought of.

Each test draws many inputs, more of them awkward than ordinary: brackets,
colons, ``..``, letters whose length changes with case, and marks that hide
text or turn it round.

A run draws the same inputs every time, whatever ran before it and whatever
else the code says, so a pull request never fails by chance. Only another
version of Python or hypothesis may draw others. Two settings change the
inputs, for a longer run at night or by hand:

* ``CRG_PROPERTY_EXAMPLES``: how many inputs each test draws.
* ``CRG_PROPERTY_SEED``: a number to draw other inputs. Give both settings
  again to repeat a run, of the whole suite or of this file alone.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import sys
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from hypothesis import HealthCheck, example, given, seed, settings
from hypothesis import strategies as st

from code_review_graph.changes import _parse_unified_diff, compute_risk_score
from code_review_graph.graph import GraphStore, _sanitize_name, _unescape_name
from code_review_graph.http_origin_guard import LoopbackOriginGuard, split_host_port
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.tools._common import _validate_repo_root

try:
    from hypothesis.internal.conjecture import providers
    from hypothesis.internal.constants_ast import Constants
except ImportError:  # an older hypothesis, which reads no code
    providers = Constants = None

_SETTINGS = settings(
    max_examples=int(os.environ.get("CRG_PROPERTY_EXAMPLES", "60")),
    deadline=None,  # a busy machine is not a bug
    database=None,  # nothing carries over from an earlier run
    suppress_health_check=[HealthCheck.too_slow],
)
_SEED = int(os.environ.get("CRG_PROPERTY_SEED", "0"))


def many(*strategies: Any, **named: Any) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """Run a test on many drawn inputs, the same ones every time by default."""

    def wrap(test: Callable[..., None]) -> Callable[..., None]:
        return seed(_SEED)(_SETTINGS(given(*strategies, **named)(test)))

    return wrap


@pytest.fixture(scope="module", autouse=True)
def _nothing_drawn_from_loaded_code() -> Iterator[None]:
    """Keep out the numbers and words hypothesis finds in the code loaded so far.

    They change with the tests that ran before and with any edit to the package.
    These names are hypothesis's own and may move; the test below then fails.
    """
    with pytest.MonkeyPatch.context() as monkeypatch:
        if providers is not None:
            monkeypatch.setattr(providers, "_get_local_constants", Constants, raising=False)
            # It keeps what it found, so start empty and put the old one back after.
            monkeypatch.setattr(providers, "CONSTANTS_CACHE", {}, raising=False)
        yield


def test_other_code_does_not_change_what_is_drawn(tmp_path, monkeypatch) -> None:
    """Else a test could fail in one pull request and pass on the next run."""

    def drawn() -> list[object]:
        inputs: list[object] = []

        @many(st.lists(st.one_of(st.integers(), st.floats(), st.text(), st.binary())))
        def keep(values: list[object]) -> None:
            inputs.append(repr(values))

        keep()
        return inputs

    before = drawn()
    source = tmp_path / "unrelated.py"
    source.write_text(
        f"A = {list(range(1000, 1200))}\n"
        f"B = {[number + 0.5 for number in range(200)]}\n"
        f"C = {[f'word {number}' for number in range(200)]}\n"
        f"D = {[b'word %d' % number for number in range(200)]}\n",
        encoding="utf-8",
    )
    unrelated = ModuleType("unrelated")
    unrelated.__file__ = str(source)
    monkeypatch.setitem(sys.modules, "unrelated", unrelated)
    assert drawn() == before


# -- Host and Origin ---------------------------------------------------------

PORT = 5555
ALLOWED = "crg.example"

#: ``\u0130`` and ``\u1e9e`` change length with case, ``\u212a`` is the Kelvin
#: sign, whose small form is a plain ``k``, and the last two are digits that
#: ``int`` reads but no port may use.
_ODD = "\u0130\u1e9e\u017f\u212a\u202e\u200b\xad\u0665\xb2"
_HOSTS = st.sampled_from([
    "localhost", "LOCALHOST", "127.0.0.1", "127.1.2.3", "[::1]", "[0:0:0:0:0:0:0:1]",
    "[::ffff:127.0.0.1]", "[::1%lo]", ALLOWED, "CRG.example",
    # None of these is this machine by name.
    "192.168.1.20", "[fe80::1]", "[::ffff:10.0.0.1]", "0.0.0.0", "[::]", "evil.example",
    "localhost.evil.example", "127.0.0.1.evil.example", "127.0.0.1@evil.example",
    "evil.example#localhost", "evil.example/localhost", "localhost.", "127.1", "2130706433",
    "0x7f.0.0.1", "127.0.0.01", "::1", "[127.0.0.1]", "[localhost]", "",
])
_PORTS = st.one_of(
    st.just(""),
    st.just(f":{PORT}"),
    st.sampled_from([":", ":0", ":80", ":443", f":0{PORT}", ":65535", ":65536", "::1", ":-1"]),
    st.integers(1, 6000).map(lambda length: ":" + "9" * length),
)
_PIECES = st.sampled_from([*"[]:.@/\\#?% \t", "..", "%00", "localhost", "127.0.0.1", "::1", *_ODD])
AUTHORITIES = st.one_of(
    _HOSTS.map(lambda host: f"{host}:{PORT}"),
    st.builds("{}{}".format, _HOSTS, _PORTS),
    st.builds("{}{}{}{}".format, _HOSTS, _PIECES, _HOSTS, _PORTS),
    st.lists(_PIECES, max_size=6).map("".join),
    st.text(max_size=20),
)
_SCHEMES = st.one_of(
    st.sampled_from(["http://", "https://"]),
    st.sampled_from(["HTTP://", "file://", "http:", "//", "null", ""]),
)


@many(AUTHORITIES)
@example("localhost:" + "9" * 5000)
@example("\u0130.example:80")
@example("localhost:65536")
def test_a_host_never_raises_and_reads_back_the_same(value: str) -> None:
    host, port = split_host_port(value)
    if not host:
        assert (host, port) == ("", None)
        return
    whole = host if port is None else f"{host}:{port}"
    assert split_host_port(whole) == (host, port)
    assert port is None or 0 <= int(port) <= 65535


def _named_machine(authority: str) -> str:
    """The machine a browser would send to for *authority*, or "" for none."""
    try:
        return urlsplit(f"//{authority}").hostname or ""
    except ValueError:
        return ""


def _packed(name: str) -> bytes:
    """The address *name* spells, by the system's own reader, or b"" for none."""
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            return socket.inet_pton(family, name.split("%")[0])
        except (OSError, ValueError):
            continue
    return b""


def _is_this_machine(name: str) -> bool:
    packed = _packed(name)
    mapped = b"\0" * 10 + b"\xff\xff"
    return (
        name == "localhost"
        or packed == b"\0" * 15 + b"\1"
        or packed.removeprefix(mapped)[:1] == b"\x7f" and len(packed.removeprefix(mapped)) == 4
    )


def _wire(value: str) -> bytes:
    """*value* as a client would send it: one byte a letter where that is possible."""
    try:
        return value.encode("latin-1")
    except UnicodeEncodeError:
        return value.encode("utf-8", "replace")


def _let_in(bind: str, host: str, origin: str | None = None) -> bool:
    """Whether a request with these headers reaches the server behind the checks."""
    reached: list[bool] = []

    async def app(_scope: Any, _receive: Any, _send: Any) -> None:
        reached.append(True)

    async def send(_message: Any) -> None:
        return None

    guard = LoopbackOriginGuard(app, host=bind, port=PORT, allowed_hosts=[ALLOWED])
    headers = [(b"host", _wire(host))]
    if origin is not None:
        headers.append((b"origin", _wire(origin)))
    asyncio.run(guard({"type": "http", "headers": headers}, None, send))
    return bool(reached)


@many(st.sampled_from(["127.0.0.1", "localhost"]), AUTHORITIES)
@example("127.0.0.1", f"[::ffff:127.0.0.1]:{PORT}")
@example("127.0.0.1", f"localhost.evil.example:{PORT}")
def test_a_local_server_answers_only_to_this_machines_names(bind: str, host: str) -> None:
    if _let_in(bind, host):
        assert _is_this_machine(_named_machine(host.strip()))


@many(AUTHORITIES)
@example(ALLOWED)
def test_an_open_server_answers_to_no_name_it_was_not_given(host: str) -> None:
    """An IP address is fine: a page can only point a name it owns at this server."""
    if _let_in("0.0.0.0", host):
        name = _named_machine(host.strip())
        assert name in ("localhost", ALLOWED) or _packed(name)


@many(
    st.sampled_from([("127.0.0.1", f"localhost:{PORT}"), ("0.0.0.0", f"{ALLOWED}:{PORT}")]),
    st.builds("{}{}".format, _SCHEMES, AUTHORITIES),
)
@example(("0.0.0.0", f"{ALLOWED}:{PORT}"), f"https://{ALLOWED}:{PORT}")
@example(("127.0.0.1", f"localhost:{PORT}"), f"http://[::1]:{PORT}")
@example(("0.0.0.0", f"{ALLOWED}:{PORT}"), f"http://{ALLOWED}:80")
@example(("127.0.0.1", f"localhost:{PORT}"), "http://localhost")
def test_a_page_from_another_machine_is_never_let_in(server: tuple[str, str], origin: str) -> None:
    bind, host = server
    if _let_in(bind, host, origin):
        scheme, _, authority = origin.partition("://")
        name = _named_machine(authority.strip())
        assert scheme.lower() in ("http", "https")
        assert name == ALLOWED if bind == "0.0.0.0" else _is_this_machine(name)
        assert urlsplit(f"//{authority.strip()}").port == PORT


# -- the project folder --------------------------------------------------------


@pytest.fixture(scope="module")
def disk(tmp_path_factory) -> dict[str, Path]:
    """A home folder, folders above it, crg's state folder and one project.

    Every folder has a ``.git``, so only the check on which folder it is can
    refuse one. The names change length with case or have two spellings.
    """
    top = tmp_path_factory.mktemp("disk").resolve() / "Stra\xdfe"
    users = top / "Users"
    home = users / "Ren\xe9e"
    state = home / ".code-review-graph"
    project = home / "Project"
    for folder in (top, users, home, state, project):
        (folder / ".git").mkdir(parents=True)
    for link, target in (("to-home", home), ("to-users", users), ("to-project", project)):
        (project / link).symlink_to(target, target_is_directory=True)
    return {"top": top, "users": users, "home": home, "state": state, "project": project}


@contextlib.contextmanager
def _at_home(disk: dict[str, Path]) -> Iterator[None]:
    home = str(disk["home"])
    names = {"HOME": home, "USERPROFILE": home, "CRG_HOME": ""}
    with patch.dict(os.environ, names), contextlib.chdir(disk["project"]):
        yield


def _through(link: str, target: str) -> Callable[[str, dict[str, Path]], str]:
    return lambda path, disk: path.replace(str(disk[target]), str(disk["project"] / link))


#: Ways to write a path again. Most still reach the same folder; the changes of
#: case do so only on some disks, and the last three name nothing.
_RESPELLINGS: dict[str, Callable[[str, dict[str, Path]], str]] = {
    "slash at the end": lambda path, disk: path + os.sep,
    "dot at the end": lambda path, disk: os.path.join(path, "."),
    "two slashes": lambda path, disk: path[:1] + path[1:].replace(os.sep, os.sep * 2),
    "down and up": lambda path, disk: os.path.join(path, ".git", ".."),
    "up and down": lambda path, disk: os.path.join(path, "..", os.path.basename(path)),
    "relative": lambda path, disk: os.path.relpath(path, disk["project"]),
    "through a link to home": _through("to-home", "home"),
    "through a link above home": _through("to-users", "users"),
    "firmlink": lambda path, disk: "/System/Volumes/Data" + path,
    "small letters": lambda path, disk: path.lower(),
    "capitals": lambda path, disk: path.upper(),
    "other case": lambda path, disk: path.swapcase(),
    "accents apart": lambda path, disk: unicodedata.normalize("NFD", path),
    "direction mark": lambda path, disk: path + "\u202e",
    "space": lambda path, disk: path + " ",
    "NUL": lambda path, disk: path + "\0",
}


@many(
    name=st.sampled_from(["top", "users", "home", "state"]),
    respellings=st.lists(st.sampled_from(sorted(_RESPELLINGS)), max_size=3),
)
@example(name="home", respellings=[])
@example(name="state", respellings=["through a link to home", "two slashes"])
def test_no_spelling_of_home_is_a_project(
    disk: dict[str, Path], name: str, respellings: list[str]
) -> None:
    """Nor of a folder above it, nor of crg's own state folder."""
    path = str(disk[name])
    with _at_home(disk):
        for respelling in respellings:
            path = _RESPELLINGS[respelling](path, disk)
        with pytest.raises(ValueError):
            _validate_repo_root(path)


@many(
    start=st.sampled_from(["top", "users", "home", "project"]),
    steps=st.lists(
        st.sampled_from([
            "..", ".", "", "Users", "users", "Ren\xe9e", "REN\xc9E", "Rene\u0301e",
            "Project", "PROJECT", ".git", ".code-review-graph", "to-home", "to-users",
            "to-project", "missing",
        ]),
        max_size=8,
    ),
)
@example(start="project", steps=[])
@example(start="top", steps=["Users", "Ren\xe9e", "Project", "to-users", "Ren\xe9e", "Project"])
def test_a_walk_over_the_disk_is_accepted_only_at_the_project(
    disk: dict[str, Path], start: str, steps: list[str]
) -> None:
    path = os.path.join(disk[start], *steps)
    with _at_home(disk):
        at_the_project = os.path.isdir(path) and os.path.samefile(path, disk["project"])
        try:
            accepted = _validate_repo_root(path)
        except ValueError:
            assert not at_the_project
        else:
            assert os.path.samefile(accepted, disk["project"])


# -- diffs ---------------------------------------------------------------------

_LINE_NUMBERS = st.one_of(st.integers(0, 3), st.integers(0, 10**9))
_COUNTS = st.one_of(st.none(), st.integers(0, 3), st.integers(0, 10**6))
#: (old line, old count, new line, new count); a count of one can be left out.
#: Every real hunk takes out or puts in at least one line.
_HUNKS = st.tuples(_LINE_NUMBERS, _COUNTS, _LINE_NUMBERS, _COUNTS).filter(
    lambda hunk: hunk[1] != 0 or hunk[3] != 0
)


def _hunk_header(hunk: tuple[int, int | None, int, int | None]) -> str:
    old, old_count, new, new_count = hunk
    left = f"-{old}" if old_count is None else f"-{old},{old_count}"
    right = f"+{new}" if new_count is None else f"+{new},{new_count}"
    return f"@@ {left} {right} @@ def f():"


_DIFF_LINES = st.one_of(
    _HUNKS.map(_hunk_header),
    st.sampled_from([
        "diff --git a/a.py b/a.py", "--- a/a.py", "+++ b/a.py", "--- /dev/null", "+++ /dev/null",
        "rename to b.py", "Binary files a/x and b/x differ", "\\ No newline at end of file",
        '+++ "b/\\303\\251.py"', '+++ "b/\\777\\9\\"', '+++ "b/', "+++ ", "--- ", "+++ b/",
        "@@", "@@ -1 +1", "@@ -1, +1, @@", "@@ -a +b @@", "@@ --1 +-1 @@", "@@ -1 +1 @@@ -2 +2 @@",
        "@@@ -1 -1 +1 @@@", "@@ -\u0661 +\u0662,\u0663 @@", "-- x", "++ y",
    ]),
    st.text(max_size=20),
)


@many(st.lists(_DIFF_LINES, max_size=12))
def test_no_diff_text_raises_or_gives_an_end_before_a_start(lines: list[str]) -> None:
    ranges = _parse_unified_diff("\n".join(lines))
    for spans in [*ranges.values(), *ranges.edit_ranges().values()]:
        assert all(0 <= start <= end for start, end in spans)
    for deleted in ranges.deletions.values():
        assert all(0 <= hunk.old_start <= hunk.old_end for hunk in deleted.hunks)


@many(st.lists(_HUNKS, max_size=6))
def test_a_diff_gives_as_many_lines_as_its_hunks_say(hunks: list[tuple]) -> None:
    header = ["diff --git a/a.py b/a.py", "--- a/a.py", "+++ b/a.py"]
    ranges = _parse_unified_diff("\n".join([*header, *map(_hunk_header, hunks)]))

    edits = ranges.edit_ranges().get("a.py", [])
    added = [1 if count is None else count for _old, _taken, _new, count in hunks]
    assert sorted(end - start + 1 for start, end in edits) == sorted(filter(None, added))
    deleted = ranges.deletions["a.py"].hunks if 0 in added else []
    assert [hunk.old_end - hunk.old_start + 1 for hunk in deleted] == [
        1 if taken is None else taken for _old, taken, _new, count in hunks if count == 0
    ]


# -- the risk score ------------------------------------------------------------


@pytest.fixture(scope="module")
def graph(tmp_path_factory) -> Iterator[GraphStore]:
    with GraphStore(tmp_path_factory.mktemp("risk") / "graph.db") as store:
        yield store


@contextlib.contextmanager
def _undone(store: GraphStore) -> Iterator[None]:
    """Take out again every row the block writes."""
    store._conn.execute("BEGIN")
    try:
        yield
    finally:
        store._conn.rollback()


def _add_function(store: GraphStore, name: str, group: int | None, kind: str = "Function") -> str:
    qualified = f"app.py::{name}"
    store.upsert_node(NodeInfo(
        kind=kind, name=name, file_path="app.py", line_start=1, line_end=2, language="python",
    ))
    store._conn.execute(
        "UPDATE nodes SET community_id = ? WHERE qualified_name = ?", (group, qualified),
    )
    return qualified


def _add_flow(store: GraphStore, node_id: int, criticality: float) -> None:
    flow = store._conn.execute(
        "INSERT INTO flows (name, entry_point_id, depth, node_count, file_count,"
        " criticality, path_json) VALUES ('flow', ?, 1, 1, 1, ?, '[]')",
        (node_id, criticality),
    ).lastrowid
    store._conn.execute(
        "INSERT INTO flow_memberships (flow_id, node_id, position) VALUES (?, ?, 0)",
        (flow, node_id),
    )


_GROUPS = st.one_of(st.none(), st.integers(1, 3))


@many(
    name=st.sampled_from(["run", "check_password", "auth_token", "setUp", "test_login"]),
    group=_GROUPS,
    callers=st.lists(_GROUPS, max_size=25),
    tests=st.integers(0, 7),
    flows=st.lists(st.one_of(st.floats(-1, 1), st.floats(0, 1e9)), max_size=4),
    commits=st.one_of(st.none(), st.integers(0, 10**6)),
)
@example(
    name="check_password", group=1, callers=[2] * 25, tests=0, flows=[1.0] * 4, commits=10**6
)
@example(name="run", group=1, callers=[], tests=5, flows=[-1.0], commits=None)
def test_a_risk_score_is_from_zero_to_one(
    graph: GraphStore, name: str, group: int | None, callers: list[int | None], tests: int,
    flows: list[float], commits: int | None,
) -> None:
    with _undone(graph):
        target = _add_function(graph, name, group)
        for index, caller_group in enumerate(callers):
            caller = _add_function(graph, f"caller_{index}", caller_group)
            graph.upsert_edge(EdgeInfo("CALLS", caller, target, "app.py", 1))
        for index in range(tests):
            test = _add_function(graph, f"test_{index}", None, kind="Test")
            graph.upsert_edge(EdgeInfo("TESTED_BY", target, test, "app.py", 1))
        node = graph.get_node(target)
        assert node is not None
        for criticality in flows:
            _add_flow(graph, node.id, criticality)

        churn = None if commits is None else {"app.py": commits}
        assert 0.0 <= compute_risk_score(graph, node, churn) <= 1.0
    assert graph.get_node(target) is None


# -- names ---------------------------------------------------------------------

#: The longest name shown. A hidden character counts as its whole escape.
_LONGEST_NAME = 256
_KEPT_CONTROLS = "\t\n\x7f"


def _is_hidden(char: str) -> bool:
    """A control, a format character or a line separator, by Python's own table."""
    return unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") and char not in _KEPT_CONTROLS


_HIDDEN = [char for char in map(chr, range(sys.maxunicode + 1)) if _is_hidden(char)]
_NAME_LETTERS = st.one_of(
    st.sampled_from([*_HIDDEN, *_KEPT_CONTROLS, *_ODD, "a", "{", "}", "u"]),
    st.characters(codec="utf-8", exclude_characters="\\"),
)
_NAMES = st.one_of(
    st.text(_NAME_LETTERS, max_size=40),
    # Long enough to be cut, with the cut falling inside an escape.
    st.builds(
        lambda start, middle, end: "x" * start + middle + end,
        st.integers(_LONGEST_NAME - 12, _LONGEST_NAME + 2),
        st.sampled_from(_HIDDEN),
        st.text(_NAME_LETTERS, max_size=8),
    ),
    st.text(st.sampled_from(_HIDDEN), min_size=20, max_size=60),
)


def test_no_hidden_character_is_ever_shown() -> None:
    assert len(_HIDDEN) > 200
    assert [char for char in _HIDDEN if char in _sanitize_name(f"a{char}b")] == []


@many(st.one_of(_NAMES, st.text()))
def test_a_shown_name_hides_nothing_and_is_not_too_long(name: str) -> None:
    shown = _sanitize_name(name)
    assert not [char for char in shown if _is_hidden(char)]
    assert len(shown) <= _LONGEST_NAME
    assert _sanitize_name(shown) == shown


@many(_NAMES)
def test_a_shown_name_reads_back_as_the_name(name: str) -> None:
    """All of it with no limit, and whole letters from its start when it was cut."""
    kept = "".join(char for char in name if char >= " " or char in _KEPT_CONTROLS)
    assert _unescape_name(_sanitize_name(name, None)) == kept
    cut = _unescape_name(_sanitize_name(name))
    assert kept.startswith(cut)
    assert cut or not kept
