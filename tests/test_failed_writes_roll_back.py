"""A graph write that fails part way leaves every table as it was (#PRNUM).

Each write below is made to fail at its first row, then at its second, and so
on until it gets through. SQLite itself raises the error, from a trigger, so
the rows before it really were written. After each failure every table must
read as before, from the store and from another connection, and the store must
go on working.
"""

from __future__ import annotations

import itertools
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.parser import CodeParser, EdgeInfo, NodeInfo

FILES = {
    # Leaf inherits run(), and nobody declares lost() or gone().
    "base.py": "class Base:\n    def run(self):\n        return 1\n",
    "leaf.py": (
        "from base import Base\n\n\nclass Leaf(Base):\n"
        "    def first(self):\n        return self.run()\n\n"
        "    def second(self):\n        return self.run() + self.lost()\n\n"
        "    def third(self):\n        return self.gone()\n"
    ),
    # Two definitions share one name.
    "twice.py": (
        "import sys\n\nif sys.argv:\n    def pick():\n        return 1\nelse:\n"
        "    def pick():\n        return 2\n"
    ),
    "uses.py": (
        "from twice import pick\n\n\ndef one():\n    return pick()\n\n\n"
        "def two():\n    return pick()\n"
    ),
    # Only a later step can tell which file these calls go to.
    "go.mod": "module example.com/shop\n\ngo 1.22\n",
    "store/store.go": "package store\n\nfunc Load() int {\n\treturn 1\n}\n",
    "cmd/run.go": (
        'package main\n\nimport "example.com/shop/store"\n\n'
        "func Run() int {\n\treturn store.Load()\n}\n\n"
        "func Again() int {\n\treturn store.Load()\n}\n"
    ),
    "shape.h": "namespace shape {\nint area(int side);\n}\n",
    "shape.cpp": '#include "shape.h"\nint shape::area(int side) {\n  return side;\n}\n',
    "paint.cpp": (
        '#include "shape.h"\nint paint() {\n  return shape::area(1);\n}\n'
        "int coat() {\n  return shape::area(2);\n}\n"
    ),
}


class Graph:
    """A store that holds the parsed files, with no later step run on it yet."""

    def __init__(self, root: Path, database: Path) -> None:
        self.root = root
        self.database = database
        for name, text in FILES.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.store = GraphStore(database)
        parser = CodeParser(root)
        for name in FILES:
            path = root / name
            if parser.detect_language(path) is not None:
                self.store.store_file_nodes_edges(
                    str(path), *parser.parse_file(path), fhash="hash",
                )

    def path(self, name: str) -> str:
        return f"{self.root.as_posix()}/{name}"

    def function(self, file: str, name: str) -> NodeInfo:
        return NodeInfo("Function", name, self.path(file), 1, 2, "python")

    def call(self, file: str, target: str, line: int = 1) -> EdgeInfo:
        path = self.path(file)
        return EdgeInfo("CALLS", f"{path}::{target}", target, path, line)


@pytest.fixture
def graph(tmp_path):
    held = Graph((tmp_path / "repo").resolve(), tmp_path / "graph.db")
    yield held
    held.store.close()


@contextmanager
def _failing_after(conn: sqlite3.Connection, writes: int) -> Iterator[None]:
    """Let *writes* rows be written, then refuse the next one."""
    events = [
        (table, event)
        for table in ("nodes", "edges", "metadata") for event in ("INSERT", "UPDATE", "DELETE")
    ]
    conn.execute("CREATE TEMP TABLE written (row INTEGER)")
    for table, event in events:
        conn.execute(
            f"CREATE TEMP TRIGGER refuse_{table}_{event} BEFORE {event} ON main.{table} "
            f"WHEN (SELECT COUNT(*) FROM written) >= {writes} "
            "BEGIN SELECT RAISE(ABORT, 'refused on purpose'); END"
        )
        conn.execute(
            f"CREATE TEMP TRIGGER count_{table}_{event} AFTER {event} ON main.{table} "
            "BEGIN INSERT INTO written VALUES (1); END"
        )
    try:
        yield
    finally:
        # Not while a write is still open, which is the failure this looks for.
        if not conn.in_transaction:
            for table, event in events:
                conn.execute(f"DROP TRIGGER refuse_{table}_{event}")
                conn.execute(f"DROP TRIGGER count_{table}_{event}")
            conn.execute("DROP TABLE written")


