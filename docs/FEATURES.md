# Features

What code-review-graph does, then the highlights of each release. Every change is in
[CHANGELOG.md](../CHANGELOG.md).

## Feature list

| Feature | Details |
|---------|---------|
| **Incremental updates** | Parses again only files whose hash changed, and the JS and TS files whose imports a changed `tsconfig.json`, `jsconfig.json`, `package.json` or `pnpm-workspace.yaml` can move. On a ~3,000-file repo a two-file edit takes ~2.5 s on the hook path ([measured](REPRODUCING.md#incremental-update-latency)). |
| **Languages and notebooks** | See [Supported languages](USAGE.md#supported-languages). |
| **Framework-aware PHP parsing** | Composer PSR-4 imports kept inside the repository, Blade template references, Laravel Route-to-controller and Eloquent relationship edges when the source shows evidence for them, and classes taken from the Laravel container |
| **Framework-aware Java parsing** | Spring dependency-injection call resolution, request endpoints and WebFlux routes, scheduled triggers, application-event publisher-to-listener edges, Spring AOP advice edges, Temporal workflow and activity edges, and Spring Boot config keys indexed without their values |
| **Blast-radius analysis** | Which functions, classes and files a change is likely to affect |
| **Auto-update hooks** | Editor hooks, git hooks (before each commit, after checkout, merge and rebase) and watch mode update the graph as you work. An edit saved while another update runs is added before that update ends |
| **Semantic search** | Optional vector embeddings through sentence-transformers, Google Gemini, MiniMax, Voyage AI, or any OpenAI-compatible endpoint |
| **Interactive visualisation** | D3.js force-directed graph with search, community legend toggles and nodes sized by links, plus a neighbourhood view seeded from a symbol, file, flow or change |
| **Hub and bridge detection** | Most-connected nodes and chokepoints (betweenness centrality) |
| **Surprise scoring** | Unexpected coupling: across communities, across languages, from the edge of the graph to a hub |
| **Knowledge gap analysis** | Isolated nodes, untested hotspots, thin communities, import cycles |
| **Suggested questions** | Review questions drawn from bridges, hubs and surprises |
| **Edge confidence** | Four tiers (EXTRACTED, INFERRED, AMBIGUOUS, UNRESOLVED) with scores on edges, so a call the graph could not bind says so |
| **Graph traversal** | Breadth-first or depth-first walks from any node, with a depth and a token budget; `path_to` shows how one symbol reaches another and names the weakest hop |
| **Export formats** | GraphML, Neo4j Cypher, Obsidian vault, JSON, and SVG (SVG needs matplotlib from the `eval` extra) |
| **Token benchmarking** | `code_review_graph/token_benchmark.py` measures whole-corpus tokens against graph query tokens per question |
| **Estimated context savings** | `context_savings` metadata (`estimated`, `saved_tokens`, `saved_percent`) on review, impact, detect-changes and architecture answers |
| **Community auto-split** | Communities above 25% of the graph are split again with Leiden |
| **Execution flows** | Call chains from entry points, sorted by weighted criticality |
| **Community detection** | Leiden clustering, with the resolution scaled to the graph's size |
| **Architecture overview** | Architecture map from communities, with coupling warnings |
| **Risk-scored reviews** | `detect_changes` maps diffs to affected functions, YAML and JSON paths, flows and test gaps |
| **Custom languages** | New languages through `.code-review-graph/languages.toml`, no fork needed |
| **GitHub Action** | One risk-scored comment on each pull request in CI, with an optional `fail-on-risk` merge gate |
| **Refactoring tools** | Rename preview, dead code detection that knows frameworks, suggestions from communities |
| **Wiki generation** | Markdown wiki from community structure |
| **Multi-repo registry** | Register several repos and search across them |
| **Multi-repo daemon** | `crg-daemon` watches several repos as child processes, with health checks and restarts |
| **MCP prompts** | 5 workflow templates: review, architecture, debug, onboard, pre-merge |
| **Full-text search** | FTS5 search mixed with vector similarity |
| **Local storage** | One SQLite file in `.code-review-graph/`; no outside database or cloud service |
| **Setup check** | `code-review-graph doctor` checks every copy, MCP entry, hook and the graph, and changes nothing |

## v2.4.0.1 (Current)
- **`code-review-graph doctor`**: lists every copy on PATH with its version, the version each MCP entry and hook runs, the graph's schema, whether the graph is current with HEAD and whether the last build finished. It changes nothing, exits 1 when a check fails, and takes `--json`.
- **Entries and hooks run the copy that ran `install`**: an older copy first on PATH no longer answers in its place. They start Python with `-P`, so a file in the repository is never loaded in place of an installed module. Run `install` again to update them.
- **`install` writes only for the tools it finds**, and keeps a record of the files it wrote in `.code-review-graph/install-manifest.json`. `build` and reviews leave those files out until Git tracks them, so a first review shows your change, not `.mcp.json`.
- **More calls reach the right code**: Go calls on a value with a declared type (#1262), Python calls on a value typed by a method's return annotation (#1261) and PHP classes from the Laravel container (#850). `new` in C# (#1227), JavaScript and TypeScript counts as a call to the class. A function passed by name, as in `<button onClick={handleSave}>`, gets a `REFERENCES` edge, so `dead-code` no longer lists it (#1235).
- **More tests are found**: C# tests marked `[Fact]`, `[Theory]`, `[TestMethod]`, `[DataTestMethod]`, `[TestCase]` or `[TestCaseSource]` (#1223), and code a test calls from an inline arrow callback (#1236). Java records are indexed as classes.
- **Large builds use far less memory**: files go to the parse workers in chunks of up to 20, so the parsed files waiting to be written no longer grow with the size of the repository (#1232).
- **Clearer CLI**: `detect-changes --brief` lists the top three things to review with their risk, callers and tests; a mistyped command suggests the right one; the banner lists every command in groups. `serve --multi-repo` works over stdio (#311).
- **Stricter defaults**: `serve --http` on a host that is not localhost needs `--allow-remote`, MCP tool calls can no longer choose the local embedding model, and a tool call's `repo_root` cannot be your home folder. See the CHANGELOG's *Upgrade notes*.
- **Same schema, 15**: nothing migrates, and VS Code extension 0.4.0 still reads the graph. Run `build` once to pick up the parse fixes. This is the first release since 2.2.3.1 with four numbers; pip, pipx and uv put it after 2.4.0 and before 2.4.1.
- **To upgrade**: run `install` again, then `build` once. See [Upgrading](USAGE.md#upgrading).

## v2.4.0
- **Two new platforms, 18 in all**: `install --platform mimo` for MiMo Code (#688) and `install --platform dsh` for DeepSeek Harness (#1101). Install keeps the comments and other entries in their config files, and `uninstall` takes the entry out again.
- **More file types**: HTML pages (inline scripts, `<script src>` imports, `onclick` calls), XSLT stylesheets, Liquid templates, JSON and plain YAML (key paths and value types, never values), Oracle PL/SQL, Robot Framework, and `.cjs` and `.kts` files, which every build used to skip. Translation files keep only a file node, so they no longer flood the graph.
- **Calls the graph could not check no longer look real**: an edge never keeps a qualified name that has no node (#984), and `CALLS`, `REFERENCES` and `TESTED_BY` edges carry a `confidence_tier` (`EXTRACTED`, `INFERRED`, `AMBIGUOUS` or `UNRESOLVED`). On ripgrep, 729 invented call targets went to 0. `callers_of`, `callees_of` and `references_to` say when part of an answer is only name matches.
- **Inherited methods and workspace packages are followed**: a call through a subclass reaches the ancestor that declares the method, and imports of npm, yarn and pnpm workspace packages, npm aliases and tsconfig `baseUrl` reach the real source file.
- **Better `tests_for`**: Java and Ruby tests are found (spring-petclinic 5 → 61 symbols with a test, sidekiq 198 → 443), PHP tests through the Laravel container are listed as guesses, and the answer is the same on every run.
- **`detect_changes` sees deleted code**: a diff that only removes lines now names the removed functions and classes in `removed_symbols`, with the callers that still use them, and a removed symbol that is still used raises the risk score.
- **`path_to` and source with search**: `query_graph_tool` answers how one symbol reaches another, and `semantic_search_nodes_tool` can attach each hit's source and its direct neighbours, so an agent need not open the files.
- **Safer `install`**: `--dry-run` shows each file as a diff and a real install writes nothing until you answer; hook settings with comments are merged, not wiped; new `post-checkout`, `post-merge` and `post-rewrite` git hooks keep the graph in step with branch switches and pulls.
- **One write at a time**: `build`, `update`, `postprocess`, `forget`, `embed` and `watch` share a per-repository write lock. A second writer exits `75`, or waits with `--wait`, instead of repeating the work, and a watcher keeps its changes and tries again.
- **Smaller graphs**: schema v15 drops three tables nothing read and three covered indexes; a new graph of this repository is 17% smaller. Schema 13 → 15 runs on first open, rolling back needs a rebuild, and VS Code extension 0.4.0 is needed for v15. See the CHANGELOG's *Upgrade notes*.
- **New opt-in settings**: Jedi enrichment (`--enrich`), the steering hook (`install --steering`), `install --gitignore`, `--follow-symlinks`, a local context-savings log (`CRG_CONTEXT_HISTORY=1`), a vector cache (`CRG_VECTOR_CACHE=1`), `serve --http --multi-repo`, `serve --multi-worktree` and the Action's `details` input. All are off by default.
- **Run from a container**: a `Dockerfile` for Docker and Podman. Mount the repository at `/workspace`; the graph stays in that repository. No image is published. See [Run with Docker or Podman](USAGE.md#run-with-docker-or-podman).
- **More answers from the graph**: `impact --detail-level compact` and `get_impact_radius_tool(detail_level="compact")` give ranked file paths and counts, capped by `max_files`, and list changed files with no nodes in `unmatched_files`; `get_knowledge_gaps_tool` reports `import_cycles`; static Laravel routes give `Endpoint` nodes and `HANDLES` edges; Spring AOP advice reaches its targets, with new `advises` and `advised_by` query patterns; read-only tools carry `readOnlyHint`; Codex gets a global skill with a read-only CLI fallback.

## v2.3.9
- **Go and Ruby imports resolve into the repository**: Go reads the module path from the nearest `go.mod` and maps an in-repo import to the package directory it names; Ruby resolves `require_relative` against the requiring file and `require`, `load`, `autoload` and `require_all` against the repository's load roots. `importers_of` for cli/cli's `pkg/iostreams/color.go` goes from 0 to 424. A package or directory target is one edge tagged `extra.import_scope` that the read path expands, so the edge count tracks import statements rather than imports times package size. Binding these imports costs build time and disk on every repository measured; the CHANGELOG records the numbers.
- **Every read-only MCP tool is bounded by a timeout**: tools that reach Git, a graph traversal, FTS, an embedding provider or the filesystem run on a worker thread and answer `status: error` naming themselves and the budget when they exceed `CRG_TOOL_TIMEOUT`, instead of leaving the client to time the request out as MCP error -32001. The write tools are deliberately not bounded, because a timeout cancels the wait and not the worker.
- **Change discovery fails loudly**: the new `CRG_DISCOVERY_TIMEOUT` (5 seconds by default, or `CRG_GIT_TIMEOUT` when you set that explicitly; an explicit `CRG_DISCOVERY_TIMEOUT` is used as given) bounds each Git command that works out what changed, and exhausting it raises rather than returning a false all-clear. `get_minimal_context_tool` previously spent up to ~130 seconds on five Git subprocesses of its own.
- **Dotted targets in `query_graph`**: targets such as `Details.QueryHandler.Handle` resolve through an indexed `nodes.symbol` column, added by migration v10.
- **Schema 9 → 13, and a rebuild is worth running**: migrations v10–v13 run on first open; v13 rewrites every node row and rebuilds the FTS5 index, so allow time for it on a large graph. VS Code extension 0.3.0 accepts v13; every earlier build rejects a migrated database, and the extension is published separately, so it has to be repackaged and reinstalled alongside the CLI. The parser fixes in this release only change a file's rows when that file is re-parsed, and `update` skips unchanged files, so run `code-review-graph build` once. See the CHANGELOG's *Upgrade notes*.
- **Seeded `visualize`**: `--seed-symbol`, `--seed-file`, `--seed-changed`, `--seed-flow` and `--path-from`/`--path-to` draw a neighbourhood within `--depth` hops instead of the whole repository, which past 3000 nodes fell back to one bubble per community.
- **Keyword search that finds things**: multi-word queries were matched as exact phrases and returned nothing; they are now tokenised, ANDed then ORed for recall. Docstrings and camelCase splits are indexed (`nodes.docstring`, `nodes.name_tokens`), raising inner-camel segment recall@20 from 24.7% to 54.7%.
- **Test gaps reached through a caller are their own class**: a helper the suite exercises only through its public caller carries no `TESTED_BY` edge and was reported flatly untested. It is now marked with `covered_via`/`covered_depth`/`covered_by` and given its own heading in the rendered pull-request comment — as a pointer, never as coverage: the gap set, the gap order and the risk score are unchanged. Bounded by `CRG_CALLER_TEST_ROUTE_DEPTH` (2) and `CRG_CALLER_TEST_ROUTE_MAX_CALLERS` (500).
- **Worktree-safe pre-commit hook**: the generated hook skips automatic checks inside a linked Git worktree, so a commit there cannot silently create a second graph for another branch. Set `CRG_HOOK_WORKTREES=1` to keep a graph for that worktree too. Reinstall upgrades the exact hook block written by earlier releases.
- **Partial builds are reported**: `update` and `build_or_update_graph_tool` report files that failed to parse — status `partial`, the files named in the summary, a warning on stderr — and a failed file keeps its previous graph rows instead of disappearing.
- **Faster builds**: per-file node and edge writes, bare-endpoint resolution and signature computation run as batched statements in a single transaction each, instead of one autocommitted row at a time.
- **Registry-scoped cross-repo search**: `cross_repo_search_tool` takes `repos`, a list of registry aliases or folder names, and reports names that matched nothing in `unknown` and ambiguous ones in `ambiguous`.
- **Automatic `staging` → `testing` promotion**: `.github/workflows/auto-promote.yml` opens and merges the promotion pull request once a day when every required check is green. Promotion to `main` is never automatic. Removed after 2.3.9: a person now reviews and merges every promotion.

## v2.3.6 to v2.3.8
- **Bounded MCP responses**: #849 found `get_affected_flows` returning ~247k tokens inside a workflow documented as "5 tool calls, 800 tokens total". A sweep of the other 29 tools found the same bug in ten more places: `list_communities` returned 206k tokens with default arguments, `get_community` 134k, `get_architecture_overview` 625k in standard mode. All are now capped under one contract: `total` (or a per-list `*_total`) reports the untruncated count, `truncated` marks a cut, and the summary says how many of how many are shown. Cap parameters reject values below 1 and reject booleans. `detail_level="minimal"` was added to the analysis and refactor tools. `tests/test_token_budget.py` pins the per-tool budget table so a removed cap fails CI. Four query tools (`get_impact_radius`, `find_large_functions`, `traverse_graph`, `semantic_search_nodes`) were still unbounded in the worst case (#888). After 2.3.9, `find_large_functions`, `traverse_graph` and `semantic_search_nodes` got hard ceilings and `CRG_MAX_IMPACT_NODES` reaches `get_impact_radius` (#895). See [COMMANDS.md](COMMANDS.md#result-bounds).
- **Framework-aware PHP parsing**: traits, enums, object creation and base clauses are indexed. Composer PSR-4 resolution is longest-prefix, multi-directory, cached and bounded to the repository. Blade references ignore comments and escaped directives. Laravel Route and Eloquent edges require explicit framework, import or receiver evidence.
- **Custom languages without forking**: a `.code-review-graph/languages.toml` file indexes any grammar shipped by tree-sitter-language-pack (extension map plus node-type lists, validated and capped). Built-in languages always win. See [CUSTOM_LANGUAGES.md](CUSTOM_LANGUAGES.md).
- **GitHub Action for risk-scored PR reviews**: the composite `action.yml` builds or restores the graph from the CI cache, runs `detect-changes` against the PR base, and updates one sticky comment with a risk table, affected flows, test gaps and the Token Savings line. Optional `fail-on-risk` merge gate. This repository runs it in `.github/workflows/pr-review.yml`. See [GITHUB_ACTION.md](GITHUB_ACTION.md).
- **`agent_baseline` eval benchmark**: compares graph queries with a grep-and-read-top-3 agent baseline instead of the whole-corpus baseline. Wired into all six pinned eval configs.
- **Co-change ground truth for `impact_accuracy`**: predictions are also graded against the files co-changed in the same commit. The graph-derived metric is labelled "circular (upper bound)".
- **Weekly eval CI**: `.github/workflows/eval.yml` runs a weekly cron on the two smallest pinned configs and uploads CSV artifacts with a job summary. The run goes red when the eval command fails.
- **docs/FAQ.md**: comparison with LSP, RAG and grep; when not to use it; verification steps; monorepo, worktree and registry guidance.
- **Contribution scaffolding**: issue forms (bug, feature, platform), a PR template mirroring the CONTRIBUTING checklist, and dependabot config for pip and GitHub Actions.
- **Windows fixes**: `daemon status` no longer fails with WinError 87 (#511). CLI `detect-changes` maps diff paths to absolute native paths, so it no longer reports 0 functions (#528).
- **Provider-name validation**: an unknown embedding provider raises an error listing the valid names instead of falling back to the local model.
- **Connection leaks fixed**: the five analysis MCP tools and the wiki-page tool close their SQLite connections (`try/finally store.close()`).
- **`fastmcp<4` cap**: the next fastmcp major release cannot break the server silently. Raised to `<5` once fastmcp 4 was tested (#970).
- **Worktree-safe git hooks**: `install` resolves the hooks directory with `git rev-parse --git-path hooks`, so linked worktrees and `core.hooksPath` (husky) setups get a working pre-commit hook.

## v2.3.5
- **Token Savings panel**: `detect-changes --brief` and the new `update --brief` print a boxed panel with the full-context baseline, graph response size, saved tokens, percentage, and a per-category breakdown (Functions / Tests / Risk / Other) that sums to the graph response size.
- **`--verify` flag**: adds a `Verified (tiktoken)` row computed with OpenAI's `cl100k_base` tokenizer. Calibration across 222 files put the aggregate estimate within about 1% of real tokens; see [REPRODUCING.md](REPRODUCING.md#calibration-table).
- **`update --brief`**: incremental update plus the risk panel in one command. `detect-changes --brief` is read-only against the existing graph; use `update --brief` when the graph may be stale (after a rebase or a large change set).
- **`embed` CLI subcommand**: embedding generation from the shell. Previously reachable only over MCP.
- **Deterministic eval pipeline**: all 6 eval configs pin upstream SHAs, `eval/runner.py` uses full clones with explicit `returncode` checks, and Leiden runs with a fixed seed (`CRG_LEIDEN_SEED=42`).
- **`multi_hop_retrieval` benchmark**: 11 hand-curated two-step tool-chain tasks (`hybrid_search` then `query_graph`) across the 6 test repos. Average score 0.909.
- **Richer semantic search**: embedding text includes the dotted form (`Module.Class.method`), word-split identifiers, and the enclosing module directory. The multi-hop score rose from 0.545 to 0.909.
- **Identifier-aware search boost**: `extract_query_identifiers` pulls dotted, snake_case and CamelCase tokens out of natural-language queries and doubles the score of matching qualified names in hybrid search.
- **Path normalisation fix**: `eval/runner.py` resolves repo paths before storing them, so eval-built and CLI-built graphs match and `update` does not create duplicate nodes.
- **Test-gap dedup**: the `Untested:` line in the brief summary dedupes by bare name.
- **FTS5 rebuild in eval**: the eval framework calls `run_post_processing` after `full_build`, so the FTS5 index is populated.

## v2.3.4
- **Estimated context savings**: review, impact, detect-changes and compact architecture responses include `context_savings` metadata (`estimated`, `saved_tokens`, `saved_percent`) where a baseline can be estimated.
- **Compact architecture overview by default**: `get_architecture_overview_tool` defaults to `detail_level="minimal"`. Use `detail_level="standard"` for member lists and per-edge detail.
- **Bounded change analysis**: `CRG_MAX_CHANGED_FUNCS`, `CRG_MAX_TRANSITIVE_FRONTIER` and `CRG_TOOL_TIMEOUT` keep large MCP review calls responsive. `CRG_TOOL_TIMEOUT` applies to read-only tools only; the tools that write (build, postprocess, embed, wiki, apply-refactor) are never cut short.
- **Windows MCP reliability**: local embedding models are pre-warmed on Windows before FastMCP starts worker dispatch, avoiding semantic-search deadlocks.
- **Parser correctness**: Rust `#[test]` and common async test attributes produce `Test` nodes.
- **Graph lookup correctness**: review, impact and file-summary tools resolve user-facing paths to stored graph paths; `callers_of` includes cross-file callers even when same-file callers exist.
- **Install/runtime reliability**: generated Codex/Claude hooks drain stdin, bundled docs ship in wheels, missing local embeddings report an unavailable status, and `.svn` roots pass validation.
- **CLI reliability**: `build --skip-postprocess` and `update --skip-flows` honour the requested post-processing level.
- **Broad parser surface**: see the language list in [USAGE.md](USAGE.md#supported-languages).
- **Local-first**: SQLite graph storage stays local, with no telemetry and no cloud-default behaviour.

## v2.0.0
- **22 MCP tools** (up from 9): 13 new tools for flows, communities, architecture, refactoring, wiki, multi-repo, and risk-scored change detection.
- **5 MCP prompts**: `review_changes`, `architecture_map`, `debug_issue`, `onboard_developer`, `pre_merge_check`.
- **18 languages** (up from 15): added Dart, R, Perl.
- **Execution flows**: trace call chains from entry points (HTTP handlers, CLI commands, tests), sorted by criticality score.
- **Community detection**: cluster related code with the Leiden algorithm (igraph) or file-based grouping.
- **Architecture overview**: architecture map with module summaries and cross-community coupling warnings.
- **Risk-scored change detection**: `detect_changes` maps git diffs to affected functions, flows, communities and test coverage gaps, in priority order.
- **Refactoring tools**: rename preview with edit list, dead code detection, community-driven refactoring suggestions.
- **Wiki generation**: markdown wiki pages for each community.
- **Multi-repo registry**: register several repositories and search across them with `cross_repo_search`.
- **Full-text search**: FTS5 virtual table with porter stemming for hybrid keyword and vector search.
- **Database migrations**: versioned schema migrations with automatic upgrade on startup.
- **Optional dependency groups**: `[embeddings]`, `[google-embeddings]`, `[communities]`, `[eval]`, `[wiki]`, `[all]`.
- **Evaluation framework**: benchmark suite with matplotlib reports.
- **TypeScript path resolution**: tsconfig.json `paths`/`baseUrl` alias resolution for imports.

## v1.8.4
- **Multi-word AND search**: `search_nodes` requires all words to match (case-insensitive).
- **Call target resolution**: bare call targets are resolved to qualified names using same-file definitions, improving `callers_of`/`callees_of`.
- **Impact radius pagination**: `get_impact_radius` returns a `truncated` flag and `total_impacted` count; `max_results` controls output size.
- **`find_large_functions_tool`**: find functions, classes or files above a line-count threshold.
- **15 languages**: added Vue SFC and Solidity.

## v1.8.3
- **Parser recursion guard**: `_MAX_AST_DEPTH = 180` prevents stack overflow on deeply nested ASTs.
- **Module cache bound**: `_MODULE_CACHE_MAX = 15,000` with automatic eviction.
- **Embeddings thread safety**: `check_same_thread=False` on the EmbeddingStore SQLite connection.
- **Embeddings retry**: exponential backoff for Google Gemini API calls.
- **Visualisation XSS hardening**: `</` escaped to `<\/` in JSON serialisation.
- **CLI error handling**: broad `except` split into specific handlers.
- **Git timeout**: configurable through `CRG_GIT_TIMEOUT` (build, update, watch).
- **Governance files**: CONTRIBUTING.md, SECURITY.md, CODE_OF_CONDUCT.md.

## v1.8.2
- **C# parsing fix**: language identifier renamed from `c_sharp` to `csharp`.
- **Watch mode thread safety**: SQLite connections compatible with Python 3.10/3.11 watchdog threads.
- **Full rebuild cleanup**: stale data from deleted files is purged during a full rebuild.
- **Dependency trim**: removed the unused `gitpython` dependency.

## v1.7.0
- **`install` command**: primary entry point for setup. `init` remains as an alias.
- **`--dry-run` flag**: preview what `install`/`init` would write.
- **PyPI auto-publish**: GitHub releases publish to PyPI.

## v1.6.4
- **Portable MCP config**: `init` generates a `uvx`-based `.mcp.json` with no absolute paths.
- **Removed symlink workaround**: the `_safe_path` helper for spaces in paths is no longer needed.

## v1.6.3
- **SessionStart hook**: Claude Code prefers graph MCP tools over full codebase scans at session start.
- **Marketplace ready**: plugin.json corrected for the Claude Code plugin marketplace.

## v1.6.2
- **24 audit fixes**: bug fixes, performance improvements, parser fixes, more tests.
- **C/C++ support**: classes, functions, imports, calls, inheritance.
- **Name extraction fixes**: Kotlin, Swift (`simple_identifier`), Ruby (`constant`).
- **Performance**: NetworkX graph caching, batch edge queries, chunked embedding search, git subprocess timeouts.
- **CI hardening**: coverage enforcement, bandit scan, mypy type checking.
- **Accessibility**: ARIA labels in the D3.js visualisation.

## v1.5.3
- **No git required**: `build`, `status`, `visualize` and `watch` work on any directory.
- **File organisation**: generated files moved into `.code-review-graph/` (auto-created `.gitignore`, legacy migration).
- **Visualisation density**: past 2,000 nodes the page starts collapsed (File nodes only); search bar, clickable edge type toggles, scale-aware layout for large graphs.

## v1.4.0
- **`init` command**: automatic `.mcp.json` setup for Claude Code.
- **Interactive D3.js visualisation**: `code-review-graph visualize` writes an HTML graph.

## v1.3.0
- **Python version check with Docker fallback**: detects Python 3.10+ and suggests Docker if unavailable.
- **`pip install code-review-graph`**: no git clone needed; `code-review-graph` command available after install.

## v1.2.0
- **Structured logging** throughout the codebase.
- **Watch debounce**: better file-change detection in watch mode.
- **CI**: GitHub Actions pipeline with test coverage reporting.

## v1.1.0
- **Watch mode**: `code-review-graph watch` rebuilds the graph on file changes.
- **Vector embeddings**: optional `[embeddings]` extra for semantic code search.
- **Go, Rust, Java** verified with dedicated tests.

## v1.0.0
- **Persistent SQLite knowledge graph** with no external database.
- **Tree-sitter multi-language parsing**: classes, functions, imports, calls, inheritance.
- **Incremental updates** via `git diff` with dependency cascade.
- **Impact-radius analysis**: BFS through the call, import and inheritance graph.
- **6 MCP tools**, **3 skills** (build-graph, review-delta, review-pr), and **PostToolUse hooks** (Write|Edit|Bash) for background updates.

## Privacy & Data
- Graph data is stored locally in `.code-review-graph/graph.db` (SQLite), auto-gitignored.
- No telemetry. Core graph and review workflows need no network access.
- Optional embedding features call local or remote services only when explicitly enabled.
- Respects `.gitignore` and `.code-review-graphignore`.
