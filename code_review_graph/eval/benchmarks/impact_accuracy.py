"""Impact accuracy benchmark: measures precision/recall of change impact analysis.

Two ground-truth modes are emitted side by side (``ground_truth_mode`` column):

- **graph-derived (circular — upper bound)** — the historical mode. Ground
  truth is the changed files plus files with CALLS/IMPORTS_FROM edges into
  them, i.e. derived from the same graph the predictor traverses. Recall in
  this mode is an upper bound by construction, not independent evidence.
- **co-change (same commit, seed excluded)** — the honest mode. The predictor
  is seeded with a single changed file and graded against the *other* files
  the author actually touched in the same commit. The ground truth comes from
  git history, not from the graph.

The seed is the first changed file, in sorted order, that the graph holds
code for (falling back to one it holds any node for). Sorted order alone
picked a changelog, a docs page or ``requirements.txt`` on 6 of the 11 graded
pinned commits in the 2026-08-02 capture: a file with no nodes, so the
predictor had nothing to start from and the commit scored 0 for a reason that
had nothing to do with the graph. A commit where no changed file has a node
gets ``status="no_seed"``; it stays in the CSV, is counted in
``aggregate()["no_seed_rows"]`` and never adds to a mean.

Failure semantics: if ``analyze_changes`` throws, the row is recorded with
``status="error"`` and empty metric fields — it stays in the CSV but is
excluded from aggregates. (Previously a failure silently set
``predicted = set(changed)``, guaranteeing a fake recall of 1.0.)
"""

from __future__ import annotations

import logging
import statistics
from pathlib import Path

from ...doc_links import DOC_LANGUAGES
from ...git_runner import run_git
from ...parser import normalize_file_path

logger = logging.getLogger(__name__)

MODE_GRAPH_DERIVED = "graph-derived (circular — upper bound)"
MODE_CO_CHANGE = "co-change (same commit, seed excluded)"

#: Row status for a commit where no changed file has a node in the graph, so
#: the co-change predictor has nothing to be seeded with.
STATUS_NO_SEED = "no_seed"

#: Node kinds that mark a file as code worth seeding from. YAML and JSON keys
#: are nodes too, but a ``mkdocs.yml`` that sorts first is a poor seed.
_CODE_KINDS = frozenset({"Function", "Class", "Type", "Test"})


