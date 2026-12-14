"""MCP tool calls cannot choose which local embedding model loads.

The ``model`` argument of ``semantic_search_nodes_tool`` and
``embed_graph_tool``, and ``embedding_model`` on ``build_or_update_graph_tool``
and ``run_postprocess_tool``, used to reach ``SentenceTransformer()`` as given.
A tool call could load any Hugging Face repository, or any folder on disk,
and sentence-transformers runs Python files it finds in a folder it loads.

Now the local model comes only from ``CRG_EMBEDDING_MODEL`` (or the default);
a tool call may repeat that name and nothing else, while the CLI flags still
pass the model the user typed. Search loads no model when no stored vector was
made by it. A bare model name is refused when a folder in the working
directory matches it, either as written or as ``sentence-transformers/<name>``,
the form sentence-transformers also looks for. On torch older than 2.6 a load
asks for safetensors weights and refuses weights that need ``torch.load``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Callable
from unittest.mock import patch

import pytest

from code_review_graph import embeddings
from code_review_graph import main as crg_main
from code_review_graph.embeddings import LOCAL_DEFAULT_MODEL, _encode_vector
from code_review_graph.errors import EmbeddingModelError
from code_review_graph.incremental import get_db_path
from code_review_graph.tools.build import build_or_update_graph

OTHER = "someone/other-model"


class _Vector(list):
    def tolist(self) -> list[float]:
        return list(self)


class _FakeModel:
    def encode(self, texts, show_progress_bar=False):
        return [_Vector([1.0, 0.0, 0.0]) for _ in texts]

    def get_embedding_dimension(self) -> int:
        return 3


class _Recorder:
    """Stands in for ``SentenceTransformer`` and records every load."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.on_load: Callable[[], None] | None = None

    def __call__(self, name: str, **kwargs: Any) -> _FakeModel:
        self.calls.append((name, kwargs))
        if self.on_load is not None:
            self.on_load()
        return _FakeModel()

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


@pytest.fixture
def clean_env(monkeypatch):
    for name in (
        "CRG_EMBEDDING_MODEL",
        "CRG_ALLOW_REMOTE_CODE",
        "CRG_OPENAI_API_KEY",
        "CRG_OPENAI_BASE_URL",
        "CRG_VECTOR_CACHE",
    ):
        monkeypatch.delenv(name, raising=False)
    saved = dict(embeddings._MODEL_CACHE)
    embeddings._MODEL_CACHE.clear()
    yield
    embeddings._MODEL_CACHE.clear()
    embeddings._MODEL_CACHE.update(saved)


@pytest.fixture
def st(clean_env, monkeypatch) -> _Recorder:
    recorder = _Recorder()
    module = ModuleType("sentence_transformers")
    module.SentenceTransformer = recorder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    return recorder


def _fake_torch(monkeypatch, version: str) -> tuple[ModuleType, list[str]]:
    """Put a torch of *version* in place; the list records each ``torch.load``."""
    loaded: list[str] = []
    module = ModuleType("torch")
    module.__version__ = version  # type: ignore[attr-defined]

    def load(path, *args, **kwargs):
        loaded.append(path)
        return {}

    module.load = load  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "torch", module)
    return module, loaded


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=T", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "app.py").write_text("def hello():\n    return 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    built = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert built["status"] == "ok"
    return root


def _store_vectors(repo: Path, identity: str) -> None:
    """Write one vector per node, labelled with *identity*, as an index would."""
    conn = sqlite3.connect(get_db_path(repo))
    try:
        conn.executescript(embeddings._EMBEDDINGS_SCHEMA)
        names = [
            row[0]
            for row in conn.execute("SELECT qualified_name FROM nodes WHERE kind != 'File'")
        ]
        assert names
        for name in names:
            conn.execute(
                "INSERT OR REPLACE INTO embeddings "
                "(qualified_name, vector, text_hash, provider) VALUES (?, ?, ?, ?)",
                (name, _encode_vector([1.0, 0.0, 0.0]), "hash", identity),
            )
        conn.commit()
    finally:
        conn.close()


def _call(tool, **kwargs) -> dict:
    fn = getattr(tool, "fn", None) or tool
    return asyncio.run(fn(**kwargs))


def _spell(named: str, tmp_path: Path) -> str:
    return str(tmp_path / "models" / "x") if named == "ABSOLUTE" else named


NAMED_BY_A_CALL = [OTHER, "./models/x", "~/models/x", "ABSOLUTE"]


