# Git ref snapshots: build and query the code a release pinned

A release tag identifies the parent commit, but the checked-out submodule can be at a different commit. Use `build --ref` to index the files that shipped together without switching branches. The command reads local Git objects. It does not fetch missing objects, update the index or replace the worktree graph. Each distinct snapshot stores its own copy of the selected files and a database.

## How a snapshot works

The command-line interface (CLI) accepts a Git ref for a build and a snapshot identifier (`snapshot_id`) for reads. The default build still uses the worktree.

### Which version answers a query?

Figure 1. Read each row from left to right. A box is a source or an artifact; each arrow names the operation. `P1` denotes the parent commit and `C1` the child commit in its Git tree. The two rows can coexist in one checkout.

```text
[v1] --resolve once--> [P1] --lib gitlink--> [C1] --read blobs--> [snapshot] --ID--> [old_function]
[working files at C2 + edits] --ordinary recursive build--> [worktree graph] --default--> [new_function + dirty_only]
```

A gitlink is the tree entry with mode `160000`. Its object identifier names the commit to read in another repository. `lib` is the mount path, which need not be the name of that repository. Moving `v1` after a build cannot change a query by snapshot identifier.

## Commands and results

Run these examples at the root of a local Git checkout. `--repo` can name that root explicitly. In the examples, `SID` is the full `snapshot_id` returned by the selected build.

```sh
code-review-graph build --ref v1
code-review-graph build --ref v1 --submodule lib
code-review-graph build --ref v1 --submodules
code-review-graph build --ref v1 --submodules recursive
code-review-graph status --snapshot "$SID" --json
code-review-graph search old_function --snapshot "$SID" --include-source
code-review-graph query callers_of old_function --snapshot "$SID"
```

The four builds select, respectively, the parent alone, named direct mounts, every direct mount and every reachable mount. Repeat `--submodule` for multiple direct paths. Do not mix the two selectors. A named path must match a gitlink exactly.

Without `--ref`, the old build and `CRG_RECURSE_SUBMODULES` retain their meaning. The variable cannot add files to a snapshot. `--snapshot` is an identifier, never a path, ref or prefix.

Build and status return `snapshot_id`, `resolved_commit`, `submodules`, `files_count`, `total_nodes` and `total_edges` in one JSON object. Each submodule entry gives `path`, `commit` and `expanded`. A boundary with `expanded: false` deliberately excludes everything below that path. `--quiet` suppresses build and status output.

Query and search retain their existing result shapes and terse exit codes. JSON answers also name the snapshot. A qualified name must select the same node in the same snapshot. Terse paths are relative to the parent. `--include-source` requests bounded standard search snippets, not extra text in minimal or terse rows.

Reject selectors without a ref and explicit `--data-dir` with snapshot commands before creating state. Snapshot builds also reject link following, enrichment, embedding refresh, skipping all postprocessing and waiting on the worktree lock. `--skip-flows` selects signatures and full-text search without flows or communities. `CRG_READ_ONLY` forbids builds, not reads.

Snapshot commands ignore `CRG_DATA_DIR` and the registry. They always use the selected checkout's local snapshot directory. Missing objects and invalid or unpublished snapshots produce an error on standard error and exit 1. Invalid option combinations exit 2. Never answer from the default graph as a fallback.

## Resolving the input

1. `cli.py` dispatches snapshot commands before the ordinary database preflight and registry writes. `git_snapshot.py` checks the Git root. Resolve a branch, tag or commit once with `rev-parse --verify --end-of-options` and the commit peel. Use the full commit identifier from then on.

2. Pass `git_runner.run_git` a timeout, `--no-replace-objects` and a clean environment. Remove inherited `GIT_*` overrides, including repository, worktree, object, alternate, index, common-directory and config settings. Disable transports and lazy fetch. Never run a checkout, filter, hook, submodule update or fetch to resolve a version.

3. Run `ls-tree -rlz --full-tree` on each selected commit. Parse the mode, type, object identifier and size before the first tab. Split entries on zero bytes. Record the path and commit of unselected gitlinks without opening or requiring their repositories.

