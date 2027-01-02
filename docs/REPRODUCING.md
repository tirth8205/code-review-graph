# Reproducing the Benchmarks

This document gives the commands behind every benchmark number in the README and in
`diagrams/`. The pipeline is built to be deterministic: pinned upstream SHAs, a seeded
community detector and CPU embeddings, so two runs on different machines should agree within
float rounding. If your numbers differ by more than that, file an issue.

## Verifying the "saved tokens" number

The CLI's `Token Savings` panel uses a `chars / 4` estimate, labelled `estimated: true`, not
a model tokenizer. To check it against a real tokenizer:

```bash
pip install tiktoken
code-review-graph detect-changes --brief --verify    # also: update --brief --verify
```

The panel gains a `Verified (tiktoken)` row computed with OpenAI's `cl100k_base` tokenizer
(`verify_with_tiktoken()` in `code_review_graph/context_savings.py`). Example output:

```text
┌───────────────────────── Token Savings ─────────────────────────┐
│ Full context would be:     12,921 tokens                        │
│ Graph context used:           762 tokens                        │
│ Saved:                     12,159 tokens (~94%)                 │
│ Verified (tiktoken):       10,835 tokens (~93%)  [11,611 → 776] │
│ Breakdown: Functions 244 · Tests 191 · Risk 244 · Other 83      │
└─────────────────────────────────────────────────────────────────┘
```

### Calibration table

A one-off calibration over 222 files (2.2 MB of Python, JS, TS, Go, Rust, RST and Markdown)
sampled from the six eval repositories:

| Repo | sample files | bytes | chars/4 estimate | tiktoken real | ratio est/real |
|---|---:|---:|---:|---:|---:|
| flask | 46 | 470,179 | 117,559 | 109,969 | 1.069 |
| fastapi | 38 | 156,224 | 39,072 | 34,897 | 1.120 |
| gin | 30 | 471,793 | 117,962 | 132,296 | 0.892 |
| express | 23 | 296,805 | 74,207 | 83,575 | 0.888 |
| httpx | 38 | 254,184 | 63,556 | 62,909 | 1.010 |
| code-review-graph | 47 | 539,206 | 134,820 | 120,760 | 1.116 |
| **Overall** | **222** | **2,188,391** | **547,176** | **544,406** | **1.005** |

In aggregate `chars / 4` is within +0.5% of `cl100k_base`. Per repo it ranges from -11%
(gin: short Go identifiers) to +12% (fastapi: long docstrings and type hints). The saved
ratio moves less than the absolute counts because both sides of the division carry the same
bias.

The sample list and raw counts behind this table are not stored in the repository.
`--verify` reproduces the comparison on any checkout.

## What is deterministic

| Reproducible | Reason |
|---|---|
| Tree-sitter parsing | Pure function of the input bytes |
| Node and edge counts | Upserts keyed by `qualified_name` |
| FTS5 BM25 scores | Deterministic |
| Embeddings via `all-MiniLM-L6-v2` on CPU | Model weights pinned by hash in the Hugging Face cache |
| Leiden community IDs | Seeded: `_LEIDEN_SEED = 42` in `communities.py`; override with `CRG_LEIDEN_SEED` |
| `naive_corpus_tokens` | Fixed for a given checkout |
| Upstream repositories | Cloned in full and checked out at the SHA pinned in each config |

## Prerequisites

- Python 3.11 or newer
- `git` on PATH
- Network access to clone the six upstream repositories
- For embeddings, `torch` and `sentence-transformers`, installed by the `embeddings` extra

## Step 1: install with the eval, embeddings and communities extras

```bash
git clone https://github.com/tirth8205/code-review-graph
cd code-review-graph
uv sync --extra eval --extra embeddings --extra communities     # or: pip install -e ".[eval,embeddings,communities]"
```

`eval` is `pyyaml` and `matplotlib` (the eval itself does not use matplotlib; only
`visualize --format svg` does); `embeddings` is `sentence-transformers` and `numpy`;
`communities` is `igraph`, which Leiden needs. Without it the build groups communities by
file, so the community numbers will not match.

## Step 2: run the eval

This clones the six repositories at the SHAs pinned in `code_review_graph/eval/configs/*.yaml`,
builds a full graph for each (parser, resolvers, signatures, FTS5, flows, Leiden
communities), embeds it, and runs the benchmarks.

```bash
uv run code-review-graph eval --embed \
  --benchmark token_efficiency,impact_accuracy,agent_baseline,multi_hop_retrieval
```

`--embed` is required for `agent_baseline`, `multi_hop_retrieval` and `search_quality`;
without it their natural-language questions hit FTS5 only and return nothing. `code-review-graph eval --help` lists the remaining benchmarks (`flow_completeness`,
`search_quality`, `build_performance`, `incremental_fidelity`) and flags.

A thrown tool call is not a measurement. The row stays in the CSV with `status=error` and is
excluded from every aggregate. Regression tests for this are in `tests/test_eval.py`.

Outputs:

- `evaluate/test_repos/<name>/`, each with its own `.code-review-graph/graph.db`
- `evaluate/results/<name>_<benchmark>_<date>.csv`

## Step 3: embeddings for the standalone benchmark

