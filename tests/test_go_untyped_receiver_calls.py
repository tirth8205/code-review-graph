"""A Go method call on a receiver of unknown type does not bind to a same-file method.

The Go parser records a receiver's name but never its type, so ``c.Close()``
on a ``*Client`` from another file was bound to ``use.go::lzwReader.Close``,
tier INFERRED, only because ``use.go`` defines a ``Close``. The same held for
standard library values such as ``bytes.Buffer`` and ``*httptest.Server``.

The caller's own file is the only evidence the fix sets aside, also for a call
in a package-level ``var``, whose caller is the file. A method in an imported
package, a method promoted from an embedded struct, and a name both a function
and a method share still resolve as before.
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
    "\n"
    "\tt := &sub.T{}\n"
    "\tt.Method()\n"
    "}\n"
)

SUB_GO = (
    "package sub\n"
    "\n"
    "func NewThing() int {\n"
    "\treturn 1\n"
    "}\n"
    "\n"
    "type T struct{}\n"
    "\n"
    "func (t *T) Method() {}\n"
)

# ``Info`` is both a package function and a ``Logger`` method.
LOGX_GO = (
    "package logx\n"
    "\n"
    "type Logger struct{}\n"
    "\n"
    "func New() *Logger {\n"
    "\treturn &Logger{}\n"
    "}\n"
    "\n"
    "func (l *Logger) Info(msg string) {}\n"
    "\n"
    "var std = New()\n"
    "\n"
    "func Info(msg string) {\n"
    "\tstd.Info(msg)\n"
    "}\n"
)

MAIN_GO = (
    "package demo\n"
    "\n"
    'import "example.com/demo/logx"\n'
    "\n"
    "func Main() {\n"
    "\tl := logx.New()\n"
    '\tl.Info("a")\n'
    "}\n"
)

# ``Open`` is both a function and a method in the caller's own file.
FILES_GO = (
    "package demo\n"
    "\n"
    'import "os"\n'
    "\n"
    "type file struct{}\n"
    "\n"
    "func (f *file) Open() {}\n"
    "\n"
    "func Open() {}\n"
    "\n"
    "func UseOpen() {\n"
    '\tos.Open("x")\n'
    "}\n"
)

# ``Derived`` gets ``Hello`` from the ``Base`` it embeds.
EMBED_GO = (
    "package demo\n"
    "\n"
    "type Base struct{}\n"
    "\n"
    "func (b *Base) Hello() {}\n"
    "\n"
    "type Derived struct {\n"
    "\tBase\n"
    "}\n"
    "\n"
    "func (d *Derived) Greet() {\n"
    "\td.Hello()\n"
    "}\n"
)

# ``Response`` is both a type and a ``Ctx`` method.
WEB_GO = (
    "package web\n"
    "\n"
    "type Response struct{}\n"
    "\n"
    "type Ctx struct{}\n"
    "\n"
    "func (c *Ctx) Response() *Response {\n"
    "\treturn nil\n"
    "}\n"
)

HANDLE_GO = (
    "package demo\n"
    "\n"
    'import "example.com/demo/web"\n'
    "\n"
    "func Handle(c *web.Ctx) {\n"
    "\tc.Response()\n"
    "}\n"
)

# A package-level closure: the call's caller is the file, not a function.
VARS_GO = (
    "package demo\n"
    "\n"
    "type gzipReader struct{}\n"
    "\n"
    "func (r *gzipReader) Close() error {\n"
    "\treturn nil\n"
    "}\n"
    "\n"
    "var closeClient = func() {\n"
    "\tc := NewClient()\n"
    "\tc.Close()\n"
    "}\n"
)

FILES = {
    "go.mod": GO_MOD,
    "client.go": CLIENT_GO,
    "use.go": USE_GO,
    "sub/sub.go": SUB_GO,
    "logx/log.go": LOGX_GO,
    "main.go": MAIN_GO,
    "files.go": FILES_GO,
    "embed.go": EMBED_GO,
    "web/web.go": WEB_GO,
    "handle.go": HANDLE_GO,
    "vars.go": VARS_GO,
}


def _build(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    for name, text in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    return root


def _node(root: Path, relative: str, name: str) -> str:
    return f"{(root / relative).as_posix()}::{name}"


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
    root = _build(tmp_path)
    calls = _calls(root)

    # ``c`` has a declared type in the repo, so the call binds to that type's
    # method (#1262), never to the same-file ``lzwReader.Close``.
    row = _receiver_call(calls, "Run", "c")
    assert row["target"] == _node(root, "client.go", "Client.Close"), row
    assert row["tier"] == "INFERRED", row

    for receiver, name in (("out", "String"), ("ts", "Close")):
        row = _receiver_call(calls, "Run", receiver)
        assert row["target"] == name, row
        assert row["tier"] == "UNRESOLVED", row


def test_package_level_call_on_a_value_stays_unbound(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), (root / "vars.go").as_posix(), "c")

    assert row["target"] == _node(root, "client.go", "Client.Close"), row
    assert row["target"] != _node(root, "vars.go", "gzipReader.Close"), row


def test_call_on_own_receiver_still_binds(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), "lzwReader.Reset", "r")

    assert row["target"] == _node(root, "use.go", "lzwReader.Close")
    assert row["tier"] == "EXTRACTED"


def test_package_selector_still_binds(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), "Run", "sub")

    assert row["target"] == _node(root, "sub/sub.go", "NewThing")


def test_method_of_imported_package_still_binds(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), "Run", "t")

    assert row["target"] == _node(root, "sub/sub.go", "T.Method")
    assert row["tier"] == "INFERRED"


def test_method_promoted_from_embedded_struct_still_binds(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), "Derived.Greet", "d")

    assert row["target"] == _node(root, "embed.go", "Base.Hello")


def test_function_does_not_bind_a_call_on_a_value_to_itself(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), "Info", "std")

    assert row["target"] == _node(root, "logx/log.go", "Logger.Info"), row
    assert row["target"] != _node(root, "logx/log.go", "Info"), row


def test_value_call_does_not_bind_to_same_named_package_function(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), "Main", "l")

    assert row["target"] == _node(root, "logx/log.go", "Logger.Info"), row
    assert row["target"] != _node(root, "logx/log.go", "Info"), row


def test_value_call_does_not_bind_to_same_named_type(tmp_path):
    root = _build(tmp_path)
    row = _receiver_call(_calls(root), "Handle", "c")

    assert row["target"] == _node(root, "web/web.go", "Ctx.Response"), row
    assert row["target"] != _node(root, "web/web.go", "Response"), row


def test_package_call_does_not_bind_to_same_file_function(tmp_path):
    row = _receiver_call(_calls(_build(tmp_path)), "UseOpen", "os")

    assert row["target"] == "Open", row
    assert row["tier"] == "UNRESOLVED", row


def test_callers_of_same_file_method_has_no_inferred_edge_from_run(tmp_path):
    root = _build(tmp_path)

    result = query_graph("callers_of", _node(root, "use.go", "lzwReader.Close"), str(root))

    assert result["status"] == "ok", result
    inferred = [
        edge for edge in result["edges"]
        if edge["source"].endswith("::Run") and edge["confidence_tier"] == "INFERRED"
    ]
    assert inferred == []
