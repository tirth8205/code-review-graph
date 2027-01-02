"""Swift method calls whose receiver type is declared in another file (#1394).

A method call on a parameter, property or local whose declared type lives in
another file of the same Swift target used to stop at the bare method name, so
``callees_of`` could not walk past it. Swift needs no import for such a type.
The negative cases here keep the fix honest: a type in another target, a
qualified or collection type, and a type declared twice in the same target
stay unresolved.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.tools import query_graph
from code_review_graph.tools.build import build_or_update_graph


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _build(root: Path, files: dict[str, str]) -> GraphStore:
    root = root.resolve()
    (root / ".code-review-graph").mkdir(parents=True, exist_ok=True)
    _write(root, files)
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    return GraphStore(get_db_path(root))


def _calls(store: GraphStore) -> list[dict]:
    rows = store._conn.execute(
        "SELECT source_qualified, target_qualified, target_resolution, extra "
        "FROM edges WHERE kind = 'CALLS' ORDER BY file_path, line, id",
    ).fetchall()
    return [
        {
            "source": row["source_qualified"],
            "target": row["target_qualified"],
            "resolution": row["target_resolution"],
            "extra": json.loads(row["extra"] or "{}"),
        }
        for row in rows
    ]


def _call_from(calls: list[dict], caller_suffix: str, method: str) -> dict:
    rows = [
        row for row in calls
        if row["source"].endswith(caller_suffix)
        and row["target"].rsplit(".", 1)[-1].rsplit("::", 1)[-1] == method
    ]
    assert len(rows) == 1, rows
    return rows[0]


def test_swift_cross_file_typed_parameter_reaches_save_and_flush(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() { self.flush() }\n"
            "    func flush() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func persist(_ image: Img) { image.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::persist", "save")
    assert save["target"].endswith("Sources/App/Img.swift::Img.save")
    assert save["resolution"] == "direct"
    assert save["extra"]["receiver"] == "image"
    assert save["extra"]["receiver_type"] == "Img"
    assert save["extra"]["receiver_resolution"] == "typed_receiver_unresolved"

    root = str(tmp_path)
    first = query_graph("callees_of", "persist", root, resolution="direct")
    assert [row["qualified_name"] for row in first["results"]] == [save["target"]]
    assert first["resolution_split"] == {"direct": 1, "unresolved": 0}

    second = query_graph(
        "callees_of", "persist", root, depth=2, resolution="direct",
    )
    assert {row["name"] for row in second["results"]} == {"save", "flush"}
    assert second["resolution_split"] == {"direct": 2, "unresolved": 0}

    callers = query_graph("callers_of", "Img.save", root, resolution="direct")
    assert [row["name"] for row in callers["results"]] == ["persist"]


def test_swift_typed_property_and_optional_parameter_resolve(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Request.swift": (
            "class Request {\n"
            "    func didCreateURLRequest() {}\n"
            "}\n"
        ),
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Session.swift": (
            "class Session {\n"
            "    let request: Request\n"
            "    func start() { request.didCreateURLRequest() }\n"
            "}\n"
            "func handle(_ image: Img?) { image?.save() }\n"
        ),
    }) as store:
        calls = _calls(store)

    request = _call_from(calls, "::Session.start", "didCreateURLRequest")
    assert request["target"].endswith("Sources/App/Request.swift::Request.didCreateURLRequest")
    assert request["resolution"] == "direct"
    assert request["extra"]["receiver_type"] == "Request"

    optional = _call_from(calls, "::handle", "save")
    assert optional["target"].endswith("Sources/App/Img.swift::Img.save")
    assert optional["resolution"] == "direct"
    assert optional["extra"]["receiver_type"] == "Img"


def test_swift_optional_generic_and_property_initializer_resolve(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Holder.swift": (
            "class Holder {\n"
            "    let image: Img = Img()\n"
            "    func use() { image.save() }\n"
            "}\n"
            "func handle(_ image: Optional<Img>) { image?.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    property_call = _call_from(calls, "Holder.use", "save")
    assert property_call["target"].endswith("Sources/App/Img.swift::Img.save")
    assert property_call["resolution"] == "direct"
    assert property_call["extra"]["receiver_type"] == "Img"
    generic = _call_from(calls, "::handle", "save")
    assert generic["target"].endswith("Sources/App/Img.swift::Img.save")
    assert generic["resolution"] == "direct"
    assert generic["extra"]["receiver_type"] == "Img"


def test_swift_double_optional_parameter_keeps_its_type(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func handle(_ image: Img??) { image?.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::handle", "save")
    assert save["target"].endswith("Sources/App/Img.swift::Img.save")
    assert save["resolution"] == "direct"
    assert save["extra"]["receiver_type"] == "Img"


def test_swift_nested_tests_directory_stays_in_its_target(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Tests/Helper.swift": (
            "class Helper {\n"
            "    func run() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func persist(_ helper: Helper) { helper.run() }\n"
        ),
    }) as store:
        calls = _calls(store)
    run = _call_from(calls, "::persist", "run")
    assert run["target"].endswith("Sources/App/Tests/Helper.swift::Helper.run")
    assert run["resolution"] == "direct"


def test_swift_same_file_class_and_extension_keep_the_declaration(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
            "extension Img {\n"
            "    func extra() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func persist(_ image: Img) { image.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::persist", "save")
    assert save["target"].endswith("Sources/App/Img.swift::Img.save")
    assert save["resolution"] == "direct"
    assert save["extra"]["receiver_type"] == "Img"


def test_swift_expression_receiver_is_not_a_bare_call(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Holder.swift": (
            "class Holder {\n"
            "    func save() {}\n"
            "    func make() -> Holder { return Holder() }\n"
            "    func use() { make().save() }\n"
            "}\n"
        ),
    }) as store:
        calls = _calls(store)
    call = _call_from(calls, "Holder.use", "save")
    assert call["target"] == "save"
    assert call["resolution"] == "unresolved"
    assert "receiver_type" not in call["extra"]


def test_swift_chained_member_call_carries_no_typed_receiver(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func persist(_ image: Img) { image.wrapper.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    chained = _call_from(calls, "::persist", "save")
    assert chained["target"] == "save"
    assert chained["resolution"] == "unresolved"
    assert "receiver_type" not in chained["extra"]
    assert query_graph(
        "callees_of", "persist", str(tmp_path), resolution="direct",
    )["results"] == []


def test_swift_test_target_caller_stays_separate_from_source_target(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Tests/AppTests/ImgTests.swift": (
            "func check(_ image: Img) { image.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::check", "save")
    assert save["target"] == "save"
    assert save["resolution"] == "unresolved"
    assert save["extra"]["receiver_type"] == "Img"
    assert query_graph(
        "callees_of", "check", str(tmp_path), resolution="direct",
    )["results"] == []


def test_swift_protocol_conformance_does_not_hide_an_inherited_method(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Icon.swift": (
            "class Icon: Img, Codable {\n"
            "    func render() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func draw(_ icon: Icon) { icon.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::draw", "save")
    assert save["target"].endswith("Sources/App/Img.swift::Img.save")
    assert save["resolution"] == "direct"


def test_swift_protocol_requirement_is_not_a_superclass_method(tmp_path):
    with _build(tmp_path, {
        "Sources/App/P.swift": (
            "protocol P {\n"
            "    func save()\n"
            "}\n"
        ),
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Icon.swift": (
            "class Icon: Img, P {\n"
            "    func render() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func draw(_ icon: Icon) { icon.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::draw", "save")
    assert save["target"].endswith("Sources/App/Img.swift::Img.save")
    assert save["resolution"] == "direct"
    assert not any(
        row["target"].endswith("P.swift::P.save") for row in calls
    )


def test_swift_protocol_requirement_is_not_inherited_code(tmp_path):
    with _build(tmp_path, {
        "Sources/App/P.swift": (
            "protocol P {\n"
            "    func greet()\n"
            "}\n"
        ),
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Icon.swift": (
            "class Icon: Img, P {\n"
            "    func render() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func use(_ icon: Icon) { icon.greet() }\n"
        ),
    }) as store:
        calls = _calls(store)
    greet = _call_from(calls, "::use", "greet")
    assert greet["target"] == "greet"
    assert greet["resolution"] == "unresolved"
    assert query_graph(
        "callees_of", "use", str(tmp_path), resolution="direct",
    )["results"] == []


def test_swift_parameter_external_label_binds_the_internal_name(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func persist(from image: Img) { image.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::persist", "save")
    assert save["target"].endswith("Sources/App/Img.swift::Img.save")
    assert save["resolution"] == "direct"
    assert save["extra"]["receiver"] == "image"
    assert save["extra"]["receiver_type"] == "Img"


def test_swift_extension_does_not_make_its_type_ambiguous(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Img+Extra.swift": (
            "extension Img {\n"
            "    func extra() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func persist(_ image: Img) { image.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::persist", "save")
    assert save["target"].endswith("Sources/App/Img.swift::Img.save")
    assert save["resolution"] == "direct"


def test_swift_method_local_typed_var_does_not_leak_to_other_methods(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Queue.swift": (
            "class Queue {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Holder.swift": (
            "class Holder {\n"
            "    func make() {\n"
            "        var local: Queue = Queue()\n"
            "        local.save()\n"
            "    }\n"
            "    func other(_ image: Img) { local.save() }\n"
            "}\n"
        ),
    }) as store:
        calls = _calls(store)
    inside = _call_from(calls, "Holder.make", "save")
    assert inside["target"].endswith("Sources/App/Queue.swift::Queue.save")
    assert inside["resolution"] == "direct"
    other = _call_from(calls, "Holder.other", "save")
    assert other["target"] == "save"
    assert other["resolution"] == "unresolved"
    assert "receiver_type" not in other["extra"]


def test_swift_types_without_a_swiftpm_target_directory_resolve_when_unique(tmp_path):
    with _build(tmp_path, {
        "RxSwift/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "RxSwift/Use.swift": (
            "func persist(_ image: Img) { image.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::persist", "save")
    assert save["target"].endswith("RxSwift/Img.swift::Img.save")
    assert save["resolution"] == "direct"


@pytest.mark.parametrize(
    "declaration",
    ["Sources/Other/Img.swift", "Tests/AppTests/Img.swift"],
    ids=["another-source-target", "another-test-target"],
)
def test_swift_type_in_another_target_stays_unresolved(tmp_path, declaration):
    with _build(tmp_path, {
        "Sources/App/Use.swift": (
            "func persist(_ image: Img) { image.save() }\n"
        ),
        "Sources/App/Decoy.swift": (
            "class Queue {\n"
            "    func save() {}\n"
            "}\n"
        ),
        declaration: (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
    }) as store:
        calls = _calls(store)

    save = _call_from(calls, "::persist", "save")
    assert save["target"] == "save"
    assert save["resolution"] == "unresolved"
    assert save["extra"]["receiver_type"] == "Img"
    root = str(tmp_path)
    assert query_graph("callees_of", "persist", root, resolution="direct")["results"] == []
    assert query_graph("callers_of", "Queue.save", root, resolution="direct")["results"] == []
    assert query_graph("callers_of", "Img.save", root, resolution="direct")["results"] == []


def test_swift_type_shared_by_two_targets_binds_to_the_callers_target(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/Other/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func persist(_ image: Img) { image.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::persist", "save")
    assert save["target"].endswith("Sources/App/Img.swift::Img.save")
    assert save["resolution"] == "direct"
    assert not any(row["target"].endswith("Sources/Other/Img.swift::Img.save") for row in calls)


def test_swift_type_declared_twice_in_one_target_stays_unresolved(tmp_path):
    with _build(tmp_path, {
        "Sources/App/A.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/B.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func persist(_ image: Img) { image.save() }\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::persist", "save")
    assert save["target"] == "save"
    assert save["resolution"] == "unresolved"
    assert save["extra"]["receiver_type"] == "Img"
    root = str(tmp_path)
    assert query_graph("callees_of", "persist", root, resolution="direct")["results"] == []


def test_swift_mixed_layout_with_unknown_caller_stays_unresolved(tmp_path):
    with _build(tmp_path, {
        "Scripts/Use.swift": (
            "func persist(_ image: Img) { image.save() }\n"
        ),
        "Shared/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
        "Sources/Other/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::persist", "save")
    assert save["target"] == "save"
    assert save["resolution"] == "unresolved"
    assert save["extra"]["receiver_type"] == "Img"
    assert query_graph(
        "callees_of", "persist", str(tmp_path), resolution="direct",
    )["results"] == []


def test_swift_known_target_does_not_use_type_outside_targets(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Use.swift": (
            "func persist(_ image: Img) { image.save() }\n"
        ),
        "Shared/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "}\n"
        ),
    }) as store:
        calls = _calls(store)
    save = _call_from(calls, "::persist", "save")
    assert save["target"] == "save"
    assert save["resolution"] == "unresolved"
    assert query_graph(
        "callees_of", "persist", str(tmp_path), resolution="direct",
    )["results"] == []


def test_swift_qualified_and_collection_types_stay_unresolved(tmp_path):
    with _build(tmp_path, {
        "Sources/App/Img.swift": (
            "class Img {\n"
            "    func save() {}\n"
            "    func append() {}\n"
            "}\n"
        ),
        "Sources/App/Use.swift": (
            "func qualified(_ image: Other.Img) { image.save() }\n"
            "func array(_ images: [Img]) { images.save() }\n"
        ),
    }) as store:
        calls = _calls(store)

    qualified = _call_from(calls, "::qualified", "save")
    assert qualified["target"] == "save"
    assert qualified["resolution"] == "unresolved"
    assert "receiver_type" not in qualified["extra"]

    array = _call_from(calls, "::array", "save")
    assert array["target"] == "save"
    assert array["resolution"] == "unresolved"
    assert "receiver_type" not in array["extra"]
    root = str(tmp_path)
    assert query_graph("callees_of", "qualified", root, resolution="direct")["results"] == []
    assert query_graph("callees_of", "array", root, resolution="direct")["results"] == []