def _tables(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Every row of every table."""
    names = [
        row[0] for row in conn.execute("SELECT name FROM main.sqlite_master WHERE type = 'table'")
    ]
    return {
        name: sorted(repr(tuple(row)) for row in conn.execute(f"SELECT * FROM main.{name}"))
        for name in names
    }


def _tables_on_disk(database: Path) -> dict[str, list[str]]:
    conn = sqlite3.connect(database)
    try:
        return _tables(conn)
    finally:
        conn.close()


class Write(NamedTuple):
    run: Callable[[Graph], object]
    #: Work that has to be done first, so that the write has rows to change.
    first: Callable[[Graph], object] = lambda graph: None


def _forget_certainty(graph: Graph) -> None:
    """Settle every endpoint, then take away what each edge claims."""
    graph.store.refresh_target_resolution()
    graph.store._conn.execute(
        "UPDATE edges SET target_resolution = NULL, confidence_tier = 'GUESS', confidence = 0"
    )


def _bind_to_the_first_twin(graph: Graph) -> None:
    """As an edge is when it is stored before the second definition."""
    graph.store._conn.execute(
        "UPDATE edges SET target_qualified = ?, extra = '{}' "
        "WHERE kind = 'CALLS' AND file_path = ?",
        (graph.path("twice.py") + "::pick", graph.path("uses.py")),
    )


WRITES = {
    "store_file_edges": Write(lambda graph: graph.store.store_file_edges(
        graph.path("leaf.py"), [graph.call("leaf.py", "a"), graph.call("leaf.py", "b", 2)],
    )),
    "store_file_nodes_edges": Write(lambda graph: graph.store.store_file_nodes_edges(
        graph.path("leaf.py"),
        [graph.function("leaf.py", "a"), graph.function("leaf.py", "b")],
        [graph.call("leaf.py", "a")], "new hash",
    )),
    "store_file_batch": Write(lambda graph: graph.store.store_file_batch([
        (graph.path(name), [graph.function(name, "a")], [graph.call(name, "a")], "new hash")
        for name in ("base.py", "leaf.py")
    ])),
    "remove_files_permanently": Write(lambda graph: graph.store.remove_files_permanently(
        [graph.path("base.py"), graph.path("leaf.py")],
    )),
    "set_metadata_many": Write(
        lambda graph: graph.store.set_metadata_many({"a": "new", "b": "new", "c": "new"}),
        first=lambda graph: graph.store.set_metadata("b", "old"),
    ),
    "update_node_signatures": Write(lambda graph: graph.store.update_node_signatures([
        (f"def {row['name']}", row["id"])
        for row in graph.store._conn.execute("SELECT id, name FROM nodes").fetchall()
    ])),
    "refresh_target_resolution": Write(
        lambda graph: graph.store.refresh_target_resolution(), first=_forget_certainty,
    ),
    # The clean-up of endpoints that name nothing, or moved, or are shared.
    "_settle_unbound_endpoints": Write(
        lambda graph: graph.store._settle_unbound_endpoints(),
    ),
    "_resolve_inherited_endpoints": Write(
        lambda graph: graph.store._resolve_inherited_endpoints(),
    ),
    "_settle_collision_endpoints": Write(
        lambda graph: graph.store._settle_collision_endpoints(), first=_bind_to_the_first_twin,
    ),
    "resolve_bare_call_targets": Write(
        lambda graph: graph.store.resolve_bare_call_targets(),
    ),
    "resolve_cpp_scoped_call_targets": Write(
        lambda graph: graph.store.resolve_cpp_scoped_call_targets(),
    ),
}


@pytest.mark.parametrize("write", WRITES.values(), ids=WRITES)
def test_a_write_refused_at_any_row_changes_nothing(graph, write):
    write.first(graph)
    conn = graph.store._conn
    before = _tables(conn)
    assert before["nodes"] and before["edges"]

    for writes in itertools.count():
        with _failing_after(conn, writes):
            try:
                write.run(graph)
            except sqlite3.IntegrityError as exc:
                assert str(exc) == "refused on purpose"
            else:
                break
            assert not conn.in_transaction, f"left open after {writes} rows"
        assert _tables(conn) == before, f"{writes} rows stayed"
        assert _tables_on_disk(graph.database) == before

    # It did fail part way, not only at its first row, and then got through.
    assert writes >= 2
    after = _tables(conn)
    assert after != before
    assert _tables_on_disk(graph.database) == after
    graph.store.set_metadata("still", "works")
    assert graph.store.get_metadata("still") == "works"
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


class _StoppedPartWay(list):
    """Edges that are cut off after the first, as by Ctrl-C."""

    def __iter__(self):
        yield super().__getitem__(0)
        raise KeyboardInterrupt


def test_a_write_the_user_stops_changes_nothing(graph):
    before = _tables(graph.store._conn)
    edges = _StoppedPartWay([graph.call("leaf.py", "a"), graph.call("leaf.py", "b", 2)])

    with pytest.raises(KeyboardInterrupt):
        graph.store.store_file_edges(graph.path("leaf.py"), edges)

    assert not graph.store._conn.in_transaction
    assert _tables(graph.store._conn) == before


def test_metadata_that_joins_an_open_write_is_undone_with_it(graph):
    """The one who opened the write decides; no key is saved on its own."""
    conn = graph.store._conn
    before = _tables(conn)
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.Error):
        graph.store.set_metadata_many({"a": "new", "b": object()})

    assert conn.in_transaction
    assert _tables_on_disk(graph.database) == before
    graph.store.rollback()
    assert _tables(conn) == before
