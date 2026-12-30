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

from code_review_graph import graph as graph_module
from code_review_graph.graph import GraphStore
from code_review_graph.inheritance import java_params_rank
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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


JAVA_OVERLOAD = {
    "src/Base.java": (
        "public class Base {\n"
        "    public String text() { return null; }\n"
        "}\n"
    ),
    "src/Doc.java": (
        "public class Doc extends Base {\n"
        "    public Doc text(String value) { return this; }\n"
        "}\n"
    ),
    "src/Use.java": (
        "public class Use {\n"
        "    static String none(Doc d) { return d.text(); }\n"
        "    static Doc one(Doc d) { return d.text(\"x\"); }\n"
        "}\n"
    ),
}


def test_java_call_only_the_inherited_overload_fits_reaches_the_ancestor(tmp_path):
    """``Doc`` adds ``text(String)``; ``d.text()`` still runs ``Base.text()``. See: #1356"""
    store = _build(tmp_path, JAVA_OVERLOAD)
    root = tmp_path.resolve()
    try:
        none = _call_from(store, "Use.none", "text")
        one = _call_from(store, "Use.one", "text")
    finally:
        store.close()

    assert none["target"] == f"{root}/src/Base.java::Base.text"
    assert none["extra"]["inherited_endpoint"] == f"{root}/src/Doc.java::Doc.text"
    assert one["target"] == f"{root}/src/Doc.java::Doc.text"
    assert "inherited_endpoint" not in one["extra"]


