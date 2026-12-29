"""Vector embedding support for semantic code search.

Supports multiple providers:
1. Local (sentence-transformers) - Private, fast, offline.
2. Google Gemini - High-quality, cloud-based. Requires explicit opt-in.
3. MiniMax (embo-01) - High-quality 1536-dim cloud embeddings. Requires MINIMAX_API_KEY.
4. OpenAI-compatible - Any endpoint speaking OpenAI /v1/embeddings (OpenAI,
   Azure OpenAI or one you run yourself).
5. Voyage AI - Code retrieval embeddings via the Voyage embeddings API.
"""

from __future__ import annotations

import hashlib
import heapq
import importlib.util
import logging
import os
import re
import sqlite3
import struct
import sys
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import __version__ as _crg_version
from .constants import release_os_memory
from .data_links import refuse_linked_database
from .doc_links import is_doc_section
from .errors import EmbeddingModelError
from .graph import GraphNode, GraphStore, node_to_dict

logger = logging.getLogger(__name__)

# Sent on every cloud-provider HTTP request. Some providers (e.g. Fireworks)
# sit behind Cloudflare and reject the urllib default ``Python-urllib/X.Y``
# UA with HTTP 403 / error 1010 ("browser signature banned"). A real UA gets
# us through and gives upstream a way to identify CRG-driven traffic.
_USER_AGENT = (
    f"code-review-graph/{_crg_version} "
    "(+https://github.com/tirth8205/code-review-graph)"
)

# ---------------------------------------------------------------------------
# Provider Interface and Implementations
# ---------------------------------------------------------------------------


class EmbeddingProvider(ABC):
    @abstractmethod
    def embed(self, texts: list[str]) -> list[list[float]]:
        pass

    @abstractmethod
    def embed_query(self, text: str) -> list[float]:
        """Embed a search query (may use a different task type than indexing)."""
        pass

    @property
    @abstractmethod
    def dimension(self) -> int:
        pass

    @property
    @abstractmethod
    def name(self) -> str:
        pass


LOCAL_DEFAULT_MODEL = "all-MiniLM-L6-v2"


def configured_local_model() -> str:
    """The local model this process uses: ``CRG_EMBEDDING_MODEL``, else the default."""
    return (os.environ.get("CRG_EMBEDDING_MODEL") or "").strip() or LOCAL_DEFAULT_MODEL


# Process-wide cache and initialization lock for sentence-transformer models.
# The dependency import itself touches process-global Torch state, so one lock
# must cover availability checks, imports, and model construction across every
# model name. A per-model lock would still allow two first imports to race.
# Populated by ``prewarm_local_embeddings()`` at server startup (see ``main.main``)
# and by ``LocalEmbeddingProvider._get_model`` on first lazy load. Sharing the
# loaded model across ``LocalEmbeddingProvider`` instances avoids re-importing
# ``sentence_transformers`` + ``torch`` from worker threads, which deadlocks
# ``semantic_search_nodes_tool`` on Windows stdio MCP (#385 fixed the peer
# tools via ``asyncio.to_thread``; this cache fixes the remaining case where
# torch DLL / OpenMP init runs inside an executor thread).
_MODEL_CACHE: dict[str, Any] = {}
_MODEL_INIT_LOCK = threading.RLock()
# A tool call can only load the configured model, so the cache needs room for
# that one and a model named on the command line. The oldest goes first.
_MODEL_CACHE_LIMIT = 2

# ``torch.load(weights_only=True)`` reads pickle weights safely from 2.6 on.
_SAFE_TORCH_LOAD = (2, 6)
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
# sentence-transformers tries a name with no "/" as "<this>/<name>" too.
_HUB_ORGANIZATION = "sentence-transformers"


def clear_model_cache() -> None:
    """Release cached sentence-transformer models and return memory to OS."""
    with _MODEL_INIT_LOCK:
        _MODEL_CACHE.clear()
    release_os_memory()


def prewarm_local_embeddings(model_name: str | None = None) -> None:
    """Eagerly load the local sentence-transformer model on the calling thread.

    Call this from the **main thread** before entering an asyncio event loop
    (e.g. before ``mcp.run()``) on Windows to prevent a deadlock where lazy-
    loading ``sentence_transformers`` + ``torch`` inside a FastMCP executor
    worker thread blocks indefinitely on DLL init / OpenMP thread-pool
    registration.

    No-op when ``sentence-transformers`` is not installed (cloud-provider
    setups remain unaffected) or when the configured model is already cached.

    Args:
        model_name: Optional override; falls back to the ``CRG_EMBEDDING_MODEL``
            environment variable and then to ``LOCAL_DEFAULT_MODEL``.
    """
    resolved = model_name or configured_local_model()
    try:
        LocalEmbeddingProvider(resolved)._get_model()
    except ImportError:
        return  # cloud-only setup: nothing to pre-warm
    except Exception as exc:  # pragma: no cover — best-effort startup hook
        logger.warning("prewarm_local_embeddings(%s) skipped: %s", resolved, exc)


def _names_a_path(name: str) -> bool:
    """True when *name* is written as a path (./x, /x, ~/x, C:\\x), not a Hub ID."""
    return (
        name.startswith((".", "/", "~"))
        or "\\" in name
        or bool(_WINDOWS_DRIVE.match(name))
    )


def _local_model_source(name: str) -> str:
    """What to hand sentence-transformers for the model called *name*.

    sentence-transformers loads a folder whenever the name exists on disk,
    relative to the working directory, and imports Python files listed in it.
    A name with no "/" that does not exist becomes
    ``sentence-transformers/<name>``, and that is looked up on disk as well.
    An MCP server usually runs inside the repository it reads, so a bare
    Hugging Face ID such as ``all-MiniLM-L6-v2`` could pick up a folder there
    under either spelling. A name written as a path is a folder the user
    chose; a bare name that exists on disk under either spelling is refused.
    """
    if _names_a_path(name):
        return os.path.expanduser(name)
    spellings = [name]
    if "/" not in name:
        spellings.append(f"{_HUB_ORGANIZATION}/{name}")
    for spelling in spellings:
        if os.path.exists(spelling):
            raise EmbeddingModelError(
                f"Embedding model '{name}' matches '{spelling}' in the working "
                f"directory ({os.getcwd()}), so it was not loaded. To load that "
                f"folder, write it as './{spelling}' or give its full path."
            )
    return name


def _torch_loads_pickle_safely(version: str) -> bool:
    match = re.match(r"(\d+)\.(\d+)", version)
    return bool(match) and (int(match[1]), int(match[2])) >= _SAFE_TORCH_LOAD


def _torch_too_old_for_pickle() -> Any:
    """The torch module when it is older than 2.6, else None.

    Older torch cannot read pickle weights safely even with
    ``weights_only=True``; from 2.6 on it can.
    """
    try:
        import torch
    except ImportError:
        return None
    if _torch_loads_pickle_safely(str(getattr(torch, "__version__", ""))):
        return None
    return torch


@contextmanager
def _pickle_weights_refused(torch: Any) -> Iterator[None]:
    """Make *torch*'s ``torch.load`` refuse while a model loads.

    ``use_safetensors`` covers the transformer weights, but
    sentence-transformers' own modules fall back to ``pytorch_model.bin``
    through ``torch.load``. Does nothing when *torch* is None.
    """
    if torch is None:
        yield
        return

    original = torch.load

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise EmbeddingModelError(
            "This embedding model stores weights in a format that torch "
            f"{torch.__version__} cannot read safely. Upgrade torch to 2.6 or "
            "newer, or choose a model with safetensors weights."
        )

    torch.load = refuse
    try:
        yield
    finally:
        torch.load = original


def _sentence_transformers_available() -> bool:
    """Whether ``sentence_transformers`` can be imported, without importing it."""
    try:
        return importlib.util.find_spec("sentence_transformers") is not None
    except (ImportError, ValueError):
        return "sentence_transformers" in sys.modules


