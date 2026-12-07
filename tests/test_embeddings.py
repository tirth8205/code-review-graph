"""Tests for the embeddings module."""

import json
import os
import random
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest

from code_review_graph.constants import normalize_file_path, release_os_memory
from code_review_graph.embeddings import (
    _MODEL_CACHE,
    LOCAL_DEFAULT_MODEL,
    EmbeddingStore,
    GoogleEmbeddingProvider,
    LocalEmbeddingProvider,
    MiniMaxEmbeddingProvider,
    OpenAIEmbeddingProvider,
    VoyageEmbeddingProvider,
    _cosine_similarity,
    _decode_vector,
    _encode_vector,
    _is_localhost_url,
    _node_to_text,
    clear_model_cache,
    get_provider,
)
from code_review_graph.graph import GraphNode, GraphStore


class TestVectorEncoding:
    def test_roundtrip(self):
        original = [1.0, 2.5, -3.14, 0.0, 100.0]
        blob = _encode_vector(original)
        decoded = _decode_vector(blob)
        assert len(decoded) == len(original)
        for a, b in zip(original, decoded):
            assert abs(a - b) < 1e-5

    def test_empty_vector(self):
        blob = _encode_vector([])
        decoded = _decode_vector(blob)
        assert decoded == []

    def test_blob_size(self):
        vec = [1.0, 2.0, 3.0]
        blob = _encode_vector(vec)
        assert len(blob) == 12  # 3 floats * 4 bytes each


class TestCosineSimilarity:
    def test_identical_vectors(self):
        v = [1.0, 2.0, 3.0]
        assert abs(_cosine_similarity(v, v) - 1.0) < 1e-6

    def test_orthogonal_vectors(self):
        a = [1.0, 0.0]
        b = [0.0, 1.0]
        assert abs(_cosine_similarity(a, b)) < 1e-6

    def test_opposite_vectors(self):
        a = [1.0, 0.0]
        b = [-1.0, 0.0]
        assert abs(_cosine_similarity(a, b) - (-1.0)) < 1e-6

    def test_zero_vector(self):
        a = [0.0, 0.0]
        b = [1.0, 2.0]
        assert _cosine_similarity(a, b) == 0.0

    def test_dimension_mismatch(self):
        a = [1.0, 2.0, 3.0]
        b = [1.0, 2.0]
        assert _cosine_similarity(a, b) == 0.0


class TestNodeToText:
    def _make_node(self, **kwargs):
        defaults = dict(
            id=1,
            kind="Function",
            name="my_func",
            qualified_name="file.py::my_func",
            file_path="file.py",
            line_start=1,
            line_end=10,
            language="python",
            parent_name=None,
            params=None,
            return_type=None,
            is_test=False,
            file_hash=None,
            extra={},
        )
        defaults.update(kwargs)
        return GraphNode(**defaults)

    def test_basic_function(self):
        node = self._make_node()
        text = _node_to_text(node)
        assert "my_func" in text
        assert "function" in text
        assert "python" in text

    def test_method_with_parent(self):
        node = self._make_node(parent_name="MyClass")
        text = _node_to_text(node)
        assert "in MyClass" in text

    def test_with_params_and_return_type(self):
        node = self._make_node(params="(x: int, y: str)", return_type="bool")
        text = _node_to_text(node)
        assert "(x: int, y: str)" in text
        assert "returns bool" in text

    def test_file_node_no_kind(self):
        node = self._make_node(kind="File", name="file.py")
        text = _node_to_text(node)
        # File kind should not add "file" as a kind label
        assert "file.py" in text


class TestEmbeddingStore:
    def _make_node(self, index: int) -> GraphNode:
        return GraphNode(
            id=index,
            kind="Function",
            name=f"func_{index}",
            qualified_name=f"file.py::func_{index}",
            file_path="file.py",
            line_start=index,
            line_end=index + 1,
            language="python",
            parent_name=None,
            params=None,
            return_type=None,
            is_test=False,
            file_hash=None,
            extra={},
        )

    def test_shared_checkout_vector_reads_and_deletes_are_isolated(self, tmp_path, monkeypatch):
        db = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(db))
        monkeypatch.setenv("CRG_VECTOR_CACHE", "1")
        provider = MagicMock()
        provider.name = "test:shared"
        provider.embed.return_value = [[1.0, 0.0]]
        provider.embed_query.return_value = [1.0, 0.0]
        roots = [tmp_path / "left", tmp_path / "right"]
        keys = [self._make_node(i).qualified_name for i in range(2)]
        with patch("code_review_graph.embeddings.get_provider", return_value=provider):
            for i, root in enumerate(roots):
                root.mkdir()
                with GraphStore(db, checkout=root) as graph:
                    with EmbeddingStore(db, graph_store=graph) as vectors:
                        assert vectors.embed_nodes([self._make_node(i)]) == 1
            for root, key in zip(roots, keys):
                with GraphStore(db, checkout=root, read_only=True) as graph:
                    with EmbeddingStore(db, graph_store=graph) as vectors:
                        assert vectors.search("symbol") == [(key, 1.0)]
            with GraphStore(db, checkout=roots[0]) as graph:
                with EmbeddingStore(db, graph_store=graph) as vectors:
                    vectors.remove_node(keys[0])
                    assert vectors.count() == 0
            with GraphStore(db, checkout=roots[1], read_only=True) as graph:
                with EmbeddingStore(db, graph_store=graph) as vectors:
                    assert vectors.search("symbol") == [(keys[1], 1.0)]
        assert list(tmp_path.glob("*.db")) == [db]

    def test_shared_vector_payloads_reuse_one_common_remote(self, tmp_path, monkeypatch):
        db = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(db))
        provider = MagicMock()
        provider.name = "test:direct-peer"
        provider.embed.side_effect = [[[1.0, 0.0]], [[0.0, 1.0]], [[0.0, -1.0]]]
        provider.embed_query.return_value = [1.0, 0.0]
        remotes = (
            (("origin", "git@github.com:one/example.git"),),
            (("upstream", "https://github.com/one/example"),
             ("origin", "https://github.com/two/example")),
            (("origin", "https://github.com/two/example"),),
            (("origin", "https://github.com/unrelated/example"),),
        )
        with patch("code_review_graph.embeddings.get_provider", return_value=provider):
            for index, entries in enumerate(remotes):
                root = tmp_path / f"clone-{index}"
                subprocess.run(["git", "init", "-q", str(root)], check=True)
                for remote, url in entries:
                    subprocess.run(
                        ["git", "-C", str(root), "remote", "add", remote, url], check=True,
                    )
                name = f"module-{index}.py::func_1"
                node = replace(
                    self._make_node(1), qualified_name=name,
                    file_path=str(root / "file.py"),
                )
                with GraphStore(db, checkout=root) as graph, EmbeddingStore(
                    db, graph_store=graph,
                ) as store:
                    assert store.embed_nodes([node]) == 1
                assert provider.embed.call_count == max(1, index)
                with GraphStore(db, checkout=root, read_only=True) as graph, EmbeddingStore(
                    db, graph_store=graph,
                ) as store:
                    assert store.search("symbol") == [(name, 1.0 if index < 2 else 0.0)]

        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM crg_vector_payloads").fetchone() == (3,)

    def test_shared_legacy_vectors_migrate_without_calls_or_losing_symbols(
        self, tmp_path, monkeypatch,
    ):
        db = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(db))
        provider = MagicMock()
        provider.name = "test:legacy"
        provider.embed_query.return_value = [1.0, 0.0]
        with GraphStore(db, checkout=tmp_path) as graph:
            graph._conn.execute(
                "CREATE TABLE embeddings (qualified_name TEXT PRIMARY KEY, vector BLOB, "
                "text_hash TEXT, provider TEXT)"
            )
            graph._conn.executemany("INSERT INTO embeddings VALUES (?, ?, ?, ?)", (
                (name, _encode_vector([1.0, 0.0]), "legacy-hash", provider.name)
                for name in ("left.py::f", "right.py::f")
            ))
            graph._conn.execute("UPDATE _crg_shared SET version=1")
        with patch("code_review_graph.embeddings.get_provider", return_value=provider):
            with GraphStore(db, checkout=tmp_path) as graph, EmbeddingStore(
                db, graph_store=graph,
            ) as store:
                assert set(store.search("f")) == {("left.py::f", 1.0), ("right.py::f", 1.0)}
            provider.embed.assert_not_called()
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT version FROM _crg_shared").fetchone() == (3,)
            assert conn.execute("SELECT COUNT(*) FROM crg_vector_payloads").fetchone() == (1,)
            assert conn.execute("SELECT COUNT(*) FROM crg_vector_scopes").fetchone() == (0,)

    def test_prune_previews_expired_vectors_and_keeps_active_links(self, tmp_path, monkeypatch):
        from code_review_graph.prune import prune

        db = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(db))
        monkeypatch.setenv("CRG_RETENTION_DAYS", "7")
        monkeypatch.setenv("CRG_RETENTION_PERCENT", "100")
        monkeypatch.setenv("CRG_RETENTION_MAX_MIB", "1")
        provider = MagicMock()
        provider.name = "test:prune"
        provider.embed.return_value = [[1.0, 0.0], [0.0, 1.0]]
        provider.embed_query.return_value = [1.0, 0.0]
        deleted, kept = (self._make_node(index) for index in range(2))
        with patch("code_review_graph.embeddings.get_provider", return_value=provider):
            with GraphStore(db, checkout=tmp_path) as graph, EmbeddingStore(
                db, graph_store=graph,
            ) as store:
                assert store.embed_nodes([deleted, kept]) == 2
                store.remove_node(deleted.qualified_name)
            monkeypatch.setenv("CRG_RETENTION_DAYS", "invalid")
            with pytest.raises(ValueError, match="CRG_RETENTION_DAYS"):
                prune(apply=True)
            monkeypatch.setenv("CRG_RETENTION_DAYS", "7")
            assert "orphan vectors -0" in prune().summary()
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE crg_vector_payloads SET orphaned_at=0 WHERE link_count=0")
            assert "orphan vectors -1" in prune().summary()
            with sqlite3.connect(db) as conn:
                assert conn.execute("SELECT COUNT(*) FROM crg_vector_payloads").fetchone() == (2,)
            assert "orphan vectors -1 (8 bytes)" in prune(apply=True, compact=True).summary()
            with GraphStore(db, checkout=tmp_path, read_only=True) as graph, EmbeddingStore(
                db, graph_store=graph,
            ) as store:
                assert store.search("query") == [(kept.qualified_name, 0.0)]

    def test_store_initializes(self, tmp_path):
        db = tmp_path / "embeddings.db"
        with patch("code_review_graph.embeddings.get_provider", return_value=None):
            store = EmbeddingStore(db)
            assert store.count() == 0
            store.close()

    def test_count_empty(self, tmp_path):
        db = tmp_path / "embeddings.db"
        with patch("code_review_graph.embeddings.get_provider", return_value=None):
            store = EmbeddingStore(db)
            assert store.count() == 0
            store.close()

    def test_embed_nodes_returns_zero_when_unavailable(self, tmp_path):
        db = tmp_path / "embeddings.db"
        with patch("code_review_graph.embeddings.get_provider", return_value=None):
            store = EmbeddingStore(db)
            result = store.embed_nodes([])
            assert result == 0
            store.close()

    def test_search_returns_empty_when_unavailable(self, tmp_path):
        db = tmp_path / "embeddings.db"
        with patch("code_review_graph.embeddings.get_provider", return_value=None):
            store = EmbeddingStore(db)
            results = store.search("query")
            assert results == []
            store.close()

    def test_remove_node(self, tmp_path):
        db = tmp_path / "embeddings.db"
        with patch("code_review_graph.embeddings.get_provider", return_value=None):
            store = EmbeddingStore(db)
            # Should not raise even if node doesn't exist
            store.remove_node("nonexistent::func")
            assert store.count() == 0
            store.close()

    def test_embed_nodes_commits_each_batch(self, tmp_path):
        db = tmp_path / "embeddings.db"

        class Provider:
            name = "test:provider"

            def __init__(self):
                self.calls = []

            def embed(self, texts):
                self.calls.append(list(texts))
                return [[float(len(self.calls)), 0.0] for _ in texts]

            def embed_query(self, text):
                return [0.0, 0.0]

            @property
            def dimension(self):
                return 2

        provider = Provider()
        nodes = [self._make_node(i) for i in range(5)]

        with patch("code_review_graph.embeddings.get_provider", return_value=provider):
            store = EmbeddingStore(db)
            embedded = store.embed_nodes(nodes, batch_size=2)
            assert embedded == 5
            assert [len(call) for call in provider.calls] == [2, 2, 1]
            assert store.count() == 5
            store.close()

    def test_same_document_reuses_vector_for_new_symbols_and_after_reopen(self, tmp_path):
        db = tmp_path / "embeddings.db"
        provider = MagicMock(name="provider")
        provider.name = "test:document"
        provider.embed.return_value = [[1.0, 0.0]]
        provider.embed_query.return_value = [1.0, 0.0]
        original = self._make_node(1)
        equivalent = replace(original, id=2, file_path="other.py",
                             qualified_name="other.py::func_1")
        moved = replace(original, id=3, file_path="moved.py",
                        qualified_name="moved.py::func_1")
        with patch("code_review_graph.embeddings.get_provider", return_value=provider):
            with EmbeddingStore(db) as store:
                assert store.embed_nodes([original, equivalent]) == 2
            provider.embed.assert_called_once_with([_node_to_text(original)])
            with EmbeddingStore(db) as reopened:
                assert reopened.embed_nodes([moved]) == 1
                assert set(reopened.search("test")) == {
                    (node.qualified_name, 1.0) for node in (original, equivalent, moved)
                }
            provider.embed.assert_called_once()

    def test_embed_nodes_preserves_completed_batches_on_later_failure(self, tmp_path):
        db = tmp_path / "embeddings.db"

        class Provider:
            name = "test:provider"

            def __init__(self):
                self.calls = 0

            def embed(self, texts):
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("rate limited")
                return [[1.0, 0.0] for _ in texts]

            def embed_query(self, text):
                return [0.0, 0.0]

            @property
            def dimension(self):
                return 2

        provider = Provider()
        nodes = [self._make_node(i) for i in range(5)]

        with patch("code_review_graph.embeddings.get_provider", return_value=provider):
            store = EmbeddingStore(db)
            with pytest.raises(RuntimeError, match="rate limited"):
                store.embed_nodes(nodes, batch_size=2)
            assert store.count() == 2
            store.close()