def test_java_ancestor_that_cannot_take_the_arguments_is_passed_over(tmp_path):
    store = _build(tmp_path, {
        **JAVA_OVERLOAD,
        "src/Base.java": (
            "public class Base extends Root {\n"
            "    public Base text(String a, String b) { return this; }\n"
            "}\n"
        ),
        "src/Root.java": (
            "public class Root {\n"
            "    public String text() { return null; }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        row = _call_from(store, "Use.none", "text")
    finally:
        store.close()

    assert row["target"] == f"{root}/src/Root.java::Root.text"


@pytest.mark.parametrize("params", [
    "(java.util.Map<String, Integer> counts)",
    '(@Named("a, b") String value)',
    '(@Named("), x") String value)',
    "(final int[] values /* one, two */)",
    "(Doc this, String value)",
], ids=["generic", "annotation-comma", "annotation-bracket", "comment", "receiver"])
def test_java_params_rank_counts_only_declared_parameters(params):
    assert java_params_rank(params, 0) == 0
    assert java_params_rank(params, 1) == 1
    assert java_params_rank(params, 2) == 0


def test_java_params_rank_distinguishes_fixed_from_expanded_varargs():
    assert java_params_rank("(String... parts)", 0) == 2
    assert java_params_rank("(String... parts)", 1) == 1
    assert java_params_rank("(String... parts)", 3) == 2
    assert java_params_rank("(int count, String... parts)", 0) == 0
    assert java_params_rank("(int count, String... parts)", 1) == 2
    assert java_params_rank("(int count, String... parts)", 2) == 1


@pytest.mark.parametrize("params, call", [
    ("String... parts", '"a", "b", "c"'),
    ("java.util.Map<String, Integer> counts", "null"),
    ("@Named(\"a, b\") String value", '"x"'),
    ("final int[] values /* one, two */", "new int[] {1, 2}"),
    ("Doc this, String value", '"x"'),
])
def test_java_method_that_takes_the_arguments_keeps_the_call(tmp_path, params, call):
    """Commas that separate no parameter, and varargs, do not move a call."""
    store = _build(tmp_path, {
        **JAVA_OVERLOAD,
        "src/Doc.java": (
            "public class Doc extends Base {\n"
            f"    public String text({params}) {{ return null; }}\n"
            "}\n"
        ),
        "src/Use.java": (
            "public class Use {\n"
            f"    static String use(Doc d) {{ return d.text({call}); }}\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        row = _call_from(store, "Use.use", "text")
    finally:
        store.close()

    assert row["target"] == f"{root}/src/Doc.java::Doc.text"


def test_java_two_argument_counts_on_one_line_stay_on_the_subclass(tmp_path):
    """One stored edge stands for both calls, so its count proves nothing."""
    store = _build(tmp_path, {
        **JAVA_OVERLOAD,
        "src/Use.java": (
            "public class Use {\n"
            "    static String both(Doc d) { d.text(\"x\"); return d.text(); }\n"
            "}\n"
        ),
    })
    root = tmp_path.resolve()
    try:
        row = _call_from(store, "Use.both", "text")
    finally:
        store.close()

    assert row["target"] == f"{root}/src/Doc.java::Doc.text"


def test_java_an_update_moves_the_call_as_the_overload_comes_and_goes(tmp_path):
    root = tmp_path.resolve()
    store = _build(root, JAVA_OVERLOAD)
    try:
        for text, target in (
            (
                "public class Doc extends Base {\n"
                "    public String text() { return null; }\n"
                "}\n",
                "src/Doc.java::Doc.text",
            ),
            (JAVA_OVERLOAD["src/Doc.java"], "src/Base.java::Base.text"),
        ):
            _write(root, {"src/Doc.java": text})
            _parse_into(store, root, "src/Doc.java")
            run_post_processing(store)
            assert _call_from(store, "Use.none", "text")["target"] == f"{root}/{target}"
    finally:
        store.close()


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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    root = tmp_path.resolve()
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
    store = _build(root, CHAIN)
    try:
        assert _call_from(store, "E.run", "m")["target"] == f"{root}/a.ts::A.m"

        _write(root, {"b.ts": (
            "import { A } from './a';\n\n"
            "export class B extends A {\n  m(): number { return 2; }\n}\n"
        )})
        _parse_into(store, root, "b.ts")
        run_post_processing(store)
        assert _call_from(store, "E.run", "m")["target"] == f"{root}/b.ts::B.m"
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
        tuple(part.replace(str(fresh_root.resolve()), str(root)) if isinstance(part, str)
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
    assert row["extra"]["claimed_endpoint"] == f"{root}/e.ts::E.m"
    assert "inherited_endpoint" not in row["extra"]
    assert row["tier"] == "UNRESOLVED"


def test_a_settled_call_is_taken_up_once_the_ancestor_appears(tmp_path):
    root = tmp_path.resolve()
    store = _build(root, {**CHAIN, "a.ts": "export class A {\n}\n"})
    try:
        settled = _call_from(store, "E.run", "m")
        assert settled["extra"]["claimed_endpoint"] == f"{root}/e.ts::E.m"

        _write(root, {"a.ts": CHAIN["a.ts"]})
        _parse_into(store, root, "a.ts")
        store.refresh_target_resolution()
        row = _call_from(store, "E.run", "m")
    finally:
        store.close()

    assert row["target"] == f"{root}/a.ts::A.m"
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
    root = tmp_path.resolve()
    try:
        row = _call_from(store, "app.py::run", "make")
        dead = {node["name"] for node in find_dead_code(store)}
    finally:
        store.close()

    assert row["target"] == f"{root}/base.py::Base.make"
    assert "Util" not in dead


@pytest.mark.parametrize("base_methods, doc_methods", [
    (
        "public String text() { return null; }",
        "public String text(String a) { return null; } "
        "public String text(String a, String b) { return null; }",
    ),
    (
        "public String text() { return null; }",
        "public String text(String... parts) { return null; }",
    ),
    (
        "public String text(String a) { return null; } "
        "public String text() { return null; }",
        "public String text(String a, String b) { return null; }",
    ),
], ids=["colliding-subclass", "fixed-before-varargs", "colliding-ancestor"])
def test_java_compatible_ancestor_overload_wins(tmp_path, base_methods, doc_methods):
    store = _build(tmp_path, {
        "src/Base.java": f"public class Base {{ {base_methods} }}",
        "src/Doc.java": f"public class Doc extends Base {{ {doc_methods} }}",
        "src/Use.java": "public class Use { static String use(Doc d) { return d.text(); } }",
    })
    try:
        rows = [row for row in _calls(store) if row["source"].endswith("Use.use")]
        assert len(rows) == 1, rows
        call = rows[0]
        node = store.get_node(call["target"])
        assert node is not None, call
        assert node.file_path == str(tmp_path.resolve() / "src/Base.java"), call
        assert node.params == "()", call
        assert "ambiguous_targets" not in call["extra"]
        assert call["extra"]["inherited_endpoint"].endswith("Doc.java::Doc.text")
    finally:
        store.close()


def test_java_same_file_collision_reaches_ancestor(tmp_path):
    store = _build(tmp_path, {
        "src/Base.java": "class Base { String text() { return null; } }",
        "src/Doc.java": (
            "class Doc extends Base {\n"
            " String text(String a) { return null; }\n"
            " String text(String a, String b) { return null; }\n"
            "}\n"
            "class Use { static String use(Doc d) { return d.text(); } }\n"
        ),
    })
    try:
        call = next(row for row in _calls(store) if row["source"].endswith("Use.use"))
        assert call["target"] == f"{tmp_path.resolve()}/src/Base.java::Base.text", call
        assert "collision_endpoint" not in call["extra"]
    finally:
        store.close()


def test_java_ancestor_ambiguity_keeps_only_compatible_overloads(tmp_path):
    store = _build(tmp_path, {
        "src/Base.java": (
            "class Base {\n"
            " String text() { return null; }\n"
            " String text(String a) { return null; }\n"
            " String text(int a) { return null; }\n"
            "}\n"
        ),
        "src/Doc.java": "class Doc extends Base { String text(String a, String b) { return a; } }",
        "src/Use.java": 'class Use { static String use(Doc d) { return d.text("x"); } }',
    })
    try:
        call = next(row for row in _calls(store) if row["source"].endswith("Use.use"))
        assert call["tier"] == "AMBIGUOUS", call
        candidates = [store.get_node(name) for name in call["extra"]["ambiguous_targets"]]
        assert {node.params for node in candidates if node} == {"(String a)", "(int a)"}
    finally:
        store.close()


def test_java_fixed_ancestor_added_and_removed_without_reparsing_caller(tmp_path):
    root = tmp_path.resolve()
    base = "class Base { String text() { return null; } }"
    empty = "class Base {}"
    store = _build(root, {
        "src/Base.java": base,
        "src/Doc.java": (
            "class Doc extends Base { String text(String... parts) { return null; } }"
        ),
        "src/Use.java": "class Use { static String use(Doc d) { return d.text(); } }",
    })
    try:
        def check(file_name, owner):
            call = next(row for row in _calls(store) if row["source"].endswith("Use.use"))
            assert call["target"] == f"{root}/src/{file_name}.java::{owner}.text", call
            assert call["tier"] == ("INFERRED" if owner == "Base" else "EXTRACTED"), call

        check("Base", "Base")
        _write(root, {"src/Base.java": empty})
        _parse_into(store, root, "src/Base.java")
        run_post_processing(store)
        check("Doc", "Doc")
        _write(root, {"src/Base.java": base})
        _parse_into(store, root, "src/Base.java")
        run_post_processing(store)
        check("Base", "Base")
    finally:
        store.close()


def test_java_equal_arity_varargs_can_receive_array(tmp_path):
    store = _build(tmp_path, {
        "src/Base.java": "class Base { String text() { return null; } }",
        "src/Doc.java": (
            "class Doc extends Base { String text(String... parts) { return null; } }"
        ),
        "src/Use.java": (
            "class Use { static String use(Doc d, String[] words) { return d.text(words); } }"
        ),
    })
    try:
        call = next(row for row in _calls(store) if row["source"].endswith("Use.use"))
        assert call["target"] == f"{tmp_path.resolve()}/src/Doc.java::Doc.text", call
    finally:
        store.close()


def test_java_colliding_ancestor_identity_tracks_changed_parameters(tmp_path):
    root = tmp_path.resolve()
    two = (
        "class Base {\n"
        " String text(String a) { return null; }\n"
        " String text() { return null; }\n"
        "}\n"
    )
    one = "class Base { String text() { return null; } }"
    store = _build(root, {
        "src/Base.java": two,
        "src/Doc.java": (
            "class Doc extends Base { String text(String a, String b) { return a; } }"
        ),
        "src/Use.java": "class Use { static String use(Doc d) { return d.text(); } }",
    })
    try:
        for base in (two, one, two):
            _write(root, {"src/Base.java": base})
            _parse_into(store, root, "src/Base.java")
            run_post_processing(store)
            call = next(row for row in _calls(store) if row["source"].endswith("Use.use"))
            node = store.get_node(call["target"])
            assert node and node.params == "()" and node.file_path == str(root / "src/Base.java")
            assert call["tier"] == "INFERRED", call
            snapshot = _snapshot(store)
            store.refresh_target_resolution()
            assert _snapshot(store) == snapshot
    finally:
        store.close()



@pytest.mark.parametrize("with_parent", [False, True], ids=["no-parents", "one-subclass"])
def test_java_inheritance_pass_skips_decoding_unrelated_calls(tmp_path, monkeypatch, with_parent):
    root = tmp_path.resolve()
    files = {
        "src/Plain.java": (
            "class Plain { void target() {} void run() {\n"
            + " this.target();\n" * 100
            + "} }\n"
        ),
    }
    if with_parent:
        files.update({
            "src/Base.java": "class Base { void text() {} }",
            "src/Doc.java": (
                "class Doc extends Base { void text(String s) {} "
                "void run() { this.text(); } }"
            ),
        })
    store = _build(root, files)
    try:
        unrelated = [
            row for row in _calls(store)
            if row["source"].endswith("Plain.run")
        ]
        assert len(unrelated) == 100
        assert all(row["extra"].get("argument_count") == 0 for row in unrelated)
        before = _snapshot(store)
        decode = graph_module._load_edge_extra
        decoded = []

        def record(raw):
            decoded.append(raw)
            return decode(raw)

        monkeypatch.setattr(graph_module, "_load_edge_extra", record)
        assert store._resolve_inherited_endpoints() == 0
        assert len(decoded) == (1 if with_parent else 0)
        assert _snapshot(store) == before
    finally:
        store.close()
