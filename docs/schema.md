# Knowledge Graph Schema

The graph is one SQLite database, `.code-review-graph/graph.db`, opened in WAL mode.
The base tables and indexes come from `_SCHEMA_SQL` in `code_review_graph/graph.py`.
Everything else is added by the versioned migrations in `code_review_graph/migrations.py`.
The current schema version is 15, the highest key in `MIGRATIONS`. A database
below that is migrated on open, in order, by every migration above its own
version.

## Node Types

`nodes.kind` holds one of the values below.

### File
One row per parsed file.

| Column | Value |
|---|---|
| name | File path, as stored at build time (absolute) |
| file_path | Same as `name` |
| language | Detected language (`python`, `typescript`, `go`, ...) |
| line_start | 1 |
| line_end | Line count |
| file_hash | SHA-256 of the file bytes, used for change detection |

A C++ file also keeps, in `extra`, `cpp_file_decls` (the namespaces, out-of-line
classes, aliases, typedefs and `using` declarations it declares) and
`cpp_file_using_directives` (where its `using namespace` directives sit), so a
qualified base in another file is not linked past a nearer name.

### Class
A class, struct, interface, enum, Java record or module definition.

| Column | Value |
|---|---|
| name | Class name |
| file_path | Containing file |
| line_start, line_end | Definition range |
| language | Source language |
| parent_name | Enclosing class, for nested classes |
| modifiers | Access modifiers (`public`, `abstract`, ...) where the grammar exposes them |

A C++ class also keeps, in `extra`, `cpp_namespace` (its namespaces, dotted, `""` for
the global one), `cpp_inline_namespaces` (which of those are inline) and
`cpp_enclosing_classes` (the classes around it, dotted, with `(local)` for a
function). A qualified base is checked against these.

### Function
A function, method or constructor.

| Column | Value |
|---|---|
| name | Function name |
| file_path | Containing file |
| line_start, line_end | Definition range |
| language | Source language |
| parent_name | Enclosing class, for methods |
| params | Parameter list as source text |
| return_type | Return type annotation; for Go, the single result type |
| signature | Signature text computed by post-processing and indexed by `nodes_fts` (added in v2) |
| is_test | 1 for test functions |

An XSLT template or `xsl:function` is a Function node too, named by its `name` or written as
`match=para mode=toc`. `extra.dynamic_apply_count` counts the `xsl:apply-templates` in it
that gave no edge, because neither a `select` step nor a `mode` narrows the choice.

### Test
Same columns as Function, with `kind = 'Test'` and `is_test = 1`. A function is a test when
any of these hold (`_is_test_function` in `parser.py`):

- Its name matches `^test_`, `^Test`, `_test$`, `_spec$`, `.test.` or `.spec.`.
- It is in a test file (`test_*.py`, `*_test.py`, `*.test.ts`, `*.spec.js`, `*_test.go`,
  `tests/`, `__tests__/`, `*Test.java`, `*Test.kt`, `*_test.dart`, R `testthat`, Julia
  `test/`, ReScript `*_test.res`) and is named like a test-runner call (`describe`, `it`,
  `test`, `beforeEach`, ...).
- It carries a test annotation: JUnit `@Test`, `@ParameterizedTest`, `@RepeatedTest`,
  `@TestFactory`, or Rust `#[test]`, `#[tokio::test]`, `#[async_std::test]`, `#[rstest]`,
  `#[proptest]`.
- It is a C# method with a test attribute: NUnit or TUnit `[Test]`, NUnit `[TestCase]` or
  `[TestCaseSource]`, xUnit `[Fact]` or `[Theory]`, or MSTest `[TestMethod]` or
  `[DataTestMethod]`.
- It is a Ruby block in a test file, such as `it "adds" do`, `describe`, `test "..." do`,
  `before` or `let`.

### Type
A type alias, interface, enum or similar construct where the language parser emits one.
Columns as for Class.

### Endpoint
A synthesised routed entry point, emitted for Spring request mappings, WebFlux functional
routes, and static Laravel routes in `routes/*.php`. Metadata includes `http_method`, `route`,
and `handler`. Controller routes link to the handling method by a `HANDLES` edge. Laravel
closures have an Endpoint without that edge; resource routes are not expanded yet, and a prefix
set outside the routes file (`bootstrap/app.php`, `RouteServiceProvider`) is not seen.

### Scheduler
A synthesised node for a `@Scheduled` method. Linked to the method it fires by a `TRIGGERS`
edge.