class TestEmbeddingStoreSearch:
    """``search`` scores with numpy when it can, and ranks like the Python loop."""

    PROVIDER = "test:provider"

    @pytest.fixture(autouse=True)
    def _vector_cache_env(self, monkeypatch):
        # The uncached path, even when the developer exports the variable.
        monkeypatch.delenv("CRG_VECTOR_CACHE", raising=False)

    class _Provider:
        name = "test:provider"

        def __init__(self, query_vec):
            self.query_vec = query_vec

        def embed(self, texts):
            raise AssertionError("search must not embed stored vectors")

        def embed_query(self, text):
            return list(self.query_vec)

        @property
        def dimension(self):
            return len(self.query_vec)

    def _store(self, tmp_path, query_vec, name="embeddings.db"):
        provider = self._Provider(query_vec)
        with patch("code_review_graph.embeddings.get_provider", return_value=provider):
            return EmbeddingStore(tmp_path / name)

    @staticmethod
    def _insert(store, name, vec, provider=PROVIDER):
        store._conn.execute(
            "INSERT INTO embeddings (qualified_name, vector, text_hash, provider) "
            "VALUES (?, ?, ?, ?)",
            (name, _encode_vector(vec), "hash", provider),
        )

    def test_matches_the_python_loop(self, tmp_path):
        pytest.importorskip("numpy")
        rng = random.Random(7)
        query = [rng.uniform(-1.0, 1.0) for _ in range(24)]
        store = self._store(tmp_path, query)
        try:
            # 1234 rows cross the 500-row chunk boundary twice.
            for i in range(1234):
                vec = [rng.uniform(-1.0, 1.0) for _ in range(24)]
                self._insert(store, f"file.py::func_{i}", vec)

            expected = store._search_pure_python(query, self.PROVIDER, 1234)
            results = store.search("query", limit=1234)

            assert [name for name, _ in results] == [name for name, _ in expected]
            for (_, score), (_, want) in zip(results, expected):
                assert score == pytest.approx(want, abs=1e-12)
        finally:
            store.close()

    def test_zero_norm_and_other_dimensions_score_zero_in_read_order(self, tmp_path):
        pytest.importorskip("numpy")
        store = self._store(tmp_path, [1.0, 0.0, 0.0])
        try:
            self._insert(store, "zero_norm", [0.0, 0.0, 0.0])
            self._insert(store, "two_dims", [1.0, 0.0])
            self._insert(store, "orthogonal", [0.0, 1.0, 0.0])
            self._insert(store, "aligned", [2.0, 0.0, 0.0])
            self._insert(store, "other_provider", [1.0, 0.0, 0.0], provider="other:x")

            results = store.search("query", limit=10)

            assert results == [
                ("aligned", 1.0),
                ("zero_norm", 0.0),
                ("two_dims", 0.0),
                ("orthogonal", 0.0),
            ]
            assert results == store._search_pure_python([1.0, 0.0, 0.0], self.PROVIDER, 10)
        finally:
            store.close()

    def test_zero_query_scores_every_row_zero_and_limit_applies(self, tmp_path):
        pytest.importorskip("numpy")
        store = self._store(tmp_path, [0.0, 0.0])
        try:
            for name in ("a", "b", "c"):
                self._insert(store, name, [1.0, 2.0])

            assert store.search("query", limit=2) == [("a", 0.0), ("b", 0.0)]
            assert store.search("query", limit=0) == []
        finally:
            store.close()

    def test_empty_index_returns_nothing(self, tmp_path):
        store = self._store(tmp_path, [1.0, 0.0])
        try:
            assert store.search("query") == []
        finally:
            store.close()

    def test_falls_back_to_the_python_loop_without_numpy(self, tmp_path):
        store = self._store(tmp_path, [1.0, 0.0])
        try:
            self._insert(store, "a", [0.0, 1.0])
            self._insert(store, "b", [1.0, 1.0])

            with patch.dict(sys.modules, {"numpy": None}), patch.object(
                store, "_search_pure_python", wraps=store._search_pure_python,
            ) as loop:
                results = store.search("query", limit=5)

            loop.assert_called_once_with([1.0, 0.0], self.PROVIDER, 5)
            assert [name for name, _ in results] == ["b", "a"]
            assert results[0][1] == pytest.approx(2 ** -0.5)
            assert results[1][1] == 0.0
        finally:
            store.close()


