"""A call to an inherited method finds the ancestor that declares it, and only that.

``this.handle()`` in ``Leaf extends Alpha`` runs ``Alpha.handle``. The parser
sees one file, so it wrote ``<leaf>::Leaf.handle``, which names no node, and
``callers_of(Alpha.handle)`` found nothing. The same held for ``$this->run()``
in PHP and for ``pet.getName()`` on a ``Pet`` that inherits ``getName``.

Each test here also pins a way such a pass can invent a target: two classes with
one short name, a parent the graph cannot name, a same-package class that is
not an ancestor, Python's method order, and an update that changes the answer.
See: #984. The approach (an INHERITS walk, receiver types, Java packages) comes
from #1036 by Anthony Ala.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.refactor import find_dead_code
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


def _calls(store: GraphStore, kind: str = "CALLS") -> list[dict]:
    rows = store._conn.execute(
        "SELECT source_qualified, target_qualified, line, extra, confidence, "
        "confidence_tier FROM edges WHERE kind = ? ORDER BY file_path, line, id",
        (kind,),
    ).fetchall()
    return [
        {
            "source": row["source_qualified"],
            "target": row["target_qualified"],
            "line": row["line"],
            "extra": json.loads(row["extra"] or "{}"),
            "confidence": row["confidence"],
            "tier": row["confidence_tier"],
        }
        for row in rows
    ]


def _call_from(store: GraphStore, caller_suffix: str, method: str) -> dict:
    rows = [
        row for row in _calls(store)
        if row["source"].endswith(caller_suffix)
        and row["target"].rsplit(".", 1)[-1].rsplit("::", 1)[-1] == method
    ]
    assert len(rows) == 1, rows
    return rows[0]


TS_BASE = {
    "base.ts": (
        "export class HttpService {\n"
        "  protected onError(error: string): string {\n"
        "    return error;\n"
        "  }\n"
        "}\n"
    ),
    "api.ts": (
        "import { HttpService } from './base';\n\n"
        "export abstract class ApiService<U> extends HttpService {\n"
        "  protected unwrap(payload: U): U {\n"
        "    return payload;\n"
        "  }\n"
        "}\n"
    ),
    "export.ts": (
        "import { HttpService } from './base';\n\n"
        "export class ExportService extends HttpService {\n"
        "  run(): string {\n"
        "    return this.onError('boom');\n"
        "  }\n"
        "}\n"
    ),
    "import.ts": (
        "import { ApiService } from './api';\n\n"
        "export class ImportService extends ApiService<string> {\n"
        "  load(): string {\n"
        "    return this.onError('boom');\n"
        "  }\n"
        "}\n"
    ),
}


# -- What must bind ------------------------------------------------------------


def test_inherited_self_call_through_a_subclass_binds(tmp_path):
    store = _build(tmp_path, TS_BASE)
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "ExportService.run", "onError")
    finally:
        store.close()

    assert row["target"] == f"{root}/base.ts::HttpService.onError"
    assert row["tier"] == "INFERRED"
    assert row["confidence"] == 0.8
    assert row["extra"]["inherited_endpoint"] == f"{root}/export.ts::ExportService.onError"
    assert "claimed_endpoint" not in row["extra"]
    callers = query_graph("callers_of", f"{root}/base.ts::HttpService.onError", str(root))
    assert {result["name"] for result in callers["results"]} == {"run", "load"}


def test_two_levels_up_through_a_generic_abstract_class(tmp_path):
    store = _build(tmp_path, TS_BASE)
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "ImportService.load", "onError")
    finally:
        store.close()

    assert row["target"] == f"{root}/base.ts::HttpService.onError"


def test_a_method_the_class_declares_itself_stays_put(tmp_path):
    store = _build(tmp_path, {
        **TS_BASE,
        "own.ts": (
            "import { HttpService } from './base';\n\n"
            "export class OwnService extends HttpService {\n"
            "  protected onError(error: string): string {\n"
            "    return error;\n"
            "  }\n\n"
            "  run(): string {\n"
            "    return this.onError('boom');\n"
            "  }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "OwnService.run", "onError")
    finally:
        store.close()

    assert row["target"] == f"{root}/own.ts::OwnService.onError"
    assert "inherited_endpoint" not in row["extra"]
    assert row["tier"] == "EXTRACTED"


def test_php_this_binds_to_its_own_method_and_to_an_inherited_one(tmp_path):
    """``$this`` is the calling object, not some other variable."""
    store = _build(tmp_path, {
        "src/Base.php": (
            "<?php\nnamespace App;\n\n"
            "class Base {\n    public function execute() {}\n}\n"
        ),
        "src/Repo.php": (
            "<?php\nnamespace App;\n\n"
            "class Repo extends Base {\n"
            "    public function run() {\n"
            "        $this->execute();\n"
            "        $this->own();\n"
            "    }\n"
            "    public function own() {}\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        inherited = _call_from(store, "Repo.run", "execute")
        own = _call_from(store, "Repo.run", "own")
    finally:
        store.close()

    assert inherited["target"] == f"{root}/src/Base.php::Base.execute"
    assert inherited["extra"]["inherited_through"] == f"{root}/src/Repo.php::Repo"
    assert inherited["tier"] == "INFERRED"
    assert own["target"] == f"{root}/src/Repo.php::Repo.own"


def test_php_interface_is_not_where_the_body_comes_from(tmp_path):
    """``implements Runner`` declares ``execute`` too, but runs nothing."""
    store = _build(tmp_path, {
        "src/Runner.php": (
            "<?php\nnamespace App;\n\n"
            "interface Runner {\n    public function execute();\n}\n"
        ),
        "src/Base.php": (
            "<?php\nnamespace App;\n\n"
            "abstract class Base {\n    public function execute() {}\n}\n"
        ),
        "src/Job.php": (
            "<?php\nnamespace App\\Jobs;\n\n"
            "use App\\Runner;\n\n"
            "class Job extends \\App\\Base implements Runner {\n"
            "    public function run() { $this->execute(); }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "Job.run", "execute")
    finally:
        store.close()

    assert row["target"] == f"{root}/src/Base.php::Base.execute"


def test_java_test_under_another_source_root_reaches_the_ancestor(tmp_path):
    """``src/test`` imports ``owner.Pet`` by its full name; that still says
    which ``Pet``, and ``Pet`` inherits ``getName``."""
    store = _build(tmp_path, {
        **JAVA_MODEL,
        "test/owner/other/PetTests.java": (
            "package owner.other;\n\n"
            "import owner.Pet;\n\n"
            "class PetTests {\n"
            "    void name() {\n"
            "        Pet pet = new Pet();\n"
            "        pet.getName();\n"
            "    }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "PetTests.name", "getName")
    finally:
        store.close()

    assert row["target"] == f"{root}/src/model/NamedEntity.java::NamedEntity.getName"


def test_php_this_still_reaches_a_method_of_its_own_class(tmp_path):
    store = _build(tmp_path, {
        "Repo.php": (
            "<?php\n"
            "class Repo {\n"
            "    public function run() { return $this->execute(); }\n"
            "    public function execute() { return 1; }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "Repo.run", "execute")
    finally:
        store.close()

    assert row["target"] == f"{root}/Repo.php::Repo.execute"


JAVA_MODEL = {
    "src/model/NamedEntity.java": (
        "package model;\n\n"
        "public class NamedEntity {\n"
        "    public String getName() { return \"\"; }\n"
        "}\n"
    ),
    "src/owner/Pet.java": (
        "package owner;\n\n"
        "import model.NamedEntity;\n\n"
        "public class Pet extends NamedEntity {\n"
        "    public void addVisit(String visit) {}\n"
        "}\n"
    ),
    "src/owner/Owner.java": (
        "package owner;\n\n"
        "public class Owner {\n"
        "    public void addVisit(Pet pet, String visit) {\n"
        "        pet.addVisit(visit);\n"
        "        pet.getName();\n"
        "    }\n"
        "}\n"
    ),
}


def test_java_receiver_type_in_the_same_package_finds_the_inherited_method(tmp_path):
    store = _build(tmp_path, JAVA_MODEL)
    root = tmp_path.resolve().as_posix()
    try:
        inherited = _call_from(store, "Owner.addVisit", "getName")
        direct = _call_from(store, "Owner.addVisit", "addVisit")
    finally:
        store.close()

    assert inherited["target"] == f"{root}/src/model/NamedEntity.java::NamedEntity.getName"
    assert inherited["extra"]["receiver_type"] == "Pet"
    # The parser binds ``pet`` to ``Pet`` in the same package (#1154), so the
    # call is written ``Pet.getName`` and the inherited pass moves it on.
    assert inherited["extra"]["inherited_endpoint"] == f"{root}/src/owner/Pet.java::Pet.getName"
    # It was a self-loop: ``pet.addVisit`` sent to ``Owner.addVisit``.
    assert direct["target"] == f"{root}/src/owner/Pet.java::Pet.addVisit"


def test_java_bare_call_uses_own_or_inherited_method(tmp_path):
    store = _build(tmp_path, {
        "Use.java": (
            "package p;\n"
            "import static p.Util.ping;\n"
            "class Util { static void ping() {} }\n"
            "class Use { void run() { ping(); } }\n"
            "class Decoy { void signal() {} }\n"
            "class Outer {\n"
            "    void signal() {}\n"
            "    class Inner { void relay() { signal(); } }\n"
            "}\n"
            "class Json { String write() { return \"json\"; } }\n"
            "class Sink {\n"
            "    String all() { return write(); }\n"
            "    String write() { return \"sink\"; }\n"
            "    String other(Json j) { return j.write(); }\n"
            "    String expr() { return new Json().write(); }\n"
            "}\n"
            "class Tee extends Sink { String both() { return write(); } }\n"
        ),
    })
    try:
        for caller in ("Sink.all", "Tee.both"):
            assert _call_from(store, caller, "write")["target"].endswith("::Sink.write")
        assert _call_from(store, "Sink.other", "write")["target"].endswith("::Json.write")
        assert _call_from(store, "Sink.expr", "write")["target"].endswith("::Json.write")
        assert _call_from(store, "Use.run", "ping")["target"].endswith("::Util.ping")
        assert _call_from(store, "Outer.Inner.relay", "signal")["target"].endswith("::Outer.signal")
    finally:
        store.close()


def test_java_inner_class_with_a_parent_still_calls_the_outer_method(tmp_path):
    # An inner class that extends a library class (AsyncTask, a Swing adapter)
    # or a base in this file still calls its outer class's method by name.
    store = _build(tmp_path, {
        "a/Act.java": (
            "package a;\n"
            "import android.os.AsyncTask;\n"
            "class Decoy { void updateUi() {} }\n"
            "class Base { void other() {} }\n"
            "class Act {\n"
            "    void updateUi() {}\n"
            "    class Task extends AsyncTask { void work() { updateUi(); } }\n"
            "    class Step extends Base { void work() { updateUi(); } }\n"
            "}\n"
        ),
    })
    try:
        for caller in ("Act.Task.work", "Act.Step.work"):
            assert _call_from(store, caller, "updateUi")["target"].endswith("::Act.updateUi")
    finally:
        store.close()


def test_swift_bare_call_uses_the_enclosing_type(tmp_path):
    store = _build(tmp_path, {
        "main.swift": (
            "class Doc { func save() -> String { return \"doc\" } }\n"
            "class Img {\n"
            "    func done() -> String { return save() }\n"
            "    func save() -> String { return \"img\" }\n"
            "    func info() -> String { return label() }\n"
            "}\n"
            "class Icon: Img {\n"
            "    func render() -> String { return save() }\n"
            "    func subInfo() -> String { return label() }\n"
            "}\n"
            "func label() -> String { return \"label\" }\n"
        ),
    })
    try:
        assert _call_from(store, "Img.done", "save")["target"].endswith("::Img.save")
        assert _call_from(store, "Icon.render", "save")["target"].endswith("::Img.save")
        assert _call_from(store, "Img.info", "label")["target"].endswith("::label")
        assert _call_from(store, "Icon.subInfo", "label")["target"].endswith("::label")
    finally:
        store.close()


def test_java_bare_call_reaches_an_interface_default_method(tmp_path):
    # The graph pass does not walk into interfaces, so the parser must pick
    # the default method itself. A bare call to a method the outer class gets
    # from a parent in this file finds it too.
    store = _build(tmp_path, {
        "p/S.java": (
            "package p;\n"
            "import javax.swing.AbstractAction;\n"
            "class Decoy { void greet() {} void ping() {} }\n"
            "interface P { default void greet() {} }\n"
            "class S implements P { void run() { greet(); } }\n"
            "class Outer {\n"
            "    interface Q<T> { default void greet() {} }\n"
            "    static class Base {}\n"
            "    class Kid extends Base implements Q<String> { void run() { greet(); } }\n"
            "}\n"
            "class Root { void ping() {} }\n"
            "class Mid extends Root {\n"
            "    class Act extends AbstractAction { void go() { ping(); } }\n"
            "}\n"
        ),
    })
    try:
        assert _call_from(store, "S.run", "greet")["target"].endswith("::P.greet")
        assert _call_from(store, "Outer.Kid.run", "greet")["target"].endswith(
            "::Outer.Q.greet",
        )
        assert _call_from(store, "Mid.Act.go", "ping")["target"].endswith("::Root.ping")
    finally:
        store.close()


def test_swift_bare_call_reaches_a_protocol_extension(tmp_path):
    store = _build(tmp_path, {
        "main.swift": (
            "class Decoy { func greet() {} }\n"
            "protocol P { }\n"
            "extension P { func greet() {} }\n"
            "struct S: P {\n"
            "    func run() { greet() }\n"
            "    func viaSelf() { self.greet() }\n"
            "}\n"
        ),
    })
    try:
        for caller in ("S.run", "S.viaSelf"):
            assert _call_from(store, caller, "greet")["target"].endswith("::P.greet")
    finally:
        store.close()


def test_java_static_import_wins_in_a_class_with_a_parent(tmp_path):
    # A parent, in this file or not, must not take a statically imported call.
    store = _build(tmp_path, {
        "p/Use.java": (
            "package p;\n"
            "import static p.Util.ping;\n"
            "import android.app.Activity;\n"
            "class Decoy { void ping() {} }\n"
            "class Util { static void ping() {} }\n"
            "class Base { void other() {} }\n"
            "class Use extends Base { void run() { ping(); } }\n"
            "class Job implements Runnable { public void run() { ping(); } }\n"
            "class Screen extends Activity { void run() { ping(); } }\n"
        ),
        "p/Star.java": (
            "package p;\n"
            "import static p.Tools.*;\n"
            "class Decoy2 { void ping() {} }\n"
            "class Tools { static void ping() {} }\n"
            "class Base2 {}\n"
            "class Star extends Base2 { void run() { ping(); } }\n"
        ),
        "p/Outer.java": (
            "package p;\n"
            "import static p.Outer.Helpers.ping;\n"
            "class Decoy3 { void ping() {} }\n"
            "class Outer {\n"
            "    static class Helpers { static void ping() {} }\n"
            "    static class Base3 {}\n"
            "    class Kid extends Base3 { void run() { ping(); } }\n"
            "}\n"
        ),
    })
    try:
        for caller in ("Use.run", "Job.run", "Screen.run"):
            assert _call_from(store, caller, "ping")["target"].endswith("Use.java::Util.ping")
        assert _call_from(store, "Star.run", "ping")["target"].endswith("::Tools.ping")
        assert _call_from(store, "Outer.Kid.run", "ping")["target"].endswith(
            "::Outer.Helpers.ping",
        )
    finally:
        store.close()


def test_java_static_imports_read_from_the_file():
    parser = CodeParser()
    tree = parser._get_parser("java").parse(
        b"package p;\n"
        b"import static p.Util.ping;\n"
        b"import static p.Outer.Helpers.*;\n"
        b"import static java.util.Objects.requireNonNull;\n"
        b"import static org.junit.Assert.*;\n"
        b"import p.Other;\n"
    )
    members, on_demand = parser._java_static_imports(tree.root_node, "p")
    assert members == {"ping": "Util", "requireNonNull": None}
    assert on_demand == ("Outer.Helpers",)


def test_java_this_call_reaches_the_ancestor(tmp_path):
    store = _build(tmp_path, {
        **JAVA_MODEL,
        "src/owner/Cat.java": (
            "package owner;\n\n"
            "public class Cat extends Pet {\n"
            "    public String label() { return this.getName(); }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "Cat.label", "getName")
    finally:
        store.close()

    assert row["target"] == f"{root}/src/model/NamedEntity.java::NamedEntity.getName"


def test_a_test_through_a_subclass_is_a_test_of_the_ancestor(tmp_path):
    """The TESTED_BY mirror moves with the call, so ``tests_for`` sees it."""
    store = _build(tmp_path, {
        "base.py": "class Base:\n    def shared(self):\n        return 1\n",
        "tests/test_child.py": (
            "from base import Base\n\n\n"
            "class TestChild(Base):\n"
            "    def test_shared(self):\n"
            "        assert self.shared() == 1\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        mirrors = [
            row for row in _calls(store, "TESTED_BY")
            if row["target"].endswith("TestChild.test_shared")
        ]
    finally:
        store.close()

    assert [row["source"] for row in mirrors] == [f"{root}/base.py::Base.shared"]
    assert mirrors[0]["tier"] == "INFERRED"
    tests = query_graph("tests_for", f"{root}/base.py::Base.shared", str(root))
    assert [result["name"] for result in tests["results"]] == ["test_shared"]


# -- What must not bind --------------------------------------------------------


def test_a_homonym_class_in_another_file_does_not_bind(tmp_path):
    """Two ``Widget`` classes, two ``Base`` classes: each call keeps to its own."""
    store = _build(tmp_path, {
        "a/base.ts": "export class Base {\n  other(): void {}\n}\n",
        "b/base.ts": "export class Base {\n  handle(): void {}\n}\n",
        "alpha.ts": "export class Alpha {\n  other(): void {}\n}\n",
        "beta.ts": "export class Beta {\n  handle(): void {}\n}\n",
        "one.ts": (
            "import { Alpha } from './alpha';\n\n"
            "export class Widget extends Alpha {\n"
            "  run(): void {\n"
            "    this.handle();\n"
            "  }\n"
            "}\n"
        ),
        "two.ts": (
            "import { Beta } from './beta';\n\n"
            "export class Widget extends Beta {\n"
            "  run(): void {\n"
            "    this.handle();\n"
            "  }\n"
            "}\n"
        ),
        "three.ts": (
            "import { Base } from './a/base';\n\n"
            "export class Gadget extends Base {\n"
            "  run(): void {\n"
            "    this.handle();\n"
            "  }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        rows = [row for row in _calls(store) if row["source"].endswith(".run")]
        by_file = {row["source"].split("::")[0].rsplit("/", 1)[-1]: row for row in rows}
    finally:
        store.close()

    assert by_file["two.ts"]["target"] == f"{root}/beta.ts::Beta.handle"
    assert by_file["one.ts"]["target"] == "handle"
    assert by_file["one.ts"]["tier"] == "UNRESOLVED"
    assert by_file["three.ts"]["target"] == "handle"
    assert by_file["three.ts"]["tier"] == "UNRESOLVED"


def test_same_package_class_that_is_not_an_ancestor_does_not_bind(tmp_path):
    """``A extends ext.Base`` calling ``ping()``; ``B`` in A's package has one."""
    store = _build(tmp_path, {
        "src/p/A.java": (
            "package p;\n\n"
            "import ext.Base;\n\n"
            "public class A extends Base {\n"
            "    public void run() {\n"
            "        ping();\n"
            "        this.ping();\n"
            "    }\n"
            "}\n"
        ),
        "src/p/B.java": (
            "package p;\n\n"
            "public class B {\n"
            "    public void ping() {}\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        rows = [row for row in _calls(store) if row["source"].endswith("A.run")]
    finally:
        store.close()

    assert len(rows) == 2
    assert all(row["target"] != f"{root}/src/p/B.java::B.ping" for row in rows)
    assert {row["tier"] for row in rows} == {"UNRESOLVED"}


def test_a_typed_receiver_whose_class_lacks_the_method_does_not_loop_back(tmp_path):
    """``h.equals(x)`` inside ``Widget.equals`` is not a call to itself."""
    store = _build(tmp_path, {
        "src/p/Helper.java": "package p;\n\npublic class Helper {\n}\n",
        "src/p/Widget.java": (
            "package p;\n\n"
            "public class Widget {\n"
            "    private Helper h;\n"
            "    public boolean equals(Object other) {\n"
            "        return h.equals(other);\n"
            "    }\n"
            "}\n"
        ),
    })
    try:
        row = _call_from(store, "Widget.equals", "equals")
    finally:
        store.close()

    assert row["target"] == "equals"
    assert row["tier"] == "UNRESOLVED"


def test_an_untyped_receiver_does_not_land_on_the_callers_own_method(tmp_path):
    store = _build(tmp_path, {
        "widget.ts": (
            "export class Widget {\n"
            "  equals(other: unknown): boolean {\n"
            "    const h = make();\n"
            "    return h.equals(other);\n"
            "  }\n"
            "}\n"
            "declare function make(): any;\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        rows = [row for row in _calls(store) if row["source"].endswith("Widget.equals")]
    finally:
        store.close()

    assert all(row["target"] != f"{root}/widget.ts::Widget.equals" for row in rows)


def test_setting_aside_the_callers_own_method_does_not_crown_another(tmp_path):
    """``Math.random()`` inside ``WordMother.random``, with an imported
    ``MotherCreator.random`` too: still two guesses, never the import."""
    store = _build(tmp_path, {
        "creator.ts": "export class MotherCreator {\n  static random(): number { return 1; }\n}\n",
        "word.ts": (
            "import { MotherCreator } from './creator';\n\n"
            "export class WordMother {\n"
            "  static random(): number {\n"
            "    return MotherCreator.random() + Math.random();\n"
            "  }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        rows = [
            row for row in _calls(store)
            if row["source"].endswith("WordMother.random")
            and row["extra"].get("receiver") == "Math"
        ]
    finally:
        store.close()

    assert len(rows) == 1
    assert rows[0]["target"] == "random"
    assert rows[0]["tier"] == "AMBIGUOUS"
    assert f"{root}/creator.ts::MotherCreator.random" in rows[0]["extra"]["ambiguous_targets"]


def test_python_two_parents_that_both_declare_it_do_not_bind(tmp_path):
    """C(A, B): Python runs ``Root.m`` through A, not ``B.m``; a walk that
    stops at the first level would pick B. With two declarations, decline."""
    store = _build(tmp_path, {
        "tree.py": (
            "class Root:\n    def m(self):\n        return 0\n\n\n"
            "class A(Root):\n    pass\n\n\n"
            "class B:\n    def m(self):\n        return 1\n\n\n"
            "class C(A, B):\n    def run(self):\n        return self.m()\n"
        ),
    })
    try:
        row = _call_from(store, "C.run", "m")
    finally:
        store.close()

    assert row["target"] == "m"
    assert row["tier"] == "UNRESOLVED"


def test_python_parent_outside_the_graph_stops_the_walk(tmp_path):
    store = _build(tmp_path, {
        "base.py": "class Base:\n    def other(self):\n        return 1\n",
        "child.py": (
            "from base import Base\n"
            "from somewhere import Mixin\n\n\n"
            "class Grand(Base):\n    pass\n\n\n"
            "class Child(Grand, Mixin):\n"
            "    def run(self):\n"
            "        return self.other()\n"
        ),
    })
    try:
        row = _call_from(store, "Child.run", "other")
    finally:
        store.close()

    # Mixin may declare ``other`` too, and Python would look there first.
    assert row["target"] == "other"


def test_python_instance_of_a_subclass_reaches_the_inherited_method(tmp_path):
    """``manager.request()`` on a ``PoolManager()`` runs the base class's
    ``request``; the receiver's own methods still bind to themselves. See: #1261"""
    store = _build(tmp_path, {
        "net/pool.py": (
            "class RequestMethods:\n    def request(self, url):\n        return url\n\n\n"
            "class PoolManager(RequestMethods):\n"
            "    def urlopen(self, url):\n        return url\n"
        ),
        "use.py": (
            "from net.pool import PoolManager\n\n\n"
            "def run():\n"
            "    manager = PoolManager()\n"
            "    manager.urlopen('/')\n"
            "    return manager.request('/')\n\n\n"
            "def typed(manager: PoolManager):\n"
            "    return manager.request('/')\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        inherited = _call_from(store, "use.py::run", "request")
        own = _call_from(store, "use.py::run", "urlopen")
        typed = _call_from(store, "use.py::typed", "request")
    finally:
        store.close()

    assert inherited["target"] == f"{root}/net/pool.py::RequestMethods.request"
    assert inherited["tier"] == "INFERRED"
    assert inherited["extra"]["inherited_through"] == f"{root}/net/pool.py::PoolManager"
    assert own["target"] == f"{root}/net/pool.py::PoolManager.urlopen"
    assert typed["target"] == inherited["target"]


def test_python_instance_keeps_the_method_its_class_overrides(tmp_path):
    """``child.ping()`` runs ``Child.ping`` when both ``Child`` and its base
    declare ``ping``; the base's ``ping`` is never the answer. See: #1281"""
    store = _build(tmp_path, {
        "tree.py": (
            "class Base:\n    def ping(self):\n        return 1\n\n\n"
            "class Child(Base):\n    def ping(self):\n        return 2\n\n\n"
            "def run():\n    child = Child()\n    return child.ping()\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "tree.py::run", "ping")
    finally:
        store.close()

    assert row["target"] == f"{root}/tree.py::Child.ping"
    assert "inherited_through" not in row["extra"]


def test_python_module_level_instance_reaches_the_inherited_method(tmp_path):
    """A call outside any function has the file as its caller, which has no
    language of its own; it still reaches the inherited method. See: #1281"""
    store = _build(tmp_path, {
        "net/pool.py": (
            "class RequestMethods:\n    def request(self, url):\n        return url\n\n\n"
            "class PoolManager(RequestMethods):\n    pass\n"
        ),
        "use.py": (
            "from net.pool import PoolManager\n\n"
            "manager = PoolManager()\n"
            "manager.request('/')\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "use.py", "request")
    finally:
        store.close()

    assert row["target"] == f"{root}/net/pool.py::RequestMethods.request"
    assert row["extra"]["inherited_through"] == f"{root}/net/pool.py::PoolManager"


def test_python_instance_with_two_declaring_parents_does_not_bind(tmp_path):
    store = _build(tmp_path, {
        "tree.py": (
            "class A:\n    def m(self):\n        return 0\n\n\n"
            "class B:\n    def m(self):\n        return 1\n\n\n"
            "class C(A, B):\n    pass\n\n\n"
            "def run():\n    c = C()\n    return c.m()\n"
        ),
    })
    try:
        row = _call_from(store, "tree.py::run", "m")
    finally:
        store.close()

    assert row["target"] == "m"
    assert row["tier"] == "UNRESOLVED"


def test_python_instance_whose_base_is_outside_the_graph_does_not_bind(tmp_path):
    store = _build(tmp_path, {
        "base.py": "class Base:\n    def other(self):\n        return 1\n",
        "child.py": (
            "from base import Base\n"
            "from somewhere import Mixin\n\n\n"
            "class Child(Base, Mixin):\n    pass\n\n\n"
            "def run():\n    child = Child()\n    return child.other()\n"
        ),
    })
    try:
        row = _call_from(store, "child.py::run", "other")
    finally:
        store.close()

    # Mixin may declare ``other`` too, and Python would look there first.
    assert row["target"] == "other"


@pytest.mark.parametrize(
    "setup",
    [
        "from lib import x\n\n\ndef build():\n    return x.Foo()\n",
        "from lib.x import make\n\n\ndef build():\n    return make()\n",
    ],
    ids=["dotted-constructor", "return-annotation"],
)
def test_python_instance_of_a_same_named_class_keeps_its_own_method(tmp_path, setup):
    """A local ``Foo`` must not take a call away from the imported ``Foo``."""
    head, _, body = setup.partition("\n\n\ndef build():\n    return ")
    store = _build(tmp_path, {
        "lib/x.py": (
            "class Foo:\n    def ping(self):\n        return 2\n\n\n"
            "def make() -> Foo:\n    return Foo()\n"
        ),
        "use.py": (
            f"{head}\n\n\n"
            "class Base:\n    def ping(self):\n        return 1\n\n\n"
            "class Foo(Base):\n    pass\n\n\n"
            f"def run():\n    s = {body.strip()}\n    return s.ping()\n"
        ),
    })
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "use.py::run", "ping")
    finally:
        store.close()

    assert row["target"] == f"{root}/lib/x.py::Foo.ping"


# -- Updates, cost and other readers -------------------------------------------


def _parse_into(store: GraphStore, root: Path, relative: str) -> None:
    """What an update does for one file: drop its rows, store a fresh parse."""
    path = root / relative
    store.remove_file_data(str(path))
    nodes, edges = CodeParser(repo_root=root).parse_file(path)
    for node in nodes:
        store.upsert_node(node)
    for edge in edges:
        store.upsert_edge(edge)
    store.commit()


CHAIN = {
    "a.ts": "export class A {\n  m(): number { return 1; }\n}\n",
    "b.ts": "import { A } from './a';\n\nexport class B extends A {\n}\n",
    "c.ts": "import { B } from './b';\n\nexport class C extends B {\n}\n",
    "d.ts": "import { C } from './c';\n\nexport class D extends C {\n}\n",
    "e.ts": (
        "import { D } from './d';\n\n"
        "export class E extends D {\n"
        "  run(): number { return this.m(); }\n"
        "}\n"
    ),
}


def _snapshot(store: GraphStore) -> list[tuple]:
    return [
        (row["source"], row["target"], row["line"], json.dumps(row["extra"], sort_keys=True),
         row["tier"], row["confidence"])
        for kind in ("CALLS", "TESTED_BY")
        for row in _calls(store, kind)
    ]


def test_an_update_moves_the_call_as_a_rebuild_would(tmp_path):
    """E -> D -> C -> B -> A. B gains ``m`` and loses it again, and only b.ts
    is parsed each time; e.ts's call follows, and equals a fresh build."""
    root = (tmp_path / "repo").resolve()
    # Names in the graph use forward slashes on every system, Windows too.
    ident = root.as_posix()
    store = _build(root, CHAIN)
    try:
        assert _call_from(store, "E.run", "m")["target"] == f"{ident}/a.ts::A.m"

        _write(root, {"b.ts": (
            "import { A } from './a';\n\n"
            "export class B extends A {\n  m(): number { return 2; }\n}\n"
        )})
        _parse_into(store, root, "b.ts")
        run_post_processing(store)
        assert _call_from(store, "E.run", "m")["target"] == f"{ident}/b.ts::B.m"
        updated = _snapshot(store)
    finally:
        store.close()
    fresh_root = tmp_path / "fresh"
    fresh = _build(fresh_root, {**CHAIN, "b.ts": (
        "import { A } from './a';\n\n"
        "export class B extends A {\n  m(): number { return 2; }\n}\n"
    )})
    try:
        rebuilt = _snapshot(fresh)
    finally:
        fresh.close()
    assert [row[1:] for row in updated] == [
        tuple(part.replace(fresh_root.resolve().as_posix(), ident) if isinstance(part, str)
              else part for part in row[1:])
        for row in rebuilt
    ]

    store = GraphStore(get_db_path(root))
    try:
        _write(root, {"a.ts": "export class A {\n}\n", "b.ts": CHAIN["b.ts"]})
        _parse_into(store, root, "a.ts")
        _parse_into(store, root, "b.ts")
        run_post_processing(store)
        row = _call_from(store, "E.run", "m")
    finally:
        store.close()
    # Nothing declares ``m`` now: back to what a fresh parse and the settle
    # pass write, and labelled so.
    assert row["target"] == "m"
    assert row["extra"]["claimed_endpoint"] == f"{ident}/e.ts::E.m"
    assert "inherited_endpoint" not in row["extra"]
    assert row["tier"] == "UNRESOLVED"


def test_a_settled_call_is_taken_up_once_the_ancestor_appears(tmp_path):
    root = tmp_path.resolve()
    ident = root.as_posix()
    store = _build(root, {**CHAIN, "a.ts": "export class A {\n}\n"})
    try:
        settled = _call_from(store, "E.run", "m")
        assert settled["extra"]["claimed_endpoint"] == f"{ident}/e.ts::E.m"

        _write(root, {"a.ts": CHAIN["a.ts"]})
        _parse_into(store, root, "a.ts")
        store.refresh_target_resolution()
        row = _call_from(store, "E.run", "m")
    finally:
        store.close()

    assert row["target"] == f"{ident}/a.ts::A.m"
    assert "claimed_endpoint" not in row["extra"]


def test_the_walk_writes_once_and_a_second_pass_moves_nothing(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    store = _build(root, TS_BASE)
    try:
        # Put the parser's names back, as before any pass ran.
        store._conn.execute(
            "UPDATE edges SET target_qualified = json_extract(extra, '$.inherited_endpoint'), "
            "extra = json_remove(extra, '$.inherited_endpoint') "
            "WHERE extra LIKE '%inherited_endpoint%'"
        )
        store.commit()
        transactions = []
        original = store._begin_immediate
        monkeypatch.setattr(
            store, "_begin_immediate", lambda: (transactions.append(1), original())[1],
        )
        assert store._resolve_inherited_endpoints() == 2
        assert len(transactions) == 1
        assert store._resolve_inherited_endpoints() == 0
    finally:
        store.close()


def test_a_class_used_only_through_an_inherited_method_stays_alive(tmp_path):
    store = _build(tmp_path, {
        "base.py": "class Base:\n    @staticmethod\n    def make():\n        return 1\n",
        "util.py": "from base import Base\n\n\nclass Util(Base):\n    pass\n",
        "app.py": "from util import Util\n\n\ndef run():\n    return Util.make()\n",
    })
    root = tmp_path.resolve().as_posix()
    try:
        row = _call_from(store, "app.py::run", "make")
        dead = {node["name"] for node in find_dead_code(store)}
    finally:
        store.close()

    assert row["target"] == f"{root}/base.py::Base.make"
    assert "Util" not in dead


# -- super calls (#1369) -------------------------------------------------------


def test_java_super_call_resolves_to_parent_method_not_self(tmp_path):
    store = _build(tmp_path, {
        "u/Base.java": (
            "package u;\n\n"
            "class Base {\n"
            "    String setup() { return \"Base\"; }\n"
            "    <T> T identity(T value) { return value; }\n"
            "}\n"
        ),
        "u/Use.java": (
            "package u;\n\n"
            "class Child extends Base {\n"
            "    String setup() { return super.setup() + \"+Child\"; }\n"
            "    <T> T identity(T value) { return super.<T>identity(value); }\n"
            "}\n\n"
            "public class Use {\n"
            "    public static void main(String[] args) {\n"
            "        System.out.println(new Child().setup());\n"
            "    }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        setup_row = _call_from(store, "Child.setup", "setup")
        id_row = _call_from(store, "Child.identity", "identity")
        callers = query_graph("callers_of", f"{root}/u/Base.java::Base.setup", str(root))
    finally:
        store.close()

    assert setup_row["target"] == f"{root}/u/Base.java::Base.setup"
    assert setup_row["tier"] == "INFERRED"
    assert setup_row["extra"].get("receiver") == "super"
    assert id_row["target"] == f"{root}/u/Base.java::Base.identity"
    assert id_row["tier"] == "INFERRED"
    assert {r["name"] for r in callers["results"]} == {"setup"}


def test_java_super_call_with_external_parent_stays_unresolved(tmp_path):
    """``Excluder.clone()`` calling ``super.clone()`` (``java.lang.Object``)
    must not self-loop or bind to an unrelated class in the same file."""
    store = _build(tmp_path, {
        "src/Excluder.java": (
            "public final class Excluder implements Cloneable {\n"
            "    @Override\n"
            "    protected Excluder clone() {\n"
            "        return (Excluder) super.clone();\n"
            "    }\n"
            "}\n"
            "class Unrelated {\n"
            "    protected Unrelated clone() { return this; }\n"
            "}\n"
        ),
    })
    try:
        row = _call_from(store, "Excluder.clone", "clone")
    finally:
        store.close()

    assert row["target"] == "clone"
    assert row["tier"] == "UNRESOLVED"


def test_ts_and_tsx_super_calls_resolve_to_parent_not_self(tmp_path):
    store = _build(tmp_path, {
        "parent.ts": (
            "export class Parent {\n"
            "  open() { return 'Parent'; }\n"
            "}\n"
        ),
        "main.ts": (
            "import { Parent } from './parent';\n\n"
            "class Page extends Parent {\n"
            "  open() { return super.open() + '+Page'; }\n"
            "}\n"
            "class Standalone extends Error {\n"
            "  toString() { return super.toString(); }\n"
            "}\n"
            "console.log(new Page().open(), new Standalone().toString());\n"
        ),
        "base_view.tsx": (
            "export class BaseView {\n"
            "  label() { return 'BaseView'; }\n"
            "}\n"
        ),
        "child_view.tsx": (
            "import { BaseView } from './base_view';\n\n"
            "export class ChildView extends BaseView {\n"
            "  label() { return super.label() + '+ChildView'; }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        ts_row = _call_from(store, "Page.open", "open")
        ext_row = _call_from(store, "Standalone.toString", "toString")
        tsx_row = _call_from(store, "ChildView.label", "label")
        callers = query_graph("callers_of", f"{root}/parent.ts::Parent.open", str(root))
    finally:
        store.close()

    assert ts_row["target"] == f"{root}/parent.ts::Parent.open"
    assert ts_row["tier"] == "INFERRED"
    assert ext_row["target"] == "toString"
    assert ext_row["tier"] == "UNRESOLVED"
    assert tsx_row["target"] == f"{root}/base_view.tsx::BaseView.label"
    assert tsx_row["tier"] == "INFERRED"
    assert {r["name"] for r in callers["results"]} == {"open"}


def test_python_super_calls_resolve_to_parent_and_stay_safe(tmp_path):
    store = _build(tmp_path, {
        "main.py": (
            "class Root:\n"
            "    def __init__(self):\n"
            "        self.ready = True\n\n"
            "    def load(self):\n"
            "        return 'Root'\n\n\n"
            "class Leaf(Root):\n"
            "    def __init__(self):\n"
            "        super().__init__()\n\n"
            "    def load(self):\n"
            "        return super().load() + '+Leaf'\n\n"
            "    def explicit(self):\n"
            "        return super(Leaf, self).load()\n\n\n"
            "class ExternalChild(Exception):\n"
            "    def load(self):\n"
            "        return super().load()\n\n\n"
            "class Twig(Root):\n"
            "    def start(self):\n"
            "        return self.load()\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        load_row = _call_from(store, "Leaf.load", "load")
        init_row = _call_from(store, "Leaf.__init__", "__init__")
        explicit_row = _call_from(store, "Leaf.explicit", "load")
        external_row = _call_from(store, "ExternalChild.load", "load")
        twig_row = _call_from(store, "Twig.start", "load")
        callers = query_graph("callers_of", f"{root}/main.py::Root.load", str(root))
    finally:
        store.close()

    assert load_row["target"] == f"{root}/main.py::Root.load"
    assert load_row["tier"] == "INFERRED"
    assert init_row["target"] == f"{root}/main.py::Root.__init__"
    assert init_row["tier"] == "INFERRED"
    assert explicit_row["target"] == f"{root}/main.py::Root.load"
    assert explicit_row["tier"] == "INFERRED"
    assert external_row["target"] == "load"
    assert external_row["tier"] == "UNRESOLVED"
    assert twig_row["target"] == f"{root}/main.py::Root.load"
    assert {"load", "explicit", "start"}.issubset({r["name"] for r in callers["results"]})


def test_a_super_call_with_no_parent_method_is_no_call_to_a_same_named_one(tmp_path):
    """``super.clone()`` on ``Object`` calls no method the graph holds, so
    ``callers_of`` must not offer a same-named one in its place (#1373)."""
    store = _build(tmp_path, {
        "src/Excluder.java": (
            "public final class Excluder implements Cloneable {\n"
            "    protected Excluder clone() {\n"
            "        return (Excluder) super.clone();\n"
            "    }\n"
            "}\n"
            "class Unrelated {\n"
            "    protected Unrelated clone() { return this; }\n"
            "}\n"
        ),
        "main.ts": (
            "class Standalone extends Error {\n"
            "  toString() { return super.toString(); }\n"
            "}\n"
            "class Other {\n"
            "  toString() { return 'other'; }\n"
            "}\n"
        ),
        "main.py": (
            "class Root:\n"
            "    def load(self):\n"
            "        return 'Root'\n\n\n"
            "class ExternalChild(Exception):\n"
            "    def load(self):\n"
            "        return super().load()\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        rows = [
            _call_from(store, "Excluder.clone", "clone"),
            _call_from(store, "Standalone.toString", "toString"),
            _call_from(store, "ExternalChild.load", "load"),
        ]
        callers = {
            target: query_graph("callers_of", f"{root}/{target}", str(root))
            for target in (
                "src/Excluder.java::Unrelated.clone",
                "main.ts::Other.toString",
                "main.py::Root.load",
            )
        }
    finally:
        store.close()

    for row in rows:
        assert row["tier"] == "UNRESOLVED"
        assert row["extra"].get("unresolved_targets") == []
    for target, result in callers.items():
        assert result["results"] == [], target


def test_a_receiver_named_base_outside_csharp_is_not_a_parent_call(tmp_path):
    """Only C# spells the parent ``base``. In TypeScript it is a plain name,
    here a namespace import, and its call keeps the import (#1373)."""
    store = _build(tmp_path, {
        "base.ts": "export function run() { return 1; }\n",
        "app.ts": (
            "import * as base from './base';\n\n"
            "class Parent {\n"
            "  other() { return 0; }\n"
            "}\n\n"
            "export class App extends Parent {\n"
            "  go() { return base.run(); }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        row = _call_from(store, "App.go", "run")
    finally:
        store.close()

    assert row["target"] == f"{root}/base.ts::run"


def test_a_super_call_follows_the_parent_through_an_update(tmp_path):
    """The parent gains the method, then loses it, and only its file is
    parsed each time. The child's ``super`` call moves with it (#1373)."""
    root = (tmp_path / "repo").resolve()
    files = {
        "parent.ts": "export class Parent {\n}\n",
        "child.ts": (
            "import { Parent } from './parent';\n\n"
            "export class Child extends Parent {\n"
            "  open() { return super.open(); }\n"
            "}\n"
        ),
    }
    store = _build(root, files)
    try:
        before = _call_from(store, "Child.open", "open")

        _write(root, {"parent.ts": "export class Parent {\n  open() { return 1; }\n}\n"})
        _parse_into(store, root, "parent.ts")
        run_post_processing(store)
        gained = _call_from(store, "Child.open", "open")

        _write(root, files)
        _parse_into(store, root, "parent.ts")
        run_post_processing(store)
        lost = _call_from(store, "Child.open", "open")
    finally:
        store.close()

    assert before["target"] == "open"
    assert before["extra"].get("unresolved_targets") == []
    assert gained["target"] == f"{root}/parent.ts::Parent.open"
    assert "unresolved_targets" not in gained["extra"]
    assert lost["target"] == "open"
    assert lost["extra"].get("unresolved_targets") == []


def _calls_to(store: GraphStore, method: str) -> list[dict]:
    return [
        row for row in _calls(store)
        if row["target"].rsplit(".", 1)[-1].rsplit("::", 1)[-1] == method
    ]


def test_a_super_call_in_a_java_anonymous_class_is_no_call_to_the_outer_parent(tmp_path):
    """The parser files an anonymous class's methods under the outer class, so
    ``super.toString()`` there is not ``Root.toString`` of ``Outer extends
    Root``. It stays unresolved, and ``Root.run`` stays dead (#1373)."""
    store = _build(tmp_path, {
        "u/Root.java": (
            "package u;\n"
            "class Root {\n"
            "  public String toString() { return \"r\"; }\n"
            "  public void run() {}\n"
            "}\n"
        ),
        "u/Outer.java": (
            "package u;\n"
            "import java.util.ArrayList;\n"
            "class Outer extends Root {\n"
            "  Object make() {\n"
            "    return new ArrayList<String>() {\n"
            "      public String toString() { return super.toString(); }\n"
            "    };\n"
            "  }\n"
            "  Thread start() {\n"
            "    return new Thread() {\n"
            "      public void run() { super.run(); }\n"
            "    };\n"
            "  }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        rows = [*_calls_to(store, "toString"), *_calls_to(store, "run")]
        callers = query_graph("callers_of", f"{root}/u/Root.java::Root.toString", str(root))
        dead = {node["qualified_name"] for node in find_dead_code(store)}
    finally:
        store.close()

    assert len(rows) == 2, rows
    for row in rows:
        assert row["tier"] == "UNRESOLVED", row
        assert row["extra"].get("unresolved_targets") == [], row
        assert "receiver" not in row["extra"], row
    assert callers["results"] == []
    assert f"{root}/u/Root.java::Root.run" in dead


def test_a_super_call_in_a_ts_class_expression_or_object_literal_stays_unresolved(tmp_path):
    """``super`` in a class expression means its own parent, ``Base``, and in
    an object literal the object's prototype. The parser files both methods
    under ``Outer``, so neither is ``Root.run`` (#1373)."""
    store = _build(tmp_path, {
        "root.ts": "export class Root {\n  run() { return 0; }\n}\n",
        "base.ts": "export class Base {\n  run() { return 1; }\n}\n",
        "outer.ts": (
            "import { Root } from './root';\n"
            "import { Base } from './base';\n"
            "export class Outer extends Root {\n"
            "  make() {\n"
            "    return class extends Base {\n"
            "      run() { return super.run(); }\n"
            "    };\n"
            "  }\n"
            "  makeObject() {\n"
            "    return { run() { return super.run(); } };\n"
            "  }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        rows = _calls_to(store, "run")
        callers = query_graph("callers_of", f"{root}/root.ts::Root.run", str(root))
    finally:
        store.close()

    assert len(rows) == 2, rows
    for row in rows:
        assert row["target"] == "run", row
        assert row["tier"] == "UNRESOLVED", row
        assert row["extra"].get("unresolved_targets") == [], row
    assert callers["results"] == []


def test_a_super_call_in_a_named_class_inside_a_method_still_links(tmp_path):
    """A class declared inside a method has a name, and the parser files its
    methods under it, so its ``super`` still names its own parent (#1373)."""
    store = _build(tmp_path, {
        "u/Root.java": "package u;\nclass Root {\n  void run() {}\n}\n",
        "u/Base.java": "package u;\nclass Base {\n  void run() {}\n}\n",
        "u/Outer.java": (
            "package u;\n"
            "class Outer extends Root {\n"
            "  void make() {\n"
            "    class Local extends Base {\n"
            "      void run() { super.run(); }\n"
            "    }\n"
            "  }\n"
            "}\n"
        ),
        "root.ts": "export class Root {\n  run() { return 0; }\n}\n",
        "base.ts": "export class Base {\n  run() { return 1; }\n}\n",
        "outer.ts": (
            "import { Root } from './root';\n"
            "import { Base } from './base';\n"
            "export class Outer extends Root {\n"
            "  make() {\n"
            "    class Local extends Base {\n"
            "      run() { return super.run(); }\n"
            "    }\n"
            "    return new Local();\n"
            "  }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        java_row = _call_from(store, "Outer.java::Outer.Local.run", "run")
        ts_row = _call_from(store, "outer.ts::Outer.Local.run", "run")
    finally:
        store.close()

    assert java_row["target"] == f"{root}/u/Base.java::Base.run"
    assert ts_row["target"] == f"{root}/base.ts::Base.run"


def test_a_javascript_super_call_keeps_its_same_file_match(tmp_path):
    """The JavaScript parser writes no INHERITS edge, so the parent cannot be
    found from ``super``. The call keeps its old same-file match, and the
    parent class is not reported dead (#1373)."""
    store = _build(tmp_path, {
        "app.js": (
            "class Base {\n"
            "  render() { return 'b'; }\n"
            "}\n"
            "class Fancy extends Base {\n"
            "  render() { return super.render() + '!'; }\n"
            "}\n"
            "module.exports = { Fancy };\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        row = _call_from(store, "app.js::Fancy.render", "render")
        callers = query_graph("callers_of", f"{root}/app.js::Base.render", str(root))
        dead = {node["qualified_name"] for node in find_dead_code(store)}
    finally:
        store.close()

    assert row["target"] == f"{root}/app.js::Base.render"
    assert "unresolved_targets" not in row["extra"]
    assert {r["name"] for r in callers["results"]} == {"render"}
    assert f"{root}/app.js::Base" not in dead


def test_super_call_keeps_fallback_when_ts_extends_is_not_a_plain_name(tmp_path):
    """``extends b.Base`` (namespace import) and ``extends withLog(Base)``
    (mixin) are not plain parent names, so ``super.other()`` must not be
    settled as empty: import evidence still links to ``Base.other``,
    ``callers_of`` finds the caller, and ``Base`` is not reported dead (#1373)."""
    for label, child_source in (
        (
            "namespace",
            "import * as b from './base';\n\n"
            "export class C extends b.Base {\n"
            "  run() { return super.other(); }\n"
            "}\n",
        ),
        (
            "mixin",
            "import { Base, withLog } from './base';\n\n"
            "export class C extends withLog(Base) {\n"
            "  run() { return super.other(); }\n"
            "}\n",
        ),
        (
            "renamed",
            "import { Base as B } from './base';\n\n"
            "export class C extends B {\n"
            "  run() { return super.other(); }\n"
            "}\n",
        ),
    ):
        case_root = (tmp_path / label).resolve()
        store = _build(case_root, {
            "base.ts": (
                "export class Base {\n"
                "  other() { return 1; }\n"
                "}\n"
                "export function withLog<T>(cls: T): T { return cls; }\n"
            ),
            "c.ts": child_source,
        })
        try:
            row = _call_from(store, "c.ts::C.run", "other")
            callers = query_graph(
                "callers_of", f"{case_root}/base.ts::Base.other", str(case_root),
            )
            dead = {node["qualified_name"] for node in find_dead_code(store)}
        finally:
            store.close()

        assert row["target"] == f"{case_root}/base.ts::Base.other", (label, row)
        assert "unresolved_targets" not in row["extra"], (label, row)
        assert {r["name"] for r in callers["results"]} == {"run"}, (label, callers)
        assert f"{case_root}/base.ts::Base" not in dead, (label, dead)


def test_super_call_keeps_fallback_for_ts_barrel_and_java_wildcard_parent(tmp_path):
    """When an unknown parent's short name matches a class in the graph — such
    as a TypeScript barrel re-export or a Java ``import p.*;`` — ``super`` must
    not be settled as empty: ``callers_of`` still finds the caller and the
    parent class is not reported dead (#1373)."""
    ts_root = (tmp_path / "ts_barrel").resolve()
    ts_store = _build(ts_root, {
        "models/base.ts": "export class Base {\n  other() { return 1; }\n}\n",
        "models/index.ts": "export * from './base';\n",
        "c.ts": (
            "import { Base } from './models';\n\n"
            "export class C extends Base {\n"
            "  run() { return super.other(); }\n"
            "}\n"
        ),
    })
    try:
        ts_row = _call_from(ts_store, "c.ts::C.run", "other")
        ts_callers = query_graph(
            "callers_of", f"{ts_root}/models/base.ts::Base.other", str(ts_root),
        )
        ts_dead = {node["qualified_name"] for node in find_dead_code(ts_store)}
    finally:
        ts_store.close()

    assert "unresolved_targets" not in ts_row["extra"], ts_row
    assert {r["name"] for r in ts_callers["results"]} == {"run"}, ts_callers
    assert f"{ts_root}/models/base.ts::Base" not in ts_dead

    java_root = (tmp_path / "java_wildcard").resolve()
    java_store = _build(java_root, {
        "p/Base.java": (
            "package p;\n"
            "public class Base {\n"
            "  public int other() { return 1; }\n"
            "}\n"
        ),
        "q/C.java": (
            "package q;\n"
            "import p.*;\n"
            "public class C extends Base {\n"
            "  public int run() { return super.other(); }\n"
            "}\n"
        ),
    })
    try:
        java_row = _call_from(java_store, "q/C.java::C.run", "other")
        java_callers = query_graph(
            "callers_of", f"{java_root}/p/Base.java::Base.other", str(java_root),
        )
        java_dead = {node["qualified_name"] for node in find_dead_code(java_store)}
    finally:
        java_store.close()

    assert "unresolved_targets" not in java_row["extra"], java_row
    assert {r["name"] for r in java_callers["results"]} == {"run"}, java_callers
    assert f"{java_root}/p/Base.java::Base" not in java_dead
