"""What the read, refactor, export, hook and report commands answer on a real graph.

A small shop is built once with ``build`` and each command runs against it, with
no tool replaced. The answers are worked out from the source below.
"""

from __future__ import annotations

import csv
import json
import logging
import re
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable
from pathlib import Path

import pytest

from code_review_graph import cli, communities
from code_review_graph.constants import python_cli_args
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path

SOURCES = {
    "shop/app.py": (
        "from billing.invoice import make_invoice\n"
        "from shop.cart import add_item, cart_total\n"
        "\n"
        "\n"
        "def main():\n"
        "    cart = {}\n"
        '    add_item(cart, "book", 3)\n'
        "    make_invoice(cart_total(cart))\n"
        "\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    main()\n"
    ),
    "shop/cart.py": (
        "def add_item(cart, name, price):\n"
        "    cart[name] = price\n"
        "\n"
        "\n"
        "def cart_total(cart):\n"
        "    return sum(cart.values())\n"
        "\n"
        "\n"
        "def forgotten_discount(cart):\n"
        "    return 0\n"
    ),
    # 60 lines long, from line 4 to line 63.
    "billing/invoice.py": (
        "from billing.tax import add_tax\n"
        "\n"
        "\n"
        "def make_invoice(total):\n"
        "    rows = []\n"
        + "".join(f"    rows.append({number})\n" for number in range(57))
        + "    return add_tax(total), rows\n"
    ),
    "billing/tax.py": (
        "def add_tax(total):\n"
        "    return round_up(total * 1.2)\n"
        "\n"
        "\n"
        "def round_up(value):\n"
        "    return int(value + 0.99)\n"
    ),
}

NODES = {
    ("File", "shop/app.py"),
    ("File", "shop/cart.py"),
    ("File", "billing/invoice.py"),
    ("File", "billing/tax.py"),
    ("Function", "shop/app.py::main"),
    ("Function", "shop/cart.py::add_item"),
    ("Function", "shop/cart.py::cart_total"),
    ("Function", "shop/cart.py::forgotten_discount"),
    ("Function", "billing/invoice.py::make_invoice"),
    ("Function", "billing/tax.py::add_tax"),
    ("Function", "billing/tax.py::round_up"),
}
#: Calls to names outside the shop, such as ``sum``, have no node to point at.
EDGES = {
    ("shop/app.py", "CONTAINS", "shop/app.py::main"),
    ("shop/cart.py", "CONTAINS", "shop/cart.py::add_item"),
    ("shop/cart.py", "CONTAINS", "shop/cart.py::cart_total"),
    ("shop/cart.py", "CONTAINS", "shop/cart.py::forgotten_discount"),
    ("billing/invoice.py", "CONTAINS", "billing/invoice.py::make_invoice"),
    ("billing/tax.py", "CONTAINS", "billing/tax.py::add_tax"),
    ("billing/tax.py", "CONTAINS", "billing/tax.py::round_up"),
    ("shop/app.py", "IMPORTS_FROM", "billing/invoice.py"),
    ("shop/app.py", "IMPORTS_FROM", "shop/cart.py"),
    ("billing/invoice.py", "IMPORTS_FROM", "billing/tax.py"),
    ("shop/app.py", "CALLS", "shop/app.py::main"),
    ("shop/app.py::main", "CALLS", "shop/cart.py::add_item"),
    ("shop/app.py::main", "CALLS", "shop/cart.py::cart_total"),
    ("shop/app.py::main", "CALLS", "billing/invoice.py::make_invoice"),
    ("billing/invoice.py::make_invoice", "CALLS", "billing/tax.py::add_tax"),
    ("billing/tax.py::add_tax", "CALLS", "billing/tax.py::round_up"),
}
SHOP = ["shop/app.py::main", "shop/cart.py::add_item", "shop/cart.py::cart_total",
        "shop/cart.py::forgotten_discount"]
