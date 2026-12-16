"""Security keywords are matched inside the repository, not its checkout path (#1221).

Risk scoring and flow criticality add a security term when a symbol's name
or location holds a keyword such as ``auth``, ``http`` or ``sign``. They
matched the whole qualified name, which starts with the file's absolute
path, so the folders above the checkout counted too. A repository cloned
into ``design-system/`` (``sign``) or checked out by the Action at
``/home/runner/work/httpx/httpx`` (``http``) had every symbol marked as
security-sensitive: +0.20 risk on every change and the full security weight
on every flow.

Only the path relative to the repository root is matched now, so an
``auth/`` package inside the repository still counts. The first tests run a
real build with the graph kept outside the repository, as ``--data-dir``
does, so the root comes only from what the build records before flows are
scored. The rest pin the edge cases on stored nodes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.changes import analyze_changes, risk_signals
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import NodeInfo
from code_review_graph.postprocessing import run_post_processing

_CALC = (
    "def add(a, b):\n"
    "    return a + b\n"
    "\n"
    "\n"
    "def total(items):\n"
    "    out = 0\n"
    "    for i in items:\n"
    "        out = add(out, i)\n"
    "    return out\n"
    "\n"
    "\n"
    "def main():\n"
    "    print(total([1, 2, 3]))\n"
)

_VIEWS = "def index():\n    return 'ok'\n"


def _build(tmp_path: Path, parent: str) -> tuple[dict, dict[str, float], dict[str, float]]:
    """Build the same repository under *parent*; return the review and scores.

    Returns the ``analyze_changes`` report for an edit to ``add``, the stored
    flow criticality by flow name, and the security term by symbol name.
    """
    repo = tmp_path / parent / "shop"
    for rel, source in {"app/calc.py": _CALC, "auth/views.py": _VIEWS}.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    data_dir = tmp_path / "data" / parent
    data_dir.mkdir(parents=True)
    store = GraphStore(data_dir / "graph.db")
    try:
        full_build(repo, store)
        run_post_processing(store)
        changed = str(repo / "app" / "calc.py")
        report = analyze_changes(store, [changed], {changed: [(1, 2)]})
        flows = {
            row["name"]: row["criticality"]
            for row in store._conn.execute("SELECT name, criticality FROM flows")
        }
        security = {}
        for qn in (f"{changed}::add", f"{repo / 'auth' / 'views.py'}::index"):
            node = store.get_node(qn)
            assert node is not None, qn
            security[node.name] = risk_signals(store, node)["security"]["score"]
    finally:
        store.close()
    return report, flows, security


def test_a_keyword_above_the_checkout_changes_no_score(tmp_path: Path) -> None:
    plain_report, plain_flows, _ = _build(tmp_path, "plain")
    keyword_report, keyword_flows, keyword_security = _build(tmp_path, "design-system")

    assert keyword_security["add"] == 0.0
    assert keyword_report["risk_score"] == plain_report["risk_score"]
    assert [f["risk_score"] for f in keyword_report["changed_functions"]] == [
        f["risk_score"] for f in plain_report["changed_functions"]
    ]
    assert plain_flows, "the build should store at least one flow"
    assert keyword_flows == plain_flows


def test_a_keyword_folder_inside_the_repository_still_counts(tmp_path: Path) -> None:
    _, _, security = _build(tmp_path, "design-system")

    assert security["index"] == pytest.approx(0.20)


def _store(tmp_path: Path, repo_root: str | None) -> GraphStore:
    # Not under ``.code-review-graph``, so the root is only what metadata says.
    store = GraphStore(tmp_path / "graph.db")
    if repo_root is not None:
        store.set_metadata("repo_root", repo_root)
    return store


def _security(store: GraphStore, file_path: str, name: str, parent: str | None = None) -> float:
    store.upsert_node(
        NodeInfo(
            kind="Function", name=name, file_path=file_path, line_start=1,
            line_end=5, language="python", parent_name=parent,
        ),
        file_hash="abc",
    )
    store.commit()
    qn = f"{file_path}::{parent}.{name}" if parent else f"{file_path}::{name}"
    node = store.get_node(qn)
    assert node is not None, qn
    return risk_signals(store, node)["security"]["score"]


def test_windows_paths_match_only_below_the_root(tmp_path: Path) -> None:
    store = _store(tmp_path, "C:/Users/dev/design-system")
    try:
        assert _security(store, "C:/Users/dev/design-system/app/calc.py", "add") == 0.0
        assert _security(
            store, "C:/Users/dev/design-system/auth/views.py", "index",
        ) == pytest.approx(0.20)
    finally:
        store.close()


def test_a_keyword_in_the_parent_class_still_counts(tmp_path: Path) -> None:
    root = "/home/dev/design-system"
    store = _store(tmp_path, root)
    try:
        assert _security(
            store, f"{root}/app/svc.py", "run", parent="AuthService",
        ) == pytest.approx(0.20)
    finally:
        store.close()


def test_with_no_known_root_only_the_symbol_counts(tmp_path: Path) -> None:
    store = _store(tmp_path, None)
    try:
        assert store.get_repo_root() is None
        path = "/home/dev/design-system/app/calc.py"
        assert _security(store, path, "add") == 0.0
        assert _security(store, path, "verify_token") == pytest.approx(0.20)
    finally:
        store.close()
