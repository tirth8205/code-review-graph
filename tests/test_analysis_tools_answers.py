"""What the five analysis tools answer on graphs small enough to work out by hand.

Hub nodes, bridge nodes, knowledge gaps, surprising connections and suggested
questions. Each graph is written out edge by edge, so every name, order, count
and score below can be checked on paper. An empty answer fails here.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from code_review_graph.analysis import (
    find_bridge_nodes,
    find_hub_nodes,
    find_knowledge_gaps,
    find_surprising_connections,
    generate_suggested_questions,
)
from code_review_graph.communities import store_communities
from code_review_graph.doc_links import DOC_CITE_KEY
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.tools import (
    get_bridge_nodes_func,
    get_hub_nodes_func,
    get_knowledge_gaps_func,
    get_suggested_questions_func,
    get_surprising_connections_func,
)

_LANGUAGES = {".py": "python", ".ts": "typescript", ".md": "markdown"}


class Drawing:
    """A graph drawn by hand: ``app.py::save`` names a node, an edge joins two."""

    def __init__(self, repo: Path) -> None:
        (repo / ".git").mkdir(parents=True)
        self.repo = str(repo)
        self.store = GraphStore(get_db_path(repo))

    def nodes(self, *names: str, kind: str = "Function", is_test: bool = False) -> None:
        for qualified in names:
            path, _, name = qualified.partition("::")
            self.store.upsert_node(NodeInfo(
                kind=kind, name=name or path, file_path=path, line_start=1, line_end=2,
                language=_LANGUAGES[Path(path).suffix], is_test=is_test,
            ))
        self.store.commit()

    def edges(self, *pairs: str, kind: str = "CALLS", extra: dict | None = None) -> None:
        for line, pair in enumerate(pairs, start=1):
            source, target = pair.split(" -> ")
            self.store.upsert_edge(EdgeInfo(
                kind=kind, source=source, target=target,
                file_path=source.partition("::")[0], line=line, extra=dict(extra or {}),
            ))
        self.store.commit()

    def doc_links(self, target: str, count: int) -> None:
        """``count`` README sections that name *target* in backticks."""
        sections = [f"README.md::#part-{number}" for number in range(count)]
        self.nodes(*sections, kind="DocSection")
        self.edges(
            *(f"{section} -> {target}" for section in sections),
            kind="REFERENCES", extra={DOC_CITE_KEY: target},
        )

    def communities(self, **members: list[str]) -> None:
        """Communities in the order given: the first has id 1."""
        store_communities(self.store, [
            {"name": name, "size": len(names), "members": names}
            for name, names in members.items()
        ])


@pytest.fixture
def drawing(tmp_path: Path) -> Iterator[Drawing]:
    graph = Drawing(tmp_path / "repo")
    yield graph
    graph.store.close()


# --- Hub nodes ---------------------------------------------------------------


@pytest.fixture
def hub_graph(drawing: Drawing) -> Drawing:
    """``save`` has four callers and one callee; ``checkout`` calls three things."""
    drawing.nodes("db.py", "web.py", kind="File")
    drawing.nodes(
        "db.py::connect", "db.py::save", "cart.py::add", "cart.py::total",
        "web.py::view", "web.py::refund", "web.py::checkout", "web.py::unused",
    )
    drawing.edges(
        "web.py::checkout -> db.py::save",
        "web.py::view -> db.py::save",
        "web.py::refund -> db.py::save",
        "cart.py::add -> db.py::save",
        "db.py::save -> db.py::connect",
        "web.py::checkout -> cart.py::add",
        "web.py::checkout -> cart.py::total",
    )
    # The file itself has the most links of all: eight files import it.
    drawing.edges(*(f"page{n}.py -> web.py" for n in range(8)), kind="IMPORTS_FROM")
    drawing.communities(
        storage=["db.py::connect", "db.py::save"], web=["web.py::view", "web.py::checkout"],
    )
    return drawing


def test_hubs_are_ranked_by_links_in_and_out(hub_graph: Drawing) -> None:
    hubs = find_hub_nodes(hub_graph.store, top_n=10)

    degrees = [
        (hub["name"], hub["in_degree"], hub["out_degree"], hub["total_degree"]) for hub in hubs
    ]
    assert degrees[:3] == [("save", 4, 1, 5), ("checkout", 0, 3, 3), ("add", 1, 1, 2)]
    # One link each. ``unused`` has none and the file is not a hub, so both are out.
    assert sorted(degrees[3:]) == [
        ("connect", 1, 0, 1), ("refund", 0, 1, 1), ("total", 1, 0, 1), ("view", 0, 1, 1),
    ]


def test_a_hub_row_names_its_file_kind_and_community(hub_graph: Drawing) -> None:
    assert find_hub_nodes(hub_graph.store, top_n=1) == [{
        "name": "save",
        "qualified_name": "db.py::save",
        "kind": "Function",
        "file": "db.py",
        "in_degree": 4,
        "out_degree": 1,
        "total_degree": 5,
        "community_id": 1,
    }]


def test_doc_links_do_not_make_a_hub(hub_graph: Drawing) -> None:
    before = find_hub_nodes(hub_graph.store, top_n=100)

    hub_graph.doc_links("db.py::connect", 20)

    assert find_hub_nodes(hub_graph.store, top_n=100) == before
    # The same links from code do count: it is the doc mark that leaves them out.
    hub_graph.edges(
        *(f"job{n}.py::run -> db.py::connect" for n in range(20)), kind="REFERENCES",
    )
    top = find_hub_nodes(hub_graph.store, top_n=1)[0]
    assert (top["name"], top["in_degree"]) == ("connect", 21)


def test_the_hub_tool_cuts_the_list_and_keeps_the_true_count(hub_graph: Drawing) -> None:
    answer = get_hub_nodes_func(hub_graph.repo, top_n=2, detail_level="minimal")

    assert answer["hub_nodes"] == [
        {"name": "save", "kind": "Function", "total_degree": 5},
        {"name": "checkout", "kind": "Function", "total_degree": 3},
    ]
    assert (answer["count"], answer["total"], answer["truncated"]) == (2, 7, True)
    assert answer["summary"] == "7 hub node(s) ranked by degree, showing 2 of 7"


def test_the_hub_tool_says_when_nothing_was_cut(hub_graph: Drawing) -> None:
    answer = get_hub_nodes_func(hub_graph.repo, top_n=7)

    assert (answer["count"], answer["total"], answer["truncated"]) == (7, 7, False)
    assert answer["summary"] == "7 hub node(s) ranked by degree"


# --- Bridge nodes ------------------------------------------------------------


@pytest.fixture
def bridge_graph(drawing: Drawing) -> Drawing:
    """Three callers reach three functions, and every route runs through ``gate``.

    Seven nodes give 6 * 5 = 30 ordered pairs. ``gate`` is on 9 routes (three
    callers to ``read``, ``write`` and ``flush``), so 9 / 30. ``write`` is on 4
    (the callers and ``gate``, to ``flush``), so 4 / 30.
    """
    drawing.nodes(
        "web.py::page", "web.py::form", "web.py::feed", "core.py::gate",
        "db.py::read", "db.py::write", "db.py::flush",
    )
    drawing.edges(
        "web.py::page -> core.py::gate",
        "web.py::form -> core.py::gate",
        "web.py::feed -> core.py::gate",
        "core.py::gate -> db.py::read",
        "core.py::gate -> db.py::write",
        "db.py::write -> db.py::flush",
    )
    return drawing


def test_bridges_are_the_nodes_the_shortest_routes_cross(bridge_graph: Drawing) -> None:
    bridge_graph.communities(web=["web.py::page"], core=["core.py::gate"])

    assert find_bridge_nodes(bridge_graph.store) == [
        {
            "name": "gate", "qualified_name": "core.py::gate", "kind": "Function",
            "file": "core.py", "betweenness": 0.3, "community_id": 2,
        },
        {
            "name": "write", "qualified_name": "db.py::write", "kind": "Function",
            "file": "db.py", "betweenness": 0.133333, "community_id": None,
        },
    ]


def test_top_n_keeps_the_strongest_bridge(bridge_graph: Drawing) -> None:
    assert [row["name"] for row in find_bridge_nodes(bridge_graph.store, top_n=1)] == ["gate"]


def test_a_file_between_two_files_is_not_a_bridge(drawing: Drawing) -> None:
    drawing.nodes("a.py", "b.py", "c.py", kind="File")
    drawing.nodes("a.py::one", "b.py::two", "c.py::three")
    drawing.edges("a.py -> b.py", "b.py -> c.py", kind="IMPORTS_FROM")
    drawing.edges("a.py::one -> b.py::two", "b.py::two -> c.py::three")

    # ``b.py`` and ``two`` each sit on one of 5 * 4 = 20 pairs; only ``two`` is code.
    assert [(row["name"], row["betweenness"]) for row in find_bridge_nodes(drawing.store)] == [
        ("two", 0.05),
    ]


def test_doc_links_do_not_change_the_bridges(bridge_graph: Drawing) -> None:
    before = find_bridge_nodes(bridge_graph.store)

    bridge_graph.doc_links("core.py::gate", 20)

    assert find_bridge_nodes(bridge_graph.store) == before


def test_the_bridge_tool_cuts_the_list_and_keeps_the_true_count(bridge_graph: Drawing) -> None:
    answer = get_bridge_nodes_func(bridge_graph.repo, top_n=1, detail_level="minimal")

    assert answer["bridge_nodes"] == [{"name": "gate", "kind": "Function", "betweenness": 0.3}]
    assert (answer["count"], answer["total"], answer["truncated"]) == (1, 2, True)
    assert answer["summary"] == "2 bridge node(s) ranked by betweenness, showing 1 of 2"


# --- Knowledge gaps ----------------------------------------------------------


@pytest.fixture
def gap_graph(drawing: Drawing) -> Drawing:
    """One of each gap, next to a near miss for each."""
    drawing.nodes("app/a.py", "app/b.py", "app/c.py", kind="File")
    drawing.nodes("app/a.py::busy", "app/a.py::covered", "app/a.py::nearly")
    drawing.nodes(*(f"app/b.py::x{n}" for n in range(1, 6)))
    drawing.nodes("app/c.py::lonely", "app/c.py::held")
    drawing.nodes("tests/test_a.py::test_all", kind="Test", is_test=True)
    drawing.edges(*(f"app/b.py::x{n} -> app/a.py::busy" for n in range(1, 6)))
    drawing.edges(*(f"app/b.py::x{n} -> app/a.py::covered" for n in range(1, 6)))
    drawing.edges(*(f"app/b.py::x{n} -> app/a.py::nearly" for n in range(1, 5)))
    # Five links, but it is a test, so it needs no test of its own.
    drawing.edges(*(f"tests/test_a.py::test_all -> app/b.py::x{n}" for n in range(2, 6)))
    drawing.edges("app/a.py::covered -> tests/test_a.py::test_all", kind="TESTED_BY")
    # A function that only its file holds is still cut off.
    drawing.edges("app/c.py -> app/c.py::held", kind="CONTAINS")
    drawing.edges(
        "app/a.py -> app/b.py", "app/b.py -> app/a.py", "app/c.py -> app/a.py",
        kind="IMPORTS_FROM",
    )
    drawing.communities(
        core=["app/a.py::busy", "app/a.py::covered", "app/a.py::nearly"],
        mixed=["app/b.py::x1", "app/b.py::x2", "tests/test_a.py::test_all"],
        pair=["app/b.py::x3", "app/b.py::x4"],
        empty=[],
    )
    drawing.doc_links("app/c.py::lonely", 3)
    return drawing


def test_each_knowledge_gap_is_found_and_its_near_miss_is_not(gap_graph: Drawing) -> None:
    assert find_knowledge_gaps(gap_graph.store) == {
        "isolated_nodes": [
            {
                "name": "lonely", "qualified_name": "app/c.py::lonely", "kind": "Function",
                "file": "app/c.py", "degree": 0,
            },
            {
                "name": "held", "qualified_name": "app/c.py::held", "kind": "Function",
                "file": "app/c.py", "degree": 1,
            },
        ],
        "thin_communities": [
            {"community_id": 3, "name": "pair", "size": 2},
            {"community_id": 4, "name": "empty", "size": 0},
        ],
        "untested_hotspots": [
            {
                "name": "busy", "qualified_name": "app/a.py::busy", "kind": "Function",
                "file": "app/a.py", "degree": 5,
            },
        ],
        "single_file_communities": [
            {"community_id": 1, "name": "core", "size": 3, "file": "app/a.py"},
        ],
        "import_cycles": [
            {
                "name": "app/a.py -> app/b.py -> app/a.py",
                "size": 2,
                "load_time": True,
                "files": ["app/a.py", "app/b.py"],
                "loop_length": 2,
                "cycle": [
                    {"file": "app/a.py", "line": 1, "imports": "app/b.py"},
                    {"file": "app/b.py", "line": 2, "imports": "app/a.py"},
                ],
            },
        ],
    }


def test_untested_hotspots_are_listed_busiest_first(gap_graph: Drawing) -> None:
    gap_graph.nodes("app/a.py::busier")
    gap_graph.edges(*(f"app/d{n}.py::run -> app/a.py::busier" for n in range(7)))

    hotspots = find_knowledge_gaps(gap_graph.store)["untested_hotspots"]

    assert [(row["name"], row["degree"]) for row in hotspots] == [("busier", 7), ("busy", 5)]


def test_the_gap_tool_counts_each_kind_and_cuts_each_list(gap_graph: Drawing) -> None:
    answer = get_knowledge_gaps_func(
        gap_graph.repo, max_per_category=1, detail_level="minimal",
    )

    assert answer["summary"] == {
        "isolated_nodes": 2,
        "thin_communities": 2,
        "untested_hotspots": 1,
        "single_file_communities": 1,
        "import_cycles": 1,
    }
    assert (answer["total_gaps"], answer["truncated"]) == (7, True)
    assert answer["gaps"] == {
        "isolated_nodes": [
            {"name": "lonely", "qualified_name": "app/c.py::lonely", "degree": 0},
        ],
        "thin_communities": [{"name": "pair", "community_id": 3, "size": 2}],
        "untested_hotspots": [
            {"name": "busy", "qualified_name": "app/a.py::busy", "degree": 5},
        ],
        "single_file_communities": [{"name": "core", "community_id": 1, "size": 3}],
        "import_cycles": [
            {"name": "app/a.py -> app/b.py -> app/a.py", "size": 2, "load_time": True},
        ],
    }


@pytest.mark.xfail(
    strict=True,
    reason="find_knowledge_gaps cuts isolated nodes to 50 and hotspots to 20 before the tool "
    "counts them, so the tool reports the cut size as the total and does not say it cut",
)
def test_the_gap_tool_counts_every_gap_before_it_cuts(drawing: Drawing) -> None:
    drawing.nodes(*(f"app/spare.py::f{n}" for n in range(60)))

    answer = get_knowledge_gaps_func(drawing.repo, max_per_category=50)

    assert (answer["summary"]["isolated_nodes"], answer["truncated"]) == (60, True)


# --- Surprising connections --------------------------------------------------


@pytest.fixture
def surprise_graph(drawing: Drawing) -> Drawing:
    """``engine`` has ten links, so a node with one or two of them is on its edge."""
    drawing.nodes("ui.ts::Widget", kind="Type")
    drawing.nodes("ui.ts::draw", "core.py::engine", "core.py::helper", "core.py::other")
    drawing.nodes(*(f"core.py::c{n}" for n in range(8)))
    drawing.nodes("tests/test_core.py::test_engine", kind="Test", is_test=True)
    drawing.edges(
        "core.py::helper -> core.py::other",
        *(f"core.py::c{n} -> core.py::engine" for n in range(8)),
        "ui.ts::draw -> core.py::helper",
        "tests/test_core.py::test_engine -> core.py::engine",
        "ui.ts::Widget -> core.py::engine",
    )
    drawing.communities(
        core=["core.py::engine", "core.py::helper", "core.py::other"]
        + [f"core.py::c{n}" for n in range(8)],
        ui=["ui.ts::Widget", "ui.ts::draw"],
        checks=["tests/test_core.py::test_engine"],
    )
    return drawing


def test_surprises_are_scored_and_ranked_by_every_reason_that_holds(
    surprise_graph: Drawing,
) -> None:
    rows = find_surprising_connections(surprise_graph.store)

    assert [
        (row["source"], row["target"], row["surprise_score"], row["reasons"]) for row in rows[:3]
    ] == [
        ("Widget", "engine", 0.85, [
            "cross-community", "cross-language", "peripheral-to-hub", "unusual-edge-kind",
        ]),
        ("test_engine", "engine", 0.65, [
            "cross-community", "peripheral-to-hub", "cross-test-boundary",
        ]),
        ("draw", "helper", 0.5, ["cross-community", "cross-language"]),
    ]
    # Callers in the same file and community: only the hub makes them odd.
    # ``helper -> other`` has no reason at all, so it is not in the list.
    assert sorted(
        (row["source"], row["target"], row["surprise_score"], *row["reasons"]) for row in rows[3:]
    ) == [(f"c{n}", "engine", 0.2, "peripheral-to-hub") for n in range(8)]


def test_a_surprise_row_names_both_ends_and_their_communities(surprise_graph: Drawing) -> None:
    assert find_surprising_connections(surprise_graph.store, top_n=1) == [{
        "source": "Widget",
        "source_qualified": "ui.ts::Widget",
        "target": "engine",
        "target_qualified": "core.py::engine",
        "edge_kind": "CALLS",
        "surprise_score": 0.85,
        "reasons": [
            "cross-community", "cross-language", "peripheral-to-hub", "unusual-edge-kind",
        ],
        "source_community": 2,
        "target_community": 1,
    }]


def test_a_node_with_nine_links_is_no_hub_even_when_docs_name_it(drawing: Drawing) -> None:
    drawing.nodes("core.py::engine", *(f"core.py::c{n}" for n in range(10)))
    drawing.edges(*(f"core.py::c{n} -> core.py::engine" for n in range(9)))
    drawing.doc_links("core.py::engine", 5)
    assert find_surprising_connections(drawing.store) == []

    drawing.edges("core.py::c9 -> core.py::engine")

    rows = find_surprising_connections(drawing.store)
    assert sorted(row["source"] for row in rows) == [f"c{n}" for n in range(10)]


def test_the_surprise_tool_cuts_the_list_and_keeps_the_true_count(
    surprise_graph: Drawing,
) -> None:
    answer = get_surprising_connections_func(
        surprise_graph.repo, top_n=2, detail_level="minimal",
    )

    assert answer["surprising_connections"] == [
        {
            "source": "Widget", "target": "engine", "edge_kind": "CALLS",
            "surprise_score": 0.85,
        },
        {
            "source": "test_engine", "target": "engine", "edge_kind": "CALLS",
            "surprise_score": 0.65,
        },
    ]
    assert (answer["count"], answer["total"], answer["truncated"]) == (2, 11, True)
    assert answer["summary"] == (
        "11 surprising connection(s) ranked by surprise score, showing 2 of 11"
    )


# --- Suggested questions -----------------------------------------------------


@pytest.fixture
def question_graph(drawing: Drawing) -> Drawing:
    """Links: ``gate`` 7 with no test, ``parse`` 4 with a test, ``render`` 3 with none."""
    callers = [f"jobs.py::g{n}" for n in range(5)]
    drawing.nodes("db.py::gate", "web.py::parse", "web.py::render", "db.py::store_row", *callers)
    drawing.nodes(*(f"web.py::p{n}" for n in range(2)), *(f"web.py::r{n}" for n in range(3)))
    drawing.nodes("misc.py::banner")
    drawing.nodes("test_web.py::test_parse", kind="Test", is_test=True)
    drawing.edges(
        *(f"{caller} -> db.py::gate" for caller in callers),
        "db.py::gate -> db.py::store_row",
        "web.py::parse -> db.py::gate",
        *(f"web.py::p{n} -> web.py::parse" for n in range(2)),
        *(f"web.py::r{n} -> web.py::render" for n in range(3)),
    )
    drawing.edges("web.py::parse -> test_web.py::test_parse", kind="TESTED_BY")
    drawing.communities(
        web=["web.py::parse", "web.py::render", "test_web.py::test_parse"]
        + [f"web.py::p{n}" for n in range(2)] + [f"web.py::r{n}" for n in range(3)],
        db=["db.py::gate", "db.py::store_row", *callers],
        misc=["misc.py::banner"],
    )
    return drawing


def test_each_finding_becomes_one_question(question_graph: Drawing) -> None:
    assert generate_suggested_questions(question_graph.store) == [
        {
            "category": "bridge_node",
            "question": "'gate' is a critical connector between multiple code regions. "
                        "Is it adequately tested and documented?",
            "target": "db.py::gate",
            "priority": "high",
        },
        {
            "category": "bridge_node",
            "question": "'parse' is a critical connector between multiple code regions. "
                        "Is it adequately tested and documented?",
            "target": "web.py::parse",
            "priority": "high",
        },
        {
            "category": "hub_risk",
            "question": "Hub node 'gate' has 7 connections but no direct test coverage. "
                        "Should it be tested?",
            "target": "db.py::gate",
            "priority": "high",
        },
        # ``parse`` is the second hub, but it has a test.
        {
            "category": "hub_risk",
            "question": "Hub node 'render' has 3 connections but no direct test coverage. "
                        "Should it be tested?",
            "target": "web.py::render",
            "priority": "high",
        },
        {
            "category": "surprising_connection",
            "question": "'parse' (community 1) calls 'gate' (community 2). "
                        "Is this coupling intentional?",
            "target": "web.py::parse",
            "priority": "medium",
        },
        {
            "category": "thin_community",
            "question": "Community 'misc' has only 1 member(s). "
                        "Should it be merged with a neighbor?",
            "target": "community:3",
            "priority": "low",
        },
        {
            "category": "untested_hotspot",
            "question": "'gate' has 7 connections but no test coverage. Is this a risk?",
            "target": "db.py::gate",
            "priority": "medium",
        },
    ]


def test_the_question_tool_counts_by_priority(question_graph: Drawing) -> None:
    answer = get_suggested_questions_func(question_graph.repo)

    assert [question["target"] for question in answer["questions"]] == [
        "db.py::gate", "web.py::parse", "db.py::gate", "web.py::render",
        "web.py::parse", "community:3", "db.py::gate",
    ]
    assert answer["count"] == 7
    assert answer["by_priority"] == {"high": 4, "medium": 2, "low": 1}


def test_a_busy_graph_gives_three_three_three_two_and_two_questions(drawing: Drawing) -> None:
    """Five of everything, and the list still stays short."""
    sinks = [f"b.py::sink{n}" for n in range(5)]
    middles = [f"a.py::mid{n}" for n in range(5)]
    drawing.nodes(*middles, *sinks)
    for middle, sink in zip(middles, sinks):
        drawing.edges(f"{middle} -> {sink}")
        drawing.edges(*(f"jobs.py::{middle[6:]}_{n} -> {middle}" for n in range(6)))
    drawing.communities(a=middles, b=sinks, one=[], two=[], three=[])

    questions = generate_suggested_questions(drawing.store)

    assert [question["category"] for question in questions] == (
        ["bridge_node"] * 3 + ["hub_risk"] * 3 + ["surprising_connection"] * 3
        + ["thin_community"] * 2 + ["untested_hotspot"] * 2
    )


@pytest.mark.xfail(
    strict=True,
    reason="a surprising connection of any kind is worded as a call, so a class that only "
    "inherits from another is said to call it",
)
def test_a_question_about_inheritance_does_not_say_calls(drawing: Drawing) -> None:
    drawing.nodes("web.py::Page", "base.py::View", kind="Class")
    drawing.edges("web.py::Page -> base.py::View", kind="INHERITS")
    drawing.communities(web=["web.py::Page"], base=["base.py::View"])

    questions = [
        question["question"] for question in generate_suggested_questions(drawing.store)
        if question["category"] == "surprising_connection"
    ]

    assert len(questions) == 1
    assert " calls " not in questions[0]


@pytest.mark.xfail(
    strict=True,
    reason="the hub questions do not leave tests out, so a test with many calls is said to "
    "need a test of its own",
)
def test_no_question_asks_for_a_test_of_a_test(drawing: Drawing) -> None:
    drawing.nodes("test_web.py::test_everything", kind="Test", is_test=True)
    drawing.edges(*(f"test_web.py::test_everything -> web.py::f{n}" for n in range(6)))

    targets = [question["target"] for question in generate_suggested_questions(drawing.store)]

    assert targets == []


# --- An empty graph ----------------------------------------------------------


def test_an_empty_graph_has_no_findings(drawing: Drawing) -> None:
    assert find_hub_nodes(drawing.store) == []
    assert find_bridge_nodes(drawing.store) == []
    assert find_surprising_connections(drawing.store) == []
    assert generate_suggested_questions(drawing.store) == []
    assert find_knowledge_gaps(drawing.store) == {
        "isolated_nodes": [],
        "thin_communities": [],
        "untested_hotspots": [],
        "single_file_communities": [],
        "import_cycles": [],
    }


@pytest.mark.parametrize(
    ("tool", "summary"),
    [
        (get_hub_nodes_func, "0 hub node(s) ranked by degree"),
        (get_bridge_nodes_func, "0 bridge node(s) ranked by betweenness"),
        (
            get_surprising_connections_func,
            "0 surprising connection(s) ranked by surprise score",
        ),
    ],
)
def test_the_ranking_tools_answer_zero_on_an_empty_graph(
    drawing: Drawing, tool, summary: str,
) -> None:
    answer = tool(drawing.repo)

    assert (answer["status"], answer["summary"]) == ("ok", summary)
    assert (answer["count"], answer["total"], answer["truncated"]) == (0, 0, False)