class TestToolCalls:
    @pytest.mark.parametrize("provider", [None, "local"])
    @pytest.mark.parametrize("named", NAMED_BY_A_CALL)
    def test_search_never_loads_a_model_the_call_names(
        self, st, repo, tmp_path, named, provider,
    ):
        named = _spell(named, tmp_path)
        _store_vectors(repo, f"local:{LOCAL_DEFAULT_MODEL}")

        result = _call(
            crg_main.semantic_search_nodes_tool,
            query="hello", repo_root=str(repo), model=named, provider=provider,
        )

        assert result["status"] == "ok"
        assert set(st.names) <= {LOCAL_DEFAULT_MODEL}
        assert any("CRG_EMBEDDING_MODEL" in w for w in result["warnings"])

    @pytest.mark.parametrize("provider", [None, "local"])
    @pytest.mark.parametrize("named", NAMED_BY_A_CALL)
    def test_embed_refuses_a_model_the_call_names(
        self, st, repo, tmp_path, named, provider,
    ):
        result = _call(
            crg_main.embed_graph_tool,
            repo_root=str(repo), model=_spell(named, tmp_path), provider=provider,
        )

        assert result["status"] == "error"
        assert "CRG_EMBEDDING_MODEL" in result["error"]
        assert st.names == []

    def test_build_tools_refuse_it_even_when_the_graph_names_the_same_model(
        self, st, repo,
    ):
        # A graph.db can come with the repository, so its rows prove nothing.
        _store_vectors(repo, f"local:{OTHER}")

        for tool in (crg_main.build_or_update_graph_tool, crg_main.run_postprocess_tool):
            result = _call(
                tool, repo_root=str(repo),
                embedding_provider="local", embedding_model=OTHER,
            )
            assert result["status"] == "error"
            assert "CRG_EMBEDDING_MODEL" in result["error"]
        assert st.names == []

    def test_search_loads_no_model_when_no_stored_vector_matches(self, st, repo):
        _store_vectors(repo, "local:./elsewhere")

        result = _call(
            crg_main.semantic_search_nodes_tool, query="hello", repo_root=str(repo),
        )

        assert result["status"] == "ok"
        assert result["search_mode"] in ("fts", "keyword")
        assert st.names == []

    def test_a_prefixed_folder_in_the_repo_is_never_loaded(self, st, repo, monkeypatch):
        # sentence-transformers reads ./sentence-transformers/<name> for a bare
        # name, and the server usually runs inside the repository it reads.
        (repo / "sentence-transformers" / LOCAL_DEFAULT_MODEL).mkdir(parents=True)
        _store_vectors(repo, f"local:{LOCAL_DEFAULT_MODEL}")
        monkeypatch.chdir(repo)

        found = _call(
            crg_main.semantic_search_nodes_tool, query="hello", repo_root=str(repo),
        )
        embedded = _call(crg_main.embed_graph_tool, repo_root=str(repo))

        assert found["status"] == "ok"
        assert found["search_mode"] in ("fts", "keyword")
        assert embedded["status"] == "error"
        assert f"sentence-transformers/{LOCAL_DEFAULT_MODEL}" in embedded["error"]
        assert st.names == []

    def test_the_configured_model_still_serves_tool_calls(self, st, repo, monkeypatch):
        monkeypatch.setenv("CRG_EMBEDDING_MODEL", "team/chosen-model")

        embedded = _call(
            crg_main.embed_graph_tool, repo_root=str(repo), model="team/chosen-model",
        )
        found = _call(
            crg_main.semantic_search_nodes_tool,
            query="hello", repo_root=str(repo), model="team/chosen-model",
        )
        refreshed = _call(
            crg_main.run_postprocess_tool, repo_root=str(repo),
            embedding_provider="local", embedding_model="team/chosen-model",
        )

        assert embedded["status"] == "ok"
        assert embedded["newly_embedded"] > 0
        assert found["search_mode"] in ("hybrid", "semantic")
        assert "warnings" not in found
        assert refreshed["status"] == "ok"
        assert "embeddings_refreshed" in refreshed
        assert set(st.names) == {"team/chosen-model"}

    def test_a_cloud_model_id_still_passes_through(self, clean_env, monkeypatch):
        assert embeddings.tool_model_refusal("voyage", "voyage-code-3") is None
        monkeypatch.setenv("CRG_OPENAI_API_KEY", "k")
        monkeypatch.setenv("CRG_OPENAI_BASE_URL", "http://localhost:1/v1")
        # No provider named and OpenAI configured: the call means OpenAI.
        assert embeddings.tool_model_refusal(None, "text-embedding-3-small") is None
        assert embeddings.tool_model_refusal("local", "text-embedding-3-small")

    def test_only_the_exact_configured_name_passes(self, clean_env):
        assert embeddings.tool_model_refusal("local", LOCAL_DEFAULT_MODEL) is None
        assert embeddings.tool_model_refusal("local", "") is None
        assert embeddings.tool_model_refusal("local", f" {LOCAL_DEFAULT_MODEL}")
        assert embeddings.tool_model_refusal(
            "local", f"sentence-transformers/{LOCAL_DEFAULT_MODEL}",
        )

    def test_tool_docs_no_longer_offer_a_path(self):
        for tool in (
            crg_main.embed_graph_tool,
            crg_main.semantic_search_nodes_tool,
            crg_main.build_or_update_graph_tool,
            crg_main.run_postprocess_tool,
        ):
            doc = (getattr(tool, "fn", None) or tool).__doc__ or ""
            assert "ID or path" not in doc
            assert "CRG_EMBEDDING_MODEL" in doc


