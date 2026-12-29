"""A diff that only touches the lines above a definition changes that definition.

``line_start`` is the first line of the grammar's definition node. Python,
Rust, TypeScript, Dart and C++ keep decorators, attributes and template headers
outside that node, so a review of a diff that dropped ``@login_required`` or
moved a route said that no function changed. Added in PR #1339.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_review_graph.changes import analyze_changes
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser


@pytest.fixture()
def changed(tmp_path: Path):
    """Commit *old*, write *new* over it, and name the changed definitions."""
    stores: list[GraphStore] = []

    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    def _changed(
        name: str, old: str, new: str, *, removed: tuple[str, ...] = (),
        indent_heuristic: bool = True,
    ) -> set[str]:
        assert old != new
        path = tmp_path / name
        _git("init", "-q")
        _git("config", "user.email", "test@example.com")
        _git("config", "user.name", "Test")
        if not indent_heuristic:
            _git("config", "diff.indentHeuristic", "false")
        path.write_text(old, encoding="utf-8")
        _git("add", name)
        _git("commit", "-q", "-m", "base")
        path.write_text(new, encoding="utf-8")
        store = GraphStore(tmp_path / ".code-review-graph" / "graph.db")
        stores.append(store)
        full_build(tmp_path, store)
        result = analyze_changes(store, [name], repo_root=str(tmp_path), base="HEAD")
        assert [r["name"] for r in result["removed_symbols"]] == list(removed)
        return {f["name"] for f in result["changed_functions"]}

    yield _changed
    for store in stores:
        store.close()


VIEWS = """\
from app import app, cached, login_required


@app.get("/")
@cached
def index():
    return "index"


@app.get("/users")
@login_required
@cached
def users():
    return "users"


@app.get("/about")
@cached
def about():
    return "about"
"""


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"/users"', '"/people"'),
        ("@login_required\n", ""),
        ('@app.get("/users")\n', ""),
        ("@login_required\n", "@login_required\n@cached\n"),
    ],
    ids=["edited", "dropped", "first-dropped", "added"],
)
def test_a_python_decorator_belongs_to_its_function(changed, old, new):
    assert changed("views.py", VIEWS, VIEWS.replace(old, new)) == {"users"}


def test_dropping_the_only_decorator_changes_the_function(changed):
    old = "def a():\n    pass\n\n\n@guard\ndef b():\n    pass\n"
    assert changed("m.py", old, old.replace("@guard\n", "")) == {"b"}


def test_lines_between_decorated_functions_change_neither(changed):
    new = VIEWS.replace('"users"\n', '"users"\n\n\nLIMIT = 3\n')
    assert changed("views.py", VIEWS, new) == set()


def test_a_new_decorated_function_leaves_its_neighbours_unchanged(changed):
    added = '@app.get("/new")\n@cached\ndef new():\n    return "new"\n\n\n'
    new = VIEWS.replace('@app.get("/about")', added + '@app.get("/about")')
    assert changed("views.py", VIEWS, new) == {"new"}


@pytest.mark.parametrize(
    ("name", "source", "old", "new", "expected"),
    [
        ("m.py", "@dataclass\nclass A:\n    x: int\n",
         "@dataclass", "@dataclass(frozen=True)", {"A"}),
        ("m.rs", "fn a() {}\n\n#[cfg(unix)]\n/// Doc.\n#[inline]\nfn b() {}\n",
         "unix", "windows", {"b"}),
        ("m.rs", "fn a() {}\n\n#[derive(Clone)]\nstruct B { x: i32 }\n",
         "Clone", "Clone, Copy", {"B"}),
        ("m.ts", "class A {\n  a() {}\n\n  @Get('b')\n  // Why.\n  @Auth()\n  b() {}\n}\n",
         "'b'", "'c'", {"A", "b"}),
        ("m.ts", "@Controller('a')\nexport class A {}\n\nexport class B {}\n",
         "'a'", "'b'", {"A"}),
        ("m.dart", "void a() {}\n\n@Deprecated('x')\nvoid b() {}\n",
         "'x'", "'y'", {"b"}),
        ("m.cpp", "int a() { return 1; }\n\ntemplate <typename T>\nT b(T x) { return x; }\n",
         "<typename T>", "<class T>", {"b"}),
    ],
    ids=["python-class", "rust-fn", "rust-struct", "ts-method", "ts-exported-class",
         "dart", "cpp-template"],
)
def test_other_definitions(changed, name, source, old, new, expected):
    assert changed(name, source, source.replace(old, new)) == expected


def test_line_start_stays_on_the_definition():
    nodes, _ = CodeParser().parse_bytes(Path("/repo/views.py"), VIEWS.encode())
    users = next(node for node in nodes if node.name == "users")
    assert (users.line_start, users.extra["lines_above"]) == (13, 3)


COMPACT = """\
@cached
def a():
    pass
@cached
def b():
    pass
@cached
def c():
    pass
"""
SPACED = COMPACT.replace("    pass\n@", "    pass\n\n\n@")


@pytest.mark.parametrize("layout", ["compact", "spaced"])
@pytest.mark.parametrize("indent_heuristic", [True, False], ids=["heuristic", "no-heuristic"])
def test_a_slid_hunk_leaves_the_next_decorated_function_alone(
    changed, layout, indent_heuristic,
):
    # Git slides a hunk that adds or removes all of b down by one line, onto
    # the ``@cached`` that starts c, unless the indent heuristic (on by
    # default, and passed on purpose) picks a better place.
    with_b = COMPACT if layout == "compact" else SPACED
    gap = "" if layout == "compact" else "\n\n"
    without_b = with_b.replace("@cached\ndef b():\n    pass\n" + gap, "")
    assert changed(
        "m.py", without_b, with_b, indent_heuristic=indent_heuristic,
    ) == {"b"}


@pytest.mark.parametrize("layout", ["compact", "spaced"])
@pytest.mark.parametrize("indent_heuristic", [True, False], ids=["heuristic", "no-heuristic"])
def test_removing_a_decorated_function_leaves_the_next_one_alone(
    changed, layout, indent_heuristic,
):
    with_b = COMPACT if layout == "compact" else SPACED
    gap = "" if layout == "compact" else "\n\n"
    without_b = with_b.replace("@cached\ndef b():\n    pass\n" + gap, "")
    assert changed(
        "m.py", with_b, without_b, removed=("b",), indent_heuristic=indent_heuristic,
    ) == set()


def test_a_decorator_added_on_top_of_an_identical_one_counts(changed):
    new = COMPACT.replace("@cached\ndef c", "@cached\n@cached\ndef c")
    assert changed("m.py", COMPACT, new) == {"c"}
