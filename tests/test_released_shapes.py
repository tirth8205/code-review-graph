"""Every shape a released version wrote must still be recognised today.

Install upgrades a previous release's artifact in place, and uninstall removes
it. Both decide what belongs to this project from a recorded set of shapes, and
a shape missing from that set is a silent failure for everyone who installed
from the release that wrote it: uninstall refuses and leaves the block behind,
install stacks a second hook beside the first.

The recorded sets are therefore checked against the releases themselves. The
tags are read out of the repository when they are available, so a shape added
to the code without being recorded fails here; the frozen snapshots below keep
the same check meaningful in a shallow checkout that has no tags.
"""

from __future__ import annotations

import ast
import io
import json
import shutil
import subprocess
import sys
import tarfile
from functools import lru_cache
from pathlib import Path

import pytest

from code_review_graph import doctor, skills, uninstall

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_PATH = "code_review_graph/skills.py"

# Rendered from the parameter a released ``_ensure_group`` passes through; the
# real values are captured from that call's ``hook_command`` keyword instead.
_PASSTHROUGH = "{hook_command}"

# The interpreter a released hook names, as install quotes it for the shell.
_RELEASED_PYTHON = "'/opt/previous-release/bin/python3.12'"

# Stand-ins for values a released source interpolated at runtime.
# ``test_every_released_hook_command_is_recognised`` fails on any interpolation
# that is not listed here, so a new one cannot slip past this file unnoticed.
PLACEHOLDERS = {
    "repo_arg": "/repo/checkout",
    "hooks_dir": "/home/u/.cursor/hooks",
    "_GEMINI_CLI_HOOK_FILENAMES[0]": "crg-session-start.sh",
    "_GEMINI_CLI_HOOK_FILENAMES[1]": "crg-update.sh",
    "sys.executable": "/opt/previous-release/bin/python3.9",
    "hook_command": _PASSTHROUGH,
    # v2.4.0 moved these commands into a constant and a helper.
    "_CLAUDE_UPDATE_HOOK_COMMAND": (
        "command -v code-review-graph >/dev/null 2>&1"
        " && code-review-graph hook-update; cat >/dev/null || true"
    ),
    "_codex_hook_command('hook-status')": (
        "cat | { if command -v code-review-graph >/dev/null 2>&1; "
        "then code-review-graph hook-status; else cat >/dev/null; fi; }"
    ),
    "_codex_hook_command('hook-update')": (
        "cat | { if command -v code-review-graph >/dev/null 2>&1; "
        "then code-review-graph hook-update; else cat >/dev/null; fi; }"
    ),
    # v2.4.0.1 passes these helpers the copy that ran ``install``. Written out
    # as install writes them for a Python 3.11+ copy, not rendered by today's
    # helpers, so a later change to a helper cannot hide what this release wrote.
    "_claude_update_hook_command(program)": (
        f"if [ -x {_RELEASED_PYTHON} ]; then {_RELEASED_PYTHON} -P -m code_review_graph"
        " hook-update; elif command -v code-review-graph >/dev/null 2>&1; then"
        " code-review-graph hook-update; fi; cat >/dev/null || true"
    ),
    "_claude_session_hook_command(program)": (
        f"cat >/dev/null || true; if [ -x {_RELEASED_PYTHON} ]; then"
        " if git rev-parse --git-dir >/dev/null 2>&1; then"
        f" {_RELEASED_PYTHON} -P -m code_review_graph status"
        ' --repo "$(git rev-parse --show-toplevel 2>/dev/null)" || true;'
        " else echo 'Not a git repo, skipping'; fi;"
        " elif command -v code-review-graph >/dev/null 2>&1; then"
        " if git rev-parse --git-dir >/dev/null 2>&1; then code-review-graph status"
        ' --repo "$(git rev-parse --show-toplevel 2>/dev/null)" || true;'
        " else echo 'Not a git repo, skipping'; fi; fi"
    ),
    "_codex_hook_command(_CODEX_UPDATE_SUBCOMMAND, program)": (
        f"cat | {{ if [ -x {_RELEASED_PYTHON} ]; then {_RELEASED_PYTHON} -P -m"
        " code_review_graph hook-update --existing-only;"
        " elif command -v code-review-graph >/dev/null 2>&1; then"
        " code-review-graph hook-update --existing-only; else cat >/dev/null; fi; }"
    ),
    "_codex_hook_command('hook-status', program)": (
        f"cat | {{ if [ -x {_RELEASED_PYTHON} ]; then {_RELEASED_PYTHON} -P -m"
        " code_review_graph hook-status;"
        " elif command -v code-review-graph >/dev/null 2>&1; then"
        " code-review-graph hook-status; else cat >/dev/null; fi; }"
    ),
}

