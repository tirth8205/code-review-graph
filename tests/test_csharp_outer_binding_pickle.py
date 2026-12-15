"""C# outer bindings must survive the process pool (PR #1215, issue #1214).

A call from a nested class to a field of its outer class carries a
``parser._OuterBinding`` in ``extra["receiver_type"]``. The process-pool
parser pickles every worker result, so the value has to round-trip with its
``levels``; before the fix the parent failed with ``TypeError`` and the pool
broke with ``BrokenProcessPool``.
"""

import pickle
from pathlib import Path
from unittest import mock

from code_review_graph import incremental
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser, _OuterBinding

_SOURCE = """\
namespace Demo;

public class Service { public void Run() { } }

public class Outer
{
    private static Service _service = new Service();

    public class Inner
    {
        public void Call() { _service.Run(); }
    }
}
"""


def test_outer_binding_pickle_round_trip_keeps_value_and_levels():
    restored = pickle.loads(pickle.dumps(_OuterBinding("Service", 2)))

    assert isinstance(restored, _OuterBinding)
    assert restored == "Service"
    assert restored.levels == 2


def test_parsed_nested_call_edge_pickles_with_its_receiver_levels(tmp_path):
    path = tmp_path / "Outer.cs"
    path.write_text(_SOURCE, encoding="utf-8")

    nodes, edges = CodeParser(tmp_path).parse_bytes(path, _SOURCE.encode())
    receivers = [
        edge.extra["receiver_type"]
        for edge in edges
        if edge.kind == "CALLS" and "receiver_type" in edge.extra
    ]
    assert any(isinstance(receiver, _OuterBinding) for receiver in receivers)

    restored_nodes, restored_edges = pickle.loads(pickle.dumps((nodes, edges)))

    restored = [
        edge.extra["receiver_type"]
        for edge in restored_edges
        if edge.kind == "CALLS" and "receiver_type" in edge.extra
    ]
    assert [(str(r), getattr(r, "levels", 0)) for r in restored] == [
        (str(r), getattr(r, "levels", 0)) for r in receivers
    ]
    assert len(restored_nodes) == len(nodes)


def test_full_build_with_process_pool_survives_nested_outer_field_call(
    tmp_path: Path, monkeypatch,
):
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "process")
    monkeypatch.delenv("CRG_SERIAL_PARSE", raising=False)
    # Eight or more files take the parallel path.
    for index in range(9):
        (tmp_path / f"O{index}.cs").write_text(
            _SOURCE.replace("Outer", f"Outer{index}").replace("Service", f"Service{index}"),
            encoding="utf-8",
        )

    # The executor is built only on the parallel path; CRG_PARSE_EXECUTOR=process
    # makes it a process pool, so a serial fallback would fail this test.
    with mock.patch.object(
        incremental, "_parse_executor", wraps=incremental._parse_executor,
    ) as parse_executor:
        with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
            result = full_build(tmp_path, store)

    parse_executor.assert_called_once()
    assert result["files_parsed"] == 9
    assert result["errors"] == []


_SHADOWED_SOURCE = """\
namespace Demo;

public class Service { public void Run() { } }

public class Outer
{
    private static Service _service = new Service();

    public class Inner
    {
        public class Service { public void Run() { } }

        public void Call() { _service.Run(); }
    }
}
"""


def _write_nested_sources(root: Path, source: str = _SOURCE) -> list[str]:
    root.mkdir(parents=True, exist_ok=True)
    names = []
    for index in range(9):
        name = f"O{index}.cs"
        (root / name).write_text(
            source.replace("Outer", f"Outer{index}").replace("Service", f"Service{index}"),
            encoding="utf-8",
        )
        names.append(name)
    return names


def _call_edges(store: GraphStore, root: Path) -> list[tuple[str, str, str]]:
    prefix = str(root)
    rows = store._conn.execute(
        "SELECT source_qualified, target_qualified, extra FROM edges WHERE kind = 'CALLS'",
    ).fetchall()
    return sorted(
        (source.replace(prefix, ""), target.replace(prefix, ""), extra.replace(prefix, ""))
        for source, target, extra in rows
    )


def test_incremental_update_with_process_pool_survives_nested_outer_field_call(
    tmp_path: Path, monkeypatch,
):
    names = _write_nested_sources(tmp_path)
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)

        monkeypatch.delenv("CRG_SERIAL_PARSE")
        monkeypatch.setenv("CRG_PARSE_EXECUTOR", "process")
        for name in names:
            with (tmp_path / name).open("a", encoding="utf-8") as handle:
                handle.write("// edited\n")
        # Eight or more changed files take the parallel path of the update.
        with mock.patch.object(
            incremental, "_parse_executor", wraps=incremental._parse_executor,
        ) as parse_executor:
            result = incremental_update(tmp_path, store, changed_files=names)

    parse_executor.assert_called_once()
    assert result["files_updated"] == 9
    assert result["errors"] == []


def test_process_pool_and_serial_parse_store_the_same_outer_field_calls(
    tmp_path: Path, monkeypatch,
):
    serial_root = tmp_path / "serial"
    process_root = tmp_path / "process"
    _write_nested_sources(serial_root, _SHADOWED_SOURCE)
    _write_nested_sources(process_root, _SHADOWED_SOURCE)

    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    with GraphStore(serial_root / ".code-review-graph" / "graph.db") as store:
        full_build(serial_root, store)
        serial_calls = _call_edges(store, serial_root)

    monkeypatch.delenv("CRG_SERIAL_PARSE")
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "process")
    with GraphStore(process_root / ".code-review-graph" / "graph.db") as store:
        result = full_build(process_root, store)
        process_calls = _call_edges(store, process_root)

    assert result["errors"] == []
    assert process_calls == serial_calls
    # The field belongs to Outer, so its type is the outer Service, not the
    # Service nested in Inner.
    targets = {source: target for source, target, _ in process_calls}
    assert targets["/O0.cs::Demo.Outer0.Inner.Call"] == "/O0.cs::Demo.Service0.Run"