BILLING = ["billing/invoice.py::make_invoice", "billing/tax.py::add_tax",
           "billing/tax.py::round_up"]

Run = Callable[..., tuple[int, str, str]]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Shop Test", "-c", "user.email=shop@example.invalid", *args],
        cwd=repo, check=True, capture_output=True, timeout=60,
    )


def _write(repo: Path, sources: dict[str, str]) -> None:
    for name, text in sources.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The shop, built once by the ``build`` command. The tests only read it."""
    repo = tmp_path_factory.mktemp("shop").resolve() / "repo"
    _write(repo, SOURCES)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CRG_HOME", str(repo.parent / "crg-home"))
        # Group by folder, as a default install does, so the groups are the
        # same where igraph is installed too.
        patch.setattr(communities, "IGRAPH_AVAILABLE", False)
        patch.setattr(sys, "argv", ["code-review-graph", "build", "--repo", str(repo)])
        cli.main()
    return repo


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Run:
    """Run one command in this process: its exit code, stdout and stderr."""

    def _run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        monkeypatch.setattr(sys, "argv", ["code-review-graph", *argv])
        code = 0
        try:
            cli.main()
        except SystemExit as stop:
            code = int(stop.code or 0)
        out, err = capsys.readouterr()
        return code, out, err

    return _run


@pytest.fixture
def ask(run: Run, shop: Path) -> Callable[..., dict]:
    """Run a command that prints JSON on the shop, with its paths cut to the repository."""

    def _ask(*argv: str) -> dict:
        code, out, _ = run(*argv, "--repo", str(shop))
        assert code == 0
        return json.loads(out.replace(f"{shop.as_posix()}/", ""))

    return _ask


# --- Flows -------------------------------------------------------------------


def test_flows_lists_the_one_way_into_the_shop(ask) -> None:
    answer = ask("flows")

    assert [
        (flow["name"], flow["depth"], flow["node_count"], flow["file_count"])
        for flow in answer["flows"]
    ] == [("main", 3, 6, 4)]
    assert answer["summary"] == "Found 1 execution flow(s)"


def test_flows_of_another_kind_are_none(ask) -> None:
    answer = ask("flows", "--kind", "Test")

    assert (answer["flows"], answer["total"]) == ([], 0)


def test_flow_shows_each_step_and_its_source(ask) -> None:
    flow = ask("flow", "--name", "main", "--source")["flow"]

    assert [step["qualified_name"] for step in flow["steps"]] == [
        "shop/app.py::main",
        "billing/invoice.py::make_invoice",
        "shop/cart.py::add_item",
        "shop/cart.py::cart_total",
        "billing/tax.py::add_tax",
        "billing/tax.py::round_up",
    ]
    assert flow["steps"][-1]["source"] == (
        "5: def round_up(value):\n6:     return int(value + 0.99)"
    )


def test_flow_by_id_is_the_flow_the_list_named(ask) -> None:
    listed = ask("flows")["flows"][0]

    flow = ask("flow", "--id", str(listed["id"]))["flow"]

    assert (flow["name"], flow["path"]) == ("main", listed["path"])
    assert not any("source" in step for step in flow["steps"])


@pytest.mark.parametrize("which", [("--id", "99"), ("--name", "checkout")])
def test_flow_says_when_there_is_no_such_flow(ask, which: tuple[str, str]) -> None:
    assert ask("flow", *which) == {
        "status": "not_found", "summary": "No flow found matching the given criteria.",
    }


# --- Communities and architecture --------------------------------------------


def test_communities_are_the_two_folders(ask) -> None:
    answer = ask("communities")

    assert [
        (group["name"], group["size"], sorted(group["members"]))
        for group in answer["communities"]
    ] == [("shop-item", 4, SHOP), ("billing-invoice", 3, BILLING)]
    assert answer["summary"] == "Found 2 communities"


def test_communities_can_be_sorted_and_cut_by_size(ask) -> None:
    by_name = ask("communities", "--sort", "name")["communities"]
    assert [group["name"] for group in by_name] == ["billing-invoice", "shop-item"]

    large = ask("communities", "--min-size", "4")["communities"]
    assert [group["name"] for group in large] == ["shop-item"]


def test_community_shows_its_members(ask) -> None:
    group = ask("community", "--name", "billing", "--members")["community"]

    assert (group["name"], group["size"], sorted(group["members"])) == (
        "billing-invoice", 3, BILLING,
    )
    assert [
        (member["name"], member["line_start"], member["line_end"])
        for member in group["member_details"]
    ] == [("make_invoice", 4, 63), ("add_tax", 1, 2), ("round_up", 5, 6)]


def test_community_by_id_is_the_community_the_list_named(ask) -> None:
    for listed in ask("communities")["communities"]:
        group = ask("community", "--id", str(listed["id"]))["community"]
        assert (group["name"], group["members"]) == (listed["name"], listed["members"])
        assert "member_details" not in group


@pytest.mark.parametrize("which", [("--id", "99"), ("--name", "warehouse")])
def test_community_says_when_there_is_no_such_community(ask, which: tuple[str, str]) -> None:
    assert ask("community", *which) == {
        "status": "not_found", "summary": "No community found matching the given criteria.",
    }


def test_architecture_shows_the_one_call_between_the_folders(ask) -> None:
    answer = ask("architecture")

    assert [(group["name"], group["size"]) for group in answer["communities"]] == [
        ("shop-item", 4), ("billing-invoice", 3),
    ]
    assert answer["cross_community_edges"] == [{
        "source_community": "billing-invoice",
        "target_community": "shop-item",
        "edge_count": 1,
        "top_kinds": ["CALLS"],
    }]
    assert answer["warnings"] == []
    assert answer["summary"] == "Architecture: 2 communities, 1 community pairs, 0 warning(s)"


def test_architecture_in_full_names_the_caller_and_the_callee(ask) -> None:
    edges = ask("architecture", "--detail-level", "standard")["cross_community_edges"]

    assert [(edge["source"], edge["edge_kind"], edge["target"]) for edge in edges] == [
        ("shop/app.py::main", "CALLS", "billing/invoice.py::make_invoice"),
    ]


# --- Large functions and refactor --------------------------------------------


def test_large_functions_lists_the_one_long_function(ask) -> None:
    answer = ask("large-functions", "--kind", "Function")

    assert [
        (row["name"], row["relative_path"], row["line_start"], row["line_count"])
        for row in answer["results"]
    ] == [("make_invoice", "billing/invoice.py", 4, 60)]
    assert answer["summary"] == (
        "Found 1 node(s) with >= 50 lines (kind=Function):\n"
        "    60 lines | Function | make_invoice (billing/invoice.py:4)"
    )


def test_large_functions_says_when_there_are_none(ask) -> None:
    answer = ask("large-functions", "--kind", "Function", "--min-lines", "61")

    assert (answer["results"], answer["total"]) == ([], 0)
    assert answer["summary"] == "Found 0 node(s) with >= 61 lines (kind=Function):"


def test_refactor_rename_previews_every_place_and_changes_none(ask, shop: Path) -> None:
    answer = ask("refactor", "rename", "--old-name", "add_tax", "--new-name", "apply_tax")

    assert [
        (edit["file"], edit["line"], edit["column"], edit["site"], edit["old"], edit["new"])
        for edit in answer["edits"]
    ] == [
        ("billing/invoice.py", 1, 25, "import", "add_tax", "apply_tax"),
        ("billing/invoice.py", 63, 12, "call", "add_tax", "apply_tax"),
        ("billing/tax.py", 1, 5, "definition", "add_tax", "apply_tax"),
    ]
    assert answer["total"] == 3
    for name, text in SOURCES.items():
        assert (shop / name).read_bytes() == text.encode()


def test_refactor_rename_says_when_the_name_is_unknown(ask) -> None:
    assert ask("refactor", "rename", "--old-name", "refund", "--new-name", "pay_back") == {
        "status": "not_found",
        "summary": "No node found matching 'refund'.",
        "confidence": "target not indexed: no node matching 'refund', "
                      "so this 0 is not evidence that none exist",
    }


def test_refactor_dead_code_names_the_one_function_nothing_calls(ask) -> None:
    answer = ask("refactor", "dead_code")

    assert [(row["name"], row["relative_path"], row["line"]) for row in answer["dead_code"]] == [
        ("forgotten_discount", "shop/cart.py", 9),
    ]
    assert answer["summary"] == "Found 1 dead code symbol(s)."


def test_refactor_dead_code_can_be_kept_to_one_folder(ask) -> None:
    answer = ask("refactor", "dead_code", "--path", "billing/")

    assert (answer["dead_code"], answer["total"]) == ([], 0)


def test_refactor_suggest_says_what_to_remove_and_what_to_move(ask) -> None:
    answer = ask("refactor", "suggest")

    assert [(row["type"], row["description"], row["symbols"]) for row in answer["suggestions"]] == [
        (
            "remove", "Remove unused function 'forgotten_discount'",
            ["shop/cart.py::forgotten_discount"],
        ),
        (
            "move", "Move 'make_invoice' from 'billing-invoice' to 'shop-item'",
            ["billing/invoice.py::make_invoice"],
        ),
    ]


# --- Exports -----------------------------------------------------------------


def test_graphml_holds_every_node_and_every_link(run: Run, shop: Path) -> None:
    code, out, _ = run("visualize", "--format", "graphml", "--repo", str(shop))

    written = get_db_path(shop).parent / "graph.graphml"
    assert (code, out) == (0, f"GraphML exported: {written}\n")
    space = "{http://graphml.graphdrawing.org/xmlns}"
    root = ElementTree.fromstring(
        written.read_text(encoding="utf-8").replace(f"{shop.as_posix()}/", "")
    )
    data = {
        node.get("id"): {part.get("key"): part.text for part in node.iter(f"{space}data")}
        for node in root.iter(f"{space}node")
    }
    assert len(data) == len(NODES)
    assert {(node["kind"], node["qualified_name"]) for node in data.values()} == NODES
    links = [
        (
            data[edge.get("source")]["qualified_name"],
            edge.findtext(f"{space}data"),
            data[edge.get("target")]["qualified_name"],
        )
        for edge in root.iter(f"{space}edge")
    ]
    assert len(links) == len(EDGES)
    assert set(links) == EDGES


def test_cypher_holds_every_node_and_every_link(run: Run, shop: Path) -> None:
    code, out, _ = run("visualize", "--format", "cypher", "--repo", str(shop))

    written = get_db_path(shop).parent / "graph.cypher"
    assert (code, out) == (0, f"Neo4j Cypher exported: {written}\n")
    text = written.read_text(encoding="utf-8").replace(f"{shop.as_posix()}/", "")
    nodes = re.findall(r"^CREATE \(:(\w+) \{qualified_name: '([^']+)'.*\}\);$", text, re.M)
    links = re.findall(
        r"^MATCH \(a \{qualified_name: '([^']+)'\}\), \(b \{qualified_name: '([^']+)'\}\) "
        r"CREATE \(a\)-\[:(\w+)\]->\(b\);$",
        text, re.M,
    )
    assert sorted(nodes) == sorted(NODES)
    assert sorted((source, kind, target) for source, target, kind in links) == sorted(EDGES)


@pytest.mark.parametrize("command", [
    ("flows",), ("communities",), ("architecture",), ("large-functions",),
    ("refactor", "dead_code"), ("visualize", "--format", "graphml"),
])
def test_a_repository_with_no_graph_gets_an_error_and_no_files(
    run: Run, tmp_path: Path, command: tuple[str, ...],
) -> None:
    repo = tmp_path / "unbuilt"
    (repo / ".git").mkdir(parents=True)

    code, out, err = run(*command, "--repo", str(repo))

    assert (code, out) == (1, "")
    missing = repo.resolve() / ".code-review-graph" / "graph.db"
    assert err.startswith(f"No graph found at {missing}.")
    assert not missing.parent.exists()


# --- hook-sync ---------------------------------------------------------------


@pytest.fixture
def edited(tmp_path: Path, run: Run) -> Path:
    """A built repository with one function its graph has not seen yet."""
    repo = tmp_path.resolve() / "repo"
    _write(repo, {"app.py": "def first():\n    return 1\n"})
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "first")
    assert run("build", "--repo", str(repo))[0] == 0
    _write(repo, {"app.py": "def first():\n    return second()\n\n\ndef second():\n    return 2\n"})
    return repo


def _functions(repo: Path) -> list[str]:
    with GraphStore(get_db_path(repo)) as store:
        return sorted(node.name for node in store.get_all_nodes())


def _outcomes(log: str) -> list[str]:
    """The outcome word of each log line: ``2026-01-01 10:00:00 [pid 1] done: ...``."""
    return re.findall(r"^\S+ \S+ \[pid \d+\] (\w+):", log, re.M)


def test_hook_sync_updates_the_graph_in_the_background(run: Run, edited: Path) -> None:
    assert _functions(edited) == ["first"]

    code, out, err = run("hook-sync", "--max-wait", "90", "--repo", str(edited))

    assert (code, out, err) == (0, "", "")
    assert _functions(edited) == ["first", "second"]
    log = (get_db_path(edited).parent / "hook-sync.log").read_text(encoding="utf-8")
    assert _outcomes(log) == ["start", "done"]


def test_hook_sync_in_the_foreground_updates_before_it_returns(edited: Path) -> None:
    # A process of its own, as this form lowers the priority of the one it runs in.
    result = subprocess.run(
        [
            sys.executable, *python_cli_args(), "hook-sync", "--foreground",
            "--repo", str(edited),
        ],
        cwd=edited, capture_output=True, text=True, encoding="utf-8", timeout=90,
    )

    assert (result.returncode, result.stdout) == (0, "")
    assert _outcomes(result.stderr) == ["start", "done"]
    assert _functions(edited) == ["first", "second"]


@pytest.mark.parametrize("where", [(), ("--foreground",)])
def test_hook_sync_refuses_a_folder_that_is_not_there(
    run: Run, tmp_path: Path, where: tuple[str, ...],
) -> None:
    missing = tmp_path / "gone"
    try:
        code, out, err = run("hook-sync", *where, "--repo", str(missing))
    finally:
        # ``--foreground`` sends this process's warnings to its log.
        logging.captureWarnings(False)

    assert (code, out) == (1, "")
    assert err == f"Error: --repo is not a folder: {missing}.\n"


# --- eval --report -----------------------------------------------------------


def _csv(folder: Path, name: str, *rows: dict[str, str]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / name, "w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two repositories' results, one of them run twice, in the default folder."""
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "evaluate" / "results"
    columns = ("repo", "file_count", "node_count", "flow_detection_seconds", "search_avg_ms")
    for name, values in {
        "shop_build_performance_2026-01-01.csv": ("shop", "4", "11", "9.9", "9.9"),
        "shop_build_performance_2026-02-01.csv": ("shop", "5", "12", "0.1", "2.5"),
        "bank_build_performance_2026-01-15.csv": ("bank", "80", "900", "0.7", "3.1"),
    }.items():
        _csv(folder, name, dict(zip(columns, values)))
    _csv(
        folder, "shop_impact_accuracy_2026-02-01.csv",
        {"repo": "shop", "status": "ok", "ground_truth_mode": "graph-derived", "f1": "0.5"},
        {"repo": "shop", "status": "ok", "ground_truth_mode": "graph-derived", "f1": "1.0"},
        # Neither of these belongs in the graph-derived score.
        {"repo": "shop", "status": "error", "ground_truth_mode": "graph-derived", "f1": "0.0"},
        {"repo": "shop", "status": "ok", "ground_truth_mode": "co-change", "f1": "0.0"},
    )
    return folder