# Frozen from the tags below, so a checkout without tags still checks
# something. ``test_recorded_hook_blocks_match_the_tags`` keeps it honest.
RELEASED_GIT_HOOK_BODIES = (
    # v2.2.3 - v2.3.2
    "# Installed by code-review-graph. Remove this file to disable pre-commit"
    " graph checks.\n"
    "if command -v code-review-graph >/dev/null 2>&1; then\n"
    "    code-review-graph detect-changes --brief || true\n"
    "fi\n",
    # v2.3.3 - v2.3.8
    "# Installed by code-review-graph. Remove this file to disable pre-commit"
    " graph checks.\n"
    "if command -v code-review-graph >/dev/null 2>&1; then\n"
    "    code-review-graph update || true\n"
    "    code-review-graph detect-changes --brief || true\n"
    "fi\n",
)


# The post-checkout, post-merge and post-rewrite blocks released so far. Each
# ran ``update --quiet`` while Git waited; install now replaces them with the
# block that updates in the background, found by the same markers. Frozen from
# the tags below; ``test_released_sync_blocks_are_recognised`` renders the tags
# themselves when they are there.
_SYNC_BEGIN = (
    "# >>> code-review-graph sync hook >>>\n"
    "# Installed by code-review-graph. Keeps the graph in sync after checkout,"
    " merge and rebase.\n"
)
_SYNC_FIND_ROOT = (
    '    crg_hook_git_dir=$(git rev-parse --absolute-git-dir 2>/dev/null)'
    ' || crg_hook_git_dir=""\n'
    '    crg_hook_root=$(git rev-parse --show-toplevel 2>/dev/null) || crg_hook_root=""\n'
    '    if [ -z "$crg_hook_git_dir" ] || [ -z "$crg_hook_root" ]; then\n'
    '        echo "code-review-graph: skipping graph sync; cannot determine the Git'
    ' worktree." >&2\n'
    '    elif [ -f "$crg_hook_git_dir/commondir" ] && [ "$CRG_HOOK_WORKTREES" != "1" ]; then\n'
    '        echo "code-review-graph: skipping graph sync in a linked worktree;" \\\n'
    '            "set CRG_HOOK_WORKTREES=1 to keep a graph for this worktree too." >&2\n'
)
_SYNC_REBASE_GUARD = (
    '    elif [ -d "$crg_hook_git_dir/rebase-merge" ] && grep -Eq \\\n'
    "            '^[[:space:]]*(p|pick|r|reword|e|edit|s|squash|f|fixup|m|merge)[[:space:]]'"
    " \\\n"
    '            "$crg_hook_git_dir/rebase-merge/git-rebase-todo" 2>/dev/null; then\n'
    "        :\n"
    '    elif [ -d "$crg_hook_git_dir/rebase-apply" ]; then\n'
    "        :\n"
)
_SYNC_END = "fi\n# <<< code-review-graph sync hook <<<\n"
_PINNED_CLI = (
    "    crg_hook_cli() {\n"
    f"        if [ -x {_RELEASED_PYTHON} ]; then {_RELEASED_PYTHON} -P -m code_review_graph"
    ' "$@"\n'
    '        elif command -v code-review-graph >/dev/null 2>&1; then code-review-graph "$@"\n'
    "        else return 127\n"
    "        fi\n"
    "    }\n"
)
_PINNED_GUARD = f"{{ [ -x {_RELEASED_PYTHON} ] || command -v code-review-graph >/dev/null 2>&1; }}"


