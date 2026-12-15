<h1 align="center">code-review-graph</h1>

<p align="center">
  <a href="https://trendshift.io/repositories/23329?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-23329" target="_blank" rel="noopener noreferrer">
    <img src="https://trendshift.io/api/badge/repositories/23329" alt="tirth8205%2Fcode-review-graph | Trendshift" width="250" height="55" /></a>
</p>

<p align="center">
  <strong>MCP 経由で AI コーディングツールに正確なレビュー文脈を渡す、ローカルのコード知識グラフ。</strong>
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
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md">使い方</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md">コマンド</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md">FAQ</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md">トラブルシューティング</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FEATURES.md">新機能</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/CHANGELOG.md">変更履歴</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md">GitHub Action</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md">ベンチマーク</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/INDEX.md">すべてのドキュメント</a>
</p>

<br>

AI コーディングツールは、1 つの変更をレビューするためにコードベースの大部分を読み直しがちです。`code-review-graph` は [Tree-sitter](https://tree-sitter.github.io/tree-sitter/) でコードの地図を作り、作業に合わせて最新に保ち、[MCP](https://modelcontextprotocol.io/) 経由で小さく正確な文脈を渡します。アシスタントは変更が触れるファイルだけを読みます。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram1_before_vs_after.png" alt="トークンの問題: flask のコーパス全体を読むと 143,594 トークン、グラフの回答は 2,196 トークン（65 分の 1）" width="85%" /></p>

**できること**

- **コードを地図にします。** 関数、クラス、インポート、呼び出し、テストが 1 つのグラフになります。
- **変更で壊れうるものを示します。** 変更が届きうる呼び出し元、依存先、テストを、リスクスコアつきで示します。
- **常に最新に保ちます。** フックと watch モードが、変わったファイルだけを解析し直します。
- **AI ツールと連携します。** `install` を 1 回実行すると、見つかったツールをそれぞれ設定します。
- **手元のマシンから出ません。** SQLite ファイル 1 つで、クラウドサービスは使いません。クラウド埋め込みは明示的に有効にした場合だけです。

---

## クイックスタート

Python 3.10+ が必要です。

```bash
uv tool install code-review-graph      # or: pipx install / pip install code-review-graph
code-review-graph install              # set up the AI coding tools found on this machine
code-review-graph build                # parse the codebase
code-review-graph detect-changes --brief  # see what your last change touches
```

エディタやツールを再起動し、プロジェクトを開いて、アシスタントにこう頼みます。

```
Review my changes
```

`install` は見つかった AI ツールだけを設定します。それぞれに MCP エントリを書き込み、ツールが対応していればフック、スキル、ルールファイルへの説明も加えます。`install --dry-run` は各変更を示すだけで、何も書き込みません。MCP エントリとフックは `install` を実行した code-review-graph を動かすので、アップグレードしたら `install` をもう一度実行してください。`code-review-graph uninstall` ですべて元に戻せます（[オプション](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#uninstall)）。`code-review-graph doctor` は設定を調べるだけで、何も変えません。詳しくは[ユーザーガイド](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#installation)にあります。

Codex の場合、`install` はさらにグローバルなスキルを `$CODEX_HOME/skills/code-review-graph/`（既定は `~/.codex`）に置きます。このスキルは MCP ツールを優先し、MCP が使えないときは読み取り専用の CLI を使います。WSL と Windows はそれぞれ別の `CODEX_HOME` を持つので、タスクを実行する側でインストールしてください。

古いリリースからアップグレードする場合は、`install` をもう一度実行し、`build` を 1 回実行してください。[アップグレード](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#upgrading)を参照してください。

### 対応プラットフォーム

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram8_supported_platforms.png" alt="一度のインストールで全プラットフォーム対応: Codex、Claude Code、CodeBuddy Code、Cursor、Windsurf、Zed、Continue、OpenCode、MiMo Code、Antigravity、Gemini CLI、Qwen Code、Qoder、Kiro、GitHub Copilot、GitHub Copilot CLI、Hermes Agent、DeepSeek Harness を検出" width="85%" /></p>

1 つのプラットフォームだけを設定するには、`--platform` に `codex`、`claude-code`、`cursor`、`windsurf`、`zed`、`continue`、`opencode`、`mimo`、`antigravity`、`gemini-cli`、`qwen`、`kiro`、`qoder`、`copilot`、`copilot-cli`、`codebuddy`、`hermes`、`dsh` のいずれかを渡します。

```bash
code-review-graph install --platform cursor
code-review-graph install --platform codebuddy
```

この方法で指定したプラットフォームは、`install` が見つけられなくても設定されます。各プラットフォームが設定をどこに置くかは[ユーザーガイド](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-platforms)にあります。

---

## 仕組み

Tree-sitter がコードを解析し、ノード（関数、クラス、インポート）とエッジ（呼び出し、継承、テスト）のグラフにします。レビューを頼むと、アシスタントは読むべき最小のファイル集合をグラフに問い合わせます。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram7_mcp_integration_flow.png" alt="アシスタントがグラフを使う流れ: ユーザーがレビューを依頼し、アシスタントが MCP ツールを呼び、グラフが影響範囲とリスクスコアを返し、アシスタントは影響のあるファイルだけを読む" width="80%" /></p>

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram2_architecture_pipeline.png" alt="アーキテクチャのパイプライン: リポジトリ → Tree-sitter パーサー → SQLite グラフ → 影響範囲 → 最小レビュー集合" width="100%" /></p>

### 影響範囲の分析

ファイルが変わると、グラフは変更が届きうる呼び出し元、依存先、テストをすべて見つけ、リスクを採点します。アシスタントはプロジェクト全体ではなく、それらのファイルを読みます。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram3_blast_radius.png" alt="影響範囲: login() の変更が呼び出し元、依存先、テストへ波及する" width="70%" /></p>

### 増分更新

Git のフック、エディタのフック、watch モードがグラフを最新に保ちます。更新のたびに、SHA-256 ハッシュが変わったファイルだけを解析し直し、それに依存するファイルをグラフから見つけます。django（約 3,000 ファイル）では 2 ファイルの編集が約 2.5 秒で済み、その大半は起動時間です（[計測方法](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md#incremental-update-latency)）。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram4_incremental_update.png" alt="増分更新の流れ: フックまたは watch の更新が git diff を起動し、グラフのエッジから依存先を見つけ、SHA-256 ハッシュが変わったファイルだけを再解析する" width="90%" /></p>

### 対応言語

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram9_language_coverage.png" alt="カテゴリ別の言語カバレッジ: Web、バックエンド、システム、モバイル、スクリプト、シェル、ドメイン、設定、その他、加えて Jupyter と Databricks のノートブック" width="90%" /></p>

Python、JavaScript と TypeScript、Go、Rust、Java、C と C++、C#、Ruby、Kotlin、Swift、PHP など多数に加え、Jupyter と Databricks のノートブック、Terraform、Ansible、YAML、JSON、HTML などのファイルにも対応します。全一覧と、それぞれで何をインデックスするかは[ユーザーガイド](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-languages)にあります。

一覧にない言語は、`.code-review-graph/languages.toml` でファイル拡張子を同梱の Tree-sitter 文法に対応づけてください。[カスタム言語](https://github.com/tirth8205/code-review-graph/blob/main/docs/CUSTOM_LANGUAGES.md)を参照してください。

### GitHub Action

同じレビューが CI でも動きます。Action はあなたのランナー上でグラフを作り、コードをどこにも送りません。プルリクエストごとに 1 件のコメントを、リスクスコア、影響を受けるフロー、テストの穴で最新に保ちます。`fail-on-risk` 入力を使うと、マージの関門にできます。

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

入力、リスクレベル、キャッシュ、フォークからのプルリクエストの設定は [GitHub Action ガイド](https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md)にあります。

---

## ベンチマーク

6 つのオープンソースリポジトリで、グラフの回答はコードベース全体を読む場合よりトークンが約 **63 倍**少なくなります（中央値。範囲は 35 倍から 358 倍で、358 倍は最大の fastapi）。grep して上位 3 ファイルを読むエージェントと比べると、最新の計測での中央値は **6.65 倍**でした。影響範囲の分析の平均 F1 は **0.69** です。再現率 1.0 は上限にすぎません。正解が同じグラフから作られているためです。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram5_benchmark_board.png" alt="6 リポジトリのベンチマーク: 1 質問あたりのトークン削減の中央値は約 63 倍（最大 358 倍）、グラフ由来の正解に対する影響分析の平均 F1 は 0.69" width="85%" /></p>

| リポジトリ | スナップショット SHA | naive_corpus_tokens | avg graph_tokens | 削減率 |
|------|---|-----------------:|----------------:|----------:|
| fastapi | `22381558` | 948,793 | 2,653 | **357.6x** |
| flask | `a29f88ce` | 143,594 | 2,196 | **65.4x** |
| code-review-graph | `84bde354` | 208,821 | 3,190 | **65.5x** |
| gin | `5c00df8a` | 166,868 | 2,766 | **60.3x** |
| httpx | `b55d4635` | 142,356 | 2,661 | **53.5x** |
| express | `b4ab7d65` | 136,052 | 3,936 | **34.6x** |

各行は 5 つのサンプル質問の平均で、2026-08-02 に固定した SHA で crg 2.3.7 を使って計測しました。削減率は `naive_corpus_tokens / avg graph_tokens` です。`code-review-graph` の行は古いスナップショットで、今のリポジトリはずっと大きくなっています。

グラフはコードベース全体ではなく、質問に合わせて切り出した一部を返します。そのスナップショットでは、208,821 のソーストークンが 1 質問あたり約 3,190 トークンになりました。

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram6_monorepo_funnel.png" alt="code-review-graph の 84bde354 スナップショット: 208,821 のソーストークンが約 3,190 トークンのグラフ応答に絞り込まれ、1 質問あたりのトークンが約 65 分の 1 になる" width="80%" /></p>

すべての数字、リポジトリごとの表、数字を出し直すコマンドは[ベンチマークの再現](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md)にあります。

### 制限

- **影響分析の「再現率 1.0」は循環している。** 正解は予測器が辿るのと同じグラフのエッジから作られているので、上限にすぎません。
- **小さな単一ファイルの変更。** ささいな編集では、グラフの文脈のほうがファイルを読むより高くつくことがあります。
- **検索の順位付け。** キーワード検索はたいてい正しい結果を上位に出しますが、順位付けには改善が必要です。
- **フロー検出。** エントリポイントの検出は Python と PHP/Laravel で最も強く、JavaScript と Go には改善が必要です。
- **適合率と再現率。** 影響分析は影響を受けうるファイルを挙げるので、大きなグラフでは偽陽性が出ます。

---

## 使い方

グラフを構築すれば、アシスタントは自分でそれを使います。シェルからは次のように使います。

```bash
code-review-graph status                          # graph size and health
code-review-graph update                          # parse only what changed
code-review-graph watch                           # update on every save
code-review-graph detect-changes --brief --base main  # review a branch
code-review-graph visualize                       # interactive HTML graph
code-review-graph serve                           # MCP server (stdio)
```

- [すべてのコマンドとフラグ](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#cli-commands)
- [30 個の MCP ツール、5 つのプロンプト、スキル](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#all-30-tools)
- [環境変数と埋め込みプロバイダ](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#environment-variables)
- [Docker または Podman で実行する](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#run-with-docker-or-podman)
- [`crg-daemon` で複数のリポジトリを監視する](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#multi-repo-daemon)
- [Token Savings パネル](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#context-savings)

### 任意の依存グループ

一部の機能には追加のパッケージが必要です。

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

## FAQ とトラブルシューティング

うまく動かないときは、まず `code-review-graph doctor` を実行してください。AI ツールがグラフについて "written by a newer code-review-graph" と言うときは特にです。PATH 上のすべてのコピー、各 MCP エントリと各フックが動かすバージョン、グラフの状態を示し、何も変えません。そのあと[トラブルシューティング](https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md)を参照してください。

LSP、RAG、grep との比較や、使わないほうがよい場合は [FAQ](https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md) にあります。

## コントリビュート

プルリクエストは `staging`（既定のブランチ）に出してください。変更は `staging` → `testing` → `main` の順に進み、リリースは `main` からタグを打ちます。昇格は自動では行われず、毎回人がレビューしてマージします。[CONTRIBUTING.md](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#branching-and-promotion) を参照してください。

```bash
git clone https://github.com/tirth8205/code-review-graph.git
cd code-review-graph
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

組み込みの言語を追加するには、[言語サポートの追加](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#adding-language-support)を参照してください。

## ライセンス

MIT。[LICENSE](https://github.com/tirth8205/code-review-graph/blob/main/LICENSE) を参照してください。

<p align="center">
<br>
<a href="https://code-review-graph.com">code-review-graph.com</a><br><br>
<code>pip install code-review-graph && code-review-graph install</code>
</p>