class TestEmbeddingStoreVectorCache(TestEmbeddingStoreSearch):
    """``CRG_VECTOR_CACHE=1``: every search test above, plus the cache's own.

    The inherited tests run with the cache on, so they pin that it ranks
    exactly like the uncached path and the Python loop.
    """

    @pytest.fixture(autouse=True)
    def _vector_cache_env(self, monkeypatch):
        monkeypatch.setenv("CRG_VECTOR_CACHE", "1")
        EmbeddingStore.clear_vector_cache()
        yield
        # Also closes the watcher connections, which on Windows would keep
        # tmp_path's databases from being deleted.
        EmbeddingStore.clear_vector_cache()

    @staticmethod
    def _entry():
        (entry,) = EmbeddingStore._vector_cache.values()
        return entry

    def test_off_without_the_variable(self, tmp_path, monkeypatch):
        pytest.importorskip("numpy")
        monkeypatch.delenv("CRG_VECTOR_CACHE")
        store = self._store(tmp_path, [1.0, 0.0])
        try:
            self._insert(store, "a", [1.0, 0.0])
            assert [name for name, _ in store.search("query")] == ["a"]
            assert EmbeddingStore._vector_cache == {}
            assert EmbeddingStore._vector_cache_watchers == {}
        finally:
            store.close()

    def test_a_second_store_reuses_the_decoded_vectors(self, tmp_path):
        pytest.importorskip("numpy")
        first = self._store(tmp_path, [1.0, 0.0])
        try:
            self._insert(first, "a", [1.0, 0.0])
            first.search("query")
            entry = self._entry()
        finally:
            first.close()

        second = self._store(tmp_path, [1.0, 0.0])
        try:
            assert second.search("query") == [("a", 1.0)]
            assert self._entry() is entry
        finally:
            second.close()

    def test_a_commit_from_another_connection_refreshes_the_cache(self, tmp_path):
        pytest.importorskip("numpy")
        store = self._store(tmp_path, [1.0, 0.0])
        try:
            self._insert(store, "a", [0.0, 1.0])
            assert [name for name, _ in store.search("query")] == ["a"]

            other = sqlite3.connect(tmp_path / "embeddings.db")
            other.execute(
                "INSERT INTO embeddings VALUES ('b', ?, 'hash', ?)",
                (_encode_vector([1.0, 0.0]), self.PROVIDER),
            )
            other.commit()
            other.close()

            assert [name for name, _ in store.search("query")] == ["b", "a"]
        finally:
            store.close()

    def test_uncommitted_rows_bypass_the_cache(self, tmp_path):
        pytest.importorskip("numpy")
        store = self._store(tmp_path, [1.0, 0.0])
        try:
            self._insert(store, "a", [0.0, 1.0])
            store.search("query")
            entry = self._entry()

            store._conn.execute("BEGIN")
            self._insert(store, "b", [1.0, 0.0])
            assert [name for name, _ in store.search("query")] == ["b", "a"]
            store._conn.execute("ROLLBACK")

            assert [name for name, _ in store.search("query")] == ["a"]
            assert self._entry() is entry
        finally:
            store.close()

    def test_evicting_a_database_closes_its_watcher(self, tmp_path, monkeypatch):
        pytest.importorskip("numpy")
        monkeypatch.setattr(EmbeddingStore, "_VECTOR_CACHE_MAX_ENTRIES", 1)
        one = self._store(tmp_path, [1.0, 0.0], name="one.db")
        two = self._store(tmp_path, [1.0, 0.0], name="two.db")
        try:
            self._insert(one, "a", [1.0, 0.0])
            self._insert(two, "b", [1.0, 0.0])
            one.search("query")
            (watcher,) = [conn for _, conn in EmbeddingStore._vector_cache_watchers.values()]

            two.search("query")

            assert len(EmbeddingStore._vector_cache) == 1
            assert list(EmbeddingStore._vector_cache_watchers) == [
                os.path.normcase(os.path.realpath(tmp_path / "two.db")),
            ]
            with pytest.raises(sqlite3.ProgrammingError):
                watcher.execute("SELECT 1")
        finally:
            one.close()
            two.close()

    def test_a_new_file_identity_gets_a_fresh_watcher(self, tmp_path):
        # Stands in for graph.db being replaced, say restored from a backup.
        # Windows refuses the real replacement while the watcher holds the
        # file open, so the new inode is simulated.
        pytest.importorskip("numpy")
        store = self._store(tmp_path, [1.0, 0.0])
        try:
            self._insert(store, "a", [1.0, 0.0])
            store.search("query")
            entry = self._entry()
            ((old_id, old_watcher),) = EmbeddingStore._vector_cache_watchers.values()

            real_stat = os.stat

            def replaced(path, *args, **kwargs):
                st = real_stat(path, *args, **kwargs)
                return os.stat_result((st.st_mode, st.st_ino + 1) + tuple(st)[2:])

            # A store opened on the new file. The open one still holds the old
            # file, so it must not fill the cache.
            with patch.object(os, "stat", replaced):
                replacement = self._store(tmp_path, [1.0, 0.0])
                try:
                    assert replacement.search("query") == [("a", 1.0)]
                finally:
                    replacement.close()

            ((new_id, new_watcher),) = EmbeddingStore._vector_cache_watchers.values()
            assert new_id != old_id
            assert new_watcher is not old_watcher
            with pytest.raises(sqlite3.ProgrammingError):
                old_watcher.execute("SELECT 1")
            assert self._entry() is not entry
        finally:
            store.close()

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Windows refuses to replace a file the watcher holds open",
    )
    def test_a_store_on_a_replaced_file_does_not_cache_its_old_rows(self, tmp_path):
        pytest.importorskip("numpy")
        old = self._store(tmp_path, [1.0, 0.0])
        new = None
        try:
            self._insert(old, "old_node", [1.0, 0.0])
            old.search("query")

            replacement = self._store(tmp_path, [1.0, 0.0], name="replacement.db")
            self._insert(replacement, "new_node", [1.0, 0.0])
            replacement.close()
            os.replace(tmp_path / "replacement.db", tmp_path / "embeddings.db")

            # The open store reads the old file, and that is all it may do.
            assert [name for name, _ in old.search("query")] == ["old_node"]

            new = self._store(tmp_path, [1.0, 0.0])
            assert [name for name, _ in new.search("query")] == ["new_node"]
            assert [name for name, _ in old.search("query")] == ["old_node"]
            assert [name for name, _ in new.search("query")] == ["new_node"]
        finally:
            old.close()
            if new is not None:
                new.close()

    def test_clear_vector_cache_closes_the_watchers(self, tmp_path):
        pytest.importorskip("numpy")
        store = self._store(tmp_path, [1.0, 0.0])
        try:
            self._insert(store, "a", [1.0, 0.0])
            store.search("query")
            (watcher,) = [conn for _, conn in EmbeddingStore._vector_cache_watchers.values()]

            EmbeddingStore.clear_vector_cache()

            assert EmbeddingStore._vector_cache == {}
            assert EmbeddingStore._vector_cache_watchers == {}
            with pytest.raises(sqlite3.ProgrammingError):
                watcher.execute("SELECT 1")
        finally:
            store.close()


class TestLocalEmbeddingProviderModelName:
    """Tests for configurable model name on LocalEmbeddingProvider."""

    def test_dimension_uses_current_sentence_transformers_api(self):
        class CurrentModel:
            def get_embedding_dimension(self):
                return 384

        provider = LocalEmbeddingProvider(model_name="offline/current")
        provider._model = CurrentModel()

        assert provider.dimension == 384

    def test_dimension_supports_sentence_transformers_3(self):
        class LegacyModel:
            def get_sentence_embedding_dimension(self):
                return 768

        provider = LocalEmbeddingProvider(model_name="offline/legacy")
        provider._model = LegacyModel()

        assert provider.dimension == 768

    def test_default_model_name(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CRG_EMBEDDING_MODEL", None)
            provider = LocalEmbeddingProvider()
            assert provider._model_name == LOCAL_DEFAULT_MODEL
            assert provider.name == f"local:{LOCAL_DEFAULT_MODEL}"

    def test_explicit_model_name(self):
        with patch.dict(os.environ, {"CRG_EMBEDDING_MODEL": "should-be-ignored"}):
            provider = LocalEmbeddingProvider(model_name="custom/model")
            assert provider._model_name == "custom/model"
            assert provider.name == "local:custom/model"

    def test_env_var_fallback(self):
        with patch.dict(os.environ, {"CRG_EMBEDDING_MODEL": "BAAI/bge-small-en-v1.5"}):
            provider = LocalEmbeddingProvider()
            assert provider._model_name == "BAAI/bge-small-en-v1.5"
            assert provider.name == "local:BAAI/bge-small-en-v1.5"


class TestGoogleEmbeddingProviderRetryLogging:
    def test_retryable_error_logs_attempt_fraction_then_succeeds(self, caplog):
        fn = MagicMock(side_effect=[RuntimeError("429 rate limited"), [1.0]])

        with patch("code_review_graph.embeddings.time.sleep") as sleep:
            result = GoogleEmbeddingProvider._call_with_retry(fn)

        assert result == [1.0]
        assert fn.call_count == 2
        sleep.assert_called_once_with(1)
        assert "Gemini API retry 1/3 in 1s (RuntimeError)" in caplog.text

    def test_non_retryable_error_logs_once_without_sleeping(self, caplog):
        caplog.set_level("DEBUG")
        fn = MagicMock(side_effect=ValueError("400 invalid request"))

        with (
            patch("code_review_graph.embeddings.time.sleep") as sleep,
            pytest.raises(ValueError, match="400 invalid request"),
        ):
            GoogleEmbeddingProvider._call_with_retry(fn)

        fn.assert_called_once_with()
        sleep.assert_not_called()
        assert "Non-retryable Gemini API error: ValueError" in caplog.text

    def test_exhausted_retries_log_each_attempt_and_final_error(self, caplog):
        fn = MagicMock(side_effect=RuntimeError("503 unavailable"))

        with (
            patch("code_review_graph.embeddings.time.sleep") as sleep,
            pytest.raises(RuntimeError, match="503 unavailable"),
        ):
            GoogleEmbeddingProvider._call_with_retry(fn)

        assert fn.call_count == 3
        assert [call.args for call in sleep.call_args_list] == [(1,), (2,)]
        assert "Gemini API retry 1/3 in 1s (RuntimeError)" in caplog.text
        assert "Gemini API retry 2/3 in 2s (RuntimeError)" in caplog.text
        assert "Gemini API request failed after 3 requests" in caplog.text


class TestGetProviderValidation:
    """Unknown provider names must raise instead of silently using local."""

    @pytest.mark.parametrize("name", ["opnai", "cohere", "moonbase", "MoOnBase"])
    def test_unknown_provider_raises(self, name):
        with pytest.raises(ValueError, match="Unknown embedding provider"):
            get_provider(name)

    def test_unknown_provider_message_lists_valid_names(self):
        with pytest.raises(ValueError) as exc_info:
            get_provider("moonbase")
        msg = str(exc_info.value)
        assert "moonbase" in msg
        assert "Valid: local, openai, google, minimax, voyage" in msg

    def test_case_and_whitespace_normalized_for_openai(self):
        """'  OPENAI ' must route to the openai branch (and fail on its
        missing env vars), not fall through to the local default."""
        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(ValueError, match="Missing required environment"):
                get_provider("  OPENAI ")

    def test_case_normalized_for_minimax(self):
        with patch.dict(
            os.environ,
            {
                "MINIMAX_API_KEY": "fake",
                "CRG_ACCEPT_CLOUD_EMBEDDINGS": "1",
            },
            clear=False,
        ):
            with patch(
                "code_review_graph.embeddings.MiniMaxEmbeddingProvider",
            ) as mock_cls:
                mock_cls.return_value = MagicMock()
                provider = get_provider("MiniMax")
        assert provider is mock_cls.return_value

    @patch("code_review_graph.embeddings.LocalEmbeddingProvider")
    @patch("code_review_graph.embeddings._check_available", return_value=True)
    def test_local_case_and_whitespace_normalized(self, _mock_available, mock_cls):
        mock_cls.return_value = MagicMock()
        assert get_provider(" Local ") is mock_cls.return_value

    @patch("code_review_graph.embeddings.LocalEmbeddingProvider")
    @patch("code_review_graph.embeddings._check_available", return_value=True)
    def test_none_and_empty_default_to_local(self, _mock_available, mock_cls):
        mock_cls.return_value = MagicMock()
        assert get_provider(None) is mock_cls.return_value
        assert get_provider("") is mock_cls.return_value
        assert get_provider("   ") is mock_cls.return_value

    @patch("code_review_graph.embeddings.OpenAIEmbeddingProvider")
    def test_none_defaults_to_openai_when_env_configured(self, mock_cls):
        """When provider is omitted but OpenAI env vars are set, default to
        the OpenAI-compatible provider instead of local (#551)."""
        mock_cls.return_value = MagicMock()
        env = {
            "CRG_OPENAI_API_KEY": "fake-key",
            "CRG_OPENAI_BASE_URL": "http://localhost:11434/v1",
            "CRG_OPENAI_MODEL": "nomic-embed-text",
            "CRG_ACCEPT_CLOUD_EMBEDDINGS": "1",
        }
        with patch.dict(os.environ, env, clear=False):
            provider = get_provider(None)
        assert provider is mock_cls.return_value
        mock_cls.assert_called_once_with(
            api_key="fake-key",
            base_url="http://localhost:11434/v1",
            model="nomic-embed-text",
            dimension=None,
            batch_size=None,
            query_prefix="",
            document_prefix="",
        )

    @patch("code_review_graph.embeddings.OpenAIEmbeddingProvider")
    @patch("code_review_graph.embeddings.LocalEmbeddingProvider")
    @patch("code_review_graph.embeddings._check_available", return_value=True)
    def test_explicit_blank_stays_local_when_openai_env_configured(
        self,
        _mock_available,
        local_cls,
        openai_cls,
    ):
        """Only an omitted provider should use the configured OpenAI default."""
        local_cls.return_value = MagicMock()
        env = {
            "CRG_OPENAI_API_KEY": "fake-key",
            "CRG_OPENAI_BASE_URL": "http://localhost:11434/v1",
            "CRG_OPENAI_MODEL": "nomic-embed-text",
        }
        with patch.dict(os.environ, env, clear=True):
            assert get_provider("") is local_cls.return_value
            assert get_provider("   ") is local_cls.return_value
        openai_cls.assert_not_called()


class TestGetProviderModel:
    """Tests for model parameter in get_provider()."""

    @patch("code_review_graph.embeddings.LocalEmbeddingProvider")
    @patch("code_review_graph.embeddings._check_available", return_value=True)
    def test_local_passes_model(self, _mock_available, mock_cls):
        mock_cls.return_value = MagicMock()
        get_provider(provider=None, model="custom/model")
        mock_cls.assert_called_once_with(model_name="custom/model")

    @patch("code_review_graph.embeddings.LocalEmbeddingProvider")
    @patch("code_review_graph.embeddings._check_available", return_value=True)
    def test_local_default_passes_none(self, _mock_available, mock_cls):
        mock_cls.return_value = MagicMock()
        get_provider(provider=None, model=None)
        mock_cls.assert_called_once_with(model_name=None)

    @patch("code_review_graph.embeddings._check_available", return_value=False)
    def test_local_unavailable_returns_none(self, _mock_available):
        assert get_provider("local") is None

    @patch("code_review_graph.embeddings._check_available", return_value=False)
    def test_embedding_store_unavailable_without_local_dependency(
        self,
        _mock_available,
        tmp_path,
    ):
        db = tmp_path / "embeddings.db"
        store = EmbeddingStore(db, provider="local")
        try:
            assert store.available is False
        finally:
            store.close()


class TestCloudProviderWarning:
    """Tests for the stderr warning before cloud provider use (#174)."""

    def test_minimax_triggers_stderr_warning(self, capsys):
        """Using the MiniMax provider should print a warning to stderr
        unless CRG_ACCEPT_CLOUD_EMBEDDINGS=1 is set."""
        with patch.dict(os.environ, {"MINIMAX_API_KEY": "fake"}, clear=False):
            os.environ.pop("CRG_ACCEPT_CLOUD_EMBEDDINGS", None)
            with patch(
                "code_review_graph.embeddings.MiniMaxEmbeddingProvider",
            ) as mock_cls:
                mock_cls.return_value = MagicMock()
                get_provider(provider="minimax")
        captured = capsys.readouterr()
        assert "minimax" in captured.err.lower()
        assert "cloud" in captured.err.lower()
        assert "sent to an external API" in captured.err
        # Should NOT have written to stdout (would corrupt MCP stdio).
        assert captured.out == ""

    def test_google_triggers_stderr_warning(self, capsys):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "fake"}, clear=False):
            os.environ.pop("CRG_ACCEPT_CLOUD_EMBEDDINGS", None)
            with patch(
                "code_review_graph.embeddings.GoogleEmbeddingProvider",
            ) as mock_cls:
                mock_cls.return_value = MagicMock()
                get_provider(provider="google")
        captured = capsys.readouterr()
        assert "google" in captured.err.lower()
        assert captured.out == ""

    def test_accept_env_var_suppresses_warning(self, capsys):
        """Setting CRG_ACCEPT_CLOUD_EMBEDDINGS=1 silences the warning."""
        with patch.dict(
            os.environ,
            {
                "MINIMAX_API_KEY": "fake",
                "CRG_ACCEPT_CLOUD_EMBEDDINGS": "1",
            },
            clear=False,
        ):
            with patch(
                "code_review_graph.embeddings.MiniMaxEmbeddingProvider",
            ) as mock_cls:
                mock_cls.return_value = MagicMock()
                get_provider(provider="minimax")
        captured = capsys.readouterr()
        assert captured.err == ""
        assert captured.out == ""

    def test_local_provider_never_warns(self, capsys):
        """Local (offline) provider must not trigger the cloud warning."""
        with patch(
            "code_review_graph.embeddings.LocalEmbeddingProvider",
        ) as mock_cls:
            with patch("code_review_graph.embeddings._check_available", return_value=True):
                mock_cls.return_value = MagicMock()
                get_provider(provider=None)
        captured = capsys.readouterr()
        assert "cloud" not in captured.err.lower()