def _released_sync_block(condition: str, guard: str, cli: str, run: str, rebase: str) -> str:
    return (
        f"{_SYNC_BEGIN}if {condition}{guard}; then\n{cli}{_SYNC_FIND_ROOT}{rebase}"
        f'    else\n        {run} update --quiet --repo "$crg_hook_root" || true\n    fi\n'
        f"{_SYNC_END}"
    )


RELEASED_GIT_SYNC_HOOK_BLOCKS = {
    # v2.4.0: the copy on PATH, and post-rewrite only after a rebase.
    "v2.4.0 post-checkout": _released_sync_block(
        '[ "$3" = "1" ] && ', "command -v code-review-graph >/dev/null 2>&1", "",
        "code-review-graph", _SYNC_REBASE_GUARD,
    ),
    "v2.4.0 post-merge": _released_sync_block(
        "", "command -v code-review-graph >/dev/null 2>&1", "", "code-review-graph", "",
    ),
    "v2.4.0 post-rewrite": _released_sync_block(
        '[ "$1" = "rebase" ] && ', "command -v code-review-graph >/dev/null 2>&1", "",
        "code-review-graph", "",
    ),
    # v2.4.0.1: the copy that ran install, by the full path of its Python.
    "v2.4.0.1 post-checkout": _released_sync_block(
        '[ "$3" = "1" ] && ', _PINNED_GUARD, _PINNED_CLI, "crg_hook_cli", _SYNC_REBASE_GUARD,
    ),
    "v2.4.0.1 post-merge": _released_sync_block(
        "", _PINNED_GUARD, _PINNED_CLI, "crg_hook_cli", "",
    ),
    "v2.4.0.1 post-rewrite": _released_sync_block(
        "", _PINNED_GUARD, _PINNED_CLI, "crg_hook_cli", "",
    ),
}


