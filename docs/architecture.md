# Architecture

## Overview

`code-review-graph` keeps a persistent, incrementally updated graph of a codebase in SQLite
and exposes it through a CLI and an MCP server. AI coding tools query the graph for
structural context (callers, dependents, tests, impact) instead of reading whole files.
Claude Code is one supported client among several.

## Components

```text
┌──────────────────────────────────────────────────────────────┐
│                    AI coding clients / CLI                   │
│                                                              │
│  MCP clients              Hooks / watch mode                 │
│  ├── Codex                └── incremental update             │
│  ├── Claude Code, CodeBuddy Code                             │
│  ├── Cursor, Windsurf, Zed, Continue, Antigravity            │
│  ├── Gemini CLI, MiMo Code, Qwen, Qoder, Kiro, OpenCode      │
│  └── Copilot, Copilot CLI, Hermes Agent, DeepSeek Harness    │
│          │                        │                          │
│          ▼                        ▼                          │
│  ┌────────────────────────────────────────────┐              │
│  │      MCP Server (stdio or localhost HTTP)  │              │
│  │                                            │              │
│  │  30 MCP tools + 5 MCP prompts              │              │
│  │  ├── Core: build, postprocess, impact,     │              │
│  │  │   query, review, search, traverse,      │              │
│  │  │   embed, stats, docs, minimal context,  │              │
│  │  │   large functions                       │              │
│  │  ├── Flows: list, get, affected            │              │
│  │  ├── Communities: list, get, architecture  │              │
│  │  ├── Analysis: detect_changes, refactor,   │              │
│  │  │   apply_refactor, hubs, bridges, gaps,  │              │
│  │  │   surprises, suggested questions        │              │
│  │  ├── Wiki: generate, get_page              │              │
│  │  └── Multi-repo: list_repos, cross_search  │              │
│  └────────────────┬───────────────────────────┘              │
└───────────────────┼──────────────────────────────────────────┘
                    │
        ┌───────────┼───────────────┐
        ▼           ▼               ▼
   ┌─────────┐ ┌─────────┐  ┌─────────────┐
   │ Parser  │ │  Graph  │  │ Incremental │
   │         │ │  Store  │  │   Engine    │
   └────┬────┘ └────┬────┘  └──────┬──────┘
        │           │              │
        ▼           ▼              ▼
   Tree-sitter   SQLite DB      git/svn diff
   grammars      (.code-review- subprocess
                 graph/
                 graph.db)
```

## Modules

All modules live in `code_review_graph/`.