class TestEmbeddingStoreModelPassthrough:
    """Tests that EmbeddingStore passes model to get_provider."""

    def test_model_forwarded_to_get_provider(self, tmp_path):
        db = tmp_path / "embeddings.db"
        with patch("code_review_graph.embeddings.get_provider", return_value=None) as mock_gp:
            EmbeddingStore(db, model="custom/model").close()
            mock_gp.assert_called_once_with(None, model="custom/model")

    def test_provider_and_model_forwarded(self, tmp_path):
        db = tmp_path / "embeddings.db"
        with patch("code_review_graph.embeddings.get_provider", return_value=None) as mock_gp:
            EmbeddingStore(db, provider="local", model="custom/model").close()
            mock_gp.assert_called_once_with("local", model="custom/model")


class TestMiniMaxEmbeddingProvider:
    """Unit tests for MiniMaxEmbeddingProvider."""

    def test_name(self):
        provider = MiniMaxEmbeddingProvider(api_key="test-key")
        assert provider.name == "minimax:embo-01"

    def test_dimension(self):
        provider = MiniMaxEmbeddingProvider(api_key="test-key")
        assert provider.dimension == 1536

    def test_embed_calls_api_with_db_type(self):
        provider = MiniMaxEmbeddingProvider(api_key="test-key")
        mock_vectors = [[0.1] * 1536, [0.2] * 1536]
        mock_response = json.dumps(
            {
                "vectors": mock_vectors,
                "total_tokens": 10,
                "base_resp": {"status_code": 0, "status_msg": "success"},
            }
        ).encode("utf-8")

        mock_resp_obj = MagicMock()
        mock_resp_obj.read.return_value = mock_response
        mock_resp_obj.__enter__ = MagicMock(return_value=mock_resp_obj)
        mock_resp_obj.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp_obj) as mock_urlopen:
            result = provider.embed(["hello", "world"])

        assert len(result) == 2
        assert len(result[0]) == 1536
        call_args = mock_urlopen.call_args
        req = call_args[0][0]
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["type"] == "db"
        assert payload["model"] == "embo-01"

    def test_embed_query_calls_api_with_query_type(self):
        provider = MiniMaxEmbeddingProvider(api_key="test-key")
        mock_vectors = [[0.5] * 1536]
        mock_response = json.dumps(
            {
                "vectors": mock_vectors,
                "total_tokens": 5,
                "base_resp": {"status_code": 0, "status_msg": "success"},
            }
        ).encode("utf-8")

        mock_resp_obj = MagicMock()
        mock_resp_obj.read.return_value = mock_response
        mock_resp_obj.__enter__ = MagicMock(return_value=mock_resp_obj)
        mock_resp_obj.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp_obj) as mock_urlopen:
            result = provider.embed_query("search term")

        assert len(result) == 1536
        call_args = mock_urlopen.call_args
        req = call_args[0][0]
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["type"] == "query"

    def test_embed_api_error_raises(self):
        provider = MiniMaxEmbeddingProvider(api_key="test-key")
        mock_response = json.dumps(
            {
                "vectors": [],
                "base_resp": {"status_code": 1001, "status_msg": "invalid api key"},
            }
        ).encode("utf-8")

        mock_resp_obj = MagicMock()
        mock_resp_obj.read.return_value = mock_response
        mock_resp_obj.__enter__ = MagicMock(return_value=mock_resp_obj)
        mock_resp_obj.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp_obj):
            with pytest.raises(RuntimeError, match="invalid api key"):
                provider.embed_query("test")

    def test_embed_sends_user_agent_header(self):
        # urllib's default UA ("Python-urllib/X.Y") is rejected by some
        # Cloudflare-fronted gateways with HTTP 403 / error 1010. CRG must
        # send an explicit User-Agent so requests get through.
        provider = MiniMaxEmbeddingProvider(api_key="test-key")
        mock_response = json.dumps(
            {
                "vectors": [[0.1] * 1536],
                "total_tokens": 1,
                "base_resp": {"status_code": 0, "status_msg": "success"},
            }
        ).encode("utf-8")

        mock_resp_obj = MagicMock()
        mock_resp_obj.read.return_value = mock_response
        mock_resp_obj.__enter__ = MagicMock(return_value=mock_resp_obj)
        mock_resp_obj.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp_obj) as mock_urlopen:
            provider.embed_query("hello")

        req = mock_urlopen.call_args[0][0]
        ua = req.headers.get("User-agent", "")
        assert ua.startswith("code-review-graph/")
        assert "github.com/tirth8205/code-review-graph" in ua


class TestGetProviderMiniMax:
    """Tests for get_provider() with MiniMax."""

    def test_get_provider_minimax_with_key(self):
        with patch.dict("os.environ", {"MINIMAX_API_KEY": "test-key"}):
            provider = get_provider("minimax")
        assert isinstance(provider, MiniMaxEmbeddingProvider)
        assert provider.name == "minimax:embo-01"

    def test_get_provider_minimax_without_key_raises(self):
        with patch.dict("os.environ", {}, clear=True):
            with pytest.raises(ValueError, match="MINIMAX_API_KEY"):
                get_provider("minimax")


def _make_voyage_response(vectors: list[list[float]]) -> MagicMock:
    body = json.dumps(
        {
            "data": [{"embedding": v, "index": i} for i, v in enumerate(vectors)],
            "model": "voyage-code-3",
            "object": "list",
            "usage": {"total_tokens": 5},
        }
    ).encode("utf-8")
    mock = MagicMock()
    mock.read.return_value = body
    mock.__enter__ = MagicMock(return_value=mock)
    mock.__exit__ = MagicMock(return_value=False)
    return mock


