# User Guide

Applies to code-review-graph 2.4.0.1.

- [Installation](#installation) and [supported platforms](#supported-platforms)
- [Uninstall](#uninstall)
- [Upgrading](#upgrading)
- [Core workflow](#core-workflow): build, review, watch, visualise, search, wiki
- [Context savings](#context-savings): the Token Savings panel and the opt-in history
- [Multi-repo daemon](#multi-repo-daemon)
- [Supported languages](#supported-languages) and [what gets indexed](#what-gets-indexed)
- [Ignore patterns](#ignore-patterns) and [symlinked folders](#symlinked-folders)
- [Environment variables](#environment-variables) and [embedding providers](#embedding-providers)
- [Tool filtering](#tool-filtering)
- [Run with Docker or Podman](#run-with-docker-or-podman)

## Installation

```bash
pip install code-review-graph
code-review-graph install    # set up the AI coding tools found on this machine
code-review-graph build      # parse the codebase
code-review-graph doctor     # optional: check the copies, the graph and the hooks
```

`install` finds which AI coding tools are on this machine and sets up only those: an MCP server entry for each, hooks and skills where the platform supports them, and graph instructions in the platform's rules file (`CLAUDE.md`, `AGENTS.md`, and others). It then names the tools it did not find (`Not found here, so not set up: ...`); `install --platform NAME` sets one up anyway. `--no-hooks`, `--no-skills` and `--no-instructions` skip those steps. `--dry-run` shows what each file would become, as one diff per file, and writes nothing. Without it, `install` lists the files it will change and asks about the instruction files before it writes anything; `--yes` answers yes for you, and Ctrl-C at the question stops with nothing written. With no terminal, as when an AI agent runs it, it takes the default answer, yes, and says so. Restart the editor or tool afterwards.

The MCP entry and the hooks run the copy of code-review-graph that ran `install`. Inside a Poetry or uv project that is `poetry run code-review-graph` or `uv run code-review-graph`. When `install` itself ran from `uvx` or a `uv tool` install, it is `uvx code-review-graph`. Otherwise it is the full path of the Python that ran `install`, with `-P -m code_review_graph`, so the folder it starts in is not searched for modules. Hooks name that Python (or `uvx`) and fall back to `code-review-graph` on PATH when it is gone, as on a teammate's machine. So run `install` from the environment you want to use, and again after you move or upgrade the package. `code-review-graph doctor` shows which copy each one runs and exits 1 when one is out of step. It also fails on an MCP entry or hook that starts the package with `-m` but no `-P`, as releases before 2.4.0.1 wrote: run `install` again to rewrite it. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

`--steering` is off by default and only for Claude Code. It adds a hook that puts graph context, such as callers, callees, flows and tests, beside each `Grep`, `Glob`, `grep` or `rg` command and `Read`. That steers the model towards the graph, but it changes what the model sees on every one of those calls: on Flask, about 0.12 seconds and up to about 220 tokens each. `--no-steering` removes only that hook, and `uninstall` removes it too. A failed lookup never stops the tool call.

`install` always adds `.code-review-graph/` to `.gitignore`. The other files it writes, such as `.claude/`, `.mcp.json` and `CLAUDE.md`, stay visible to git, because a team may want to commit them. Pass `--gitignore` to ignore them as well. It adds a block marked `# >>> code-review-graph install files >>>` that lists only the files and folders that run created and git does not track. A file that was already there, tracked or not, is never listed, and a folder the run created is listed whole. Running install again adds to the same block. `uninstall` removes the block and nothing else; to keep a listed file, delete its line.

`install` also keeps a record of the files it writes inside the repository, in `.code-review-graph/install-manifest.json` (there even with `--data-dir` or `CRG_DATA_DIR`). Until Git tracks them, `build` and every review leave those files out, so your first review shows your change and not `.mcp.json` or hook scripts. Commit a file and it counts like any other. `uninstall` takes each file it removes or edits off the record, and deletes the record when it is empty. A listed file Git does not track that holds nothing once our entries are gone is removed, with the empty folders `install` made.

To configure one platform only:

```bash
code-review-graph install --platform codex
code-review-graph install --platform cursor
code-review-graph install --platform claude-code
code-review-graph install --platform codebuddy
```

### Supported Platforms

| Platform | `--platform` | Config file |
|----------|--------------|-------------|
| Codex | `codex` | `$CODEX_HOME/config.toml` + `$CODEX_HOME/hooks.json` + `$CODEX_HOME/skills/code-review-graph/` (defaults to `~/.codex`) |
| Claude Code | `claude-code` | `.mcp.json` + `.claude/settings.json` |
| CodeBuddy Code | `codebuddy` | `.mcp.json` + `CODEBUDDY.md` + `.codebuddy/settings.json` + `.codebuddy/skills/<name>/SKILL.md` |
| Cursor | `cursor` | `.cursor/mcp.json` |
| Windsurf | `windsurf` | `~/.codeium/windsurf/mcp_config.json` |
| Zed | `zed` | `~/Library/Application Support/Zed/settings.json` (macOS) or `~/.config/zed/settings.json` |
| Continue | `continue` | `~/.continue/config.json` |
| OpenCode | `opencode` | `opencode.jsonc` (preferred) or `opencode.json`, plus the plugin `$XDG_CONFIG_HOME/opencode/plugins/crg-plugin.ts` (`$XDG_CONFIG_HOME` defaults to `~/.config`) |
| MiMo Code | `mimo` | `.mimocode/mimocode.jsonc` if it exists, otherwise `.mimocode/mimocode.json` |
| Antigravity | `antigravity` | `~/.gemini/antigravity/mcp_config.json` |
| Gemini CLI | `gemini-cli` | `.gemini/settings.json` |
| Qwen Code | `qwen` | `~/.qwen/settings.json` |
| Kiro | `kiro` | `.kiro/settings/mcp.json` |
| Qoder | `qoder` | `.qoder/mcp.json` |
| GitHub Copilot | `copilot` | `.vscode/mcp.json` |
| GitHub Copilot CLI | `copilot-cli` | `~/.copilot/mcp-config.json` |
| Hermes Agent | `hermes` | `~/.hermes/config.yaml` (Windows: `%LOCALAPPDATA%\hermes\config.yaml`; or `$HERMES_HOME/config.yaml`) |
| DeepSeek Harness | `dsh` | `~/.dsh/cordis.patch.yml` (or `$DSH_HOME/cordis.patch.yml`) + `AGENTS.md` |

DeepSeek Harness reads `cordis.patch.yml` in its home folder for every profile,
Desktop too. Install adds one `insert` entry for DSH's own MCP client
(`@deepseek-ai/dsh-mcp-client`) and leaves the rest of the file as it is;
uninstall takes that entry out again. The entry pins no repository: the
server starts in the folder DSH was started from. DSH does not pass on environment
variables whose names contain `KEY`, `TOKEN`, `SECRET` or `PASSWORD`, so add
a cloud embedding key to the entry's `env` yourself if you need one.

Using Zed over SSH? See
[Zed troubleshooting](TROUBLESHOOTING.md#6-zed-native-agent-cannot-see-mcp-in-an-ssh-project).

Codex also installs a global Skill that prefers MCP and uses a read-only CLI
fallback when MCP is unavailable. Refresh or restart the active Codex runtime
after installation. Windows and WSL use separate `CODEX_HOME` directories.

The CodeBuddy layout follows its documentation for
[MCP configuration](https://www.codebuddy.ai/docs/cli/mcp),
[skills](https://www.codebuddy.ai/docs/cli/skills), and
[hooks](https://www.codebuddy.ai/docs/cli/hooks). Hook commands resolve the
repository at runtime, so committed settings do not contain one developer's
checkout path.

MiMo Code reads `.mimocode/mimocode.json` and then `.mimocode/mimocode.jsonc`.
`install` adds the server to the `.jsonc` file if there is one, and to the
`.json` file if not, and keeps other servers, settings and comments.
`uninstall` removes it from both.

OpenCode reads both `opencode.jsonc` and `opencode.json`. `install` writes to
`opencode.jsonc`, or to `opencode.json` when only that one exists, and
`uninstall` removes the entry from both. The OpenCode plugin goes in OpenCode's global
plugins folder, under `$XDG_CONFIG_HOME` when it is set.

### Git pre-commit hook

`install` (with no `--platform`, or with `claude-code`, `codex` or `qoder`) also
appends a `pre-commit` hook in the repository's hooks directory (found with
`git rev-parse --git-path hooks`, so `core.hooksPath` setups work). The hook
runs `hook-sync --max-wait 5` and `detect-changes --brief` before each
commit, so a commit shows only the risk summary. The update runs in the
background, and the commit waits 5 seconds at most for it. It skips linked worktrees, so an
implicit update does not build a second graph for another branch; set
`CRG_HOOK_WORKTREES=1` to run it there too. `--no-hooks` skips the hook.

The same `install` also appends `post-checkout`, `post-merge` and
`post-rewrite` hooks that run `hook-sync` after a branch switch, a merge or a
rebase, including `git pull` in either mode, so the graph follows the checked
out code between commits. `hook-sync` updates the graph in the background, so
Git returns at once: at low priority, flows included, and one update at a
time. It writes what it did to `.code-review-graph/hook-sync.log`. `commit --amend` updates too, even with
`--no-verify`. A file checkout does not trigger an update, and the checkout a rebase makes before replaying local commits is
skipped in favour of a single update when the rebase finishes; a rebase with
nothing left to replay updates at that checkout instead. They share the
pre-commit hook's worktree rule and `--no-hooks` switch. An existing hook
written in another language, such as Python, is left unchanged with a warning.

Codex installs the CRG Skill in the active user Skill root and uses MCP first,
with a bundled read-only CLI fallback when MCP is unavailable. The Skill checks
graph health once per repository/task; a missing, empty, or stale graph never
causes an implicit build or update. WSL and Windows Codex processes have
separate `CODEX_HOME` directories and tool inventories, so install CRG in the
runtime that will actually run the task and restart/refresh that runtime.
Codex runs the installed hooks only after you mark them as trusted in Codex; until then the
graph does not update on its own there.

## Uninstall

`uninstall` removes the files and entries code-review-graph owns from a Git or SVN working
tree, and leaves other MCP servers, hooks, skills and JSONC comments alone. Run it from
anywhere inside the tree. Shared config files are replaced in one step, so a failed write
leaves the original as it was. A config file `install` made, which Git does not track and
which holds nothing else, is removed, with the empty folders `install` made. With no
terminal it takes the default answer, no, and says to pass `--yes`.

```bash
code-review-graph uninstall --dry-run    # preview only
code-review-graph uninstall              # preview, confirm, apply
code-review-graph uninstall --yes        # apply without asking
code-review-graph uninstall --all-repos  # also clean every registered repository
code-review-graph uninstall --keep-data  # remove integrations, keep graph databases
code-review-graph uninstall --keep-user-configs --repo .  # this project only
```

## Upgrading

To move to the latest release from any older one:

```bash
pip install -U code-review-graph     # or: pipx upgrade / uv tool upgrade code-review-graph
code-review-graph doctor             # every copy, MCP entry and hook, and the version each runs
code-review-graph install --dry-run  # see what changes, then run install
code-review-graph build              # once: fixes reach only the files that are parsed again
```

1. **Upgrade every copy you have.** The MCP entry, the git and editor hooks and `crg-daemon`
   can each run a different copy. Once 2.4.0 or later has opened a graph, a 2.3.9 copy
   refuses it and an older 2.3.x copy can break it. `doctor` lists each copy and its version.
2. **Run `install` again.** Since 2.4.0.1, MCP entries and hooks start Python with `-P`,
   so the project folder is not searched for modules. `doctor` fails on an entry or hook that
   starts the package with `-m` but no `-P`, until `install` rewrites it. Then restart the
   editor, and run `crg-daemon restart` if you use the daemon.
3. **Run `build` once.** `update` parses only changed files, so parse fixes reach the rest
   of the graph only on a full build.
4. **VS Code.** The first command of 2.4.0 or later moves the graph to schema 15. The VS Code
   extension needs version 0.4.0 or later to read it.

Each release in the [CHANGELOG](../CHANGELOG.md) ends with upgrade notes. Read them for
every release you skip.

## Core Workflow

### 1. Build the graph (first time only)
```bash
code-review-graph build
```
Or ask your assistant: "Build the code review graph for this project".
Parses the whole codebase. Build time scales with repository size; a cold build of a ~3,000-file repository took about 40 seconds on the machine described in [REPRODUCING.md](REPRODUCING.md#incremental-update-latency). It ends like this:

```text
Full build: 4 files, 8 nodes, 11 edges (postprocess=full)
Next: code-review-graph detect-changes --brief, or ask your assistant "Review my changes".
```

If it finds no source files, it prints `Warning: no source files found under <root>. Is this the project root?` on stderr instead; run it from the project root, or pass `--repo`.

If some files fail to parse, the build or update result has status `partial` and its summary names the files. Their previous graph rows are kept. The CLI also prints a `Warning:` line for them on stderr.

### 2. Review changes (daily use)
```bash
code-review-graph detect-changes --brief
```
Or ask your assistant: "Review my changes". Where `install` wrote skills, this uses the `review-changes` skill.
Reviews your last commit plus your uncommitted and new files (the default base is `HEAD~1`), and their graph-derived impact radius. A new file Git does not track is reviewed whole. The files `install` wrote are left out until you commit them. In a repository with one commit it prints `Note: this repository has one commit; reviewing uncommitted and new files instead.` on stderr (with no commits, the note says `no commits yet`); in a shallow clone the note says so and how to fetch the last commit. The output looks like this:

```text
Analyzed 1 changed file(s):
  - 2 changed function(s)/class(es)
  - 1 affected flow(s)
  - 1 test gap(s) (0 with no tested caller found, 1 reached only through a caller)
  - Overall risk score: 0.80 of 1.00 (high)
  - Reached only through a caller: check_password

Review first (risk out of 1.00):
  1. check_password  app/auth.py:1  risk 0.80 (high)  called by login  no tests found
  2. login  app/auth.py:7  risk 0.80 (high)  called by handle_login  tested by test_login_ok
```

A boxed `Token Savings` panel follows (see [Context Savings](#context-savings)). Review and impact responses carry a compact `context_savings` estimate. Across the 6 benchmark repositories, graph queries use about 63x fewer tokens per question (median; range 35x to 358x) than reading the whole corpus. That baseline is an upper bound: against an agent that greps and reads the top 3 files, the median is 6.65x (range 4.2x to 72.6x). See the [README benchmarks](../README.md#benchmarks) and [REPRODUCING.md](REPRODUCING.md).

### 3. Review a PR
```bash
code-review-graph detect-changes --brief --base main
```
Structural review of a branch diff with blast-radius analysis. A `--base` Git does not know stops with exit 1 and `Error: base 'main' is not a known revision. ...`; in a shallow clone, run `git fetch origin main` first.

### 4. Watch mode (optional)
```bash
code-review-graph watch
```
Updates the graph on every file save.

### 5. Visualize the graph (optional)
```bash
code-review-graph visualize
open .code-review-graph/graph.html    # macOS; on Linux: xdg-open .code-review-graph/graph.html
```
Interactive D3.js force-directed graph. Past 2,000 nodes it starts collapsed (File nodes only); click a file to expand its children. Past 3,000 nodes or 9,000 edges, the default `--mode auto` draws one node per community instead, or per file when there are no communities. `--seed-symbol`, `--seed-file`, `--seed-changed` and `--seed-flow` draw only the part of the graph around a symbol, file, change or flow. Use the search bar to filter and click legend edge types to toggle them. `--format json|graphml|svg|obsidian|cypher` writes other formats.

### 6. Semantic search (optional)
```bash
pip install "code-review-graph[embeddings]"
```
Then run `code-review-graph embed` or the `embed_graph_tool` MCP tool to compute vectors. `semantic_search_nodes_tool` uses vector similarity when matching embeddings exist and falls back to keyword/FTS search otherwise. Pass `include_source=True` to get each hit's source lines with it, so you need not open the files. Add `expand_neighbors=True` as well to also get the direct callers and callees of the top three hits. `max_source_lines` (1 to 60, default 60) caps each snippet. Source is not attached when `detail_level` is `"minimal"` or `"terse"`.

Providers: local sentence-transformers, OpenAI-compatible endpoints, Google Gemini, MiniMax, and Voyage AI. Local embeddings read `CRG_EMBEDDING_MODEL`, and MCP tools use only that model; `code-review-graph embed --model` can name another, as a Hugging Face ID or a folder written as `./path`. On torch older than 2.6 (Intel Macs stop at 2.2), a local model must keep all its weights in safetensors format. OpenAI-compatible providers read `CRG_OPENAI_BASE_URL`, `CRG_OPENAI_API_KEY` and `CRG_OPENAI_MODEL`; Voyage reads `VOYAGE_API_KEY` and optionally `CRG_VOYAGE_MODEL`. Cloud providers print an egress warning unless `CRG_ACCEPT_CLOUD_EMBEDDINGS=1` is set. The full variable list is in [Environment variables](#environment-variables).

With the local provider, an MCP tool call that names another model is not followed: `semantic_search_nodes_tool` ignores it with a warning, and `embed_graph_tool`, `build_or_update_graph_tool` and `run_postprocess_tool` return an error. Search loads no model when no stored vector was made by it. A bare model name is refused when a folder in the working directory has that name, as written or as `sentence-transformers/<name>`; to load that folder, write it as a path such as `./name`.

Embedding text includes the first paragraph of each function or class docstring. For a graph created by an older release, run a full build once before re-embedding so every file gains that metadata.

`build`, `update`, `postprocess` and `watch` never refresh embeddings by default. To refresh an existing index, pass both options:

```bash
code-review-graph build \
  --embedding-provider local \
  --embedding-model all-MiniLM-L6-v2
```

A refresh only updates a previously embedded graph. On a graph with no embeddings yet it embeds nothing: `build`, `update` (also when it finds no changes) and `postprocess` return `embeddings_refresh_skipped: true` with a warning, and `watch` logs that warning after each update and keeps running. Run `code-review-graph embed` once to create the index. A refresh refuses to migrate vectors to a different provider, model or endpoint, removes vectors for deleted nodes, and turns provider or transport failures into build warnings.

### 7. Detect changes with risk scoring
Ask your MCP client: "Review my recent changes with risk scoring". This calls `detect_changes_tool`, which maps the diff to affected functions, YAML and JSON paths, flows, communities and test gaps. A function or class the diff deletes is listed in `removed_symbols` with the callers, importers and tests that still use it. Markdown and RST sections that name a changed or deleted symbol, and that the diff does not edit, are listed in `doc_sections`, so a doc that no longer holds is caught.

From the shell:

```bash
code-review-graph detect-changes --brief              # against HEAD~1
code-review-graph detect-changes --brief --base main
```

When `--base` names a branch, the diff runs against the merge base of that branch and HEAD, which is the file set GitHub shows for a pull request. Commit hashes and other revisions are used as given. A revision Git does not know is an error (exit 1), never a quiet review of the working tree; the MCP review tools answer `status: "error"`. `detect-changes` is read-only; use `update --brief` when the graph may be stale. Exit codes for every command are in [COMMANDS.md](COMMANDS.md#exit-codes).

### 8. Explore architecture
Ask your MCP client: "Show me the architecture of this project". This calls `get_architecture_overview_tool`, which returns a community-based architecture map with coupling warnings.

### 9. Generate a wiki
```bash
code-review-graph wiki
```
Writes one markdown page per detected community, plus an index, to `.code-review-graph/wiki/`.

### 10. Multi-repo search
```bash
code-review-graph register /path/to/other/repo --alias mylib
```
Then use `cross_repo_search_tool` to search every registered repository, or pass `repos=["mylib"]` to search a subset. `code-review-graph serve --multi-repo` serves registered repositories over stdio. Add `--http` to use Streamable HTTP. Each tool with a `repo_root` parameter requires a registered repository's absolute path.

`code-review-graph repos` lists each repository's registered `data_dir`, marking
missing directories with `[MISSING]`. If a registered directory disappears and
the repository still has a local `.code-review-graph/graph.db`, graph commands
warn and use normal resolution (`CRG_DATA_DIR`, then the local directory).
Registering a fresh external directory for a repository with no local graph
still creates that directory on the next write.

### 11. Python call enrichment (optional)
```bash
pip install "code-review-graph[enrichment]"
code-review-graph build --enrich
```
`--enrich` on `build` or `update` uses Jedi to resolve Python method calls on a local variable (`s = make()` then `s.authenticate()`), so `callers_of` and the impact radius find them. It is off by default because it is slow, about a second more per Python file. `CRG_ENABLE_ENRICHMENT=1` turns it on for hooks, the watcher and MCP builds, and `CRG_DISABLE_ENRICHMENT=1` keeps it off even when asked for. Installing the extra alone changes nothing.

## Context Savings

Impact and review-context tools return `risk: "unknown"` when none of the requested file
paths match the graph. Their `unmatched_files` field and summary identify missing paths.
For a mix of indexed and missing files, risk describes the indexed subset; check the
missing paths or rebuild the graph before treating that result as complete.

Review and impact responses include compact `context_savings` metadata (`estimated`, `saved_tokens`, `saved_percent`). The CLI shows the same figures as a boxed `Token Savings` panel on `detect-changes --brief` and `update --brief`, with a breakdown (Functions / Tests / Risk / Other) that sums to the graph response size. Add `--verify` to compare against OpenAI's `cl100k_base` tokenizer (needs `pip install tiktoken`). The figures are labelled estimated because they use a `chars / 4` approximation; the calibration in [REPRODUCING.md](REPRODUCING.md#calibration-table) puts the aggregate estimate within about 1% of real tokens. A small single-file change can use more context than the raw file, because the graph metadata has a fixed overhead. A change with no changed functions, such as a docs edit, gets one line instead of the panel, as there is nothing to measure.

When a graph response costs more than the baseline, the panel shows the extra
cost. Only these responses include `extra_tokens` and `extra_percent` in
`context_savings`. Both `saved_tokens` and `saved_percent` stay at zero.
Context history uses the baseline and returned counts to calculate net savings.

The panel compares the graph response with the full text of the changed files.

```text
┌─────────────────────── Token Savings ────────────────────────┐
│ Full context would be:     12,921 tokens                     │
│ Graph context used:           762 tokens                     │
│ Saved:                     12,159 tokens (~94%)              │
│ Breakdown: Functions 244 · Tests 191 · Risk 244 · Other 83   │
└──────────────────────────────────────────────────────────────┘
```

Two commands print it. They differ in one thing: whether the graph is updated first. Above the panel, `detect-changes --brief` also lists up to three things to review first, each with its file and line, its risk out of 1.00, its callers and its tests.

| Command | What it does | When to use |
|---|---|---|
| `detect-changes --brief` | Read-only. Asks the existing graph about the current changes and prints the panel. | Most of the time; hooks or `crg-daemon` keep the graph fresh. |
| `update --brief` | Parses the changed files into the graph first, then prints the same panel. | After a rebase, a large change set, or whenever the graph may be stale. |

The same `context_savings` metadata comes with the JSON answers of the `get_impact_radius_tool`, `get_review_context_tool`, `detect_changes_tool` and `get_architecture_overview_tool` MCP tools.

### Context history

To see how these estimates add up over real use, turn on the local log. It is
off by default:

```bash
export CRG_CONTEXT_HISTORY=1     # or set it in the "env" of your MCP server config
```

Each response that carries `context_savings` (from `get_impact_radius_tool`,
`get_review_context_tool`, `detect_changes_tool`, the minimal
`get_architecture_overview_tool`, `detect-changes`, `update --brief`, `impact`
and `architecture`) then adds one line to `context-history.jsonl` next to
`graph.db`:

```json
{"v":1,"ts":"2026-11-09T18:59:01Z","tool":"detect_changes_tool","baseline_tokens":12932,"returned_tokens":773,"saved_tokens":12159,"detail_level":"minimal","files":3,"depth":2}
```

A line holds the time (UTC), the tool or command, the three token estimates,
and, where the call has them, `detail_level`, the number of changed files and
the depth. It never holds file names, paths, symbol names or source text, and
nothing is sent anywhere. At 1 MiB the file is renamed to
`context-history.jsonl.1` (replacing the older one), so the log never takes
much more than 2 MiB, about 10,000 calls. Writers share an empty
`context-history.lock` so two of them never roll the log over at once. Delete
the files to clear it. Nothing is written in read-only mode
(`CRG_READ_ONLY=1`).

Read it back as a trend:

```bash
code-review-graph context-history                     # per UTC day
code-review-graph context-history --by tool --days 7  # per tool, last 7 days
code-review-graph context-history --json              # the same numbers as JSON
```

```text
Context history (last 7 day(s)): 7 call(s). Token counts are estimates (about 4 characters per token).
Log: /path/to/flask/.code-review-graph/context-history.jsonl

Tool                             Calls   Full context  Graph context              Saved  Largest reply
detect_changes_tool                  2         74,904          6,393       68,511 (91%)          6,182
detect-changes                       1         37,452         18,533       18,919 (51%)         18,533
get_architecture_overview_tool       1         74,610            443       74,167 (99%)            443
get_impact_radius_tool               1         16,945            258       16,687 (98%)            258
get_review_context_tool              1         21,511         28,180      -6,669 (-31%)         28,180
impact                               1          4,566         31,804    -27,238 (-597%)         31,804
Total                                7        229,988         85,611      144,377 (63%)         31,804

A negative Saved means the graph replies were bigger than the files they stand for.
```

`Full context` is the estimated size of the changed files (or, for the
architecture overview, the full overview), `Graph context` is the size of the
replies, and `Saved` is the difference, so it is negative where a reply cost
more than reading the files. `Largest reply` is the biggest single reply,
which is where to look for a spike. Rows by day use UTC days, and `--days 1`
means today.

To reproduce the benchmark numbers quoted in the README, follow [REPRODUCING.md](REPRODUCING.md). The eval runner is one part of it:

```bash
code-review-graph eval --all --embed
```

## Multi-repo daemon

If `install` gives your editor no hooks (Windsurf or Zed, for example), or you want graphs
kept fresh without an editor, the daemon watches your repositories and updates their graphs.
It comes with `code-review-graph`; there is nothing else to install.

```bash
# 1. Register the repos to watch
crg-daemon add ~/project-a --alias proj-a
crg-daemon add ~/project-b

# 2. Start the daemon (runs in the background)
crg-daemon start

# 3. Check on it
crg-daemon status                       # daemon and per-repo watcher status
crg-daemon logs --repo proj-a --follow  # follow the log of one repo
crg-daemon stop                         # stop the daemon and all watchers
```

The same commands work as `code-review-graph daemon start|stop|status|...`.

`crg-daemon add` writes to `~/.code-review-graph/watch.toml` (or `$CRG_HOME/watch.toml`),
which you can also edit yourself:

```toml
[[repos]]
path = "/home/user/project-a"
alias = "proj-a"

[[repos]]
path = "/home/user/project-b"
alias = "project-b"
```

The daemon watches this file and starts or stops a watcher for each repo added or removed.
A health check every 30 seconds restarts watchers that died. An alias must be a plain name,
because it names the repo's log file. The full reference, with the `[daemon]` settings, is in
[COMMANDS.md](COMMANDS.md#standalone-daemon-cli-crg-daemon); stalled watchers are covered in
[TROUBLESHOOTING.md](TROUBLESHOOTING.md#watcher-is-running-but-the-graph-stopped-updating).

## Supported Languages

The parser covers Python, JavaScript/TypeScript/TSX (including `.mjs`, `.cjs`, `.mts` and `.cts`), Go, Rust, Java, C/C++, C#, VB.NET, Ruby, Kotlin (`.kt`, `.kts`), Swift, PHP, Scala, Solidity, Dart, R, Perl, Lua/Luau, Objective-C, shell scripts, Elixir, Zig, PowerShell, Julia, ReScript, GDScript, Nix, Verilog/SystemVerilog, SQL/PL/SQL (Oracle), dbt models (`ref()` and `source()` become imports), Terraform/OpenTofu (`.tf`, and Terraform blocks in `.hcl` files; an `.hcl` file with no Terraform blocks keeps only a file node), Ansible YAML (playbooks, roles, tasks), Spring Boot application config (`application.properties`, `application.yml`, `application.yaml` and their `application-<profile>` variants; key names and value types only, never values), value-free generic YAML structure (translation files in folders such as `locales/` become file nodes only), XSLT stylesheets (`.xsl`, `.xslt`), value-free JSON structure (`.json`; translation, test, docs, example and data files keep only a file node, and lock files are skipped), Vue/Svelte single-file components, HTML pages (`.html`, `.htm`; inline scripts, plus `div`, `section` and `article` blocks with an id as `DocSection` nodes), Markdown (`.md`, `.markdown`, `.mdx`) and reStructuredText (`.rst`) docs (each heading a `DocSection` node; see [Docs linked to code](#docs-linked-to-code)), Astro files (parsed with the TypeScript grammar), Jupyter and Databricks notebooks (`.ipynb` and Databricks `.py` exports), Perl XS files (`.xs`), Robot Framework files (`.robot`, `.resource`), and Liquid templates (`.liquid`). Other `.properties` files are not treated as source code.

Extension-less scripts are detected by shebang for bash/sh/zsh/ksh/dash/ash, Python, Node, Ruby, Perl, Lua, Rscript, and PHP interpreters.

Languages not covered can be added through a `.code-review-graph/languages.toml` file. See [CUSTOM_LANGUAGES.md](CUSTOM_LANGUAGES.md).

## What Gets Indexed

Elixir builds link `alias`, `import`, `require` and `use` to a file when exactly
one indexed module has that name. Calls like `Money.round(amount)` and
`amount |> Money.round()` follow aliases to a public function or macro with a
matching argument count. Captures such as `&Money.round/1` use the explicit
arity. A leading `__MODULE__` in a call or alias expands to the enclosing module.
Unresolved remote calls still count as bare-name evidence for dead-code checks.
ExUnit `test` blocks in modules using `ExUnit.Case` count as
tests, as do those in a `_test.exs` file whose module uses a case template such
as `MyApp.DataCase`. A dynamic receiver, an external module or a duplicate module name can
leave a call unresolved. A bare call through `import` gets a file dependency
only. Run `update` once to reparse Elixir files in an older graph.

PHP projects also get Composer PSR-4 imports kept inside the repository, Blade template
references, and Laravel Route and Eloquent edges when the source shows explicit framework
imports, model inheritance and receiver evidence. Static Laravel routes in `routes/*.php` give
`Endpoint` nodes and controller `HANDLES` edges, including literal group prefixes.

Java projects get Spring dependency-injection call resolution, request endpoints and WebFlux
routes, scheduled triggers, application-event publisher-to-listener edges, Spring AOP
advice-to-target edges, and Temporal workflow and activity edges. Each resolver runs after
the parse and needs the injected field, published event or workflow stub to be visible in the
repository.

YAML templates under a Helm chart's `templates/` directory that access
`.Values` or `$.Values` gain a file-level dependency on their chart's
`values.yaml`. Use `importers_of` or impact analysis to find the templates
affected by an edit to those defaults. Rebuild an existing graph to index
templates it has already parsed.

Terraform provider aliases have distinct names (`provider.aws.west`), while the default
provider retains `provider.aws`. Resource/data `provider` selections and module `providers`
map values link to provider nodes; ordinary resource expressions retain resource references.

Members of nested classes use the full enclosing class/module chain (for example,
`Alpha.Same.run`) in Ruby, Java, Kotlin, Swift, Scala and most other languages. Python and
C++ keep the leaf class name, but when Python classes in one file share a leaf name, their
methods use the full chain too (`Alpha.Same.run` and `Beta.Same.run`). C# names carry the
namespace and the full containing-type path. Local calls stay in that lexical class. Rebuild
an existing graph to replace rows created with colliding identities.

Storybook CSF files (`*.stories.js`, `.jsx`, `.ts`, `.tsx`) are indexed as test/demo code.
Their imports, calls, and references alone do not keep application symbols alive in
dead-code reports. Normal application callers and ordinary test evidence still count.

- **Nodes**: Files, Classes, Functions/Methods, Types, Tests, YamlPaths, DocSections, JsonPaths, Variables and Outputs (Liquid templates), plus Endpoints, Schedulers, Events and ConfigProperties where framework enrichment applies
- **Edges**: CALLS, IMPORTS_FROM, INHERITS, IMPLEMENTS, CONTAINS, TESTED_BY, DEPENDS_ON, REFERENCES, plus framework-specific kinds (INJECTS, HANDLES, TRIGGERS, PUBLISHES, CONSUMES/PRODUCES, DEPENDS_ON_CONFIG, TEMPORAL_STUB)
- **Confidence**: each `CALLS`, `REFERENCES` and `TESTED_BY` edge has a `confidence_tier`: `EXTRACTED` (1.0) when the source names a real node, `INFERRED` (0.8, or the resolver's own score) when a resolver chose it, `AMBIGUOUS` (0.4) when several nodes fit, and `UNRESOLVED` (0.2) when none does

See [schema.md](schema.md) for details.

### Docs linked to code

Each heading in a Markdown or RST file becomes a `DocSection` node. A section links to a
function, class or type only when it names it as inline code (`` `build_index()` ``, or in
RST ``` ``GraphStore`` ``` or ``:func:`pkg.core.build_index` ``) and the name means exactly one
symbol in the graph. Symbols in test files never count. A file path written the same way
(`` `pkg/core.py` ``, or just `` `core.py` ``) links to the code file whose path it ends, when
exactly one does. Plain words (unless written as a bare call such as `` `tokenize()` ``),
common words such as `get` or `run`, names that fit more than one symbol, and names in code
blocks link nothing. Release notes such as `CHANGELOG.md` cite nothing. Doc sections get no
embeddings: search finds them by keyword.

`detect-changes` and `detect_changes_tool` then list, under `doc_sections`, the sections that
name a changed, renamed or deleted symbol, or a file the change deleted or moved. To find a
name that is gone, the old version of each changed code file is read once, but only when some
doc names code at all. A file that only gained lines gets a quick check, and is read in full
only when the new lines change how the old ones parse (an opened comment, say). A rename
preview from `refactor_tool` lists them too; applying the rename leaves docs alone, so update
them by hand. A build checks every link; an update checks only the docs it stored and the
sections that name a symbol or file it added or removed. Set `CRG_DOC_LINKS=0` to turn this
off: the next update drops the doc sections and their links. A graph built by an older release
gets doc sections for files it has not seen once you run `build` again.

## Ignore Patterns

These paths are excluded by default. A leading `/` anchors the pattern at the repository root.

```
**/.code-review-graph/**   **/node_modules/**   **/.git/**       **/.svn/**
**/__pycache__/**          *.pyc                **/.venv/**      **/venv/**
/dist/**    /build/**    /.next/**    /.nuxt/**    /target/**    /bin/**    /obj/**
**/vendor/**    /storage/**    /bootstrap/cache/**    /public/build/**
**/.bundle/**   **/.gradle/**   *.jar   **/.dart_tool/**   **/.pub-cache/**   **/cdk.out/**
/coverage/**    **/.cache/**    /.tmp/**    /tmp/**
*.min.js    *.min.css    *.map    *.lock    package-lock.json    **/package-lock.json    npm-shrinkwrap.json    **/npm-shrinkwrap.json
*.lock.json    project.assets.json    **/project.assets.json    *.min.json    pnpm-lock.yaml    **/pnpm-lock.yaml    yarn.lock
*.db    *.sqlite    *.db-journal    *.db-wal
```

A nested `target/`, `build/`, `.next/` or `.nuxt/` directory is also ignored when a sibling manifest (for example `pom.xml`, `build.gradle` or `next.config.js`) shows it is build output.

The default `**/vendor/**` exclusion applies to Composer, Go, Ruby and Cargo projects
identified by root manifests (`composer.json`, `go.mod`, `go.work`, `Gemfile`,
`Rakefile`, `Cargo.toml`, or `*.gemspec`). One of these manifests in a sub-folder also
excludes the `vendor/` beside it. Other repositories retain source packages named
`vendor`; add `vendor/` to `.code-review-graphignore` to exclude them explicitly.

To add patterns, create a `.code-review-graphignore` file in the repository root (same syntax as `.gitignore`):

```
generated/**
vendor/**
*.generated.ts
```

In git repositories, indexing is based on tracked files plus untracked files git does not ignore (`git ls-files` and `git ls-files --others --exclude-standard`), so gitignored files are skipped. Use `.code-review-graphignore` to exclude other files or when git is not available.

## Symlinked Folders

By default, symlinks are not followed: a symlinked file or folder adds nothing to the graph.
A tracked symlink whose target cannot be read, for lack of permission say, is skipped with a
warning; `build`, `update` and the review tools go on with the other files.

To follow symlinked folders, pass `--follow-symlinks` to `build`, `update` or `watch`, or set
`CRG_FOLLOW_SYMLINKS=1`. Set the variable where hooks, the MCP server and the daemon run too,
so every update makes the same choice. `--no-follow-symlinks` turns it off for one run.

This suits a project folder that holds links to code kept elsewhere, for example
`inputs/service-a -> ~/src/service-a`.

When it is on:

- Links to folders inside and outside the repository are both followed.
- Each file is stored once, under a path inside the repository. A file that lives in the
  repository keeps its own path, so a link to a folder the graph already indexes adds no
  copies. A file outside it is stored under the link's path (`inputs/service-a/app.py`),
  never its real path outside the repository.
- A link that points at a folder holding it (such as `app/up -> ..`) or holding the
  repository is skipped, and the log says so. Each real folder is read once, so links that
  point at each other cannot loop.
- At most `CRG_MAX_FOLLOWED_FILES` files (default 10,000) are taken through links. When the
  cap is reached, a warning names it and the rest are left out.
- Files reached through a link are indexed even when Git ignores them. `.code-review-graphignore`
  and the default ignore list still apply, both to the file's own path and to its path through
  the link, so use them to leave files out.
- Symlinked files are still never followed.
- `update` and `watch` add files when a link appears or a file appears behind one, and drop
  them when they go, the same as a full build. `watch` also watches each followed folder
  outside the repository. Turning the option off and running `update` drops them all.
- Tools that read source back (search, review context, flows, rename) read these files
  through their path inside the repository. Any other path outside the repository is still
  refused.

Only turn it on for repositories whose links you trust. A link committed by someone else can
point anywhere on your machine, and with the option on its files are indexed and served to
your AI tools.

## Environment variables

Set these where the command, the MCP server, the hooks or the daemon runs. For an MCP server,
put them in the `env` of its entry in your tool's config.

| Variable | Description | Default |
|----------|-------------|---------|
| `CRG_REPO_ROOT` | The repository root to use when no `--repo` is given. A root named here may be any folder, as with `serve --repo` | - |
| `CRG_GIT_TIMEOUT` | Timeout in seconds for Git operations (build, update, watch) | `30` |
| `CRG_DISCOVERY_TIMEOUT` | Timeout in seconds for each Git command that finds what changed, when a review tool or command was not given a file list. Running out reports an error, never "no changes" | `5`, or `CRG_GIT_TIMEOUT` when you set that yourself |
| `CRG_DATA_DIR` | Folder for graph databases and generated files. `install`'s record of the files it wrote stays in `.code-review-graph/` in the repository | - |
| `CRG_HOME` | Folder for per-user state: the multi-repo registry (`registry.json`), the daemon's `watch.toml`, its pid and state files, and `logs/` | `~/.code-review-graph` |
| `CRG_HOOK_WORKTREES` | Set to `1` to let the git hooks run in linked git worktrees | - |
| `CRG_HOOK_TIMEOUT` | Stop a background update that a git hook started when it runs longer than this many seconds. The next update finishes the work | no limit |
| `CRG_EMBEDDING_MODEL` | Model for local vector embeddings; MCP tools cannot choose another | `all-MiniLM-L6-v2` |
| `CRG_ACCEPT_CLOUD_EMBEDDINGS` | Set to `1` to turn off the warning that cloud embeddings send text off the machine | - |
| `CRG_ALLOW_REMOTE_CODE` | Allow Hugging Face models that need `trust_remote_code=True` | `0` |
| `CRG_VECTOR_CACHE` | Set to `1` to keep embedding vectors in memory between semantic searches instead of reading them all back from SQLite on every query. Costs RAM (vectors × dimensions × 4 bytes per cached index) and one open read connection per cached database for the life of the process: on Windows, `graph.db` cannot be deleted or replaced while it is open | - |
| `CRG_MAX_IMPACT_NODES` | Most nodes in impact analysis | `500` |
| `CRG_MAX_IMPACT_DEPTH` | Search depth for blast-radius analysis | `2` |
| `CRG_MAX_BFS_DEPTH` | Most depth for graph traversal | `15` |
| `CRG_MAX_CHANGED_FUNCS` | Most changed functions analysed in one change report | `500` |
| `CRG_DOC_LINKS` | Set to `0` to stop indexing Markdown and RST files and linking their sections to code. The next update drops them | on |
| `CRG_MAX_DELETION_FILES` | Most files whose old version is read in one change report, to name the functions and classes a diff deleted, and again to find docs that name a symbol the diff renamed or removed | `100` |
| `CRG_MAX_CHANGED_YAML_PATHS` | Most changed YAML paths analysed in one change report, and separately the same number of JSON paths | `200` |
| `CRG_MAX_TRANSITIVE_FRONTIER` | Most callees followed per hop when `tests_for` and `detect-changes` look for tests. The first by name are kept, so one graph always gives one answer | `50` |
| `CRG_CALLER_TEST_ROUTE_DEPTH` | Hops to walk up incoming `CALLS` when looking for a tested caller of an untested changed symbol. Reported as a note, never as coverage | `2` |
| `CRG_CALLER_TEST_ROUTE_MAX_CALLERS` | Most callers looked at while searching for that tested caller | `500` |
| `CRG_TOOL_TIMEOUT` | Timeout in seconds for read-only MCP tools (`0` turns it off). Does not cover the tools that write: build, postprocess, embed, wiki and apply-refactor | `0` |
| `CRG_CHURN_WINDOW_DAYS` | Window for `detect-changes --churn` commit counts | `90` |
| `CRG_CONTEXT_HISTORY` | Set to `1` to keep a local log of each `context_savings` estimate in `.code-review-graph/context-history.jsonl`; read it with `code-review-graph context-history`. It holds token counts, tool names, a timestamp, a detail level and file and depth counts, never file names, paths or source text, and is never sent anywhere | - |
| `CRG_LEIDEN_SEED` | Seed for Leiden community detection | `42` |
| `CRG_RECURSE_SUBMODULES` | Include git submodules when set to `1`, `true` or `yes` | - |
| `CRG_FOLLOW_SYMLINKS` | Follow symlinked folders, inside or outside the repository, when set to `1`, `true`, `yes` or `on`; same as `--follow-symlinks`. See [Symlinked folders](#symlinked-folders) | - |
| `CRG_MAX_FOLLOWED_FILES` | Most files taken through followed symlinked folders | `10000` |
| `CRG_TOOLS` | Comma-separated list of the MCP tools to offer when serving. See [Tool filtering](#tool-filtering) | - |
| `CRG_READ_ONLY` | Set to `1` (or `true`, `yes`, `on`) to open the graph read-only. Nothing in the data folder is created, upgraded or logged, and commands that write fail. The Codex skill's read-only CLI sets it | - |
| `CRG_BIN` | The `code-review-graph` program the Codex skill's read-only CLI runs, when it has another name or is not on PATH | the one on PATH |
| `GOOGLE_API_KEY` | API key for Google Gemini embeddings | - |
| `MINIMAX_API_KEY` | API key for MiniMax embeddings | - |
| `VOYAGE_API_KEY` | API key for Voyage embeddings | - |
| `CRG_VOYAGE_MODEL` | Model for Voyage embeddings | `voyage-code-3` |
| `CRG_VOYAGE_OUTPUT_DIMENSION` | Output dimension for Voyage embeddings | `1024` |
| `CRG_VOYAGE_OUTPUT_DTYPE` | Output dtype for Voyage embeddings | `float` |
| `CRG_VOYAGE_BASE_URL` | Voyage embeddings endpoint | `https://api.voyageai.com/v1` |
| `CRG_VOYAGE_BATCH_SIZE` | Batch size for Voyage requests | `100` |
| `CRG_VOYAGE_MIN_INTERVAL_SEC` | Least delay between Voyage requests | `0` |
| `CRG_OPENAI_BASE_URL` | OpenAI-compatible embeddings endpoint | - |
| `CRG_OPENAI_API_KEY` | API key for OpenAI-compatible embeddings | - |
| `CRG_OPENAI_MODEL` | Model for OpenAI-compatible embeddings | - |
| `CRG_OPENAI_DIMENSION` | Fix the embedding dimension (v3 models can reduce it) | - |
| `CRG_OPENAI_BATCH_SIZE` | Batch size for OpenAI-compatible requests | `100` |
| `NO_COLOR` | Turn off ANSI colours in the terminal | - |
| `CRG_PARSE_WORKERS` | Most parse workers a build or update starts | the number of CPUs, at most `8` |
| `CRG_PARSE_EXECUTOR` | `process` or `thread`: how parse workers run. The MCP server, and Windows with no terminal, use threads | `process` |
| `CRG_SERIAL_PARSE` | Set to `1` to parse one file at a time (for debugging) | - |
| `CRG_PARSER_LOAD_TIMEOUT_SECONDS` | Seconds the parser of a language may take to load. Past it, a build skips that language's files, and an update keeps what the graph holds for them and names them | `20` |
| `CRG_REPARSE_MAX_SECONDS` | When the parser has changed since the last full build, a plain `update` parses every file again by itself only if that should take at most this many seconds (the guess counts parsing, not post-processing); above it, `update` leaves it and `status` asks for `build`. `0` means never | `15` |
| `CRG_ENABLE_ENRICHMENT` | Set to `1` to resolve Python method calls with Jedi on every build and update (needs the `enrichment` extra; about a second more per Python file). Same as `build --enrich` | off |
| `CRG_DISABLE_ENRICHMENT` | Set to `1` to never run Jedi, even when asked to | - |

More settings live with the feature they tune: `CRG_CHURN_TIMEOUT` and
`CRG_CHURN_MAX_COMMITS` in [COMMANDS.md](COMMANDS.md#cli-commands) (`detect-changes --churn`),
and the watch and daemon settings (`CRG_MAX_WATCH_SCHEDULES`, `CRG_WATCH_PLAN_DEPTH`,
`CRG_WATCH_SPLIT_MIN_DIRS`, `CRG_RESTART_BACKOFF` and the rest) and `CRG_NESTED_OUTPUT_SCAN`
in [TROUBLESHOOTING.md](TROUBLESHOOTING.md#watcher-is-running-but-the-graph-stopped-updating).

### Embedding providers

OpenAI-compatible embeddings need no extra install. Set the variables and pass
`provider="openai"` to `embed_graph_tool`, or `--provider openai` to `embed`:

```bash
export CRG_OPENAI_BASE_URL=http://127.0.0.1:3000/v1     # or https://api.openai.com/v1
export CRG_OPENAI_API_KEY=sk-...
export CRG_OPENAI_MODEL=text-embedding-3-small          # whatever your gateway serves
# optional:
export CRG_OPENAI_DIMENSION=1536                        # fix the dimension (v3 models can reduce it)
export CRG_OPENAI_BATCH_SIZE=100                        # lower it for gateways with tight limits
```

There is no warning about text leaving the machine when the base URL points at this machine
(`127.0.0.1`, `localhost`, `0.0.0.0`, `::1`).

Voyage embeddings need no extra install either. Set `VOYAGE_API_KEY` and pass
`provider="voyage"`; the default model is `voyage-code-3`:

```bash
export VOYAGE_API_KEY=pa-...
export CRG_ACCEPT_CLOUD_EMBEDDINGS=1
code-review-graph embed --provider voyage --model voyage-code-3
```

Google Gemini needs `pip install "code-review-graph[google-embeddings]"` and
`GOOGLE_API_KEY`; MiniMax needs `MINIMAX_API_KEY`.

**Choosing a model.** Avoid `-preview`, `-beta` or `-exp` model IDs for an index you plan to
keep: a preview model can change its weights (a new dimension means embedding everything
again) or be withdrawn. Prefer released models such as `text-embedding-3-small` or
`text-embedding-3-large` (OpenAI), or `gemini-embedding-001` (the Gemini provider).

**What is sent.** The embedding text is names, signatures, the place in the code, and the
first paragraph of a docstring or doc comment, cut to a set length. Function bodies are not
sent. A graph made before docstrings were read needs one full `code-review-graph build`
before you embed again. Routine builds never refresh embeddings; to refresh after a build,
pass both `--embedding-provider` and `--embedding-model`. Cloud providers receive this text
and may charge for it.

## Tool filtering

The MCP server offers 30 tools. To offer only some of them, use `--tools` or `CRG_TOOLS`:

```bash
# CLI flag
code-review-graph serve --tools query_graph_tool,semantic_search_nodes_tool,detect_changes_tool

# Environment variable
CRG_TOOLS=query_graph_tool,semantic_search_nodes_tool code-review-graph serve
```

The flag wins over the variable. With neither, every tool is offered. In an MCP client
config:

```json
{
  "mcpServers": {
    "code-review-graph": {
      "command": "code-review-graph",
      "args": ["serve", "--tools", "query_graph_tool,semantic_search_nodes_tool,detect_changes_tool,get_review_context_tool"]
    }
  }
}
```

The tool names are listed in [COMMANDS.md](COMMANDS.md#all-30-tools).

## Run with Docker or Podman

No image is published. Build one from a release tag; a plain clone gives the `staging`
branch, which can hold changes not yet released:

```bash
git clone --branch v2.4.0.1 https://github.com/tirth8205/code-review-graph.git
cd code-review-graph
docker build -t code-review-graph:local .
```

From the repository you want to analyse, run:

```bash
docker run --rm \
  --user "$(id -u):$(id -g)" \
  --env HOME=/tmp \
  --volume "$PWD:/workspace" \
  code-review-graph:local build
```

The mounted repository must be writable. The command above uses your user and group IDs, so
the `.code-review-graph/` folder it makes stays yours. Run these commands as a host user
that is not root.

For Podman, build the same Dockerfile from the same clone and keep your user mapping:

```bash
podman build -t code-review-graph:local .
podman run --rm \
  --userns=keep-id \
  --env HOME=/tmp \
  --volume "$PWD:/workspace" \
  code-review-graph:local build
```

The graph stays in `.code-review-graph/` in the mounted repository and stores container
paths such as `/workspace/app.py`. Run `update` and `detect-changes` through Docker or Podman
with the same `/workspace` mount. An `update` on the host can fail on this graph with "built
with a different repository root". To switch to host commands, run `code-review-graph build`
on the host to build the graph again with host paths.

Replace `build` with `status` to look at the saved graph. The image includes Git and runs as
a user that is not root by default. No graph is made while the image is built.

These examples use macOS and Linux shell syntax. On macOS, start your Docker engine or
Podman machine first. On a host with SELinux on, such as Fedora, add `:z` to the mount
(`"$PWD:/workspace:z"`), or the container cannot reach the repository.

To serve MCP over HTTP from a container, bind beyond localhost with `--allow-remote`, and add
`--allow-host NAME` for the name other containers use, such as a Compose service name:

```bash
code-review-graph serve --http --host 0.0.0.0 --allow-remote --allow-host crg
```

Anyone who can reach that port can run every tool, with no login; see
[COMMANDS.md](COMMANDS.md#cli-commands).
