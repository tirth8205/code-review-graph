"""An existing C# graph picks up attribute-marked tests on the next ``update``.

PR #1226 (issue #1223) made xUnit's ``[Fact]`` and MSTest's ``[TestMethod]``
mark a C# method as a test. A graph built before that stored those methods as
``Function`` nodes with no ``TESTED_BY`` edge, and ``update`` only re-reads a
file whose bytes changed, so the old graph kept reporting covered code as
untested. Raising ``CSHARP_IDENTITY_VERSION`` makes ``update`` re-read every C#
file once.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    CSHARP_IDENTITY_VERSION,
    full_build,
    incremental_update,
)
from code_review_graph.parser import CodeParser

pytestmark = pytest.mark.skipif(
    CodeParser()._get_parser("csharp") is None,
    reason="csharp tree-sitter grammar not installed",
)

# The C# identity version graphs carried before attribute-marked tests counted.
_BEFORE_ATTRIBUTE_TESTS = "5"


def _write_repo(root: Path) -> None:
    (root / ".git").mkdir()
    (root / "Basket.cs").write_text(
        "namespace Shop.Core;\n"
        "public class Basket {\n"
        "    public int Count() { return 0; }\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "BasketChecks.cs").write_text(
        "using Xunit;\n"
        "using Shop.Core;\n"
        "namespace Shop.Core.Tests;\n"
        "public class BasketChecks {\n"
        "    [Fact]\n"
        "    public void Empty_basket_counts_zero() {\n"
        "        var basket = new Basket();\n"
        "        var n = basket.Count();\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )


def _test_kind(store: GraphStore) -> str:
    row = store._conn.execute(
        "SELECT kind FROM nodes WHERE name = 'Empty_basket_counts_zero'",
    ).fetchone()
    return row["kind"]


def _tested(store: GraphStore) -> set[str]:
    """Names of the nodes a TESTED_BY edge says are tested."""
    rows = store._conn.execute(
        "SELECT source_qualified FROM edges WHERE kind = 'TESTED_BY'",
    ).fetchall()
    return {row[0].rsplit("::", 1)[-1] for row in rows}


def test_update_rereads_a_graph_built_before_attribute_tests(tmp_path, monkeypatch):
    # The patch below lives in this process, so parse here too, whatever the
    # number of files.
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    _write_repo(tmp_path)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        # Build the way the earlier release did: the attribute marked nothing.
        with patch(
            "code_review_graph.parser._csharp_attribute_marks_test",
            return_value=False,
        ):
            full_build(tmp_path, store)
        store.set_metadata("csharp_identity_version", _BEFORE_ATTRIBUTE_TESTS)
        assert _test_kind(store) == "Function"
        assert _tested(store) == set()

        # No file changed: only the version tells update to read them again.
        result = incremental_update(tmp_path, store, changed_files=[])

        assert result.get("identity_rebuild") is True
        assert _test_kind(store) == "Test"
        # ``new Basket()`` is a call too (#1227), so Basket may be tested as well.
        assert "Shop.Core.Basket.Count" in _tested(store)
        assert store.get_metadata("csharp_identity_version") == CSHARP_IDENTITY_VERSION
