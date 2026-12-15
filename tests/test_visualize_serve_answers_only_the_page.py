"""``visualize --serve`` answers only the files the graph page loads.

The server used to publish the whole data folder, which holds ``graph.db``,
exports and anything else kept there, with a folder listing and no check on
the ``Host`` or ``Origin`` headers. It now answers ``graph.html``, the D3 copy
next to it and, with ``--sidecar``, the page's data file; every other path is
a 404. Each request must name a loopback host in ``Host`` (on any port, so a
forwarded port still works), carry an ``Origin`` only when it is the page's
own, and must not be a load from another web page (``Sec-Fetch-Site``), except
opening the page in a tab or a frame. Every answer carries
``Cross-Origin-Resource-Policy: same-origin`` and ``nosniff``.

The tests bind any free port instead of 8765 and only ever talk to
127.0.0.1. The "private" file is a harmless marker written in the test's own
temp folder.

Added in PR #1267.
"""

from __future__ import annotations

import http.client
import socketserver
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph import cli
from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.visualization import generate_html
from code_review_graph.visualize_server import (
    BIND_HOST,
    judge_request,
    make_server,
    page_routes,
)

MARKER = "private-marker.txt"


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes


def _fetch(
    port: int,
    path: str,
    headers: dict[str, str | None] | None = None,
    *,
    method: str = "GET",
) -> Answer:
    """Send one request to 127.0.0.1:*port*; ``{port}`` in a header value is filled in.

    A ``Host`` of ``None`` sends no Host header at all.
    """
    wanted = {"Host": "localhost:{port}", **(headers or {})}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in wanted.items():
            if value is not None:
                conn.putheader(name, value.format(port=port))
        conn.endheaders()
        response = conn.getresponse()
        body = response.read()
        return Answer(
            response.status,
            {name.lower(): value for name, value in response.getheaders()},
            body,
        )
    finally:
        conn.close()


def _node(kind: str, name: str, file_path: str, line: int) -> NodeInfo:
    return NodeInfo(
        kind=kind, name=name, file_path=file_path, line_start=line,
        line_end=line + 3, language="python", parent_name=None, params=None,
        return_type=None, modifiers=None, is_test=False, extra={},
    )