The standalone token benchmark asks five natural-language questions and needs vector
embeddings; without them hybrid search matches nothing, the benchmark prints a warning and
reports 0x. If Step 2 ran with `--embed`, the graphs already have them. Otherwise:

```bash
for repo in express fastapi flask gin httpx code-review-graph; do
  uv run code-review-graph embed --repo "evaluate/test_repos/$repo"
done
```

Vectors are stored in the same `graph.db`.

## Step 4: run the standalone token benchmark

This benchmark compares the tokens of all source files in the repository against the tokens
of 5 search hits plus up to 5 neighbour edges per hit, for each of the 5 sample questions.

```bash
uv run python <<'PY'
import json
from pathlib import Path
from code_review_graph.graph import GraphStore
from code_review_graph.token_benchmark import run_token_benchmark

results = {}
for repo in sorted(Path("evaluate/test_repos").iterdir()):
    db = repo / ".code-review-graph" / "graph.db"
    if not db.exists():
        continue
    store = GraphStore(str(db))
    try:
        results[repo.name] = run_token_benchmark(store, repo)
    finally:
        store.close()

print(f"{'Repo':<22}{'naive_tokens':>16}{'avg_graph_tokens':>20}{'avg_ratio':>14}")
print("-" * 72)
for name, out in sorted(results.items(), key=lambda x: -x[1]["average_reduction_ratio"]):
    pq = out["per_question"]
    avg_graph = int(sum(r["graph_tokens"] for r in pq) / max(len(pq), 1))
    print(f"{name:<22}{out['naive_corpus_tokens']:>16,}"
          f"{avg_graph:>20,}{out['average_reduction_ratio']:>13.1f}x")

Path("evaluate/standalone_token_benchmark.json").write_text(json.dumps(results, indent=2))
PY
```

## Canonical numbers

<!-- BEGIN canonical-stats -->
Captured 2026-08-02 on macOS arm64 (Apple M4 Pro, 14 cores, 24 GB), Python 3.13.12,
code-review-graph 2.3.7, sentence-transformers 5.6.1, `all-MiniLM-L6-v2`,
`CRG_LEIDEN_SEED=42`, from clean clones at the pinned SHAs.

These numbers predate 2.4.0, which also indexes HTML, JSON, YAML and Liquid files and ranks
test code below production code in search, so a 2.4.0 run gives different node, edge,
embedding and token counts until the capture is redone.

### Standalone token benchmark (`code_review_graph/token_benchmark.py`)

Each row averages the 5 sample questions (`how does authentication work`, `what is the main
entry point`, `how are database connections managed`, `what error handling patterns are
used`, `how do tests verify core functionality`).

| Repo | snapshot SHA | naive_corpus_tokens | avg graph_tokens | avg ratio |
|---|---|---:|---:|---:|
| fastapi | `22381558` | 948,793 | 2,653 | **375.6x** |
| flask | `a29f88ce` | 143,594 | 2,196 | **71.0x** |
| code-review-graph | `84bde354` | 208,821 | 3,190 | **68.1x** |
| gin | `5c00df8a` | 166,868 | 2,766 | **61.9x** |
| httpx | `b55d4635` | 142,356 | 2,661 | **60.6x** |
| express | `b4ab7d65` | 136,052 | 3,936 | **36.0x** |

`avg ratio` is the benchmark's `average_reduction_ratio`: the mean of the five per-question
`naive_total / graph_tokens` ratios. It is not `naive_corpus_tokens / avg graph_tokens`, and
it always reads higher than that division, so the three columns do not divide out. Range
across the 6 repos on this measure: 36x to 376x, median about 65x. The README divides the
two token columns instead and reports 35x to 358x, median about 63x.

The JSON written by Step 4 for this capture is not checked in; the same
`naive_corpus_tokens` and `avg graph_tokens` figures appear in the README. They replace the 2026-05-25 capture and every ratio is lower, for two reasons
confirmed by re-running from clean clones: `avg graph_tokens` rose in every repo because the
per-node embedding text grew, so a 5-hit response carries more text; and fastapi is measured
at its current pin `22381558` instead of the retired `0227991a`. `naive_corpus_tokens` is
unchanged for `code-review-graph` and `gin`, so the movement is on the graph-response side.

### Formal `token_efficiency` benchmark (`code_review_graph/eval/benchmarks/token_efficiency.py`)

A different denominator: the changed-file content of each commit against the full
`get_review_context()` JSON. For small commits the response is larger than the input (it
carries impact-radius edges and source snippets), so ratios below 1.0 are expected here.
Per-commit rows are in `evaluate/results/<repo>_token_efficiency_*.csv`.

### Impact accuracy (`code_review_graph/eval/benchmarks/impact_accuracy.py`)

13 commits across the 6 repos, in `evaluate/results/<repo>_impact_accuracy_2026-08-02.csv`.
Each commit is graded in two ground-truth modes, told apart by the `ground_truth_mode`
column:

| Mode | Ground truth | Meaning |
|---|---|---|
| `graph-derived (circular — upper bound)` | changed files plus files with `CALLS` or `IMPORTS_FROM` edges into them, derived from the same graph the predictor traverses | An upper bound. Recall 1.0 is partly true by construction. |
| `co-change (same commit, seed excluded)` | the other files the author touched in the same commit, given one seed file | Independent evidence from git history. Expect much lower recall. |

