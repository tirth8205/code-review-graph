<h1 align="center">code-review-graph</h1>

<p align="center">
  <a href="https://trendshift.io/repositories/23329?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-23329" target="_blank" rel="noopener noreferrer">
    <img src="https://trendshift.io/api/badge/repositories/23329" alt="tirth8205%2Fcode-review-graph | Trendshift" width="250" height="55" /></a>
</p>

<p align="center">
  <strong>A local code knowledge graph that gives AI coding tools precise review context over MCP.</strong>
</p>
<p align="center">
  <a href="README.md">English</a> |
  <a href="README.zh-CN.md">简体中文</a> |
  <a href="README.ja-JP.md">日本語</a> |
  <a href="README.ko-KR.md">한국어</a> |
  <a href="README.hi-IN.md">हिन्दी</a>
</p>

<p align="center">
  <a href="https://pypi.org/project/code-review-graph/"><img src="https://img.shields.io/pypi/v/code-review-graph?style=flat-square&color=blue" alt="PyPI"></a>
  <a href="https://pepy.tech/project/code-review-graph"><img src="https://img.shields.io/pepy/dt/code-review-graph?style=flat-square" alt="Downloads"></a>
  <a href="https://github.com/tirth8205/code-review-graph/stargazers"><img src="https://img.shields.io/github/stars/tirth8205/code-review-graph?style=flat-square" alt="Stars"></a>
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square" alt="MIT Licence"></a>
  <a href="https://github.com/tirth8205/code-review-graph/actions/workflows/ci.yml"><img src="https://github.com/tirth8205/code-review-graph/actions/workflows/ci.yml/badge.svg?branch=staging" alt="CI"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-blue.svg?style=flat-square" alt="Python 3.10+"></a>
  <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-compatible-green.svg?style=flat-square" alt="MCP"></a>
  <a href="https://code-review-graph.com"><img src="https://img.shields.io/badge/website-code--review--graph.com-blue?style=flat-square" alt="Website"></a>
  <a href="https://discord.gg/3p58KXqGFN"><img src="https://img.shields.io/badge/discord-join-5865F2?style=flat-square&logo=discord&logoColor=white" alt="Discord"></a>
</p>

<p align="center">
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md">Usage</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md">Commands</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md">FAQ</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md">Troubleshooting</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FEATURES.md">What's new</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/CHANGELOG.md">Changelog</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md">GitHub Action</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md">Benchmarks</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/INDEX.md">All docs</a>
</p>

<br>

