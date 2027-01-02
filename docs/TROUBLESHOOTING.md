# Troubleshooting

Start with `code-review-graph doctor`. It changes nothing and checks the usual
causes at once:

- every `code-review-graph` on `PATH`, and its version;
- the version each MCP entry in this repository's config files runs, read from
  a `uvx` pin or `uv tool list` (it never starts `uvx`, so it never downloads
  anything);
- the graph's schema, whether it is current with HEAD (a graph the pre-commit
  hook updated counts as current), whether the last build finished, and
  whether this copy's parser built it;
- the git and editor hooks, and the copy each one runs.

It never runs a program the repository names. MCP configs and hook files live
in the repository, so to learn a version `doctor` runs only a program on `PATH`
or at a full path outside the repository, never one inside it such as a project
`.venv`, unless that is the copy running `doctor`. For a `uv run` entry it
prints the command to run yourself:
`uv run code-review-graph --version`.

```text
code-review-graph doctor: /path/to/project

  ok    This copy: 2.4.0.1 at /path/to/project/.venv/lib/python3.12/site-packages/code_review_graph.
  ok    On PATH: /path/to/project/.venv/bin/code-review-graph 2.4.0.1. Your shell runs this one, and so does a hook that names no copy.
  fail  MCP entry in .mcp.json (Claude Code, CodeBuddy Code) runs 2.4.0, not 2.4.0.1 (the copy uv tool install put in place).
        Fix: Upgrade the copy the MCP entry runs: uv tool upgrade code-review-graph. Then restart your AI tool.
  ok    Graph: schema v15, 4 files, 8 nodes, built at HEAD (24e03a5).
  ok    Parser: parser epoch 1, tree-sitter-language-pack 0.13.0, built by code-review-graph 2.4.0.1.
  ok    Hooks: git pre-commit, post-checkout, post-merge, post-rewrite; Claude Code PostToolUse, SessionStart.

1 problem found.
```

Each `fail` line has a `Fix:`. `doctor` exits 0 when nothing failed and 1 when
something did, so it also fails before the first `build`. `--json` prints the
same report as one JSON object, and `--repo PATH` checks another repository.
Paste its output into a bug report.