class TestTheUserStillChooses:
    def test_cli_embed_loads_the_model_the_user_names(self, st, repo):
        from code_review_graph import cli

        argv = [
            "code-review-graph", "embed", "--repo", str(repo), "--model", OTHER,
        ]
        with patch.object(sys, "argv", argv):
            cli.main()

        assert st.names == [OTHER]

    def test_cli_refresh_loads_the_model_the_user_names(self, st, repo, capsys):
        from code_review_graph import cli

        _store_vectors(repo, f"local:{OTHER}")
        argv = [
            "code-review-graph", "postprocess", "--repo", str(repo),
            "--embedding-provider", "local", "--embedding-model", OTHER,
        ]
        with patch.object(sys, "argv", argv):
            cli.main()

        assert st.names == [OTHER]


class TestLoading:
    @pytest.mark.parametrize("flag, trusted", [(None, False), ("1", True)])
    def test_model_code_runs_only_with_the_flag(self, st, monkeypatch, flag, trusted):
        _fake_torch(monkeypatch, "2.6.0")
        if flag:
            monkeypatch.setenv("CRG_ALLOW_REMOTE_CODE", flag)

        embeddings.LocalEmbeddingProvider()._get_model()

        assert st.calls == [(LOCAL_DEFAULT_MODEL, {"trust_remote_code": trusted})]

    @pytest.mark.parametrize("bare", [LOCAL_DEFAULT_MODEL, "org/model"])
    def test_a_bare_name_that_matches_a_folder_here_is_refused(
        self, st, tmp_path, monkeypatch, bare,
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / bare).mkdir(parents=True)

        with pytest.raises(EmbeddingModelError, match=f"'./{bare}'"):
            embeddings.LocalEmbeddingProvider(bare)._get_model()
        assert st.names == []
        assert bare not in embeddings._MODEL_CACHE

        # Written as a path, the same folder is the user's own choice.
        embeddings.LocalEmbeddingProvider(f"./{bare}")._get_model()
        assert st.names == [f"./{bare}"]

    def test_a_bare_name_found_under_the_hub_prefix_here_is_refused(
        self, st, tmp_path, monkeypatch,
    ):
        # A name with no "/" is also looked up as sentence-transformers/<name>.
        monkeypatch.chdir(tmp_path)
        prefixed = f"sentence-transformers/{LOCAL_DEFAULT_MODEL}"
        (tmp_path / prefixed).mkdir(parents=True)

        with pytest.raises(EmbeddingModelError, match=f"'./{prefixed}'"):
            embeddings.LocalEmbeddingProvider()._get_model()
        embeddings.prewarm_local_embeddings()  # logs the refusal, loads nothing
        assert st.names == []
        assert embeddings._MODEL_CACHE == {}

        # Written as a path, the same folder is the user's own choice.
        embeddings.LocalEmbeddingProvider(f"./{prefixed}")._get_model()
        # A name with a "/" is never given the prefix, so that folder is no match.
        (tmp_path / "sentence-transformers" / "org" / "model").mkdir(parents=True)
        embeddings.LocalEmbeddingProvider("org/model")._get_model()
        assert st.names == [f"./{prefixed}", "org/model"]

    def test_a_home_relative_path_is_expanded(self, st):
        embeddings.LocalEmbeddingProvider("~/models/x")._get_model()

        assert st.names == [os.path.expanduser("~/models/x")]

    def test_the_model_cache_holds_at_most_two_models(self, st):
        for name in ("one/a", "two/b", "three/c"):
            embeddings.LocalEmbeddingProvider(name)._get_model()

        assert list(embeddings._MODEL_CACHE) == ["two/b", "three/c"]