4. For each selected link, map the path to its name using the same commit's `.gitmodules` with Git includes off. Check `modules/` in the worktree's Git directory, then in the common Git directory. Also support an old-style embedded `.git` directory. Never use a URL or take a version from the child's `HEAD`. If the exact pinned commit is unavailable, report the mount and required identifier.

5. For recursion reject a repeated commit on the active ancestry path or more than 32 nested mounts. Two sibling paths pointing at the same commit denote two file instances. A missing requested child aborts the whole build, even if a sibling is available.

6. Request `100644` and `100755` blobs by identifier with `cat-file --batch`, including manifests and ignore rules. Check each response's identifier, type, size, contents and delimiter. Reject corrupt or missing records even on exit zero. Record path, original mode and object identifier for each file. Write both modes as regular files without execute permission.

   Each batch contains up to 1,024 objects and normally at most 8 MiB of payload. A larger file occupies a batch by itself and must fit in memory.

7. Skip symbolic links and never dereference them. Use raw bytes, not archive substitutions, checkout filters or large-file downloads. Reject ambiguous paths, non-UTF-8 names, absolute paths, `.` or `..` components, `.git`, backslashes and the `::` separator used in qualified names. On Windows, also reject colons and components ending in a space or dot. A file creation error, including a collision on a case-insensitive filesystem, stops the build. Never overwrite an existing file.

## Publishing a graph

Figure 2. Each indented item belongs to the directory above it. The directory name is the full snapshot identifier. The physical source path stays fixed because stored qualified names include it.

```text
.code-review-graph/
  graph.db                  ordinary graph, if one exists
  snapshots/
    <snapshot_id>/          exclusively created, not moved
      source/               parent-relative files and mounted children
      graph.db              private SQLite graph, current schema
      manifest.json         publication record, installed last
```

`snapshot_store.py` owns publication. Its versioned identity covers the resolved parent commit, sorted scope, gitlink closure and file inventory. It includes the parser epoch, grammar and package versions, graph schema and postprocessing mode. Include `CRG_DOC_LINKS`, `CRG_NESTED_OUTPUT_SCAN`, `CRG_MODULE_SCAN_DEPTH` and `CRG_MODULE_SCAN_MAX_DIRS` because these settings affect file selection. Committed configuration belongs to the selected trees.

Use a stable representation of the identity. Serialize with Python `json.dumps` using `sort_keys=True`, `ensure_ascii=True` and `separators=(",", ":")`. Hash those UTF-8 bytes with `SHA-256` and use all 64 lowercase hexadecimal digits. Keep the original requested ref as provenance, not as a cache key. Equivalent spellings of the same input can reuse a published graph. Scope differences matter even if a repository has no children.

Use the existing default data-folder guard. Create a private snapshots folder that Git ignores. Refuse linked components and claim the snapshot directory with an exclusive create. A second build with the same inputs can reuse a validated published snapshot. An incomplete or inconsistent directory is an error. A second build does not wait for the first writer. Retry after that writer finishes. Never change another writer's files.

On ordinary failure clean only the unpublished directory this writer created. A killed writer can leave a directory without a manifest. After establishing that no writer uses it, the owner can move it aside and retry.

The local filesystem must support exclusive directory creation, hard links for publishing the ignore file, and atomic same-directory rename. The protocol assumes a trusted Git installation and a private cache with no hostile concurrent writer. It does not guarantee recovery from power loss or authenticate a cache edited by its owner.

`incremental.full_build` gets an explicit inventory and commit in snapshot mode. An empty inventory stays empty. Reuse `_keep_candidate`, the selected tree's ignore rules, both parser paths and existing resolvers. Do not discover files via the index, even indirectly through the parent directory. Disable link following and optional enrichment.

Record the physical source directory as `repo_root`. Set `git_head_sha` to the resolved parent commit. Keep TypeScript config discovery, `extends` and Dart package lookup inside the materialized tree, including in parser workers. Skip the incremental import-settings record because snapshots do not support updates. Existing heuristics for ambiguous references still apply; matching names alone do not prove a cross-module call.