| Module | Role |
|---|---|
| `parser.py` | Tree-sitter multi-language parser plus targeted fallbacks; emits nodes and edges per file |
| `custom_languages.py` | Config-driven languages from `.code-review-graph/languages.toml` |
| `graph.py` | `GraphStore`: SQLite storage, queries, impact radius |
| `migrations.py` | Versioned schema migrations, currently v15 (see `schema.md`) |
| `incremental.py` | File collection and ignore rules, git/SVN change detection, full and incremental builds, post-build resolvers |
| `watch_observer.py` | Makes the watchdog observer for watch mode and the daemon, and closes each Windows folder handle only once |
| `js_config_scope.py` | Which JS and TS files an update re-parses when a `tsconfig.json`, `jsconfig.json`, `package.json` or `pnpm-workspace.yaml` changes |
| `locking.py`, `pending_updates.py`, `build_state.py` | The per-repository write lock, the notes a skipped update leaves, and how much of a build finished |
| `build_summary.py` | The short summary `build` and `update` end with: source files no parser reads, slow or large files with the ignore line for each, a small-repository note |
| `data_links.py` | Refuses a default data folder that is a link or that Git tracks files in, and opens the files crg writes there without following a link |
| `parser_epoch.py` | Which parser built the graph (`PARSER_EPOCH`, the tree-sitter-language-pack and code-review-graph versions), and whether `update` parses every file again or asks for `build` |
| `git_runner.py` | Runs every git command with the repository's own fsmonitor, external diff, textconv, signature check, hooks and partial-clone fetches turned off |
| `postprocessing.py` | `run_post_processing()`: endpoint resolution, signatures, FTS sync, flows, communities, opt-in embedding refresh |
| `python_resolver.py`, `jedi_resolver.py`, `tsconfig_resolver.py`, `workspace_resolver.py`, `npm_alias_resolver.py`, `spring_resolver.py`, `aop_resolver.py`, `event_resolver.py`, `temporal_resolver.py`, `csharp_resolver.py`, `rescript_resolver.py`, `hcl_resolver.py`, `scoped_resolver.py` | Post-build cross-file resolution |
| `inheritance.py` | Which class a name means, and which ancestor declares an inherited method |
| `helm.py` | Links Helm chart templates that read `.Values` to their chart's `values.yaml` |
| `doc_links.py` | Markdown and RST headings as `DocSection` nodes, and the pass after each build and update that links them to the code symbols and files they name |
| `flows.py` | Execution flow detection and criticality scoring |
| `communities.py` | Leiden community detection (igraph) with a file-based fallback |
| `search.py` | Hybrid search: FTS5 BM25 plus vector similarity |
| `embeddings.py` | Embedding providers and the `embeddings` table |
| `changes.py`, `change_details.py`, `refactor.py`, `analysis.py`, `hints.py`, `uncertainty.py`, `context_savings.py`, `context_history.py` | Change risk analysis, the `detect-changes --details` sections, refactoring helpers, hub/bridge/gap analysis, response hints, uncertainty markers, savings estimates and the opt-in savings log |
| `tools/` | MCP tool implementations, split by domain |
| `main.py`, `prompts.py` | FastMCP server (30 tools, 5 prompts). Tool modules load on first use |
| `multi_worktree.py` | `serve --multi-worktree`: one child server per linked Git worktree |
| `cli.py`, `daemon.py`, `daemon_cli.py`, `errors.py`, `stdio.py` | CLI, the multi-repo watch daemon, one-line CLI errors and text-stream setup |
| `doctor.py` | The read-only `doctor` command: every copy on PATH, the version each MCP entry and hook runs, the graph's schema and freshness. It never runs a program inside the repository |
| `visualization.py`, `visualize_server.py`, `neighbourhood.py`, `exports.py`, `wiki.py`, `graph_diff.py`, `memory.py`, `forget.py` | HTML visualisation, the `visualize --serve` server (only the page, its D3 copy and its sidecar file, behind the loopback Host and Origin checks), seeded views and paths, export formats, wiki generation, snapshot diffing, Q&A memory, file removal |
| `skills.py`, `install_plan.py`, `install_gitignore.py`, `install_manifest.py`, `codex_skill.py`, `dsh.py`, `_legacy_instructions.py`, `jsonc.py`, `uninstall.py` | Platform install and uninstall: the plan `--dry-run` shows, the `--gitignore` block, the record of the files install wrote (`.code-review-graph/install-manifest.json`), the Codex skill, the DeepSeek Harness patch file, instruction blocks from older releases, and comment-keeping JSONC edits |
| `registry.py`, `enrich.py`, `hook_update.py`, `http_origin_guard.py`, `config_keys.py`, `constants.py` | Multi-repo registry, hook enrichment, hook updates for the edited file's repository, HTTP Host/Origin checks, shared helpers |
| `eval/`, `token_benchmark.py` | Evaluation framework and standalone token benchmark |

## Data Flow

### Full build (`incremental.full_build()`)
1. `collect_all_files()` lists Git's tracked files plus untracked files that are not
   gitignored (SVN's versioned files in an SVN working copy, or a walk of the folder when
   neither answers) and applies `.code-review-graphignore`. With `--follow-symlinks` it also
   takes the files in symlinked folders, stored under their path inside the repository.
   Files on the install record (`.code-review-graph/install-manifest.json`) are left out
   until Git tracks them, and a symlink whose target cannot be read is skipped with a
   warning.
2. Files go to the parse workers in chunks of up to 20, with at most two chunks waiting per
   worker, so the parsed files waiting to be written do not grow with the repository.
   Workers start with the repository folder off the import path, so a module the
   repository ships is never loaded in place of an installed one. `serve --http` and the
   stdio MCP server parse with threads instead of processes.
3. Each file is read once; the bytes are hashed (SHA-256) and passed to
   `CodeParser.parse_bytes()`, which walks the Tree-sitter tree and emits nodes and edges.
4. `GraphStore.store_file_nodes_edges()` (or `store_file_batch()`) replaces the file's rows
   in one transaction, storing the hash for change detection.
5. Metadata is written: `last_updated`, `last_build_type`, and the git or SVN head.
6. Post-build resolvers qualify cross-file targets (Jedi, in `jedi_resolver.py`, runs only
   with `--enrich` or `CRG_ENABLE_ENRICHMENT=1`). The doc link pass (`doc_links.py`) runs
   after them, since any of them can add or move a symbol a doc names. Then
   `run_post_processing()` computes
   signatures, rebuilds the FTS index, traces flows and detects communities, unless skipped.
   It refreshes embeddings only when both a provider and a model are given
   (`--embedding-provider` and `--embedding-model`, or `embedding_provider` and
   `embedding_model` on the MCP build tools) and the graph already has embeddings. An
   incremental update rewrites only the changed files' FTS entries
   (`search.update_fts_index`); a full build rebuilds the index.