Each problem below gives the symptom, the cause and the fix. Exit codes for
every command are in [COMMANDS.md](COMMANDS.md#exit-codes).

## Quick reference for common install/setup problems

### 1. `code-review-graph: command not found` after `pip install`

**Symptom.** `pip install code-review-graph` worked, but the shell cannot find
`code-review-graph`.

**Cause.** `pip` put the console script in a `bin/` directory that is not on
your `PATH`.

**Fix.** Pick one:

1. Install with `pipx`:

   ```bash
   pip uninstall code-review-graph
   pipx install code-review-graph
   ```

   If the command is still not found, run `pipx ensurepath` and open a new
   shell.

2. Run it with `uvx` (no install):

   ```bash
   uvx code-review-graph install
   uvx code-review-graph build
   ```

3. Run it as a module with the interpreter you installed into:

   ```bash
   python -P -m code_review_graph install
   python -P -m code_review_graph build
   ```

   `-P` stops Python from loading modules from your project folder in place
   of the installed ones.

4. Add the script directory to `PATH`. `pip show code-review-graph | grep Location`
   prints the `site-packages` directory; the scripts are in the sibling `bin/`
   (on macOS user installs, typically `~/Library/Python/3.X/bin`):

   ```bash
   echo 'export PATH="$HOME/Library/Python/3.12/bin:$PATH"' >> ~/.zshrc
   source ~/.zshrc
   ```

The MCP entry and the hooks do not need it on `PATH`: they run the copy that
ran `install` (see entry 4).

### 2. "I built the graph but Claude Code doesn't see it in a new session"

**Symptom.** `code-review-graph status` finds the graph, but Claude Code (or
another AI tool) does not list or call the graph tools.

**Cause.** Likely causes, most common first:

1. Claude Code was not restarted after `install`. It reads `.mcp.json` at
   startup.
2. The new session's working directory is different. The server runs with
   `cwd=<project>` and reads `.code-review-graph/graph.db` from there. A
   session opened in a parent folder or another project will not find your
   graph.
3. You ran `build` but not `install`. `build` writes `graph.db`; `install`
   registers the MCP server.
4. `install` did not find the tool on this machine, so it wrote nothing for
   it. It says so: `Not found here, so not set up: ...`. Run
   `code-review-graph install --platform NAME`, for example
   `--platform claude-code`.
5. The server runs an older copy that refuses the graph (entry 3).
6. The server crashes on startup. Run `/mcp` in Claude Code to see the server
   status, and run the command from `.mcp.json` in a terminal to see the error.

**Fix.** Work through this checklist:

```bash
cd /path/to/your/project
code-review-graph doctor    # names the copy each MCP entry runs, and its version
code-review-graph status    # prints Nodes, Edges and Files for the graph
ls .mcp.json                # must exist
cat .mcp.json               # must contain a code-review-graph entry ending in "serve"
# then quit Claude Code and reopen it in this directory
```

If `status` finds the graph but `/mcp` does not list `code-review-graph`,
`.mcp.json` is not in the session's working directory. Run
`code-review-graph install` from the project root.

### 3. "written by a newer code-review-graph" from your AI tool or a hook

**Symptom.** The graph tools in your AI tool, or the git hook on each commit,
fail with:

```
Error: the graph database at <path> was written by a newer code-review-graph (schema v15; this build understands v13). Upgrade code-review-graph, or delete the file and run `code-review-graph build`.
```

That is the wording of 2.4.0 and older. Newer copies also name themselves,
their version and their folder, and point at `code-review-graph doctor` (see
*Unusable `graph.db`* below).

**Cause.** Two copies are installed. The newer one wrote the graph; the MCP
entry or a hook runs the older one. The usual case is an MCP entry of
`uvx code-review-graph serve` written by an older `install`: `uvx` runs the
copy that `uv tool install` put in place, not the one `pip` put in your venv.
Up to 2.4.0, `install` wrote `uvx` whenever it was on `PATH`, and the hooks ran
the first `code-review-graph` on `PATH`.

**Fix.**

1. Run `code-review-graph doctor`. It lists each copy on `PATH`, the version
   each MCP entry and hook runs, and the upgrade command for each one that is
   behind.
2. Upgrade that copy (`uv tool upgrade code-review-graph`,
   `pipx upgrade code-review-graph` or `pip install -U code-review-graph`), or
   remove it.
3. Or run `code-review-graph install` again with the copy you want to use. It
   writes that copy into the MCP entry and the hooks (entry 4).
4. Restart the AI tool, and run `crg-daemon restart` if you use the daemon.

To check by hand, compare `code-review-graph --version` with
`uvx code-review-graph --version` (which may download a copy) and look at
`which -a code-review-graph`.

### 4. Installed in a virtual environment? Re-run `install` from inside it

**Symptom.** The MCP server does not start, or hooks never update the graph,
after you moved the package into a venv, deleted a venv, or switched between
`pip`, `pipx` and `uv tool`.

**Cause.** `install` writes the copy that ran it into the MCP entry and the
hooks. The MCP entry uses `poetry run` or `uv run` inside a Poetry or uv
project, `uvx` when `install` itself ran from `uvx` or a `uv tool` install, and
otherwise the full path of the Python that ran it, with `-P -m code_review_graph`,
so the folder it starts in is not searched for modules.
The hooks name that Python, or `uvx`. An entry written
from another environment points at that environment. When the Python a hook
names is gone, the hook runs `code-review-graph` from `PATH` instead, and does
nothing when there is none.

Up to 2.4.0 it chose differently: the MCP entry used `uvx` whenever `uvx` was
on `PATH`, and the hooks stored no path, so they ran whichever
`code-review-graph` came first on `PATH`, or nothing in a session where the
venv was not activated.

**Fix.** Activate the venv and run `install` again:

```bash
source .venv/bin/activate
code-review-graph install
code-review-graph doctor    # each MCP entry and hook should show this copy's version
```

The entry then looks like this:

```json
{
  "mcpServers": {
    "code-review-graph": {
      "command": "/path/to/.venv/bin/python",
      "args": ["-P", "-m", "code_review_graph", "serve"],
      "cwd": "/path/to/your/project"
    }
  }
}
```

The hooks name the same Python, so they work without the venv activated.
Quit and reopen Claude Code after changing the config.

### 5. Is code-review-graph project-scoped or user-scoped?

Both. The pieces are scoped differently:

| Piece | Scope | Where |
|---|---|---|
| Python package | User | Installed once with `pip`, `pipx` or `uvx` |
| Graph database | Project | `.code-review-graph/graph.db` in each repository (or `--data-dir` / `CRG_DATA_DIR`) |
| Install record | Project | `.code-review-graph/install-manifest.json`, the files `install` wrote in the repository |
| MCP server config | Project or user, by platform | Project files such as `.mcp.json`, `.cursor/mcp.json` or `.vscode/mcp.json`; user files for Codex, Windsurf, Zed, Continue, Antigravity, Qwen Code, GitHub Copilot CLI, Hermes Agent, DeepSeek Harness and AtomCode. Most entries carry `cwd=<project>`; OpenCode and MiMo Code pass `--repo`; Hermes Agent, DeepSeek Harness and AtomCode pin no repo |
| Multi-repo registry | User | `~/.code-review-graph/registry.json` (or under `$CRG_HOME`) |

Install the package once, then run
`code-review-graph install && code-review-graph build` in each project.

### 6. Zed native agent cannot see MCP in an SSH project

**Symptom.** You ran `install --platform zed` and `build` on a remote host,
then restarted Zed locally, but its native agent does not list code-review-graph.

**Cause.** `install --platform zed` writes `context_servers` into the
user-level settings on the machine running the command:
`~/Library/Application Support/Zed/settings.json` on macOS or
`~/.config/zed/settings.json` on Linux. Settings written on the remote host
are not read by your local Zed instance. In the affected Zed SSH setup, MCP
servers are launched locally by Zed, not on the SSH host. The generated entry
also records the checkout path as `cwd`; a remote path is not a local checkout.
An external agent running remotely can read its own remote configuration,
which explains why it may work while Zed's native agent does not.

**Fix.** Install code-review-graph on the machine running Zed and clone the
project there. In that local checkout, run:

```bash
cd /path/to/local/checkout
code-review-graph install --platform zed
code-review-graph build
```

Restart Zed and open that local project. The server's command and `cwd` must
both be usable locally. This graph describes the local checkout, not remote-only
edits; keep the checkout in sync yourself and run `code-review-graph update`
there after changes.

See [#828](https://github.com/tirth8205/code-review-graph/issues/828) for the
reported setup and workaround. Remote MCP behaviour depends on your Zed version;
track upstream support in
[zed#39213](https://github.com/zed-industries/zed/issues/39213) and
[zed#47671](https://github.com/zed-industries/zed/issues/47671).

### 7. `Hooks use a matcher + hooks array` error in `.claude/settings.json`

**Symptom.** Claude Code reports `Hooks use a matcher + hooks array` for
`.claude/settings.json`.

**Cause.** Releases before v2.2.3 wrote an invalid hook schema: flat
`{matcher, command, timeout}` entries, timeouts in milliseconds, and a
`PreCommit` event that Claude Code does not have. v2.2.3 (PR #208) rewrote the
generator.

**Fix.**

```bash
pip install --upgrade code-review-graph
cd /path/to/your/project
code-review-graph install
```

`install` merges its entries into the existing `hooks` block and does not
delete entries it did not write. If the old flat entries are still there,
remove them from `.claude/settings.json` by hand (`install` writes a backup to
`.claude/settings.json.bak` first, and a later `install` keeps that first
backup), then run `install` again. `uninstall` removes a backup that holds
only code-review-graph settings.

Comments and trailing commas in the file are fine; they are kept. If the file
cannot be merged (it is not valid JSON, a `/*` comment never closes, or `hooks`
has the wrong shape), `install` leaves it byte for byte as it was and prints
`... left unchanged to avoid data loss. Please add the hooks manually.` Fix the
file and run `install` again. The same holds for `.qoder/settings.json`,
`.codebuddy/settings.json`, `.gemini/settings.json`, `~/.codex/hooks.json` and
`~/.cursor/hooks.json`. `install --dry-run` shows each change as a diff and
writes nothing.

### 8. `pip` or `pipx` cannot download `hatchling` (or `Errno 9` / `Bad file descriptor` to PyPI)

**Symptom.** Installing from a source tree, for example `pipx install .`, fails
with `Could not find a version that satisfies the requirement hatchling` after
connection warnings.

**Cause.** A source install needs build tools from PyPI, and the Python in that
terminal cannot open an HTTPS connection to `pypi.org`. This is seen most often
in an editor's built-in terminal, and sometimes with a VPN, firewall or proxy.

**Fix.** Pick one:

1. Run the same command from a terminal outside the editor, such as
   Terminal.app.
2. Install from a checkout with [uv](https://docs.astral.sh/uv/), which
   downloads in a different way:

   ```bash
   cd /path/to/code-review-graph
   uv tool install . --force
   ```

3. For development in a clone, use `uv sync` and `uv run code-review-graph ...`.

To check the network, run `python3 scripts/diagnose_pypi_connectivity.py` in a
clone. If it prints `FAILED`, the problem is the network, not the package.

### 9. Windows: `Invalid JSON: EOF while parsing` or `MCP error -32000: Connection closed`

**Symptom.** On Windows, Claude Code shows one of these errors for the
code-review-graph server.

**Cause.** The config starts the server through a `cmd /c` wrapper, which
breaks the connection.

**Fix.** Do not use `cmd /c`. Point `~/.claude.json` at the `.exe` itself and
set UTF-8 in the config:

```json
"code-review-graph": {
  "command": "C:\\path\\to\\your\\venv\\Scripts\\code-review-graph.exe",
  "args": ["serve", "--repo", "C:\\path\\to\\your\\project"],
  "env": { "PYTHONUTF8": "1" }
}
```

---

## How the hooks work

The Claude Code config `install` writes uses two events: `PostToolUse` (runs
`code-review-graph hook-update` after Edit/Write) and `SessionStart`
(runs `code-review-graph status`). Pre-commit checks live in a git hook, not in
Claude Code settings. `install --steering` adds a third, opt-in event,
`PreToolUse`, that runs `code-review-graph enrich` before each search and read;
`install --no-steering` removes it. `--help` does not list `hook-update`,
`hook-status`, `hook-sync` or `enrich`, because only hooks call them, but they
still run.

Each hook runs the copy of code-review-graph that ran `install`, by the full
path of its Python (or `uvx` when `install` ran from `uvx` or a `uv tool`
install). When that copy is gone, as on a teammate's machine, it runs
`code-review-graph` from `PATH`, and does nothing when there is none.

`hook-update` updates the graph of the repository that holds the edited file,
not the one the session started in, so it works from a folder of sibling
repos, an outer repo with nested ones, or a main checkout that edits a linked
worktree. It updates that repository only if it already has a graph, or if it
is the repository the session started in (which is built on first edit, as
before). The Codex hook runs `hook-update --existing-only`, which builds no
new graph, since Codex builds one only when you ask. An edit anywhere else on
disk changes no graph. A submodule with no graph of its own passes the edit to
its superproject. Under `CRG_DATA_DIR` every repository points at the same
database, so it counts only as the graph of the repository it was built for.

### The git pre-commit hook

`install` writes a `pre-commit` hook to the directory reported by
`git rev-parse --git-path hooks`: usually `.git/hooks`, but `core.hooksPath`
(for example `.husky`) and submodules are covered too. It runs
`hook-sync --max-wait 5` and then `detect-changes --brief`, so a commit shows
only the risk summary. `hook-sync` starts the graph update in the background
(see below) and waits 5 seconds at most for it. A quick update is in the
summary. A slow one goes on after the commit, and so does one that must wait
for another update to finish. The summary then reads the graph as it is, and
the hook says so. The hook never waits for another update of the graph. An
existing shell hook is appended to, not overwritten. A hook in another
language, such as Python or Node, is left unchanged with a warning, so call the
two commands below from it yourself. If husky or pre-commit manages
your hooks, you can add the two commands there instead:

```sh
code-review-graph hook-sync --max-wait 5
code-review-graph detect-changes --brief
```

`install` also appends `post-checkout`, `post-merge` and `post-rewrite` hooks
that run `code-review-graph hook-sync` after a branch checkout, a merge,
a rebase and `commit --amend`. With a hook manager, add that command to the
same three hooks, and run it from `post-checkout` only when its third argument
is `1`. Do the same from an
existing hook written in a language other than shell, which `install` leaves
unchanged.

`hook-sync` starts the update in the background and returns at once, so Git
does not wait for it (the pre-commit hook waits 5 seconds at most). The update:

- runs on its own, so closing the terminal does not stop it;
- runs at low priority (`nice` on Linux and macOS, below normal on Windows);
- updates flows and communities too, as `update` does;
- runs one at a time, on Windows too. Hooks that fire back to back start at
  most one more update, which waits for the first; the rest are not needed and
  stop at once;
- waits for any other update of the graph to finish. On Windows the graph has
  no such lock, so an edit hook, `watch` or an `update` you run can write at
  the same time;
- runs again when a commit lands or your files change while it runs, since an
  edit hook skips while it writes;
- stops after `CRG_HOOK_TIMEOUT` seconds when you set it. The next update
  finishes the work;
- writes one line per step to `hook-sync.log` in the graph's folder
  (`.code-review-graph/` unless you moved it). The log moves to
  `hook-sync.log.1` when it grows past 1 MB. Each warning and error takes one
  line too;
- does not run when `.code-review-graph` is a link, as a checkout could make
  it write anywhere. To keep the graph elsewhere, use `--data-dir` or
  `CRG_DATA_DIR`. A log or lock file that is a link is not used: the update
  then writes no log, or runs without that lock.

`code-review-graph doctor` warns when the last background update failed or was
stopped. To run the same update and wait for it, run
`code-review-graph hook-sync --foreground`. It exits with 75 when an update is
already waiting to run, as that one will do the work. Hooks written by older
releases ran `update --quiet` while Git waited; `doctor` says so, and running
`install` again replaces them.

The hook skips linked worktrees, so a commit there cannot silently build a
second graph for another branch. It finds the git dir with
`git rev-parse --absolute-git-dir` (Git 2.13 or newer); a `commondir` file in
that directory marks a linked worktree. It then prints this on stderr and lets
the commit continue:

```
code-review-graph: skipping automatic checks in a linked worktree; set CRG_HOOK_WORKTREES=1 to keep a graph for this worktree too.
```

Set `CRG_HOOK_WORKTREES=1` to run the checks in a worktree. If Git cannot
report the git dir or the worktree root, the hook also skips the checks and the
commit proceeds.

Re-running `install` upgrades the exact hook block written by older releases.
A block you have edited is left alone; update it by hand.

## `install` did not set up my tool

**Symptom.** `install` prints `Not found here, so not set up: ...`, and the
tool you use is in the list, or `install` says `No platforms detected.`

**Cause.** With no `--platform` (the same as `--platform all`), `install`
writes MCP entries, skills, hooks and instruction files only for the tools it
finds on this machine, for example by the tool's program on `PATH` or its
config folder in your home folder. A tool installed somewhere it does not look
is not found.

**Fix.** Name it:

```bash
code-review-graph install --platform claude-code   # or cursor, codex, zed, ...
```

`--platform NAME` sets that tool up whether it is found or not. The names are
in [USAGE.md](USAGE.md#supported-platforms).

## The review lists `.mcp.json`, `CLAUDE.md` or other files `install` wrote

**Symptom.** `detect-changes`, or your assistant's first review, lists
`.mcp.json`, `.claude/settings.json`, `CLAUDE.md` or hook scripts as your
changes.

**Cause.** `install` records the files it writes in
`.code-review-graph/install-manifest.json`, and `build` and every review leave
those out while Git does not track them. Files an older release wrote, or
files added to the repository by hand, are not on that record, so they count
as new files.

**Fix.** Commit the files you want to keep, so they are no longer new, or
ignore them: `install --gitignore` adds the files that run creates to
`.gitignore`, or add them yourself. Running `install` again puts the files it
rewrites on the record.

## `get_minimal_context_tool` says `stale_graph`

**Symptom.** `get_minimal_context_tool` answers `status: "not_ready"` with
`reason: "stale_graph"`, while other tools answer.

**Cause.** The graph was built at another commit, and a file that changed
since then has different content in the graph, or more than 200 files changed,
where an update is quicker than a check. A graph the pre-commit hook updated
just before a commit counts as current, so this means commits came in without
the hook: a pull with no hooks installed, a commit made with `--no-verify`, or
a linked worktree.

**Fix.** Run `code-review-graph update`, or ask your assistant to call
`build_or_update_graph_tool`.

## `Error: base 'X' is not a known revision`

**Symptom.** `detect-changes --base X` stops with:

```
Error: base 'main' is not a known revision. Check it with `git branch -a`, or run `git fetch origin <branch>` in a shallow clone.
```

The MCP review tools answer `status: "error"` with the same words.

**Cause.** Git does not know the name. It is mistyped, it is a remote branch
named without its remote (`main` where only `origin/main` exists), or the clone
is shallow and never fetched it, as in many CI jobs. Up to 2.4.0 this reviewed
the working tree and exited 0, so a CI gate could pass a pull request nobody
reviewed.

**Fix.** Check the name with `git branch -a`. In a shallow clone, run
`git fetch origin main` (or the branch you need), then try again with
`--base origin/main`.

With no `--base`, the review uses `HEAD~1`. A repository with one commit, or
none, has no `HEAD~1`; that is not an error. It prints a note on stderr and
reviews uncommitted and new files:

```
Note: this repository has one commit; reviewing uncommitted and new files instead.
```

With no commits at all, the note says `this repository has no commits yet`.

A shallow clone, as many CI jobs make, has no `HEAD~1` either. The note then
says so, and `git fetch --deepen=1` brings the last commit back:

```
Note: HEAD~1 is not in this shallow clone; reviewing uncommitted and new files instead. Run `git fetch --deepen=1` to review the last commit.
```

## Database lock errors

The graph is SQLite in WAL mode. If you see `database is locked`:

- Run one `build`, `update` or `watch` at a time per repository.
- Retry; the lock is usually another process that has just finished.
- If the files are corrupt, stop every process that uses the graph, delete
  `.code-review-graph/graph.db`, `graph.db-wal` and `graph.db-shm`, and run
  `code-review-graph build`.

## `Skipped: Another code-review-graph write is already running for this repository`

`build`, `update` and `postprocess` take a per-repository lock before touching
the graph, so a second invocation does not repeat work the first is already
doing. That is expected when a commit hook, an editor save hook and an agent
tool hook all fire at once: one run writes, the others report the overlap and
exit `75` (`EX_TEMPFAIL`).

- `forget` and `embed` take the same lock and exit `75` the same way, but nothing
  else does their work, so the message says so: run them again, or pass `--wait`.
  `forget --dry-run` writes nothing and takes no lock. It reads the graph
  read-only, so a graph from an older release needs an `update` first.
- `watch` takes the lock for each write and lets go between them, so a running
  watcher does not stop a build. If another writer holds the lock, the watcher
  keeps its changes and tries again a second later, and it can still be stopped
  while it waits. A `build` or `update` that lands in one of those writes exits
  `75` as usual.

- The message names the PID that owns the write, so a live holder is
  distinguishable from a leftover lock file. The lock is
  `<data dir>/write.lock` (by default `.code-review-graph/write.lock`), and the
  kernel releases it when the holder dies, including on `SIGKILL` — a killed
  build never blocks the next one.
- Exit `75` rather than `0` on purpose: an overlap is not success, but it is
  not the failure a `1` would report either, so a hook can tell the two apart
  without matching strings.
- Pass `--wait` to block until the in-flight write finishes and then run
  anyway. Use it for a command you are starting by hand; hooks should keep the
  default, where skipping is free because of the note below.
- A skipped `build`, `update` or watch write leaves a note in the data
  directory: `pending-update.<pid>.<random>.json`. It names the changed files,
  or asks for a rescan. Before the running write lets go of the lock, it runs
  one more update for all the notes at once, so an edit saved during a write
  still reaches the graph. `postprocess`, `embed` and `forget` run that update
  once they finish. The message then says `left a note`.
- After three extra passes the write starts one `update` in the background
  for the rest. Only when an extra pass fails does `update` print `Warning:
  some changes made during the run are left for the next update`. Run
  `code-review-graph update` to add them now.
- A note is deleted only after its update finished, so a write that is killed
  leaves its notes, and the next update reads them. A note that cannot be read,
  is older than an hour or is dated in the future is treated as a rescan. Past 100 notes, the next
  one asks for a rescan and replaces them all. Deleting a note by hand is safe:
  the next update still checks every file the graph holds and asks Git for new
  ones.
- Two different repositories never block each other, and a graph stored
  outside the working tree (`CRG_DATA_DIR`, `--data-dir`) keeps its lock with
  it.
- External writers that do not acquire this lock themselves can use
  `flock -n .code-review-graph/write.lock external-writer` to exclude CRG
  builds while they work. Invoke `code-review-graph build`, `update`,
  `postprocess`, `forget` and `embed` directly. Wrapping those commands in
  `flock` makes them contend with the wrapper's lock and exit `75`; adding
  `--wait` deadlocks.
- A filesystem that does not support `flock` is not reported as another writer.
  The run logs a warning and goes ahead without the lock, so overlapping runs
  are not skipped there.
- A `write.lock` that is a link, or has a second name, is not opened, so a
  repository cannot make a build empty another file. The run logs a warning
  and puts a plain `write.lock` in its place, so the lock still works. The
  file the link pointed to is left as it was.

## Large repositories

- The first `build` parses every file. Later `update` runs parse only changed
  files, and their dependents when the edit is one they can see. An edit inside
  a function is not, in Python, JavaScript, TypeScript, Go and Rust.
- Files go to the parse workers in chunks of up to 20, with at most two chunks
  waiting per worker, so memory stays flat however big the repository is.
  Releases before 2.4.0.1 sent every file at once and could run out of memory
  on a very large repository (#1232); upgrade if a build is killed.
- `CRG_PARSE_WORKERS` sets how many workers parse at once (default: the number
  of CPUs, at most 8).
- The check that tells Ansible YAML from other YAML reads only the first 64 KiB
  of a file, so a large or odd YAML file no longer stalls a build.
- Only files git tracks, plus new files it does not ignore, are indexed, so
  anything in `.gitignore` is already skipped.
- Exclude generated code and vendored dependencies in `.code-review-graphignore`:

  ```
  generated/**
  vendor/**
  third_party/
  ```

  A directory name without a slash matches at any depth; a leading slash
  anchors the pattern to the repository root.
- `build` and `update` name up to five files that took half a second or more
  to parse, or are 512 KB or more, with the line that skips each one. Copy a
  line into `.code-review-graphignore` as it is: a name with `*`, `?`, `[` or
  a leading `#` is written so it still means only that file.

  ```
  Slow or large files. To skip one, add its line to .code-review-graphignore:
     2.41 s    1.3 MB  web/static/bundle.min.js
  ```

## Missing nodes after build

- Check the file's language is supported (see [FEATURES.md](FEATURES.md)) or
  added through `languages.toml` (see [CUSTOM_LANGUAGES.md](CUSTOM_LANGUAGES.md)).
  `build` says how many source files have no parser, by extension, for
  example `No parser for 12 of 240 source files (5%), so the graph leaves them
  out: .groovy 9, .pyi 3.`
- Check git does not ignore the file, and it is not matched by
  `.code-review-graphignore` or the nested build-output detection described
  below.
- Files in a symlinked folder are skipped unless you pass `--follow-symlinks`
  to `build`, `update` or `watch`, or set `CRG_FOLLOW_SYMLINKS=1`.
- Some data files keep only their file node: YAML and JSON translation files,
  JSON test files, JSON under folders such as `docs`, `examples`, `samples`,
  `demo` or `data`, JSON files over 256 KB, and HTML pages over 2 MB.
- Files `install` wrote, listed in `.code-review-graph/install-manifest.json`,
  are left out until Git tracks them. Commit one and the next `update` adds it.
- A build that finds no files at all prints
  `Warning: no source files found under <root>. Is this the project root?`
  on stderr. Run it from the project root, or pass `--repo`.
- Look for a parse warning (next entry) after `update`.
- `Skipping unavailable tree-sitter parser for <language>` means that the run
  parsed no file of that language. A build leaves them out; an update and
  `watch` keep what the graph holds for them. If it says the parser `did not
  load within 20 seconds` (or the limit you set), the machine was probably
  busy: run `build` again, or set `CRG_PARSER_LOAD_TIMEOUT_SECONDS` to a longer
  limit.
- After upgrading to 2.4.0, run `code-review-graph build` once. `update` parses
  only changed files, so files of the new types (HTML, XSLT, Liquid, JSON,
  plain YAML, `.cjs` and `.kts`) that have not changed since reach the graph
  only on a full build.
- After upgrading to 2.4.0.1, run `code-review-graph build` once too, for the
  fixes to Go, Python, PHP, JavaScript and TypeScript calls, Helm templates and
  notebooks. C# files, and Java files that mention `record`, are parsed again
  by themselves on the next `update`. See the CHANGELOG's
  [upgrade notes](../CHANGELOG.md#upgrade-notes).
- Run `code-review-graph build`, or the MCP tool `build_or_update_graph_tool`
  with `full_rebuild=True`, to re-parse everything.

## `Warning: N file(s) failed to parse and were not updated`

`update` prints this on stderr when a file could not be parsed. The file keeps
the rows from its last successful parse, and the rest of the update is still
recorded as current, so one bad file does not hold the graph back. `build`
prints `Errors: N` for the same case. Fix or ignore the file, then run `update`
again.

## `Parser: OUTDATED`, `Parser: UNKNOWN` or `Parser: NEWER`

**Symptom.** `status` or `doctor` says the parser changed since the graph was
built, that the graph does not record which parser built it, or that a newer
copy built it.

**Cause.** A full build records which parser built the graph: a parser epoch,
the tree-sitter-language-pack version and the code-review-graph version. A
release that changes what the parser stores raises the epoch, and a new
tree-sitter-language-pack can change it too. Rows parsed before the change can
then differ from rows parsed after it. A new code-review-graph version alone
is never a cause.

**Fix.**

- `OUTDATED` and the message says the next update re-parses every file: run
  `code-review-graph update`, or wait for the git hook to run it. It happens
  once. Editor hooks run `update --skip-flows`, which leaves it, as flows and
  communities must be rebuilt after it. `watch` leaves it too.
- `OUTDATED` and the message names `build`: parsing every file again would take
  longer than `update` does by itself (`CRG_REPARSE_MAX_SECONDS`, default 15
  seconds, so a commit hook does not wait long), or `forget` dropped files
  that a full build would bring back. Run `code-review-graph build` once. Set
  the variable higher to let `update` do it.
- `UNKNOWN`: an older release built the graph, or built or updated it
  since. `update` keeps working and leaves it; run `code-review-graph build`
  once to record the parser.
- `NEWER`: another copy, newer than this one, built the graph. This copy does
  not parse everything again, or the two copies would take turns doing so on
  every update. Upgrade this copy (`doctor` shows which copies you have), or
  run `build` to parse every file with this one.
- `N file(s) hold rows another copy's parser wrote`: another copy, with
  another parser, updated them. The next `update` by this copy parses them
  again.
- `N file(s) failed to parse with this parser and keep older rows`: fix or
  ignore them. Each is parsed again when it changes, and leaves the list once
  it parses.

## Empty or incomplete graph (poisoned `graph.db`)

**Symptom.** `status` shows far fewer files than the repository has, or zero
nodes.

**Cause.** Older releases created an empty `graph.db` when `status`,
`detect-changes`, `visualize`, `wiki` or `watch` ran before the first `build`.
`update` then re-parsed only changed files, so the graph stayed incomplete.

Current behaviour:

- `status`, `detect-changes`, `visualize`, `wiki`, `watch`, `forget` and
  `dead-code` do not create a database. Without one they exit with:

  ```
  No graph found at <path>. Run `code-review-graph build` first.
  ```

- `update` on a missing or zero-node graph runs a full build and prints
  `Full rebuild (no usable incremental base): ...`.

**Fix.** Run `code-review-graph build`. It always re-parses the whole tree;
there is no `--force` flag. After that, `update`, hooks and `watch` stay
incremental.

## Unusable `graph.db` (corrupt, foreign, or from a newer release)

Every command that opens the graph reports an unusable database in one line
and exits 1, instead of raising a SQLite traceback:

```
Error: the graph database at <path> is unreadable (file is not a database). Run `code-review-graph build` to rebuild it from scratch.
Error: the graph database is damaged (database disk image is malformed). Run `code-review-graph build` to rebuild it from scratch.
Error: <path> is a SQLite database but not a code-review-graph graph (it holds invoices). Point --data-dir somewhere else, or delete the file and run `code-review-graph build`.
Error: the graph database at <path> was written by a newer code-review-graph (schema v99; this build understands v15). This is code-review-graph <version> at <dir>. Upgrade this copy, or delete the file and run `code-review-graph build`. Your MCP entry and hooks may run a different copy: `code-review-graph doctor` lists each one and its version.
Error: the graph at <path> was built for a different repository root: none of its 12 file(s), such as /other/repo/lib.py, are under /this/repo. Run `code-review-graph build` here, or point --repo at the root it was built for.
```

The third one usually means two copies are installed and an older one met
the graph a newer one wrote; see entry 3 at the top, and run
`code-review-graph doctor`. The last one is the case that used to be silent: a `graph.db` copied between
checkouts, or a CI cache restored into the wrong repository, answered every
question with the other repository's symbols and paths.

**Fix.** Run `code-review-graph build`. For the first case (an unreadable
file, including a valid SQLite file whose tables are the wrong shape) `build`
discards the unusable database and its `-wal`/`-shm` sidecars itself, and
logs one warning saying so; this is what lets the GitHub Action recover from
a restored cache without anyone clearing it by hand. A file can also open
and be damaged further in, because SQLite reads a page only when it needs it;
that is the second line. `build` then discards it and starts over once, and
`update` and every other command only report it and leave the file alone. If
`build` meets damage again after starting over, it names the file: stop every
process that uses it, delete it, and run `build` again. The others are never
discarded for you, because deleting somebody else's SQLite file, or a graph
this build is merely too old to read, is not a recovery: delete the file
yourself, or point `--repo` / `--data-dir` at the pair that belongs together.

A database another process is writing is not in this list at all. Contention
is reported as contention (see *Database lock errors* above) and never
discarded: the graph is healthy and the answer is to try again.

The VS Code extension makes its own check. Extension 0.3.0 and older show
`Database was created with a newer version (schema v15). Update the extension.`
once the CLI has moved the graph to schema v15. Install extension 0.4.0 or
later.

## Unwritable data directory

```
Error: cannot open the graph database for writing at <path> (attempt to write a readonly database). Check the permissions on <dir>, or set CRG_DATA_DIR to a writable directory.
```

**Fix.** Make `.code-review-graph/` writable by the user running the command,
or set `CRG_DATA_DIR` to a directory that is.

## The data folder is a link, or Git tracks files in it

```
Error: <repo>/.code-review-graph is a link, so code-review-graph will not use it. ...
Error: Git tracks files in <repo>/.code-review-graph (.code-review-graph/write.lock), so they came with the checkout ...
Error: <path>/graph.db is a link, so code-review-graph will not use it. ...
Error: <repo>/.code-review-graph was replaced while code-review-graph was using it, ...
```

A link there would make code-review-graph write to the file it points at,
which could be any file you own. A repository can bring such a link with it.
The last line comes from `watch` when a checkout swaps the folder while it
runs; it stops rather than write there.

**Fix.** Delete the link, or remove the tracked files with `git rm` (only
`languages.toml` belongs in Git there), and run the command again. To keep
the graph somewhere else, set `CRG_DATA_DIR` or use `--data-dir`; that folder
may be a link, but the files in it may not.

## `detect-changes` cannot read the diff

`detect-changes` never reports a clean tree it could not look at. When git is
missing or too slow, it says so and exits 1:

```
Error: could not determine the changes: git could not be run ([Errno 2] No such file or directory: 'git'). Install git and make sure it is on PATH.
Error: could not determine the changes: git timed out after 30s. Raise CRG_GIT_TIMEOUT, or re-run when the repository is not busy.
```

`No changes detected.` with exit 0 means exactly one thing: the diff was read
and it was empty. A CI review gate can rely on that distinction. A `--base` Git
does not know also exits 1; see *`Error: base 'X' is not a known revision`*
above. `build` and
`update` are unaffected — they re-parse the working tree and reconcile by
content hash, so they still succeed without git. Outside a Git repository,
`update` with no `--repo` updates the current folder when it holds a
`.code-review-graph` graph, and stops with an error otherwise.

Every git command code-review-graph runs turns off the repository settings
that would start other programs, such as `core.fsmonitor`, `diff.external` and
the hooks, and stops Git from fetching while a tool runs. So in a partial
clone, a diff that needs a missing object fails until you fetch it, for
example with `git backfill`. A review base that starts with `-` is refused,
and so is a `repo_root` that Git could read as a bare repository.

If only the line-level diff is unreadable while the changed-file list is not,
the analysis degrades to whole-file scoring and says so rather than failing:

```
  - Warning: line-level diff unavailable, whole files scored (...)
```

## Invalid numeric environment variable

A `CRG_*` setting that is not a number no longer aborts the process. The
documented default is used and the variable is named once:

```
WARNING: Ignoring invalid CRG_MAX_IMPACT_NODES='' (not a number); using the default 500.
```

## Legacy `.code-review-graph.db` at the repository root

Very old releases stored the database as `.code-review-graph.db` in the
repository root. Every command that opens the graph at its default location,
including `forget` and `dead-code`, moves it to `.code-review-graph/graph.db`
on first use. Nothing else is needed.

## Graph seems stale

- With hooks installed, `hook-update` updates the edited file's repository
  after each Edit/Write (see *How the hooks work* for which repositories it
  touches), and the git hooks update it in the background before each commit
  and after a branch switch, a merge, a rebase and an amend (not in linked
  worktrees). A background update can take a moment to finish; see
  `.code-review-graph/hook-sync.log` for what it did.
- `code-review-graph doctor` says whether the graph was built at HEAD, whether
  the last build finished, and which hooks are installed.
- Run `code-review-graph update`, or ask the assistant to call
  `build_or_update_graph_tool`, to catch up.
- Check `.claude/settings.json` still has the hooks; `code-review-graph install`
  rewrites them. A hook whose copy is gone falls back to `code-review-graph` on
  `PATH`, and does nothing when there is none; `doctor` warns about that.

## Watcher is running but the graph stopped updating

`crg-daemon status` has a `Watcher` column next to the process `Status`, plus
the age of the last event each watcher processed:

```
  Alias     Status    Watcher   PID       Event   Path
  backend   alive     stalled   48213     3d      /work/backend
```

- `ok`: the filesystem observer is running and publishing a heartbeat.
- `stalled`: the process is up but its observer threads are not, so nothing is
  indexed. Check `crg-daemon logs --repo ALIAS`, then `crg-daemon restart`.
- `partial`: the watcher has reduced coverage. Its health file's `failed_paths`
  lists directories the OS refused to watch. If that list is empty, the watcher
  ran out of watch slots and fell back to one recursive watch: still complete,
  but ignored trees are watched again. Raise `CRG_MAX_WATCH_SCHEDULES` to get
  the filtering back.
- `unknown`: the watcher has not published health yet (it just started, or it
  predates this feature).
- `dead`: the process exited. The daemon restarts it with exponential backoff,
  so a repository that cannot start does not repeat a full initial build every
  30 seconds.

A watcher whose observer dies logs an error and exits non-zero so the daemon
restarts it. Deleting a watched directory, or deleting and recreating one, is
ordinary work, not a dead watcher.

Watch mode registers OS watches only for directories that survive the ignore
patterns, so `node_modules/`, `.git/` and build output generate no events.
Optional settings:

- `CRG_MAX_WATCH_SCHEDULES` (default 24): cap on separate watches; a repository
  needing more falls back to one recursive watch on the root.
- `CRG_WATCH_PLAN_DEPTH` (default 3): how deep the planner may split.
- `CRG_WATCH_SPLIT_MIN_DIRS` (default 4): smallest ignored tree worth its own
  watch.
- `CRG_RESTART_BACKOFF` (default 30s), `CRG_RESTART_BACKOFF_MAX` (default 900s),
  `CRG_RESTART_HEALTHY_AFTER` (default 600s): daemon restart backoff.

## `Identity migration pending for ignored file`

Older builds recorded a C++ file that failed to parse as pending an identity
migration. If you then added the file to `.code-review-graphignore`, every
`update` reported this error and `watch` refused to start until a full rebuild.
Current releases drop the pending entry when the file has no rows in the graph.
If you still see the message, upgrade, or run `code-review-graph build` once.

## A directory disappeared from the graph

Nested `target/`, `build/`, `.next/` and `.nuxt/` directories are treated as
build output when a sibling manifest says so (`pom.xml`, `Cargo.toml`,
`build.sbt`, `build.gradle`, `build.gradle.kts`, `settings.gradle`,
`settings.gradle.kts`, `next.config.*`, `nuxt.config.*`). A nested `vendor/`
is treated as dependencies when a sibling `composer.json`, `go.mod`, `go.work`,
`Gemfile`, `Rakefile`, `Cargo.toml` or `*.gemspec` says so. With one of those
files at the repository root, every `vendor/` folder is skipped; otherwise a
folder named `vendor` stays in the graph unless a sibling file marks it. Add
`vendor/` to `.code-review-graphignore` to leave it out anyway. Each build logs
what it excluded:

```
Excluding 2 nested build-output directories (a sibling manifest marks them as
build output; keep one with '!<path>' in .code-review-graphignore):
moduleA/target, moduleB/target
```

If one of those is source, keep it with a `!` line in `.code-review-graphignore`:

```
!moduleA/target
```

`!` lines only opt a path out of this automatic detection; they do not negate
your explicit ignore patterns. `CRG_NESTED_OUTPUT_SCAN=0` turns the detection
off for the whole repository.

## Embeddings not working

- Install the local provider: `pip install "code-review-graph[embeddings]"`.
- Run `code-review-graph embed`, or the `embed_graph_tool` MCP tool.
- The first local run downloads the `all-MiniLM-L6-v2` model.
- MCP tool calls use only the local model `CRG_EMBEDDING_MODEL` sets.
  `semantic_search_nodes_tool` ignores another `model` with a warning, and
  `embed_graph_tool`, `build_or_update_graph_tool` and `run_postprocess_tool`
  return an error. Set `CRG_EMBEDDING_MODEL` in the MCP server's `env`, or use
  the CLI, whose `--model` takes any model.
- A bare model name is refused when a folder in the working directory has that
  name, as written or as `sentence-transformers/<name>`. To load that folder,
  write it as a path, such as `./name`.
- `--embedding-provider` on `build`, `update`, `postprocess` and `watch` only
  refreshes vectors that already exist. On a graph with none yet it warns
  `Embedding refresh skipped: this graph has no embeddings yet.` and embeds
  nothing; run `code-review-graph embed` once with the same provider and model.
- Cloud providers (`--provider openai|google|minimax|voyage`) read their key
  from `CRG_OPENAI_API_KEY`, `GOOGLE_API_KEY`, `MINIMAX_API_KEY` or
  `VOYAGE_API_KEY`. The OpenAI-compatible provider also needs
  `CRG_OPENAI_BASE_URL` and `CRG_OPENAI_MODEL` (or `--model`), and is used by
  itself when the key and base URL are set and no provider is named. Each
  prints an egress warning until `CRG_ACCEPT_CLOUD_EMBEDDINGS=1` is set; a
  localhost base URL gives none.

## MCP server won't start

- Run `code-review-graph doctor`. It reads each MCP entry in the repository and
  says which copy and version it runs. It fails on an entry or hook that starts
  the package with `-m` but no `-P`, as releases before 2.4.0.1 wrote; run
  `code-review-graph install` again to rewrite it.
- Run the command from your MCP config by hand, for example
  `/path/to/.venv/bin/python -P -m code_review_graph serve` or
  `uvx code-review-graph serve`, and read the error.
- `install` writes the copy that ran it: `poetry run code-review-graph serve`
  or `uv run code-review-graph serve` inside a Poetry or uv project,
  `uvx code-review-graph serve` only when `install` itself ran from `uvx` or a
  `uv tool` install, and otherwise `<python> -P -m code_review_graph serve` with
  the full path of the Python that ran it. If that Python is gone (a deleted
  venv, say), or the launcher is missing, re-run `code-review-graph install`
  from the environment you want to use, or install the launcher
  (`pip install uv` or `brew install uv`).
- An error that the graph was "written by a newer code-review-graph" means the
  entry runs an older copy; see entry 3 at the top.
- You can edit the entry yourself, for example
  `uv run --project /path/to/checkout code-review-graph serve` when the server
  lives outside the project you are editing. A later `install` leaves a
  hand-edited entry exactly as you wrote it and says so; it only replaces
  entries whose command line it recognises as one it wrote itself. The same
  holds for hooks: a hook command you wrote is never rewritten or removed.

## `serve --http` refuses a `--host` that is not localhost

**Symptom.** `serve --http --host 0.0.0.0` (for example in a container) stops
with:

```
--host '0.0.0.0' is not localhost, so anyone who can reach it could run every tool; add --allow-remote to do this on purpose
```

**Cause.** From 2.4.0.1 the HTTP server listens beyond localhost only when you
ask for it, because it has no login.

**Fix.** Add `--allow-remote`. Clients must then connect by IP address, by
`localhost` or by the `--host` name. To connect by another name, such as a
Compose service name, add `--allow-host NAME` once for each name:

```bash
code-review-graph serve --http --host 0.0.0.0 --allow-remote --allow-host crg
```

## A tool call refuses `repo_root`

**Symptom.** A tool answers `status: "error"` with `repo_root is your home
folder`, `holds your home folder`, `is the top of the file system` or `is
code-review-graph's own state folder`.

**Cause.** A tool call may not use your home folder, a folder above it, the top
of the file system or code-review-graph's state folder (`~/.code-review-graph`,
or `$CRG_HOME`) as `repo_root`, even when it holds `.git`, as a dotfiles
repository does. Another spelling of the same folder, such as other letter case
or a macOS firmlink, is refused too. So is a folder Git would read as a bare
repository.

**Fix.** Pass the project's own folder as `repo_root`. To serve one of these
folders on purpose, name it yourself: start the server with `serve --repo PATH`,
or set `CRG_REPO_ROOT`.

## `visualize --serve` refuses the page through a tunnel or proxy

**Symptom.** `visualize --serve` works on `localhost`, but a tunnel, a proxy or
a forwarded name gets `403`.

**Cause.** The server answers only requests whose `Host` is `localhost`,
`127.0.0.1` or `[::1]` (any port, so a forwarded port still works), and it
refuses requests made by other web pages. A tunnel or proxy that passes on its
own host name is refused.

**Fix.** Make the tunnel or proxy send `Host: localhost`, or open
`.code-review-graph/graph.html` as a file instead.

## Windows / WSL

- Upgrade to v2.3.6 or later if `daemon status` crashes with WinError 87 (#511)
  or CLI `detect-changes` maps 0 functions on Windows (#528).
- Use forward slashes in paths when passing `repo_root` to MCP tools.
- In WSL, install `uv` inside WSL, not the Windows build:
  `curl -LsSf https://astral.sh/uv/install.sh | sh`. If `uv` is not found
  afterwards, add the directory the installer reports to your `PATH`.
- File watching (`code-review-graph watch`) may lag on WSL1; use WSL2.
- On native Windows, long paths may need enabling:
  `git config --system core.longpaths true`.

## Community detection requires igraph

- A build without igraph logs this tip:

  ```
  Tip: pip install "code-review-graph[communities]" for finer communities (grouping by file for now).
  ```
- Install with `pip install "code-review-graph[communities]"`.
- Without igraph, community detection falls back to file-based grouping, which
  is coarser.

## Optional dependency groups

If a tool returns an ImportError, install the relevant group:

- `pip install "code-review-graph[embeddings]"`: local semantic search
  (sentence-transformers).
- `pip install "code-review-graph[google-embeddings]"`: Google Gemini embeddings.
  OpenAI-compatible, MiniMax and Voyage AI embeddings use the standard library
  HTTP client and need only their environment variables.
- `pip install "code-review-graph[communities]"`: igraph-based community
  detection.
- `pip install "code-review-graph[enrichment]"`: Python call resolution
  through Jedi. It is off until you ask for it with `build --enrich`,
  `update --enrich` or `CRG_ENABLE_ENRICHMENT=1`, because it adds about a
  second per Python file.
- `pip install "code-review-graph[eval]"`: evaluation benchmarks and
  `visualize --format svg` (matplotlib, PyYAML).
- `pip install "code-review-graph[wiki]"`: installs the `ollama` client. The
  current wiki generator is structural only and does not call it.
- `pip install "code-review-graph[all]"`: everything above.