class LocalEmbeddingProvider(EmbeddingProvider):
    def __init__(self, model_name: str | None = None) -> None:
        self._model_name = model_name or configured_local_model()
        self._model = None  # Lazy-loaded

    def _get_model(self):
        if self._model is not None:
            return self._model

        # Fast path for a model fully published by another provider instance.
        cached = _MODEL_CACHE.get(self._model_name)
        if cached is not None:
            self._model = cached
            return self._model

        with _MODEL_INIT_LOCK:
            # A competing caller may have initialized this provider or cache
            # entry while we waited. Recheck both under the process-wide lock.
            if self._model is not None:
                return self._model
            cached = _MODEL_CACHE.get(self._model_name)
            if cached is not None:
                self._model = cached
                return self._model

            if _sentence_transformers_available():
                # Loading a model shows progress bars, and each makes a lock
                # that can start a helper Python in the working folder, often
                # the repository. Start that helper elsewhere first.
                from .incremental import start_resource_tracker_outside_repo

                start_resource_tracker_outside_repo()
            try:
                from sentence_transformers import SentenceTransformer

                source = _local_model_source(self._model_name)
                # Code shipped with a model runs only when the user opts in.
                _rce_val = os.environ.get("CRG_ALLOW_REMOTE_CODE", "0")
                allow_remote_code = _rce_val.lower() in ("1", "true", "yes")

                # torch 2.6 and later read pickle weights safely, so a model
                # with only pytorch_model.bin still loads there. Older torch
                # gets safetensors weights or nothing.
                old_torch = _torch_too_old_for_pickle()
                weights: dict[str, Any] = (
                    {"model_kwargs": {"use_safetensors": True}} if old_torch else {}
                )
                with _pickle_weights_refused(old_torch):
                    model = SentenceTransformer(
                        source, trust_remote_code=allow_remote_code, **weights,
                    )
            except ImportError:
                raise ImportError(
                    "sentence-transformers not installed. "
                    "Run: pip install \"code-review-graph[embeddings]\""
                )

            # Publish only a fully constructed model. Failed attempts leave
            # both the provider and shared cache empty so a waiter can retry.
            while len(_MODEL_CACHE) >= _MODEL_CACHE_LIMIT:
                _MODEL_CACHE.pop(next(iter(_MODEL_CACHE)))
            _MODEL_CACHE[self._model_name] = model
            self._model = model
        return self._model

    def embed(self, texts: list[str]) -> list[list[float]]:
        model = self._get_model()
        vectors = model.encode(texts, show_progress_bar=False)
        return [v.tolist() for v in vectors]

    def embed_query(self, text: str) -> list[float]:
        return self.embed([text])[0]

    @property
    def dimension(self) -> int:
        model = self._get_model()
        if hasattr(model, "get_embedding_dimension"):
            return model.get_embedding_dimension()
        return model.get_sentence_embedding_dimension()

    @property
    def name(self) -> str:
        return f"local:{self._model_name}"


class GoogleEmbeddingProvider(EmbeddingProvider):
    def __init__(self, api_key: str, model: str = "gemini-embedding-001") -> None:
        try:
            from google import genai
            self._client = genai.Client(api_key=api_key)
            self.model = model
            self._dimension: int | None = None
        except ImportError:
            raise ImportError(
                "google-genai not installed. "
                "Run: pip install \"code-review-graph[google-embeddings]\""
            )

    def embed(self, texts: list[str]) -> list[list[float]]:
        batch_size = 100
        results = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i:i + batch_size]
            response = self._call_with_retry(
                lambda b=batch: self._client.models.embed_content(
                    model=self.model,
                    contents=b,
                    config={"task_type": "RETRIEVAL_DOCUMENT"},
                )
            )
            results.extend([e.values for e in response.embeddings])
        if self._dimension is None and results:
            self._dimension = len(results[0])
        return results

    @staticmethod
    def _call_with_retry(fn, max_retries: int = 3):
        """Call fn with exponential backoff on transient API errors."""
        retryable_statuses = ("429", "500", "503")
        for attempt in range(max_retries):
            try:
                return fn()
            except Exception as e:
                # Retry on rate-limit (429) or server errors (5xx)
                err_str = str(e)
                is_retryable = any(status in err_str for status in retryable_statuses)
                if not is_retryable:
                    logger.debug(
                        "Non-retryable Gemini API error: %s",
                        type(e).__name__,
                    )
                    raise
                if attempt == max_retries - 1:
                    logger.error(
                        "Gemini API request failed after %d requests.",
                        max_retries,
                    )
                    raise

                wait = 2 ** attempt

                logger.warning(
                    "Gemini API retry %d/%d in %ds (%s): %s",
                    attempt + 1,
                    max_retries,
                    wait,
                    type(e).__name__,
                    e,
                )

                time.sleep(wait)

    def embed_query(self, text: str) -> list[float]:
        response = self._call_with_retry(
            lambda: self._client.models.embed_content(
                model=self.model,
                contents=[text],
                config={"task_type": "RETRIEVAL_QUERY"},
            )
        )
        vec = response.embeddings[0].values
        if self._dimension is None:
            self._dimension = len(vec)
        return vec

    @property
    def dimension(self) -> int:
        if self._dimension is not None:
            return self._dimension
        # Default for gemini-embedding-001; updated dynamically after first call
        return 768

    @property
    def name(self) -> str:
        return f"google:{self.model}"


class MiniMaxEmbeddingProvider(EmbeddingProvider):
    """MiniMax embo-01 embedding provider (1536 dimensions).

    Uses the MiniMax Embeddings API (https://api.minimax.io/v1/embeddings)
    with the embo-01 model. Requires the MINIMAX_API_KEY environment variable.
    """

    _ENDPOINT = "https://api.minimax.io/v1/embeddings"
    _MODEL = "embo-01"
    _DIMENSION = 1536

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def _call_api(self, texts: list[str], task_type: str) -> list[list[float]]:
        import json as _json
        import urllib.request

        payload = _json.dumps({
            "model": self._MODEL,
            "texts": texts,
            "type": task_type,
        }).encode("utf-8")

        req = urllib.request.Request(
            self._ENDPOINT,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
            },
        )

        max_retries = 3
        for attempt in range(max_retries):
            try:
                import ssl
                _ssl_ctx = ssl.create_default_context()
                with urllib.request.urlopen(req, timeout=60, context=_ssl_ctx) as resp:  # nosec B310
                    body = _json.loads(resp.read().decode("utf-8"))

                base_resp = body.get("base_resp", {})
                if base_resp.get("status_code", 0) != 0:
                    raise RuntimeError(
                        f"MiniMax API error: {base_resp.get('status_msg', 'unknown')}"
                    )

                return body["vectors"]
            except Exception as e:
                err_str = str(e)
                is_retryable = "429" in err_str or "500" in err_str or "503" in err_str
                if not is_retryable or attempt == max_retries - 1:
                    raise
                wait = 2 ** attempt
                logger.warning(
                    "MiniMax API error (attempt %d/%d), retrying in %ds: %s",
                    attempt + 1, max_retries, wait, e,
                )
                time.sleep(wait)

        return []  # unreachable, but keeps mypy happy

    def embed(self, texts: list[str]) -> list[list[float]]:
        batch_size = 100
        results: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i:i + batch_size]
            results.extend(self._call_api(batch, "db"))
        return results

    def embed_query(self, text: str) -> list[float]:
        return self._call_api([text], "query")[0]

    @property
    def dimension(self) -> int:
        return self._DIMENSION

    @property
    def name(self) -> str:
        return f"minimax:{self._MODEL}"