The graph-derived rows give:

| Metric (graph-derived mode, circular upper bound) | Value |
|---|---|
| Recall (mean across 13 commits) | **1.000** |
| F1 (mean) | **0.693** |
| F1 (median) | 0.667 |
| F1 (min / max) | 0.465 / 1.000 |

Per repository:

| Repo | Commits | Avg F1 | Avg Precision | Recall (graph-derived upper bound) |
|------|--------:|-------:|--------------:|-------:|
| httpx | 2 | 0.863 | 0.785 | 1.0 |
| code-review-graph | 2 | 0.734 | 0.584 | 1.0 |
| fastapi | 2 | 0.697 | 0.539 | 1.0 |
| express | 2 | 0.667 | 0.500 | 1.0 |
| flask | 2 | 0.633 | 0.485 | 1.0 |
| gin | 3 | 0.609 | 0.439 | 1.0 |
| **Average** | **13** | **0.693** | **0.546** | **1.000** |

The predictor over-predicts on some commits. The worst case is flask `fbb6f0bc`: 33 files
flagged for a 10-file change, precision 0.303. That trade-off is deliberate: a missed
dependency costs more than an extra reviewed file.

The co-change rows in this capture are not usable: all 11 graded commits came back with
`predicted_files = 0`, so their F1 of 0.000 measures a fault in the benchmark, not the
predictor. `git diff` gives repo-relative paths and the graph stores absolute ones, so the
seed never matched a node. PR #823 fixed that, and the graph-derived ground truth now counts
real neighbour files too, so both tables will change when the benchmark is run again. No
co-change number is quoted until then. The two single-file commits (express) are recorded
with `status=skipped` because there is nothing independent to grade against.

The seed had a second fault. It was the first changed file by name, and on 6 of the 11
graded commits in this capture that was a changelog, a docs page or `requirements.txt`: a
file with no nodes, so the predictor had nothing to start from. The seed is now the first
changed file the graph holds code for (a function, class, type or test), then the first it
holds any node for. A commit where no changed file has a node gets `status=no_seed`. It
stays in the CSV, is counted in `no_seed_rows` and adds to no mean. Tests:
`tests/test_impact_accuracy_seed.py`.

Both tables also leave out the files of affected flows. The benchmark looked for them under
a key that flows do not have, so a file reached only through a flow was never in
`predicted_files`. They count now, so recall can go up and precision down when the benchmark
is run again.

### Multi-hop retrieval (`code_review_graph/eval/benchmarks/multi_hop_retrieval.py`)

11 hand-written tasks across the 6 repos, in
`evaluate/results/<repo>_multi_hop_retrieval_2026-05-25.csv`. Each task is a two-step chain:

1. `hybrid_search(nl_query, limit=k)` looks for an anchor node (default `k` = 10).
2. `query_graph(<traversal_pattern>, target=<anchor>)` walks one hop (`callers_of`,
   `callees_of`, `tests_for`, ...).

A task scores `int(anchor_found) * neighbor_recall`, so 1.0 only when the anchor is in the
top-k and every expected neighbour name comes back. Inspect `anchor_found` and
`neighbor_recall` in the CSV to tell a search miss from a traversal miss.

| Repo | Task | Anchor found | Rank | Neighbour recall | Score |
|---|---|---|---:|---:|---:|
| code-review-graph | crg-parse-file-callers | yes | 0 | 1.00 | **1.00** |
| code-review-graph | crg-upsert-node-callers | yes | 4 | 1.00 | **1.00** |
| express | express-create-application-callees | yes | 1 | 1.00 | **1.00** |
| fastapi | fastapi-route-handler-callers | yes | 6 | 1.00 | **1.00** |
| fastapi | fastapi-get-dependant-callers | no | - | 0.00 | **0.00** |
| flask | flask-dispatch-callers | yes | 3 | 1.00 | **1.00** |
| flask | flask-exception-callers | yes | 5 | 1.00 | **1.00** |
| gin | gin-serve-http-callees | yes | 5 | 1.00 | **1.00** |
| gin | gin-context-next-callers | yes | 0 | 1.00 | **1.00** |
| httpx | httpx-client-request-callers | yes | 0 | 1.00 | **1.00** |
| httpx | httpx-async-request-tests | yes | 7 | 1.00 | **1.00** |

**Average score across 11 tasks: 0.909** (10 of 11). The miss,
`fastapi-get-dependant-callers`, targets `get_dependant` ("dependant" with an `a`) from the
query "dependency declarations into a tree"; there is no shared identifier or substring for
the search heuristics to use. It is left as a miss; a fix would need query rewriting or a
richer embedding model.

The first version of this benchmark scored 0.545 (6 of 11). Two changes took it to 0.909:

1. `embeddings.py: _node_to_text()` embeds, per node, the dotted form
   (`APIRoute.get_route_handler`), the identifier split into words (`get route handler`,
   see `_split_identifier()`) and the enclosing module directory, instead of only
   `"{name} {kind} in {parent}"`. Re-embedding is automatic because the text hash changes.
