"""Evaluation runner: orchestrates benchmark execution across repositories."""

from __future__ import annotations

import csv
import logging
import sqlite3
from datetime import date
from pathlib import Path

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:
    yaml = None  # type: ignore[assignment]

from code_review_graph.eval.benchmarks import (
    agent_baseline,
    build_performance,
    flow_completeness,
    impact_accuracy,
    incremental_fidelity,
    multi_hop_retrieval,
    search_quality,
    token_efficiency,
)
from code_review_graph.git_runner import run_git

logger = logging.getLogger(__name__)

BENCHMARK_REGISTRY = {
    "token_efficiency": token_efficiency.run,
    "impact_accuracy": impact_accuracy.run,
    "flow_completeness": flow_completeness.run,
    "search_quality": search_quality.run,
    "build_performance": build_performance.run,
    "multi_hop_retrieval": multi_hop_retrieval.run,
    "agent_baseline": agent_baseline.run,
    "incremental_fidelity": incremental_fidelity.run,
}

CONFIGS_DIR = Path(__file__).parent / "configs"
DEFAULT_OUTPUT = Path("evaluate/results")
DEFAULT_REPOS = Path("evaluate/test_repos")


def _require_yaml():
    if yaml is None:
        raise ImportError('pyyaml is required: pip install "code-review-graph[eval]"')


def _validate_config(config: object, path: Path) -> dict:
    """Validate snapshot invariants required for reproducible benchmarks."""
    if not isinstance(config, dict):
        raise ValueError(f"{path}: evaluation config must be a mapping")
    test_commits = config.get("test_commits", [])
    if test_commits:
        latest = test_commits[-1].get("sha")
        if not latest or config.get("commit") != latest:
            raise ValueError(
                f"{path}: commit pin must equal latest test_commit {latest}"
            )
    return config


def load_config(name: str) -> dict:
    """Load a single benchmark config by name."""
    _require_yaml()
    path = CONFIGS_DIR / f"{name}.yaml"
    with open(path, encoding="utf-8") as f:
        return _validate_config(yaml.safe_load(f), path)


def load_all_configs() -> list[dict]:
    """Load all benchmark configs from the configs directory."""
    _require_yaml()
    configs = []
    for p in sorted(CONFIGS_DIR.glob("*.yaml")):
        with open(p, encoding="utf-8") as f:
            configs.append(_validate_config(yaml.safe_load(f), p))
    return configs


def _assert_standalone_repo(repo_path: Path) -> None:
    """Refuse to run git commands against a dir that is not its own repository.

    ``evaluate/test_repos/`` sits inside this project's own checkout. If a
    target directory exists but is not a git repository in its own right --
    an empty dir, a half-finished clone, or one whose ``.git`` points
    elsewhere -- then ``git -C <dir> ...`` silently walks up to the enclosing
    repository. The subsequent ``git checkout <pinned sha>`` then rewrites the
    developer's working tree instead of the test repo, discarding uncommitted
    work and resetting tracked files to an old commit.
    """
    proc = run_git(
        ["rev-parse", "--show-toplevel"],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
    )
    toplevel = (
        Path(proc.stdout.strip()).resolve() if proc.returncode == 0 and proc.stdout.strip()
        else None
    )
    if toplevel != repo_path.resolve():
        raise RuntimeError(
            f"{repo_path} exists but is not a standalone git repository "
            f"(git resolves it to {toplevel or 'no repository'}). Refusing to "
            f"fetch or check out there, because those commands would operate on "
            f"the enclosing repository instead. Remove {repo_path} and re-run to "
            f"get a clean clone."
        )