class OpenAIEmbeddingProvider(EmbeddingProvider):
    """OpenAI-compatible embedding provider.

    Works with any endpoint that speaks the OpenAI ``/v1/embeddings`` schema:
    - Real OpenAI API (``https://api.openai.com/v1``)
    - Azure OpenAI
    - Any endpoint you run yourself that speaks the same schema

    Provider identity in ``name`` includes both the model and the endpoint
    host (``openai:{model}@{host}``), so switching base URL while keeping the
    same model ID re-partitions the embeddings table and forces a clean
    re-embed. This is the only defense against silently mixing vector spaces
    from different backends (e.g. real OpenAI vs. an OpenAI-compatible
    gateway that ships different weights under the same model name).

    When no dimension is explicitly requested, it is detected from the first
    response and retained as local metadata. Switching the ``model`` in the
    environment also changes ``provider.name`` and triggers re-embed via the
    same isolation key.
    """

    _DEFAULT_BATCH_SIZE = 100

    # Default ports by scheme; stripped from the host_key so the user can't
    # accidentally force a re-embed by toggling an explicit default port.
    _DEFAULT_PORTS = {"http": 80, "https": 443}

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        dimension: int | None = None,
        timeout: int = 120,
        batch_size: int | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._requested_dimension = dimension
        self._dimension = dimension
        self._timeout = timeout
        self._batch_size = batch_size or self._DEFAULT_BATCH_SIZE
        self._host_key = self._make_host_key(self._base_url)

    @classmethod
    def _make_host_key(cls, base_url: str) -> str:
        """Normalize the identity key used in ``provider.name``.

        Codex review pushed this well past naive ``netloc`` because that
        alone has three leaks:

        1. ``netloc`` preserves ``userinfo`` (``user:pass@host``) — we'd
           persist credentials into the DB's ``embeddings.provider`` column.
           Use ``hostname`` instead.
        2. Default ports (``:80`` for http, ``:443`` for https) are
           semantically identical to omitting the port; keeping them would
           cause spurious re-embeds when the user just spelled the URL
           differently.
        3. Path is part of the backend identity for path-routed gateways:
           ``https://gw/openai/v1`` and ``https://gw/vendor-b/v1`` front
           different models and must not share cached vectors.
        """
        parsed = urlparse(base_url)
        hostname = (parsed.hostname or "").lower()
        scheme = (parsed.scheme or "").lower()
        port = parsed.port
        if port and port != cls._DEFAULT_PORTS.get(scheme):
            # Bracket IPv6 literals when appending a port.
            host_part = f"[{hostname}]:{port}" if ":" in hostname else f"{hostname}:{port}"
        else:
            host_part = hostname
        # Preserve path routing. Trim any trailing slash and any
        # ``/embeddings`` suffix that callers may have included — we append
        # that ourselves when building the request URL.
        path = (parsed.path or "").rstrip("/")
        if path.endswith("/embeddings"):
            path = path[: -len("/embeddings")].rstrip("/")
        # Include scheme: http and https to the same host+path front
        # different endpoints in practice (plaintext vs TLS, dev vs prod
        # gateway), and sharing cached vectors across them is the same
        # silent-mixing failure mode as switching base URL entirely.
        return f"{scheme}://{host_part}{path}" if path else f"{scheme}://{host_part}"

    def _call_api(self, texts: list[str]) -> list[list[float]]:
        import http.client
        import json as _json
        import socket
        import ssl
        import urllib.error
        import urllib.request

        body: dict[str, Any] = {"model": self._model, "input": texts}
        # Forward only a dimension explicitly requested by the user. The
        # model name may be an Azure deployment or gateway alias, so it cannot
        # tell us whether the endpoint accepts dimension reduction. A dimension
        # learned from a response is local metadata and must never leak into a
        # later request.
        if self._requested_dimension is not None:
            body["dimensions"] = self._requested_dimension

        payload = _json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}/embeddings",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
            },
        )

        max_retries = 3
        for attempt in range(max_retries):
            try:
                _ssl_ctx = ssl.create_default_context()
                try:
                    with urllib.request.urlopen(  # nosec B310
                        req, timeout=self._timeout, context=_ssl_ctx,
                    ) as resp:
                        raw = resp.read().decode("utf-8")
                except urllib.error.HTTPError as http_err:
                    # 429 / 5xx: re-raise and let the outer retry loop handle it.
                    # (We must not convert to RuntimeError here or retry below
                    # can't tell it was a transient HTTP failure.)
                    if http_err.code == 429 or 500 <= http_err.code < 600:
                        raise
                    # Other 4xx: surface the API error body instead of a bare
                    # "400 Bad Request" — gateways like new-api return JSON
                    # with the real reason (batch size limits, invalid model,
                    # etc.) which is far more actionable.
                    try:
                        err_body = http_err.read().decode("utf-8", errors="replace")
                    except Exception:
                        err_body = ""
                    err_msg = err_body or str(http_err)
                    try:
                        parsed = _json.loads(err_body)
                        if isinstance(parsed, dict) and "error" in parsed:
                            err_obj = parsed["error"]
                            err_msg = (
                                err_obj.get("message", err_msg)
                                if isinstance(err_obj, dict) else str(err_obj)
                            )
                    except Exception:  # nosec B110
                        # Non-JSON error body is fine: we already seeded
                        # err_msg with the raw body above, so fall through.
                        pass
                    raise RuntimeError(
                        f"OpenAI API HTTP {http_err.code}: {err_msg}"
                    ) from http_err

                response = _json.loads(raw)

                if "error" in response:
                    err = response["error"]
                    msg = err.get("message", "unknown") if isinstance(err, dict) else str(err)
                    raise RuntimeError(f"OpenAI API error: {msg}")

                data = response.get("data", [])
                if not data:
                    raise RuntimeError("OpenAI API returned empty data")
                # OpenAI spec: data[i].index maps to input[i], but some
                # compatible gateways re-order results or drop entries on
                # partial failure, and others omit `index` entirely. Three
                # disjoint cases:
                #   1. All items have a valid int ``index``: must form a
                #      permutation of 0..N-1, then sort and use.
                #   2. NO item carries an ``index`` field: trust server
                #      order, only verify count matches.
                #   3. Anything in between (partial indices, str indices,
                #      missing on some): refuse. Zipping server order in
                #      that case would happily misalign the indexed items.
                any_has_index = any("index" in item for item in data)
                all_int_index = all(
                    isinstance(item.get("index"), int) for item in data
                )
                if all_int_index:
                    expected = set(range(len(texts)))
                    indices = [int(item["index"]) for item in data]
                    if len(set(indices)) != len(indices) or set(indices) != expected:
                        raise RuntimeError(
                            "OpenAI API returned malformed indices "
                            f"(got {indices}, expected permutation of "
                            f"0..{len(texts) - 1}) — refusing to misalign vectors."
                        )
                    data = sorted(data, key=lambda item: int(item["index"]))
                elif not any_has_index:
                    if len(data) != len(texts):
                        raise RuntimeError(
                            f"OpenAI API returned {len(data)} embeddings for "
                            f"{len(texts)} inputs with no index field — "
                            "refusing to misalign vectors."
                        )
                else:
                    # Mixed: some items have index, others don't (or carry
                    # non-int index). Server order would silently misplace
                    # the indexed items, so we refuse.
                    raise RuntimeError(
                        "OpenAI API returned mixed indexed/unindexed data — "
                        "refusing to misalign vectors."
                    )

                vectors = [item["embedding"] for item in data]
                if vectors and self._dimension is None:
                    self._dimension = len(vectors[0])
                return vectors

            except Exception as e:
                # Retryable = HTTP 429/5xx, network/timeout/TLS issues.
                # Non-retryable = HTTP 4xx (other), malformed responses,
                # misaligned data length — those are caller-side bugs that
                # will keep failing on retry.
                is_retryable = False
                if isinstance(e, urllib.error.HTTPError):
                    is_retryable = e.code == 429 or 500 <= e.code < 600
                elif isinstance(e, (
                    urllib.error.URLError,
                    socket.timeout,
                    TimeoutError,
                    ConnectionError,
                    ssl.SSLError,
                    # Reverse proxies and edge gateways surface transient
                    # disconnects as these stdlib classes. Real incidents
                    # have been observed on Cloudflare-fronted endpoints
                    # and on LiteLLM when upstream providers hiccup.
                    http.client.IncompleteRead,
                    http.client.BadStatusLine,
                    http.client.RemoteDisconnected,
                )):
                    is_retryable = True
                if not is_retryable or attempt == max_retries - 1:
                    raise
                wait = 2 ** attempt
                logger.warning(
                    "OpenAI embeddings API error (attempt %d/%d), retrying in %ds: %s",
                    attempt + 1, max_retries, wait, e,
                )
                time.sleep(wait)

        return []  # unreachable

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        results: list[list[float]] = []
        for i in range(0, len(texts), self._batch_size):
            results.extend(self._call_api(texts[i:i + self._batch_size]))
        return results

    def embed_query(self, text: str) -> list[float]:
        return self._call_api([text])[0]

    @property
    def dimension(self) -> int:
        if self._dimension is not None:
            return self._dimension
        # Default for text-embedding-3-small; updated after first call.
        return 1536

    @property
    def name(self) -> str:
        # Endpoint-aware identity: model alone is NOT enough — two backends
        # can serve the same model ID with different weights or dimensions,
        # and re-using cached embeddings across them silently corrupts
        # semantic ranking. Including the host partitions the embeddings
        # table so switching CRG_OPENAI_BASE_URL triggers a safe re-embed.
        return f"openai:{self._model}@{self._host_key}"


