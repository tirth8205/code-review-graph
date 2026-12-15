<h1 align="center">code-review-graph</h1>

<p align="center">
  <a href="https://trendshift.io/repositories/23329?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-23329" target="_blank" rel="noopener noreferrer">
    <img src="https://trendshift.io/api/badge/repositories/23329" alt="tirth8205%2Fcode-review-graph | Trendshift" width="250" height="55" /></a>
</p>

<p align="center">
  <strong>MCP로 AI 코딩 도구에 정확한 리뷰 맥락을 전달하는 로컬 코드 지식 그래프.</strong>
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
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md">사용법</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md">명령어</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md">FAQ</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md">문제 해결</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/FEATURES.md">새 기능</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/CHANGELOG.md">변경 기록</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md">GitHub Action</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md">벤치마크</a> ·
  <a href="https://github.com/tirth8205/code-review-graph/blob/main/docs/INDEX.md">모든 문서</a>
</p>

<br>

AI 코딩 도구는 변경 하나를 리뷰하려고 코드베이스의 많은 부분을 다시 읽곤 합니다. `code-review-graph`는 [Tree-sitter](https://tree-sitter.github.io/tree-sitter/)로 코드의 지도를 만들고, 작업하는 동안 최신 상태로 유지하며, [MCP](https://modelcontextprotocol.io/)를 통해 작고 정확한 맥락을 제공합니다. 그래서 어시스턴트는 변경이 건드리는 파일만 읽습니다.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram1_before_vs_after.png" alt="토큰 문제: flask 전체 코퍼스를 읽으면 143,594 토큰, 그래프 응답은 2,196 토큰(65배 적음)" width="85%" /></p>

**하는 일**

- **코드를 지도로 만듭니다.** 함수, 클래스, 임포트, 호출, 테스트가 그래프 하나가 됩니다.
- **변경이 무엇을 깨뜨릴 수 있는지 보여 줍니다.** 변경이 닿을 수 있는 호출자, 의존 대상, 테스트를 위험 점수와 함께 보여 줍니다.
- **늘 최신으로 유지됩니다.** 훅과 watch 모드가 바뀐 파일만 다시 파싱합니다.
- **AI 도구와 함께 동작합니다.** `install` 한 번으로 찾은 도구를 하나하나 설정합니다.
- **내 컴퓨터에만 머뭅니다.** SQLite 파일 하나, 클라우드 서비스 없음. 클라우드 임베딩은 직접 켜야 합니다.

---

## 빠른 시작

Python 3.10+가 필요합니다.

```bash
uv tool install code-review-graph      # or: pipx install / pip install code-review-graph
code-review-graph install              # set up the AI coding tools found on this machine
code-review-graph build                # parse the codebase
code-review-graph detect-changes --brief  # see what your last change touches
```

편집기나 도구를 다시 시작한 뒤 프로젝트를 열고 어시스턴트에게 이렇게 요청하세요.

```
Review my changes
```

`install`은 찾은 AI 도구만 설정합니다. 도구마다 MCP 항목을 쓰고, 도구가 지원하면 훅, 스킬, 규칙 파일의 안내도 추가합니다. `install --dry-run`은 바뀌는 내용을 하나하나 보여 주고 아무것도 쓰지 않습니다. MCP 항목과 훅은 `install`을 실행한 code-review-graph를 실행하므로, 업그레이드한 뒤에는 `install`을 다시 실행하세요. `code-review-graph uninstall`로 모두 되돌릴 수 있고([옵션](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#uninstall)), `code-review-graph doctor`는 설정을 확인만 하고 아무것도 바꾸지 않습니다. 자세한 내용은 [사용자 가이드](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#installation)에 있습니다.

Codex의 경우 `install`은 `$CODEX_HOME/skills/code-review-graph/`(기본값 `~/.codex`)에 전역 스킬도 추가합니다. 이 스킬은 MCP 도구를 먼저 쓰고, MCP가 없을 때는 읽기 전용 CLI를 씁니다. WSL과 Windows는 `CODEX_HOME`이 서로 다르므로, 작업을 실행하는 쪽에 설치하세요.

이전 릴리스에서 업그레이드하나요? `install`을 다시 실행하고 `build`를 한 번 실행하세요. [업그레이드](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#upgrading)를 보세요.

### 지원 플랫폼

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram8_supported_platforms.png" alt="한 번의 설치로 모든 플랫폼 지원: Codex, Claude Code, CodeBuddy Code, Cursor, Windsurf, Zed, Continue, OpenCode, MiMo Code, Antigravity, Gemini CLI, Qwen Code, Qoder, Kiro, GitHub Copilot, GitHub Copilot CLI, Hermes Agent, DeepSeek Harness를 감지" width="85%" /></p>

플랫폼 하나만 설정하려면 `--platform`에 `codex`, `claude-code`, `cursor`, `windsurf`, `zed`, `continue`, `opencode`, `mimo`, `antigravity`, `gemini-cli`, `qwen`, `kiro`, `qoder`, `copilot`, `copilot-cli`, `codebuddy`, `hermes`, `dsh` 중 하나를 넘기세요.

```bash
code-review-graph install --platform cursor
code-review-graph install --platform codebuddy
```

이렇게 지정한 플랫폼은 `install`이 찾지 못해도 설정됩니다. 플랫폼마다 설정을 어디에 두는지는 [사용자 가이드](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-platforms)에 있습니다.

---

## 동작 방식

Tree-sitter가 코드를 노드(함수, 클래스, 임포트)와 엣지(호출, 상속, 테스트)의 그래프로 파싱합니다. 리뷰를 요청하면 어시스턴트는 읽어야 할 가장 작은 파일 집합을 그래프에 묻습니다.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram7_mcp_integration_flow.png" alt="어시스턴트가 그래프를 쓰는 흐름: 사용자가 리뷰를 요청하고, 어시스턴트가 MCP 도구를 호출하고, 그래프가 영향 범위와 위험 점수를 돌려주고, 어시스턴트는 영향받은 파일만 읽는다" width="80%" /></p>

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram2_architecture_pipeline.png" alt="아키텍처 파이프라인: 저장소 → Tree-sitter 파서 → SQLite 그래프 → 영향 범위 → 최소 리뷰 집합" width="100%" /></p>

### 영향 범위 분석

파일이 바뀌면 그래프는 변경이 닿을 수 있는 모든 호출자, 의존 대상, 테스트를 찾고 위험 점수를 매깁니다. 어시스턴트는 프로젝트 전체가 아니라 그 파일들을 읽습니다.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram3_blast_radius.png" alt="영향 범위: login() 변경이 호출자, 의존 대상, 테스트로 퍼진다" width="70%" /></p>

### 증분 업데이트

Git 훅, 편집기 훅, watch 모드가 그래프를 최신으로 유지합니다. 업데이트할 때마다 SHA-256 해시가 바뀐 파일만 다시 파싱하고, 그 파일에 의존하는 파일은 그래프로 찾습니다. django(파일 약 3,000개)에서 파일 두 개를 고치면 약 2.5초가 걸리며, 그 대부분은 시작 시간입니다([측정 방법](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md#incremental-update-latency)).

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram4_incremental_update.png" alt="증분 업데이트 흐름: 훅이나 watch 업데이트가 git diff를 실행하고, 그래프 엣지로 의존 대상을 찾고, SHA-256 해시가 바뀐 파일만 다시 파싱한다" width="90%" /></p>

### 언어

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram9_language_coverage.png" alt="분류별 언어 지원: 웹, 백엔드, 시스템, 모바일, 스크립팅, 셸, 도메인, 설정, 기타, 그리고 Jupyter와 Databricks 노트북" width="90%" /></p>

Python, JavaScript와 TypeScript, Go, Rust, Java, C와 C++, C#, Ruby, Kotlin, Swift, PHP 등 많은 언어를 지원하며, Jupyter와 Databricks 노트북, 그리고 Terraform, Ansible, YAML, JSON, HTML 같은 파일도 다룹니다. 전체 목록과 언어마다 무엇을 색인하는지는 [사용자 가이드](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#supported-languages)에 있습니다.

목록에 없는 언어라면 `.code-review-graph/languages.toml`에서 그 파일 확장자를 함께 들어 있는 Tree-sitter 문법에 연결하세요. [직접 추가하는 언어](https://github.com/tirth8205/code-review-graph/blob/main/docs/CUSTOM_LANGUAGES.md)를 보세요.

### GitHub Action

같은 리뷰가 CI에서도 돌아갑니다. Action은 사용자의 러너에서 그래프를 만들고, 코드를 어디에도 보내지 않으며, 풀 리퀘스트마다 위험 점수, 영향받는 흐름, 테스트 공백을 담은 댓글 하나를 늘 최신으로 유지합니다. 입력 `fail-on-risk`를 쓰면 머지 게이트가 됩니다.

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

입력값, 위험 등급, 캐싱, 포크에서 온 풀 리퀘스트를 위한 설정은 [GitHub Action 가이드](https://github.com/tirth8205/code-review-graph/blob/main/docs/GITHUB_ACTION.md)에 있습니다.

---

## 벤치마크

오픈소스 저장소 6곳에서 그래프 응답은 코드베이스 전체를 읽을 때보다 토큰을 약 **63배** 적게 씁니다(중앙값. 범위는 35배에서 358배이며, 358배는 가장 큰 저장소인 fastapi). grep으로 찾고 상위 파일 3개를 읽는 에이전트와 비교하면, 마지막 측정의 중앙값은 **6.65x**였습니다. 영향 범위 분석의 평균 F1은 **0.69**입니다. 재현율 1.0은 상한인데, 정답이 같은 그래프에서 나오기 때문입니다.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram5_benchmark_board.png" alt="저장소 6곳 벤치마크: 질문당 토큰 감소 중앙값 약 63배(최대 358배), 그래프에서 유도한 정답에 대한 영향 분석 평균 F1 0.69" width="85%" /></p>

| 저장소 | 스냅샷 SHA | naive_corpus_tokens | avg graph_tokens | 감소 배수 |
|------|---|-----------------:|----------------:|----------:|
| fastapi | `22381558` | 948,793 | 2,653 | **357.6x** |
| flask | `a29f88ce` | 143,594 | 2,196 | **65.4x** |
| code-review-graph | `84bde354` | 208,821 | 3,190 | **65.5x** |
| gin | `5c00df8a` | 166,868 | 2,766 | **60.3x** |
| httpx | `b55d4635` | 142,356 | 2,661 | **53.5x** |
| express | `b4ab7d65` | 136,052 | 3,936 | **34.6x** |

각 행은 샘플 질문 5개의 평균이며, 2026-08-02에 고정된 SHA에서 crg 2.3.7로 측정했습니다. 감소 배수는 `naive_corpus_tokens / avg graph_tokens`입니다. `code-review-graph` 행은 오래된 스냅샷이며, 지금 저장소는 훨씬 큽니다.

그래프는 코드베이스 전체가 아니라 질문에 맞춘 조각으로 답합니다. 그 스냅샷에서는 208,821개의 소스 토큰이 질문당 약 3,190 토큰이 되었습니다.

<p align="center"><img src="https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/diagram6_monorepo_funnel.png" alt="code-review-graph의 84bde354 스냅샷: 208,821개의 소스 토큰이 약 3,190 토큰의 그래프 응답으로 좁혀져, 질문당 토큰이 약 65배 줄어든다" width="80%" /></p>

모든 숫자, 저장소별 표, 숫자를 다시 만드는 명령은 [벤치마크 재현](https://github.com/tirth8205/code-review-graph/blob/main/docs/REPRODUCING.md)에 있습니다.

### 한계

- **영향 분석의 "재현율 1.0"은 순환 논리입니다.** 정답이 예측기가 따라가는 바로 그 그래프 엣지에서 나오므로 상한입니다.
- **작은 단일 파일 변경.** 아주 작은 편집에서는 그래프 맥락이 파일을 그냥 읽는 것보다 비쌀 수 있습니다.
- **검색 순위.** 키워드 검색은 보통 맞는 결과를 위쪽에 두지만 순위 매기기는 더 손봐야 합니다.
- **흐름 탐지.** 진입점은 Python과 PHP/Laravel에서 가장 잘 찾습니다. JavaScript와 Go는 더 손봐야 합니다.
- **정밀도와 재현율.** 영향 분석은 영향을 받을 수 있는 파일을 표시하므로, 큰 그래프에서는 거짓 양성이 생깁니다.

---

## 사용법

그래프를 만들고 나면 어시스턴트가 알아서 씁니다. 셸에서는 이렇게 씁니다.

```bash
code-review-graph status                          # graph size and health
code-review-graph update                          # parse only what changed
code-review-graph watch                           # update on every save
code-review-graph detect-changes --brief --base main  # review a branch
code-review-graph visualize                       # interactive HTML graph
code-review-graph serve                           # MCP server (stdio)
```

- [모든 명령과 플래그](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#cli-commands)
- [MCP 도구 30개, 프롬프트 5개, 스킬](https://github.com/tirth8205/code-review-graph/blob/main/docs/COMMANDS.md#all-30-tools)
- [환경 변수와 임베딩 제공자](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#environment-variables)
- [Docker 또는 Podman으로 실행하기](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#run-with-docker-or-podman)
- [`crg-daemon`으로 여러 저장소 감시하기](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#multi-repo-daemon)
- [Token Savings 패널](https://github.com/tirth8205/code-review-graph/blob/main/docs/USAGE.md#context-savings)

### 선택 패키지

일부 기능은 추가 패키지가 필요합니다.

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

## FAQ와 문제 해결

잘 안 되면 먼저 `code-review-graph doctor`를 실행하세요. 특히 AI 도구가 그래프가 "written by a newer code-review-graph"라고 말할 때 그렇습니다. PATH에 있는 모든 사본, 각 MCP 항목과 훅이 실행하는 버전, 그래프 상태를 보여 주며, 아무것도 바꾸지 않습니다. 그다음 [문제 해결](https://github.com/tirth8205/code-review-graph/blob/main/docs/TROUBLESHOOTING.md)을 보세요.

LSP, RAG, grep과 어떻게 다른지, 언제 쓰지 않는 게 나은지는 [FAQ](https://github.com/tirth8205/code-review-graph/blob/main/docs/FAQ.md)에 있습니다.

## 기여하기

풀 리퀘스트는 `staging`(기본 브랜치)으로 보내 주세요. 변경은 `staging` → `testing` → `main` 순으로 올라가고, 릴리스는 `main`에서 태그합니다. 자동으로 올라가는 단계는 없으며, 사람이 하나하나 검토하고 머지합니다. [CONTRIBUTING.md](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#branching-and-promotion)를 보세요.

```bash
git clone https://github.com/tirth8205/code-review-graph.git
cd code-review-graph
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

내장 언어를 추가하려면 [언어 지원 추가하기](https://github.com/tirth8205/code-review-graph/blob/main/CONTRIBUTING.md#adding-language-support)를 보세요.

## 라이선스

MIT. [LICENSE](https://github.com/tirth8205/code-review-graph/blob/main/LICENSE)를 보세요.

<p align="center">
<br>
<a href="https://code-review-graph.com">code-review-graph.com</a><br><br>
<code>pip install code-review-graph && code-review-graph install</code>
</p>