2. `search.py: extract_query_identifiers()` pulls dotted, snake_case and CamelCase tokens
   out of the query; hits whose `qualified_name` contains one are boosted 2.0x. This moved
   `Context.Next` from rank 11 to rank 0.

To add tasks, append `multi_hop_tasks:` entries to a config under
`code_review_graph/eval/configs/`:

```yaml
multi_hop_tasks:
  - id: my-task-id                 # required, unique
    nl_query: "natural language"   # required: what an agent would ask
    anchor_qualified_suffix:       # required: lower-cased suffix of the expected
      "rel/path.py::owner.symbol"  #   qualified_name (case-insensitive endswith)
    traversal_pattern: callers_of  # any query_graph pattern; default callers_of
    expected_neighbor_names:       # required: bare names that must appear
      - "expected_one"
    k: 10                          # optional: top-k depth for the search step
```

### Build stats

| Repo | Nodes | Edges | Embeddings |
|---|---:|---:|---:|
| fastapi | 6,287 | 32,036 | 5,159 |
| express | 1,990 | 19,492 | 1,849 |
| gin | 1,589 | 17,237 | 1,491 |
| code-review-graph | 1,446 | 9,094 | 1,354 |
| flask | 1,415 | 8,259 | 1,329 |
| httpx | 1,263 | 8,236 | 1,193 |

From the same 2026-08-02 build; the raw output is not checked in. Flow, community and FTS
counts were not captured in that run. Embeddings are fewer than nodes because File nodes are
not embedded.
<!-- END canonical-stats -->

## Incremental update latency

The README and diagram 4 quote an incremental-update time. There is no runner for it; it is a
stopwatch on the CLI, so the recipe is written out in full. The timings below are not stored
in the repository.

Corpus: a shallow clone of `django/django` (2,927 `.py` files; the graph indexed 2,998 files,
46,683 nodes, 392,758 edges). Machine: Apple M4 Pro (14 cores, 24 GB), macOS 26.5.2, Python
3.13.12, code-review-graph 2.3.7.

```bash
git clone --depth 1 https://github.com/django/django.git
cd django
/usr/bin/time -p code-review-graph build                 # cold build

/usr/bin/time -p code-review-graph update                # no-op: nothing changed
echo "# edit" >> django/db/models/query.py
echo "# edit" >> django/http/response.py
/usr/bin/time -p code-review-graph update --skip-flows   # the path the hooks run
/usr/bin/time -p code-review-graph update                # full post-processing
```

| Scenario | Wall clock | Files re-parsed |
|---|---:|---:|
| Cold full build | 40.3 s | 2,998 |
| `update`, nothing changed | 1.4 s | 0 |
| `update --skip-flows`, 2 files edited (hook path) | 2.4 to 2.9 s | 2 |
| `update`, 2 files edited (full post-processing) | 9.8 s | 2 |

About 1.4 s of every figure is process start-up (the no-op cost), so a two-file edit on the
hook path costs about 1 s on top. Only the 2 edited files are re-parsed: dependents are
found through import and call edges, but any dependent whose SHA-256 is unchanged is skipped
before parsing (`incremental.py`), so the re-parse count tracks what you edited, not the
size of the dependency cascade.

Earlier versions quoted "under 2 seconds on a ~2,900-file repo". At that size it holds only
for the no-op case; an edit on the hook path is about 2.5 s, and about 10 s with flow and
community detection.

## Agent baseline benchmark (`code_review_graph/eval/benchmarks/agent_baseline.py`)

The whole-corpus baseline in the standalone benchmark is an upper bound no real agent pays.
This benchmark simulates an agent without the graph:

1. Derive search terms from each question in the config's `agent_questions:` list
   (identifier-shaped tokens via `search.extract_query_identifiers()` plus plain keywords;
   falls back to the `search_queries` strings when absent).
2. Grep the corpus in pure Python (no external `rg` or `grep`), ranking files by total
   case-insensitive match count; ties break on path.
3. Read the top 3 files (`agent_baseline_top_k` in the config) and count their tokens
   (`chars / 4`) as `baseline_tokens`.
4. Compare with the graph-query cost for the same question: 5 hybrid search hits plus up to
   5 neighbour edges per hit, the same accounting as the standalone benchmark.

Output: `evaluate/results/<repo>_agent_baseline_<date>.csv` with a `baseline_to_graph_ratio`
per question. Rows where either side is zero get `status=no_graph_results` or
`status=no_baseline_match` and are excluded from `agent_baseline.aggregate()`.

### Canonical capture, 2026-09-22

18 questions, 3 per repo, from the `agent_questions:` lists. Local `all-MiniLM-L6-v2`
embeddings, clean clones at the pinned SHAs, every row `status=ok`.

| Repo | Questions | avg grep top-3 tokens | avg graph tokens | median ratio |
|------|----------:|----------------------:|-----------------:|-------------:|
| fastapi | 3 | 158,560 | 3,439 | **52.1x** |
| flask | 3 | 27,611 | 2,432 | **11.5x** |
| gin | 3 | 25,257 | 3,110 | **6.6x** |
| httpx | 3 | 26,174 | 4,021 | **6.5x** |
| code-review-graph | 3 | 26,134 | 3,773 | **6.4x** |
| express | 3 | 17,086 | 3,726 | **4.5x** |

