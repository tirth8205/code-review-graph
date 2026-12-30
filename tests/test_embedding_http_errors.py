"""What the cloud embedding calls do when the service fails, and what search does with vectors.

Voyage is driven through a fake ``urlopen`` and a fake clock, Google through a
fake client, so nothing here waits or touches the network.
"""

from __future__ import annotations

import email.message
import http.client
import io
import json
import ssl
import sys
import types
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from code_review_graph import embeddings
from code_review_graph.embeddings import (
    EmbeddingStore,
    GoogleEmbeddingProvider,
    VoyageEmbeddingProvider,
    embed_all_nodes,
    semantic_search,
)
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.parser import NodeInfo
from code_review_graph.search import hybrid_search, rebuild_fts_index
from code_review_graph.tools import semantic_search_nodes


class Clock:
    """A clock that only moves when something sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    # Only this module's ``time``: the rest of the process keeps the real one.
    monkeypatch.setattr(embeddings, "time", fake)
    return fake


# --- Voyage ------------------------------------------------------------------


class Voyage:
    """Answers each request with the next reply, and notes when it came and what it held."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.replies: list[object] = []
        self.times: list[float] = []
        self.inputs: list[list[str]] = []

    def urlopen(self, request, timeout=None, context=None):
        self.times.append(self.clock.now)
        self.inputs.append(json.loads(request.data)["input"])
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return io.BytesIO(json.dumps(reply).encode())


@pytest.fixture
def voyage(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> Voyage:
    service = Voyage(clock)
    monkeypatch.setattr(urllib.request, "urlopen", service.urlopen)
    return service


def _refused(status: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://api.voyageai.com/v1/embeddings", status, http.client.responses[status],
        email.message.Message(), io.BytesIO(body.encode()),
    )


def _vectors(*values: float) -> dict:
    return {"data": [{"index": n, "embedding": [value]} for n, value in enumerate(values)]}


_PASSING_FAILURES: dict[str, Callable[[], Exception]] = {
    "too many requests": lambda: _refused(429),
    "server error": lambda: _refused(500),
    "service unavailable": lambda: _refused(503),
    "no route": lambda: urllib.error.URLError("no route to host"),
    "timeout": lambda: TimeoutError("timed out"),
    "reset": lambda: ConnectionResetError("reset by peer"),
    "bad TLS record": lambda: ssl.SSLError("bad record"),
    "half a body": lambda: http.client.IncompleteRead(b"{"),
    "no status line": lambda: http.client.BadStatusLine("?"),
    "closed": lambda: http.client.RemoteDisconnected("closed"),
}


@pytest.mark.parametrize("failure", _PASSING_FAILURES)
def test_voyage_tries_a_passing_failure_again_after_a_second(
    voyage: Voyage, clock: Clock, failure: str,
) -> None:
    voyage.replies = [_PASSING_FAILURES[failure](), _vectors(0.5)]

    assert VoyageEmbeddingProvider("key").embed(["a"]) == [[0.5]]

    assert voyage.inputs == [["a"], ["a"]]
    assert clock.sleeps == [1]


def test_voyage_waits_one_second_then_two_then_gives_up(voyage: Voyage, clock: Clock) -> None:
    voyage.replies = [_refused(429), _refused(500), _refused(503), _vectors(0.5)]

    with pytest.raises(urllib.error.HTTPError) as caught:
        VoyageEmbeddingProvider("key").embed(["a"])

    assert caught.value.code == 503
    assert voyage.times == [1000.0, 1001.0, 1003.0]
    assert clock.sleeps == [1, 2]


def test_voyage_logs_each_retry(
    voyage: Voyage, caplog: pytest.LogCaptureFixture,
) -> None:
    voyage.replies = [_refused(429), _refused(500), _vectors(0.5)]

    VoyageEmbeddingProvider("key").embed(["a"])

    assert caplog.messages == [
        "Voyage embeddings API error (attempt 1/3), retrying in 1s: "
        "HTTP Error 429: Too Many Requests",
        "Voyage embeddings API error (attempt 2/3), retrying in 2s: "
        "HTTP Error 500: Internal Server Error",
    ]


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (400, '{"error": {"message": "input is too long"}}',
         "Voyage API HTTP 400: input is too long"),
        (401, '{"error": "key not known"}', "Voyage API HTTP 401: key not known"),
        (400, '{"detail": "model not found"}',
         'Voyage API HTTP 400: {"detail": "model not found"}'),
        (404, "<h1>Not here</h1>", "Voyage API HTTP 404: <h1>Not here</h1>"),
        (403, "", "Voyage API HTTP 403: HTTP Error 403: Forbidden"),
    ],
)
def test_voyage_says_why_a_request_was_refused_and_does_not_repeat_it(
    voyage: Voyage, clock: Clock, status: int, body: str, message: str,
) -> None:
    voyage.replies = [_refused(status, body), _vectors(0.5)]

    with pytest.raises(RuntimeError) as caught:
        VoyageEmbeddingProvider("secret-key").embed(["a"])

    assert str(caught.value) == message
    assert (voyage.inputs, clock.sleeps) == ([["a"]], [])


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ({"error": {"message": "out of credit"}}, "Voyage API error: out of credit"),
        ({"error": {}}, "Voyage API error: unknown"),
        ({"error": "out of credit"}, "Voyage API error: out of credit"),
        ({"data": []}, "Voyage API returned empty data"),
        ({}, "Voyage API returned empty data"),
        (
            {"data": [{"index": 0, "embedding": [1.0]}, {"index": 0, "embedding": [2.0]}]},
            "Voyage API returned malformed indices (got [0, 0], expected permutation of "
            "0..1) — refusing to misalign vectors.",
        ),
        (
            {"data": [{"index": 0, "embedding": [1.0]}, {"index": 2, "embedding": [2.0]}]},
            "Voyage API returned malformed indices (got [0, 2], expected permutation of "
            "0..1) — refusing to misalign vectors.",
        ),
        (
            {"data": [{"index": 0, "embedding": [1.0]}, {"embedding": [2.0]}]},
            "Voyage API returned mixed indexed/unindexed data — refusing to misalign vectors.",
        ),
        (
            {"data": [{"embedding": [1.0]}]},
            "Voyage API returned 1 embeddings for 2 inputs with no index field — "
            "refusing to misalign vectors.",
        ),
    ],
)
def test_voyage_refuses_an_answer_it_cannot_match_to_the_texts(
    voyage: Voyage, clock: Clock, reply: dict, message: str,
) -> None:
    voyage.replies = [reply, _vectors(0.5, 0.6)]

    with pytest.raises(RuntimeError) as caught:
        VoyageEmbeddingProvider("key").embed(["a", "b"])

    assert str(caught.value) == message
    assert (voyage.inputs, clock.sleeps) == ([["a", "b"]], [])