def _get_changed_files(repo_path: Path, sha: str) -> list[str]:
    """Get list of changed files for a commit."""
    result = run_git(
        ["diff", "--name-only", f"{sha}~1", sha],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        result = run_git(
            ["diff", "--name-only", "HEAD~1", "HEAD"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
        )
    return [f.strip() for f in result.stdout.strip().splitlines() if f.strip()]


def _files_from_analysis(analysis: dict) -> set[str]:
    """Extract predicted file paths from an ``analyze_changes`` result."""
    predicted: set[str] = set()
    for f in analysis.get("changed_functions", []):
        if isinstance(f, dict) and "file_path" in f:
            predicted.add(f["file_path"])
        elif isinstance(f, dict) and "file" in f:
            predicted.add(f["file"])
    for flow in analysis.get("affected_flows", []):
        if isinstance(flow, dict):
            for node in flow.get("nodes", []):
                if isinstance(node, dict) and "file_path" in node:
                    predicted.add(node["file_path"])
    return predicted


def _graph_neighbor_files(store, files: list[str]) -> set[str]:
    """Files with CALLS/IMPORTS_FROM edges into any node of *files* (one hop)."""
    out: set[str] = set()
    for f in files:
        for node in store.get_nodes_by_file(f):
            for edge in store.get_edges_by_target(node.qualified_name):
                if edge.kind in ("CALLS", "IMPORTS_FROM"):
                    src_qual = edge.source_qualified
                    src_file = src_qual.split("::")[0]
                    # Accept only real file paths. ``split("::")[0]`` yields a
                    # path for both function-scoped sources (``dir/f.py::f``)
                    # and module/File-node sources (``dir/f.py``); bare
                    # identifiers (``print``, dangling ``make_client``) and
                    # ``config:`` keys carry no path and must not count as a
                    # neighbour file.
                    if "/" in src_file:
                        out.add(src_file)
    return out


def _pick_seed(store, changed_abs: set[str]) -> str | None:
    """Return the changed file to seed the co-change predictor with.

    The first file in sorted order that holds code (a function, class, type
    or test node) wins; failing that, the first with any node at all, such as
    a YAML or JSON key or only its File node. ``None`` when the graph holds no
    node for any changed file: docs, lock files and files deleted before the
    pinned snapshot are all like that, and seeding with one of them predicts
    nothing whatever the graph knows. Markdown and RST files count as holding
    no node: their sections are docs, not code.
    """
    fallback: str | None = None
    for path in sorted(changed_abs):
        kinds = {
            node.kind for node in store.get_nodes_by_file(path)
            if node.language not in DOC_LANGUAGES
        }
        if kinds & _CODE_KINDS:
            return path
        if kinds and fallback is None:
            fallback = path
    return fallback


def _base_row(repo: str, sha: str, mode: str, seed: str) -> dict:
    return {
        "repo": repo,
        "commit": sha,
        "ground_truth_mode": mode,
        "seed_file": seed,
        "predicted_files": "",
        "actual_files": "",
        "true_positives": "",
        "precision": "",
        "recall": "",
        "f1": "",
        "status": "ok",
        "error": "",
    }


def _scored_row(
    repo: str, sha: str, mode: str, seed: str,
    predicted: set[str], actual: set[str],
) -> dict:
    tp = len(predicted & actual)
    precision = tp / max(len(predicted), 1)
    recall = tp / max(len(actual), 1)
    f1 = 2 * precision * recall / max(precision + recall, 0.001)
    row = _base_row(repo, sha, mode, seed)
    row.update({
        "predicted_files": len(predicted),
        "actual_files": len(actual),
        "true_positives": tp,
        "precision": round(precision, 3),
        "recall": round(recall, 3),
        "f1": round(f1, 3),
    })
    return row


def _error_row(repo: str, sha: str, mode: str, seed: str, exc: Exception) -> dict:
    row = _base_row(repo, sha, mode, seed)
    row["status"] = "error"
    row["error"] = str(exc)[:200]
    return row


def run(repo_path: Path, store, config: dict) -> list[dict]:
    """Run impact accuracy benchmark (both ground-truth modes)."""
    from code_review_graph.changes import analyze_changes

    results = []
    repo = config["name"]
    # full_build stores paths under the resolved root (``expanduser`` and
    # ``resolve``), so join against the same form. A relative or symlinked
    # spelling (macOS /var is /private/var) would otherwise match no node.
    root = Path(repo_path).expanduser().resolve()
    for tc in config.get("test_commits", []):
        sha = tc["sha"]
        changed = _get_changed_files(root, sha)
        if not changed:
            continue

        # ``git diff --name-only`` returns repo-root-relative paths, but the
        # graph stores absolute native paths. Normalize once so every lookup
        # below (analyze_changes, _graph_neighbor_files, get_affected_flows)
        # and both scoring sets use the same form. Previously the relative
        # paths never matched a node, so co-change predictions were always
        # empty and the graph-derived ground truth never included real
        # neighbours (recall pinned at 1.0 by construction, not by intent).
        # Keep the repo-relative form too: result rows (``seed_file``) must
        # not leak the local clone location into the published CSVs.
        rel_of = {normalize_file_path(root / f): normalize_file_path(f) for f in changed}
        changed_abs = set(rel_of)

        # --- Mode 1: graph-derived ground truth (circular — upper bound) ---
        try:
            analysis = analyze_changes(
                store, sorted(changed_abs), repo_root=str(root),
                base=sha + "~1",
            )
        except Exception as exc:
            # Old behaviour set predicted = set(changed) here, which
            # guarantees recall 1.0 on a *failed* run. Mark failed instead.
            logger.warning("analyze_changes failed on %s: %s", sha, exc)
            results.append(_error_row(repo, sha, MODE_GRAPH_DERIVED, "", exc))
            analysis = None

        if analysis is not None:
            predicted = changed_abs | _files_from_analysis(analysis)
            actual = changed_abs | _graph_neighbor_files(store, sorted(changed_abs))
            results.append(
                _scored_row(repo, sha, MODE_GRAPH_DERIVED, "", predicted, actual)
            )

        # --- Mode 2: co-change ground truth (honest) ---
        # Seed the predictor with a single changed file and grade against
        # the other files the author touched in the same commit. The seed
        # analysis deliberately gets no repo_root/diff: it must only see the
        # seed file, never the full commit diff. The seed path is passed in
        # the stored absolute form so the fallback node lookup matches.
        # A single-file commit has nothing to grade against whatever the seed,
        # so that reason is checked, and reported, first.
        if len(changed_abs) < 2:
            row = _base_row(repo, sha, MODE_CO_CHANGE, rel_of[next(iter(changed_abs))])
            row["status"] = "skipped"
            row["error"] = "single-file commit: no co-changed files to grade against"
            results.append(row)
            continue
        seed = _pick_seed(store, changed_abs)
        if seed is None:
            row = _base_row(repo, sha, MODE_CO_CHANGE, "")
            row["status"] = STATUS_NO_SEED
            row["error"] = "no changed file has a node in the graph to seed from"
            results.append(row)
            continue
        seed_rel = rel_of[seed]
        co_actual = changed_abs - {seed}

        try:
            seed_analysis = analyze_changes(store, [seed])
        except Exception as exc:
            logger.warning("analyze_changes (seed=%s) failed on %s: %s", seed, sha, exc)
            results.append(_error_row(repo, sha, MODE_CO_CHANGE, seed_rel, exc))
            continue

        co_predicted = _files_from_analysis(seed_analysis)
        co_predicted |= _graph_neighbor_files(store, [seed])
        co_predicted.discard(seed)
        results.append(
            _scored_row(repo, sha, MODE_CO_CHANGE, seed_rel, co_predicted, co_actual)
        )

    return results


def aggregate(results: list[dict]) -> dict:
    """Per-mode means over successful rows only.

    Error, skipped and no-seed rows stay in the CSV but never contribute to a
    number; each kind is counted so a run cannot hide how many it dropped.
    """
    out: dict = {
        "total_rows": len(results),
        "error_rows": sum(1 for r in results if r.get("status") == "error"),
        "skipped_rows": sum(1 for r in results if r.get("status") == "skipped"),
        "no_seed_rows": sum(1 for r in results if r.get("status") == STATUS_NO_SEED),
    }
    for key, mode in (
        ("graph_derived", MODE_GRAPH_DERIVED),
        ("co_change", MODE_CO_CHANGE),
    ):
        rows = [
            r for r in results
            if r.get("ground_truth_mode") == mode and r.get("status") == "ok"
        ]
        out[key] = {
            "ok_rows": len(rows),
            "mean_precision": (
                round(statistics.mean(float(r["precision"]) for r in rows), 3)
                if rows else None
            ),
            "mean_recall": (
                round(statistics.mean(float(r["recall"]) for r in rows), 3)
                if rows else None
            ),
            "mean_f1": (
                round(statistics.mean(float(r["f1"]) for r in rows), 3)
                if rows else None
            ),
        }
    return out
