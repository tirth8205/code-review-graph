"""A comment before ``self`` or ``cls`` still names the method's receiver.

Issue #1261. urllib3 writes ``def urlopen(  # type: ignore[override]`` and puts
the parameters on the next lines. Tree-sitter lists that comment first among
the parameters, so ``self`` was not read as the receiver and
``conn = self.connection_from_host(host)`` left ``conn`` with no type, even
with ``connection_from_host`` written ``-> Pool``.
"""

from __future__ import annotations

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools import query_graph

_SOURCE = '''\
class Pool:
    def urlopen(self, url):
        return url


class PoolManager:
    def __init__(  # noqa: D107
        self,
    ):
        self.conn = self.connection_from_host("example.com")

    def connection_from_host(self, host) -> Pool:
        return Pool()

    @classmethod
    def build(cls) -> Pool:
        return Pool()

    def urlopen(  # type: ignore[override]
        self, method, url, **kw
    ):
        conn = self.connection_from_host("example.com")
        return conn.urlopen(url)

    def through_field(self, url):
        return self.conn.urlopen(url)

    @classmethod
    def through_class(  # comment before cls
        cls, url
    ):
        conn = cls.build()
        return conn.urlopen(url)
'''


@pytest.fixture(scope="module")
def pool_urlopen_callers(tmp_path_factory) -> set[str]:
    root = tmp_path_factory.mktemp("comment_before_receiver")
    (root / "models.py").write_text(_SOURCE, encoding="utf-8")
    store = GraphStore(root / ".code-review-graph" / "graph.db")
    try:
        full_build(root, store)
        run_post_processing(store)
    finally:
        store.close()
    found = query_graph(
        pattern="callers_of",
        target=f"{(root / 'models.py').resolve().as_posix()}::Pool.urlopen",
        repo_root=str(root), detail_level="standard", max_results=50,
    )
    assert found["status"] == "ok", found
    return {result["name"] for result in found["results"]}


def test_a_comment_before_self_keeps_the_receiver(pool_urlopen_callers):
    assert "urlopen" in pool_urlopen_callers


def test_a_comment_before_self_keeps_the_field_type(pool_urlopen_callers):
    assert "through_field" in pool_urlopen_callers


def test_a_comment_before_cls_keeps_the_receiver(pool_urlopen_callers):
    assert "through_class" in pool_urlopen_callers