def test_voyage_puts_an_answer_back_in_the_order_of_the_texts(voyage: Voyage) -> None:
    voyage.replies = [{"data": [
        {"index": 2, "embedding": [0.3]},
        {"index": 0, "embedding": [0.1]},
        {"index": 1, "embedding": [0.2]},
    ]}]

    assert VoyageEmbeddingProvider("key").embed(["a", "b", "c"]) == [[0.1], [0.2], [0.3]]


def test_voyage_keeps_its_pace_through_a_retry(voyage: Voyage) -> None:
    """Five seconds between requests, counting the one-second wait after a failure."""
    voyage.replies = [_vectors(0.1), _refused(429), _vectors(0.2), _vectors(0.3)]
    provider = VoyageEmbeddingProvider("key", batch_size=1, min_interval_sec=5)

    assert provider.embed(["a", "b", "c"]) == [[0.1], [0.2], [0.3]]

    assert voyage.inputs == [["a"], ["b"], ["b"], ["c"]]
    assert voyage.times == [1000.0, 1005.0, 1010.0, 1015.0]


def test_voyage_stops_at_the_first_batch_that_fails(voyage: Voyage) -> None:
    voyage.replies = [_vectors(0.1, 0.2), _refused(400, "no"), _vectors(0.5)]

    with pytest.raises(RuntimeError, match="^Voyage API HTTP 400: no$"):
        VoyageEmbeddingProvider("key", batch_size=2).embed(["a", "b", "c", "d", "e"])

    assert voyage.inputs == [["a", "b"], ["c", "d"]]


def test_voyage_sends_nothing_for_no_texts(voyage: Voyage) -> None:
    assert VoyageEmbeddingProvider("key").embed([]) == []
    assert voyage.inputs == []


# --- Google ------------------------------------------------------------------


