"""Regression tests for Kotlin extension function call resolution (issue #1434)."""

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.parser import CodeParser


def _build_graph(tmp_path: Path, files: dict[str, str]) -> GraphStore:
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    store = GraphStore(tmp_path / "graph.db")
    parser = CodeParser(tmp_path)
    for rel in files:
        path = tmp_path / rel
        nodes, edges = parser.parse_file(path)
        store.store_file_nodes_edges(str(path), nodes, edges)
    store.resolve_bare_call_targets()
    return store


def _callees(store: GraphStore, caller_file: Path, caller_name: str) -> list[str]:
    caller_q = f"{caller_file}::{caller_name}"
    edges = store.get_edges_by_source(caller_q)
    return [e.target_qualified for e in edges if e.kind == "CALLS"]


def test_kotlin_extension_functions_resolve_on_typed_receivers(tmp_path: Path) -> None:
    """Exact repro from #1434: same-file and same-package extensions on User and String."""
    store = _build_graph(
        tmp_path,
        {
            "Text.kt": (
                "package demo\n\n"
                "class User(val name: String)\n\n"
                "fun User.hello() = \"hi \" + name\n"
                "fun String.shout() = this + \"!\"\n"
            ),
            "Main.kt": (
                "package demo\n\n"
                "fun String.twice() = this + this\n\n"
                "fun greet(u: User) = u.hello()\n"
                "fun loud(s: String) = s.shout()\n"
                "fun double(s: String) = s.twice()\n"
                "fun literal() = \"x\".twice()\n"
            ),
        },
    )
    text_kt = tmp_path / "Text.kt"
    main_kt = tmp_path / "Main.kt"

    assert f"{text_kt}::hello" in _callees(store, main_kt, "greet")
    assert f"{text_kt}::shout" in _callees(store, main_kt, "loud")
    assert f"{main_kt}::twice" in _callees(store, main_kt, "double")
    assert f"{main_kt}::twice" in _callees(store, main_kt, "literal")


def test_kotlin_extension_cross_package_explicit_and_wildcard_imports(tmp_path: Path) -> None:
    store = _build_graph(
        tmp_path,
        {
            "demo/Ext.kt": (
                "package demo\n\n"
                "fun String.shout() = this + \"!\"\n"
                "fun String.whisper() = this.lowercase()\n"
            ),
            "app/Explicit.kt": (
                "package app\n\n"
                "import demo.shout\n\n"
                "fun run(s: String) = s.shout()\n"
            ),
            "app/Wildcard.kt": (
                "package app\n\n"
                "import demo.*\n\n"
                "fun run(s: String) = s.whisper()\n"
            ),
            "app/Unimported.kt": (
                "package app\n\n"
                "fun run(s: String) = s.shout()\n"
            ),
        },
    )
    ext_kt = tmp_path / "demo/Ext.kt"

    assert f"{ext_kt}::shout" in _callees(store, tmp_path / "app/Explicit.kt", "run")
    assert f"{ext_kt}::whisper" in _callees(store, tmp_path / "app/Wildcard.kt", "run")
    assert f"{ext_kt}::shout" not in _callees(store, tmp_path / "app/Unimported.kt", "run")


def test_kotlin_member_function_takes_precedence_over_extension(tmp_path: Path) -> None:
    store = _build_graph(
        tmp_path,
        {
            "Main.kt": (
                "package demo\n\n"
                "class User {\n"
                "    fun hello() = \"member\"\n"
                "}\n\n"
                "fun User.hello() = \"extension\"\n\n"
                "fun greet(u: User) = u.hello()\n"
            ),
        },
    )
    main_kt = tmp_path / "Main.kt"
    callees = _callees(store, main_kt, "greet")

    assert f"{main_kt}::User.hello" in callees
    assert f"{main_kt}::hello" not in callees


def test_kotlin_extension_wrong_receiver_type_stays_unresolved(tmp_path: Path) -> None:
    store = _build_graph(
        tmp_path,
        {
            "Main.kt": (
                "package demo\n\n"
                "class User\n"
                "class Admin\n\n"
                "fun User.hello() = \"hi\"\n\n"
                "fun wrong(a: Admin) = a.hello()\n"
            ),
        },
    )
    main_kt = tmp_path / "Main.kt"
    callees = _callees(store, main_kt, "wrong")

    assert f"{main_kt}::hello" not in callees


def test_kotlin_same_file_class_and_nullable_extension_receivers(tmp_path: Path) -> None:
    """Same-file class + extension, nullable receiver, property, and local variable."""
    store = _build_graph(
        tmp_path,
        {
            "Main.kt": (
                "package demo\n\n"
                "class User(val name: String)\n\n"
                "fun User.hello() = \"hi \" + name\n"
                "fun User?.maybeHello() = \"maybe\"\n\n"
                "fun onParam(u: User) = u.hello()\n"
                "fun onNullable(u: User?) = u.maybeHello()\n"
                "fun onLocal(x: User) {\n"
                "    val local: User = x\n"
                "    local.hello()\n"
                "}\n"
                "class Box(val u: User) {\n"
                "    fun greet() = u.hello()\n"
                "}\n"
            ),
        },
    )
    main_kt = tmp_path / "Main.kt"

    assert f"{main_kt}::hello" in _callees(store, main_kt, "onParam")
    assert f"{main_kt}::maybeHello" in _callees(store, main_kt, "onNullable")
    assert f"{main_kt}::hello" in _callees(store, main_kt, "onLocal")
    assert f"{main_kt}::hello" in _callees(store, main_kt, "Box.greet")