def test_eval_report_prints_the_newest_numbers_and_leaves_failed_rows_out(
    run: Run, results: Path,
) -> None:
    code, out, _ = run("eval", "--report")

    assert code == 0
    first, _, tables = out.partition("\n--- README Tables (copy-paste) ---\n\n")
    assert first == f"Report written to {Path('evaluate/reports/summary.md')}\n"
    assert tables == (
        "### Accuracy & Quality\n"
        "\n"
        "| Repo | Impact F1 (graph-derived) | Flow Recall | Search MRR |\n"
        "| --- | --- | --- | --- |\n"
        "| shop | 0.75 | - | - |\n"
        "\n"
        "### Performance\n"
        "\n"
        "| Repo | Files | Nodes | Flow Det. (s) | Search (ms) |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| bank | 80 | 900 | 0.7 | 3.1 |\n"
        "| shop | 5 | 12 | 0.1 | 2.5 |\n"
        "\n"
    )


def test_eval_report_writes_every_row_of_the_newest_runs(
    run: Run, results: Path, tmp_path: Path,
) -> None:
    run("eval", "--report")

    report = (tmp_path / "evaluate/reports/summary.md").read_text(encoding="utf-8")
    sections = report.split("\n## ")
    assert [section.splitlines()[0] for section in sections] == [
        "# Evaluation Report", "Methodology", "Impact Accuracy", "Build Performance",
    ]
    assert sections[2].splitlines()[2:] == [
        "| repo | status | ground_truth_mode | f1 |",
        "| --- | --- | --- | --- |",
        "| shop | ok | graph-derived | 0.5 |",
        "| shop | ok | graph-derived | 1.0 |",
        # Kept here on purpose, with its status, so a failure can be traced.
        "| shop | error | graph-derived | 0.0 |",
        "| shop | ok | co-change | 0.0 |",
    ]
    assert sections[3].splitlines()[2:] == [
        "| repo | file_count | node_count | flow_detection_seconds | search_avg_ms |",
        "| --- | --- | --- | --- | --- |",
        "| bank | 80 | 900 | 0.7 | 3.1 |",
        "| shop | 5 | 12 | 0.1 | 2.5 |",
    ]


def test_eval_report_reads_the_folder_it_is_given(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    _csv(tmp_path / "mine", "shop_token_efficiency_2026-02-01.csv", {
        "repo": "shop", "changed_files": "2", "naive_tokens": "900", "standard_tokens": "300",
        "graph_tokens": "100", "naive_to_graph_ratio": "9.0", "standard_to_graph_ratio": "3.0",
    })

    code, out, _ = run("eval", "--report", "--output-dir", "mine")

    assert code == 0
    assert "| shop | 2 | 900 | 300 | 100 | 9.0 | 3.0 |" in out.splitlines()


def test_eval_report_prints_that_there_are_no_results(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    code, out, _ = run("eval", "--report")

    assert code == 0
    assert out.endswith("--- README Tables (copy-paste) ---\n\nNo benchmark results found.\n\n")


@pytest.mark.xfail(
    strict=True,
    reason="the report decides it is empty by counting its lines, and its introduction is now "
    "longer than that count, so a report with no results never says so",
)
def test_eval_report_with_no_results_says_so_in_the_file(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    run("eval", "--report")

    report = (tmp_path / "evaluate/reports/summary.md").read_text(encoding="utf-8")
    assert "No benchmark results found." in report