### Incremental update (`incremental.incremental_update()`)
1. `get_changed_files()` asks the VCS for changed paths (git diff by default, plus
   untracked files that are not gitignored; SVN is supported).
2. `find_dependents()` collects files with `IMPORTS_FROM`, `CALLS`, `INHERITS` or
   `IMPLEMENTS` edges into the changed files, up to two hops and 500 files.
3. Changed files whose hash differs from the stored one are re-parsed; the rest are
   skipped. A dependent is re-parsed too, and when its bytes have not changed only its
   edges are rewritten.
4. Only those files' rows are replaced, then post-processing runs as for a full build.

### Write lock (`locking.py`)
`build`, `update`, `postprocess`, `forget` and `embed` take a per-repository `flock` on
`<data dir>/write.lock` before they write. A second run reports `status: contended` and
exits `75` instead of doing the same work again; `--wait` waits for the first to finish.
`watch` takes the lock for each write and lets go between them. Two repositories never
block each other. A link at `write.lock`, or a second name for another file there, is
replaced with a plain file, never followed.

The running write may have read a file before the edit that started the second run, so a
`build`, `update` or watch batch that stands down leaves a note (`pending_updates.py`):
`<data dir>/pending-update.<pid>.<random>.json`, naming the changed files or asking for a
rescan. Before the lock holder lets go, it runs one more incremental pass for all the notes
at once, up to three times, and it looks again just after letting go. Notes still waiting go
to one `update` it starts in the background. A pass over named files keeps the commit the
graph was built at, so a commit that lands meanwhile is still found by the next update. A
named file the graph does not hold yet makes the pass a rescan, so Git's ignore rules and the
install manifest still apply; so does a name with a backslash, which graph paths read as a folder
break. If the graph has no stored commit, or Git cannot diff from it,
the watcher's pass reads just the named files Git would take; if Git cannot say, the notes
stay. A note is deleted only after its pass, so one left by a killed process is read by the
next update.
`postprocess`, `embed` and `forget` run that update once they let go.

### Review context (`tools/review.py: get_review_context()`)
1. Changed files come from a git diff or an explicit list.
2. `GraphStore.get_impact_radius()` finds the impacted nodes (see below).
3. Source snippets are extracted for the changed regions only, within a file budget.
4. `_generate_review_guidance()` adds warnings: changed functions without `TESTED_BY`
   edges (lifecycle methods such as migration `up` and `down` are left out), more than 20
   impacted nodes, inheritance changes, and more than 3 impacted files.
5. `attach_context_savings()` adds an estimate of the tokens saved against reading the
   files, labelled `estimated: true`.

The MCP entry points are `get_review_context_tool`, `get_impact_radius_tool` and
`detect_changes_tool` in `main.py`.

## Impact Analysis

`GraphStore.get_impact_radius()` delegates to `get_impact_radius_sql()`, a bounded
best-score relaxation run inside SQLite. Setting `CRG_BFS_ENGINE=networkx` selects the older
Python-side traversal instead.

1. Seed with every node in the changed files, plus any symbols given as `targets`
   (`seed_qualified_names`). A symbol seeds itself and the members it holds; one that is
   everything in its file seeds that file instead.
2. For each depth step (default 2, `CRG_MAX_IMPACT_DEPTH`), propagate along edges in the
   direction set per edge kind in `constants.IMPACT_EDGE_DIRECTIONS`: dependency-shaped
   edges such as `CALLS` and `IMPORTS_FROM` flow from target to source (callers and
   importers of changed code), `TESTED_BY` flows from production code to its tests, and
   `CONTAINS` is not expanded because the whole file is already seeded.
3. Each reached node keeps its best score: previous score x edge weight
   (`constants.IMPACT_EDGE_WEIGHTS`, default 0.5) x depth decay
   (`CRG_IMPACT_DEPTH_DECAY`, default 0.6).
4. Results are ordered by score and cut at `CRG_MAX_IMPACT_NODES` (default 500); the
   response says whether it was truncated.

## Storage

One SQLite database, `.code-review-graph/graph.db`, in WAL mode so readers are not blocked
during updates. Tables: `nodes`, `edges`, `metadata`, `flows`, `flow_memberships`,
`communities`, `nodes_fts` (FTS5), `nodes_fts_state`, and
`embeddings` (created by `EmbeddingStore` in the same file). Columns, indexes and the
migration history are in [schema.md](schema.md).

