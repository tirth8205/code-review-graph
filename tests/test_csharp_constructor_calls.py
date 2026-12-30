"""C# ``new T(...)`` produces a CALLS edge to the type it constructs (PR #1227)."""

import json
from pathlib import Path, PurePath, PureWindowsPath

import pytest

from code_review_graph.parser import CodeParser
from tests.test_csharp_namespaces import _build, _calls, _qn

MODELS = (
    "namespace App.Models { "
    "public class Order { public Order() {} public Order(int id) {} } "
    "public class Plain {} "
    "public class Box<T> {} }"
)


def _kinds(call) -> str:
    return json.loads(call["extra"])["csharp_call_kind"]


def _relative(identity: str, root: PurePath) -> str:
    """Drop the root from an identity. Stored identities use forward slashes."""
    return identity.replace(root.as_posix() + "/", "")


def _targets(store, caller: str, root: Path) -> list[str]:
    return [
        _relative(call["target_qualified"], root)
        for call in _calls(store, caller)
        if _kinds(call) == "constructor"
    ]


def test_parse_emits_one_constructor_call_per_creation():
    src = b"""namespace App {
  public class Order { public Order() {} public Order(int id) {} }
  public class Svc {
    public Order Make() { var o = new Order(); return new Order(1); }
  }
}"""
    _, edges = CodeParser().parse_bytes(Path("S.cs"), src)
    calls = [e for e in edges if e.kind == "CALLS"]
    assert [e.source for e in calls] == ["S.cs::App.Svc.Make"] * 2
    assert [e.line for e in calls] == [4, 4]
    assert {e.extra["csharp_call_kind"] for e in calls} == {"constructor"}
    assert {e.extra["receiver_scope"] for e in calls} == {"Order"}


def test_creation_forms_resolve_across_files(tmp_path):
    with _build(tmp_path, {
        "Models/Order.cs": MODELS,
        "Svc.cs": (
            "using App.Models; "
            "namespace App.Services { public class Svc { public void Make() { "
            "var a = new Order(); var b = new Order(1); var c = new Order { }; "
            "var d = new App.Models.Order(); var e = new Plain(); "
            "var f = new Box<int>(); } } }"
        ),
    }) as store:
        order = "Models/Order.cs::App.Models.Order"
        assert _targets(store, "App.Services.Svc.Make", tmp_path) == [
            order, order, order, order,
            "Models/Order.cs::App.Models.Plain",
            "Models/Order.cs::App.Models.Box",
        ]
        for call in _calls(store, "App.Services.Svc.Make"):
            assert json.loads(call["extra"])["scoped_resolved"] is True


def test_the_namespace_in_scope_picks_the_type(tmp_path):
    with _build(tmp_path, {
        "A.cs": "namespace A { public class Widget {} }",
        "B.cs": "namespace B { public class Widget {} }",
        "UsesA.cs": "using A; namespace X { class C { void Go() { new Widget(); } } }",
        "UsesB.cs": "using B; namespace Y { class C { void Go() { new Widget(); } } }",
    }) as store:
        assert _targets(store, "X.C.Go", tmp_path) == ["A.cs::A.Widget"]
        assert _targets(store, "Y.C.Go", tmp_path) == ["B.cs::B.Widget"]


def test_an_ambiguous_type_stays_unresolved(tmp_path):
    with _build(tmp_path, {
        "A.cs": "namespace A { public class Widget {} }",
        "B.cs": "namespace B { public class Widget {} }",
        "Both.cs": "using A; using B; class C { void Go() { new Widget(); } }",
    }) as store:
        (call,) = _calls(store, "C.Go")
        assert call["target_qualified"] == "Widget::Widget"


def test_unknown_external_type_invents_no_node(tmp_path):
    with _build(tmp_path, {
        "Svc.cs": (
            "using System.Collections.Generic; "
            "class Svc { void Make() { var l = new List<int>(); "
            "throw new System.InvalidOperationException(); } }"
        ),
    }) as store:
        calls = _calls(store, "Svc.Make")
        assert len(calls) == 2
        # The target is only the raw spelling: no node exists for it, and the
        # pass did not claim a resolution it cannot make.
        for call in calls:
            assert not json.loads(call["extra"]).get("scoped_resolved")
            assert store.get_node(call["target_qualified"]) is None
        names = {
            row[0] for row in store._conn.execute(
                "SELECT name FROM nodes WHERE kind != 'File'",
            )
        }
        assert names == {"Svc", "Make"}