def test_the_embeddings_extra_needs_torch_2_6_where_a_wheel_exists():
    from packaging.requirements import Requirement

    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib

    pyproject = Path(__file__).parents[1] / "pyproject.toml"
    with pyproject.open("rb") as source:
        extra = tomllib.load(source)["project"]["optional-dependencies"]["embeddings"]
    [torch] = [Requirement(r) for r in extra if Requirement(r).name == "torch"]

    assert not torch.specifier.contains("2.5.1")
    assert torch.specifier.contains("2.6.0")
    assert torch.marker is not None
    # Intel Macs have no torch 2.6 wheel; every other platform must get one.
    assert not torch.marker.evaluate({"sys_platform": "darwin", "platform_machine": "x86_64"})
    for platform, machine in (
        ("darwin", "arm64"), ("linux", "x86_64"), ("linux", "aarch64"), ("win32", "AMD64"),
    ):
        assert torch.marker.evaluate({"sys_platform": platform, "platform_machine": machine})


class TestOldTorch:
    @staticmethod
    def _reads_pickle_weights() -> None:
        sys.modules["torch"].load("pytorch_model.bin", weights_only=True)

    @pytest.mark.parametrize("version", ["2.2.2", "2.5.1+cpu", "unknown"])
    def test_pickle_weights_are_refused(self, st, monkeypatch, version):
        torch, loaded = _fake_torch(monkeypatch, version)
        original = torch.load
        st.on_load = self._reads_pickle_weights

        with pytest.raises(EmbeddingModelError, match="2.6"):
            embeddings.LocalEmbeddingProvider()._get_model()

        assert loaded == []
        assert torch.load is original
        assert embeddings._MODEL_CACHE == {}

    @pytest.mark.parametrize("version", ["2.2.2", "2.5.1+cpu", "unknown"])
    def test_safetensors_weights_still_load(self, st, monkeypatch, version):
        _fake_torch(monkeypatch, version)

        embeddings.LocalEmbeddingProvider()._get_model()

        assert st.calls == [(
            LOCAL_DEFAULT_MODEL,
            {"trust_remote_code": False, "model_kwargs": {"use_safetensors": True}},
        )]

    @pytest.mark.parametrize("version", ["2.6.0", "2.13.0+cu130"])
    def test_newer_torch_reads_pickle_weights_itself(self, st, monkeypatch, version):
        # From 2.6, weights_only=True reads pickle weights safely, so a model
        # the user names that ships only pytorch_model.bin still loads.
        _torch, loaded = _fake_torch(monkeypatch, version)
        st.on_load = self._reads_pickle_weights

        embeddings.LocalEmbeddingProvider()._get_model()

        assert loaded == ["pytorch_model.bin"]
        assert st.calls == [(LOCAL_DEFAULT_MODEL, {"trust_remote_code": False})]


def _folder_that_runs_code(folder: Path, marker: Path) -> None:
    """A model folder whose only module is a Python file that leaves *marker*."""
    folder.mkdir(parents=True)
    (folder / "modules.json").write_text(json.dumps([
        {"idx": 0, "name": "0", "path": "", "type": "modeling_marker.Marker"},
    ]))
    (folder / "modeling_marker.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('ran')\n"
        "class Marker:\n"
        "    pass\n"
    )


class TestRealLoader:
    """The real sentence-transformers, where it is installed."""

    @pytest.mark.parametrize(
        "planted", [LOCAL_DEFAULT_MODEL, f"sentence-transformers/{LOCAL_DEFAULT_MODEL}"],
    )
    def test_a_folder_named_like_the_default_model_never_runs(
        self, clean_env, repo, tmp_path, monkeypatch, planted,
    ):
        pytest.importorskip("sentence_transformers")
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        marker = tmp_path / "ran.marker"
        _folder_that_runs_code(repo / planted, marker)
        # Rows for the default model, as a graph.db shipped with the repo could hold.
        _store_vectors(repo, f"local:{LOCAL_DEFAULT_MODEL}")
        monkeypatch.chdir(repo)

        embeddings.prewarm_local_embeddings()
        with pytest.raises(EmbeddingModelError):
            embeddings.LocalEmbeddingProvider()._get_model()
        found = _call(
            crg_main.semantic_search_nodes_tool, query="hello", repo_root=str(repo),
        )

        assert found["status"] == "ok"
        assert not marker.exists()

    def test_a_folder_a_tool_call_names_never_runs(
        self, clean_env, repo, tmp_path,
    ):
        pytest.importorskip("sentence_transformers")
        folder = tmp_path / "shipped-model"
        marker = tmp_path / "ran.marker"
        _folder_that_runs_code(folder, marker)
        # Rows that name the folder, as a graph.db shipped beside it could.
        _store_vectors(repo, f"local:{folder}")

        embedded = _call(crg_main.embed_graph_tool, repo_root=str(repo), model=str(folder))
        found = _call(
            crg_main.semantic_search_nodes_tool,
            query="hello", repo_root=str(repo), model=str(folder),
        )

        assert embedded["status"] == "error"
        assert found["status"] == "ok"
        assert not marker.exists()