### ConfigProperty
A configuration key parsed from Spring `application.properties` or `application.yml`.
Values are discarded; only the key is stored. Linked to the code that binds it by a
`DEPENDS_ON_CONFIG` edge.

### Event
A synthesised node for a Spring application event, created after the build by
`event_resolver.py` from `PUBLISHES` and `HANDLES` edges. Its `file_path` is the placeholder
`event` and `extra` carries `{"event_type": ..., "virtual": true}`.

### YamlPath
A path-addressable mapping key or sequence shape parsed from generic `.yml` / `.yaml` files. Repeated sequence entries are aggregated under `[*]` paths with bounded occurrence/range samples, allowing similarly shaped files to be compared without one graph node per list item. Scalar values are deliberately discarded.

The persisted `extra` JSON is the internal source of truth. Query and change-analysis responses expose its safe public subset under one nested `yaml` object:

| Property | Type | Description |
|----------|------|-------------|
| schema_path | string | Aggregated structural path, such as `$.services[*].metadata.tier` |
| example_path | string | One concrete occurrence used as a navigation example |
| value_type / value_types | string / string[] | Structural or scalar YAML tag types; never scalar values |
| document_index | int | Zero-based YAML document index |
| occurrence_count | int | Number of occurrences represented by this node |
| line_samples | int[] | Bounded occurrence-line samples |
| duplicate_key / duplicate_group_count | bool / int | Mapping-scoped duplicate-key diagnostics |
| is_alias / anchor_definition / yaml_merge | bool | Alias, anchor, and merge relationship metadata |

`CONTAINS` connects files and nested paths. Alias nodes use `REFERENCES` with canonical qualified endpoints. Generic YAML `File` responses use the same `yaml` object for document, duplicate-key, unsupported-key, truncation, and `values_indexed: false` metadata.

### DocSection
A `div`, `section` or `article` with an `id` in an HTML page (`.html`, `.htm`). Its name is the
anchor, such as `#cover`, and its lines are the element's. `extra` holds `html_id`, `html_tag`,
`html_id_occurrences` (a page can repeat an id; the first element is the one kept) and, when the
block has one, its first heading under `docstring`. Search finds a section by its anchor and that
heading. The body text is not indexed. `CONTAINS` connects the file to each section.

Markdown (`.md`, `.markdown`, `.mdx`) and reStructuredText (`.rst`) files give one `DocSection`
per heading, with `language` set to `markdown` or `rst`. Its name is the anchor GitHub would give
the heading, such as `#install-from-pypi`, with `-1`, `-2` added when a heading repeats, and its
lines run to the next heading. `extra` holds the heading under `docstring`, its level under
`doc_level`, and the names the section writes as inline code under `doc_cites`. Release notes
(`CHANGELOG`, `HISTORY`, `NEWS` and the like) keep their sections but cite nothing. A file over
2 MB keeps only its `File` node, and past 500 headings the rest is not read; both set
`doc_truncated` on the `File` node. Each line is read up to 10,000 characters and each section
up to 200,000. Search ranks these sections below code unless the query
asks for them with `kind="DocSection"`. They are left out of impact results, communities, hubs,
bridges and knowledge gaps. `CRG_DOC_LINKS=0` stops indexing these files.

### Variable and Output
Nodes from Liquid templates (`.liquid`). An `assign` gives a `Variable` node named by the
variable, and each `{{ ... }}` gives an `Output` node named `output:` plus what it prints. Names
hold no line number, so a name used twice is one node, and `extra.lines` lists every line.
`CONTAINS` connects the file to each one. Search finds `Output` nodes only with `kind="Output"`.

### JsonPath
A key or array shape parsed from a `.json` file, in the same value-free shape as `YamlPath`: array items share one `[*]` path, an object with more than 200 keys is a table whose keys share one `.*` path, and values never enter the graph. Comments and trailing commas are accepted. Responses expose the same fields as `YamlPath`, without `document_index` or the YAML alias fields, under a nested `json` object.

Some JSON files keep only their `File` node, and its `json` object says why:

| Property | Files |
|----------|-------|
| locale_file | Translation files, by the same rule as YAML: a `locale`, `locales`, `i18n`, `l10n` or `translations` folder and a language code in the file or folder name |
| data_file | Test files and files under `docs`, `examples`, `samples`, `demo`, `data`, `fixtures`, `mocks`, `snapshots` or `testdata` folders |
| truncated | Files over 256 KB. A file cut at 1,000 paths or 32 levels keeps the paths before the cut and carries the same mark |