Across all 18 questions: **median 6.65x, mean 14.81x, range 4.2x to 72.6x**.

Run it with:

```bash
code-review-graph eval --benchmark agent_baseline --embed
```

This capture predates test-file ranking in `hybrid_search` and `grep_rank`, so a run today
gives different numbers until the capture is redone. At the code-review-graph pin the grep
baseline alone moves from 41,674 / 15,028 / 21,701 tokens to 41,586 / 27,764 / 29,207.

Two things this number is not:

- **It is not the whole-corpus ratio.** The standalone benchmark's ~63x compares a graph
  query against reading every source file, which no agent does. Against a grep-and-read
  agent the honest figure is the 6.65x above. Quote whichever you mean, and say which.
- **It is not an end-to-end agent saving.** Both sides here are measured as *retrieval*
  cost: the tokens needed to locate the answer. A real coding agent may still open the
  files the graph named, in which case the graph cost is additive rather than a
  substitute. `semantic_search_nodes_tool(include_source=True)` exists so the agent can
  answer from the response instead. The opt-in [real-agent evaluation](#real-agent-evaluation-opt-in-and-paid)
  measures that path end to end, with a real model.

The ratio tracks repo size, because the graph answer stays flat (2,432 to 4,021 tokens
here) while the grep baseline grows with the corpus. On a small repo the graph saves
little; on fastapi it saves a lot.

## Real-agent evaluation (opt-in and paid)

`code_review_graph/eval/real_agent.py`. The other benchmarks count tokens. This one asks a
real model the same review questions twice, once with only file tools and once with crg's
MCP tools as well, and checks each answer.

- **Questions and scoring:** `code_review_graph/eval/rubrics/real_agent.yaml`, 12 questions,
  2 for each pinned repository. Each answer gets points for naming the right functions and
  files, checked by hand against the pinned source. The score runs from 0 to 1. Only the
  first 200 words are read. A point matches code, such as `Client.get` or `get(`, never a
  plain word such as "get". Case matters only for text with a capital: `eventemitter` does
  not match `EventEmitter`. Extra names cost: an answer may give 2 code names for each
  point, plus 4, and past that its score shrinks in step, so twice that many names halves
  it. A name counts once however it is written: `Client.post`, `.post`, `post()`,
  `` `post` ``, `def post`, or one item in `Client.get/post` or `Client.get|Client.post`.
  Each part of a dotted name counts. A file path or file name counts once, plus any names
  packed into it, such as `get` in `Client.get.py`. Words the question uses and the names
  of the tools do not count.
- **Without crg:** three file tools, `list_files`, `read_file` and `search_text`.
- **With crg:** the same three, plus every read-only crg MCP tool, called through a real
  in-memory MCP client, and the server's own instructions in the system prompt. The tools
  that write and the two that read your list of other repositories are left out.
- **The same for both:** the model, the prompt, the turn limit (15 by default) and a
  100,000-character cap on each tool result. The two arms take turns going first. A tool
  the model asks for on its last turn is not run, since no turn is left to read it. The
  file tools open no file over 2 MB. `search_text` finds plain text, never a regular
  expression, because the model writes the pattern and Python's regex engine has no time
  limit. It looks at the first 1,000 characters of each line.

### It never runs by default

It is not part of `eval --all` or of any CI job. It needs all of these:

- the `--real-agent` flag;
- an API key in the `ANTHROPIC_API_KEY` environment variable;
- the Anthropic SDK (`pip install anthropic`, or `uv run --with anthropic`).

It refuses to start when `CI` or `GITHUB_ACTIONS` is set, even with a key.

### Running it

```bash
# What would run, and the most API calls it could make. Free: no key, no clone, no call.
uv run code-review-graph eval --real-agent --dry-run

# One repository first: 2 questions, 4 sessions
export ANTHROPIC_API_KEY=...
uv run --with anthropic code-review-graph eval --real-agent --repo flask

# All 12 questions (24 sessions), or another model
uv run --with anthropic code-review-graph eval --real-agent
uv run --with anthropic code-review-graph eval --real-agent --model claude-opus-5-5
```

The default model is `claude-sonnet-5-5`. Other flags: `--question` (rubric ids,
comma-separated), `--max-turns`, `--effort`, `--embed` (with `--embed-provider` and
`--embed-model`) and `--output-dir`. It clones and builds each repository the same way as
Step 2. With `--embed`, the crg arm searches with the provider and model the vectors were
made with. crg's tools use only the local model that `CRG_EMBEDDING_MODEL` names, so for the
local provider set that instead: another `--embed-model` is refused.

It writes to `evaluate/results/`:

- `<repo>_real_agent_<date>.csv`: one row for each question and arm, with the status, the
  score, the answer's words and names, turns, tool calls, seconds, the four token counts the
  API reports (input, cache writes, cache reads, output) and their cost at list price.
- `<repo>_real_agent_<date>.jsonl`: each question, answer and tool call, so you can check a
  score by hand.
- `real_agent_summary_<date>.md`: totals for each arm, each question side by side, how
  long each graph took to build (a cost only the crg arm has; the clone is left out, as
  both arms need it), and a **Losses** section. The outcome comes from the score alone: a
  loss is a question where crg scored lower, and the same score is a tie whatever the
  tokens. Tokens and cost are shown beside it. Losses are listed, never dropped.

A session that hits the turn limit, is refused, or runs out of output tokens is scored on
what it said (most often 0) and still compared. A session that never reached the API is not
a measurement: it stays in the CSV and is left out of the comparison. Three of those in a
row, or a bad key or model name, stop the run, and what was done so far is still written.

### What it costs

Every session is a loop of paid API calls. Rough figures for the default model, at its
December 2026 list price of $2 per million input tokens and $10 per million output tokens
(cache reads $0.10 per million):

- a session is likely to use 50,000 to 300,000 tokens, most of them cheap cache reads, and
  a few thousand to 20,000 output tokens, thinking included;
- that is about $0.10 to $0.50 a session: about $1 to $2 for one repository and $3 to $12
  for all 24 sessions;
- `--max-turns` caps the worst case, and `--dry-run` prints the most calls a run can make.

These are estimates. The tests use a fake model, and no run has been paid for from this
repository. The CSV's cost column weighs each kind of token by its list price for
`claude-sonnet-5-5`, `claude-opus-5-5` and `claude-fable-5-2` (cache writes at the
five-minute rate). For another model it is left blank. Check it against the price list of
the day.

### What it sends

Each request holds the question, the tool definitions and every tool result so far: source
code from the repository under test and file paths on your machine. Nothing else is read
from your machine.

### Limits

- Scoring is plain text matching. It is cheap and gives the same score every time, but it
  cannot judge reasoning. The word limit and the cost of extra names stop an answer from
  scoring well by listing everything, but a wrong name inside the allowance costs nothing.
- A model's answers change from run to run. Treat one run of 12 questions as a rough sign,
  not a final number.
- No numbers are quoted here yet.

## Incremental fidelity (`code_review_graph/eval/benchmarks/incremental_fidelity.py`)

A persistent graph rots invisibly. Nothing errors, caller lists quietly get shorter, and a
reviewer gets a confidently incomplete answer. A clean rebuild of the same tree is a free
and perfect oracle for that drift, so this benchmark uses it.

For each of seven edit kinds the benchmark copies the repository's tracked files into a
throwaway git tree, builds a clean graph, applies the edit, commits it, runs
`incremental_update` plus the post-processing `build_or_update_graph` runs, builds a second
clean graph from the same edited tree, and compares the two databases table by table.

```bash
uv run code-review-graph eval --repo code-review-graph --benchmark incremental_fidelity
```

Row ids are autoincrement and differ between two builds of the same tree, so every
projection is keyed on something stable (a qualified name, a community name, a flow's path
resolved to qualified names) and excludes ids and wall-clock columns. `nodes_fts` is
compared through `fts5vocab`, which reads the FTS index itself rather than the `nodes`
content table behind it.

### Results on this repository

323 files, 6,509 nodes, 57,042 edges, 186 flows. Differing rows per table, incremental
update against clean rebuild. Measured at schema v14: `community_summaries`,
`flow_snapshots` and `risk_index` were removed in v15, as nothing read them, and the
benchmark no longer compares them.

| Edit | Status | Total | nodes | node_community | edges | communities | flows | flow_memberships | nodes_fts | community_summaries | flow_snapshots | risk_index | metadata | Seconds |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| trailing_comment | known_failure | 7,237 | 0 | 412 | 6 | 0 | 58 | 6,702 | 0 | 1 | 58 | 0 | 0 | 11.0 |
| rename_function | known_failure | 7,233 | 0 | 412 | 6 | 0 | 58 | 6,698 | 0 | 1 | 58 | 0 | 0 | 9.4 |
| delete_file | known_failure | 10,506 | 0 | 0 | 3,377 | 2 | 72 | 6,979 | 0 | 2 | 72 | 2 | 0 | 9.8 |
| add_file | known_failure | 3 | 0 | 1 | 0 | 1 | 0 | 0 | 0 | 1 | 0 | 0 | 0 | 6.7 |
| move_function | known_failure | 8,391 | 0 | 519 | 6 | 1 | 93 | 7,678 | 0 | 1 | 93 | 0 | 0 | 12.5 |
| change_import | known_failure | 7,237 | 0 | 412 | 6 | 0 | 58 | 6,702 | 0 | 1 | 58 | 0 | 0 | 10.5 |
| revert | known_failure | 7,237 | 0 | 412 | 6 | 0 | 58 | 6,702 | 0 | 1 | 58 | 0 | 0 | 9.8 |

Benchmark wall time 79.1 s (8 clean builds plus 8 incremental updates).

`nodes` and `nodes_fts` match everywhere: node rows and the search index are faithful. Every
other divergence traces to one of three defects. The table was measured before #673, which
fixes defects 1 and 2 below (flows and community assignment now follow re-parsed nodes), so
expect smaller numbers until it is captured again.

**1. `flow_memberships` is orphaned by every re-parse.** `flow_memberships.node_id` is a
bare integer with no foreign key and no cascade, and `GraphStore._replace_file_data` deletes
and re-inserts a re-parsed file's nodes with fresh ids. After appending one comment to
`code_review_graph/parser.py`, 1,595 of the incremental graph's 4,494 membership rows point
at node ids that no longer exist; the rebuild has 0. Because `incremental_trace_flows` finds
affected flows by joining `flow_memberships` to `nodes`, the dangling rows are invisible to
the repair path as well, so a full rebuild is the only way back.

**2. Community assignment is never restored, and the repair path cannot fire.** The same
edit leaves 718 nodes with `community_id IS NULL` against the rebuild's 306.
`incremental_detect_communities` and `incremental_trace_flows` both match `nodes.file_path`
(absolute) against `incremental_update`'s `changed_files` (repo-relative), so both always
count zero affected rows and skip.

**3. Deleting a file silently shortens other files' caller lists.** Deleting
`code_review_graph/graph.py` leaves the incremental graph with 52,913 edges against the
rebuild's 56,272, and 3,377 edge rows differ. `code_review_graph/analysis.py::find_bridge_nodes`
has no outgoing `CALLS` edge at all at lines 73 and 100 in the incremental graph; the
rebuild has two (`_build_networkx_graph` and `_sanitize_name`). Those edges had been
resolved into `graph.py`, were removed with it, and `analysis.py` was never re-parsed to
restore them as bare calls. Two edges still target `graph.py::` names that have no node.

The six `edges` rows that differ on every edit are a separate, smaller issue: the
`ambiguous_targets` list inside an edge's `extra` JSON is ordered by node id, so re-parsing a
file reorders it. Same set, different order, so the graph is not byte-reproducible.

Every edit kind is listed in `incremental_fidelity.KNOWN_FAILURES`, which keeps the run from
reporting them as unexpected. `tests/test_incremental_fidelity.py` guards against a kind that
currently passes starting to diverge, and pins defects 1 and 2 at the level of the defect.
Defect 2 has plain tests, one of them for a file that an update adds (#1122). Defect 1's test
is still marked `xfail` but now passes.

## Weekly CI run (report-only)

`.github/workflows/eval.yml` runs every Monday at 06:23 UTC, and on `workflow_dispatch`,
against the two smallest pinned configs (`httpx`, `flask`) with `token_efficiency`,
`impact_accuracy` and `agent_baseline`. It uploads the CSVs as an artifact and writes a
job-summary table. Regressions do not fail the default branch. The real-agent evaluation
never runs there.

## Which benchmark measures what

| Benchmark | Baseline | Graph cost | Question |
|---|---|---|---|
| `code_review_graph/eval/benchmarks/token_efficiency.py` | changed-file content of one commit | full `get_review_context()` JSON | Is the graph cheaper than reading the diffed files? |
| `code_review_graph/eval/benchmarks/agent_baseline.py` | grep, top 3 files for the question's identifiers | 5 search hits + 5 neighbour edges per hit | Is the graph cheaper than a grep-and-read agent? |
| `code_review_graph/eval/token_benchmark.py` | none; absolute cost | sum of the tool responses in simulated review, architecture, debug, onboarding and pre-merge workflows | What does a complete agent workflow cost? |
| `code_review_graph/token_benchmark.py` (standalone) | all source files in the repo | 5 search hits + 5 neighbour edges per hit | Is the graph cheaper than reading the whole repo? |
| `code_review_graph/eval/benchmarks/incremental_fidelity.py` | a clean rebuild of the same tree | the same graph after `incremental_update` | Does an incremental update equal a rebuild? |
| `code_review_graph/eval/real_agent.py` (opt-in, paid) | a real model with only file tools | the same model with crg's MCP tools as well | Does crg help a real agent answer review questions, and at what cost in tokens and time? |

`token_efficiency` can be below 1.0x for small commits. The standalone numbers are always
large because the baseline is the whole repo, which is why the README leads with the median
(about 63x), treats 358x as the maximum, and points to `agent_baseline` as the realistic
middle ground. Quote the one that matches the scenario.

## Generating diagrams

The 9 PNGs in `diagrams/` are produced from `diagrams/generate_diagrams.py`. The
`.excalidraw` sources are gitignored (`*.excalidraw` in `.gitignore`); only the PNGs are
tracked. After a benchmark refresh:

```bash
uv run python diagrams/generate_diagrams.py         # write all 9 .excalidraw files
uv run python diagrams/generate_diagrams.py 1 5 6   # write only diagrams 1, 5 and 6
```

Then open the files in an Excalidraw editor and export each one as a PNG.

## Troubleshooting

**`git clone failed`**: network or upstream rate limit. Retry; the eval does not retry on
its own.

**`git checkout <sha> failed`**: upstream rewrote history or removed the SHA. File an issue
with the failing config so it can be re-pinned.

**`No embeddings found in this graph`** during the standalone benchmark: run Step 3.

**Different community IDs between runs**: check `grep _LEIDEN_SEED
code_review_graph/communities.py` and that everyone uses the same `CRG_LEIDEN_SEED`.

**Different `naive_corpus_tokens` from the canonical table**: `git rev-parse HEAD` inside
`evaluate/test_repos/<name>` must match the `commit:` field of the config. If not, delete
the clone and let Step 2 re-clone at the pinned SHA.

## The real-repository parser corpus

Every other parser test writes a small fixture that exercises one construct. A regression
that only shows on real code — a resolver that stops resolving, an ignore rule that swallows
a source tree, a grammar that raises on a real file — passes all of them. `pytest -m corpus`
builds the graph over eight projects pinned to exact commits and compares twelve measured
properties against `tests/corpus_baselines.json`.

```bash
pytest -m corpus -q                         # run the check
CRG_CORPUS_CACHE=~/.cache/crg-corpus \
  pytest -m corpus -q                       # keep the clones between runs
python -m tests.real_repo_corpus            # list the pins
python -m tests.real_repo_corpus --record   # re-record after an intentional change
```

The normal suite skips it: `tests/conftest.py` skips every `corpus`-marked item unless the
run's `-m` expression names the marker, so neither `pytest tests/` nor CI's
`-m "not browser and not upgrade"` job pays for it. Clones are shallow single-commit fetches
(~115 MB total). A cold run takes about 1 minute on a warm network and roughly 40 seconds
once the clones are cached; budget a few minutes on CI hardware.

`fastapi` and `gin` reuse the pins in `code_review_graph/eval/configs/`, so the project keeps
one answer to "which commit of fastapi do we measure". `tests/test_real_repo_corpus_guard.py`
fails if those two ever drift apart.

### Recorded baseline (2.4.0)

Measured on macOS 15 (Apple silicon), CPython 3.13.

| Repo | Language | Commit | Files | Nodes | Edges | Resolved edges | Resolved imports | Parse errors | Files with no node | Dangling CONTAINS | Build |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| fastapi | python | `22381558` | 1182 | 10804 | 36969 | 56.8% | 46.9% | 0 | 0 | 0 | 5.4s |
| gin | go | `5c00df8a` | 109 | 1870 | 17530 | 52.2% | 0.0% | 0 | 0 | 1 | 2.5s |
| zod | typescript | `59bbc03e` | 577 | 8629 | 99923 | 53.7% | 65.5% | 0 | 0 | 0 | 13.9s |
| gson | java | `854c8255` | 273 | 4736 | 47834 | 62.2% | 34.1% | 0 | 0 | 0 | 10.7s |
| newtonsoft-json | csharp | `09bb545d` | 977 | 10491 | 76920 | 52.9% | 0.0% | 0 | 0 | 0 | 20.6s |
| ripgrep | rust | `3fce3b5b` | 125 | 3755 | 29431 | 47.1% | 22.8% | 0 | 0 | 17 | 3.5s |
| sinatra | ruby | `cb22afd7` | 159 | 3268 | 24701 | 55.8% | 31.4% | 0 | 0 | 0 | 2.1s |
| guzzle | php | `93939470` | 145 | 3451 | 43658 | 57.7% | 45.1% | 0 | 0 | 0 | 6.5s |

Counts are deterministic: two recording runs on the same machine produced identical numbers
for every column except `Build`.

### How the bands were chosen

A pinned commit parsed by a fixed build has no measurement noise, so the bands do not model
noise. They model how much intentional change the project may make before someone has to
re-record. The tolerances live in the `bands` block of `tests/corpus_baselines.json` so a
widened band shows up in a diff like any other change.

| Property | Band | Why |
|---|---|---|
| `files_parsed`, `file_nodes` | -2% / +25% | The inventory of a fixed commit moves only when the ignore rules or the supported-extension list change. -2% is "must not lose files"; +25% leaves room for a newly supported extension. |
| `total_nodes` | -8% / +40% | -8% is several hundred nodes on every repo here, far outside any legitimate tidy-up. +40% admits a whole new node kind without a forced re-record while still catching runaway duplication. |
| `total_edges` | -10% / +50% | Wider in both directions because resolvers routinely trade edges for precision. -10% still means one relationship in ten stopped being recorded. |
| `resolved_edge_share`, `imports_resolved_share` | floor at baseline -5pp | A floor in percentage points, not a ratio, so a repo near 0.20 and one near 0.60 get the same absolute protection. 5pp is roughly a thousand edges on the larger repos. |
| `parse_errors`, `files_without_nodes`, `dangling_contains_edges` | ceiling at the recorded value | These are all "the build silently lost something". They may fall, never rise. |
| `control_char_names` | must be 0 | A fixed rule, not a trend. |
| `build_seconds` | `max(3x, +20s)` | Wall clock varies with the machine. 3x catches a quadratic resolver; the +20s term keeps the sub-2-second repos from failing on scheduler noise. |
| `primary_language_present` | must hold | A dropped extension mapping otherwise looks like a small node-count change. |

### Reading a failure

Each failure names the property, the recorded value, the measured value, the delta and the
band. Dropping `".go": "go"` from the parser's extension map produces:

```text
gin (go) @ 5c00df8afadd: 5 of 12 properties moved out of band
  - files_parsed fell below its band: baseline=109 measured=11 delta=-98 (-89.9%), allowed [106.8, 136.2] (x0.98..x1.25)
  - total_nodes fell below its band: baseline=1870 measured=275 delta=-1595 (-85.3%), allowed [1720.4, 2618.0] (x0.92..x1.4)
  - primary_language_present dropped: baseline=1 measured=0 delta=-1. gin is a go project but the graph holds languages ['yaml']
```