# ---------------------------------------------------------------------------
# Reading the releases
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _version_tags() -> tuple[str, ...]:
    if shutil.which("git") is None:
        return ()
    try:
        result = subprocess.run(
            ["git", "tag", "--list", "v*"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    if result.returncode != 0:
        return ()
    return tuple(sorted(tag for tag in result.stdout.split() if tag.startswith("v")))


@lru_cache(maxsize=None)
def _released_source(tag: str) -> str:
    try:
        result = subprocess.run(
            ["git", "show", f"{tag}:{SKILLS_PATH}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def _released_trees() -> list[tuple[str, ast.Module]]:
    trees = []
    for tag in _version_tags():
        source = _released_source(tag)
        if not source:
            continue
        try:
            trees.append((tag, ast.parse(source)))
        except SyntaxError:  # pragma: no cover - a tag we cannot read teaches nothing
            continue
    return trees


def _function(tree: ast.Module, name: str) -> ast.FunctionDef | None:
    return next(
        (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == name
        ),
        None,
    )


def _render(node: ast.expr) -> str | None:
    """Render a string expression, or None when it cannot be resolved."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts = [_render(value) for value in node.values]
        return None if any(part is None for part in parts) else "".join(parts)  # type: ignore[arg-type]
    if isinstance(node, ast.FormattedValue):
        return PLACEHOLDERS.get(ast.unparse(node.value))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _render(node.left), _render(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.Call)):
        return PLACEHOLDERS.get(ast.unparse(node))
    return None


_HOOK_GENERATORS = (
    "generate_hooks_config",
    "generate_codex_hooks_config",
    "generate_cursor_hooks_config",
    "install_gemini_cli_hooks",
)


def _released_hook_commands(
    trees: list[tuple[str, ast.Module]] | None = None,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return ``(commands, unresolved)``, both mapped to the tags involved.

    ``unresolved`` holds command expressions this file could not render, so an
    interpolation nobody taught it about is reported rather than skipped.
    ``trees`` defaults to the tagged releases.
    """
    found: dict[str, set[str]] = {}
    unresolved: dict[str, set[str]] = {}

    def _record(node: ast.expr, tag: str) -> None:
        rendered = _render(node)
        if rendered is None:
            unresolved.setdefault(ast.unparse(node), set()).add(tag)
        elif rendered != _PASSTHROUGH:
            found.setdefault(rendered, set()).add(tag)

    for tag, tree in _released_trees() if trees is None else trees:
        for name in _HOOK_GENERATORS:
            function = _function(tree, name)
            if function is None:
                continue
            for node in ast.walk(function):
                if isinstance(node, ast.Dict):
                    for key, value in zip(node.keys, node.values):
                        if isinstance(key, ast.Constant) and key.value == "command":
                            _record(value, tag)
                if isinstance(node, ast.Call):
                    for keyword in node.keywords:
                        if keyword.arg == "hook_command":
                            _record(keyword.value, tag)
    return found, unresolved


def _released_hook_matchers(
    trees: list[tuple[str, ast.Module]] | None = None,
) -> dict[str, set[str]]:
    """Map every released ``event -> matcher`` pair to the tags that wrote it.

    ``trees`` defaults to the tagged releases.
    """
    found: dict[str, set[str]] = {}
    for tag, tree in _released_trees() if trees is None else trees:
        for name in _HOOK_GENERATORS:
            function = _function(tree, name)
            if function is None:
                continue
            for node in ast.walk(function):
                if isinstance(node, ast.Dict):
                    for key, value in zip(node.keys, node.values):
                        if not isinstance(key, ast.Constant) or not isinstance(
                            key.value, str
                        ):
                            continue
                        if key.value not in skills._GENERATED_HOOK_MATCHERS:
                            continue
                        try:
                            groups = ast.literal_eval(value)
                        except (ValueError, TypeError, SyntaxError):
                            continue
                        if not isinstance(groups, list):
                            continue
                        for group in groups:
                            if isinstance(group, dict):
                                found.setdefault(
                                    f"{key.value}:{group.get('matcher')!r}", set()
                                ).add(tag)
                if isinstance(node, ast.Call):
                    keywords = {kw.arg: kw.value for kw in node.keywords}
                    if "matcher" not in keywords or "event_name" not in keywords:
                        continue
                    try:
                        event = ast.literal_eval(keywords["event_name"])
                        matcher = ast.literal_eval(keywords["matcher"])
                    except (ValueError, TypeError, SyntaxError):
                        continue
                    found.setdefault(f"{event}:{matcher!r}", set()).add(tag)
    return found


def _released_hook_bodies() -> dict[str, set[str]]:
    """Map every released pre-commit hook block to the tags that wrote it."""
    found: dict[str, set[str]] = {}
    for tag, tree in _released_trees():
        function = _function(tree, "install_git_hook")
        if function is None:
            continue
        for node in ast.walk(function):
            if not isinstance(node, ast.Assign):
                continue
            value = node.value
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                continue
            text = value.value
            if skills._GIT_HOOK_NOTE not in text:
                continue
            body = text.removeprefix("#!/bin/sh\n")
            found.setdefault(body, set()).add(tag)
    return found


def _released_server_entries() -> dict[str, set[str]]:
    """Map every released MCP entry shape (as repr) to the tags that wrote it."""
    found: dict[str, set[str]] = {}
    for tag, tree in _released_trees():
        for name in ("_detect_serve_command", "_build_server_entry"):
            function = _function(tree, name)
            if function is None:
                continue
            for node in ast.walk(function):
                # Releases up to v2.3.2 built the entry into a local and
                # returned the name; later ones return the literal.
                if isinstance(node, ast.Return) and node.value is not None:
                    values: list[ast.expr] = [node.value]
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    values = [node.value]
                elif isinstance(node, ast.Assign):
                    values = [node.value]
                else:
                    continue
                for value in values:
                    for entry in _entries_from_return(value):
                        found.setdefault(repr(sorted(entry.items())), set()).add(tag)
    return found


def _entries_from_return(value: ast.expr) -> list[dict]:
    """Turn one ``return`` in a released builder into concrete MCP entries."""
    if isinstance(value, ast.Tuple) and len(value.elts) == 2:
        command = _render(value.elts[0])
        try:
            args = ast.literal_eval(value.elts[1])
        except (ValueError, TypeError, SyntaxError):
            return []
        if command is None or not isinstance(args, list):
            return []
        return [
            {"command": command, "args": args},
            {"command": command, "args": args, "type": "stdio", "cwd": "/repo"},
            # OpenCode folds the whole command line into ``command``.
            {"type": "local", "command": [command, *args, "--repo", "/repo"]},
        ]
    if isinstance(value, ast.Dict):
        try:
            entry = ast.literal_eval(value)
        except (ValueError, TypeError, SyntaxError):
            return []
        if not isinstance(entry, dict) or "command" not in entry:
            return []
        return [entry, {**entry, "type": "stdio"}, {**entry, "env": []}]
    return []


# Run in a fresh Python with a release's own package first on ``sys.path``.
# Every block that release's ``_git_sync_hook_block`` writes, for the copy on
# PATH and for a copy named by its Python, as JSON.
_RENDER_SYNC_BLOCKS = """
import inspect, json, sys
sys.path.insert(0, sys.argv[1])
from code_review_graph import skills
render = skills._git_sync_hook_block
programs = [None]
if "program" in inspect.signature(render).parameters:
    programs = [skills._PATH_HOOK_PROGRAM, skills._HookProgram(sys.argv[2], sys.argv[3])]
print(json.dumps([
    render(name) if program is None else render(name, program)
    for name in skills._GIT_SYNC_HOOK_NAMES
    for program in programs
]))
"""


def _released_sync_blocks(tag: str, scratch: Path) -> list[str]:
    """Every sync block ``tag`` writes, or [] when it writes none."""
    archive = subprocess.run(
        ["git", "archive", "--format=tar", tag, "code_review_graph"],
        cwd=REPO_ROOT, capture_output=True, timeout=60, stdin=subprocess.DEVNULL,
    )
    if archive.returncode != 0:
        return []
    target = scratch / tag
    target.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(target, filter="data")
        else:  # pragma: no cover - Python 3.11 before 3.11.4
            tar.extractall(target)  # noqa: S202 - a tag of this repository
    result = subprocess.run(
        [
            sys.executable, "-I", "-c", _RENDER_SYNC_BLOCKS, str(target),
            f"[ -x {_RELEASED_PYTHON} ]", f"{_RELEASED_PYTHON} -P -m code_review_graph",
        ],
        capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, f"cannot render the sync blocks of {tag}: {result.stderr}"
    return json.loads(result.stdout)


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _require_tags() -> tuple[str, ...]:
    tags = _version_tags()
    if not tags:
        pytest.skip("no version tags in this checkout; cannot derive released shapes")
    return tags


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def test_recorded_hook_blocks_match_the_tags() -> None:
    """The frozen snapshot really is what the released tags contain."""
    _require_tags()
    derived = _released_hook_bodies()
    assert derived, "no pre-commit hook body could be read from any tag"
    assert set(derived) == set(RELEASED_GIT_HOOK_BODIES), (
        "the released pre-commit hook bodies have changed; update "
        "RELEASED_GIT_HOOK_BODIES and skills._LEGACY_GIT_HOOK_BLOCKS together"
    )


@pytest.mark.parametrize("body", RELEASED_GIT_HOOK_BODIES)
def test_every_released_hook_body_is_still_recognised(body: str) -> None:
    """Install upgrades it and uninstall removes it, for every release."""
    assert body in skills._known_git_hook_blocks(), (
        "a released pre-commit hook body is not recorded, so uninstall refuses "
        "to remove it and install cannot upgrade it"
    )
    hook = f"#!/bin/sh\necho user-hook\n{body}echo trailing\n"

    upgraded = skills._upgrade_git_hook_block(hook)
    assert upgraded is not None
    assert body not in upgraded
    assert skills._git_hook_block() in upgraded
    assert "echo user-hook" in upgraded and "echo trailing" in upgraded

    stripped, removed = uninstall._strip_git_hook_blocks(hook)
    assert removed is True
    assert skills._GIT_HOOK_NOTE not in stripped
    assert "echo user-hook" in stripped and "echo trailing" in stripped


def _check_sync_block_is_recognised(
    block: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Install upgrades it in place, uninstall removes it, and doctor knows it."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=30)
    hooks = repo / ".git" / "hooks"
    # A system-wide core.hooksPath must not send the hooks anywhere else.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(hooks))
    hooks.mkdir(exist_ok=True)
    # Any of the three files: install writes that file's own current block.
    name = "post-merge"
    hook = hooks / name
    hook.write_text(f"#!/bin/sh\necho user\n{block}echo trailing\n", encoding="utf-8")

    assert doctor._sync_block_waits(hook.read_text(encoding="utf-8")) == (
        "hook-sync" not in block
    )

    skills.install_git_sync_hooks(repo)
    text = hook.read_text(encoding="utf-8")
    assert text == (
        f"#!/bin/sh\necho user\n{skills._git_sync_hook_block(name)}echo trailing\n"
    ), "install did not replace the released block in place"
    assert not doctor._sync_block_waits(text)

    hook.write_text(f"#!/bin/sh\necho user\n{block}echo trailing\n", encoding="utf-8")
    uninstall._remove_git_sync_hooks(repo, uninstall.UninstallReport(), dry_run=False)
    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\necho user\necho trailing\n"


@needs_git
@pytest.mark.parametrize("release", sorted(RELEASED_GIT_SYNC_HOOK_BLOCKS))
def test_every_released_sync_block_is_still_recognised(
    release: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    block = RELEASED_GIT_SYNC_HOOK_BLOCKS[release]
    assert "update --quiet" in block
    _check_sync_block_is_recognised(block, tmp_path, monkeypatch)


def test_released_sync_blocks_are_recognised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read from the tags: the snapshot is real, and every block is still ours."""
    tags = _require_tags()
    rendered: dict[str, set[str]] = {}
    for tag in tags:
        if "_git_sync_hook_block" not in _released_source(tag):
            continue
        for block in _released_sync_blocks(tag, tmp_path):
            rendered.setdefault(block, set()).add(tag)
    assert rendered, "no sync hook block could be rendered from any tag"
    missing = {
        release for release, block in RELEASED_GIT_SYNC_HOOK_BLOCKS.items()
        if block not in rendered
    }
    assert missing == set(), "the frozen sync blocks differ from what the tags write"
    for index, block in enumerate(sorted(rendered)):
        _check_sync_block_is_recognised(block, tmp_path / f"block-{index}", monkeypatch)


def test_every_released_hook_command_is_recognised() -> None:
    _require_tags()
    commands, unresolved = _released_hook_commands()
    assert commands, "no hook command could be read from any tag"
    assert unresolved == {}, (
        "a released hook command interpolates something this file cannot "
        "render; add it to PLACEHOLDERS rather than letting it go unchecked"
    )
    unrecognised = {
        command: sorted(tags)
        for command, tags in commands.items()
        if not skills._is_generated_hook_command(command)
    }
    assert unrecognised == {}, (
        "a hook command a release wrote is no longer recognised, so reinstalling "
        "would leave it in place and add a second hook beside it"
    )


def test_every_released_hook_matcher_is_recorded() -> None:
    _require_tags()
    matchers = _released_hook_matchers()
    assert matchers, "no hook matcher could be read from any tag"
    missing = {
        pair: sorted(tags)
        for pair, tags in matchers.items()
        if ast.literal_eval(pair.split(":", 1)[1])
        not in skills._GENERATED_HOOK_MATCHERS.get(pair.split(":", 1)[0], frozenset())
    }
    assert missing == {}, (
        "a matcher a release filed its own hook group under is not recorded, so "
        "that group would never be replaced"
    )


def test_the_next_tag_reads_like_the_released_ones() -> None:
    """Once this source is tagged, the checks above read it like any release.

    Run them on it now, so a hook command built from something ``PLACEHOLDERS``
    does not list fails here, not on the first run after the tag. The tag may
    have four numbers, as v2.4.0.1 does; nothing here reads them. Needs no tags.
    """
    from code_review_graph import __version__

    source = (REPO_ROOT / SKILLS_PATH).read_text(encoding="utf-8")
    trees = [(f"v{__version__}", ast.parse(source))]

    commands, unresolved = _released_hook_commands(trees)
    assert commands, "no hook command could be read from this source"
    assert unresolved == {}, (
        "this source builds a hook command from something PLACEHOLDERS does not "
        "list; add it, or the released-command check fails once this is tagged"
    )
    assert [c for c in commands if not skills._is_generated_hook_command(c)] == []

    matchers = _released_hook_matchers(trees)
    assert matchers, "no hook matcher could be read from this source"
    assert [
        pair
        for pair in matchers
        if ast.literal_eval(pair.split(":", 1)[1])
        not in skills._GENERATED_HOOK_MATCHERS.get(pair.split(":", 1)[0], frozenset())
    ] == []


def test_every_released_server_entry_is_recognised() -> None:
    _require_tags()
    entries = _released_server_entries()
    assert entries, "no MCP entry shape could be read from any tag"
    unrecognised = {
        shape: sorted(tags)
        for shape, tags in entries.items()
        if not skills._is_generated_server_entry(dict(ast.literal_eval(shape)))
    }
    assert unrecognised == {}, (
        "an MCP entry shape a release wrote is no longer recognised, so a stale "
        "interpreter path or dead checkout would survive a reinstall"
    )


@pytest.mark.parametrize("platform", sorted(skills.PLATFORMS))
def test_the_entry_each_platform_writes_today_is_recognised(
    platform: str, tmp_path: Path
) -> None:
    """The next release has to replace what this one writes, so it must claim it.

    Needs no tags: it covers a platform no release has shipped yet, such as
    MiMo Code (#688), whose shape the tags cannot show.
    """
    spec = skills.PLATFORMS[platform]
    entry = skills._build_server_entry(spec, key=platform, repo_root=tmp_path)
    assert skills._is_generated_server_entry(entry), (
        f"{platform} writes {entry!r}, which a later install or uninstall would not "
        "recognise as its own"
    )


def test_every_released_serve_command_is_recognised_in_a_dsh_row() -> None:
    """A DeepSeek Harness row holds only ``command`` and ``args`` (PR #1101).

    So every command line a release has written must still mark the row as
    ours, or a reinstall after an upgrade would keep the old one.
    """
    from code_review_graph import dsh

    _require_tags()
    commands = {
        shape: tags
        for shape, tags in _released_server_entries().items()
        if set(dict(ast.literal_eval(shape))) == {"command", "args"}
        and isinstance(dict(ast.literal_eval(shape))["command"], str)
    }
    assert commands, "no command-and-args entry could be read from any tag"
    unrecognised = {
        shape: sorted(tags)
        for shape, tags in commands.items()
        if not dsh.is_generated_row(
            dsh.server_row(dict(ast.literal_eval(shape))), skills._is_generated_server_entry
        )
    }
    assert unrecognised == {}