def clone_or_update(config: dict, repos_dir: Path | None = None) -> Path:
    """Clone or update a repository at the config's pinned ``commit`` SHA.

    Full clones (no ``--depth``) are required: the pinned ``test_commits`` are
    often older than any reasonable shallow-clone window, and a missed SHA
    used to silently fall back to ``git diff HEAD~1 HEAD`` — producing
    benchmark numbers tied to whatever upstream HEAD looked like that day.

    Every subprocess call's exit status is checked; failures raise
    ``RuntimeError`` so reproducibility issues surface immediately instead of
    yielding garbage results.
    """
    repos_dir = repos_dir or DEFAULT_REPOS
    repos_dir.mkdir(parents=True, exist_ok=True)
    repo_path = repos_dir / config["name"]

    if repo_path.exists():
        _assert_standalone_repo(repo_path)
        proc = run_git(
            ["fetch", "--all", "--tags"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git fetch failed in {repo_path}: {proc.stderr.strip()}"
            )
    else:
        proc = run_git(
            ["clone", config["url"], str(repo_path)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git clone failed for {config['url']}: {proc.stderr.strip()}"
            )

    commit = config.get("commit", "HEAD")
    if commit != "HEAD":
        proc = run_git(
            ["checkout", commit],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git checkout {commit} failed in {repo_path}: "
                f"{proc.stderr.strip()}"
            )

    return repo_path


def write_csv(results: list[dict], path: Path) -> None:
    """Write benchmark results to a CSV file."""
    if not results:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(results[0].keys())
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(results)


#: Benchmarks that put a natural-language question through ``hybrid_search``.
#: Without a vector index these fall back to FTS5, which scores a full
#: sentence against no document and returns nothing.
SEMANTIC_BENCHMARKS = frozenset(
    {"agent_baseline", "search_quality", "multi_hop_retrieval"},
)


def _embedding_count(store) -> int | None:
    """Return the number of stored vectors, or None if the table is absent.

    Only a missing table is treated as "no index". A lock or a malformed
    database is a different failure and must not be reported to the user as
    "re-run with --embed", which would send them after the wrong problem.
    """
    try:
        row = store._conn.execute("SELECT count(*) FROM embeddings").fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return None
        raise
    return int(row[0]) if row else 0


def _build_embedding_index(
    store,
    db_path,
    provider: str | None,
    model: str | None,
) -> None:
    """Bootstrap the vector index for an already-built graph.

    Mirrors ``tools.docs.embed_graph``, but reads the graph through the
    runner's already-open ``GraphStore`` rather than opening a second one.
    ``EmbeddingStore`` still opens its own connection to the same database —
    that is safe here because the two are used sequentially, not
    concurrently: vectors are written and orphans purged through the
    embedding connection, then nodes are read back through the graph
    connection. Both run in autocommit (``isolation_level=None``), so the
    reads see committed data with no transaction snapshot in between.
    """
    from code_review_graph.embeddings import EmbeddingStore, embed_all_nodes

    try:
        emb_store = EmbeddingStore(db_path, provider=provider, model=model)
    except ValueError as exc:
        logger.error("  embedding index unavailable: %s", exc)
        return

    try:
        if not emb_store.available:
            logger.error(
                "  embedding provider %r is not available — install "
                "code-review-graph[embeddings] for the local provider, or "
                "check the cloud provider's environment variables. "
                "Semantic benchmarks will report no_graph_results.",
                provider or "local",
            )
            return
        embedded = embed_all_nodes(store, emb_store)
        logger.info(
            "  embedding index: %d new vector(s), %d total",
            embedded,
            emb_store.count(),
        )
    finally:
        emb_store.close()


def _warn_if_semantic_index_missing(store, benchmark_names: list[str]) -> None:
    """Warn before running a semantic benchmark against an unindexed graph.

    The failure is otherwise silent: rows come back ``no_graph_results`` and
    ``aggregate()`` excludes them, so the run reports ``median: None`` rather
    than an error.
    """
    requested = SEMANTIC_BENCHMARKS.intersection(benchmark_names)
    if not requested or _embedding_count(store):
        return
    logger.warning(
        "  no vector index — %s will score natural-language questions "
        "against FTS5 alone and return zero hits. Re-run with --embed.",
        ", ".join(sorted(requested)),
    )


def prepare_graph(
    config: dict,
    *,
    embed: bool = False,
    embedding_provider: str | None = None,
    embedding_model: str | None = None,
    benchmark_names: list[str] | None = None,
):
    """Clone or update one config's repository and build its graph.

    Returns ``(repo_path, store)`` with the store open; the caller closes it.
    """
    # Resolve the repo path to an absolute Path before handing it to
    # full_build / get_db_path so the stored qualified_names match what
    # the CLI/MCP layer produces (those paths go through _get_store ->
    # _validate_repo_root which .resolve()s). Without this, a later
    # ``code-review-graph update --repo <relative>`` writes the same
    # function under a new absolute-prefixed qualified_name, leaving the
    # graph with duplicate nodes for the same source location.
    repo_path = clone_or_update(config).resolve()
    store = build_graph(
        repo_path,
        embed=embed,
        embedding_provider=embedding_provider,
        embedding_model=embedding_model,
        benchmark_names=benchmark_names,
    )
    return repo_path, store


def build_graph(
    repo_path: Path,
    *,
    embed: bool = False,
    embedding_provider: str | None = None,
    embedding_model: str | None = None,
    benchmark_names: list[str] | None = None,
):
    """Build the graph of a checkout that is already in place.

    Returns the store open; the caller closes it. Shared by :func:`run_eval`
    and the opt-in real-agent evaluation, so both measure the same graph. The
    real-agent run times this step alone, as the clone is a cost both of its
    arms share.
    """
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import full_build, get_db_path
    from code_review_graph.postprocessing import run_post_processing

    db_path = get_db_path(repo_path)
    store = GraphStore(db_path)

    try:
        full_build(repo_path, store)
        # full_build is the parsing-only primitive; the higher-level CLI/MCP
        # wrappers run postprocessing on top. The eval framework bypasses
        # those, so call it directly here. Without this, FTS5 stays empty
        # and downstream benchmarks (token_efficiency, search_quality)
        # silently produce useless results. See: search.rebuild_fts_index.
        pp_result = run_post_processing(store)
        for warning in pp_result.get("warnings", []):
            logger.warning("  postprocessing: %s", warning)

        # run_post_processing's embedding step is a refresh, not a bootstrap:
        # refresh_embeddings() returns early on a graph with no existing
        # vectors, by design, so no build path can silently load a model or
        # incur API cost. The eval framework therefore has to build the index
        # explicitly, or every semantic query returns zero hits and the
        # affected rows are dropped from the aggregate as "no_graph_results".
        if embed:
            _build_embedding_index(
                store, db_path, embedding_provider, embedding_model,
            )
        _warn_if_semantic_index_missing(store, benchmark_names or [])
    except BaseException:
        store.close()
        raise
    return store


def run_eval(
    repos: list[str] | None = None,
    benchmarks: list[str] | None = None,
    output_dir: str | Path | None = None,
    embed: bool = False,
    embedding_provider: str | None = None,
    embedding_model: str | None = None,
) -> dict[str, list[dict]]:
    """Run evaluation benchmarks across repositories.

    Args:
        repos: List of repo config names to evaluate (None = all).
        benchmarks: List of benchmark names to run (None = all).
        output_dir: Directory for CSV output files.
        embed: Build the vector index after the graph build. Default off,
            because the local provider loads a model and cloud providers
            transmit source-derived text and may incur API cost. Benchmarks
            that put a natural-language question through ``hybrid_search``
            (``agent_baseline``, ``search_quality``, ``multi_hop_retrieval``)
            need this — FTS5 alone matches nothing on a full sentence.
        embedding_provider: Provider for the index (default ``local``).
        embedding_model: Exact model (default: provider's own default).

    Returns:
        Dict mapping ``{repo}_{benchmark}`` to list of result dicts.
    """
    output_dir = Path(output_dir) if output_dir else DEFAULT_OUTPUT
    output_dir.mkdir(parents=True, exist_ok=True)

    if repos:
        configs = [load_config(r) for r in repos]
    else:
        configs = load_all_configs()

    benchmark_names = benchmarks or list(BENCHMARK_REGISTRY.keys())
    all_results: dict[str, list[dict]] = {}
    today = date.today().isoformat()

    for config in configs:
        name = config["name"]
        logger.info("Evaluating %s...", name)

        repo_path, store = prepare_graph(
            config,
            embed=embed,
            embedding_provider=embedding_provider,
            embedding_model=embedding_model,
            benchmark_names=benchmark_names,
        )

        # The embedding table is provider-scoped. A custom provider/model used
        # to build the index must also be used by every semantic query, or the
        # benchmark opens the same table under a different identity and sees
        # zero vectors. Keep these run-only values out of the loaded config.
        benchmark_config = dict(config)
        if embed:
            benchmark_config["_embedding_provider"] = embedding_provider
            benchmark_config["_embedding_model"] = embedding_model

        for bench_name in benchmark_names:
            if bench_name not in BENCHMARK_REGISTRY:
                logger.warning("Unknown benchmark: %s", bench_name)
                continue

            logger.info("  Running %s...", bench_name)
            try:
                bench_fn = BENCHMARK_REGISTRY[bench_name]
                results = bench_fn(repo_path, store, benchmark_config)

                key = f"{name}_{bench_name}"
                all_results[key] = results
                write_csv(results, output_dir / f"{key}_{today}.csv")
                logger.info("  %s: %d result(s)", bench_name, len(results))
            except Exception as e:
                logger.error("  %s failed: %s", bench_name, e)
                all_results[f"{name}_{bench_name}"] = []

        store.close()

    return all_results