Nodes are identified by qualified name: the file path for File nodes, `path::name` for
top-level symbols and `path::Class.method` for members.

Each full build also records which parser wrote the rows, in `metadata`:
`PARSER_EPOCH` from `parser_epoch.py`, the tree-sitter-language-pack version and the
code-review-graph version. A parser change that alters what unchanged source stores
bumps the epoch by hand. When the epoch or the grammars differ, a plain `update` (one
that rebuilds flows and communities) parses every file again once, or, when the last
full build says that would take more than `CRG_REPARSE_MAX_SECONDS`, leaves it for
`build`. A new code-review-graph version alone changes nothing. A graph with no record
(built, or built or updated since, by an older release) is reported as unknown and left
as it is until `build`. `update` never warns about any of this, as hooks run it;
`status` and `doctor` report it.

## Parsing

The parser walks the Tree-sitter tree directly rather than using tree-sitter query files,
which keeps it independent of query syntax differences between grammar versions. Per-language
node type tables (`_CLASS_TYPES`, `_FUNCTION_TYPES` and similar in `parser.py`) drive:

1. Class, function and type extraction with names, parameters, return types and bases.
2. Call detection inside function bodies.
3. Import resolution to module paths, refined later by the post-build resolvers.

Languages that have a bundled Tree-sitter grammar but no built-in parser can be added
through `.code-review-graph/languages.toml` (`docs/CUSTOM_LANGUAGES.md`). Some formats have a parser of their own. For notebooks, Vue,
Svelte and Blade files, HTML pages, XSLT, JSON and SQL it still uses a Tree-sitter grammar;
Liquid, Robot Framework, ReScript, VB.NET, generic YAML, Ansible, Spring configuration,
Markdown and RST are read without one.

### C# namespace identity and binding

C# declarations include their namespace and complete containing-type path:
`/repo/Handlers.cs::App.Report.ExportHandler.Run`. `parent_name` contains
`App.Report.ExportHandler`; `extra.csharp_namespace` separately records `App`.
This distinguishes types in different namespaces even when they occupy the same
file. Namespace strings remain metadata, not synthetic graph nodes. The existing
file-level `csharp_namespaces` list remains available for file import/impact queries.

Parsing records facts; `csharp_resolver.py` binds calls after storage. C# calls and
imports carry `csharp_scopes`, ordered pairs of namespace names and namespace-body
byte offsets, innermost first. Compilation-unit scope uses offset `-1`. Reopened
bodies with the same namespace name have different offsets, so an ordinary using
cannot leak between them. File-scoped namespaces include all following members,
including grammars that represent those members as siblings. `source_offset`
distinguishes both receiver evidence and stored edges on the same source line
without a schema migration. Calls also retain `csharp_containing_type` so field
and property initializers keep their lexical context when their graph caller is a File.