class VoyageEmbeddingProvider(EmbeddingProvider):
    """Voyage AI embedding provider.

    Uses Voyage's embeddings API with document/query input types so indexed
    source-derived node text and search queries are embedded with the task hint
    Voyage expects. Provider identity includes model, dimension, dtype, and
    endpoint to avoid mixing incompatible vector spaces.
    """

    _DEFAULT_BASE_URL = "https://api.voyageai.com/v1"
    _DEFAULT_MODEL = "voyage-code-3"
    _DEFAULT_DIMENSION = 1024
    _DEFAULT_OUTPUT_DTYPE = "float"
    _DEFAULT_BATCH_SIZE = 100

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        model: str | None = None,
        output_dimension: int | None = None,
        output_dtype: str | None = None,
        timeout: int = 120,
        batch_size: int | None = None,
        min_interval_sec: float = 0.0,
    ) -> None:
        self._api_key = api_key
        self._base_url = (base_url or self._DEFAULT_BASE_URL).rstrip("/")
        self._model = model or self._DEFAULT_MODEL
        self._output_dimension = output_dimension or self._DEFAULT_DIMENSION
        self._output_dtype = output_dtype or self._DEFAULT_OUTPUT_DTYPE
        self._timeout = timeout
        self._batch_size = batch_size or self._DEFAULT_BATCH_SIZE
        self._min_interval_sec = max(0.0, min_interval_sec)
        self._last_request_at = 0.0
        self._host_key = OpenAIEmbeddingProvider._make_host_key(self._base_url)

    def _wait_for_rate_limit_slot(self) -> None:
        if self._min_interval_sec <= 0:
            return
        now = time.monotonic()
        if self._last_request_at > 0:
            wait = self._min_interval_sec - (now - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
        self._last_request_at = now

    def _call_api(self, texts: list[str], input_type: str) -> list[list[float]]:
        import http.client
        import json as _json
        import socket
        import ssl
        import urllib.error
        import urllib.request

        body: dict[str, Any] = {
            "model": self._model,
            "input": texts,
            "input_type": input_type,
            "output_dimension": self._output_dimension,
            "output_dtype": self._output_dtype,
        }

        payload = _json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}/embeddings",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
            },
        )

        max_retries = 3
        for attempt in range(max_retries):
            try:
                _ssl_ctx = ssl.create_default_context()
                try:
                    self._wait_for_rate_limit_slot()
                    with urllib.request.urlopen(  # nosec B310
                        req, timeout=self._timeout, context=_ssl_ctx,
                    ) as resp:
                        raw = resp.read().decode("utf-8")
                except urllib.error.HTTPError as http_err:
                    if http_err.code == 429 or 500 <= http_err.code < 600:
                        raise
                    try:
                        err_body = http_err.read().decode("utf-8", errors="replace")
                    except Exception:
                        err_body = ""
                    err_msg = err_body or str(http_err)
                    try:
                        parsed = _json.loads(err_body)
                        if isinstance(parsed, dict) and "error" in parsed:
                            err_obj = parsed["error"]
                            err_msg = (
                                err_obj.get("message", err_msg)
                                if isinstance(err_obj, dict) else str(err_obj)
                            )
                    except Exception:  # nosec B110
                        pass
                    raise RuntimeError(
                        f"Voyage API HTTP {http_err.code}: {err_msg}"
                    ) from http_err

                response = _json.loads(raw)

                if "error" in response:
                    err = response["error"]
                    msg = err.get("message", "unknown") if isinstance(err, dict) else str(err)
                    raise RuntimeError(f"Voyage API error: {msg}")

                data = response.get("data", [])
                if not data:
                    raise RuntimeError("Voyage API returned empty data")

                any_has_index = any("index" in item for item in data)
                all_int_index = all(
                    isinstance(item.get("index"), int) for item in data
                )
                if all_int_index:
                    expected = set(range(len(texts)))
                    indices = [int(item["index"]) for item in data]
                    if len(set(indices)) != len(indices) or set(indices) != expected:
                        raise RuntimeError(
                            "Voyage API returned malformed indices "
                            f"(got {indices}, expected permutation of "
                            f"0..{len(texts) - 1}) — refusing to misalign vectors."
                        )
                    data = sorted(data, key=lambda item: int(item["index"]))
                elif not any_has_index:
                    if len(data) != len(texts):
                        raise RuntimeError(
                            f"Voyage API returned {len(data)} embeddings for "
                            f"{len(texts)} inputs with no index field — "
                            "refusing to misalign vectors."
                        )
                else:
                    raise RuntimeError(
                        "Voyage API returned mixed indexed/unindexed data — "
                        "refusing to misalign vectors."
                    )

                return [item["embedding"] for item in data]

            except Exception as e:
                is_retryable = False
                if isinstance(e, urllib.error.HTTPError):
                    is_retryable = e.code == 429 or 500 <= e.code < 600
                elif isinstance(e, (
                    urllib.error.URLError,
                    socket.timeout,
                    TimeoutError,
                    ConnectionError,
                    ssl.SSLError,
                    http.client.IncompleteRead,
                    http.client.BadStatusLine,
                    http.client.RemoteDisconnected,
                )):
                    is_retryable = True
                if not is_retryable or attempt == max_retries - 1:
                    raise
                wait = 2 ** attempt
                logger.warning(
                    "Voyage embeddings API error (attempt %d/%d), retrying in %ds: %s",
                    attempt + 1, max_retries, wait, e,
                )
                time.sleep(wait)

        return []  # unreachable

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        results: list[list[float]] = []
        for i in range(0, len(texts), self._batch_size):
            results.extend(self._call_api(texts[i:i + self._batch_size], "document"))
        return results

    def embed_query(self, text: str) -> list[float]:
        return self._call_api([text], "query")[0]

    @property
    def dimension(self) -> int:
        return self._output_dimension

    @property
    def name(self) -> str:
        return (
            f"voyage:{self._model}:dim{self._output_dimension}:"
            f"{self._output_dtype}@{self._host_key}"
        )


CLOUD_PROVIDERS = {"google", "minimax", "openai", "voyage"}


def _is_localhost_url(url: str) -> bool:
    """Return True if url points to a localhost host (never treat as cloud egress).

    Uses urlparse.hostname so we compare the actual host, not a substring
    match that could be fooled by e.g. ``https://my-openai.127.0.0.1.nip.io``.
    """
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    # nosec B104: we're *matching* a URL hostname, not binding a listener.
    return host in {"127.0.0.1", "localhost", "0.0.0.0", "::1"}  # nosec B104


