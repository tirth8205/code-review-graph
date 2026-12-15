<h1 align="center">code-review-graph</h1>

<p align="center">
  <a href="https://trendshift.io/repositories/23329?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-23329" target="_blank" rel="noopener noreferrer">
    <img src="https://trendshift.io/api/badge/repositories/23329" alt="tirth8205%2Fcode-review-graph | Trendshift" width="250" height="55" /></a>
</p>

<p align="center">
  <strong>本地代码知识图谱，通过 MCP 为 AI 编码工具提供精准的审查上下文。</strong>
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
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md">使用说明</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md">命令</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md">常见问题</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md">故障排查</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FEATURES.md">新功能</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/CHANGELOG.md">更新日志</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md">GitHub Action</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md">基准测试</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/INDEX.md">全部文档</a>
</p>

<br>

AI 编码工具为了审查一次改动，常常要重新读取代码库的大部分内容。`code-review-graph` 用 [Tree-sitter](https://tree-sitter.github.io/tree-sitter/) 为代码建一张图，在你工作时保持更新，并通过 [MCP](https://modelcontextprotocol.io/) 提供精简、准确的上下文，让助手只读取改动涉及的文件。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram1_before_vs_after.png" alt="Token 问题：读完 flask 的全部语料需要 143,594 个 token，图谱给出的回答只需 2,196 个（少 65 倍）" width="85%" /></p>

**它能做什么**

- **为你的代码建图。** 函数、类、导入、调用和测试组成一张图谱。
- **指出一次改动可能弄坏什么。** 它能波及的调用者、依赖方和测试，并附带风险评分。
- **保持最新。** 钩子和 watch 模式只重新解析变更的文件。
- **配合你的 AI 工具。** 一次 `install` 就能配置它找到的每个工具。
- **留在你的机器上。** 一个 SQLite 文件，没有云服务；云端嵌入需要主动开启。

---

## 快速开始

需要 Python 3.10+。

```bash
uv tool install code-review-graph      # or: pipx install / pip install code-review-graph
code-review-graph install              # set up the AI coding tools found on this machine
code-review-graph build                # parse the codebase
code-review-graph detect-changes --brief  # see what your last change touches
```

重启编辑器或工具，然后打开项目，对助手说：

```
Review my changes
```

`install` 只配置它找到的 AI 工具：为每个工具写入一条 MCP 配置，并在工具支持的地方加入钩子、技能和规则文件中的一段说明。`install --dry-run` 显示每处改动，什么都不写。MCP 配置和钩子运行的是执行 `install` 的那一份 code-review-graph，所以升级之后请再运行一次 `install`。`code-review-graph uninstall` 可以全部撤销（[选项](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#uninstall)），`code-review-graph doctor` 检查当前设置，不做任何改动。详情见[用户指南](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#installation)。

对于 Codex，`install` 还会在 `$CODEX_HOME/skills/code-review-graph/`（默认 `~/.codex`）下添加一个全局技能。它优先使用 MCP 工具，MCP 不可用时改用只读 CLI。WSL 和 Windows 各有自己的 `CODEX_HOME`，所以请在实际运行任务的那一边安装。

从旧版本升级？再运行一次 `install`，并运行一次 `build`；见[升级](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#upgrading)。

### 支持的平台

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram8_supported_platforms.png" alt="一次安装，覆盖所有平台：检测 Codex、Claude Code、CodeBuddy Code、Cursor、Windsurf、Zed、Continue、OpenCode、MiMo Code、Antigravity、Gemini CLI、Qwen Code、Qoder、Kiro、GitHub Copilot、GitHub Copilot CLI、Hermes Agent 和 DeepSeek Harness" width="85%" /></p>

只配置一个平台时，给 `--platform` 传入 `codex`、`claude-code`、`cursor`、`windsurf`、`zed`、`continue`、`opencode`、`mimo`、`antigravity`、`gemini-cli`、`qwen`、`kiro`、`qoder`、`copilot`、`copilot-cli`、`codebuddy`、`hermes` 或 `dsh` 之一：

```bash
code-review-graph install --platform cursor
code-review-graph install --platform codebuddy
```

这样指定的平台即使 `install` 没有找到也会被配置。每个平台的配置文件位置见[用户指南](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-platforms)。

---

## 工作原理

Tree-sitter 把代码解析成一张图：节点（函数、类、导入）和边（调用、继承、测试）。当你请求审查时，助手向图谱查询它需要读取的最小文件集合。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram7_mcp_integration_flow.png" alt="助手如何使用图谱：用户请求审查，助手调用 MCP 工具，图谱返回影响半径和风险评分，助手只读取受影响的文件" width="80%" /></p>

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram2_architecture_pipeline.png" alt="架构流程：仓库 → Tree-sitter 解析器 → SQLite 图谱 → 影响半径 → 最小审查集" width="100%" /></p>

### 影响半径分析

文件变更时，图谱会找出这次改动能波及的每个调用者、依赖方和测试，并给出风险评分。助手读取这些文件，而不是整个项目。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram3_blast_radius.png" alt="影响半径：login() 的改动传播到调用者、依赖方和测试" width="70%" /></p>

### 增量更新

Git 钩子、编辑器钩子和 watch 模式保持图谱最新。每次更新只重新解析 SHA-256 哈希发生变化的文件，并通过图谱找到依赖它们的文件。在 django（约 3,000 个文件）上，修改两个文件约需 2.5 秒，其中大部分是启动时间（[测量方法](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md#incremental-update-latency)）。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram4_incremental_update.png" alt="增量更新流程：钩子或 watch 更新触发 git diff，通过图谱的边找到依赖方，只重新解析 SHA-256 哈希发生变化的文件" width="90%" /></p>

### 语言

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram9_language_coverage.png" alt="按类别划分的语言覆盖：Web、后端、系统、移动端、脚本、Shell、领域专用、配置和其他，外加 Jupyter 和 Databricks 笔记本" width="90%" /></p>

Python、JavaScript 和 TypeScript、Go、Rust、Java、C 和 C++、C#、Ruby、Kotlin、Swift、PHP 等众多语言，外加 Jupyter 和 Databricks 笔记本，以及 Terraform、Ansible、YAML、JSON 和 HTML 等文件。完整列表以及每种语言索引哪些内容，见[用户指南](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-languages)。

对于不在列表中的语言，可以在 `.code-review-graph/languages.toml` 中把它的文件扩展名映射到自带的 Tree-sitter 语法；见[自定义语言](https://github.com/tirth8205/code-review-graph/blob/main/docs/CUSTOM_LANGUAGES.md)。

### GitHub Action

同样的审查也能在 CI 中运行。该 Action 在你的 runner 上构建图谱，不把代码发送到任何地方，并在每个 pull request 上维护一条评论，随时更新风险评分、受影响的执行流和测试缺口。`fail-on-risk` 输入可以把它变成合并门禁。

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

输入参数、风险等级、缓存，以及来自 fork 的 pull request 如何设置，见 [GitHub Action 指南](https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md)。

---

## 基准测试

在 6 个开源仓库上，图谱给出的回答比读取整个代码库少用约 **63 倍** token（中位数；范围 35 倍到 358 倍，358 倍是最大的 fastapi）。与一个先 grep、再读取前 3 个文件的智能体相比，上一次采集的中位数是 **6.65 倍**。影响半径分析的平均 F1 为 **0.69**；它的召回率 1.0 只是上限，因为基准答案来自同一张图谱。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram5_benchmark_board.png" alt="6 个仓库的基准测试：每个问题的 token 减少中位数约 63 倍（最高 358 倍），对图谱生成的基准答案平均影响 F1 为 0.69" width="85%" /></p>

| 仓库 | 快照 SHA | naive_corpus_tokens | avg graph_tokens | 减少倍数 |
|------|---|-----------------:|----------------:|----------:|
| fastapi | `22381558` | 948,793 | 2,653 | **357.6x** |
| flask | `a29f88ce` | 143,594 | 2,196 | **65.4x** |
| code-review-graph | `84bde354` | 208,821 | 3,190 | **65.5x** |
| gin | `5c00df8a` | 166,868 | 2,766 | **60.3x** |
| httpx | `b55d4635` | 142,356 | 2,661 | **53.5x** |
| express | `b4ab7d65` | 136,052 | 3,936 | **34.6x** |

每一行是 5 个样例问题的平均值，于 2026-08-02 在固定的 SHA 上用 crg 2.3.7 采集。减少倍数是 `naive_corpus_tokens / avg graph_tokens`。`code-review-graph` 这一行是旧快照；仓库现在大得多。

图谱返回按问题裁剪的切片，而不是整个代码库：在那个快照中，208,821 个源码 token 变成每个问题约 3,190 个 token。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram6_monorepo_funnel.png" alt="code-review-graph 在 84bde354 快照：208,821 个源码 token 收敛为约 3,190 token 的图谱响应，每个问题的 token 约少 65 倍" width="80%" /></p>

所有数字、每个仓库的表格，以及重新得出这些数字的命令，见[复现基准测试](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md)。

### 局限

- **影响分析的“召回率 1.0”是循环论证。** 基准答案来自预测器所遍历的同一批图谱边，因此它只是一个上限。
- **小的单文件改动。** 对于很小的编辑，图谱上下文可能比直接读文件花费更多。
- **搜索排序。** 关键词搜索通常能把正确结果排在靠前位置，但排序还需要改进。
- **执行流检测。** 入口点检测对 Python 和 PHP/Laravel 最好；JavaScript 和 Go 还需要改进。
- **精确率与召回率。** 影响分析会标出可能受影响的文件，所以在大型图谱中会出现误报。

---

## 使用方式

图谱构建好后，助手会自己使用它。在 shell 中：

```bash
code-review-graph status                          # graph size and health
code-review-graph update                          # parse only what changed
code-review-graph watch                           # update on every save
code-review-graph detect-changes --brief --base main  # review a branch
code-review-graph visualize                       # interactive HTML graph
code-review-graph serve                           # MCP server (stdio)
```

- [每个命令和参数](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#cli-commands)
- [30 个 MCP 工具、5 个提示模板和技能](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#all-30-tools)
- [环境变量和嵌入提供方](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#environment-variables)
- [用 Docker 或 Podman 运行](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#run-with-docker-or-podman)
- [用 `crg-daemon` 监视多个仓库](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#multi-repo-daemon)
- [Token Savings 面板](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#context-savings)

### 可选附加依赖

有些功能需要额外的包：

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

## 常见问题与故障排查

如果有什么不工作，先运行 `code-review-graph doctor`，尤其是当你的 AI 工具说图谱 "written by a newer code-review-graph" 时。它列出 PATH 上的每一份副本、每条 MCP 配置和每个钩子运行的版本，以及图谱的状态，并且不做任何改动。然后见[故障排查](https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md)。

它与 LSP、RAG 和 grep 有何不同，以及什么时候不要用它，见[常见问题](https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md)。

## 参与贡献

Pull request 请提交到 `staging`（默认分支）。变更按 `staging` → `testing` → `main` 的顺序推进，版本从 `main` 打标签。没有任何推进是自动的：每一次都由人审查并合并。见 [CONTRIBUTING.md](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#branching-and-promotion)。

```bash
git clone https://github.com/tirth8205/code-review-graph.git
cd code-review-graph
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

要添加内置语言，见[添加语言支持](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#adding-language-support)。

## 许可证

MIT。见 [LICENSE](https://github.com/tirth8205/code-review-graph/blob/main/LICENSE)。

<p align="center">
<br>
<a href="https://code-review-graph.com">code-review-graph.com</a><br><br>
<code>pip install code-review-graph && code-review-graph install</code>
</p>