class TestVoyageEmbeddingProvider:
    """Unit tests for VoyageEmbeddingProvider."""

    def test_name_includes_model_dimension_dtype_and_endpoint(self):
        provider = VoyageEmbeddingProvider(
            api_key="k",
            base_url="https://api.voyageai.com/v1/",
            model="voyage-code-3",
            output_dimension=1024,
            output_dtype="float",
        )

        assert provider.name == "voyage:voyage-code-3:dim1024:float@https://api.voyageai.com/v1"

    def test_default_dimension_before_call(self):
        provider = VoyageEmbeddingProvider(api_key="k")
        assert provider.dimension == 1024

    def test_embed_calls_api_with_document_input_type(self):
        provider = VoyageEmbeddingProvider(api_key="secret-key")
        with patch(
            "urllib.request.urlopen",
            return_value=_make_voyage_response([[0.1] * 1024, [0.2] * 1024]),
        ) as mock_urlopen:
            result = provider.embed(["hello", "world"])

        assert len(result) == 2
        assert len(result[0]) == 1024

        req = mock_urlopen.call_args[0][0]
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["model"] == "voyage-code-3"
        assert payload["input"] == ["hello", "world"]
        assert payload["input_type"] == "document"
        assert payload["output_dimension"] == 1024
        assert payload["output_dtype"] == "float"
        assert req.headers["Authorization"] == "Bearer secret-key"
        assert req.full_url == "https://api.voyageai.com/v1/embeddings"

    def test_embed_query_calls_api_with_query_input_type(self):
        provider = VoyageEmbeddingProvider(api_key="k")
        with patch(
            "urllib.request.urlopen",
            return_value=_make_voyage_response([[0.5] * 1024]),
        ) as mock_urlopen:
            result = provider.embed_query("search term")

        assert len(result) == 1024
        payload = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        assert payload["input_type"] == "query"

    def test_custom_output_dimension_and_dtype_forwarded(self):
        provider = VoyageEmbeddingProvider(
            api_key="k",
            model="voyage-code-3",
            output_dimension=512,
            output_dtype="float",
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_make_voyage_response([[0.1] * 512]),
        ) as mock_urlopen:
            provider.embed_query("x")

        payload = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        assert payload["output_dimension"] == 512
        assert provider.dimension == 512

    def test_response_without_index_field_falls_back_to_server_order(self):
        provider = VoyageEmbeddingProvider(api_key="k")
        body = json.dumps(
            {
                "data": [
                    {"embedding": [1.0]},
                    {"embedding": [2.0]},
                ],
            }
        ).encode("utf-8")
        mock = MagicMock()
        mock.read.return_value = body
        mock.__enter__ = MagicMock(return_value=mock)
        mock.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock):
            assert provider.embed(["a", "b"]) == [[1.0], [2.0]]

    def test_response_length_mismatch_raises(self):
        provider = VoyageEmbeddingProvider(api_key="k")
        with patch(
            "urllib.request.urlopen",
            return_value=_make_voyage_response([[0.1]]),
        ):
            with pytest.raises(RuntimeError, match="refusing to misalign"):
                provider.embed(["a", "b"])

    def test_min_interval_paces_batched_requests(self):
        provider = VoyageEmbeddingProvider(
            api_key="k",
            batch_size=1,
            min_interval_sec=2.0,
        )
        with (
            patch(
                "urllib.request.urlopen",
                side_effect=[
                    _make_voyage_response([[0.1] * 1024]),
                    _make_voyage_response([[0.2] * 1024]),
                ],
            ),
            patch(
                "code_review_graph.embeddings.time.monotonic",
                side_effect=[100.0, 101.0, 103.0],
            ),
            patch("code_review_graph.embeddings.time.sleep") as sleep,
        ):
            result = provider.embed(["hello", "world"])

        assert len(result) == 2
        sleep.assert_called_once_with(1.0)


class TestGetProviderVoyage:
    """Tests for get_provider() with Voyage."""

    def test_get_provider_voyage_with_key(self):
        env = {
            "VOYAGE_API_KEY": "test-key",
            "CRG_ACCEPT_CLOUD_EMBEDDINGS": "1",
        }
        with patch.dict(os.environ, env, clear=False):
            provider = get_provider("voyage")

        assert isinstance(provider, VoyageEmbeddingProvider)
        assert provider.name == ("voyage:voyage-code-3:dim1024:float@https://api.voyageai.com/v1")

    def test_get_provider_voyage_without_key_raises(self):
        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(ValueError, match="VOYAGE_API_KEY"):
                get_provider("voyage")

    def test_get_provider_voyage_respects_env_configuration(self):
        env = {
            "VOYAGE_API_KEY": "test-key",
            "CRG_VOYAGE_MODEL": "voyage-code-3",
            "CRG_VOYAGE_BASE_URL": "https://voyage.example.test/v1",
            "CRG_VOYAGE_OUTPUT_DIMENSION": "512",
            "CRG_VOYAGE_OUTPUT_DTYPE": "float",
            "CRG_VOYAGE_MIN_INTERVAL_SEC": "21",
            "CRG_ACCEPT_CLOUD_EMBEDDINGS": "1",
        }
        with patch.dict(os.environ, env, clear=False):
            provider = get_provider("voyage")

        assert isinstance(provider, VoyageEmbeddingProvider)
        assert provider._min_interval_sec == 21.0
        assert provider.name == ("voyage:voyage-code-3:dim512:float@https://voyage.example.test/v1")

    def test_get_provider_voyage_ignores_local_embedding_model_env(self):
        env = {
            "VOYAGE_API_KEY": "test-key",
            "CRG_EMBEDDING_MODEL": "local-only-model",
            "CRG_ACCEPT_CLOUD_EMBEDDINGS": "1",
        }
        with patch.dict(os.environ, env, clear=False):
            provider = get_provider("voyage")

        assert isinstance(provider, VoyageEmbeddingProvider)
        assert provider.name == ("voyage:voyage-code-3:dim1024:float@https://api.voyageai.com/v1")


class TestEmbeddingStoreContextManager:
    """Regression tests for #260: EmbeddingStore must support the context
    manager protocol so connections are cleaned up on exception."""

    def test_supports_context_manager(self, tmp_path):
        db = tmp_path / "embed_ctx.db"
        with EmbeddingStore(db) as store:
            assert store is not None
            assert store.db_path == db
        # After exiting, connection should be closed.
        # (Attempting another query would fail, but we don't test that
        # because close() doesn't invalidate the object — it just
        # closes the underlying sqlite3 connection.)

    def test_context_manager_closes_on_exception(self, tmp_path):
        db = tmp_path / "embed_err.db"
        with pytest.raises(RuntimeError, match="simulated crash"):
            with EmbeddingStore(db) as store:
                assert store.db_path == db
                raise RuntimeError("simulated crash")
        # The connection was closed by __exit__ even though an exception
        # was raised.  This is the whole point of #260 — without the
        # context manager, the connection would leak.


def _make_openai_response(vectors: list[list[float]]) -> MagicMock:
    body = json.dumps(
        {
            "data": [{"embedding": v, "index": i} for i, v in enumerate(vectors)],
            "model": "text-embedding-3-small",
            "object": "list",
            "usage": {"prompt_tokens": 5, "total_tokens": 5},
        }
    ).encode("utf-8")
    mock = MagicMock()
    mock.read.return_value = body
    mock.__enter__ = MagicMock(return_value=mock)
    mock.__exit__ = MagicMock(return_value=False)
    return mock


@pytest.fixture
def openai_loopback_server():
    """Serve deterministic OpenAI-compatible embeddings on loopback."""
    payloads: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers["Content-Length"])
            payload = json.loads(self.rfile.read(size))
            payloads.append(payload)

            dimension = payload.get("dimensions", 7)
            response = {
                "data": [
                    {"embedding": [0.1] * dimension, "index": index}
                    for index, _text in enumerate(payload["input"])
                ],
                "model": payload["model"],
            }
            body = json.dumps(response).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}/v1", payloads
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_shared_hybrid_search_uses_published_branch_vectors(tmp_path, openai_loopback_server):
    base_url, requests = openai_loopback_server
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    env = {
        **os.environ,
        "CRG_HOME": str(home),
        "CRG_SHARED_DB": str(tmp_path / "shared.db"),
        "CRG_OPENAI_API_KEY": "local-test",
        "CRG_OPENAI_BASE_URL": base_url,
        "CRG_OPENAI_MODEL": "text-embedding-3-small",
        "CRG_RETENTION_DAYS": "0",
    }

    def git(*args):
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=CRG",
             "-c", "user.email=crg@example.invalid", "-c", "commit.gpgsign=false", *args],
            check=True, capture_output=True, timeout=15,
        )

    def run(*args, scoped=True):
        return subprocess.check_output(
            [sys.executable, "-m", "code_review_graph", *args,
             *(("--repo", str(repo)) if scoped else ())],
            env=env, text=True, timeout=30,
        )

    source = repo / "app.py"
    git("init", "-qb", "main")
    source.write_text("def main_invoice(): return 1\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-qm", "main")
    run("build")
    run("embed", "--provider", "openai", "--model", "text-embedding-3-small")
    before = json.loads(run("search", "main_invoice"))
    assert before["search_mode"] == "hybrid"
    assert before["results"][0]["name"] == "main_invoice"

    git("checkout", "-qb", "feature")
    source.write_text("def feature_only(): return 2\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-qm", "feature")
    run("build")
    run("embed", "--provider", "openai", "--model", "text-embedding-3-small")
    with sqlite3.connect(tmp_path / "shared.db") as db:
        assert db.execute(
            "SELECT p.link_count FROM crg_vector_payloads p "
            "JOIN crg_generation_projection_vectors g ON g.payload_id=p.id "
            "WHERE g.ref='refs/heads/main'",
        ).fetchall() == [(0,)]
    run("prune", "--apply", scoped=False)
    git("checkout", "-q", "main")
    before_requests = len(requests)
    assert json.loads(run("search", "main_invoice")) == before
    assert [request["input"] for request in requests[before_requests:]] == [["main_invoice"]]


