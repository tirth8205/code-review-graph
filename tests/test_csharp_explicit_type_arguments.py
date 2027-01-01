"""A C# call that writes its type arguments links to the generic method (#1431)."""

import json
from unittest.mock import patch

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    CSHARP_IDENTITY_VERSION,
    full_build,
    incremental_update,
)
from tests.test_csharp_namespaces import _build, _calls

STORE = """public class Store {
    public T Get<T>(T v) => v;
    public static T Make<T>(T v) => v;
    public int Pair<A, B>() => 0;
    public object Find(System.Type type) => null;
}
public static class StoreExtensions { public static T Find<T>(this Store store) => default; }
"""


def _targets(store: GraphStore, caller: str) -> list[str]:
    return [call["target_qualified"].rsplit("/", 1)[-1] for call in _calls(store, caller)]


@pytest.mark.parametrize(("statement", "expected"), [
    ("s.Get<int>(1);", "Store.cs::Store.Get"),
    ("s?.Get<int>(1);", "Store.cs::Store.Get"),
    ("this.field.Get<int>(1);", "Store.cs::Store.Get"),
    ("Store.Make<int>(1);", "Store.cs::Store.Make"),
    ("global::Store.Make<int>(1);", "Store.cs::Store.Make"),
    ("s.Pair<int, string>();", "Store.cs::Store.Pair"),
    # A comma or a dot inside one argument starts no new argument or name.
    ("s.Get<(int, string)>((1, null));", "Store.cs::Store.Get"),
    ("s.Get<System.Collections.Generic.Dictionary<int, string>>(null);", "Store.cs::Store.Get"),
    ("Own<int>(1);", "Use.cs::Use.Own"),
    ("@Own<int>(1);", "Use.cs::Use.Own"),
    ("this.Own<int>(1);", "Use.cs::Use.Own"),
    # No method of ``Store`` takes this number of type arguments.
    ("s.Pair<int>();", "Store::Pair"),
    # C# calls the extension method here, never the plain ``Store.Find``.
    ("s.Find<int>();", "Store::Find"),
    ("s.Find(null);", "Store.cs::Store.Find"),
    # The local function hides the method of the class.
    ("T Own<T>(T v) => v; Own<int>(1);", "Own"),
])
def test_call_with_type_arguments_links_by_name_and_arity(tmp_path, statement, expected):
    with _build(tmp_path, {
        "Store.cs": STORE,
        "Use.cs": (
            "public class Use { Store field; T Own<T>(T v) => v; "
            f"void Go(Store s) {{ {statement} }} }}"
        ),
    }) as store:
        assert _targets(store, "Use.Go") == [expected]


@pytest.mark.parametrize("generic_first", [True, False])
def test_type_arguments_pick_the_generic_overload(tmp_path, generic_first):
    overloads = ["public object Read(int v) => v;", "public T Read<T>(int v) => default;"]
    if generic_first:
        overloads.reverse()
    with _build(tmp_path, {
        "Store.cs": "public class Store {\n" + "\n".join(overloads) + "\n}",
        "Use.cs": "public class Use { void Go(Store s) { s.Read<int>(1); } }",
    }) as store:
        (call,) = _calls(store, "Use.Go")
        target = store.get_node(call["target_qualified"])
        assert target is not None
        assert target.line_start == (2 if generic_first else 3)
        assert json.loads(call["extra"])["scoped_resolved"] is True


def test_bare_call_passes_a_nested_method_of_another_arity(tmp_path):
    with _build(tmp_path, {
        "Use.cs": (
            "public class Outer { static T Run<T>() => default; "
            "class Inner { void Run() {} void Go() { Run<int>(); } } }"
        ),
    }) as store:
        assert _targets(store, "Outer.Inner.Go") == ["Use.cs::Outer.Run"]


def test_update_links_the_calls_of_an_older_graph(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "Store.cs").write_text(STORE, encoding="utf-8")
    (tmp_path / "Use.cs").write_text(
        "public class Use { T Own<T>(T v) => v;\n"
        "void Go(Store s) { s.Get<int>(1); Own<int>(1); } }\n",
        encoding="utf-8",
    )
    with (
        patch(
            "code_review_graph.incremental.get_all_tracked_files",
            return_value=["Store.cs", "Use.cs"],
        ),
        GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store,
    ):
        full_build(tmp_path, store)
        store._conn.execute("DELETE FROM edges WHERE kind = 'CALLS'")
        store.set_metadata("csharp_identity_version", "7")

        incremental_update(tmp_path, store, changed_files=[])

        assert _targets(store, "Use.Go") == ["Store.cs::Store.Get", "Use.cs::Use.Own"]
        assert store.get_metadata("csharp_identity_version") == CSHARP_IDENTITY_VERSION