Lock files (`package-lock.json`, `npm-shrinkwrap.json`, `*.lock.json`, `project.assets.json`) and `*.min.json` are ignored by default. Search ranks JSON files and paths below code unless the query asks for them with `kind="JsonPath"`, a `$` path or a `.json` file name.

## Edge Types

Every edge has `source_qualified`, `target_qualified`, `file_path` (where the relationship
was seen), `line`, `extra` (JSON), `confidence`, `confidence_tier` and, for
`CALLS` and `REFERENCES`, `target_resolution`.

For `CALLS`, `REFERENCES` and `TESTED_BY`, the tier says how the endpoint meant to
name a node was bound, and is set after every resolver has run:

| Tier | Score | Means |
|---|---|---|
| `EXTRACTED` | 1.0 | The source names a symbol and the node exists |
| `INFERRED` | 0.8, or the resolver's own score | A resolver chose the node from other evidence |
| `AMBIGUOUS` | 0.4 | Several nodes fit; `extra.ambiguous_targets` lists them |
| `UNRESOLVED` | 0.2 | No node has this name, so it may be external or simply unknown |

No edge keeps `<path>::<symbol>` when no node has that name. The endpoint goes back to the
plain name, and `extra.claimed_endpoint` keeps the qualified form, so the edge returns to it
if that node appears. Until then, a name match on that edge counts only for a method of the
class the qualified form named.

A call to a method a class inherits goes to the ancestor that declares it. When the parser
wrote `<path>::Leaf.handle` and only `Alpha` declares `handle`, the target becomes
`Alpha.handle` and `extra.inherited_endpoint` keeps `<path>::Leaf.handle`, so every pass
checks the move again. When the bare-name resolver binds a call this way, `extra.inherited_through`
names the class the call went through. Both are `INFERRED`.

| Kind | Source -> target | Notes |
|---|---|---|
| CALLS | caller -> called function | Target may be a bare name until a resolver qualifies it; `target_resolution` records which. Spring AOP advice gets a call to each method its pointcut matches, with `extra.pointcut_kind` and `extra.advice_kind` (`aop_resolver.py`). `new X()` in C#, JavaScript and TypeScript, and a PHP class taken from the Laravel container (`app(X::class)` and the like), is a call to the class `X` |
| IMPORTS_FROM | importing file -> imported module, file or package directory | `file_path` equals the source. `extra.import_scope` marks a DIRECTORY target: `package` (a Go import names a directory of files) or `tree` (a Ruby `require_all` names everything below one). The read path expands a directory to its members; see `import_scope_ancestors` in `graph.py`. `extra.import_context` marks an import that does not run as the file loads: `type_only` (never runs), `deferred` (runs late, inside a function) or `parent_package` (Python `from . import sibling`: the edge to the file's own package). `extra.reexport` marks a JS or TS re-export (`export * from "./x"`): an update after an ordinary edit parses the barrel again but not the files that import it. An HTML `<script src>`, a Liquid `render` or `include` and an XSLT `xsl:import` or `xsl:include` are imports too |
| INHERITS | child class -> parent class | For C++ the target is the leaf name, and `extra.cpp_base_scope` keeps the scope it was written under (`lib::util` for `lib::util::Base<A, int>`, `::` for `::Root`). `extra.cpp_base_min_depth` and `extra.cpp_base_hidden` say how far out the lookup may go. Queries and exports link such a base only to a class that scope can name from the child class; see `cpp_base_matches` in `graph.py` |
| IMPLEMENTS | implementing class -> interface | |
| CONTAINS | file -> class or function; class -> method | Structural containment |
| TESTED_BY | function -> test function | |
| REFERENCES | node -> symbol used as a value | Callback maps, arrays, assignment, and a function passed by name as a JSX prop value or an argument, such as `onClick={handleSave}` or `retry(_post_batch)` |
| DEPENDS_ON | general dependency | Ansible role `meta` dependencies, Solidity `using` directives |
| INJECTS | Spring bean -> injected field or constructor parameter type | Spring enrichment |
| CONSUMES | `@KafkaListener` / `@KafkaHandler` method -> `kafka:<topic>` | Spring Kafka enrichment |
| PRODUCES | Kafka producer -> `kafka:<topic>` | Spring Kafka enrichment |
| TEMPORAL_STUB | class -> declared Temporal workflow or activity interface of a stub field | Used by `temporal_resolver.py` to resolve calls made through the stub |
| DEPENDS_ON_CONFIG | `@ConfigurationProperties` class -> `ConfigProperty` | Spring enrichment |
| HANDLES | handler -> `Endpoint`; listener -> event | Spring and Laravel enrichment |
| TRIGGERS | `Scheduler` -> `@Scheduled` method | Spring enrichment |
| PUBLISHES | method -> Spring application event | Spring enrichment |

A Markdown or RST section also links to code with `REFERENCES`, marked by `extra.doc_cite` (the
name as written). It links only when the name is written as inline code and names exactly one
function, class or type outside test files: a bare name must look like code (an underscore, a
digit or a capital letter) or be written as a call with nothing in the brackets (`tokenize()`),
and must not be a common word such as `get` or `run`; a qualified name such as `GraphStore.get` or
`pkg.module.func` must match the end of one symbol's path. A file path such as `pkg/core.py` (or a
bare `core.py`) whose extension the parser reads links to the `File` node whose path it ends, when
exactly one does. Names in code blocks never count. These links are checked again after every
build and update (an update checks the docs it stored and the names of symbols and files it added
or removed), so a name that becomes ambiguous loses its link. They keep nothing alive in dead-code
reports and are not followed by impact analysis. `detect_changes_tool` lists them as
`doc_sections`, and the rename preview of `refactor_tool` lists them too.

