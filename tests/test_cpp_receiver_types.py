"""A C++ member call is linked to the class its receiver is declared as.

``j.run()`` on a ``Job& j`` recorded the receiver but never its type, so the
call stayed unresolved. See: #1435
"""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.parser import CodeParser

_CLASSES = """#include <memory>
struct Base { int inherited() { return 0; } };
struct Job : Base {
    int run() { return 1; }
    int over(int a) { return a; }
    int over(double a) { return 1; }
};
struct Other { int run() { return 2; } };
namespace ns { struct Deep { int run() { return 3; } }; }
"""


def _store(tmp_path: Path, files: dict[str, str]) -> GraphStore:
    store = GraphStore(tmp_path / "graph.db")
    parser = CodeParser()
    for name, text in files.items():
        path = tmp_path / name
        path.write_text(text)
        store.store_file_nodes_edges(str(path), *parser.parse_file(path))
    store.commit()
    store.resolve_cpp_scoped_call_targets()
    return store


def _targets(store: GraphStore, method: str) -> list[str]:
    """What each call to *method* names, without the folder, in line order."""
    rows = store._conn.execute(
        "SELECT target_qualified FROM edges WHERE kind = 'CALLS' "
        "AND extra LIKE '%\"receiver\"%' ORDER BY line, id"
    ).fetchall()
    names = [row[0].rsplit("/", 1)[-1] for row in rows]
    return [name for name in names if name.split("(")[0].endswith(method)]


@pytest.mark.parametrize(("code", "target"), [
    ("int f(Job& j) { return j.run(); }", "Job.run()"),
    ("int f(const Job& j) { return j.run(); }", "Job.run()"),
    ("int f(Job* j) { return j->run(); }", "Job.run()"),
    ("int f() { Job j; return j.run(); }", "Job.run()"),
    ("int f() { Job j{1}; return j.run(); }", "Job.run()"),
    ("int f() { Job *p = get(), j; return j.run(); }", "Job.run()"),
    ("int f(std::unique_ptr<Job> j) { return j->run(); }", "Job.run()"),
    ("int f() { auto j = new Job(); return j->run(); }", "Job.run()"),
    ("int f() { auto j = std::make_shared<Job>(); return j->run(); }", "Job.run()"),
    ("int f(ns::Deep& d) { return d.run(); }", "ns.Deep.run()"),
    ("int f() { for (Job& j : all) j.run(); }", "Job.run()"),
    ("int f() { if (Job* j = get()) j->run(); }", "Job.run()"),
    ("int f() { try {} catch (const Job& j) { j.run(); } }", "Job.run()"),
    ("struct H { Job j; int f() { return j.run(); } };", "Job.run()"),
    ("struct H { Job j; int f(Other& j) { return this->j.run(); } };", "Job.run()"),
    ("struct H { Job j; int f(); };\nint H::f() { return j.run(); }", "Job.run()"),
    # An inner declaration hides the outer one.
    ("int f(Job& j) {\n  Other j;\n  return j.run(); }", "Other.run()"),
    ("int f(Job& j) {\n  { Other j; }\n  return j.run(); }", "Job.run()"),
    ("struct H { Job j; int f(Other& j) { return j.run(); } };", "Other.run()"),
    ("int f(Job& j) {\n  auto g = [](Other& j) {\n  return j.run(); }; }", "Other.run()"),
    ("int f(Job& j) { int make(Other& j); return j.run(); }", "Job.run()"),
])
def test_call_links_to_the_declared_class(tmp_path, code, target):
    with _store(tmp_path, {"m.cpp": f"{_CLASSES}{code}\n"}) as store:
        assert _targets(store, "run") == [f"m.cpp::{target}"]


@pytest.mark.parametrize("code", [
    "int f() { auto j = make(); return j.run(); }",
    "int f(Job& j) {\n  for (auto& j : all) { j.run(); } }",
    # ``.`` on a pointer and ``->`` on a value are calls on something else.
    "int f(std::unique_ptr<Job> j) { return j.run(); }",
    "int f(Job j) { return j->run(); }",
    "int f(Job** j) { return j->run(); }",
    "int f() { Job j[3]; return j->run(); }",
    "int f() { Job j(); return j.run(); }",
    # Two variables of one name on one line.
    "int f(Job& j) { { Other j; j.run(); } return 0; } int g(Job& j) { return j.run(); }",
])
def test_call_without_a_sure_class_stays_unresolved(tmp_path, code):
    with _store(tmp_path, {"m.cpp": f"{_CLASSES}{code}\n"}) as store:
        assert set(_targets(store, "run")) == {"run"}


def test_overloads_are_listed_not_guessed(tmp_path):
    code = f"{_CLASSES}int f(Job& j) {{ return j.over(1); }}\n"
    with _store(tmp_path, {"m.cpp": code}) as store:
        assert _targets(store, "over") == ["over"]
        edge = next(
            edge for edge in store.get_edges_by_target("over") if edge.kind == "CALLS"
        )
        assert [name.rsplit("::", 1)[-1] for name in edge.extra["ambiguous_targets"]] == [
            "Job.over(double)", "Job.over(int)",
        ]


def test_class_in_a_header_and_its_base(tmp_path):
    files = {
        "job.hpp": (
            "namespace app {\n"
            "class Base { public: int inherited() { return 0; } };\n"
            "class Job : public Base { public: int run() { return 1; } int stop(); };\n"
            "}\n"
        ),
        "job.cpp": '#include "job.hpp"\nnamespace app { int Job::stop() { return 1; } }\n',
        "main.cpp": (
            '#include "job.hpp"\nnamespace app {\n'
            "int go(Job& j) {\n  j.inherited();\n  j.stop();\n  return j.run();\n}\n}\n"
        ),
    }
    with _store(tmp_path, files) as store:
        assert _targets(store, "run") == ["job.hpp::app.Job.run()"]
        assert _targets(store, "inherited") == ["job.hpp::app.Base.inherited()"]
        # A declaration and its definition are two nodes, so both are listed,
        # as they are for a ``Job::stop()`` call.
        edge = next(e for e in store.get_edges_by_target("stop") if e.kind == "CALLS")
        assert [name.rsplit("/", 1)[-1] for name in edge.extra["ambiguous_targets"]] == [
            "job.cpp::app.Job.stop()", "job.hpp::app.Job.stop()",
        ]


def test_link_follows_the_method_when_it_goes_and_returns(tmp_path):
    job = "struct Job { int run() { return 1; } };\n"
    main = '#include "job.hpp"\nint go(Job& j) { return j.run(); }\n'
    with _store(tmp_path, {"job.hpp": job, "main.cpp": main}) as store:
        path = tmp_path / "job.hpp"
        for text, expected in (
            ("struct Job { int stop() { return 1; } };\n", "run"),
            (job, "job.hpp::Job.run()"),
        ):
            path.write_text(text)
            store.store_file_nodes_edges(str(path), *CodeParser().parse_file(path))
            store.commit()
            store.resolve_cpp_scoped_call_targets()
            assert _targets(store, "run") == [expected]
