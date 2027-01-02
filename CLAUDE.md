# CLAUDE.md - Project Context for Claude Code

## Project Overview

code-review-graph is a local-first knowledge graph for code review. It parses a repository with Tree-sitter (plus targeted fallbacks), stores nodes and edges in SQLite, updates the graph incrementally from Git changes, and serves compact context over MCP and the CLI to AI coding tools. Supported platforms are the entries in `PLATFORMS` in `skills.py`: Claude Code, Codex, Cursor, Windsurf, Zed, Continue, OpenCode, MiMo Code, Antigravity, Gemini CLI, Qwen Code, Kiro, Qoder, GitHub Copilot, GitHub Copilot CLI, Hermes Agent, CodeBuddy Code and DeepSeek Harness.

## Graph Tool Usage (Token-Efficient)

When using code-review-graph MCP tools:

1. Call `get_minimal_context_tool(task="<description>")` first. It costs about 100 tokens and gives the overview.
2. Use `detail_level="minimal"` unless that is not enough. Leave `semantic_search_nodes_tool(include_source=True)` and `get_review_context_tool` at standard, as minimal drops the source.
3. Prefer `query_graph_tool` with a specific target over broad `list_*` calls.
4. Follow the `next_tool_suggestions` field in each response.
5. Target: about 5 tool calls per task. Source snippets stand in for file reads.

All registered tool names end in `_tool`. The 30 tools are defined in `main.py`.

## Architecture

Core package `code_review_graph/` (Python 3.11+):