Start the private database in `in-progress`. Stop on any entry in `full_build`'s `errors` list. A required grammar that fails to load counts as a parse failure, including in a worker. Files that have no supported parser remain outside the graph. Resolver exception handlers must raise an error for snapshot builds instead of just logging the exception. Do not infer failure from a resolver's `None` result. Run the requested postprocessing level and reject any warning returned by `tools.build._run_postprocess`.

Record `complete`, the snapshot identifier and owning checkout in metadata. Commit and close the database. Require no SQLite sidecars. Persist the manifest through a new temporary file, flush it, then rename only that file to `manifest.json`. It records the identity (including the file inventory in `identity.files`), the requested ref and `complete: true`. Neither the existence of the directory nor that of the database signals success.

## Reading and failure boundaries

Select the identifier before opening any database, including for an empty query. Validate its syntax, manifest, recomputed identity, completion state, ownership, schema and exact source root. Open the selected `GraphStore` read-only. Do not run migrations, worktree freshness probes or embedding refreshes. For snapshots, `uncertainty._staleness` returns no stale note and no assertion of worktree currency before any probes. Keep the existing empty-result confidence fields.

Use the snapshot source root for paths, search snippets and relationship queries. Check requested snippet bytes against the selected file's recorded identity before returning them. Missing or changed source must not produce text from a different version. Normal reads and updates never select a snapshot implicitly.

Snapshots are local to a checkout and read-only. Build a new one when a ref moves. The CLI does not update, move or join existing snapshots. Server tools continue to use the worktree graph.

## Reproduction and acceptance

From the source checkout with the development dependencies installed, run `uv run pytest tests/test_git_snapshot.py -q`. The [fixture](../tests/test_git_snapshot.py) makes two local repositories and uses the checkout's actual CLI. It tags `P1` at `C1`, advances the pin to `C2`, commits another parent change and edits both trees. The module name is `engine` but its path is `lib`.

In `test_pinned_checkout`, the ordinary recursive build finds `dirty_parent`, `new_function` and `dirty_only`. The snapshot of `v1` must instead find `first_parent`, `caller` and `old_function`.

Compare exact names, commit identifiers and file bytes, not search rankings alone.

#### Table 1. Acceptance checks for the local CLI

| Input or change | Required observation |
| --- | --- |
| Parent-only ref; untracked files; changed ignore rules | Only eligible committed parent files; no generated worktree graph |
| `v1` plus `lib` | Exactly `first_parent`, `caller`, `old_function` as functions; caller and old source agree |
| Two parent commits with one child pin; moved ref | Distinct parent identifiers; an earlier identifier still answers from its original bytes |
| Repeated identical input; two mounts of one child | Reuse a complete identifier; keep both logical paths and distinguish ambiguous names |
| Nested pin, unavailable object, stale module configuration | Respect expansion depth; identify missing path and identifier; no partial publication |
| Missing manifest, copied database, mismatched metadata or changed snippet | No worktree fallback, source substitution or repair |
| Read-only build, invalid selector, symlink, empty tree | No unintended writes or traversal; an empty tree yields zero files |
| Successful or failed build next to an ordinary graph | Parent and child `HEAD`, index entries, local edits and ordinary graph bytes unchanged |

## References

- [Git submodules](https://git-scm.com/docs/gitsubmodules), [tree listing](https://git-scm.com/docs/git-ls-tree), [batch object access](https://git-scm.com/docs/git-cat-file) and [archive attributes](https://git-scm.com/docs/git-archive). Archive attributes can omit or transform committed content.
- [Worktree submodule indexing](https://github.com/tirth8205/code-review-graph/pull/215) uses checked-out submodules. `graph_diff.take_snapshot` records graph state, not the Git trees that produced it.
- [Zoekt's tree traversal](https://github.com/sourcegraph/zoekt/blob/eff4bc10cb945064577a64e0faf7ee338698e923/gitindex/tree.go#L128-L192), 2026-09-07. Reuse the distinction between module path and pinned commit. A requested missing module here is an error rather than a logged omission.
- [The Software Heritage Graph Dataset](https://doi.org/10.1109/MSR.2019.00030), Mining Software Repositories, 2019. Separate content, directories and revisions when describing provenance. This does not imply that analysis results are interchangeable across contexts.