`OVERRIDES` has an impact weight in `constants.py` but no parser emits it.

## Qualified Name Format

```text
/absolute/path/to/file.py                                      # File
/absolute/path/to/file.py::function_name                       # top-level function
/absolute/path/to/file.py::ClassName.method_name               # method
/absolute/path/to/file.py::OuterClass.InnerClass.method        # nested class method
/absolute/path/to/Handlers.cs::App.Report.ExportHandler.Run    # C#: namespace, then types
/absolute/path/to/card.liquid::output:product.title            # Liquid output
/absolute/path/to/file.yml::yaml:0:$.services[*].metadata.tier # aggregated YAML path in document 0
/absolute/path/to/file.yml::yaml:0:alias:$.service["<<"]@12    # alias or anchor identity
/absolute/path/to/package.json::json:$.scripts.build            # JSON path
/absolute/path/to/routes.ts::handle:S1a2b3c4d5e6f              # second same-named definition in a file
```

### Same-named definitions in one file

Two definitions in one file can get the same name, such as two object-literal
methods called `handle`. The first keeps the plain name. Each other one gets
`:S<hash>`: the first 12 hex characters of a SHA-256 of its kind, name, parent,
language, parameters, return type, modifiers and test flag. Line numbers are left
out, so the name stays the same when code moves. If two are the same in all of
those, the later ones also get `:2`, `:3` and so on.

On a re-index each definition keeps its old name, matched first by line and then
by those fields, so its edges stay with it. A call from another file that names
only the plain name does not say which one it means, so it lists them all as
ambiguous. C++ overloads carry their parameter types instead, as in
`::Workspace.remove(DataFile*,bool)`.

`nodes.symbol` stores the part after the first `::` (or the whole name when there is none)
so that dotted-tail lookups are an indexed equality test.

## SQLite Tables

Base tables from `graph.py`. Columns marked with a version are added by that migration on
existing databases.

```sql
CREATE TABLE nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    qualified_name TEXT NOT NULL UNIQUE,
    file_path TEXT NOT NULL,
    line_start INTEGER,
    line_end INTEGER,
    language TEXT,
    parent_name TEXT,
    params TEXT,
    return_type TEXT,
    modifiers TEXT,
    is_test INTEGER DEFAULT 0,
    file_hash TEXT,
    extra TEXT DEFAULT '{}',
    symbol TEXT,                 -- v10
    docstring TEXT,              -- v13
    name_tokens TEXT,            -- v13
    updated_at REAL NOT NULL,
    signature TEXT,              -- v2
    community_id INTEGER         -- v4
);

CREATE TABLE edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    source_qualified TEXT NOT NULL,
    target_qualified TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line INTEGER DEFAULT 0,
    extra TEXT DEFAULT '{}',
    confidence REAL DEFAULT 1.0,              -- v9
    confidence_tier TEXT DEFAULT 'EXTRACTED', -- v9; see "Edge Types"
    target_resolution TEXT,                   -- v11; 'direct' | 'unresolved' | NULL
    updated_at REAL NOT NULL
);

CREATE TABLE metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
```