def test_manifest_watch_replaces_changed_shared_vectors(tmp_path, openai_loopback_server):
    endpoint, requests = openai_loopback_server
    repo = tmp_path / "repo"
    repo.mkdir()
    edited = repo / "edited.py"
    edited.write_text("def before_edit(): return 1\n", encoding="utf-8")
    (repo / "other.py").write_text("def independent(): return 2\n", encoding="utf-8")
    cli = [sys.executable, "-m", "code_review_graph"]
    database = tmp_path / "shared.db"
    env = {
        **os.environ,
        "CRG_HOME": str(tmp_path / "home"),
        "CRG_SHARED_DB": str(database),
        "CRG_OPENAI_API_KEY": "local-test",
        "CRG_OPENAI_BASE_URL": endpoint,
        "CRG_OPENAI_QUERY_PREFIX": "query: ",
        "CRG_OPENAI_DOCUMENT_PREFIX": "document: ",
    }
    model = "text-embedding-3-small"
    manifest = tmp_path / "watch.json"
    manifest.write_text(json.dumps({"repos": [{
        "repo": str(repo), "data_dir": str(tmp_path / "unused"),
    }]}), encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=15)
    subprocess.check_call([*cli, "build", "--repo", str(repo)], env=env, timeout=30)
    subprocess.check_call(
        [*cli, "embed", "--provider", "openai", "--model", model, "--repo", str(repo)],
        env=env, timeout=30,
    )

    def projected() -> dict[str, int]:
        with sqlite3.connect(database) as db:
            return dict(db.execute(
                "SELECT qualified_name, payload_id FROM crg_generation_projection_vectors",
            ))

    before = projected()
    original_calls = len(requests)
    log = tmp_path / "watch.log"
    with log.open("wb") as output, subprocess.Popen(
        [*cli, "watch", "--manifest", str(manifest),
         "--embedding-provider", "openai", "--embedding-model", model],
        env=env, stdout=output, stderr=subprocess.STDOUT,
    ) as watcher:
        try:
            deadline = time.monotonic() + 30
            while "for changes" not in log.read_text(encoding="utf-8"):
                assert watcher.poll() is None and time.monotonic() < deadline
                time.sleep(0.1)
            edited.write_text("def after_edit(): return 3\n", encoding="utf-8")
            while not any(name.endswith("::after_edit") for name in projected()):
                assert watcher.poll() is None and time.monotonic() < deadline
                time.sleep(0.1)
            after = projected()
            assert not any(name.endswith("::before_edit") for name in after)
            independent = next(name for name in before if name.endswith("::independent"))
            assert after[independent] == before[independent]
            texts = [text for request in requests[original_calls:] for text in request["input"]]
            assert len(texts) == 1 and texts[0].startswith("document: after_edit")
        finally:
            watcher.terminate()
            watcher.wait(timeout=15)


def test_exact_shared_seed_inherits_published_vector_payload(tmp_path, openai_loopback_server):
    endpoint, requests = openai_loopback_server
    base, peer = tmp_path / "base", tmp_path / "peer"
    base.mkdir()
    (base / "app.py").write_text("def inherited(): return 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(base)], check=True, timeout=15)

    def git(*args):
        subprocess.run(["git", "-C", str(base), *args], check=True, timeout=15)

    git("add", "app.py")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "Base source")
    git("worktree", "add", "-qb", "peer", str(peer))
    cli = [sys.executable, "-m", "code_review_graph"]
    database = tmp_path / "shared.db"
    env = {
        **os.environ,
        "CRG_HOME": str(tmp_path / "home"),
        "CRG_SHARED_DB": str(database),
        "CRG_OPENAI_API_KEY": "local-test",
        "CRG_OPENAI_BASE_URL": endpoint,
    }

    def run(root, *args):
        return subprocess.check_output(
            [*cli, *args, "--repo", str(root)], env=env, text=True, timeout=30,
        )

    run(base, "build")
    run(base, "embed", "--provider", "openai", "--model", "text-embedding-3-small")
    calls = len(requests)
    assert "re-parsed 0 files" in run(peer, "build", "--seed-from", str(base))
    assert len(requests) == calls == 1
    with sqlite3.connect(database) as db:
        rows = db.execute(
            "SELECT ref, qualified_name, payload_id FROM crg_generation_projection_vectors "
            "ORDER BY ref",
        ).fetchall()
    assert len(rows) == 2
    assert rows[0] == ("refs/heads/main", f"{base.as_posix()}/app.py::inherited", rows[0][2])
    assert rows[1] == ("refs/heads/peer", f"{peer.as_posix()}/app.py::inherited", rows[0][2])
    search = json.loads(run(peer, "search", "inherited"))
    assert search["search_mode"] == "hybrid"
    assert search["results"][0]["name"] == "inherited"
    assert len(requests) == 2


class TestIsLocalhostUrl:
    """Ensure localhost detection is robust against subdomain tricks."""

    def test_plain_localhost(self):
        assert _is_localhost_url("http://localhost:3000/v1")

    def test_127_loopback(self):
        assert _is_localhost_url("http://127.0.0.1:3000/v1")

    def test_0000_loopback(self):
        assert _is_localhost_url("http://0.0.0.0:8080/v1")

    def test_ipv6_loopback(self):
        assert _is_localhost_url("http://[::1]:3000/v1")

    def test_real_cloud_host(self):
        assert not _is_localhost_url("https://api.openai.com/v1")

    def test_subdomain_spoof_not_localhost(self):
        # Architect flagged: plain string match would mis-classify this.
        assert not _is_localhost_url("https://my-openai.127.0.0.1.nip.io/v1")

    def test_invalid_url(self):
        assert not _is_localhost_url("not a url")


