"""An update treats ``Item.CS`` as the parser does, as C# (issue #1358)."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser


def _edges(store: GraphStore) -> list[tuple]:
    return sorted(
        tuple(row) for row in store._conn.execute(
            "SELECT kind, source_qualified, target_qualified, confidence, confidence_tier "
            "FROM edges",
        )
    )


@pytest.mark.parametrize(("caller", "caller_source", "added", "added_source", "target"), [
    pytest.param(
        "U.cs", "namespace A; public class U { public void Go() { var b = new Item(); } }",
        "Item.CS", "namespace A; public class Item { }", "A.Item", id="csharp",
    ),
    pytest.param(
        "u.php", "<?php\nnamespace A;\nuse B\\Item;\n"
        "class U { function go() { Item::make(); } }\n",
        "Item.PHP", "<?php\nnamespace B;\nclass Item { static function make() {} }\n",
        "Item.make", id="php",
    ),
    pytest.param(
        "main.rs", "use crate::item::Item;\nfn go() { Item::make(); }\n",
        "item.RS", "pub struct Item;\nimpl Item { pub fn make() {} }\n", "Item.make", id="rust",
    ),
    pytest.param(
        "main.tf", 'resource "aws_x" "a" { v = var.item }\n',
        "vars.TF", 'variable "item" {}\n', "var.item", id="terraform",
    ),
    pytest.param(
        "U.res", "let go = () => Item.make()\n",
        "Item.RES", "let make = () => 1\n", "make", id="rescript",
    ),
])
def test_a_new_file_with_an_uppercase_extension_is_linked_as_after_a_build(
    tmp_path: Path, caller, caller_source, added, added_source, target,
):
    (tmp_path / caller).write_text(caller_source, encoding="utf-8")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        (tmp_path / added).write_text(added_source, encoding="utf-8")
        incremental_update(tmp_path, store, changed_files=[added])
        updated = _edges(store)
        # Stored identities use forward slashes on every OS.
        assert f"{(tmp_path / added).as_posix()}::{target}" in {
            edge[2] for edge in updated if edge[0] in ("CALLS", "REFERENCES")
        }
        full_build(tmp_path, store)
        assert updated == _edges(store)


def test_a_failed_file_with_an_uppercase_extension_is_retried(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    (tmp_path / "Bad.CS").write_text("class C { void Run() {} }", encoding="utf-8")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        with patch.object(CodeParser, "parse_bytes", side_effect=ValueError("parse failed")):
            full_build(tmp_path, store)
            assert json.loads(store.get_metadata("csharp_identity_pending_files")) == ["Bad.CS"]
            incremental_update(tmp_path, store, changed_files=["Bad.CS"])
            assert json.loads(store.get_metadata("csharp_identity_pending_files")) == ["Bad.CS"]
        incremental_update(tmp_path, store, changed_files=[])
        assert store.get_metadata("csharp_identity_pending_files") == "[]"
        assert store.get_node(f"{(tmp_path / 'Bad.CS').as_posix()}::C.Run") is not None