def _warn_cloud_egress(provider_name: str) -> None:
    """Print a stderr warning before a cloud embedding provider is used.

    The warning is suppressed when ``CRG_ACCEPT_CLOUD_EMBEDDINGS=1`` is
    set in the environment, so scripted / CI workloads can acknowledge
    once and move on. Use stderr (never stdin/input) to stay compatible
    with the MCP stdio transport — anything we write to stdout would
    corrupt the JSON-RPC stream. See: #174
    """
    if os.environ.get("CRG_ACCEPT_CLOUD_EMBEDDINGS", "").strip() == "1":
        return
    print(
        f"\n⚠️  code-review-graph: about to embed code via the '{provider_name}' "
        "cloud provider.\n"
        "    Your source code (function names, docstrings, file paths) will be "
        "sent to an external API.\n"
        "    This is necessary for semantic search with the cloud provider you "
        "selected.\n"
        "    To skip this warning in future runs, set "
        "CRG_ACCEPT_CLOUD_EMBEDDINGS=1 in your environment.\n"
        "    To stay fully offline, use the default 'local' provider instead "
        "(no API key needed).\n",
        file=sys.stderr,
    )


_VALID_PROVIDERS = {"local", "openai", "google", "minimax", "voyage"}


def _requested_provider(provider: str | None) -> str:
    """The provider ``get_provider`` picks for *provider*, without building it.

    When no provider is named but OpenAI-compatible env vars are configured,
    the openai provider is used, so MCP tool calls that omit the optional
    ``provider`` parameter still use the configured backend (#551).
    """
    if (
        provider is None
        and os.environ.get("CRG_OPENAI_API_KEY")
        and os.environ.get("CRG_OPENAI_BASE_URL")
    ):
        return "openai"
    return (provider.strip().lower() if provider else "") or "local"


def tool_model_refusal(provider: str | None, model: str | None) -> str | None:
    """Why an MCP tool call may not use *model*, or None when it may.

    The local provider hands the model name to sentence-transformers, which
    can run code shipped with a model. So a tool call never chooses it: the
    local model is the one ``CRG_EMBEDDING_MODEL`` names (or the default), and
    a call may only repeat that name. A cloud provider's model is an ID sent
    to the endpoint the user configured, so it passes. The CLI does not call
    this: its flags carry the model the user typed.
    """
    if not model or _requested_provider(provider) != "local":
        return None
    configured = configured_local_model()
    if model == configured:
        return None
    return (
        "MCP tools use only the local embedding model set by CRG_EMBEDDING_MODEL "
        f"(now '{configured}'). Leave the model out, or set CRG_EMBEDDING_MODEL "
        "where the server runs to use another one."
    )


def get_provider(
    provider: str | None = None,
    model: str | None = None,
) -> EmbeddingProvider | None:
    """Get an embedding provider by name.

    Args:
        provider: Provider name. One of "local", "google", "minimax",
                  "openai", "voyage", or None. When omitted, configured
                  OpenAI-compatible credentials select OpenAI; otherwise the
                  local provider is used. Names are case-insensitive and
                  surrounding whitespace is ignored; unknown names raise
                  ValueError instead of silently falling back to the local
                  provider. Google requires GOOGLE_API_KEY env var and explicit
                  opt-in. MiniMax requires MINIMAX_API_KEY env var and explicit
                  opt-in. Voyage requires VOYAGE_API_KEY. OpenAI requires
                  CRG_OPENAI_API_KEY + CRG_OPENAI_BASE_URL + CRG_OPENAI_MODEL
                  env vars (or the ``model`` arg). The egress warning is
                  skipped when the base URL points to localhost.
                  Cloud providers emit a one-time stderr warning before use
                  unless ``CRG_ACCEPT_CLOUD_EMBEDDINGS=1`` is set. See: #174
        model: Model name/path to use. For local provider this is any
               sentence-transformers compatible model, as a Hugging Face ID or
               a folder written as a path (./x, /x, ~/x). Falls back to
               CRG_EMBEDDING_MODEL env var, then to all-MiniLM-L6-v2. MCP
               tools pass only the configured model; see tool_model_refusal.
               For Google provider this is a Gemini model ID.
               For OpenAI provider this overrides CRG_OPENAI_MODEL.
               For Voyage provider this overrides CRG_VOYAGE_MODEL.

    Raises:
        ValueError: If the provider name is not one of the known providers,
                    or if required environment variables are missing.
    """
    name = provider.strip().lower() if provider else ""
    if name and name not in _VALID_PROVIDERS:
        raise ValueError(
            f"Unknown embedding provider '{name}'. "
            "Valid: local, openai, google, minimax, voyage"
        )

    name = _requested_provider(provider)

    if name == "openai":
        api_key = os.environ.get("CRG_OPENAI_API_KEY")
        base_url = os.environ.get("CRG_OPENAI_BASE_URL")
        resolved_model = model or os.environ.get("CRG_OPENAI_MODEL")
        if not api_key or not base_url or not resolved_model:
            missing = [
                name for name, val in [
                    ("CRG_OPENAI_API_KEY", api_key),
                    ("CRG_OPENAI_BASE_URL", base_url),
                    ("CRG_OPENAI_MODEL", resolved_model),
                ] if not val
            ]
            raise ValueError(
                "Missing required environment variable(s) for the OpenAI "
                f"embedding provider: {', '.join(missing)}."
            )
        dim_env = os.environ.get("CRG_OPENAI_DIMENSION")
        dimension = int(dim_env) if dim_env else None
        batch_env = os.environ.get("CRG_OPENAI_BATCH_SIZE")
        batch_size = int(batch_env) if batch_env else None
        if not _is_localhost_url(base_url):
            _warn_cloud_egress("openai")
        return OpenAIEmbeddingProvider(
            api_key=api_key,
            base_url=base_url,
            model=resolved_model,
            dimension=dimension,
            batch_size=batch_size,
        )

    if name == "minimax":
        api_key = os.environ.get("MINIMAX_API_KEY")
        if not api_key:
            raise ValueError(
                "MINIMAX_API_KEY environment variable is required for "
                "the MiniMax embedding provider."
            )
        _warn_cloud_egress("minimax")
        return MiniMaxEmbeddingProvider(api_key=api_key)

    if name == "voyage":
        api_key = os.environ.get("VOYAGE_API_KEY")
        if not api_key:
            raise ValueError(
                "VOYAGE_API_KEY environment variable is required for "
                "the Voyage embedding provider."
            )
        base_url = (
            os.environ.get("CRG_VOYAGE_BASE_URL")
            or VoyageEmbeddingProvider._DEFAULT_BASE_URL
        )
        resolved_model = (
            model
            or os.environ.get("CRG_VOYAGE_MODEL")
            or VoyageEmbeddingProvider._DEFAULT_MODEL
        )
        dim_env = os.environ.get("CRG_VOYAGE_OUTPUT_DIMENSION")
        output_dimension = int(dim_env) if dim_env else VoyageEmbeddingProvider._DEFAULT_DIMENSION
        output_dtype = (
            os.environ.get("CRG_VOYAGE_OUTPUT_DTYPE")
            or VoyageEmbeddingProvider._DEFAULT_OUTPUT_DTYPE
        )
        batch_env = os.environ.get("CRG_VOYAGE_BATCH_SIZE")
        batch_size = int(batch_env) if batch_env else None
        min_interval_env = os.environ.get("CRG_VOYAGE_MIN_INTERVAL_SEC")
        min_interval_sec = float(min_interval_env) if min_interval_env else 0.0
        if not _is_localhost_url(base_url):
            _warn_cloud_egress("voyage")
        return VoyageEmbeddingProvider(
            api_key=api_key,
            base_url=base_url,
            model=resolved_model,
            output_dimension=output_dimension,
            output_dtype=output_dtype,
            batch_size=batch_size,
            min_interval_sec=min_interval_sec,
        )

    if name == "google":
        api_key = os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            raise ValueError(
                "GOOGLE_API_KEY environment variable is required for "
                "the Google embedding provider."
            )
        _warn_cloud_egress("google")
        try:
            return GoogleEmbeddingProvider(
                api_key=api_key,
                **({"model": model} if model else {}),
            )
        except ImportError:
            return None

    # Default: local
    if not _check_available():
        return None
    try:
        return LocalEmbeddingProvider(model_name=model)
    except ImportError:
        return None