The resolver selects a receiver type before looking up its method. It checks
enclosing types, enclosing namespaces, and imports at their actual lexical scopes;
it does not use file co-location, short-name uniqueness, or suffix matching as
visibility evidence. Namespace imports expose types, not child namespaces.
`global::` qualifications and simple namespace/type aliases retain their meaning.
`Alias::Type` searches only namespace aliases in the call's lexical scopes; it
does not select a same-named type, namespace, or local. Unqualified calls can reach
static methods in enclosing types, using parsed `csharp_static` evidence. Lookup
stops at a nearer method group, and at a type with a base list, since an inherited
member the graph does not model may be the one named; `this.Run()` stays within the
immediate type. A field or property of an enclosing type names its type from the
type that declares it, not from the nested type where it is used.
Unqualified calls hidden by recorded local, parameter, field or property bindings
stay unresolved.
`new T(...)` is a call to the type `T`, found by the same type lookup; the edge goes
to the type, not to one of its constructors. The target-typed `new()` is not followed.
This follows the lookup order in the C# specification's
[namespace and type names](https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/language-specification/basic-concepts#78-namespace-and-type-names)
and [using directives](https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/language-specification/namespaces#146-using-directives).

Explicit global usings are collected across files owned by the nearest single
`.csproj`, rather than across all projects in the repository. With multiple project
files in that directory, ownership is unknown and global usings stay local to their
file. Loose C# files without a project share the review root as one compilation.
This is a structural approximation: linked/conditional compile items, generated or
implicit usings, project references and target frameworks require MSBuild evaluation.
Watch mode passes `.csproj` changes to the update, so a new or removed project file
rebinds calls without a rebuild.

Every C# call keeps `csharp_raw_target` and receiver evidence after binding. Resolved
edges are marked `INFERRED`; unresolved edges retain `unresolved_targets` so generic
graph fallbacks cannot bind them using weaker evidence. Each C# update re-evaluates
these calls, including unchanged callers. `TESTED_BY` mirrors move with their calls.
Before deleting a callee file, incoming managed calls return to their raw references
so recreating a declaration can resolve them again.
Binding changes persist a `csharp_flows_dirty` marker with the edge update; each
pass writes its calls, mirrors and marker in one transaction.
The next full postprocess retraces all flows, including unchanged callers and
old/new entry points. Deferred postprocessing retains the marker even if a later
update parses no files; successful full flow replacement clears it atomically.
This reuses the existing full trace until the binder can provide a complete
affected set for incremental tracing.

C# signatures also reference the types they name. A parameter, return, field, property,
indexer, event, delegate or operator type, and the type arguments, array and nullable
element types inside it, give a `REFERENCES` edge. Its source is the member's node where
there is one, else the enclosing type, else the file. Predefined types, `dynamic` and the
enclosing type parameters are skipped, and so is a name over 256 bytes of source, though
not the shorter names inside it: deep generic nesting would otherwise store text that
grows with the square of the file. Base lists (`INHERITS`), `new T()` (a constructor
call), attributes, casts, `typeof`, function pointers, local variables and patterns emit
no `REFERENCES`. The edge keeps the normalized name (no spaces, comments or `@`) in
`csharp_raw_target` and binds through the same type lookup as a constructor call, so
namespaces, usings, aliases, nested types, generic arity and project-owned global usings
apply. The edge stays unbound, with that name as its target and `unresolved_targets` like
an unbound call, for:

- a type that names no declaration (`System.Uri`, `List<Order>`), or more than one (two
  namespaces both imported, a partial type declared in several files);
- a type nested in a constructed generic (`Outer<Order>.Inner`), or an alias of one
  (`using Ints = Lib.Box<int>;`);
- a name used inside a type with a base list, if the type does not declare it itself and
  a type in the repository that one of its bases may be, at any depth, nests a type of
  that name. A base is matched by its last name, in any namespace and of any arity
  (`Outer<int>.Inner` gives `Inner`). A base that is a using alias also matches the last
  name of what the alias names. Its nested type would hide an outer one, and bases are
  not searched. A base no type in the repository can be, such as `IDisposable`, declares
  nothing here, so an outer type of the name is bound, as `INFERRED`, even where a base
  outside the repository, or a nested delegate, declares it.

Rebinding, and the raw restore before a target file is deleted, treat these edges like
calls. They do not touch `TESTED_BY` mirrors or flows, which only follow `CALLS`.

`CSHARP_IDENTITY_VERSION = "8"` upgrades the old namespace-free format, the
nested-type-only format proposed in #937, and graphs lacking per-call lexical
context, static/callable evidence, generic arity, attribute-marked tests such as
xUnit `[Fact]`, `new T()` calls, the `?.` calls and `///` summaries that
tree-sitter-c-sharp 0.25 gives in a new shape (#1354), or signature type references.
Incremental updates reparse existing C# files despite matching hashes.
The attempted version is recorded together with
failed file paths; subsequent updates retry those files alone and preserve their
last stored data until parsing succeeds. This avoids extending #944's repeated
full-rebuild loop. No SQL migration attempts to reconstruct missing source identity.

A generic declaration is keyed by arity — ``App.Box`1`` — so a constructed
reference reaches the declaration it names and never a same-named one of another
arity: `I<int>` binds to `I<T>`, `I` binds to `I`, and `Pair<int>` binds to
neither when only `Pair<K, V>` exists. The receiver's spelling is retained on the
call; only the key is derived from it, and the key is built from the syntax rather
than by scanning for angle brackets, so nested arguments and tuples count
correctly. A constructed containing type such as `Outer<T>.Inner` carries a second
arity that one key cannot describe, and stays unresolved.

This remains a structural graph, not a C# compiler. Overload selection, type
argument substitution and constraints (#943), inherited members, assembly
accessibility, and unqualified calls imported with `using static` are outside this
change; unsupported or ambiguous bindings stay unresolved. Inheritance target
spelling is unchanged.

## Visualisation

`visualization.py` writes a self-contained HTML file with a D3.js force-directed graph of the
nodes and edges, with filters by node and edge kind and a search box. Past 3,000 nodes or
9,000 edges, `auto` mode draws one bubble per community (or per file without communities).
A seeded view (`--seed-symbol`, `--seed-file`, `--seed-changed`, `--seed-flow`) draws only
the nodes within `--depth` hops of the seed and reads only that part of the graph;
`--path-from` and `--path-to` mark the shortest path between two symbols
(`neighbourhood.py`).
