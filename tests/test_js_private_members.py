"""JavaScript and TypeScript ``#private`` methods are symbols of their class."""

import pytest

from code_review_graph.incremental import full_build
from code_review_graph.graph import GraphStore
from code_review_graph.parser import CodeParser
from code_review_graph.tools.query import query_graph

SOURCE = """\
export function helper() {
  return 1;
}

export class Queue {
  run() {
    return this.#run();
  }

  #run() {
    return helper();
  }

  static async #load() {
    return helper();
  }

  #retry = () => {
    return this.#run();
  };
}
"""


def _parse(tmp_path, name):
    path = tmp_path / name
    path.write_text(SOURCE, encoding="utf-8")
    nodes, edges = CodeParser().parse_file(path)
    prefix = f"{path.as_posix()}::"
    functions = {
        (node.parent_name, node.name): node for node in nodes if node.kind == "Function"
    }
    calls = {
        (edge.source.removeprefix(prefix), edge.target.removeprefix(prefix), edge.line)
        for edge in edges if edge.kind == "CALLS"
    }
    return functions, calls


@pytest.mark.parametrize("name", ["queue.js", "queue.ts", "queue.tsx"])
def test_private_methods_are_members_beside_public_ones(tmp_path, name):
    functions, _calls = _parse(tmp_path, name)
    assert set(functions) == {
        (None, "helper"),
        ("Queue", "run"),
        ("Queue", "#run"),
        ("Queue", "#load"),
        ("Queue", "#retry"),
    }
    assert functions["Queue", "run"].line_start == 6
    assert functions["Queue", "#run"].line_start == 10


@pytest.mark.parametrize("name", ["queue.js", "queue.ts", "queue.tsx"])
def test_calls_link_to_and_from_private_methods(tmp_path, name):
    _functions, calls = _parse(tmp_path, name)
    assert calls == {
        ("Queue.run", "Queue.#run", 7),
        ("Queue.#run", "helper", 11),
        ("Queue.#load", "helper", 15),
        ("Queue.#retry", "Queue.#run", 19),
    }


def test_callers_query_goes_through_a_private_method(tmp_path):
    (tmp_path / "queue.js").write_text(SOURCE, encoding="utf-8")
    db_path = tmp_path / ".code-review-graph" / "graph.db"
    db_path.parent.mkdir()
    with GraphStore(db_path) as store:
        full_build(tmp_path, store)

    def callers(target):
        result = query_graph("callers_of", target, repo_root=str(tmp_path))
        return {row["name"] for row in result["results"]}

    assert callers("queue.js::helper") == {"#run", "#load"}
    assert callers("queue.js::Queue.#run") == {"run", "#retry"}