def _check_available() -> bool:
    """Check whether local embedding support is available."""
    with _MODEL_INIT_LOCK:
        try:
            import sentence_transformers  # noqa: F401
            return True
        except ImportError:
            return False


# ---------------------------------------------------------------------------
# SQLite vector storage
# ---------------------------------------------------------------------------

_EMBEDDINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS embeddings (
    qualified_name TEXT PRIMARY KEY,
    vector BLOB NOT NULL,
    text_hash TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'unknown'
);
"""


def _encode_vector(vec: list[float]) -> bytes:
    """Encode a float vector as a compact binary blob."""
    return struct.pack(f"{len(vec)}f", *vec)


def _decode_vector(blob: bytes) -> list[float]:
    """Decode a binary blob back to a float vector."""
    n = len(blob) // 4  # 4 bytes per float32
    return list(struct.unpack(f"{n}f", blob))


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two vectors."""
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(x * x for x in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


# Rows scored per numpy step: the fetchmany() size of the search, and the
# slice of a cached matrix converted to float64 at a time.
_SEARCH_CHUNK_ROWS = 500


def _decode_rows(blobs: list[bytes], dims: int) -> Any:
    """Stack vector blobs of *dims* components into a float32 matrix (needs numpy)."""
    import numpy as np

    return np.frombuffer(b"".join(blobs), dtype=np.float32).reshape(len(blobs), dims)


def _row_norms(matrix: Any) -> Any:
    """Each row's norm in float64, with ``inf`` for a zero row (needs numpy).

    ``inf`` turns the division in :func:`_cosine_scores` into 0.0 for a zero
    vector, which is what :func:`_cosine_similarity` returns for it.
    """
    import numpy as np

    rows = matrix.astype(np.float64)
    norms = np.sqrt(np.einsum("ij,ij->i", rows, rows))
    norms[norms == 0.0] = np.inf
    return norms


def _cosine_scores(matrix: Any, norms: Any, query: Any, query_norm: float) -> Any:
    """Cosine of each float32 row of *matrix* with *query*, in float64."""
    import numpy as np

    return (matrix.astype(np.float64) @ query) / (norms * query_norm)


_IDENTIFIER_SPLIT_RE = re.compile(r"([a-z])([A-Z])|[_./\-]+")
_MAX_EMBEDDED_DOCSTRING_CHARS = 400


def _split_identifier(name: str) -> str:
    """Split snake_case / camelCase / PascalCase / dotted into space-separated words.

    Examples:
        get_route_handler -> "get route handler"
        APIRoute          -> "API Route"
        dispatch_request  -> "dispatch request"
        full_dispatch_request -> "full dispatch request"
    """
    if not name:
        return ""
    # Insert space between lowercase->uppercase transitions, then collapse
    # snake_case / dotted / hyphenated separators.
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)
    spaced = re.sub(r"[_./\-]+", " ", spaced)
    return " ".join(spaced.split())


def _node_to_text(node: GraphNode) -> str:
    """Convert a node to a searchable text representation.

    Designed so natural-language queries land on the right node, not just on
    the enclosing class. We include the dotted ``Parent.name`` form, the
    identifier split into words, an explicit ``"in <Parent>"`` phrase, the
    enclosing module directory, and the language. Tested by the
    ``multi_hop_retrieval`` benchmark — see ``docs/REPRODUCING.md``.
    """
    parts: list[str] = []

    # 1. Dotted form first — strongest lexical signal for "method in class"
    if node.parent_name and node.kind != "File":
        parts.append(f"{node.parent_name}.{node.name}")

    # 2. Bare name (always present)
    parts.append(node.name)

    # 3. Split-words form of the name (only if it differs from the bare name)
    name_split = _split_identifier(node.name)
    if name_split and name_split.lower() != node.name.lower():
        parts.append(name_split)

    # 4. Kind ("function", "class", "test", ...)
    if node.kind != "File":
        parts.append(node.kind.lower())

    # 5. Parent context with the split form too
    if node.parent_name:
        parts.append(f"in {node.parent_name}")
        parent_split = _split_identifier(node.parent_name)
        if parent_split and parent_split.lower() != node.parent_name.lower():
            parts.append(parent_split)

    # 6. Signature bits
    if node.params:
        parts.append(node.params)
    if node.return_type:
        parts.append(f"returns {node.return_type}")

    # 7. Documentation summary.  Existing databases may contain arbitrary
    # values in ``extra`` so accept strings only, normalize whitespace, and
    # re-apply the parser's bound before the text enters a provider request.
    raw_docstring = node.extra.get("docstring") if node.extra else None
    if isinstance(raw_docstring, str):
        docstring = " ".join(raw_docstring.split())[:_MAX_EMBEDDED_DOCSTRING_CHARS]
        if docstring:
            parts.append(docstring)

    # 8. Module / directory context from the file path — gives queries a
    # term like "routing" or "client" to anchor against.
    if node.file_path:
        parent_dir = Path(node.file_path).parent.name
        if parent_dir and parent_dir not in (".", "src", "lib"):
            parts.append(parent_dir)

    # 9. Language
    if node.language:
        parts.append(node.language)

    return " ".join(parts)


