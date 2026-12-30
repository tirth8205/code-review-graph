# Security Policy

## Supported Versions

| Version | Supported |
|---------|-----------|
| 2.4.x   | Yes       |
| < 2.4   | No        |

## Reporting a Vulnerability

Do not open a public GitHub issue. Use [GitHub private vulnerability reporting](https://github.com/tirth8205/code-review-graph/security/advisories/new) (the "Report a vulnerability" button under the repository's Security tab). Include a description, steps to reproduce, the likely impact and a suggested fix if you have one.

We aim to acknowledge reports within 48 hours and to release a fix for critical issues within 7 days.

## Security Model

### Threat Surface

code-review-graph is a local development tool. It:

- runs as a local MCP server over stdio, or over Streamable HTTP bound to localhost with `serve --http` (`--host` binds another address only with `--allow-remote`);
- serves `graph.html`, its D3 copy and, with `--sidecar`, its data file over plain HTTP on 127.0.0.1:8765, only while `visualize --serve` runs; no other file in the data folder (`.code-review-graph/` by default, which holds `graph.db`) is served;
- stores data in a local SQLite database (`.code-review-graph/graph.db`);
- makes no network calls during graph builds, updates and reviews, unless you ask for cloud embeddings (see below);
- reads source files only under the validated repository root, plus the folders that symlinks in it point to when you pass `--follow-symlinks` or set `CRG_FOLLOW_SYMLINKS=1` (off by default).

### Mitigations

| Vector | Mitigation |
|--------|------------|
| SQL injection | All queries use parameterised `?` placeholders |
| Path traversal | `_validate_repo_root()` requires an existing directory containing `.git`, `.svn` or `.code-review-graph`. A `repo_root` from a tool call may not be the home folder (`HOME` or the account's own home), a folder above it or code-review-graph's state folder (`~/.code-review-graph`, or `CRG_HOME`), and that state folder does not count as a project marker. Folders are matched by file identity, so another spelling of the same folder (letter case, a macOS firmlink, a Windows share path, a bind mount) is refused too. Only `serve --repo`, `CRG_REPO_ROOT` and the CLI's own root may name such a folder |
| Review source | `get_review_context_tool` returns source only for files Git tracks, or files the graph holds that Git does not ignore, judged by the file each path really leads to |
| Multi-worktree routing | `serve --multi-worktree` permits only the primary checkout and active linked worktrees from the same Git common directory; each root is handled by a separate child server, which trusts its root as named by the user only when the router itself had `--repo` or `CRG_REPO_ROOT` |
| Multi-repo routing | `serve --http --multi-repo` refuses a tool call whose `repo_root` is missing, relative or not in the registry, so it never answers from a repository the client did not name |
| Prompt injection | `_sanitize_name()` removes ASCII control characters, shows characters that draw nothing or change the order text is shown in (tag characters, zero-width characters, direction overrides, C1 controls, variation selectors) as visible `\u{...}` escapes, and caps names at 256 characters |
| XSS (visualization) | `escH()` escapes HTML entities; `</script>` is escaped inside embedded JSON |
| Subprocess injection | No `shell=True`; git and svn are invoked with argument lists |
| DNS rebinding (`serve --http`) | `http_origin_guard.py` validates the Host and Origin headers for every bind, and refuses a request that sends either one more than once. On localhost, the default, both must name localhost on the bound port. `--host` with an address that is not localhost is refused unless `--allow-remote` is given; the server then prints a warning, has no login, and accepts only a Host that is an IP address, localhost, the `--host` name or a name given with `--allow-host`, and an Origin that matches the Host. Without `--multi-repo`, a call's `repo_root` can then name any project folder on the machine, not only the served one |
| Other web pages (`visualize --serve`) | `visualize_server.py` answers a fixed list of paths, never a file path taken from the URL. It requires a loopback Host name (any port, so forwarded ports work) and, when sent, an Origin on the port that Host names; refuses requests marked `Sec-Fetch-Site: cross-site` or `same-site` except opening the page in a tab or a frame, which does not let the other page read it; and sends `Cross-Origin-Resource-Policy: same-origin` and `X-Content-Type-Options: nosniff` |
| Tool approval | Tools that only read carry the MCP hint `readOnlyHint: true`, so a client may run them without asking. The five that write (`build_or_update_graph_tool`, `run_postprocess_tool`, `embed_graph_tool`, `generate_wiki_tool`, `apply_refactor_tool`) carry `readOnlyHint: false` and `destructiveHint: true` |
| Supply chain | Core dependency ranges have upper bounds, and CI tests the lowest version each core range allows; the communities, eval, wiki and enrichment extras have lower bounds only, and no extra is tested at its lowest version; `uv.lock` records SHA256 hashes |
| CDN tampering | D3.js is bundled and loaded with a Subresource Integrity hash; the CDN fallback carries the same hash |
| Embedding model loading | The local embedding model comes only from `CRG_EMBEDDING_MODEL` (default `all-MiniLM-L6-v2`) or a CLI flag; an MCP tool call cannot name another, and search loads no model when no stored vector was made by it. It loads with `trust_remote_code` off (only `CRG_ALLOW_REMOTE_CODE=1` turns it on). A bare model name is refused when a folder in the working directory matches it, as written or as `sentence-transformers/<name>`, which sentence-transformers also looks for. On torch older than 2.6 it loads with `use_safetensors` on, and weights that need `torch.load` are refused |
| API key leakage | Cloud embedding credentials are read from environment variables only |

### Optional Network Calls

- Cloud embeddings: only when an OpenAI-compatible, Google Gemini, MiniMax or Voyage AI provider is configured. Cloud providers print an egress warning unless `CRG_ACCEPT_CLOUD_EMBEDDINGS=1` is set.
- Local embedding model: `sentence-transformers` downloads the model from Hugging Face on first use.
- Benchmarks: `code-review-graph eval` clones or fetches the pinned benchmark repositories with git.
- D3.js: the visualization HTML loads the D3 v7 copy shipped with the package (same origin, SRI-verified) and falls back to the `d3js.org` CDN (also SRI-verified, `crossorigin="anonymous"`) only if the local copy is unavailable.

## Security Scanning

CI runs bandit, ruff and mypy on every pull request. Bandit exemptions are listed in `pyproject.toml` with a reason for each.