class TestOpenAIEmbeddingProvider:
    def test_prefixes_reach_documents_and_queries(self):
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
            query_prefix="task: search result | query: ",
            document_prefix="title: none | text: ",
        )
        with patch(
            "urllib.request.urlopen",
            side_effect=[
                _make_openai_response([[0.1] * 8, [0.2] * 8]),
                _make_openai_response([[0.3] * 8]),
            ],
        ) as mock_urlopen:
            p.embed(["def a(): pass", "def b(): pass"])
            p.embed_query("where is a defined?")
        documents, query = (
            json.loads(call[0][0].data.decode("utf-8"))["input"]
            for call in mock_urlopen.call_args_list
        )
        assert documents == [
            "title: none | text: def a(): pass",
            "title: none | text: def b(): pass",
        ]
        assert query == ["task: search result | query: where is a defined?"]

    def test_prefixes_partition_the_vector_space(self):
        plain = OpenAIEmbeddingProvider(
            api_key="k", base_url="http://localhost:3000/v1", model="m",
        )
        prompted = OpenAIEmbeddingProvider(
            api_key="k", base_url="http://localhost:3000/v1", model="m",
            query_prefix="q: ", document_prefix="d: ",
        )
        assert plain.name == "openai:m@http://localhost:3000/v1"
        assert prompted.name.startswith(plain.name + "#prompts-")
        assert prompted.name != plain.name

    def test_name_includes_model(self):
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="text-embedding-3-small",
        )
        assert p.name == "openai:text-embedding-3-small@http://localhost:3000/v1"

    def test_default_dimension_before_call(self):
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        assert p.dimension == 1536  # fallback until first response

    def test_dimension_captured_from_response(self):
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_make_openai_response([[0.1] * 768]),
        ):
            vec = p.embed_query("hello")
        assert len(vec) == 768
        assert p.dimension == 768

    def test_embed_calls_api_with_correct_payload(self):
        p = OpenAIEmbeddingProvider(
            api_key="secret-key",
            base_url="http://127.0.0.1:3000/v1",
            model="text-embedding-3-small",
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_make_openai_response([[0.1] * 1536, [0.2] * 1536]),
        ) as mock_urlopen:
            result = p.embed(["hello", "world"])

        assert len(result) == 2
        assert len(result[0]) == 1536

        req = mock_urlopen.call_args[0][0]
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["model"] == "text-embedding-3-small"
        assert payload["input"] == ["hello", "world"]
        assert "dimensions" not in payload  # not pinned by default
        assert req.headers["Authorization"] == "Bearer secret-key"
        assert req.headers["Content-type"] == "application/json"
        # Cloudflare-fronted gateways (e.g. Fireworks) reject the urllib
        # default UA with HTTP 403 / error 1010. See _USER_AGENT in
        # embeddings.py.
        ua = req.headers.get("User-agent", "")
        assert ua.startswith("code-review-graph/")
        assert "github.com/tirth8205/code-review-graph" in ua
        assert req.full_url == "http://127.0.0.1:3000/v1/embeddings"

    def test_explicit_dimension_forwarded_in_payload(self):
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="text-embedding-3-large",
            dimension=256,
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_make_openai_response([[0.1] * 256]),
        ) as mock_urlopen:
            p.embed_query("x")
        payload = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        assert payload["dimensions"] == 256

    def test_loopback_auto_learned_dimension_is_never_resent(
        self,
        openai_loopback_server,
    ):
        base_url, payloads = openai_loopback_server
        provider = OpenAIEmbeddingProvider(
            api_key="k",
            base_url=base_url,
            model="text-embedding-3-small",
        )

        assert len(provider.embed_query("first")) == 7
        assert provider.dimension == 7
        assert len(provider.embed_query("second")) == 7

        assert len(payloads) == 2
        assert all("dimensions" not in payload for payload in payloads)

    def test_loopback_explicit_dimension_is_sent_for_custom_model_alias(
        self,
        openai_loopback_server,
    ):
        base_url, payloads = openai_loopback_server
        provider = OpenAIEmbeddingProvider(
            api_key="k",
            base_url=base_url,
            model="azure-production-deployment",
            dimension=4,
        )

        assert len(provider.embed_query("custom alias")) == 4
        assert payloads == [
            {
                "model": "azure-production-deployment",
                "input": ["custom alias"],
                "dimensions": 4,
            }
        ]

    def test_auto_learned_dimension_omitted_for_non_v3_models(self):
        # Many OpenAI-compatible providers (SiliconFlow, Cohere, voyage-3,
        # custom vLLM gateways) reject the `dimensions` body field with
        # HTTP 400. The provider auto-learns dimension from the first
        # response and would otherwise forward it on every subsequent call.
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="BAAI/bge-m3",
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_make_openai_response([[0.1] * 1024]),
        ) as mock_urlopen:
            vec = p.embed_query("x")
        assert len(vec) == 1024
        assert p.dimension == 1024

        # Second call would have auto-forwarded dimensions before the fix.
        with patch(
            "urllib.request.urlopen",
            return_value=_make_openai_response([[0.1] * 1024]),
        ) as mock_urlopen:
            p.embed_query("y")
        payload = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        assert "dimensions" not in payload, (
            f"non-v3 model {p._model!r} should not send `dimensions`; "
            f"got payload keys: {list(payload)}"
        )

    def test_explicit_dimension_forwarded_for_non_v3_models(self):
        # Explicit requests must not be inferred from the model name. OpenAI-
        # compatible gateways can expose dimension-capable models under
        # arbitrary aliases.
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="BAAI/bge-m3",
            dimension=1024,
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_make_openai_response([[0.1] * 1024]),
        ) as mock_urlopen:
            p.embed_query("x")
        payload = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        assert payload["dimensions"] == 1024

    def test_explicit_dimension_forwarded_for_v3_models(self):
        # Regression guard: v3 models must still honor the pinned dimension.
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="text-embedding-3-large",
            dimension=512,
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_make_openai_response([[0.1] * 512]),
        ) as mock_urlopen:
            p.embed_query("x")
        payload = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        assert payload["dimensions"] == 512

    def test_base_url_trailing_slash_stripped(self):
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1/",
            model="m",
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_make_openai_response([[0.1] * 10]),
        ) as mock_urlopen:
            p.embed_query("x")
        req = mock_urlopen.call_args[0][0]
        assert req.full_url == "http://localhost:3000/v1/embeddings"

    def test_embed_api_error_raises(self):
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        err_body = json.dumps(
            {
                "error": {"message": "invalid api key", "type": "invalid_request_error"},
            }
        ).encode("utf-8")
        mock = MagicMock()
        mock.read.return_value = err_body
        mock.__enter__ = MagicMock(return_value=mock)
        mock.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock):
            with pytest.raises(RuntimeError, match="invalid api key"):
                p.embed_query("x")

    def test_embed_empty_data_raises(self):
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        body = json.dumps({"data": []}).encode("utf-8")
        mock = MagicMock()
        mock.read.return_value = body
        mock.__enter__ = MagicMock(return_value=mock)
        mock.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock):
            with pytest.raises(RuntimeError, match="empty data"):
                p.embed_query("x")

    def test_batching_splits_into_100_per_request(self):
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        texts = [f"text-{i}" for i in range(250)]
        call_count = {"n": 0}

        def _mk_response(*_args, **_kwargs):
            call_count["n"] += 1
            # match payload size
            req = _args[0]
            body = json.loads(req.data.decode("utf-8"))
            n = len(body["input"])
            return _make_openai_response([[0.1] * 5 for _ in range(n)])

        with patch("urllib.request.urlopen", side_effect=_mk_response):
            out = p.embed(texts)
        assert len(out) == 250
        assert call_count["n"] == 3  # 100 + 100 + 50

    def test_custom_batch_size_respected(self):
        """new-api gateways (e.g. text-embedding-v4) cap batch at 10 —
        user must be able to lower the batch size to avoid 400 errors."""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
            batch_size=10,
        )
        texts = [f"t-{i}" for i in range(25)]
        call_count = {"n": 0}

        def _mk_response(*_args, **_kwargs):
            call_count["n"] += 1
            req = _args[0]
            body = json.loads(req.data.decode("utf-8"))
            assert len(body["input"]) <= 10  # never exceed configured size
            return _make_openai_response([[0.1] * 5 for _ in body["input"]])

        with patch("urllib.request.urlopen", side_effect=_mk_response):
            out = p.embed(texts)
        assert len(out) == 25
        assert call_count["n"] == 3  # 10 + 10 + 5

    def test_empty_input_returns_empty(self):
        """embed([]) must short-circuit without hitting the API."""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        with patch("urllib.request.urlopen") as mock_urlopen:
            assert p.embed([]) == []
            mock_urlopen.assert_not_called()

    def test_endpoint_isolation_in_name(self):
        """Two providers with the same model but different base URLs MUST
        produce different provider.name values, otherwise the embeddings
        store silently reuses vectors from a different backend's vector space.
        (Codex review HIGH finding.)"""
        p1 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://api.openai.com/v1",
            model="text-embedding-3-small",
        )
        p2 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://openrouter.ai/api/v1",
            model="text-embedding-3-small",
        )
        p3 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://127.0.0.1:3000/v1",
            model="text-embedding-3-small",
        )
        assert p1.name != p2.name != p3.name
        assert p1.name == "openai:text-embedding-3-small@https://api.openai.com/v1"
        assert p2.name == "openai:text-embedding-3-small@https://openrouter.ai/api/v1"
        assert p3.name == "openai:text-embedding-3-small@http://127.0.0.1:3000/v1"

    def test_trailing_slash_does_not_change_identity(self):
        """A trailing slash on base_url must not cause a re-embed."""
        p1 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        p2 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1/",
            model="m",
        )
        assert p1.name == p2.name

    def test_path_routed_gateways_get_distinct_identity(self):
        """Path-routed gateways (same host, different URL path) front
        different backends and must NOT share cached vectors.
        (Codex round-2 HIGH finding.)"""
        p1 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://gw.example.com/openai/v1",
            model="m",
        )
        p2 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://gw.example.com/vendor-b/v1",
            model="m",
        )
        assert p1.name != p2.name
        assert p1.name == "openai:m@https://gw.example.com/openai/v1"
        assert p2.name == "openai:m@https://gw.example.com/vendor-b/v1"

    def test_default_port_is_stripped_from_identity(self):
        """`https://host/v1` and `https://host:443/v1` must map to the
        same identity; stripping is necessary so the user can't force
        a pointless re-embed by spelling the port differently.
        (Codex round-2 MED finding.)"""
        p1 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://api.openai.com/v1",
            model="m",
        )
        p2 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://api.openai.com:443/v1",
            model="m",
        )
        p3 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://example.com:80/v1",
            model="m",
        )
        p4 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://example.com/v1",
            model="m",
        )
        assert p1.name == p2.name
        assert p3.name == p4.name
        # Non-default port still affects identity (normal case).
        p5 = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://api.openai.com:8443/v1",
            model="m",
        )
        assert p5.name != p1.name

    def test_userinfo_is_stripped_from_identity(self):
        """Credentials embedded in the URL must NOT appear in provider.name
        (which gets persisted into the embeddings table). This is an
        at-rest credential-leak defense. (Codex round-2 MED finding.)"""
        p_plain = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://api.example.com/v1",
            model="m",
        )
        p_auth = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://user:secret@api.example.com/v1",
            model="m",
        )
        # 1. Same identity — userinfo stripped.
        assert p_plain.name == p_auth.name
        # 2. The secret never appears in the identity string.
        assert "secret" not in p_auth.name
        assert "user" not in p_auth.name

    def test_ipv6_literal_in_identity(self):
        """IPv6 hostnames must round-trip cleanly, with brackets restored
        when a non-default port is attached."""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://[::1]:3000/v1",
            model="m",
        )
        assert p.name == "openai:m@http://[::1]:3000/v1"

    def test_response_with_missing_index_raises(self):
        """Length-only checks let duplicate/missing indices through. We
        require a strict 0..N-1 permutation. (Codex round-2 MED finding.)"""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        bad = json.dumps(
            {
                "data": [
                    {"embedding": [1.0], "index": 0},
                    {"embedding": [2.0], "index": 0},  # duplicate 0, missing 1
                ],
            }
        ).encode("utf-8")
        mock = MagicMock()
        mock.read.return_value = bad
        mock.__enter__ = MagicMock(return_value=mock)
        mock.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock):
            with pytest.raises(RuntimeError, match="malformed indices"):
                p.embed(["a", "b"])

    def test_response_with_out_of_range_index_raises(self):
        """Index >= N is invalid even if count matches."""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        bad = json.dumps(
            {
                "data": [
                    {"embedding": [1.0], "index": 0},
                    {"embedding": [2.0], "index": 5},  # out-of-range
                ],
            }
        ).encode("utf-8")
        mock = MagicMock()
        mock.read.return_value = bad
        mock.__enter__ = MagicMock(return_value=mock)
        mock.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock):
            with pytest.raises(RuntimeError, match="malformed indices"):
                p.embed(["a", "b"])

    def test_response_without_index_field_falls_back_to_server_order(self):
        """Some OpenAI-compatible gateways omit `index` entirely. The
        length check is the only safety net available — we must still
        succeed on length match and fail on mismatch."""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        no_idx = json.dumps(
            {
                "data": [
                    {"embedding": [1.0]},
                    {"embedding": [2.0]},
                ],
            }
        ).encode("utf-8")
        mock = MagicMock()
        mock.read.return_value = no_idx
        mock.__enter__ = MagicMock(return_value=mock)
        mock.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock):
            result = p.embed(["a", "b"])
        # Trust server order when index is absent.
        assert result == [[1.0], [2.0]]

    def test_scheme_change_produces_distinct_identity(self):
        """http and https to the same host/path front different endpoints
        in practice (dev vs prod gateway, pre/post TLS migration). They
        must NOT share cached vectors. (Codex round-3 HIGH finding.)"""
        p_http = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://gw.example.com/v1",
            model="m",
        )
        p_https = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="https://gw.example.com/v1",
            model="m",
        )
        assert p_http.name != p_https.name
        # http default port 80 and https default port 443 are both stripped
        # from the host, but scheme is preserved in the identity.
        assert p_http.name == "openai:m@http://gw.example.com/v1"
        assert p_https.name == "openai:m@https://gw.example.com/v1"

    def test_mixed_indexed_unindexed_response_raises(self):
        """Some items with ``index``, others without: must refuse rather
        than silently zip in server order (which would misplace the
        indexed items). (Codex round-3 HIGH finding.)"""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        mixed = json.dumps(
            {
                "data": [
                    {"embedding": [1.0], "index": 1},  # claims to be for input[1]
                    {"embedding": [2.0]},  # no index
                ],
            }
        ).encode("utf-8")
        mock = MagicMock()
        mock.read.return_value = mixed
        mock.__enter__ = MagicMock(return_value=mock)
        mock.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock):
            with pytest.raises(RuntimeError, match="mixed indexed/unindexed"):
                p.embed(["a", "b"])

    def test_string_index_treated_as_mixed(self):
        """Some OpenAI-compatible gateways serialize index as a string.
        Our permutation check requires ints; string index must fall to
        the mixed-case refusal, not silently slip through."""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        bad = json.dumps(
            {
                "data": [
                    {"embedding": [1.0], "index": "0"},  # string, not int
                    {"embedding": [2.0], "index": "1"},
                ],
            }
        ).encode("utf-8")
        mock = MagicMock()
        mock.read.return_value = bad
        mock.__enter__ = MagicMock(return_value=mock)
        mock.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock):
            with pytest.raises(RuntimeError, match="mixed indexed/unindexed"):
                p.embed(["a", "b"])

    def test_retry_on_remote_disconnected(self, monkeypatch):
        """http.client.RemoteDisconnected is a common transient failure
        when reverse proxies drop idle connections. Must retry.
        (Codex round-2 LOW finding.)"""
        import http.client

        monkeypatch.setattr(time, "sleep", lambda s: None)

        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        call_count = {"n": 0}

        def _mock_urlopen(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise http.client.RemoteDisconnected("edge proxy dropped connection")
            return _make_openai_response([[0.1] * 5])

        with patch("urllib.request.urlopen", side_effect=_mock_urlopen):
            p.embed_query("x")
        assert call_count["n"] == 2

    def test_response_length_mismatch_raises(self):
        """Gateway returns fewer embeddings than inputs: refuse to proceed
        rather than silently zip misaligned vectors onto the wrong nodes.
        (Codex review MED finding.)"""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_make_openai_response([[0.1] * 5]),  # 1 vec
        ):
            with pytest.raises(RuntimeError, match="refusing to misalign"):
                p.embed(["a", "b", "c"])  # 3 inputs

    def test_reordered_response_is_sorted_by_index(self):
        """Gateway returns data out of order: restore input order via
        the `index` field, so vec[i] always corresponds to input[i].
        (Codex review MED finding.)"""
        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        # Return data in order 2, 0, 1 (i.e. reversed-ish).
        reordered = json.dumps(
            {
                "data": [
                    {"embedding": [3.0], "index": 2},
                    {"embedding": [1.0], "index": 0},
                    {"embedding": [2.0], "index": 1},
                ],
            }
        ).encode("utf-8")
        mock = MagicMock()
        mock.read.return_value = reordered
        mock.__enter__ = MagicMock(return_value=mock)
        mock.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock):
            result = p.embed(["a", "b", "c"])
        # Must be [[1.0], [2.0], [3.0]] after sorting by index.
        assert result == [[1.0], [2.0], [3.0]]

    def test_retry_on_http_429(self, monkeypatch):
        """HTTP 429 must trigger retry with backoff (not bail immediately).
        (Codex review MED finding — prior substring match missed the fact
        that error bodies may not contain '429'.)"""
        import urllib.error

        monkeypatch.setattr(time, "sleep", lambda s: None)  # instant retries

        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        call_count = {"n": 0}
        good_response = _make_openai_response([[0.1] * 5])
        import io

        def _mock_urlopen(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise urllib.error.HTTPError(
                    url="http://localhost:3000/v1/embeddings",
                    code=429,
                    msg="Too Many Requests",
                    hdrs=Message(),
                    fp=io.BytesIO(b'{"error": "rate limited"}'),
                )
            return good_response

        with patch("urllib.request.urlopen", side_effect=_mock_urlopen):
            out = p.embed_query("x")
        assert len(out) == 5
        assert call_count["n"] == 2  # 1 fail + 1 success

    def test_retry_on_socket_timeout(self, monkeypatch):
        """socket.timeout (read timeout) must be classified retryable —
        previously these surfaced as str(exc) without '429/500/503' so
        retry never fired. (Codex review MED finding.)"""
        import socket

        monkeypatch.setattr(time, "sleep", lambda s: None)

        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        call_count = {"n": 0}
        good_response = _make_openai_response([[0.1] * 5])

        def _mock_urlopen(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] <= 2:
                raise socket.timeout("read timed out")
            return good_response

        with patch("urllib.request.urlopen", side_effect=_mock_urlopen):
            out = p.embed_query("x")
        assert len(out) == 5
        assert call_count["n"] == 3  # 2 fails + 1 success

    def test_retry_on_url_error(self, monkeypatch):
        """URLError (connection refused, DNS failure) must retry."""
        import urllib.error

        monkeypatch.setattr(time, "sleep", lambda s: None)

        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        call_count = {"n": 0}

        def _mock_urlopen(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise urllib.error.URLError("connection refused")
            return _make_openai_response([[0.1] * 5])

        with patch("urllib.request.urlopen", side_effect=_mock_urlopen):
            p.embed_query("x")
        assert call_count["n"] == 2

    def test_no_retry_on_http_400(self, monkeypatch):
        """HTTP 400 = caller bug (bad payload, unsupported model). Must fail
        fast rather than waste time on 3 retries."""
        import io
        import urllib.error

        monkeypatch.setattr(time, "sleep", lambda s: None)

        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        call_count = {"n": 0}

        def _mock_urlopen(*args, **kwargs):
            call_count["n"] += 1
            raise urllib.error.HTTPError(
                url="http://localhost:3000/v1/embeddings",
                code=400,
                msg="Bad Request",
                hdrs=Message(),
                fp=io.BytesIO(b'{"error": {"message": "invalid model"}}'),
            )

        with patch("urllib.request.urlopen", side_effect=_mock_urlopen):
            with pytest.raises(RuntimeError, match="invalid model"):
                p.embed_query("x")
        assert call_count["n"] == 1  # no retry on 4xx non-429

    def test_http_error_body_is_surfaced(self):
        """If the gateway returns 400 with a JSON error body, the RuntimeError
        must include the real reason, not just 'HTTP Error 400: Bad Request'."""
        import urllib.error

        p = OpenAIEmbeddingProvider(
            api_key="k",
            base_url="http://localhost:3000/v1",
            model="m",
        )
        body = json.dumps(
            {
                "error": {"message": "batch size is invalid, should not exceed 10."},
            }
        ).encode("utf-8")
        # HTTPError's .read() returns bytes from its fp
        import io

        err = urllib.error.HTTPError(
            url="http://localhost:3000/v1/embeddings",
            code=400,
            msg="Bad Request",
            hdrs=Message(),
            fp=io.BytesIO(body),
        )
        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RuntimeError, match="batch size is invalid"):
                p.embed_query("x")


class TestGetProviderOpenAI:
    _MIN_ENV = {
        "CRG_OPENAI_API_KEY": "sk-test",
        "CRG_OPENAI_BASE_URL": "http://127.0.0.1:3000/v1",
        "CRG_OPENAI_MODEL": "text-embedding-3-small",
    }

    def test_with_all_env_vars(self):
        with patch.dict("os.environ", self._MIN_ENV, clear=True):
            p = get_provider("openai")
        assert isinstance(p, OpenAIEmbeddingProvider)
        assert p.name == "openai:text-embedding-3-small@http://127.0.0.1:3000/v1"

    def test_missing_api_key_raises(self):
        env = {k: v for k, v in self._MIN_ENV.items() if k != "CRG_OPENAI_API_KEY"}
        with patch.dict("os.environ", env, clear=True):
            with pytest.raises(ValueError, match="CRG_OPENAI_API_KEY"):
                get_provider("openai")

    def test_missing_base_url_raises(self):
        env = {k: v for k, v in self._MIN_ENV.items() if k != "CRG_OPENAI_BASE_URL"}
        with patch.dict("os.environ", env, clear=True):
            with pytest.raises(ValueError, match="CRG_OPENAI_BASE_URL"):
                get_provider("openai")

    def test_missing_model_raises(self):
        env = {k: v for k, v in self._MIN_ENV.items() if k != "CRG_OPENAI_MODEL"}
        with patch.dict("os.environ", env, clear=True):
            with pytest.raises(ValueError, match="CRG_OPENAI_MODEL"):
                get_provider("openai")

    def test_model_arg_overrides_env(self):
        with patch.dict("os.environ", self._MIN_ENV, clear=True):
            p = get_provider("openai", model="text-embedding-3-large")
        assert p.name == "openai:text-embedding-3-large@http://127.0.0.1:3000/v1"

    def test_dimension_env_forwarded(self):
        env = {**self._MIN_ENV, "CRG_OPENAI_DIMENSION": "256"}
        with patch.dict("os.environ", env, clear=True):
            p = get_provider("openai")
        assert p._dimension == 256

    def test_prefix_env_forwarded(self):
        env = {
            **self._MIN_ENV,
            "CRG_OPENAI_QUERY_PREFIX": "q: ",
            "CRG_OPENAI_DOCUMENT_PREFIX": "d: ",
        }
        with patch.dict("os.environ", env, clear=True):
            p = get_provider("openai")
        assert (p._query_prefix, p._document_prefix) == ("q: ", "d: ")

    def test_localhost_suppresses_egress_warning(self, capsys):
        with patch.dict("os.environ", self._MIN_ENV, clear=True):
            get_provider("openai")
        captured = capsys.readouterr()
        # localhost must never trigger the cloud-egress warning
        assert captured.err == ""
        assert captured.out == ""

    def test_cloud_base_url_triggers_egress_warning(self, capsys):
        env = {**self._MIN_ENV, "CRG_OPENAI_BASE_URL": "https://api.openai.com/v1"}
        with patch.dict("os.environ", env, clear=True):
            # drop accept flag to ensure warning fires
            os.environ.pop("CRG_ACCEPT_CLOUD_EMBEDDINGS", None)
            get_provider("openai")
        captured = capsys.readouterr()
        assert "openai" in captured.err.lower()
        assert "cloud" in captured.err.lower()
        assert captured.out == ""  # MCP stdio safety

    def test_subdomain_spoof_triggers_warning(self, capsys):
        """my-openai.127.0.0.1.nip.io must NOT be treated as localhost."""
        env = {
            **self._MIN_ENV,
            "CRG_OPENAI_BASE_URL": "https://my-openai.127.0.0.1.nip.io/v1",
        }
        with patch.dict("os.environ", env, clear=True):
            get_provider("openai")
        captured = capsys.readouterr()
        assert "cloud" in captured.err.lower()


class TestEmbeddingCacheAndScoreStreaming:
    def test_clear_model_cache_empties_cached_models(self):
        sentinel = object()
        _MODEL_CACHE["dummy-test-model"] = sentinel
        try:
            assert "dummy-test-model" in _MODEL_CACHE
            clear_model_cache()
            assert _MODEL_CACHE == {}
        finally:
            _MODEL_CACHE.pop("dummy-test-model", None)

    def test_iter_scores_streams_chunked_cosine_scores(self, tmp_path):
        db = tmp_path / "embeddings.db"
        with patch("code_review_graph.embeddings.get_provider", return_value=None):
            store = EmbeddingStore(db)
        try:
            store._conn.execute(
                "INSERT INTO embeddings (qualified_name, vector, text_hash, provider) "
                "VALUES (?, ?, ?, ?)",
                ("a.py::alpha", _encode_vector([1.0, 0.0]), "h1", "mock"),
            )
            store._conn.execute(
                "INSERT INTO embeddings (qualified_name, vector, text_hash, provider) "
                "VALUES (?, ?, ?, ?)",
                ("b.py::beta", _encode_vector([0.0, 1.0]), "h2", "mock"),
            )
            store._conn.commit()
            cursor = store._conn.execute(
                "SELECT qualified_name, vector FROM embeddings WHERE provider = ? "
                "ORDER BY qualified_name",
                ("mock",),
            )
            scored = list(store._iter_scores(cursor, [1.0, 0.0], chunk_size=1))
            assert len(scored) == 2
            assert scored[0][0] == "a.py::alpha"
            assert scored[0][1] == pytest.approx(1.0)
            assert scored[1][0] == "b.py::beta"
            assert scored[1][1] == pytest.approx(0.0)
        finally:
            store.close()

    def test_constants_normalize_and_release_memory_helpers(self, tmp_path):
        norm = normalize_file_path(tmp_path / "sub" / ".." / "file.py")
        assert norm.endswith("/file.py")
        assert release_os_memory() is None