- `main.py`: FastMCP server entry point. Registers 30 tools and 5 prompts.
- `tools/`: tool implementations by domain: `build.py`, `query.py`, `review.py`, `context.py`, `flows_tools.py`, `community_tools.py`, `refactor_tools.py`, `docs.py`, `registry_tools.py`, `analysis_tools.py`; shared helpers in `_common.py`.
- `prompts.py`: 5 MCP prompts (review_changes, architecture_map, debug_issue, onboard_developer, pre_merge_check).
- `cli.py`: the `code-review-graph` command. `doctor.py`: the read-only `doctor` command (every copy on PATH and its version, the version each MCP entry runs, the graph's schema and freshness, the hooks). `stdio.py`: UTF-8 output on consoles with an older encoding. `errors.py`: errors the CLI prints as one `Error:` line and MCP tools return as `status: error`. `daemon.py` and `daemon_cli.py`: the `crg-daemon` multi-repo watch daemon. `multi_worktree.py`: `serve --multi-worktree`, one child server per linked Git worktree. `hook_update.py`: the `hook-update` and `hook-status` commands, which act on the repository that holds the edited file, and `hook-sync`, which the Git post-checkout, post-merge, post-rewrite and pre-commit hooks run to update the graph in the background.
- `parser.py`: Tree-sitter multi-language parser with fallbacks for notebooks and other formats. `custom_languages.py`: languages defined in `.code-review-graph/languages.toml` (see docs/CUSTOM_LANGUAGES.md).
- `doc_links.py`: Markdown and RST headings as `DocSection` nodes, and the pass after each build and update that links them to the code symbols and files they name (`REFERENCES` edges marked `extra.doc_cite`), so `detect-changes` lists docs that may now be wrong.
- `graph.py`: SQLite graph store (nodes, edges, impact analysis). `migrations.py`: schema migrations; the current schema version is 15 and must equal `SUPPORTED_SCHEMA_VERSION` in the VS Code extension (CI checks this).
- `incremental.py`: full build, Git/SVN change detection, incremental update, stale-file reconciliation, watch mode. `watch_observer.py`: makes the watchdog observer, and closes each Windows folder handle only once. `js_config_scope.py`: which JS and TS files an update re-parses when a `tsconfig.json`, `jsconfig.json`, `package.json` or `pnpm-workspace.yaml` changes. `locking.py`: the cross-process lock that lets one graph write run at a time. `pending_updates.py`: the notes a skipped update leaves, so the lock holder runs one more pass for edits made during its write. `build_state.py`: records whether the last build finished, so the next `update` can repair a half-built graph. `parser_epoch.py`: records which parser built the graph (`PARSER_EPOCH`, the tree-sitter-language-pack and crg versions) in the metadata table; when the epoch or grammars change, a plain `update` re-parses every file once, or, when that would be slow, leaves it and `status` and `doctor` ask for `build`. Bump `PARSER_EPOCH` with any parser change that alters stored rows. `build_summary.py`: the short summary `build` and `update` end with (source files no parser reads, the slow or large files with the ignore line that skips each, a small-repository note). `postprocessing.py`: shared post-build pipeline (signatures, flows, communities, FTS). `git_runner.py`: runs every git command with the repository's own fsmonitor, external diff, textconv, signature check, hooks and partial-clone fetches turned off.
- Post-build resolvers: `python_resolver.py`, `jedi_resolver.py` (optional `enrichment` extra), `spring_resolver.py`, `event_resolver.py`, `aop_resolver.py` (Spring AOP advice), `temporal_resolver.py`, `config_keys.py`, `scoped_resolver.py` (PHP, Rust; it runs `csharp_resolver.py` for C# namespaces), `inheritance.py` (which ancestor declares an inherited method), `rescript_resolver.py`, `hcl_resolver.py`, `tsconfig_resolver.py` (tsconfig and jsconfig path aliases), `workspace_resolver.py` (npm, yarn and pnpm workspace package names), `npm_alias_resolver.py` (npm aliases that point at a workspace package), `helm.py` (Helm templates that read `.Values` import their chart's `values.yaml`).
- `flows.py`: execution flows and criticality. `communities.py`: Leiden via igraph (optional) or file-based grouping, plus the architecture overview. `analysis.py`: hub and bridge nodes, knowledge gaps, surprise scoring, suggested questions.
- `search.py`: FTS5 keyword search combined with optional vector search. `embeddings.py`: providers for local sentence-transformers, OpenAI-compatible endpoints, Google Gemini, MiniMax and Voyage AI.
- `changes.py`: risk-scored change analysis. `change_details.py`: the bounded `--details` sections of `detect-changes` (risk, communities, hubs, coupling, impact, gaps, graph, or all) for the GitHub Action comment. `refactor.py`: rename preview, dead code, suggestions. `hints.py`: `next_tool_suggestions`. `uncertainty.py`: `confidence` notes on empty results and on answers that are part guesses. `context_savings.py`: estimated context-savings metadata. `context_history.py`: the opt-in local log of those estimates (`CRG_CONTEXT_HISTORY=1`) and the `context-history` command's reader.
- `visualization.py`: D3.js HTML graph (D3 is bundled in `assets/`). `visualize_server.py`: the `visualize --serve` server, which answers only the page, its D3 copy and its `--sidecar` file, behind the loopback Host/Origin checks. `neighbourhood.py`: seeded k-hop views and the path between two symbols. `exports.py`: JSON, GraphML, Neo4j Cypher, Obsidian, SVG. `wiki.py`: Markdown wiki. `graph_diff.py`: snapshot diffing. `memory.py`: stored Q&A feedback.
- `skills.py`: `install` (platform MCP configs, hooks, skills, instruction blocks). `install_plan.py`: every install read and write goes through it, so `install --dry-run` can show each change as a diff and a real install writes nothing before its question is answered. `codex_skill.py`: the global Codex skill under `$CODEX_HOME/skills/`. `dsh.py`: adds and removes the server row in the DeepSeek Harness patch file `$DSH_HOME/cordis.patch.yml` (default `~/.dsh/cordis.patch.yml`). `_legacy_instructions.py`: instruction blocks shipped by earlier releases. `jsonc.py`: comment-preserving JSONC tokenising and splices, shared by install and uninstall so neither flattens a commented config. `install_manifest.py`: the record of the files install wrote in the repository (`.code-review-graph/install-manifest.json`, even with `--data-dir`), which build and change discovery leave out until Git tracks them. `install_gitignore.py`: the opt-in `install --gitignore` block listing the files a run created. `uninstall.py`: reverses `install`. `enrich.py`: PreToolUse hook enrichment. `forget.py`: drops files from the graph. `registry.py`: multi-repo registry. `http_origin_guard.py`: Host/Origin checks for `serve --http`. `token_benchmark.py` and `eval/`: benchmarks. `constants.py`: shared constants.
- `code_review_graph/docs/LLM-OPTIMIZED-REFERENCE.md`: the reference served by `get_docs_section_tool`.

VS Code extension: `code-review-graph-vscode/` (TypeScript, separate `package.json` and `tsconfig.json`). Reads `.code-review-graph/graph.db` directly.

Database: `.code-review-graph/graph.db` (SQLite, WAL mode).

## Key Commands

```bash
# Development
uv run pytest tests/ --tb=short -q
uv run ruff check code_review_graph/ tests/ scripts/
uv run mypy code_review_graph/ --ignore-missing-imports --no-strict-optional

# Graph
uv run code-review-graph build              # full build
uv run code-review-graph update             # incremental update
uv run code-review-graph status             # graph statistics
uv run code-review-graph detect-changes     # risk-scored change analysis (read-only)
uv run code-review-graph doctor             # which copies run, the graph, the hooks (read-only)
uv run code-review-graph forget PATH        # drop files from the graph
uv run code-review-graph serve              # MCP server (stdio; --http for localhost)
uv run code-review-graph wiki               # Markdown wiki
uv run code-review-graph register <path>    # add a repo to the multi-repo registry
uv run code-review-graph eval --all         # benchmarks
uv run code-review-graph --help             # full command list
```

## Code Conventions

- Line length 100 (ruff). Python 3.11+.
- SQL: parameterised queries with `?` placeholders. Never format values into SQL strings.
- Errors: catch specific exceptions and log with `logger.warning` or `logger.error`.
- Threads: `threading.Lock` around shared caches; SQLite opened with `check_same_thread=False`.
- Node names: pass through `_sanitize_name()` before returning them to MCP clients.
- File reads: read the bytes once, hash them, then parse the same bytes.

## Security Invariants

- No `eval()`, `exec()`, `pickle` or `yaml.unsafe_load()`.
- No `shell=True` in subprocess calls.
- `_validate_repo_root()` requires an existing directory containing `.git`, `.svn` or `.code-review-graph`, which blocks path traversal through `repo_root`. A root from a tool call may also not be the home folder (`HOME` or the account's own home), a folder above it or crg's state folder (`crg_home()`), and that state folder is not a project marker. These are matched by file identity, not spelling, so a case-changed path, a firmlink or a share path to the same folder is refused too. Only `serve --repo`, `CRG_REPO_ROOT`, the CLI's own root and the hook update may name such a folder; `serve --multi-worktree` passes that trust to its children only when it had one of those.
- `get_review_context` reads source only for files Git tracks, or files the graph holds that Git does not ignore, judged by the file each path really leads to.
- `_sanitize_name()` removes ASCII control characters, writes characters that draw nothing or change the order text is shown in (zero-width characters, direction overrides, tag characters, C1 controls) as visible `\u{...}` escapes, and caps names at 256 characters. `query_graph_tool` and `refactor_tool` read the escapes back.
- `escH()` in `visualization.py` escapes HTML entities including quotes and backticks; `</script>` is escaped inside embedded JSON.
- D3.js is bundled and loaded with an SRI hash; the CDN fallback carries the same hash.
- `http_origin_guard.py` validates Host and Origin for `serve --http`; `visualize --serve` uses the same checks and answers only a fixed list of paths.
- API keys come from environment variables only.

## Test Structure

`tests/` holds over 100 pytest modules. The main groups:

- Core: `test_parser.py`, `test_graph.py`, `test_incremental.py`, `test_tools.py`, `test_main.py`, `test_cli*.py` (`test_cli_help.py`: the banner, `--help` and "Did you mean"), `test_doctor.py`, `test_quiet_first_build.py` (a first build logs one schema line).
- Features: `test_flows.py`, `test_communities.py`, `test_changes.py`, `test_refactor.py`, `test_search.py`, `test_hints.py`, `test_prompts.py`, `test_wiki.py`, `test_embeddings.py`, `test_eval.py`, `test_registry.py`, `test_migrations.py`, `test_uncertainty.py`, `test_context_savings.py`, `test_token_budget.py` (per-tool token budgets), `test_unknown_review_base.py`, `test_detect_changes_brief_priorities.py`, `test_graph_fresh_after_hooked_commit.py`, `test_tool_suggestion_names.py` (`next_tool_suggestions` use registered `_tool` names), `test_parser_epoch.py` (the parser record, and what `update`, `status`, `doctor` and the MCP tools do when it changes), `test_doc_links.py` (docs linked to the code they name).
- Languages: `test_multilang.py`, `test_custom_languages.py`, `test_notebook.py`, plus per-language files such as `test_php_*.py`, `test_spring_*.py`, `test_kotlin_imports.py`, `test_go_embeddings.py`, `test_cpp_*.py`, `test_typescript_node_extensions.py`, `test_tsconfig_resolver.py`, `test_workspace_resolver.py`, `test_update_follows_import_settings.py`, `test_hcl_parser.py`, `test_dbt_parser.py`, `test_ansible_parser.py`.
- Regression modules are named after the behaviour they pin, not the PR that produced them. The originating PR number goes in the module docstring.
- Watch and daemon: `test_watch_*.py`, `test_daemon*.py`.
- Install and platforms: `test_skills.py`, `test_cli_install.py`, `test_uninstall.py`, `test_git_hook_worktree.py`, `test_hermes_install.py`, `test_qoder_bundled_skills.py`, `test_installer_ownership.py` (what install may rewrite and what belongs to the user), `test_install_gitignore_block.py` (the opt-in `--gitignore` block), `test_install_manifest.py` (the record of the files install wrote), `test_install_files_stay_out_of_graph.py` (build and review leave those files out until Git tracks them), `test_install_outputs_are_ignored.py` (what install writes in this checkout is tracked or in the root `.gitignore`), `test_sync_hooks_update_in_background.py` (the git hooks update in the background, one at a time, and pre-commit waits a few seconds at most), `test_released_shapes.py` (reads the hooks and MCP entries every released tag wrote and requires them to still be recognised; needs tags, skips without them), `test_platform_lifecycle.py` (opt-in marker `platform_lifecycle`).
- Windows: `test_windows_compat.py`, `test_windows_path_identity.py`, `test_windows_watch_handles_close_once.py`.
- Docs and GitHub Action: `test_documentation.py`, `test_readme_parity.py` (README.md and its four translations must keep the same heading levels, code blocks, links, table rows and language switcher), `test_action_render.py`.
- Distribution gate: `test_packaging.py`, marked `packaging` and **skipped by default**. Builds a wheel and an sdist with `python -m build`, installs each into its own virtual environment, and drives the installed program with the checkout out of reach. Needs network and takes a couple of minutes. The `release-checks` job runs it on every pull request; by hand, `uv run --python 3.13 python -m pytest tests/test_packaging.py -m packaging`.
- The checks themselves: `test_every_opt_in_suite_runs_in_ci.py`, `test_ci_result_covers_every_job.py`, `test_dependency_floors.py` (floors, locked installs), `test_environment_does_not_reach_tests.py` (the caller's settings and API keys are cleared before any test or shared fixture), `test_changed_lines.py` and `test_test_proof.py` (the two scripts behind the jobs of those names), `test_workflow_rules.py` (in every workflow: actions pinned to a full commit SHA, a time limit on each job, no write access or secret for a job that runs a pull request's code; plus the rules of the nightly, mutation, eval and promote workflows), `test_flaky_report.py` (`scripts/flaky_report.py`), `test_promotion_gate.py` (the gate's script and workflow, and the checks before a release is uploaded), `test_publish_only_from_main.py` (runs the publish workflow's own check steps).
- `tests/fixtures/`: sample files per supported language.

## CI Pipeline

`.github/workflows/ci.yml`. Every job installs the versions in `uv.lock` through `.github/actions/setup`, except `minimum-dependencies`. Actions are pinned to a commit.

- ci-result: waits for every job below that must pass, and is red if one failed or was cancelled. `tests/test_ci_result_covers_every_job.py` fails if a job is missing from it or has no time limit.
- lint: `uv lock --check`, then ruff on the package, `tests/` and `scripts/`, on Python 3.11.
- type-check: mypy.
- security: bandit with the exemptions in `pyproject.toml`.
- schema-sync: `LATEST_VERSION` in `migrations.py` must equal `SUPPORTED_SCHEMA_VERSION` in the VS Code extension.
- test: pytest on Python 3.11, 3.12 and 3.13, in parallel on every CPU with pytest-xdist (in the `dev` extra); coverage is measured over the whole suite, child processes included, and must be at least 89%. The 3.13 leg adds the `enrichment` and `communities` extras and the longer fuzz and property runs.
- opt-in-suites: `-m "cli_surface or platform_lifecycle or exports or surface or action_e2e"`, then `-m concurrency`. `tests/test_every_opt_in_suite_runs_in_ci.py` fails if a marker has no job that runs on every pull request; only `corpus` is left to the promotion gate.
- release-checks: the upgrade, packaging and determinism suites through `scripts/promotion_gate.py`.
- changed-lines (PRs into `staging`): `scripts/changed_lines.py` fails when under 85% of the changed package lines ran and more than ten did not, or when the coverage report leaves a changed file out.
- test-proof (PRs into `staging`): `scripts/test_proof.py` runs the changed test files in random order, which blocks, and says how many skipped, then on the old code, which only reports.
- vscode: lint, test and compile of the extension on Node 22.
- viz-browser: the browser tests (`-m browser`, needs the `browser-test` extra). Only reports.
- e2e: the real MCP client tests (`-m e2e`) on Linux, macOS and Windows. The Windows leg only reports.
- minimum-dependencies: pytest at the exact floors in `.github/requirements-minimum.txt`, with everything else held by `.github/constraints-minimum.txt`, on the same three Pythons. Raise a floor in `pyproject.toml` and those files together; `tests/test_dependency_floors.py` checks they match.
- google-embeddings: with the `all` extra, constructs the Google provider and runs the local-model tests that need sentence-transformers.
- windows-native: a subset of the suite on windows-latest.

Other workflows, none of which runs on a pull request:

- `promotion-gate.yml` (a push to `testing`): upgrade, packaging, determinism, the suite at the same 89% floor, e2e, corpus and browser, from `uv.lock`. Its `Gate result` job is the check `publish.yml` reads.
- `publish.yml` (a published release): uploads to PyPI only if the tag is on `main`, the tag is the version in `pyproject.toml`, `Gate result` succeeded on the merge commit's second parent (`scripts/promotion_gate.py release`), and `twine check --strict` passes.
- `promote.yml` (by hand): opens a promotion pull request with a QA note to fill in. It never merges.
- `nightly.yml` (each night on `staging`, main repository only): the suite on the newest versions of every package on Python 3.13 and 3.14; the suite three times in random order, then `scripts/flaky_report.py`; the whole suite on macOS and Windows; the pinned outside repositories; `pip-audit`, `npm audit` and a build of the `Dockerfile`. Only its last job has `issues: write`: it keeps the issue "Nightly run on staging" up to date and comments when the result changes.
- `mutation.yml` (weekly, main repository only): cosmic-ray on `http_origin_guard.py`, `tools/_common.py`, `locking.py`, `multi_worktree.py` and `git_runner.py`, one job each, only when the module or its tests changed that week. Lists survivors and the changes not tried; a survivor never fails it.
- `eval.yml` (weekly): the two smallest benchmarks; red when the eval command fails.

## Branching Model

Three long-lived branches, one direction: feature PR → `staging` (default) → `testing` → `main` → tag → PyPI.
Open every PR against `staging`. Never push to or open PRs against `testing` or `main`; those only
receive promotion PRs, always merged with a merge commit.

**No promotion is automatic.** A person reviews and merges every `staging` → `testing` and
`testing` → `main` PR by hand, however green the checks are; no workflow may merge a PR, and
`tests/test_promotion_is_manual.py` enforces that. Full rules in CONTRIBUTING.md "Branching and
promotion".

<!-- code-review-graph MCP tools -->
## MCP Tools: code-review-graph

**This project has a knowledge graph. Start with the code-review-graph
MCP tools to narrow scope, then read the source.** The graph is cheaper than scanning files and
gives you structural context (callers, dependents, test coverage) that file search cannot.

### When to use graph tools FIRST

- **Exploring code**: `semantic_search_nodes_tool(include_source=True, expand_neighbors=True)`
- **Understanding impact**: `get_impact_radius_tool` instead of manually tracing imports
- **Code review**: `detect_changes_tool` + `get_review_context_tool` instead of reading entire files
- **Finding relationships**: `query_graph_tool` with callers_of/callees_of/imports_of/tests_for
- **Architecture questions**: `get_architecture_overview_tool` + `list_communities_tool`

### Verify in the source

- Answer from `include_source=True, expand_neighbors=True`; read a file only if truncated.
- Do not change code from graph output alone: for any non-trivial change,
  read the implementation and the relevant tests before concluding.
- Verify the exact source when touching behavior, database logic, migrations, retries, fallbacks,
  recovery, or compatibility code.
- When the graph and the source disagree, the source wins. The graph may be stale.
- An empty graph result can mean "not indexed" or "not statically visible", not "does not exist".

### Key Tools

| Tool | Use when |
| ------ | ---------- |
| `detect_changes_tool` | Reviewing code changes — gives risk-scored analysis |
| `get_review_context_tool` | Need source snippets for review — token-efficient |
| `get_impact_radius_tool` | Understanding blast radius of a change |
| `get_affected_flows_tool` | Finding which execution paths are impacted |
| `query_graph_tool` | Tracing callers, callees, imports, tests, dependencies |
| `semantic_search_nodes_tool` | Finding functions/classes by name or keyword |
| `get_architecture_overview_tool` | Understanding high-level codebase structure |
| `refactor_tool` | Planning renames, finding dead code |

### Workflow

1. The graph auto-updates on file changes (via hooks).
2. Use `detect_changes_tool` for code review.
3. Use `get_affected_flows_tool` to understand impact.
4. Use `query_graph_tool` pattern="tests_for" to check coverage.
<!-- /code-review-graph MCP tools -->