def _repo_with_graph(tmp_path: Path) -> tuple[Path, Path]:
    """A repository folder and a data folder holding a small graph."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    store = GraphStore(data_dir / "graph.db")
    try:
        store.upsert_node(_node("File", "app.py", "app.py", 1))
        store.upsert_node(_node("Function", "main", "app.py", 2))
        store.upsert_node(_node("Function", "helper", "app.py", 8))
        store.upsert_edge(EdgeInfo(
            kind="CALLS", source="app.py::main", target="app.py::helper",
            file_path="app.py", line=3, extra={},
        ))
        store.commit()
    finally:
        store.close()
    (data_dir / MARKER).write_text("marker", encoding="utf-8")
    return repo, data_dir


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "crg-home"))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.delenv("CRG_REPO_ROOT", raising=False)


@pytest.fixture()
def any_free_port(monkeypatch):
    """Let a server the CLI starts take any free port instead of 8765."""
    real_init = socketserver.TCPServer.__init__

    def init(self, server_address, *args, **kwargs):
        real_init(self, (server_address[0], 0), *args, **kwargs)

    monkeypatch.setattr(socketserver.TCPServer, "__init__", init)


def _serve_via_cli(
    monkeypatch,
    argv: list[str],
    requests: list[tuple[str, dict[str, str | None]]],
    *,
    method: str = "GET",
) -> list[Answer]:
    """Run ``code-review-graph <argv>`` and answer *requests* instead of serving forever."""
    answers: list[Answer] = []
    bound: list[tuple[str, int]] = []

    def answer_then_stop(self, poll_interval=0.5):
        bound.append(self.server_address[:2])
        port = self.server_address[1]
        for path, headers in requests:
            worker = threading.Thread(target=self.handle_request, daemon=True)
            worker.start()
            answers.append(_fetch(port, path, headers, method=method))
            worker.join(timeout=10)

    monkeypatch.setattr(socketserver.BaseServer, "serve_forever", answer_then_stop)
    with patch.object(sys, "argv", ["code-review-graph", *argv]):
        cli.main()
    assert len(answers) == len(requests), "the CLI never started its server"
    assert bound and bound[0][0] == "127.0.0.1"
    return answers


def _serve_args(repo: Path, data_dir: Path, *extra: str) -> list[str]:
    return ["visualize", "--repo", str(repo), "--data-dir", str(data_dir), *extra, "--serve"]


# ---------------------------------------------------------------------------
# The real command
# ---------------------------------------------------------------------------


def test_cli_serves_the_page_and_its_d3(
    tmp_path, isolated_env, any_free_port, monkeypatch, capsys,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    page, d3, root = _serve_via_cli(
        monkeypatch,
        _serve_args(repo, data_dir),
        [("/graph.html", {}), ("/d3.v7.min.js", {}), ("/", {})],
    )
    assert page.status == 200
    assert page.body == (data_dir / "graph.html").read_bytes()
    assert page.headers["content-type"].startswith("text/html")
    assert d3.status == 200
    assert d3.body == (data_dir / "d3.v7.min.js").read_bytes()
    assert d3.headers["content-type"].startswith("text/javascript")
    # "/" opens the page itself.
    assert root.status == 200
    assert root.body == page.body
    out = capsys.readouterr().out
    assert "Serving at http://localhost:" in out
    assert "/graph.html" in out


def test_cli_does_not_serve_the_database_or_other_files(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    (data_dir / "graph.json").write_text("{}", encoding="utf-8")
    database, marker, export, listing = _serve_via_cli(
        monkeypatch,
        _serve_args(repo, data_dir),
        [("/graph.db", {}), (f"/{MARKER}", {}), ("/graph.json", {}), ("/", {})],
    )
    assert database.status == 404
    assert marker.status == 404
    assert export.status == 404
    # "/" opens the page; it never lists the folder.
    assert b"graph.db" not in listing.body
    assert MARKER.encode() not in listing.body


_ODD_PATHS = [
    "/../graph.db",
    "/%2e%2e/graph.db",
    "/%2E%2E/graph.db",
    "//graph.db",
    "/./graph.db",
    "/graph.db-wal",
    "/graph.db?download=1",
    "/graph.html/../graph.db",
    "/graph.html/",
    "/d3.v7.min.js/../graph.db",
    "/graph%2edb",
    "/GRAPH.DB",
    "/" + MARKER,
    "/wiki/",
    "/.",
    "/..",
]


def test_cli_never_maps_an_odd_path_to_a_file(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    (data_dir / "graph.db-wal").write_bytes(b"wal")
    (data_dir / "wiki").mkdir()
    (data_dir / "wiki" / "index.md").write_text("wiki", encoding="utf-8")
    database = (data_dir / "graph.db").read_bytes()
    answers = _serve_via_cli(
        monkeypatch, _serve_args(repo, data_dir), [(path, {}) for path in _ODD_PATHS],
    )
    for path, answer in zip(_ODD_PATHS, answers):
        assert answer.status == 404, path
        assert answer.body != database, path
        assert b"SQLite format" not in answer.body, path
        assert b"marker" not in answer.body, path


def test_cli_answers_a_query_string_on_the_page(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    (page,) = _serve_via_cli(
        monkeypatch, _serve_args(repo, data_dir), [("/graph.html?reload=1", {})],
    )
    assert page.status == 200
    assert page.body == (data_dir / "graph.html").read_bytes()


def test_cli_refuses_a_foreign_host_or_origin(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    rebound, foreign_origin, same_origin = _serve_via_cli(
        monkeypatch,
        _serve_args(repo, data_dir),
        [
            ("/graph.html", {"Host": "rebound.example:{port}"}),
            ("/graph.html", {"Origin": "http://rebound.example"}),
            ("/graph.html", {"Origin": "http://localhost:{port}"}),
        ],
    )
    assert rebound.status == 403
    assert b"graph" not in rebound.body
    assert foreign_origin.status == 403
    assert same_origin.status == 200


def test_cli_checks_the_host_name_on_any_port(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    """Only the host name matters: a page that points its own name at 127.0.0.1
    still sends that name, while a forwarded port (``ssh -L 9000:...``, an
    editor's port forward, a local proxy on port 80) sends a loopback name on
    another port.
    """
    repo, data_dir = _repo_with_graph(tmp_path)
    answers = _serve_via_cli(
        monkeypatch,
        _serve_args(repo, data_dir),
        [
            ("/graph.html", {"Host": None}),
            ("/graph.html", {"Host": "rebound.example"}),
            ("/graph.html", {"Host": "rebound.example:{port}"}),
            ("/graph.html", {"Host": "127.0.0.1.rebound.example:{port}"}),
            ("/graph.html", {"Host": "127.0.0.1:{port}"}),
            ("/graph.html", {"Host": "[::1]:{port}"}),
            ("/graph.html", {"Host": "LOCALHOST:{port}"}),
            ("/graph.html", {"Host": "localhost:9000"}),
            ("/graph.html", {"Host": "localhost"}),
        ],
    )
    statuses = [answer.status for answer in answers]
    assert statuses == [403, 403, 403, 403, 200, 200, 200, 200, 200]


def test_cli_serves_the_page_through_a_forwarded_port(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    """Behind ``ssh -L 9000:localhost:8765`` the page and its loads say port 9000."""
    repo, data_dir = _repo_with_graph(tmp_path)
    forwarded = {"Host": "localhost:9000", "Origin": "http://localhost:9000"}
    own_load = {**forwarded, "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "script"}
    page, d3, sidecar, other_port = _serve_via_cli(
        monkeypatch,
        _serve_args(repo, data_dir, "--sidecar"),
        [
            ("/graph.html", {"Host": "localhost:9000"}),
            ("/d3.v7.min.js", own_load),
            ("/graph.data.js", own_load),
            # A page on another local port is not the forwarded page.
            ("/graph.data.js", {"Host": "localhost:9000", "Origin": "http://localhost:3000"}),
        ],
    )
    assert page.status == 200
    assert page.body == (data_dir / "graph.html").read_bytes()
    assert d3.status == 200
    assert sidecar.status == 200
    assert other_port.status == 403


def test_cli_checks_the_origin_header(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    answers = _serve_via_cli(
        monkeypatch,
        _serve_args(repo, data_dir),
        [
            ("/d3.v7.min.js", {"Origin": "null"}),
            ("/d3.v7.min.js", {"Origin": "http://localhost:1"}),
            ("/d3.v7.min.js", {"Origin": "https://localhost:{port}"}),
            ("/d3.v7.min.js", {"Origin": "http://localhost"}),
            ("/d3.v7.min.js", {"Origin": "http://127.0.0.1:{port}"}),
        ],
    )
    statuses = [answer.status for answer in answers]
    assert statuses == [403, 403, 403, 403, 200]


def test_cli_answers_head_without_a_body(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    (page,) = _serve_via_cli(
        monkeypatch, _serve_args(repo, data_dir), [("/graph.html", {})], method="HEAD",
    )
    assert page.status == 200
    assert page.body == b""
    assert int(page.headers["content-length"]) == (data_dir / "graph.html").stat().st_size


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "OPTIONS"])
def test_cli_refuses_other_methods(
    tmp_path, isolated_env, any_free_port, monkeypatch, method,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    (answer,) = _serve_via_cli(
        monkeypatch, _serve_args(repo, data_dir), [("/graph.html", {})], method=method,
    )
    assert answer.status == 405
    assert answer.headers["allow"] == "GET, HEAD"
    assert b"<html" not in answer.body.lower()


def test_cli_marks_every_answer_same_origin_only(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    """Same-origin loads only, but no frame block: editors show the page in a frame."""
    repo, data_dir = _repo_with_graph(tmp_path)
    answers = _serve_via_cli(
        monkeypatch,
        _serve_args(repo, data_dir),
        [
            ("/graph.html", {}),
            ("/d3.v7.min.js", {}),
            ("/graph.db", {}),
            ("/graph.html", {"Host": "rebound.example:{port}"}),
        ],
    )
    for answer in answers:
        assert answer.headers["cross-origin-resource-policy"] == "same-origin"
        assert answer.headers["x-content-type-options"] == "nosniff"
        assert answer.headers["cache-control"] == "no-store"
        assert answer.headers["referrer-policy"] == "no-referrer"
        assert "x-frame-options" not in answer.headers


def test_cli_refuses_loads_from_other_sites(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    answers = _serve_via_cli(
        monkeypatch,
        _serve_args(repo, data_dir),
        [
            # The page's own loads.
            ("/d3.v7.min.js", {
                "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "no-cors",
                "Sec-Fetch-Dest": "script",
            }),
            # A typed URL or a bookmark.
            ("/graph.html", {
                "Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
            }),
            # A link from another site opens the page in its own tab.
            ("/graph.html", {
                "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
            }),
            # Another site's <script src> for D3.
            ("/d3.v7.min.js", {
                "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors",
                "Sec-Fetch-Dest": "script",
            }),
            # A page on another localhost port is same-site, not same-origin.
            ("/d3.v7.min.js", {
                "Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "no-cors",
                "Sec-Fetch-Dest": "script",
            }),
            # An editor's built-in browser shows the page in a frame; the
            # page that holds the frame cannot read it.
            ("/graph.html", {
                "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
            }),
            # Another site framing D3 rather than the page.
            ("/d3.v7.min.js", {
                "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
            }),
            # Another site's fetch() of the page.
            ("/graph.html", {
                "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
            }),
            # A navigation from another site goes to the page only.
            ("/d3.v7.min.js", {
                "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
            }),
        ],
    )
    statuses = [answer.status for answer in answers]
    assert statuses == [200, 200, 200, 403, 403, 200, 403, 403, 403]


def test_cli_serves_the_sidecar_only_to_its_own_page(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    repo, data_dir = _repo_with_graph(tmp_path)
    own, other_site, other_port = _serve_via_cli(
        monkeypatch,
        _serve_args(repo, data_dir, "--sidecar"),
        [
            ("/graph.data.js", {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "script"}),
            ("/graph.data.js", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "script"}),
            ("/graph.data.js", {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Dest": "script"}),
        ],
    )
    assert own.status == 200
    assert own.body == (data_dir / "graph.data.js").read_bytes()
    assert own.headers["content-type"].startswith("text/javascript")
    assert other_site.status == 403
    assert other_port.status == 403


def test_cli_without_sidecar_does_not_serve_an_old_sidecar(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    """A ``graph.data.js`` left by an earlier ``--sidecar`` run is not this page's file."""
    repo, data_dir = _repo_with_graph(tmp_path)
    (data_dir / "graph.data.js").write_text("window.x = 1;\n", encoding="utf-8")
    (stale,) = _serve_via_cli(
        monkeypatch, _serve_args(repo, data_dir), [("/graph.data.js", {})],
    )
    assert stale.status == 404


def test_cli_never_answers_a_page_from_a_folder_listing(
    tmp_path, isolated_env, any_free_port, monkeypatch,
):
    """A missing page is a 404, not a listing of the folder it lives in."""
    repo, data_dir = _repo_with_graph(tmp_path)

    def delete_page_then_fetch(self, poll_interval=0.5):
        (data_dir / "graph.html").unlink()
        port = self.server_address[1]
        worker = threading.Thread(target=self.handle_request, daemon=True)
        worker.start()
        answers.append(_fetch(port, "/", {}))
        worker.join(timeout=10)

    answers: list[Answer] = []
    monkeypatch.setattr(socketserver.BaseServer, "serve_forever", delete_page_then_fetch)
    with patch.object(sys, "argv", ["code-review-graph", *_serve_args(repo, data_dir)]):
        cli.main()
    (root,) = answers
    assert root.status == 404
    assert MARKER.encode() not in root.body
    assert b"graph.db" not in root.body


# ---------------------------------------------------------------------------
# The decision itself
# ---------------------------------------------------------------------------

PORT = 8765


@pytest.fixture()
def routes(tmp_path) -> dict[str, Path]:
    return page_routes(tmp_path / "graph.html", sidecar=True)


def _judge(routes, path="/graph.html", method="GET", **headers: str):
    wanted = {"host": f"localhost:{PORT}"}
    wanted.update({name.replace("_", "-"): value for name, value in headers.items()})
    return judge_request(method, path, wanted, routes=routes)


def test_page_routes_are_a_fixed_list(tmp_path):
    page = tmp_path / "graph.html"
    assert page_routes(page, sidecar=False) == {
        "/": page,
        "/graph.html": page,
        "/d3.v7.min.js": tmp_path / "d3.v7.min.js",
    }
    with_sidecar = page_routes(page, sidecar=True)
    assert with_sidecar["/graph.data.js"] == tmp_path / "graph.data.js"
    assert len(with_sidecar) == 4


def test_judge_sends_the_mapped_file(routes, tmp_path):
    verdict = _judge(routes)
    assert verdict.status == 200
    assert verdict.file == tmp_path / "graph.html"


@pytest.mark.parametrize("host", [None, "", "rebound.example:8765", "other.example",
                                  "localhost:8765, other.example", "0.0.0.0:8765",
                                  "localhost.:8765", "app.localhost:8765", "localhost:99999"])
def test_judge_refuses_a_bad_host(routes, host):
    headers = {} if host is None else {"host": host}
    verdict = judge_request("GET", "/graph.html", headers, routes=routes)
    assert verdict.status == 403
    assert verdict.file is None


@pytest.mark.parametrize("host", ["localhost:8765", "127.0.0.1:8765", "127.0.0.2:8765",
                                  "[::1]:8765", "localhost:9000", "localhost",
                                  "127.0.0.1:80"])
def test_judge_takes_a_loopback_host_on_any_port(routes, host):
    verdict = judge_request("GET", "/graph.html", {"host": host}, routes=routes)
    assert verdict.status == 200


@pytest.mark.parametrize("origin", ["null", "", "http://rebound.example", "http://localhost:1",
                                    "https://localhost:8765", "file://", "http://localhost"])
def test_judge_refuses_a_foreign_origin(routes, origin):
    assert _judge(routes, origin=origin).status == 403


def test_judge_takes_its_own_origin(routes):
    assert _judge(routes, origin=f"http://localhost:{PORT}").status == 200
    assert _judge(routes, origin=f"http://127.0.0.1:{PORT}").status == 200


@pytest.mark.parametrize(("host", "origin", "status"), [
    ("localhost:9000", "http://localhost:9000", 200),
    ("127.0.0.1:9000", "http://localhost:9000", 200),
    ("localhost", "http://localhost", 200),
    ("localhost", "http://localhost:80", 200),
    ("localhost:9000", f"http://localhost:{PORT}", 403),
    ("localhost:9000", "http://localhost:3000", 403),
    ("localhost", "http://localhost:3000", 403),
    ("localhost:9000", "http://rebound.example:9000", 403),
])
def test_judge_wants_the_origin_on_the_port_the_host_names(routes, host, origin, status):
    """The Origin must be the page the browser asked this server for, whatever the port."""
    verdict = judge_request("GET", "/graph.html", {"host": host, "origin": origin},
                            routes=routes)
    assert verdict.status == status


def test_judge_checks_the_host_before_the_path_or_method(routes):
    """A refused host learns nothing, not even which paths exist."""
    for method, path in [("GET", "/graph.db"), ("POST", "/graph.html"), ("GET", "/graph.html")]:
        verdict = judge_request(method, path, {"host": "rebound.example:8765"},
                                routes=routes)
        assert verdict.status == 403


def test_judge_refuses_other_sites_the_same_way_for_any_path(routes):
    for path in ["/graph.db", "/graph.data.js", "/d3.v7.min.js", "/nothing"]:
        assert _judge(routes, path, sec_fetch_site="cross-site",
                      sec_fetch_mode="no-cors", sec_fetch_dest="script").status == 403


def test_judge_refuses_an_unknown_sec_fetch_site(routes):
    assert _judge(routes, sec_fetch_site="same-origin, cross-site").status == 403
    assert _judge(routes, sec_fetch_site="Cross-Site").status == 403


def test_judge_lets_another_site_open_the_page_in_a_tab(routes):
    navigate = {"sec_fetch_site": "cross-site", "sec_fetch_mode": "navigate"}
    assert _judge(routes, "/", sec_fetch_dest="document", **navigate).status == 200
    assert _judge(routes, sec_fetch_dest="document", **navigate).status == 200
    assert _judge(routes, **navigate).status == 200
    assert _judge(routes, "/graph.data.js", sec_fetch_dest="document", **navigate).status == 403


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_judge_lets_an_editor_show_the_page_in_a_frame(routes, site):
    """Editors' built-in browsers frame a localhost URL; the outer page cannot read it."""
    navigate = {"sec_fetch_site": site, "sec_fetch_mode": "navigate"}
    assert _judge(routes, sec_fetch_dest="iframe", **navigate).status == 200
    assert _judge(routes, "/", sec_fetch_dest="frame", **navigate).status == 200
    # Only the page: D3 and the data file are never framed for another site.
    assert _judge(routes, "/d3.v7.min.js", sec_fetch_dest="iframe", **navigate).status == 403
    assert _judge(routes, "/graph.data.js", sec_fetch_dest="iframe", **navigate).status == 403
    # Embedding the page as an object or loading it as a script stays refused.
    assert _judge(routes, sec_fetch_dest="object", **navigate).status == 403
    assert _judge(routes, sec_fetch_dest="script", sec_fetch_site=site,
                  sec_fetch_mode="no-cors").status == 403


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"])
def test_judge_takes_get_and_head_only(routes, method):
    assert _judge(routes, method=method).status == 405
    assert _judge(routes, method="HEAD").status == 200


@pytest.mark.parametrize("path", _ODD_PATHS + ["", "graph.html", "http://localhost:8765/graph.db"])
def test_judge_never_maps_an_odd_path(routes, path):
    assert _judge(routes, path).status == 404


def test_server_binds_loopback_only(tmp_path):
    page = tmp_path / "graph.html"
    page.write_text("<!DOCTYPE html>", encoding="utf-8")
    server = make_server(page, sidecar=False, port=0)
    try:
        assert BIND_HOST == "127.0.0.1"
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()


# ---------------------------------------------------------------------------
# The sidecar page
# ---------------------------------------------------------------------------


def test_sidecar_page_takes_the_data_off_the_global(tmp_path):
    """The page reads the sidecar's data once and drops the global it came in."""
    repo, data_dir = _repo_with_graph(tmp_path)
    store = GraphStore(data_dir / "graph.db")
    try:
        out = data_dir / "graph.html"
        generate_html(store, out, sidecar=True)
    finally:
        store.close()
    html = out.read_text(encoding="utf-8")
    assert "delete window.__CRG_GRAPH_DATA__" in html
    assert "var graphData = window.__CRG_GRAPH_DATA__;" not in html
