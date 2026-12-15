"""A Go method call on a receiver of unknown type does not bind to a same-file method.

The Go parser records a receiver's name but never its type, so ``c.Close()``
on a ``*Client`` from another file was bound to ``use.go::lzwReader.Close``,
tier INFERRED, only because ``use.go`` defines a ``Close``. The same held for
standard library values such as ``bytes.Buffer`` and ``*httptest.Server``.
See: #1260
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.tools import query_graph
from code_review_graph.tools.build import build_or_update_graph

GO_MOD = "module example.com/demo\n\ngo 1.22\n"

CLIENT_GO = (
    "package demo\n"
    "\n"
    "type Client struct{}\n"
    "\n"
    "func NewClient() *Client {\n"
    "\treturn &Client{}\n"
    "}\n"
    "\n"
    "func (c *Client) Close() error {\n"
    "\treturn nil\n"
    "}\n"
)

USE_GO = (
    "package demo\n"
    "\n"
    "import (\n"
    '\t"bytes"\n'
    '\t"net/http/httptest"\n'
    "\n"
    '\t"example.com/demo/sub"\n'
    ")\n"
    "\n"
    "type lzwReader struct{}\n"
    "\n"
    "func (r *lzwReader) Close() error {\n"
    "\treturn nil\n"
    "}\n"
    "\n"
    "func (r *lzwReader) Reset() {\n"
    "\tr.Close()\n"
    "}\n"
    "\n"
    "type customFlag struct{}\n"
    "\n"
    "func (f *customFlag) String() string {\n"
    '\treturn ""\n'
    "}\n"
    "\n"
    "func Run() {\n"
    "\tc := NewClient()\n"
    "\tc.Close()\n"
    "\n"
    "\tvar out bytes.Buffer\n"
    "\t_ = out.String()\n"
    "\n"
    "\tts := httptest.NewServer(nil)\n"
    "\tdefer ts.Close()\n"
    "\n"
    "\tsub.NewThing()\n"
    "}\n"
)

SUB_GO = (
    "package sub\n"
    "\n"
    "func NewThing() int {\n"
    "\treturn 1\n"
    "}\n"
)


def _build(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    (root / "go.mod").write_text(GO_MOD, encoding="utf-8")
    (root / "client.go").write_text(CLIENT_GO, encoding="utf-8")
    (root / "use.go").write_text(USE_GO, encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "sub.go").write_text(SUB_GO, encoding="utf-8")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    return root


def _calls(root: Path) -> list[dict]:
    store = GraphStore(get_db_path(root))
    try:
        rows = store._conn.execute(
            "SELECT source_qualified, target_qualified, extra, confidence_tier "
            "FROM edges WHERE kind = 'CALLS' ORDER BY line, id"
        ).fetchall()
    finally:
        store.close()
    return [
        {
            "source": row["source_qualified"].rpartition("::")[2],
            "target": row["target_qualified"],
            "extra": json.loads(row["extra"] or "{}"),
            "tier": row["confidence_tier"],
        }
        for row in rows
    ]


def _receiver_call(calls: list[dict], source: str, receiver: str) -> dict:
    [row] = [
        call for call in calls
        if call["source"] == source and call["extra"].get("receiver") == receiver
    ]
    return row


def test_calls_on_values_of_other_types_stay_unbound(tmp_path):
    calls = _calls(_build(tmp_path))

    for receiver, name in (("c", "Close"), ("out", "String"), ("ts", "Close")):
        row = _receiver_call(calls, "Run", receiver)
        assert row["target"] == name, row
        assert row["tier"] == "UNRESOLVED", row


def test_call_on_own_receiver_still_binds(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), "lzwReader.Reset", "r")

    assert row["target"] == f"{root}/use.go::lzwReader.Close"
    assert row["tier"] == "EXTRACTED"


def test_package_selector_still_binds(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), "Run", "sub")

    assert row["target"] == f"{root}/sub/sub.go::NewThing"


def test_callers_of_same_file_method_has_no_inferred_edge_from_run(tmp_path):
    root = _build(tmp_path)

    result = query_graph("callers_of", f"{root}/use.go::lzwReader.Close", str(root))

    assert result["status"] == "ok", result
    inferred = [
        edge for edge in result["edges"]
        if edge["source"].endswith("::Run") and edge["confidence_tier"] == "INFERRED"
    ]
    assert inferred == []