Tables added by migrations:

```sql
-- v3
CREATE TABLE flows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    entry_point_id INTEGER NOT NULL,
    depth INTEGER NOT NULL,
    node_count INTEGER NOT NULL,
    file_count INTEGER NOT NULL,
    criticality REAL NOT NULL DEFAULT 0.0,
    path_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE flow_memberships (
    flow_id INTEGER NOT NULL,
    node_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (flow_id, node_id)
);

-- v4
CREATE TABLE communities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    level INTEGER NOT NULL DEFAULT 0,
    parent_id INTEGER,
    cohesion REAL NOT NULL DEFAULT 0.0,
    size INTEGER NOT NULL DEFAULT 0,
    dominant_language TEXT,
    description TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- v5, widened by v13 (rebuilt by search.rebuild_fts_index from the same
-- migrations.NODES_FTS_DDL, so the two cannot drift)
CREATE VIRTUAL TABLE nodes_fts USING fts5(
    name, qualified_name, file_path, signature, docstring, name_tokens,
    content='nodes', content_rowid='rowid',
    tokenize='porter unicode61'
);

-- v12, widened by v13 to mirror every nodes_fts column
CREATE TABLE nodes_fts_state (
    node_id INTEGER PRIMARY KEY,
    name TEXT,
    qualified_name TEXT,
    file_path TEXT,
    signature TEXT,
    docstring TEXT,      -- v13
    name_tokens TEXT     -- v13
);
CREATE INDEX idx_nodes_fts_state_file ON nodes_fts_state(file_path);
```

`nodes_fts` is an external content table: it holds the inverted index but reads column
values from `nodes`. Removing one of its entries therefore needs the values that were
indexed, and those are gone once the node row is deleted. `nodes_fts_state` mirrors what
the index currently holds so `search.update_fts_index` can rewrite just the rows an
update touched instead of dropping and repopulating the whole index. It starts empty
after the migration; the first index sync fills it with one full rebuild. Its columns
have to be exactly `migrations.NODES_FTS_COLUMNS`, because an external-content delete
replays every indexed value; the `fts_state_synced` metadata key records the mirror
shape, and a mirror written under an older value forces one rebuild.

### Embeddings

`EmbeddingStore` in `code_review_graph/embeddings.py` creates this table in the same
`graph.db` when embeddings are first generated. It is not part of the migration chain; a
missing `provider` column is added when the store opens.

```sql
CREATE TABLE embeddings (
    qualified_name TEXT PRIMARY KEY,
    vector BLOB NOT NULL,            -- float32 array
    text_hash TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'unknown'
);
```

### Metadata keys

| Key | Set by |
|---|---|
| `schema_version` | `migrations.py`; `15` on a current database |
| `fts_state_synced` | `search.rebuild_fts_index`; mirror-shape version |
| `last_updated` | Full and incremental builds |
| `last_build_type` | Full and incremental builds |
| `git_head_sha`, `git_branch` | Builds in a git checkout |
| `svn_branch`, `svn_revision` | Builds in an SVN working copy |
| `postprocess_level` | Post-processing |
| `community_detector` | Community detection: `leiden`, `file`, or both joined by `+` |
| `last_postprocessed_at` | Post-processing; when it last finished |
| `repo_root` | Builds; the repository the graph belongs to |
| `build_state` | Builds and post-processing: `in-progress`, `postprocess-pending` or `complete`; `status` reads it to report an unfinished build |
| `verified_file_count` | Builds; how many files a complete graph holds (`0` until checked) |
| `intentionally_incomplete` | `forget` sets `1`; a full build sets `0` |
| `symlink_followed_files`, `symlink_followed_dirs` | Builds that follow symlinked folders (`--follow-symlinks` or `CRG_FOLLOW_SYMLINKS`): files and outside folders reached through a link |
| `dependents_reparse_pending` | Incremental updates; importers whose re-parse failed, to retry. A full build clears it |
| `js_import_settings` | Builds and updates; the parts of each `tsconfig.json`, `jsconfig.json`, `package.json` and `pnpm-workspace.yaml` that steer imports, and of each file a `tsconfig.json` extends, as last seen. An update re-parses importers only when these change. A full build starts it again |
| `cpp_identity_version`, `cpp_identity_pending`, `csharp_identity_version`, `csharp_identity_pending_files`, `nested_scope_identity_version`, `nested_scope_identity_pending_files`, `java_record_identity_version` | Builds and updates; force one re-parse when node names change shape |
| `csharp_flows_dirty` | C# call resolution sets `1`; rebuilding flows clears it |
| `parser_epoch`, `parser_grammar_version`, `parser_crg_version` | Full builds: the parser that wrote the graph's rows (`PARSER_EPOCH` in `parser_epoch.py`, the tree-sitter-language-pack version, and the code-review-graph version, which is never compared). When the epoch or the grammars differ from the running copy, `update` parses every file again once, or leaves it and `status` asks for `build` (always when `forget` dropped files, as a full build brings them back). A graph without them was built by an older release |
| `parser_last_updated` | Builds and updates: the `last_updated` time a copy that knows the parser record last wrote. Older releases write `last_updated` but not this, so when the two differ, an older release built or updated the graph since, the record no longer holds, and the graph reads as unknown |
| `parser_parse_seconds`, `parser_parse_files` | Full builds: how long the last full build took and how many files it held, so `update` can tell whether parsing every file again is quick (`CRG_REPARSE_MAX_SECONDS`, default 15) |
| `parser_pending_files` | Updates: files a copy with another parser updated. An update by a copy with the recorded parser parses them again, whatever their hash, even one with no rows. `forget` takes its files off; once it has run, only files the graph still holds are parsed again. A full build clears the list |
| `parser_failed_files` | Builds and updates: files the recorded parser could not parse, which keep older rows. Each is parsed again when it changes and leaves the list once it parses |