AI coding tools often read large parts of a codebase again to review one change. `code-review-graph` builds a map of the code with [Tree-sitter](https://tree-sitter.github.io/tree-sitter/), keeps it up to date as you work, and serves small, exact context over [MCP](https://modelcontextprotocol.io/), so the assistant reads only the files a change touches.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram1_before_vs_after.png" alt="The Token Problem: reading flask's whole corpus costs 143,594 tokens, a graph answer costs 2,196 (65x fewer)" width="85%" /></p>

**What it does**

- **Maps your code.** Functions, classes, imports, calls and tests become one graph.
- **Shows what a change can break.** The callers, dependents and tests it can reach, with a risk score.
- **Stays up to date.** Hooks and watch mode parse again only the files that changed.
- **Works with your AI tools.** One `install` sets up each tool it finds.
- **Stays on your machine.** One SQLite file, no cloud service; cloud embeddings are opt-in.

---

## Quick Start

Requires Python 3.10+.

```bash
uv tool install code-review-graph      # or: pipx install / pip install code-review-graph
code-review-graph install              # set up the AI coding tools found on this machine
code-review-graph build                # parse the codebase
code-review-graph detect-changes --brief  # see what your last change touches
```

Restart the editor or tool, then open the project and ask the assistant:

```
Review my changes
```

`install` sets up only the AI tools it finds: an MCP entry for each, and hooks, skills and a note in the rules file where the tool supports them. `install --dry-run` shows each change and writes nothing. The MCP entry and the hooks run the copy of code-review-graph that ran `install`, so run `install` again after you upgrade. `code-review-graph uninstall` undoes it all ([options](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#uninstall)), and `code-review-graph doctor` checks the setup and changes nothing. Details are in the [user guide](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#installation).

For Codex, `install` also adds a global skill under `$CODEX_HOME/skills/code-review-graph/` (default `~/.codex`). It uses the MCP tools first and a read-only CLI when MCP is not there. WSL and Windows each have their own `CODEX_HOME`, so install in the one that runs the task.

Upgrading from an older release? Run `install` again and `build` once; see [Upgrading](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#upgrading).

### Supported platforms

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram8_supported_platforms.png" alt="One install, every platform: detects Codex, Claude Code, CodeBuddy Code, Cursor, Windsurf, Zed, Continue, OpenCode, MiMo Code, Antigravity, Gemini CLI, Qwen Code, Qoder, Kiro, GitHub Copilot, GitHub Copilot CLI, Hermes Agent and DeepSeek Harness" width="85%" /></p>

To configure one platform, pass `--platform` with one of `codex`, `claude-code`, `cursor`, `windsurf`, `zed`, `continue`, `opencode`, `mimo`, `antigravity`, `gemini-cli`, `qwen`, `kiro`, `qoder`, `copilot`, `copilot-cli`, `codebuddy`, `hermes`, or `dsh`:

```bash
code-review-graph install --platform cursor
code-review-graph install --platform codebuddy
```

A platform named this way is set up even when `install` does not find it. Where each one keeps its config is in the [user guide](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-platforms).

---

## How It Works

Tree-sitter parses the code into a graph of nodes (functions, classes, imports) and edges (calls, inheritance, tests). When you ask for a review, the assistant asks the graph for the smallest set of files it needs to read.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram7_mcp_integration_flow.png" alt="How the assistant uses the graph: the user asks for a review, the assistant calls MCP tools, the graph returns blast radius and risk scores, the assistant reads only the affected files" width="80%" /></p>

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram2_architecture_pipeline.png" alt="Architecture pipeline: Repository to Tree-sitter parser to SQLite graph to blast radius to minimal review set" width="100%" /></p>

### Blast-radius analysis

When a file changes, the graph finds every caller, dependent and test the change can reach, and scores the risk. The assistant reads those files, not the whole project.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram3_blast_radius.png" alt="Blast radius: a change to login() propagates to callers, dependents, and tests" width="70%" /></p>

### Incremental updates

Git hooks, editor hooks and watch mode keep the graph up to date. Each update parses again only the files whose SHA-256 hash changed, and finds the files that depend on them through the graph. On django (about 3,000 files) a two-file edit takes about 2.5 seconds, most of it start-up time ([how this was measured](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md#incremental-update-latency)).

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram4_incremental_update.png" alt="Incremental update flow: a hook or watch update triggers a git diff, dependents are found through graph edges, and only files whose SHA-256 hash changed are re-parsed" width="90%" /></p>

### Languages

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram9_language_coverage.png" alt="Language coverage by category: Web, Backend, Systems, Mobile, Scripting, Shells, Domain, Config and Other, plus Jupyter and Databricks notebooks" width="90%" /></p>

Python, JavaScript and TypeScript, Go, Rust, Java, C and C++, C#, Ruby, Kotlin, Swift, PHP and many more, plus Jupyter and Databricks notebooks and files such as Terraform, Ansible, YAML, JSON and HTML. The full list, and what each one indexes, is in the [user guide](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-languages).

For a language that is not on the list, map its file extension to a bundled Tree-sitter grammar in `.code-review-graph/languages.toml`; see [Custom languages](https://github.com/tirth8205/code-review-graph/blob/main/docs/CUSTOM_LANGUAGES.md).

### GitHub Action

The same review runs in CI. The Action builds the graph on your runner, sends no code anywhere, and keeps one comment on each pull request up to date with risk scores, affected flows and test gaps. The `fail-on-risk` input turns it into a merge gate.

```yaml
# .github/workflows/code-review-graph.yml
on:
  pull_request:

permissions:
  contents: read
  pull-requests: write

jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: tirth8205/code-review-graph@v2.4.0.1
        with:
          github-token: ${{ secrets.GITHUB_TOKEN }}
```

Inputs, risk levels, caching and the setup for pull requests from forks are in the [GitHub Action guide](https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md).

---

## Benchmarks

Across 6 open-source repositories, a graph answer uses about **63x** fewer tokens than reading the whole codebase (median; 35x to 358x, and 358x is fastapi, the largest). Against an agent that greps and reads the top 3 files, the median in the last capture was **6.65x**. Blast-radius analysis scores **0.69** average F1; its recall of 1.0 is an upper bound, because the ground truth comes from the same graph.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram5_benchmark_board.png" alt="Benchmarks across 6 repositories: ~63x median per-question token reduction (358x max), 0.69 average impact F1 against graph-derived ground truth" width="85%" /></p>

| Repo | Snapshot SHA | naive_corpus_tokens | avg graph_tokens | Reduction |
|------|---|-----------------:|----------------:|----------:|
| fastapi | `22381558` | 948,793 | 2,653 | **357.6x** |
| flask | `a29f88ce` | 143,594 | 2,196 | **65.4x** |
| code-review-graph | `84bde354` | 208,821 | 3,190 | **65.5x** |
| gin | `5c00df8a` | 166,868 | 2,766 | **60.3x** |
| httpx | `b55d4635` | 142,356 | 2,661 | **53.5x** |
| express | `b4ab7d65` | 136,052 | 3,936 | **34.6x** |

Each row averages 5 sample questions, captured on 2026-08-02 at the pinned SHAs with crg 2.3.7. Reduction is `naive_corpus_tokens / avg graph_tokens`. The `code-review-graph` row is an old snapshot; the repository is much larger now.

The graph answers with a slice shaped to the question, not the whole codebase: at that snapshot, 208,821 source tokens became about 3,190 per question.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram6_monorepo_funnel.png" alt="code-review-graph at the 84bde354 snapshot: 208,821 source tokens funnel down to ~3,190 token graph responses, about 65x fewer tokens per question" width="80%" /></p>

Every number, the per-repository tables and the commands to make them again are in [Reproducing the benchmarks](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md).

### Limitations

- **Impact "recall 1.0" is circular.** The ground truth comes from the same graph edges the predictor walks, so it is an upper bound.
- **Small single-file changes.** For a tiny edit, graph context can cost more than reading the file.
- **Search ranking.** Keyword search usually finds the right result near the top, but ranking needs work.
- **Flow detection.** Entry points are found best in Python and PHP/Laravel; JavaScript and Go need work.
- **Precision vs recall.** Impact analysis flags files that might be affected, so large graphs give false positives.

---

## Usage

Once the graph is built, your assistant uses it by itself. From the shell:

```bash
code-review-graph status                          # graph size and health
code-review-graph update                          # parse only what changed
code-review-graph watch                           # update on every save
code-review-graph detect-changes --brief --base main  # review a branch
code-review-graph visualize                       # interactive HTML graph
code-review-graph serve                           # MCP server (stdio)
```

- [Every command and flag](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#cli-commands)
- [The 30 MCP tools, 5 prompts and the skills](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#all-30-tools)
- [Environment variables and embedding providers](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#environment-variables)
- [Run with Docker or Podman](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#run-with-docker-or-podman)
- [Watch several repositories with `crg-daemon`](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#multi-repo-daemon)
- [The Token Savings panel](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#context-savings)

### Optional extras

Some features need extra packages:

```bash
pip install "code-review-graph[embeddings]"          # Local vector embeddings (sentence-transformers)
pip install "code-review-graph[google-embeddings]"   # Google Gemini embeddings
pip install "code-review-graph[communities]"         # Community detection (igraph)
pip install "code-review-graph[enrichment]"          # Python call resolution with Jedi (then build --enrich)
pip install "code-review-graph[eval]"                # Evaluation benchmarks and SVG export (matplotlib)
pip install "code-review-graph[wiki]"                # ollama client (not used by the current wiki generator)
pip install "code-review-graph[all]"                 # All optional dependencies
```

---

## FAQ and troubleshooting

If something does not work, run `code-review-graph doctor` first, above all when your AI tool says the graph was "written by a newer code-review-graph". It lists every copy on PATH, the version each MCP entry and hook runs, and the state of the graph, and it changes nothing. Then see [Troubleshooting](https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md).

How it compares with LSP, RAG and grep, and when not to use it, is in the [FAQ](https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md).

## Contributing

Pull requests target `staging` (the default branch). Changes move `staging` → `testing` → `main`, and releases are tagged from `main`. No promotion is automatic: a person reviews and merges each one. See [CONTRIBUTING.md](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#branching-and-promotion).

```bash
git clone https://github.com/tirth8205/code-review-graph.git
cd code-review-graph
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

To add a built-in language, see [Adding language support](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#adding-language-support).

## Licence

MIT. See [LICENSE](https://github.com/tirth8205/code-review-graph/blob/main/LICENSE).

<p align="center">
<br>
<a href="https://code-review-graph.com">code-review-graph.com</a><br><br>
<code>pip install code-review-graph && code-review-graph install</code>
</p>