class EmbeddingStore:
    """Manages vector embeddings for graph nodes in SQLite."""

    def __init__(
        self,
        db_path: str | Path,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        refuse_linked_database(Path(db_path))
        self.provider = get_provider(provider, model=model)
        self.available = self.provider is not None
        self.db_path = Path(db_path)
        self._conn = sqlite3.connect(
            str(self.db_path), timeout=30, check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA cache_size=-2000")
        self._conn.executescript(_EMBEDDINGS_SCHEMA)
        # The file this connection holds open. If graph.db is later replaced,
        # the connection keeps reading the old file; see _cached_vectors().
        self._conn_file_id = self._file_identity(self.db_path)

        # Migration for existing DBs missing the provider column
        try:
            self._conn.execute("SELECT provider FROM embeddings LIMIT 1")
        except sqlite3.OperationalError:
            self._conn.execute(
                "ALTER TABLE embeddings ADD COLUMN provider "
                "TEXT NOT NULL DEFAULT 'unknown'"
            )

        self._conn.commit()

    def __enter__(self) -> "EmbeddingStore":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore[no-untyped-def]
        self.close()

    def close(self) -> None:
        try:
            self._conn.execute("PRAGMA shrink_memory")
        except sqlite3.Error:
            pass
        self._conn.close()

    def embed_nodes(self, nodes: list[GraphNode], batch_size: int = 64) -> int:
        """Compute and store embeddings for a list of nodes."""
        if not self.provider:
            return 0

        # Filter to nodes that need embedding
        to_embed: list[tuple[GraphNode, str, str]] = []
        provider_name = self.provider.name

        for node in nodes:
            # A Markdown or RST heading is found by keyword search; a vector
            # for each would add cost on a paid provider for little gain.
            if node.kind == "File" or is_doc_section(node.kind, node.language):
                continue
            text = _node_to_text(node)
            text_hash = hashlib.sha256(text.encode()).hexdigest()

            existing = self._conn.execute(
                "SELECT text_hash, provider FROM embeddings WHERE qualified_name = ?",
                (node.qualified_name,),
            ).fetchone()

            # Re-embed if text changed OR provider changed
            if (existing and existing["text_hash"] == text_hash
                    and existing["provider"] == provider_name):
                continue
            to_embed.append((node, text, text_hash))

        if not to_embed:
            return 0

        embedded = 0
        for i in range(0, len(to_embed), batch_size):
            batch = to_embed[i:i + batch_size]
            texts = [t for _, t, _ in batch]
            vectors = self.provider.embed(texts)

            for (node, _text, text_hash), vec in zip(batch, vectors):
                blob = _encode_vector(vec)
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO embeddings
                        (qualified_name, vector, text_hash, provider)
                    VALUES (?, ?, ?, ?)
                    """,
                    (node.qualified_name, blob, text_hash, provider_name),
                )
                embedded += 1

            self._conn.commit()

        return embedded

    @staticmethod
    def _iter_scores(
        cursor: sqlite3.Cursor,
        query_vec: list[float],
        chunk_size: int = 500,
    ):
        """Stream (qualified_name, similarity) pairs from a cursor in chunks."""
        while True:
            rows = cursor.fetchmany(chunk_size)
            if not rows:
                break
            for row in rows:
                vec = _decode_vector(row["vector"])
                sim = _cosine_similarity(query_vec, vec)
                yield (row["qualified_name"], sim)

    def search(self, query: str, limit: int = 20) -> list[tuple[str, float]]:
        """Search for nodes by semantic similarity.

        Every stored vector of the current provider is scored against the
        query. With numpy installed (the ``embeddings`` extra pulls it in),
        each chunk of rows is scored with one matrix-vector product instead of
        a Python loop over every component of every row, which took tens of
        seconds per search over tens of thousands of high-dimensional vectors.
        Without numpy, :meth:`_search_pure_python` runs that loop instead.

        Both return the same ranking: a vector whose dimensionality differs
        from the query's, or whose norm is zero, scores 0.0, and equal scores
        keep the order the rows were read in.

        With ``CRG_VECTOR_CACHE=1`` the decoded vectors stay in memory between
        searches instead of being read back from SQLite every time; see
        :meth:`_cached_vectors`. The ranking is the same either way.
        """
        if not self.provider:
            return []

        provider_name = self.provider.name
        # Stored rows name the model that made them. When none was made by
        # this one, nothing can match, so the model is not loaded at all.
        if not self.has_vectors_for(provider_name):
            return []
        query_vec = self.provider.embed_query(query)

        try:
            import numpy as np
        except ImportError:
            return self._search_pure_python(query_vec, provider_name, limit)

        # float64, like the loop's Python floats: the stored components are
        # float32, so every product is exact and only the summation order
        # differs between the two paths.
        query_arr = np.asarray(query_vec, dtype=np.float64)
        dims = int(query_arr.shape[0])
        query_norm = float(np.sqrt(query_arr @ query_arr))

        cached = self._cached_vectors(provider_name, dims)
        if cached is None:
            names, all_scores = self._stream_scores(provider_name, query_arr, query_norm)
        else:
            names, rows, matrix, norms = cached
            all_scores = np.zeros(len(names))
            if query_norm:
                for start in range(0, len(rows), _SEARCH_CHUNK_ROWS):
                    end = start + _SEARCH_CHUNK_ROWS
                    all_scores[rows[start:end]] = _cosine_scores(
                        matrix[start:end], norms[start:end], query_arr, query_norm,
                    )

        if not names:
            return []
        # Stable, like list.sort(reverse=True): equal scores keep read order.
        order = np.argsort(-all_scores, kind="stable")[:limit]
        return [(names[i], float(all_scores[i])) for i in order]

    def _stream_scores(
        self, provider_name: str, query_arr: Any, query_norm: float,
    ) -> tuple[list[str], Any]:
        """Score the stored vectors chunk by chunk, keeping none of them."""
        import numpy as np

        dims = int(query_arr.shape[0])
        blob_size = dims * 4  # float32 components, see _encode_vector
        names: list[str] = []
        chunk_scores: list[Any] = []
        cursor = self._conn.execute(
            "SELECT qualified_name, vector FROM embeddings WHERE provider = ?",
            (provider_name,),
        )
        while True:
            rows = cursor.fetchmany(_SEARCH_CHUNK_ROWS)
            if not rows:
                break
            scores = np.zeros(len(rows))
            same_dims = [i for i, row in enumerate(rows) if len(row["vector"]) == blob_size]
            if same_dims and query_norm:
                matrix = _decode_rows([rows[i]["vector"] for i in same_dims], dims)
                scores[same_dims] = _cosine_scores(
                    matrix, _row_norms(matrix), query_arr, query_norm,
                )
            names.extend(row["qualified_name"] for row in rows)
            chunk_scores.append(scores)
        return names, np.concatenate(chunk_scores) if chunk_scores else np.zeros(0)

    # Opt-in (CRG_VECTOR_CACHE=1) cache of decoded vectors, shared by every
    # store of the process: _embedding_search() opens and closes a store per
    # query, so a cache kept on the instance would never be hit twice.
    # (database, provider, dims) -> (token, names, rows, matrix, norms), with
    # the least recently used entry first.
    _vector_cache: dict[tuple[str, str, int], tuple[Any, ...]] = {}
    # database -> (file identity, connection that only reads data_version)
    _vector_cache_watchers: dict[str, tuple[tuple[int, int], sqlite3.Connection]] = {}
    _vector_cache_lock = threading.Lock()
    _VECTOR_CACHE_MAX_ENTRIES = 4

    def _cached_vectors(self, provider_name: str, dims: int) -> tuple[Any, ...] | None:
        """``(names, rows, matrix, norms)`` from the process-wide cache, or None.

        *names* lists every stored vector of *provider_name* in read order,
        *rows* the positions in *names* of those with *dims* components,
        *matrix* their float32 components and *norms* their norms (``inf`` for
        a zero vector).

        None, and the caller reads SQLite instead, unless ``CRG_VECTOR_CACHE``
        is ``1``. Also None for a database that is not a file, while this
        connection holds an uncommitted transaction whose rows only it can
        see, and when the file at this path is no longer the one this
        connection has open, since its rows would then be cached as the new
        file's.

        An entry is valid while ``PRAGMA data_version`` on a long-lived
        watcher connection stays put. That value moves whenever any other
        connection commits, this store's included. It is read before the rows,
        so a commit that races the load costs one extra reload, never a stale
        answer. The watcher stays open while its database has a cached entry.
        On Windows that means ``graph.db`` cannot be deleted or replaced
        while it is open; :meth:`clear_vector_cache` releases it.
        """
        if os.environ.get("CRG_VECTOR_CACHE", "").strip() != "1":
            return None
        if self._conn.in_transaction:
            return None
        path = str(self.db_path)
        if path == ":memory:" or not os.path.isfile(path):
            return None
        db = os.path.normcase(os.path.realpath(path))

        cls = EmbeddingStore
        with cls._vector_cache_lock:
            try:
                token = cls._vector_cache_token(db)
            except (sqlite3.Error, OSError) as exc:
                logger.warning("Vector cache unavailable for %s: %s", db, exc)
                return None
            if token[0] != self._conn_file_id:
                return None

            key = (db, provider_name, dims)
            entry = cls._vector_cache.pop(key, None)
            if entry is not None and entry[0] != token:
                entry = None  # release the stale matrix before decoding a new one
            if entry is None:
                entry = (token, *self._load_vectors(provider_name, dims))
            cls._vector_cache[key] = entry  # most recently used goes last

            while len(cls._vector_cache) > cls._VECTOR_CACHE_MAX_ENTRIES:
                evicted = next(iter(cls._vector_cache))
                del cls._vector_cache[evicted]
                if all(other[0] != evicted[0] for other in cls._vector_cache):
                    cls._close_vector_cache_watcher(evicted[0])
            return entry[1:]

    def _load_vectors(self, provider_name: str, dims: int) -> tuple[Any, ...]:
        """Decode every stored vector of *provider_name* for the cache."""
        import numpy as np

        blob_size = dims * 4
        names: list[str] = []
        rows: list[int] = []
        blobs: list[bytes] = []
        for name, blob in self._conn.execute(
            "SELECT qualified_name, vector FROM embeddings WHERE provider = ?",
            (provider_name,),
        ):
            if len(blob) == blob_size:
                rows.append(len(names))
                blobs.append(blob)
            names.append(name)

        matrix = _decode_rows(blobs, dims)
        norms = np.concatenate([
            _row_norms(matrix[start:start + _SEARCH_CHUNK_ROWS])
            for start in range(0, len(blobs), _SEARCH_CHUNK_ROWS)
        ]) if blobs else np.zeros(0)
        return names, np.asarray(rows, dtype=np.intp), matrix, norms

    @staticmethod
    def _file_identity(path: str | Path) -> tuple[int, int] | None:
        """(device, inode) of *path*, or None if it cannot be read."""
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return stat.st_dev, stat.st_ino

    @classmethod
    def _vector_cache_token(cls, db: str) -> tuple[tuple[int, int], int]:
        """(file identity, data_version) of *db*. The caller holds the lock."""
        stat = os.stat(db)
        file_id = (stat.st_dev, stat.st_ino)
        watcher = cls._vector_cache_watchers.get(db)
        if watcher is None or watcher[0] != file_id:
            # A replaced file gets a fresh watcher: data_version only compares
            # commits seen by one connection on one file.
            cls._close_vector_cache_watcher(db)
            watcher = (file_id, sqlite3.connect(db, timeout=30, check_same_thread=False))
            cls._vector_cache_watchers[db] = watcher
        # fetchall() runs the statement to completion: one left open would pin
        # a read snapshot and freeze data_version on this connection.
        return file_id, watcher[1].execute("PRAGMA data_version").fetchall()[0][0]

    @classmethod
    def _close_vector_cache_watcher(cls, db: str) -> None:
        watcher = cls._vector_cache_watchers.pop(db, None)
        if watcher is not None:
            watcher[1].close()

    @classmethod
    def clear_vector_cache(cls) -> None:
        """Drop every cached matrix and close the connections that watch them."""
        with cls._vector_cache_lock:
            cls._vector_cache.clear()
            for db in list(cls._vector_cache_watchers):
                cls._close_vector_cache_watcher(db)

    def _search_pure_python(
        self, query_vec: list[float], provider_name: str, limit: int,
    ) -> list[tuple[str, float]]:
        """Score every stored vector one component at a time (no numpy)."""
        # Process in chunks, only matching current provider
        cursor = self._conn.execute(
            "SELECT qualified_name, vector FROM embeddings WHERE provider = ?",
            (provider_name,),
        )
        return heapq.nlargest(
            limit,
            self._iter_scores(cursor, query_vec),
            key=lambda x: x[1],
        )

    def remove_node(self, qualified_name: str) -> None:
        self._conn.execute(
            "DELETE FROM embeddings WHERE qualified_name = ?", (qualified_name,)
        )
        self._conn.commit()

    def purge_orphans(self) -> int:
        """Delete vectors whose graph node no longer exists.

        Embeddings and graph nodes normally share a SQLite file.  Standalone
        embedding databases remain supported, so a missing ``nodes`` table is
        an intentional no-op rather than an error.
        """
        has_nodes = self._conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'table' AND name = 'nodes'",
        ).fetchone()
        if has_nodes is None:
            return 0
        cursor = self._conn.execute(
            "DELETE FROM embeddings "
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM nodes "
            "WHERE nodes.qualified_name = embeddings.qualified_name"
            ")",
        )
        self._conn.commit()
        return max(cursor.rowcount, 0)

    def count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]

    def has_vectors_for(self, provider_name: str) -> bool:
        """True when at least one stored vector was made by *provider_name*."""
        row = self._conn.execute(
            "SELECT 1 FROM embeddings WHERE provider = ? LIMIT 1", (provider_name,),
        ).fetchone()
        return row is not None


def embed_all_nodes(graph_store: GraphStore, embedding_store: EmbeddingStore) -> int:
    """Purge deleted nodes, then embed all current non-file nodes."""
    embedding_store.purge_orphans()
    if not embedding_store.available:
        return 0

    # Legacy stores may hold paths that normalized file lookups cannot reach.
    all_nodes = graph_store.get_all_nodes(exclude_files=True)
    return embedding_store.embed_nodes(all_nodes)


# Reported by build and post-process paths when an explicit refresh finds no
# vectors, so a caller who asked for a refresh learns that nothing was embedded.
REFRESH_SKIPPED_WARNING = (
    "Embedding refresh skipped: this graph has no embeddings yet. Run "
    "`code-review-graph embed` (MCP: embed_graph_tool) once with the same "
    "provider and model to create them."
)


def has_embeddings(graph_store: GraphStore) -> bool:
    """True when the graph database holds at least one stored vector.

    Reads the schema first, so the check never creates the ``embeddings``
    table and never resolves a provider.
    """
    has_table = graph_store._conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type = 'table' AND name = 'embeddings'",
    ).fetchone()
    if has_table is None:
        return False
    has_rows = graph_store._conn.execute(
        "SELECT 1 FROM embeddings LIMIT 1",
    ).fetchone()
    return has_rows is not None


def refresh_embeddings(
    graph_store: GraphStore,
    *,
    provider: str,
    model: str,
) -> dict[str, int] | None:
    """Refresh a previously embedded graph under one exact provider identity.

    This function is deliberately not called by default build paths.  Callers
    must supply both provider and model explicitly.  A graph with no existing
    vectors returns ``None`` before provider resolution, so routine builds
    cannot load a local model, contact a cloud service, or incur API cost;
    the build paths report that case with ``REFRESH_SKIPPED_WARNING``.

    Existing vectors must all use the identity resolved from the requested
    provider/model (including the endpoint for OpenAI-compatible providers).
    Refresh never silently migrates an index to another model or endpoint.
    """
    provider = provider.strip().lower()
    model = model.strip()
    if not provider or not model:
        raise ValueError(
            "Embedding refresh requires an explicit provider and model.",
        )

    if not has_embeddings(graph_store):
        return None
    try:
        rows = graph_store._conn.execute(
            "SELECT DISTINCT provider FROM embeddings ORDER BY provider",
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such column" in str(exc).lower() and "provider" in str(exc).lower():
            raise ValueError(
                "Embedding refresh refused: existing rows have no provider identity; "
                "run an explicit embed to migrate and rebuild the index.",
            ) from exc
        raise
    identities = {str(row["provider"]) for row in rows}

    embedding_store = EmbeddingStore(
        graph_store.db_path,
        provider=provider,
        model=model,
    )
    try:
        if not embedding_store.available or embedding_store.provider is None:
            raise RuntimeError(
                f"Embedding provider '{provider}' is unavailable in this environment.",
            )
        resolved_identity = embedding_store.provider.name
        if provider == "minimax":
            resolved_model = resolved_identity.partition(":")[2]
            if model != resolved_model:
                raise ValueError(
                    f"MiniMax refresh model must be '{resolved_model}', got '{model}'.",
                )
        if identities != {resolved_identity}:
            existing = ", ".join(sorted(identities))
            raise ValueError(
                "Embedding refresh refused: existing embeddings use "
                f"{existing}; requested provider resolves to {resolved_identity}.",
            )

        purged = embedding_store.purge_orphans()
        all_nodes = graph_store.get_all_nodes(exclude_files=True)
        embedded = embedding_store.embed_nodes(all_nodes)
        return {"embedded": embedded, "purged": purged}
    finally:
        embedding_store.close()


def semantic_search(
    query: str,
    graph_store: GraphStore,
    embedding_store: EmbeddingStore,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Search nodes using vector similarity, falling back to keyword search."""
    if embedding_store.available and embedding_store.count() > 0:
        results = embedding_store.search(query, limit=limit)
        output = []
        for qn, score in results:
            node = graph_store.get_node(qn)
            if node:
                d = node_to_dict(node)
                d["similarity_score"] = round(score, 4)
                output.append(d)
        return output

    # Fallback to keyword search
    nodes = graph_store.search_nodes(query, limit=limit)
    return [node_to_dict(n) for n in nodes]