def test_a_test_that_constructs_a_type_is_linked_to_it(tmp_path):
    with _build(tmp_path, {
        "Svc.cs": "namespace App.Services { public class Svc { public void Make() {} } }",
        "SvcTests.cs": (
            "using App.Services; namespace T { public class SvcTests { "
            "[Xunit.Fact] public void TestMake() { var s = new Svc(); s.Make(); } } }"
        ),
    }) as store:
        svc = _qn(tmp_path / "Svc.cs", "App.Services.Svc")
        test = _qn(tmp_path / "SvcTests.cs", "T.SvcTests.TestMake")
        mirrors = store._conn.execute(
            "SELECT source_qualified, target_qualified FROM edges "
            "WHERE kind = 'TESTED_BY' ORDER BY id",
        ).fetchall()
        assert [tuple(row) for row in mirrors] == [(svc, test), (f"{svc}.Make", test)]


def test_target_typed_new_is_not_guessed():
    # ``new()`` has no type of its own; it is left out rather than inferred.
    source = b"class C { void Go() { C x = new(); } }"
    _, edges = CodeParser().parse_bytes(Path("T.cs"), source)
    assert [e for e in edges if e.kind == "CALLS"] == []


def test_an_older_graph_gains_the_calls_on_the_next_update(tmp_path):
    # A graph built before this change holds no ``new T()`` edges, and an update
    # with no changed files must still add them, as a rebuild would.
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import (
        CSHARP_IDENTITY_VERSION,
        full_build,
        incremental_update,
    )

    (tmp_path / "Order.cs").write_text("namespace App { public class Order {} }")
    (tmp_path / "Svc.cs").write_text(
        "namespace App { class Svc { void Make() { new Order(); } } }",
    )
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        assert len(_targets(store, "App.Svc.Make", tmp_path)) == 1
        store._conn.execute(
            "DELETE FROM edges WHERE kind = 'CALLS' "
            "AND json_extract(extra, '$.csharp_call_kind') = 'constructor'",
        )
        store._conn.commit()
        store.set_metadata("csharp_identity_version", "5")

        result = incremental_update(tmp_path, store, changed_files=[])

        assert result.get("identity_rebuild")
        assert _targets(store, "App.Svc.Make", tmp_path) == ["Order.cs::App.Order"]
        assert store.get_metadata("csharp_identity_version") == CSHARP_IDENTITY_VERSION


def test_update_does_not_bind_a_non_generic_call_to_a_generic_type(tmp_path):
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import full_build, incremental_update

    (tmp_path / "U.cs").write_text("namespace A; class U { void Go() { new Box(); } }")
    box = tmp_path / "Box.cs"
    box.write_text("namespace A; public class Box {} public class Box<T> {}")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        box.write_text("namespace A; public class Box<T> {}")
        incremental_update(tmp_path, store, changed_files=["Box.cs"])
        updated = _targets(store, "A.U.Go", tmp_path)
        call = _calls(store, "A.U.Go")[0]
        assert call["target_resolution"] == "unresolved"
        assert call["confidence"] == 0.2
        full_build(tmp_path, store)
        assert updated == _targets(store, "A.U.Go", tmp_path) == ["Box::Box"]


@pytest.mark.parametrize("after", [
    "public class Box<T> {}",
    "public class Box {}",
    "public class Box<T> {} public class Box {}",
])
def test_update_after_a_type_collision_matches_a_new_build(tmp_path, after):
    """A stale collision mark must not overrule the C# lookup (#1359, PR #1368)."""
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import full_build, incremental_update

    answers = []
    for name in ("updated", "new"):
        root = tmp_path / name
        root.mkdir()
        (root / "U.cs").write_text("namespace A; class U { void Go() { new Box(); } }")
        box = "public class Box {} public class Box<T> {}" if name == "updated" else after
        (root / "Box.cs").write_text(f"namespace A; {box}")
        with GraphStore(root / ".code-review-graph" / "graph.db") as store:
            full_build(root, store)
            if name == "updated":
                (root / "Box.cs").write_text(f"namespace A; {after}")
                incremental_update(root, store, changed_files=["Box.cs"])
            answers.append([
                (
                    _relative(call["target_qualified"], root),
                    call["confidence"], call["confidence_tier"], call["target_resolution"],
                )
                for call in _calls(store, "A.U.Go")
            ])
    assert answers[0] == answers[1]


def test_a_windows_root_is_dropped_from_a_stored_identity():
    """The root comes off on Windows too, where ``str(root)`` has backslashes.

    From review of promotion PR #1403.
    """
    root = PureWindowsPath(r"C:\tmp\updated")
    stored = CodeParser()._qualify("Box", str(root / "Box.cs"), "A")
    assert stored == "C:/tmp/updated/Box.cs::A.Box"
    assert stored.replace(str(root) + "/", "") == stored
    assert _relative(stored, root) == "Box.cs::A.Box"
