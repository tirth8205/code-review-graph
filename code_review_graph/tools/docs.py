"""Tools 7, 8, 19, 20: embed_graph, get_docs_section, wiki tools."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ..constants import read_only_requested
from ..embeddings import EmbeddingStore, embed_all_nodes
from ..errors import EmbeddingModelError
from ..incremental import _prepare_db_path, find_project_root, get_db_path
from ._common import (
    _get_store,
    _resolve_root,
    _validate_positive_int,
    _validate_repo_root,
)
from .build import _lock_or_skip, run_pending_updates

logger = logging.getLogger(__name__)

# Hard ceiling for a single wiki page in one MCP response (~20k tokens).
_MAX_WIKI_CHARS = 80000

# ---------------------------------------------------------------------------
# Tool 7: embed_graph
# ---------------------------------------------------------------------------


def embed_graph(
    repo_root: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    wait_for_lock: bool = False,
) -> dict[str, Any]:
    """Compute vector embeddings for all graph nodes to enable semantic search.

    Requires: ``pip install "code-review-graph[embeddings]"`` (local provider only;
    cloud providers like ``openai`` / ``google`` / ``minimax`` / ``voyage`` use
    stdlib ``urllib``).
    Default model: all-MiniLM-L6-v2. Override via ``model`` param or
    provider-specific env vars such as CRG_EMBEDDING_MODEL, CRG_OPENAI_MODEL, or
    CRG_VOYAGE_MODEL.
    Changing the model or provider re-embeds all nodes automatically.

    Only embeds nodes that don't already have up-to-date embeddings.

    Args:
        repo_root: Repository root path. Auto-detected if omitted.
        model: Embedding model name. For local: a Hugging Face ID, or a
               folder written as a path (``./x``, ``/x``, ``~/x``); MCP tools
               pass only CRG_EMBEDDING_MODEL here (see ``tool_model_refusal``).
               For openai: model ID (e.g. ``text-embedding-3-small``);
               for google: Gemini model ID; for voyage: Voyage model ID
               (e.g. ``voyage-code-3``). Falls back to CRG_EMBEDDING_MODEL /
               CRG_OPENAI_MODEL / CRG_VOYAGE_MODEL env vars as appropriate.
        provider: Provider name: ``local`` (default), ``openai``, ``google``,
                  ``minimax``, or ``voyage``. ``openai`` requires CRG_OPENAI_BASE_URL +
                  CRG_OPENAI_API_KEY + CRG_OPENAI_MODEL env vars and accepts
                  any OpenAI-compatible endpoint.
                  ``voyage`` requires VOYAGE_API_KEY and defaults to
                  voyage-code-3 unless a model arg or CRG_VOYAGE_MODEL is
                  supplied.
        wait_for_lock: Block until another write to this graph finishes rather
                  than stand down. The CLI's ``--wait``.

    Returns:
        Number of nodes embedded and total embedding count. The summary reports
        semantic search as unavailable when no embeddings exist. A run that
        stood down because another writer holds the graph's write lock returns
        ``status: contended`` and embeds nothing.
    """
    # Resolved once and used throughout: resolving again after a ``--wait``
    # could find a newly registered data directory whose lock this run never
    # took.
    root = _resolve_root(repo_root)
    db_path = get_db_path(root, read_only=True)
    lock, contended = _lock_or_skip(
        db_path, wait_for_lock, outcome="nothing was embedded",
    )
    if contended is not None:
        return contended
    try:
        if not read_only_requested():
            # What ``get_db_path(root)`` did here before, now under the lock.
            _prepare_db_path(root, db_path)
        store, root = _get_store(str(root), db_path=db_path)
        try:
            try:
                emb_store = EmbeddingStore(db_path, provider=provider, model=model)
            except ValueError as exc:
                # Unknown provider name or missing provider env vars — surface
                # as a structured error rather than a traceback.
                logger.error("embed_graph: %s", exc)
                return {"status": "error", "error": str(exc)}
            try:
                if not emb_store.available:
                    if provider in ("openai", "google", "minimax", "voyage"):
                        err = (
                            f"The '{provider}' embedding provider is not available. "
                            "Check the required environment variables "
                            "(see docs/USAGE.md#environment-variables and the "
                            "`get_provider()` docstring) and that the endpoint is "
                            "reachable."
                        )
                    else:
                        err = (
                            "The local embedding provider needs sentence-transformers. "
                            "Install with: pip install "
                            "\"code-review-graph[embeddings]\" — "
                            "or switch provider to 'openai' / 'google' / 'minimax' "
                            "/ 'voyage'."
                        )
                    return {"status": "error", "error": err}

                try:
                    newly_embedded = embed_all_nodes(store, emb_store)
                except EmbeddingModelError as exc:
                    logger.error("embed_graph: %s", exc)
                    return {"status": "error", "error": str(exc)}
                total = emb_store.count()
                search_status = (
                    "Semantic search is now active."
                    if total > 0
                    else "No embeddings are available for semantic search."
                )

                return {
                    "status": "ok",
                    "summary": (
                        f"Embedded {newly_embedded} new node(s). "
                        f"Total embeddings: {total}. "
                        f"{search_status}"
                    ),
                    "newly_embedded": newly_embedded,
                    "total_embeddings": total,
                }
            finally:
                emb_store.close()
        finally:
            store.close()
    finally:
        lock.release()
        # An update that started meanwhile stood down and left a note.
        run_pending_updates(root, db_path)


# ---------------------------------------------------------------------------
# Tool 8: get_docs_section
# ---------------------------------------------------------------------------


def get_docs_section(
    section_name: str, repo_root: str | None = None
) -> dict[str, Any]:
    """Return a specific section from the LLM-optimized reference.

    Used by skills and Claude Code to load only the exact documentation
    section needed, keeping token usage minimal (90%+ savings).

    Args:
        section_name: Exact section name. One of: usage, review-delta,
                      review-pr, commands, legal, watch, embeddings,
                      languages, troubleshooting.
        repo_root: Repository root path. Auto-detected from current
                   directory if omitted.

    Returns:
        The section content, or an error if not found.
    """
    import re as _re

    search_roots: list[Path] = []

    # Wheel install: docs are packaged inside code_review_graph/docs.
    in_pkg_docs = (
        Path(__file__).parent.parent
        / "docs"
        / "LLM-OPTIMIZED-REFERENCE.md"
    )
    if repo_root:
        try:
            search_roots.append(_validate_repo_root(Path(repo_root)))
        except ValueError:
            pass
    if in_pkg_docs.exists():
        in_pkg_root = in_pkg_docs.parent.parent
        if in_pkg_root not in search_roots:
            search_roots.append(in_pkg_root)

    if not repo_root:
        project_root = find_project_root()
        if project_root not in search_roots:
            search_roots.append(project_root)

    # Editable/source-tree fallback: docs live next to code_review_graph/.
    pkg_docs = (
        Path(__file__).parent.parent.parent
        / "docs"
        / "LLM-OPTIMIZED-REFERENCE.md"
    )
    if pkg_docs.exists():
        pkg_root = pkg_docs.parent.parent
        if pkg_root not in search_roots:
            search_roots.append(pkg_root)

    for search_root in search_roots:
        candidate = search_root / "docs" / "LLM-OPTIMIZED-REFERENCE.md"
        if candidate.exists():
            content = candidate.read_text(encoding="utf-8", errors="replace")
            match = _re.search(
                rf'<section name="{_re.escape(section_name)}">'
                r"(.*?)</section>",
                content,
                _re.DOTALL | _re.IGNORECASE,
            )
            if match:
                return {
                    "status": "ok",
                    "section": section_name,
                    "content": match.group(1).strip(),
                }

    available = [
        "usage", "review-delta", "review-pr", "commands",
        "legal", "watch", "embeddings", "languages", "troubleshooting",
    ]
    return {
        "status": "not_found",
        "error": (
            f"Section '{section_name}' not found. "
            f"Available: {', '.join(available)}"
        ),
    }


# ---------------------------------------------------------------------------
# Tool 19: generate_wiki  [DOCS]
# ---------------------------------------------------------------------------


def generate_wiki_func(
    repo_root: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Generate a markdown wiki from the community structure.

    [DOCS] Creates a wiki page for each detected community and an index
    page. Pages are written to ``.code-review-graph/wiki/`` inside the
    repository. Only regenerates pages whose content has changed unless
    force=True.

    Args:
        repo_root: Repository root path. Auto-detected if omitted.
        force: If True, regenerate all pages even if content is unchanged.

    Returns:
        Status with pages_generated, pages_updated, pages_unchanged counts.
    """
    from ..errors import DataFolderError
    from ..incremental import get_data_dir
    from ..wiki import generate_wiki, wiki_dir_for

    try:
        store, root = _get_store(repo_root)
    except DataFolderError as exc:
        return {"status": "error", "error": str(exc)}
    try:
        wiki_dir = wiki_dir_for(get_data_dir(root))
        result = generate_wiki(store, wiki_dir, force=force)
        total = (
            result["pages_generated"]
            + result["pages_updated"]
            + result["pages_unchanged"]
        )
        return {
            "status": "ok",
            "summary": (
                f"Wiki generated: {result['pages_generated']} new, "
                f"{result['pages_updated']} updated, "
                f"{result['pages_unchanged']} unchanged "
                f"({total} total pages)"
            ),
            "wiki_dir": str(wiki_dir),
            **result,
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Tool 20: get_wiki_page  [DOCS]
# ---------------------------------------------------------------------------


def get_wiki_page_func(
    community_name: str,
    repo_root: str | None = None,
    max_chars: int = 20000,
) -> dict[str, Any]:
    """Retrieve a specific wiki page by community name.

    [DOCS] Returns the markdown content of the wiki page for the given
    community. The wiki must have been generated first via generate_wiki.

    Args:
        community_name: Community name to look up (slugified for filename).
        repo_root: Repository root path. Auto-detected if omitted.
        max_chars: Maximum characters of page content to return (default
            20000, capped at 80000). A wiki page grows with its community,
            so a 3000-member community produces a page no context window
            wants in one call. ``total_chars`` reports the real length.

    Returns:
        Page content or not_found status, with ``truncated`` when cut.
    """
    from ..errors import DataFolderError, WikiPathError
    from ..incremental import get_data_dir
    from ..wiki import get_wiki_page, wiki_dir_for

    _validate_positive_int(max_chars, "max_chars")

    root = _resolve_root(repo_root)
    try:
        content = get_wiki_page(wiki_dir_for(get_data_dir(root)), community_name)
    except (DataFolderError, WikiPathError) as exc:
        # A linked data folder is read as "no page", the same as a linked
        # page or wiki folder: nothing outside the repository is returned.
        logger.warning("get_wiki_page: %s", exc)
        content = None
    if content is None:
        return {
            "status": "not_found",
            "summary": f"No wiki page found for '{community_name}'.",
        }
    total_chars = len(content)
    limit = min(max_chars, _MAX_WIKI_CHARS)
    truncated = total_chars > limit
    return {
        "status": "ok",
        "summary": (
            f"Wiki page for '{community_name}' ({total_chars} chars)"
            + (f", showing first {limit}" if truncated else "")
        ),
        "content": content[:limit],
        "total_chars": total_chars,
        "truncated": truncated,
    }