### Indexes

| Index | Columns | Added |
|---|---|---|
| `idx_nodes_file` | `nodes(file_path)` | base |
| `idx_nodes_kind` | `nodes(kind)` | base |
| `idx_nodes_name` | `nodes(name)` | base |
| `idx_edges_kind` | `edges(kind)` | base |
| `idx_edges_file` | `edges(file_path)` | base |
| `idx_edges_target_kind` | `edges(target_qualified, kind)` | base, v7 |
| `idx_edges_source_kind` | `edges(source_qualified, kind)` | base, v7 |
| `idx_flows_criticality` | `flows(criticality DESC)` | v3 |
| `idx_flows_entry` | `flows(entry_point_id)` | v3 |
| `idx_flow_memberships_node` | `flow_memberships(node_id)` | v3 |
| `idx_nodes_community` | `nodes(community_id)` | v4 |
| `idx_communities_parent` | `communities(parent_id)` | v4 |
| `idx_communities_cohesion` | `communities(cohesion DESC)` | v4 |
| `idx_edges_composite` | `edges(kind, source_qualified, target_qualified, file_path, line)` | v8 |
| `idx_nodes_symbol` | `nodes(symbol)` | v10 |
| `idx_edges_kind_target_resolution` | `edges(kind, target_resolution)` | v11 |
| `idx_nodes_fts_state_file` | `nodes_fts_state(file_path)` | v12 |

### Migrations

Each migration runs in its own transaction and updates `schema_version` on success.

| Version | Change |
|---|---|
| 2 | `nodes.signature` |
| 3 | `flows`, `flow_memberships` and their indexes |
| 4 | `communities`, `nodes.community_id` and their indexes |
| 5 | `nodes_fts` FTS5 table |
| 6 | `community_summaries`, `flow_snapshots`, `risk_index`, `idx_risk_index_score` |
| 7 | `idx_edges_target_kind`, `idx_edges_source_kind` |
| 8 | `idx_edges_composite` |
| 9 | `edges.confidence`, `edges.confidence_tier` |
| 10 | `nodes.symbol`, back-filled from `qualified_name`, and `idx_nodes_symbol` |
| 11 | `edges.target_resolution`, back-filled for `CALLS`/`REFERENCES`, and `idx_edges_kind_target_resolution` |
| 12 | `nodes_fts_state`, the mirror of the FTS index, and `idx_nodes_fts_state_file` |
| 13 | `nodes.docstring`, `nodes.name_tokens`, both back-filled; `nodes_fts` and `nodes_fts_state` widened to carry them |
| 14 | No schema change: `file_hash` cleared on Ruby `File` nodes so the next update re-parses them under the new namespaced class identities |
| 15 | Dropped `community_summaries`, `flow_snapshots` and `risk_index` with `idx_risk_index_score`, as nothing read them; dropped `idx_nodes_qualified`, `idx_edges_source` and `idx_edges_target`, as other indexes cover them. The file keeps its size until `VACUUM`; later writes reuse the freed pages |