class GoogleModels:
    """Stands in for ``client.models``: text ``"7"`` gets the vector ``[7.0, 0.0]``."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.failures: list[Exception] = []
        self.missing = 0

    def embed_content(self, *, model: str, contents: list[str], config: dict):
        self.calls.append({"model": model, "contents": contents, "config": config})
        if self.failures:
            raise self.failures.pop(0)
        texts = contents[:len(contents) - self.missing]
        return types.SimpleNamespace(embeddings=[
            types.SimpleNamespace(values=[float(text), 0.0]) for text in texts
        ])


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> GoogleModels:
    models = GoogleModels()

    def client(api_key: str) -> types.SimpleNamespace:
        assert api_key == "key"
        return types.SimpleNamespace(models=models)

    package = types.ModuleType("google")
    package.genai = types.SimpleNamespace(Client=client)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", package)
    return models


def test_google_sends_a_hundred_texts_at_a_time_and_keeps_their_order(
    google: GoogleModels,
) -> None:
    provider = GoogleEmbeddingProvider("key")
    assert provider.dimension == 768

    texts = [str(number) for number in range(250)]
    assert provider.embed(texts) == [[float(number), 0.0] for number in range(250)]

    assert [call["contents"] for call in google.calls] == [
        texts[:100], texts[100:200], texts[200:],
    ]
    assert {(call["model"], call["config"]["task_type"]) for call in google.calls} == {
        ("gemini-embedding-001", "RETRIEVAL_DOCUMENT"),
    }
    # The real size, once an answer has shown it.
    assert provider.dimension == 2


def test_google_marks_a_search_as_a_query(google: GoogleModels) -> None:
    provider = GoogleEmbeddingProvider("key", model="gemini-next")

    assert provider.embed_query("7") == [7.0, 0.0]

    assert google.calls == [{
        "model": "gemini-next", "contents": ["7"], "config": {"task_type": "RETRIEVAL_QUERY"},
    }]
    assert (provider.name, provider.dimension) == ("google:gemini-next", 2)


def test_google_sends_only_the_failed_batch_again(google: GoogleModels, clock: Clock) -> None:
    provider = GoogleEmbeddingProvider("key")
    google.failures = [RuntimeError("503 UNAVAILABLE"), RuntimeError("429 RESOURCE_EXHAUSTED")]

    assert len(provider.embed([str(number) for number in range(150)])) == 150

    assert [len(call["contents"]) for call in google.calls] == [100, 100, 100, 50]
    assert clock.sleeps == [1, 2]


def test_google_does_not_repeat_a_refused_request(google: GoogleModels, clock: Clock) -> None:
    google.failures = [RuntimeError("400 INVALID_ARGUMENT")]

    with pytest.raises(RuntimeError, match="^400 INVALID_ARGUMENT$"):
        GoogleEmbeddingProvider("key").embed(["1"])

    assert (len(google.calls), clock.sleeps) == (1, [])


def test_google_without_its_package_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "google", None)

    with pytest.raises(ImportError) as caught:
        GoogleEmbeddingProvider("key")

    assert str(caught.value) == (
        'google-genai not installed. Run: pip install "code-review-graph[google-embeddings]"'
    )


@pytest.mark.xfail(
    strict=True,
    reason="the Google call does not check that it got one vector for each text, so every text "
    "after a missing one is stored with another text's vector",
)
def test_google_refuses_an_answer_with_a_vector_missing(google: GoogleModels) -> None:
    google.missing = 1

    with pytest.raises(RuntimeError):
        GoogleEmbeddingProvider("key").embed(["1", "2"])


# --- Search by meaning -------------------------------------------------------


class Topics:
    """A provider that knows how close each text is to money and to settings."""

    name = "fake:topics"
    dimension = 2
    _KNOWN = {
        "charge_card": [1.0, 0.0],
        "refund_card": [0.6, 0.8],
        "read_config": [0.0, 1.0],
        "CardReader": [0.8, 0.6],
        "take the payment": [2.0, 0.0],
        "refund": [0.0, 0.0],
    }

    def __init__(self) -> None:
        self.failing = False

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [
            next(vector for name, vector in self._KNOWN.items() if name in text)
            for text in texts
        ]

    def embed_query(self, text: str) -> list[float]:
        if self.failing:
            raise RuntimeError("Voyage API HTTP 401: key not known")
        return self._KNOWN[text]


@pytest.fixture
def topics(monkeypatch: pytest.MonkeyPatch) -> Topics:
    provider = Topics()
    monkeypatch.setattr(embeddings, "get_provider", lambda *_args, **_kwargs: provider)
    monkeypatch.delenv("CRG_VECTOR_CACHE", raising=False)
    return provider


@pytest.fixture
def till(tmp_path: Path) -> Iterator[GraphStore]:
    """Three functions and a class. No name holds a word of "take the payment"."""
    (tmp_path / ".git").mkdir()
    with GraphStore(get_db_path(tmp_path)) as store:
        for kind, name in [
            ("Function", "read_config"), ("Function", "refund_card"),
            ("Class", "CardReader"), ("Function", "charge_card"),
        ]:
            store.upsert_node(NodeInfo(
                kind=kind, name=name, file_path="till.py", line_start=1, line_end=2,
                language="python",
            ))
        rebuild_fts_index(store)
        store.commit()
        yield store


@pytest.fixture
def embedded(till: GraphStore, topics: Topics) -> Iterator[EmbeddingStore]:
    with EmbeddingStore(till.db_path) as vectors:
        assert embed_all_nodes(till, vectors) == 4
        yield vectors


def test_vector_search_ranks_by_closeness_and_gives_the_score(
    till: GraphStore, embedded: EmbeddingStore,
) -> None:
    hits = semantic_search("take the payment", till, embedded, limit=3)

    assert [(hit["name"], hit["similarity_score"]) for hit in hits] == [
        ("charge_card", 1.0), ("CardReader", 0.8), ("refund_card", 0.6),
    ]
    assert hits[0]["qualified_name"] == "till.py::charge_card"


def test_vector_search_skips_a_vector_whose_function_has_gone(
    till: GraphStore, embedded: EmbeddingStore,
) -> None:
    till.remove_file_data("till.py")
    till.upsert_node(NodeInfo(
        kind="Function", name="read_config", file_path="till.py", line_start=1, line_end=2,
        language="python",
    ))
    till.commit()

    hits = semantic_search("take the payment", till, embedded)

    assert [(hit["name"], hit["similarity_score"]) for hit in hits] == [("read_config", 0.0)]


def test_vector_search_with_no_vectors_searches_the_names(
    till: GraphStore, topics: Topics,
) -> None:
    with EmbeddingStore(till.db_path) as empty:
        assert semantic_search("take the payment", till, empty) == []
        hits = semantic_search("refund", till, empty)

    assert [hit["name"] for hit in hits] == ["refund_card"]
    assert "similarity_score" not in hits[0]


def _search(root: Path, query: str, **options) -> tuple[str, list[str]]:
    answer = semantic_search_nodes(query, repo_root=str(root), **options)
    return answer["search_mode"], [hit["name"] for hit in answer["results"]]


def test_the_search_tool_answers_from_vectors_when_no_name_matches(
    embedded: EmbeddingStore, tmp_path: Path,
) -> None:
    assert _search(tmp_path, "take the payment") == (
        "semantic", ["charge_card", "CardReader", "refund_card", "read_config"],
    )


def test_the_search_tool_keeps_to_one_kind_of_vector_hit(
    embedded: EmbeddingStore, tmp_path: Path,
) -> None:
    assert _search(tmp_path, "take the payment", kind="Class") == ("semantic", ["CardReader"])


def test_the_kind_is_checked_before_the_list_is_cut(till: GraphStore, topics: Topics) -> None:
    """Four functions are closer than the one class, and a limit of 1 reads three hits."""
    for number in range(3):
        till.upsert_node(NodeInfo(
            kind="Function", name=f"charge_card_{number}", file_path="till.py", line_start=1,
            line_end=2, language="python",
        ))
    till.commit()
    with EmbeddingStore(till.db_path) as vectors:
        assert embed_all_nodes(till, vectors) == 7

    hits = hybrid_search(till, "take the payment", kind="Class", limit=1)

    assert [hit["name"] for hit in hits] == ["CardReader"]


def test_the_search_tool_joins_name_hits_and_vector_hits(
    embedded: EmbeddingStore, tmp_path: Path,
) -> None:
    mode, names = _search(tmp_path, "refund")

    # Every vector scores 0 for this query, so the name match decides.
    assert (mode, names[0], len(names)) == ("hybrid", "refund_card", 4)


def test_the_search_tool_still_finds_names_when_the_service_fails(
    embedded: EmbeddingStore, topics: Topics, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    topics.failing = True

    assert _search(tmp_path, "refund") == ("fts", ["refund_card"])
    assert "Embedding search failed: Voyage API HTTP 401: key not known" in caplog.messages
