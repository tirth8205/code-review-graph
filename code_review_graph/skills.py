"""Claude Code skills and hooks auto-install.

Generates Claude Code agent skill files, hooks configuration, and
CLAUDE.md integration for seamless code-review-graph usage.
Also supports multi-platform MCP server installation and
Cursor hooks / OpenCode plugin generation.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, NamedTuple, Sequence

if TYPE_CHECKING:  # pragma: no cover - typing only
    # Moved to importlib.resources.abc in 3.11 and removed from importlib.abc
    # in 3.14. ``from __future__ import annotations`` keeps this out of the
    # runtime, so neither spelling has to be imported where it is deprecated.
    from importlib.resources.abc import Traversable

from . import install_plan, jsonc
from ._legacy_instructions import LEGACY_INSTRUCTION_SECTIONS
from .constants import PY310_CLI_ARGS, SAFE_PATH_CLI_ARGS, python_cli_args
from .git_runner import run_git

logger = logging.getLogger(__name__)


# --- Multi-platform MCP install ---


def _zed_settings_path() -> Path:
    """Return the Zed settings.json path for the current OS."""
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "Zed" / "settings.json"
    return Path.home() / ".config" / "zed" / "settings.json"


def _copilot_vscode_detected() -> bool:
    """Return whether a GitHub Copilot extension is installed for VS Code."""
    home = Path.home()
    extension_dirs = [
        home / ".vscode" / "extensions",
        home / ".vscode-insiders" / "extensions",
    ]

    system = platform.system()
    if system == "Darwin":
        for applications_dir in (Path("/Applications"), home / "Applications"):
            for app_name in (
                "Visual Studio Code.app",
                "Visual Studio Code - Insiders.app",
            ):
                extension_dirs.append(
                    applications_dir
                    / app_name
                    / "Contents"
                    / "Resources"
                    / "app"
                    / "extensions"
                )
    elif system == "Windows":
        for env_name in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
            if install_root := os.environ.get(env_name):
                for app_name in ("Microsoft VS Code", "Microsoft VS Code Insiders"):
                    extension_dirs.append(
                        Path(install_root)
                        / app_name
                        / "resources"
                        / "app"
                        / "extensions"
                    )
    elif system == "Linux":
        extension_dirs.extend(
            [
                Path("/usr/share/code/resources/app/extensions"),
                Path("/usr/share/code-insiders/resources/app/extensions"),
                Path("/usr/lib/code/resources/app/extensions"),
                Path("/opt/visual-studio-code/resources/app/extensions"),
                Path("/snap/code/current/usr/share/code/resources/app/extensions"),
            ]
        )

    for command in ("code", "code-insiders"):
        if executable := shutil.which(command):
            try:
                parents = Path(executable).resolve().parents[:6]
            except OSError:
                continue
            for parent in parents:
                extension_dirs.extend(
                    [
                        parent / "extensions",
                        parent / "resources" / "app" / "extensions",
                        parent / "Resources" / "app" / "extensions",
                    ]
                )

    for extensions_dir in dict.fromkeys(extension_dirs):
        try:
            extension_paths = list(extensions_dir.iterdir())
        except OSError:
            continue
        for extension_path in extension_paths:
            name = extension_path.name.lower()
            if name.startswith("github.copilot-"):
                return True
            if "copilot" not in name:
                continue
            try:
                manifest = json.loads(
                    (extension_path / "package.json").read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                continue
            if (
                str(manifest.get("publisher", "")).lower() == "github"
                and str(manifest.get("name", "")).lower()
                in {"copilot", "copilot-chat"}
            ):
                return True
    return False


def _xdg_config_home() -> Path:
    """Return ``$XDG_CONFIG_HOME``, or ``~/.config`` when it is not set."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return Path(xdg) if xdg else Path.home() / ".config"


def _app_data_dirs(app: str) -> list[Path]:
    """Return where a desktop app keeps its user data on this OS."""
    system = platform.system()
    if system == "Darwin":
        return [Path.home() / "Library" / "Application Support" / app]
    if system == "Windows":
        appdata = os.environ.get("APPDATA", "").strip()
        return [Path(appdata) / app] if appdata else []
    return [_xdg_config_home() / app]


def _xdg_data_home() -> Path:
    """Return ``$XDG_DATA_HOME``, or ``~/.local/share`` when it is not set."""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    return Path(xdg) if xdg else Path.home() / ".local" / "share"


def _claude_code_detected() -> bool:
    """Return whether Claude Code is on this machine, or this runs inside it."""
    if os.environ.get("CLAUDECODE", "").strip():
        return True
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if config_dir and Path(config_dir).expanduser().exists():
        return True
    home = Path.home()
    return (
        bool(shutil.which("claude"))
        or (home / ".claude").exists()
        or (home / ".claude.json").exists()
    )


def _opencode_detected() -> bool:
    """Return whether OpenCode is on PATH or has left a folder in the home folder.

    Its install script puts the program in ``~/.opencode/bin``, which a shell
    started before the install has not added to PATH yet, and OpenCode keeps
    its config and its data in the XDG folders on every OS.
    """
    if shutil.which("opencode"):
        return True
    return any(
        folder.exists()
        for folder in (
            Path.home() / ".opencode",
            _xdg_config_home() / "opencode",
            _xdg_data_home() / "opencode",
        )
    )


def _qoder_detected() -> bool:
    """Return whether the Qoder editor or its CLI is on this machine."""
    if shutil.which("qoder") or shutil.which("qodercli"):
        return True
    if (Path.home() / ".qoder").exists():
        return True
    if platform.system() == "Darwin" and any(
        (folder / "Qoder.app").exists()
        for folder in (Path("/Applications"), Path.home() / "Applications")
    ):
        return True
    return any(folder.exists() for folder in _app_data_dirs("Qoder"))


def _codebuddy_detected() -> bool:
    """Return whether CodeBuddy Code is on PATH or has a user config folder."""
    return bool(shutil.which("codebuddy")) or (Path.home() / ".codebuddy").exists()


def _hermes_home() -> Path:
    """Return the Hermes Agent home directory.

    Mirrors Hermes' own resolution order: the ``HERMES_HOME`` environment
    variable wins, otherwise the platform-native default (``%LOCALAPPDATA%\\hermes``
    on Windows, ``~/.hermes`` elsewhere).
    """
    override = os.environ.get("HERMES_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    if platform.system() == "Windows":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_appdata) if local_appdata else Path.home() / "AppData" / "Local"
        return base / "hermes"
    return Path.home() / ".hermes"


def _hermes_config_path() -> Path:
    """Return the Hermes Agent config file (``config.yaml``)."""
    return _hermes_home() / "config.yaml"


def _dsh_home() -> Path:
    """Return the DeepSeek Harness home, as DSH resolves it.

    ``DSH_HOME`` wins when it is not blank; otherwise ``~/.dsh`` on every
    platform (DSH's ``@deepseek-ai/dsh-home-paths``).
    """
    override = os.environ.get("DSH_HOME", "")
    if override.strip():
        return Path(override).expanduser()
    return Path.home() / ".dsh"


def _dsh_config_path() -> Path:
    """Return DSH's home-level patch layer, which every DSH profile applies."""
    return _dsh_home() / "cordis.patch.yml"


def _atomcode_home() -> Path:
    """Return AtomCode's home, as AtomCode resolves it.

    ``ATOMCODE_HOME`` wins unless it is empty, and is used exactly as written;
    otherwise ``~/.atomcode`` on every platform.
    """
    override = os.environ.get("ATOMCODE_HOME")
    return Path(override) if override else Path.home() / ".atomcode"


def _opencode_config_paths(repo_root: Path) -> tuple[Path, Path]:
    """Return both OpenCode project configs. OpenCode loads each one."""
    return repo_root / "opencode.jsonc", repo_root / "opencode.json"


def _opencode_config_path(repo_root: Path) -> Path:
    """Return OpenCode's existing project config, preferring JSONC."""
    for path in _opencode_config_paths(repo_root):
        if path.exists():
            return path
    return repo_root / "opencode.jsonc"


def _mimo_config_home() -> Path:
    """Return MiMo Code's global config folder.

    Mirrors MiMo's own lookup: ``$MIMOCODE_HOME/config`` when that is an
    absolute path, otherwise ``mimocode`` under ``$XDG_CONFIG_HOME``
    (default ``~/.config``).
    """
    mimo_home = os.environ.get("MIMOCODE_HOME", "").strip()
    if mimo_home and os.path.isabs(mimo_home):
        return Path(mimo_home) / "config"
    return _xdg_config_home() / "mimocode"


def _mimo_config_paths(repo_root: Path) -> tuple[Path, Path]:
    """Return both MiMo project configs, in the order MiMo Code loads them.

    MiMo reads ``.mimocode/mimocode.json`` and then ``.mimocode/mimocode.jsonc``,
    so an entry in either file is live.
    """
    config_dir = repo_root / ".mimocode"
    return config_dir / "mimocode.json", config_dir / "mimocode.jsonc"


def _mimo_config_path(repo_root: Path) -> Path:
    """Return the MiMo project config install writes to.

    An existing ``mimocode.jsonc`` wins, because MiMo loads it last.
    """
    json_path, jsonc_path = _mimo_config_paths(repo_root)
    return jsonc_path if jsonc_path.exists() else json_path


PLATFORMS: dict[str, dict[str, Any]] = {
    "codex": {
        "name": "Codex",
        "config_path": lambda root: _codex_home() / "config.toml",
        "key": "mcp_servers",
        # ``codex`` on PATH counts too: Codex makes its home folder only on its
        # first run, and install now writes Codex's hooks and skill only when
        # it finds Codex.
        "detect": lambda: bool(os.environ.get("CODEX_HOME", "").strip())
        or _codex_home().exists()
        or bool(shutil.which("codex")),
        "format": "toml",
        "needs_type": True,
    },
    "claude": {
        "name": "Claude Code",
        "config_path": lambda root: root / ".mcp.json",
        "key": "mcpServers",
        "detect": _claude_code_detected,
        "format": "object",
        "needs_type": True,
    },
    "cursor": {
        "name": "Cursor",
        "config_path": lambda root: root / ".cursor" / "mcp.json",
        "key": "mcpServers",
        "detect": lambda: (Path.home() / ".cursor").exists(),
        "format": "object",
        "needs_type": True,
    },
    "windsurf": {
        "name": "Windsurf",
        "config_path": lambda root: Path.home() / ".codeium" / "windsurf" / "mcp_config.json",
        "key": "mcpServers",
        "detect": lambda: (Path.home() / ".codeium" / "windsurf").exists(),
        "format": "object",
        "needs_type": False,
    },
    "zed": {
        "name": "Zed",
        "config_path": lambda root: _zed_settings_path(),
        "key": "context_servers",
        "detect": lambda: _zed_settings_path().parent.exists(),
        "format": "object",
        "needs_type": False,
    },
    "continue": {
        "name": "Continue",
        "config_path": lambda root: Path.home() / ".continue" / "config.json",
        "key": "mcpServers",
        "detect": lambda: (Path.home() / ".continue").exists(),
        "format": "array",
        "needs_type": True,
    },
    "opencode": {
        "name": "OpenCode",
        "config_path": _opencode_config_path,
        # Every file install may have written. Uninstall cleans each one.
        "config_paths": _opencode_config_paths,
        "key": "mcp",
        "detect": _opencode_detected,
        "format": "object",
        "needs_type": False,
    },
    "mimo": {
        "name": "MiMo Code",
        "config_path": _mimo_config_path,
        # Every file install may have written. Uninstall cleans each one.
        "config_paths": _mimo_config_paths,
        "key": "mcp",
        "detect": lambda: bool(shutil.which("mimo")) or _mimo_config_home().exists(),
        "format": "object",
        "needs_type": False,
    },
    "antigravity": {
        "name": "Antigravity",
        "config_path": lambda root: Path.home() / ".gemini" / "antigravity" / "mcp_config.json",
        "key": "mcpServers",
        "detect": lambda: (Path.home() / ".gemini" / "antigravity").exists(),
        "format": "object",
        "needs_type": False,
    },
    "gemini-cli": {
        "name": "Gemini CLI",
        "config_path": lambda root: root / ".gemini" / "settings.json",
        "key": "mcpServers",
        "detect": lambda: bool(shutil.which("gemini")) or (Path.home() / ".gemini").exists(),
        "format": "object",
        "needs_type": False,
    },
    "qwen": {
        "name": "Qwen Code",
        "config_path": lambda root: Path.home() / ".qwen" / "settings.json",
        "key": "mcpServers",
        "detect": lambda: (Path.home() / ".qwen").exists(),
        "format": "object",
        "needs_type": True,
    },
    "kiro": {
        "name": "Kiro",
        "config_path": lambda root: root / ".kiro" / "settings" / "mcp.json",
        "key": "mcpServers",
        "detect": lambda: (Path.home() / ".kiro").exists(),
        "format": "object",
        "needs_type": True,
    },
    "qoder": {
        "name": "Qoder",
        "config_path": lambda root: root / ".qoder" / "mcp.json",
        "key": "mcpServers",
        "detect": _qoder_detected,
        "format": "object",
        "needs_type": True,
    },
    "copilot": {
        "name": "GitHub Copilot",
        "config_path": lambda root: root / ".vscode" / "mcp.json",
        "key": "servers",
        "detect": _copilot_vscode_detected,
        "format": "object",
        "needs_type": True,
    },
    "copilot-cli": {
        "name": "GitHub Copilot CLI",
        "config_path": lambda root: Path.home() / ".copilot" / "mcp-config.json",
        # Copilot CLI reads "mcpServers"; releases before #616 wrote
        # "servers", which the client silently ignores.
        "key": "mcpServers",
        "legacy_keys": ("servers",),
        "detect": lambda: (Path.home() / ".copilot").exists(),
        "format": "object",
        "needs_type": True,
        # Validated with the released Copilot CLI in #658.
        "server_type": "local",
        "entry_fields": {"tools": ["*"]},
    },
    "hermes": {
        "name": "Hermes Agent",
        "config_path": lambda root: _hermes_config_path(),
        "key": "mcp_servers",
        "detect": lambda: _hermes_home().exists(),
        "format": "yaml",
        "needs_type": False,
    },
    "dsh": {
        "name": "DeepSeek Harness",
        "config_path": lambda root: _dsh_config_path(),
        # One ``insert`` operation in DSH's patch list, not a key in a mapping.
        "key": "insert",
        "detect": lambda: _dsh_home().exists(),
        "format": "dsh-patch",
        "needs_type": False,
    },
    "atomcode": {
        "name": "AtomCode",
        "config_path": lambda root: _atomcode_home() / "mcp.json",
        "key": "mcpServers",
        # AtomCode reads "servers" as another name for "mcpServers" and rejects
        # a file that has both, so install keeps the name the file already uses.
        "key_aliases": ("servers",),
        "detect": lambda: bool(shutil.which("atomcode")) or _atomcode_home().exists(),
        "format": "object",
        "needs_type": False,
    },
    "codebuddy": {
        "name": "CodeBuddy Code",
        "config_path": lambda root: root / ".mcp.json",
        "key": "mcpServers",
        "detect": _codebuddy_detected,
        "format": "object",
        "needs_type": True,
    },
}


def _codex_home() -> Path:
    """Return Codex's active state directory, honoring ``CODEX_HOME``."""

    from .codex_skill import codex_home

    return codex_home()


def _in_poetry_project() -> bool:
    """Return True when the running interpreter is a Poetry-managed virtualenv.

    Two signals are checked so that **both** ``poetry shell`` and ``poetry run``
    are detected:

    * ``POETRY_ACTIVE=1`` — set by ``poetry shell`` when the user activates the
      virtual environment interactively.
    * ``VIRTUAL_ENV`` containing ``"pypoetry"`` — set by **both** ``poetry shell``
      and ``poetry run`` because Poetry stores its virtualenvs under a path that
      includes the string ``pypoetry`` (e.g.
      ``~/.cache/pypoetry/virtualenvs/<name>`` on Linux/macOS or
      ``%LOCALAPPDATA%\\pypoetry\\Cache\\virtualenvs\\<name>`` on Windows).

    Checking only ``POETRY_ACTIVE`` would miss the ``poetry run`` case, which is
    the primary scenario described in issue #256.
    """
    if os.environ.get("POETRY_ACTIVE") == "1":
        return True
    virtual_env = os.environ.get("VIRTUAL_ENV", "")
    return bool(virtual_env) and "pypoetry" in virtual_env.lower()


def _in_uv_project() -> bool:
    """Return True if ``sys.executable`` lives inside a uv-managed project.

    A project is considered uv-managed when a ``uv.lock`` file exists in any
    ancestor directory of the running Python interpreter (stopping at the home
    directory to avoid false positives on system-wide installations).
    """
    exe = Path(sys.executable).resolve()
    home = Path.home()
    for parent in exe.parents:
        if (parent / "uv.lock").exists():
            return True
        # Stop searching once we reach the home directory or filesystem root
        if parent == home or parent == parent.parent:
            break
    return False


# uvx runs a tool it has not installed from a folder in uv's cache, named
# ``archive-v0`` or ``builds-v0`` after the cache layout version.
_UV_CACHE_ENV_RE = re.compile(r"\A(?:archive|builds)-v[0-9]+\Z")


def _running_from_uv_tool() -> bool:
    """Return True when this copy was started by ``uvx`` or installed by ``uv tool``.

    ``uv tool install`` leaves a ``uv-receipt.toml`` in the tool's environment.
    ``uvx`` without an installed tool runs from a folder in uv's cache. Either
    way, ``uvx code-review-graph`` starts this same copy again.
    """
    prefix = Path(sys.prefix)
    if (prefix / "uv-receipt.toml").is_file():
        return True
    return bool(_UV_CACHE_ENV_RE.match(prefix.parent.name))


def _detect_cli_launcher() -> list[str]:
    """Return the command line that runs the copy of ``code-review-graph`` running now.

    The MCP entry and every hook ``install`` writes start with it, so they
    all run the copy that ran ``install``, not whichever one is first on PATH.

    1. **Poetry** – ``POETRY_ACTIVE=1`` or ``VIRTUAL_ENV`` contains ``"pypoetry"``
       (``poetry shell`` and ``poetry run``), and ``poetry`` is on PATH
       → ``poetry run code-review-graph``
    2. **uv project** – ``UV_PROJECT_ENVIRONMENT`` is set, or a ``uv.lock``
       is found above ``sys.executable``, and ``uv`` is on PATH
       → ``uv run code-review-graph``
    3. **uvx or a uv tool** – this copy runs from ``uvx`` or ``uv tool install``,
       and ``uvx`` is on PATH → ``uvx code-review-graph``
    4. **Anything else** – the interpreter running now
       → ``sys.executable -P -m code_review_graph`` (see
       :func:`~code_review_graph.constants.python_cli_args`)

    Step 4 is always safe: ``sys.executable`` is the exact interpreter running
    this copy, in any virtual environment, conda env or system Python. ``-P``
    keeps the folder it starts in off ``sys.path``: MCP servers and hooks
    start in the repository being worked on, and a plain ``-m`` would import a
    ``code_review_graph`` package or any other module found there first. Up to
    2.4.0 step 3 picked ``uvx`` whenever it was on PATH, which could start an
    older ``uv tool`` copy than the one ``pip`` had just installed.
    """
    if _in_poetry_project() and shutil.which("poetry"):
        return ["poetry", "run", "code-review-graph"]
    if (os.environ.get("UV_PROJECT_ENVIRONMENT") or _in_uv_project()) and shutil.which("uv"):
        return ["uv", "run", "code-review-graph"]
    if _running_from_uv_tool() and shutil.which("uvx"):
        return ["uvx", "code-review-graph"]
    return [sys.executable, *python_cli_args()]


def _detect_serve_command() -> tuple[str, list[str]]:
    """Return ``(command, args)`` that launches ``code-review-graph serve``.

    It is :func:`_detect_cli_launcher` followed by ``serve``.
    """
    launcher = _detect_cli_launcher()
    return launcher[0], [*launcher[1:], "serve"]


def _build_server_entry(
    plat: dict[str, Any], key: str = "", repo_root: "Path | None" = None,
) -> dict[str, Any]:
    """Build the MCP server entry for a platform."""
    command, args = _detect_serve_command()
    if key in ("opencode", "mimo"):
        local_command = [command, *args]
        if repo_root is not None:
            local_command.extend(("--repo", str(repo_root)))
        return {"type": "local", "command": local_command}

    entry: dict[str, Any] = {"command": command, "args": args}
    if key in ("hermes", "dsh", "atomcode"):
        # No repo is pinned here, deliberately. Hermes Agent is a long-lived
        # assistant that moves between projects, and its stdio schema has no
        # ``cwd``, so a baked-in ``--repo`` would silently answer every
        # question about whichever repo happened to be installed from. Every
        # tool takes an explicit ``repo_root``; without a default, omitting it
        # fails loudly instead of returning another project's graph. DSH's
        # home-level patch layer applies to every profile and workspace, so
        # the same holds there; the server starts in the folder DSH was
        # started from. AtomCode's user-level file applies to every project
        # too: it ignores ``cwd`` and starts the server in the session's folder.
        return entry
    # Include cwd so the MCP server can find the graph database
    if repo_root is not None:
        entry["cwd"] = str(repo_root)
    if plat["needs_type"]:
        entry["type"] = plat.get("server_type", "stdio")
    entry.update(plat.get("entry_fields", {}))
    return entry


# Fields an MCP entry written by this project has ever carried. An entry
# holding anything else (``url``, ``disabled``, ``autoApprove``, ...) was
# shaped by hand and is never rewritten.
_GENERATED_ENTRY_FIELDS = frozenset(
    {"name", "type", "command", "args", "cwd", "tools", "env"}
)

# ``type`` values this project writes. A user pointing the same name at an
# ``sse`` or ``http`` transport wrote that entry themselves.
_GENERATED_ENTRY_TYPES = frozenset({"stdio", "local"})

# Every argument vector a release of this project has written after the
# launcher, mapped to the launcher basenames allowed to carry it. Matching the
# whole vector is the boundary: a hand-tuned
# ``uv run --project <path> code-review-graph serve`` (the shape the
# troubleshooting guide asks people to write) is not in this table, so the
# ``--project`` flag someone added survives a reinstall.
_GENERATED_SERVE_ARGV: dict[tuple[str, ...], frozenset[str]] = {
    # ``uvx code-review-graph serve``
    ("code-review-graph", "serve"): frozenset({"uvx"}),
    # ``code-review-graph serve``
    ("serve",): frozenset({"code-review-graph"}),
    # ``poetry run ...`` / ``uv run ...``
    ("run", "code-review-graph", "serve"): frozenset({"poetry", "uv"}),
    # ``<interpreter> -m code_review_graph serve``, before ``-P``
    ("-m", "code_review_graph", "serve"): frozenset({"python"}),
    # ``<interpreter> -P -m code_review_graph serve``
    (*SAFE_PATH_CLI_ARGS, "serve"): frozenset({"python"}),
    # ``<interpreter> -c <bootstrap> serve``, as 2.4.0.1 wrote it on Python 3.10
    (*PY310_CLI_ARGS, "serve"): frozenset({"python"}),
}

# ``python``, ``python3``, ``python3.12``, ``pythonw`` and nothing else.
_PYTHON_LAUNCHER_RE = re.compile(r"\Apythonw?[0-9]*(?:\.[0-9]+)*\Z")


def _launcher_basename(token: str) -> str:
    """Return the bare program name of a command token, without ``.exe``."""
    name = token.replace("\\", "/").rsplit("/", 1)[-1]
    if name.lower().endswith(".exe"):
        name = name[: -len(".exe")]
    return name


def _entry_command_tokens(entry: dict[str, Any]) -> list[str] | None:
    """Flatten an MCP entry's command and args into one token list."""
    command = entry.get("command")
    if isinstance(command, str):
        tokens = [command]
    elif isinstance(command, list) and all(isinstance(item, str) for item in command):
        tokens = list(command)
    else:
        return None
    args = entry.get("args", [])
    if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
        return None
    return tokens + args


def _is_generated_server_entry(entry: Any) -> bool:
    """Return True when ``entry`` is an MCP registration this project wrote.

    Recognition is by the exact shapes this project emits, not by equality with
    the entry the running version would write: an older release pinned an
    absolute interpreter path and a checkout that no longer exists, and exactly
    that entry has to be replaced rather than kept. Everything else under our
    name -- a field this project never writes, a transport it never uses, a
    command line someone tuned by hand -- counts as the user's own and is left
    alone. Mentioning ``code-review-graph`` somewhere on the command line is
    not enough; the whole argument vector has to be one this project wrote.
    """
    if not isinstance(entry, dict):
        return False
    if not set(entry) <= _GENERATED_ENTRY_FIELDS:
        return False
    if "type" in entry and entry["type"] not in _GENERATED_ENTRY_TYPES:
        return False
    if "tools" in entry and entry["tools"] != ["*"]:
        return False
    if "env" in entry and entry["env"] not in ([], {}):
        # Releases before #616 wrote ``env: []`` for OpenCode; anything else in
        # ``env`` is a value the user put there.
        return False
    tokens = _entry_command_tokens(entry)
    if not tokens:
        return False
    launcher, rest = tokens[0], tuple(tokens[1:])
    # The only tail any release has appended is the repo pin (OpenCode folds
    # the whole command line into ``command``).
    if len(rest) >= 2 and rest[-2] == "--repo":
        rest = rest[:-2]
    launchers = _GENERATED_SERVE_ARGV.get(rest)
    if launchers is None:
        return False
    name = _launcher_basename(launcher)
    if "python" in launchers:
        return bool(_PYTHON_LAUNCHER_RE.match(name))
    return name in launchers


def _report_user_owned_entry(config_path: Path, label: str = "") -> None:
    """Say that a hand-written entry under our name was deliberately kept."""
    prefix = f"  {label}: " if label else "  "
    print(
        f"{prefix}{config_path} holds a hand-written 'code-review-graph' entry "
        f"— leaving it as it is."
    )


def _warn_legacy_opencode_config(repo_root: Path) -> None:
    """Warn without modifying the obsolete Cursor-shaped OpenCode config."""
    legacy = repo_root / ".opencode.json"
    if not legacy.exists():
        return
    try:
        parsed = json.loads(
            _strip_jsonc(legacy.read_text(encoding="utf-8", errors="replace"))
        )
    except (json.JSONDecodeError, OSError):
        return
    if not isinstance(parsed, dict):
        return
    servers = parsed.get("mcpServers")
    if isinstance(servers, dict) and "code-review-graph" in servers:
        print(
            f"  OpenCode: legacy config found at {legacy}; leaving it unchanged. "
            "OpenCode now reads opencode.json or opencode.jsonc with a top-level "
            "'mcp' setting."
        )


def _format_toml_value(value: Any) -> str:
    """Format a primitive Python value as TOML."""
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(_format_toml_value(item) for item in value) + "]"
    raise TypeError(f"Unsupported TOML value: {type(value)!r}")


def _toml_header_matches(line: str, table_path: tuple[str, ...]) -> bool:
    """Return whether ``line`` opens the TOML table named by ``table_path``."""
    stripped = line.strip()
    if not stripped.startswith("[") or not stripped.endswith("]"):
        return False
    if stripped.startswith("[["):
        return False  # array of tables: never what this project writes
    parts = [part.strip().strip('"').strip("'") for part in stripped[1:-1].split(".")]
    return tuple(parts) == table_path


def _toml_table_span(lines: list[str], table_path: tuple[str, ...]) -> tuple[int, int] | None:
    """Return the ``(start, end)`` line span of a TOML table, or None.

    ``end`` stops just past the table's last key line. The trailing run of
    comment and blank lines before the next table header is deliberately left
    outside the span: in TOML a comment sitting above ``[next.table]`` belongs
    to that table, and swallowing it into the replaced region silently deletes
    something the user wrote (``# DO NOT REMOVE`` above an unrelated server,
    or a free-standing note at the end of the file). This project never writes
    a comment inside its own table, so nothing of ours is stranded by stopping
    early.
    """
    start = None
    for index, line in enumerate(lines):
        if _toml_header_matches(line, table_path):
            start = index
            break
    if start is None:
        return None
    end = start + 1
    last_content = end
    while end < len(lines):
        stripped = lines[end].strip()
        if stripped.startswith("["):
            break
        if stripped and not stripped.startswith("#"):
            last_content = end + 1
        end += 1
    return start, last_content


def _merge_toml_mcp_server(
    config_path: Path,
    server_name: str,
    server_entry: dict[str, Any],
    dry_run: bool = False,
) -> bool | None:
    """Write a Codex MCP server table without clobbering the rest of the file.

    An entry a previous release wrote is replaced in place rather than treated
    as up to date, so a stale absolute interpreter path or a dead ``cwd`` does
    not survive a reinstall. A hand-written entry is never rewritten.

    Returns True when the file was (or would be) modified, False when no edit
    is needed, and None when the edit was refused -- because it would lose
    data, or because the table belongs to the user and only they can change it.
    """
    table_path = ("mcp_servers", server_name)
    section_lines = [f"[mcp_servers.{server_name}]"]
    for key, value in server_entry.items():
        section_lines.append(f"{key} = {_format_toml_value(value)}")
    section = "\n".join(section_lines) + "\n"

    existing = ""
    if install_plan.exists(config_path):
        existing = install_plan.read_text(config_path, encoding="utf-8")

    lines = existing.splitlines(keepends=True)
    span = _toml_table_span(lines, table_path)
    if existing:
        current: Any = None
        parsed_ok = False
        try:
            parsed = tomllib.loads(existing)
        except tomllib.TOMLDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            parsed_ok = True
            table = parsed.get("mcp_servers")
            if isinstance(table, dict):
                current = table.get(server_name)
        if not parsed_ok:
            # Unparseable TOML: only the header tells us anything, so do the
            # conservative thing and never edit a table we cannot read.
            if span is not None:
                return False
        elif current is not None:
            if current == server_entry:
                return False
            if not _is_generated_server_entry(current):
                # Not ours to rewrite, and not something to claim as installed.
                _report_user_owned_entry(config_path)
                return None
            if span is None:
                print(
                    f"  {config_path}: the existing [mcp_servers.{server_name}] table "
                    f"could not be located for replacement — left unchanged."
                )
                return None
            if dry_run:
                return True
            start, end = span
            install_plan.write_text(
                config_path, "".join(lines[:start]) + section + "".join(lines[end:])
            )
            return True

    if dry_run:
        return True

    prefix = ""
    if existing:
        prefix = existing if existing.endswith("\n") else existing + "\n"
        if not prefix.endswith("\n\n"):
            prefix += "\n"
    install_plan.write_text(config_path, prefix + section)
    return True


def _yaml_section_bounds(lines: list[str], key: str) -> tuple[int, int] | None:
    """Return ``(header_index, end_index)`` for a top-level block mapping ``key``.

    ``end_index`` is the index just past the last line belonging to the block
    (blank lines and comments trailing the block are excluded so an insertion
    lands inside it). Returns ``None`` when the key is absent or is not a
    block mapping (e.g. ``key: {}`` written in flow style).
    """
    header = None
    for index, line in enumerate(lines):
        if line.startswith((" ", "\t", "#")) or not line.strip():
            continue
        name, sep, value = line.partition(":")
        if sep and name.strip() == key:
            if value.strip() and not value.strip().startswith("#"):
                return None  # inline/flow value — refuse to edit
            header = index
            break
    if header is None:
        return None
    end = header + 1
    last_content = header + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line.startswith((" ", "\t")):
            break
        if line.strip() and not line.lstrip().startswith("#"):
            last_content = end + 1
        end += 1
    return header, last_content


def _yaml_block_indent(lines: list[str], start: int, end: int) -> int:
    """Return the child indentation used inside a block, defaulting to 2."""
    for line in lines[start:end]:
        stripped = line.lstrip()
        if stripped and not stripped.startswith("#"):
            return len(line) - len(stripped)
    return 2


def _yaml_child_bounds(
    lines: list[str], start: int, end: int, name: str
) -> tuple[int, int] | None:
    """Return the line span of the child mapping ``name`` inside a block.

    Only a child written at the block's own indentation is matched, and the
    span runs to the last line indented deeper than it, so replacing the span
    cannot swallow a sibling entry.
    """
    indent = _yaml_block_indent(lines, start, end)
    header = None
    for index in range(start, min(end, len(lines))):
        line = lines[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(line) - len(line.lstrip()) != indent:
            continue
        key, sep, _value = stripped.partition(":")
        if sep and key.strip().strip('"').strip("'") == name:
            header = index
            break
    if header is None:
        return None
    cursor = header + 1
    last_content = cursor
    while cursor < min(end, len(lines)):
        line = lines[cursor]
        if line.strip() and (len(line) - len(line.lstrip())) <= indent:
            break
        if line.strip() and not line.lstrip().startswith("#"):
            last_content = cursor + 1
        cursor += 1
    return header, last_content


def _merge_yaml_mcp_server(
    config_path: Path,
    server_key: str,
    server_name: str,
    server_entry: dict[str, Any],
    dry_run: bool = False,
) -> bool | None:
    """Add an MCP server to a YAML config without reformatting the rest.

    The file is edited as text rather than round-tripped through a YAML
    dumper: Hermes' ``config.yaml`` is hand-edited and full of comments,
    anchors, and deliberate ordering that a dump would destroy. The parsed
    document is only used to decide *whether* an edit is needed, and the
    result is re-parsed before writing so a malformed edit is never saved.

    Returns True when the file was (or would be) modified, False when the
    entry is already present, and None when the edit was refused -- to avoid
    data loss, or because the entry belongs to the user (the reason is
    printed).
    """
    import yaml  # type: ignore[import-untyped]

    raw = ""
    replacing = False
    if install_plan.exists(config_path):
        raw = install_plan.read_text(config_path, encoding="utf-8", errors="replace")
        try:
            parsed = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            print(
                f"  {config_path} contains unparseable YAML ({exc.__class__.__name__})"
                f" — skipping to avoid data loss. Please add the MCP config manually."
            )
            return None
        if parsed is not None and not isinstance(parsed, dict):
            print(
                f"  {config_path} is valid YAML but not a top-level mapping "
                f"({type(parsed).__name__}) — skipping to avoid data loss. "
                f"Please add the MCP config manually."
            )
            return None
        existing_servers = (parsed or {}).get(server_key)
        if existing_servers is not None and not isinstance(existing_servers, dict):
            print(
                f"  {config_path} setting {server_key!r} is "
                f"{type(existing_servers).__name__}; expected a mapping — "
                f"skipping to avoid data loss."
            )
            return None
        if isinstance(existing_servers, dict) and server_name in existing_servers:
            current = existing_servers[server_name]
            if current == server_entry:
                return False
            if not _is_generated_server_entry(current):
                # Not ours to rewrite, and not something to claim as installed.
                _report_user_owned_entry(config_path)
                return None
            replacing = True

    lines = raw.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"

    bounds = _yaml_section_bounds(lines, server_key)
    if bounds is None and raw and server_key in (yaml.safe_load(raw) or {}):
        # The key exists but is not an editable block mapping (flow style).
        print(
            f"  {config_path} setting {server_key!r} is not a block mapping — "
            f"skipping to avoid data loss. Please add the MCP config manually."
        )
        return None

    body = yaml.safe_dump(
        {server_name: server_entry},
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    )
    if bounds is None:
        indent = 2
        prefix = "" if not lines or lines[-1].strip() == "" else "\n"
        block = prefix + f"{server_key}:\n" + _indent_block(body, indent)
        new_lines = lines + [block]
    else:
        header, insert_at = bounds
        indent = _yaml_block_indent(lines, header + 1, insert_at)
        child = (
            _yaml_child_bounds(lines, header + 1, insert_at, server_name)
            if replacing
            else None
        )
        if replacing and child is None:
            print(
                f"  {config_path}: the existing {server_name!r} entry could not be "
                f"located for replacement — left unchanged."
            )
            return None
        if child is None:
            new_lines = lines[:insert_at] + [_indent_block(body, indent)] + lines[insert_at:]
        else:
            child_start, child_end = child
            new_lines = (
                lines[:child_start] + [_indent_block(body, indent)] + lines[child_end:]
            )

    rewritten = "".join(new_lines)
    try:
        reparsed = yaml.safe_load(rewritten)
    except yaml.YAMLError as exc:  # pragma: no cover - defensive validation
        print(
            f"  {config_path}: safe YAML edit failed "
            f"({exc.__class__.__name__}) — left unchanged."
        )
        return None
    written = (reparsed.get(server_key) or {}) if isinstance(reparsed, dict) else {}
    if not isinstance(written, dict) or written.get(server_name) != server_entry:
        print(f"  {config_path}: safe YAML edit did not take effect — left unchanged.")
        return None

    if not dry_run:
        install_plan.write_text(config_path, rewritten)
    return True


def _merge_dsh_patch_server(config_path: Path, server_entry: dict[str, Any]) -> bool | None:
    """Add the MCP client row to DSH's home patch layer, keeping the rest as it is.

    Same contract as :func:`_merge_yaml_mcp_server`: True when the file was
    (or, in a plan, would be) changed, False when the row is already there,
    None when the edit was refused (the reason is printed).
    """
    from . import dsh

    raw = ""
    row = dsh.server_row(server_entry)
    try:
        if install_plan.exists(config_path):
            try:
                raw = install_plan.read_text(config_path, encoding="utf-8")
            except UnicodeDecodeError as exc:
                # Writing a replaced character back would corrupt the file.
                raise dsh.PatchError("it is not UTF-8") from exc
        document, found = dsh.find_owned(raw)
        replace: int | None = None
        if found:
            op_index, row_index = found[0]
            current = document[op_index]["insert"][row_index]
            owned = (
                len(found) == 1
                and dsh.removable(document, found) == op_index
                and dsh.is_generated_row(current, _is_generated_server_entry)
            )
            if not owned:
                # Not ours to rewrite, and not something to claim as installed.
                _report_user_owned_entry(config_path)
                return None
            if current == row:
                return False
            replace = op_index
        rewritten = dsh.with_row(raw, row, replace)
    except dsh.PatchError as exc:
        print(
            f"  {config_path}: {exc} — skipping to avoid data loss. "
            f"Please add the MCP config manually."
        )
        return None
    install_plan.write_text(config_path, rewritten)
    return True


def _indent_block(text: str, indent: int) -> str:
    """Indent every non-empty line of ``text`` by ``indent`` spaces."""
    pad = " " * indent
    return "".join(
        f"{pad}{line}" if line.strip() else line
        for line in text.splitlines(keepends=True)
    )


def _strip_jsonc(text: str) -> str:
    """Strip JSONC comments and trailing commas without corrupting string values.

    Editors like Zed accept non-standard JSON (``//`` and ``/* */`` comments,
    trailing commas). To merge such a config we must reduce it to strict JSON
    first. A naive regex pass cannot tell structure from data: it would delete a
    comma inside ``"foo, bar"`` or truncate a ``"https://..."`` URL at the
    ``//``. This walks the text character by character, tracking whether we are
    inside a double-quoted string (respecting ``\\`` escapes), and only removes
    comments and trailing commas that appear in structural position. Content
    inside string values is preserved verbatim. (GH #553)
    """

    def _skip_comment(s: str, idx: int) -> int | None:
        """If a comment starts at ``idx``, return the index just past it."""
        if s[idx] != "/" or idx + 1 >= len(s):
            return None
        nxt = s[idx + 1]
        if nxt == "/":
            idx += 2
            while idx < len(s) and s[idx] != "\n":
                idx += 1
            return idx
        if nxt == "*":
            idx += 2
            while idx + 1 < len(s) and not (s[idx] == "*" and s[idx + 1] == "/"):
                idx += 1
            return idx + 2  # consume the closing */ (or run off the end if unterminated)
        return None

    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])  # escaped char is data, never a delimiter
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        # Outside a string.
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        past = _skip_comment(text, i)
        if past is not None:
            i = past
            continue
        if ch == ",":
            # Trailing comma if the next significant char (skipping whitespace
            # and comments) closes an object or array.
            j = i + 1
            while j < n:
                if text[j] in " \t\r\n":
                    j += 1
                    continue
                past = _skip_comment(text, j)
                if past is not None:
                    j = past
                    continue
                break
            if j < n and text[j] in "}]":
                i += 1  # drop the trailing comma
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _splice_commented_config(
    raw: str,
    server_key: str,
    server_entry: dict[str, Any] | None,
    removals: list[tuple[str, ...]],
    *,
    array_format: bool,
    document: dict[str, Any],
) -> str | None:
    """Apply this install's edits to a JSONC file without losing its comments.

    Parsing a commented config, mutating the dict and dumping it back deletes
    every comment and every hand-made formatting choice in the file, which is a
    silent loss of something the user wrote. Only the members this install
    actually touches are spliced into the original text; everything else is
    copied through byte for byte.

    Returns None when the edit cannot be expressed as a splice, so the caller
    can leave the file alone instead of flattening it. Array-shaped configs
    (Continue) are refused for the same reason: this project has no positional
    splice for them.
    """
    try:
        if not jsonc.tokenize(raw):
            # Comments but no JSON document yet (#344). A JSONC file may open
            # with comments, so keep them above the config we write.
            body = json.dumps(document, indent=2, ensure_ascii=False)
            return raw.rstrip("\n") + "\n" + body + "\n"
        if array_format:
            return None
        text = jsonc.remove_paths(raw, removals) if removals else raw
        if server_entry is None:
            return text
        try:
            return jsonc.set_member(text, (server_key, "code-review-graph"), server_entry)
        except KeyError:
            return jsonc.set_member(text, (server_key,), {"code-review-graph": server_entry})
    except (ValueError, KeyError, IndexError, RecursionError):
        return None


def platforms_for_target(repo_root: Path, target: str) -> dict[str, dict[str, Any]]:
    """Return the platforms whose MCP config ``install`` writes for ``target``.

    ``"all"`` means every detected platform, plus Kiro when the repository has
    a ``.kiro`` folder. An unknown name gives an empty mapping.
    """
    if target == "all":
        selected = {k: v for k, v in PLATFORMS.items() if v["detect"]()}
        # Workspace-level Kiro detection
        if "kiro" not in selected and (repo_root / ".kiro").is_dir():
            selected["kiro"] = PLATFORMS["kiro"]
        return selected
    if target in PLATFORMS:
        return {target: PLATFORMS[target]}
    return {}


def selected_platforms(repo_root: Path, target: str) -> frozenset[str]:
    """Return the platform keys ``install`` writes anything for.

    A named platform is written whether or not it is found here. ``"all"``
    means the platforms found on this machine (see :func:`platforms_for_target`).
    Skills, hooks and instruction files follow the same selection as the MCP
    entries, so nothing is written for a tool that is not there.
    """
    return frozenset(platforms_for_target(repo_root, target))


def install_platform_configs(
    repo_root: Path,
    target: str = "all",
    dry_run: bool = False,
    platforms: Iterable[str] | None = None,
) -> list[str]:
    """Install MCP config for one or all detected platforms.

    Args:
        repo_root: Project root directory.
        target: Platform key or "all".
        dry_run: If True, print what would be done without writing. Inside an
            active :func:`install_plan.planning` block the would-be writes go
            into that plan, so the caller can show them.
        platforms: With ``target="all"``, the keys already worked out by
            :func:`selected_platforms`, so detection runs once per install.

    Returns:
        List of platform names that were configured.
    """
    if dry_run and install_plan.active() is None:
        with install_plan.planning():
            return _install_platform_configs(repo_root, target, True, platforms)
    return _install_platform_configs(repo_root, target, dry_run, platforms)


def _install_platform_configs(
    repo_root: Path, target: str, dry_run: bool, platforms: Iterable[str] | None = None
) -> list[str]:
    """Do the work of :func:`install_platform_configs`.

    Writes go through :mod:`install_plan`, so under a dry run (always inside a
    plan here) they are held in memory and shown, never written.
    """
    shared_aliases: dict[str, tuple[str, ...]] = {}
    if target == "all":
        if platforms is None:
            platforms_to_install = platforms_for_target(repo_root, target)
        else:
            chosen = set(platforms)
            platforms_to_install = {k: v for k, v in PLATFORMS.items() if k in chosen}

        # Claude Code and CodeBuddy intentionally share the official project
        # .mcp.json/mcpServers contract. Process that exact pair once, but do
        # not deduplicate arbitrary clients merely because a config path
        # happens to match: their keys or entry schemas may differ.
        claude = platforms_to_install.get("claude")
        codebuddy = platforms_to_install.get("codebuddy")
        if claude is not None and codebuddy is not None:
            same_contract = (
                claude["config_path"](repo_root) == codebuddy["config_path"](repo_root)
                and all(
                    claude[field] == codebuddy[field]
                    for field in ("key", "format", "needs_type")
                )
            )
            if same_contract:
                shared_aliases["claude"] = ("codebuddy",)
                del platforms_to_install["codebuddy"]
    else:
        if target not in PLATFORMS:
            logger.error("Unknown platform: %s", target)
            return []
        platforms_to_install = {target: PLATFORMS[target]}

    configured: list[str] = []

    def _record_configured(key: str, plat: dict[str, Any]) -> None:
        configured.append(plat["name"])
        configured.extend(PLATFORMS[alias]["name"] for alias in shared_aliases.get(key, ()))

    for key, plat in platforms_to_install.items():
        if key == "opencode":
            _warn_legacy_opencode_config(repo_root)
        config_path: Path = plat["config_path"](repo_root)
        shown = install_plan.display_path(config_path, repo_root)
        server_key = plat["key"]
        server_entry = _build_server_entry(plat, key=key, repo_root=repo_root)

        if plat["format"] in ("toml", "yaml", "dsh-patch"):
            if plat["format"] == "toml":
                changed = _merge_toml_mcp_server(
                    config_path,
                    "code-review-graph",
                    server_entry,
                )
            elif plat["format"] == "dsh-patch":
                changed = _merge_dsh_patch_server(config_path, server_entry)
            else:
                changed = _merge_yaml_mcp_server(
                    config_path,
                    server_key,
                    "code-review-graph",
                    server_entry,
                )
            if changed is None:
                # Refused to avoid data loss; the reason was already printed.
                continue
            if not changed:
                print(f"  {plat['name']}: already configured in {shown}")
                _record_configured(key, plat)
                continue
            if dry_run:
                print(f"  [dry-run] {plat['name']}: would write {shown}")
            else:
                print(f"  {plat['name']}: configured {shown}")
            _record_configured(key, plat)
            continue

        # Read existing config
        existing: dict[str, Any] = {}
        raw = ""
        if install_plan.exists(config_path):
            raw = install_plan.read_text(config_path, encoding="utf-8", errors="replace")
            # Strip comments and trailing commas (JSONC compat for editors like
            # Zed that allow non-standard JSON) without corrupting string values.
            stripped = _strip_jsonc(raw)
            if not stripped.strip():
                # An empty (or comment-only) file is a valid empty config,
                # not a parse failure — proceed and write a fresh one rather
                # than mis-flagging it "unparseable" and skipping. See #344.
                existing = {}
            else:
                try:
                    parsed = json.loads(stripped)
                except (json.JSONDecodeError, OSError):
                    print(f"  {plat['name']}: {config_path} contains "
                          f"unparseable JSON — skipping to avoid data loss. "
                          f"Please add the MCP config manually.")
                    continue
                if not isinstance(parsed, dict):
                    # Valid JSON, but the top level is a list/scalar rather
                    # than an object. Writing our server object would clobber
                    # the user's data, and the ``.get()`` calls below would
                    # raise AttributeError. Refuse and skip. See #344.
                    print(f"  {plat['name']}: {config_path} is valid JSON but "
                          f"not a top-level object "
                          f"({type(parsed).__name__}) — skipping to avoid "
                          f"data loss. Please add the MCP config manually.")
                    continue
                existing = parsed

        names_in_use = [
            name for name in (server_key, *plat.get("key_aliases", ())) if name in existing
        ]
        if len(names_in_use) > 1:
            print(
                f"  {plat['name']}: {config_path} has both {names_in_use[0]!r} and "
                f"{names_in_use[1]!r}, which {plat['name']} rejects — left unchanged. "
                f"Please merge them into {server_key!r} and run install again."
            )
            continue
        if names_in_use:
            server_key = names_in_use[0]

        expected_container = list if plat["format"] == "array" else dict
        if server_key in existing and not isinstance(
            existing[server_key], expected_container
        ):
            expected_name = "array" if expected_container is list else "object"
            actual_name = type(existing[server_key]).__name__
            print(
                f"  {plat['name']}: {config_path} setting {server_key!r} "
                f"is {actual_name}; expected a JSON {expected_name} — "
                f"skipping to avoid data loss. Please repair that setting "
                f"or add the MCP config manually."
            )
            continue

        # Paths this write removes, recorded so a commented file can be
        # spliced instead of re-serialised.
        removals: list[tuple[str, ...]] = []
        wrote_entry = False

        if plat["format"] == "array":
            arr = existing.get(server_key, [])
            arr_entry = {"name": "code-review-graph", **server_entry}
            ours = [
                index
                for index, item in enumerate(arr)
                if isinstance(item, dict) and item.get("name") == "code-review-graph"
            ]
            if ours:
                current = arr[ours[0]]
                if not _is_generated_server_entry(current):
                    # Not ours to rewrite, so not ours to claim as installed.
                    _report_user_owned_entry(config_path, plat["name"])
                    continue
                if len(ours) == 1 and current == arr_entry:
                    print(f"  {plat['name']}: already configured in {shown}")
                    _record_configured(key, plat)
                    continue
                # Replace the first registration and drop any duplicates an
                # older release stacked up beside it.
                duplicates = set(ours[1:])
                arr = [
                    arr_entry if index == ours[0] else item
                    for index, item in enumerate(arr)
                    if index not in duplicates
                ]
            else:
                arr = [*arr, arr_entry]
            existing[server_key] = arr
            wrote_entry = True
        else:
            # Remove entries written under keys the client never read, then
            # install the validated entry under the current key.
            migrated = False
            for legacy_key in plat.get("legacy_keys", ()):
                legacy = existing.get(legacy_key)
                if (
                    isinstance(legacy, dict)
                    and "code-review-graph" in legacy
                ):
                    del legacy["code-review-graph"]
                    removals.append((legacy_key, "code-review-graph"))
                    if not legacy:
                        del existing[legacy_key]
                        removals[-1] = (legacy_key,)
                    migrated = True
            servers = existing.get(server_key, {})
            current = servers.get("code-review-graph")
            user_owned = current is not None and not _is_generated_server_entry(current)
            if user_owned:
                # Someone wrote this entry themselves; it is not ours to rewrite.
                _report_user_owned_entry(config_path, plat["name"])
                if not migrated:
                    continue
            elif current == server_entry and not migrated:
                print(f"  {plat['name']}: already configured in {shown}")
                _record_configured(key, plat)
                continue
            else:
                servers["code-review-graph"] = server_entry
                existing[server_key] = servers
                wrote_entry = True

        # Re-serialising a commented config deletes every comment in it, so a
        # commented file is spliced instead. A dry run shows the same splice.
        spliced: str | None = None
        if jsonc.has_comments(raw):
            spliced = _splice_commented_config(
                raw,
                server_key,
                server_entry if wrote_entry else None,
                removals,
                array_format=plat["format"] == "array",
                document=existing,
            )
            if spliced is None:
                print(
                    f"  {plat['name']}: {config_path} keeps comments that this "
                    f"installer cannot preserve through an edit — left "
                    f"unchanged. Please add the MCP config manually."
                )
                continue

        install_plan.write_text(
            config_path,
            spliced
            if spliced is not None
            else json.dumps(existing, indent=2, ensure_ascii=False) + "\n",
        )
        if dry_run:
            print(f"  [dry-run] {plat['name']}: would write {shown}")
        else:
            print(f"  {plat['name']}: configured {shown}")

        if wrote_entry:
            _record_configured(key, plat)

    return configured


# --- Skill file contents ---

_SKILLS: dict[str, dict[str, str]] = {
    "explore-codebase.md": {
        "name": "explore-codebase",
        "description": "Navigate and understand codebase structure using the knowledge graph",
        "body": (
            "## Explore Codebase\n\n"
            "Use the code-review-graph MCP tools to find your way around the codebase.\n\n"
            "### Steps\n\n"
            "1. Call `get_architecture_overview_tool` for the community structure. Call "
            "`list_communities_tool`, then `get_community_tool`, only for the modules you need.\n"
            "2. Call `semantic_search_nodes_tool` to find a function or class by name or keyword. "
            "Pass `include_source=True, expand_neighbors=True` to get the code of the hits and "
            "their direct callers and callees, so you need not open the files. Leave "
            "`detail_level` at its default for this call: `minimal` drops the source.\n"
            "3. Call `query_graph_tool` with `callers_of`, `callees_of` or `imports_of` to trace "
            "relationships. `children_of` on a file lists its functions and classes, and "
            "`path_to` with `to` shows how one symbol reaches another.\n"
            "4. Call `list_flows_tool`, then `get_flow_tool` for one flow, to follow an execution "
            "path.\n"
            "5. Call `find_large_functions_tool` to find oversized functions.\n"
            "6. Call `list_graph_stats_tool` only when you need node, edge and language counts.\n\n"
            "## Token Efficiency Rules\n"
            '- Call `get_minimal_context_tool(task="<your task>")` before any other graph tool.\n'
            '- Pass `detail_level="minimal"` unless it is not enough. Minimal drops source, so '
            "leave `semantic_search_nodes_tool(include_source=True)` and "
            "`get_review_context_tool` at standard.\n"
            "- Prefer a targeted `query_graph_tool` call over a broad listing call.\n"
            "- Budget: about five tool calls per task. Source snippets stand in for file reads.\n"
            "- Read the implementation and its tests before changing code. The graph narrows "
            "scope; it does not replace the source."
        ),
    },
    "review-changes.md": {
        "name": "review-changes",
        "description": "Perform a structured code review using change detection and impact",
        "body": (
            "## Review Changes\n\n"
            "Review a change set with risk scores and blast radius from the knowledge graph.\n\n"
            "### Steps\n\n"
            "1. Call `detect_changes_tool` for risk-scored changed functions, test gaps and "
            "affected flows.\n"
            '2. Call `get_affected_flows_tool(detail_level="standard")` only when you need the '
            "steps of an affected flow; `minimal` returns no steps.\n"
            '3. For each high-risk function, call `query_graph_tool` with `pattern="tests_for"` '
            "to check test coverage.\n"
            "4. Call `get_impact_radius_tool` when the blast radius is not clear from step 1.\n"
            "5. Suggest specific test cases for untested changes.\n\n"
            "### Output Format\n\n"
            "Group findings by risk level (high, medium, low). For each finding give what changed "
            "and why it matters, its test coverage, and the suggested fix. End with a merge "
            "recommendation.\n\n"
            "## Token Efficiency Rules\n"
            '- Call `get_minimal_context_tool(task="<your task>")` before any other graph tool.\n'
            '- Pass `detail_level="minimal"` unless it is not enough. Minimal drops source, so '
            "leave `semantic_search_nodes_tool(include_source=True)` and "
            "`get_review_context_tool` at standard.\n"
            "- Prefer a targeted `query_graph_tool` call over a broad listing call.\n"
            "- Budget: about five tool calls per task. Source snippets stand in for file reads.\n"
            "- Read the implementation and its tests before changing code. The graph narrows "
            "scope; it does not replace the source."
        ),
    },
    "debug-issue.md": {
        "name": "debug-issue",
        "description": "Systematically debug issues using graph-powered code navigation",
        "body": (
            "## Debug Issue\n\n"
            "Trace a bug through the knowledge graph before reading source.\n\n"
            "### Steps\n\n"
            "1. Call `semantic_search_nodes_tool` to find code related to the issue.\n"
            "2. Call `query_graph_tool` with `callers_of` and `callees_of` to trace the call "
            "chain in both directions.\n"
            "3. Call `get_flow_tool` for the execution path that reaches the suspect code. Its "
            "entry point is where the bug is triggered.\n"
            "4. Call `detect_changes_tool` to check whether a recent change caused the issue.\n"
            "5. Call `get_impact_radius_tool` on the suspect files to see what a fix would "
            "affect.\n\n"
            "## Token Efficiency Rules\n"
            '- Call `get_minimal_context_tool(task="<your task>")` before any other graph tool.\n'
            '- Pass `detail_level="minimal"` unless it is not enough. Minimal drops source, so '
            "leave `semantic_search_nodes_tool(include_source=True)` and "
            "`get_review_context_tool` at standard.\n"
            "- Prefer a targeted `query_graph_tool` call over a broad listing call.\n"
            "- Budget: about five tool calls per task. Source snippets stand in for file reads.\n"
            "- Read the implementation and its tests before changing code. The graph narrows "
            "scope; it does not replace the source."
        ),
    },
    "refactor-safely.md": {
        "name": "refactor-safely",
        "description": "Plan and execute safe refactoring using dependency analysis",
        "body": (
            "## Refactor Safely\n\n"
            "Plan a refactor from the dependency graph and apply renames from a preview.\n\n"
            "### Steps\n\n"
            '1. Call `refactor_tool` with `mode="suggest"` for refactoring candidates, or '
            '`mode="dead_code"` for unreferenced code.\n'
            '2. For a rename, call `refactor_tool` with `mode="rename"`, `old_name` and '
            "`new_name`. Check the returned edit list before applying.\n"
            "3. Call `apply_refactor_tool` with the returned `refactor_id` to apply the rename.\n"
            "4. Before a large refactor, call `get_impact_radius_tool` and "
            "`get_affected_flows_tool` to see the dependents and critical paths involved.\n"
            "5. Call `find_large_functions_tool` to find functions worth splitting.\n"
            "6. After the change, call `detect_changes_tool` to confirm the impact matches the "
            "plan.\n\n"
            "## Token Efficiency Rules\n"
            '- Call `get_minimal_context_tool(task="<your task>")` before any other graph tool.\n'
            '- Pass `detail_level="minimal"` unless it is not enough. Minimal drops source, so '
            "leave `semantic_search_nodes_tool(include_source=True)` and "
            "`get_review_context_tool` at standard.\n"
            "- Prefer a targeted `query_graph_tool` call over a broad listing call.\n"
            "- Budget: about five tool calls per task. Source snippets stand in for file reads.\n"
            "- Read the implementation and its tests before changing code. The graph narrows "
            "scope; it does not replace the source."
        ),
    },
}


def generate_skills(repo_root: Path, skills_dir: Path | None = None) -> Path:
    """Generate Claude Code skill files.

    Creates `.claude/skills/` directory with 4 skill markdown files,
    each containing frontmatter and instructions.

    Args:
        repo_root: Repository root directory.
        skills_dir: Custom skills directory. Defaults to repo_root/.claude/skills.

    Returns:
        Path to the skills directory.
    """
    if skills_dir is None:
        skills_dir = repo_root / ".claude" / "skills"

    for filename, skill in _SKILLS.items():
        # Claude Code expects skills at .claude/skills/<name>/SKILL.md
        skill_name = filename.removesuffix(".md")
        path = skills_dir / skill_name / "SKILL.md"
        content = (
            "---\n"
            f"name: {skill['name']}\n"
            f"description: {skill['description']}\n"
            "---\n\n"
            f"{skill['body']}\n"
        )
        install_plan.write_text(path, content)
        logger.info("Wrote skill: %s", path)

    return skills_dir


# --- Documentation-driven skills ---

DOCUMENTARY_SKILLS: dict[str, dict[str, str]] = {
    "build-graph": {
        "description": (
            "Build or update the code review knowledge graph. Run this first to initialise, or let "
            "hooks keep it updated automatically."
        ),
        "argument_hint": "[full]",
        "title": "Build Graph",
        "body": (
            "Build or incrementally update the knowledge graph for this repository.\n\n"
            "## Steps\n\n"
            "1. Call `list_graph_stats_tool`. If `last_updated` is null, the graph has never been "
            "built.\n"
            "2. For a first build, or when the argument is `full`, call "
            "`build_or_update_graph_tool(full_rebuild=True)`. Otherwise call "
            "`build_or_update_graph_tool()` for an incremental update.\n"
            "3. Report the response: `status` (`ok`, `partial` or `error`) and `summary`. "
            "`contended` means another build of this repository is running; retry once it "
            "finishes.\n\n"
            "## When to Use\n\n"
            "- First set-up of a repository, or after a branch switch or large refactor.\n"
            "- When the graph looks stale. Hooks installed by `code-review-graph install` run an "
            "update after each edit, before each commit and after a branch switch, merge or "
            "rebase, so manual builds are rarely needed.\n\n"
            "## Notes\n\n"
            "- The database is `.code-review-graph/graph.db` in the repository root.\n"
            "- Binary files, dependency and build directories, and patterns in "
            "`.code-review-graphignore` are skipped.\n"
            "- For the list of supported languages call "
            "`get_docs_section_tool(section_name=\"languages\")`."
        ),
    },
    "review-delta": {
        "description": (
            "Review only changes since last commit using impact analysis. Token-efficient delta "
            "review with automatic blast-radius detection."
        ),
        "argument_hint": "[file or function name]",
        "title": "Review Delta",
        "body": (
            "Review only the changed code and its blast radius.\n\n"
            "## Steps\n\n"
            "1. Call `get_minimal_context_tool(task=\"review changes\")`. If it returns `status: "
            "not_ready`, call `build_or_update_graph_tool()` and continue.\n"
            "2. Call `detect_changes_tool(detail_level=\"minimal\")` for risk-scored changed "
            "functions, test gaps and affected flows. Changes come from `git diff` against "
            "`HEAD~1`; if the argument names a file, pass it in `changed_files`.\n"
            "3. Call `get_review_context_tool()` (standard detail: `minimal` returns no source and "
            "no `review_guidance`) when you need source snippets for the changed areas and "
            "`review_guidance` (untested functions, wide blast radius, inheritance changes).\n"
            "4. For each untested high-risk function, confirm with "
            "`query_graph_tool(pattern=\"tests_for\", target=\"<function>\")`.\n"
            "5. Use `detail_level=\"standard\"` only for a high-risk item the minimal output "
            "leaves unclear. Do not load whole files unless a snippet is not enough.\n\n"
            "## Report\n\n"
            "- Summary: one line\n"
            "- Risk: low, medium or high, from the blast radius\n"
            "- Issues: bugs, missing tests, style\n"
            "- Blast radius: impacted files and functions\n"
            "- Recommendations"
        ),
    },
    "review-pr": {
        "description": (
            "Review a PR or branch diff using the knowledge graph for full structural context. "
            "Outputs a structured review with blast-radius analysis."
        ),
        "argument_hint": "[PR number or branch name]",
        "title": "Review PR",
        "body": (
            "Review all commits of a pull request or branch against its base branch.\n\n"
            "## Steps\n\n"
            "1. The graph tools read the files on disk, so check out what you review first: "
            "`git switch <branch>`, or for a PR `git fetch origin pull/<n>/head:pr-<n>` then "
            "`git switch pr-<n>`, then call `build_or_update_graph_tool()`. Diff it against "
            "`main` (or `master`) with `git diff --name-only main...HEAD`, and use that ref as "
            "`base` below.\n"
            "2. Call `get_minimal_context_tool(task=\"review PR\", base=\"main\")`. If it returns "
            "`status: not_ready`, call `build_or_update_graph_tool()` and continue.\n"
            "3. Call `detect_changes_tool(base=\"main\", detail_level=\"minimal\")` for "
            "risk-scored changed functions, test gaps and affected flows across the whole branch.\n"
            "4. For high-risk functions call `query_graph_tool(pattern=\"callers_of\", "
            "target=\"<function>\")` and `query_graph_tool(pattern=\"tests_for\", "
            "target=\"<function>\")`. Flag public API changes whose callers were not updated.\n"
            "5. Call `get_review_context_tool(base=\"main\")` for source snippets, or "
            "`get_impact_radius_tool(base=\"main\")` for the full dependent list, only when step 3 "
            "leaves a high-risk item unclear.\n"
            "6. Read the changed source of the highest-impact files first. Do not load whole files "
            "unless the change needs it.\n\n"
            "## Output\n\n"
            "```\n"
            "## PR Review: <title>\n\n"
            "### Summary\n"
            "<1-3 sentences>\n\n"
            "### Risk\n"
            "- Overall: Low / Medium / High\n"
            "- Blast radius: <n> files, <m> functions\n"
            "- Test coverage: <covered> of <changed> changed functions\n\n"
            "### Files\n"
            "#### <path>\n"
            "- Changes: <what>\n"
            "- Impact: <who depends on it>\n"
            "- Issues: <bugs, style, concerns>\n\n"
            "### Missing Tests\n"
            "- <function> in <file>\n\n"
            "### Recommendations\n"
            "1. <action>\n"
            "```\n\n"
            "## Tips\n\n"
            "- Use `semantic_search_nodes_tool` to find related code the PR may have missed."
        ),
    },
}


def render_documentary_skill_markdown(slug: str) -> str:
    """Render the checked-in markdown for a documentation-driven skill.

    Raises:
        KeyError: *slug* is not one of ``DOCUMENTARY_SKILLS``.
    """
    try:
        spec = DOCUMENTARY_SKILLS[slug]
    except KeyError:
        known = ", ".join(sorted(DOCUMENTARY_SKILLS))
        raise KeyError(f"unknown documentary skill {slug!r} (known: {known})") from None
    frontmatter = [
        "---",
        f"name: {slug}",
        f"description: {spec['description']}",
    ]
    argument_hint = spec.get("argument_hint")
    if argument_hint:
        frontmatter.append(f'argument-hint: "{argument_hint}"')
    frontmatter.append("---")
    frontmatter.append("")
    frontmatter.append(f"# {spec['title']}")
    frontmatter.append("")
    frontmatter.append(spec["body"])
    frontmatter.append("")
    return "\n".join(frontmatter)


def generate_documentary_skills(repo_root: Path, skills_dir: Path | None = None) -> Path:
    """Generate the documentation-driven skills under ``skills/``.

    ``DOCUMENTARY_SKILLS`` is the source of these files: edit the text there,
    then run ``scripts/generate_documentary_skills.py``.

    Args:
        repo_root: Repository root directory.
        skills_dir: Custom skills directory. Defaults to repo_root/skills.

    Returns:
        Path to the skills directory.
    """
    if skills_dir is None:
        skills_dir = repo_root / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)

    for slug in DOCUMENTARY_SKILLS:
        skill_subdir = skills_dir / slug
        skill_subdir.mkdir(parents=True, exist_ok=True)
        skill_path = skill_subdir / "SKILL.md"
        # LF on every platform: these files are checked in, and Windows
        # newline translation would rewrite all three as a diff.
        skill_path.write_text(
            render_documentary_skill_markdown(slug), encoding="utf-8", newline="\n",
        )

    return skills_dir


# --- Which copy a hook runs ---------------------------------------------------
#
# Every hook runs the copy of code-review-graph that ran ``install``, so a hook
# never reaches an older copy that happens to be first on PATH. When that copy
# is gone (a deleted virtual environment, or a committed settings file on a
# collaborator's machine) the hook falls back to the one on PATH, as hooks did
# up to 2.4.0, and does nothing when there is none.


class _HookProgram(NamedTuple):
    """How a hook starts code-review-graph: a shell test, then the words that run it."""

    guard: str
    command: str


_PATH_GUARD = "command -v code-review-graph >/dev/null 2>&1"

# Hooks up to 2.4.0 ran whatever ``code-review-graph`` PATH found. The plugin
# hooks shipped in ``hooks/hooks.json`` still do, because they cannot know
# which copy a user has.
_PATH_HOOK_PROGRAM = _HookProgram(_PATH_GUARD, "code-review-graph")

_UVX_HOOK_PROGRAM = _HookProgram("command -v uvx >/dev/null 2>&1", "uvx code-review-graph")


def _sh_single_quote(value: str) -> str:
    """Quote ``value`` as one POSIX shell word, always in single quotes."""
    return "'" + value.replace("'", "'\"'\"'") + "'"


_PLAIN_SHELL_WORD_RE = re.compile(r"\A[A-Za-z0-9_./=-]+\Z")


def _sh_words(words: Iterable[str]) -> str:
    """Join ``words`` for a POSIX shell, quoting only those that need it."""
    return " ".join(
        word if _PLAIN_SHELL_WORD_RE.match(word) else _sh_single_quote(word) for word in words
    )


def _hook_launcher() -> list[str]:
    """Return the command line hooks use to start the copy running now.

    ``uvx`` when :func:`_detect_cli_launcher` picks it. Otherwise the running
    interpreter by its absolute path, also inside a Poetry or uv project: a
    hook can run in any folder, where ``poetry run`` or ``uv run`` would find
    another project, or none. The interpreter leaves that folder off
    ``sys.path`` (see :func:`~code_review_graph.constants.python_cli_args`).
    """
    if _detect_cli_launcher()[0] == "uvx":
        return ["uvx", "code-review-graph"]
    return [sys.executable, *python_cli_args()]


def _hook_program() -> _HookProgram:
    """Return :func:`_hook_launcher` as the shell test and words a hook uses."""
    launcher = _hook_launcher()
    if launcher[0] == "uvx":
        return _UVX_HOOK_PROGRAM
    # Forward slashes, which the POSIX shells that run hooks on Windows accept.
    exe = _sh_single_quote(Path(launcher[0]).as_posix())
    return _HookProgram(f"[ -x {exe} ]", f"{exe} {_sh_words(launcher[1:])}")


def _hook_chain(
    body: Callable[[str], str], program: _HookProgram, otherwise: str = ""
) -> str:
    """Run ``body`` with ``program``, else with the copy on PATH, else ``otherwise``.

    ``body`` takes the words that start code-review-graph.
    """
    tail = f" else {otherwise};" if otherwise else ""
    return (
        f"if {program.guard}; then {body(program.command)}; "
        f"elif {_PATH_GUARD}; then {body(_PATH_HOOK_PROGRAM.command)};{tail} fi"
    )


def _session_status_body(cli: str) -> str:
    """Print the graph status in a Git checkout, and say so outside one.

    ``status`` finds the project itself, so in a folder below a home folder
    kept in Git it reports that folder's graph, not the home one (#1255).
    """
    return (
        "if git rev-parse --git-dir >/dev/null 2>&1; then"
        f" {cli} status || true;"
        " else echo 'Not a git repo, skipping'; fi"
    )


def _v2401_session_status_body(cli: str) -> str:
    """The body 2.4.0.1 wrote, kept so hooks that carry it are still ours.

    It named the repository with ``git rev-parse --show-toplevel``, which in a
    folder below a home folder kept in Git is the home folder (#1255).
    """
    return (
        "if git rev-parse --git-dir >/dev/null 2>&1; then"
        f" {cli} status"
        " --repo \"$(git rev-parse --show-toplevel 2>/dev/null)\" || true;"
        " else echo 'Not a git repo, skipping'; fi"
    )


def _legacy_session_status_body(cli: str) -> str:
    """The body up to 2.4.0, kept so hooks that carry it are still ours.

    A failing ``status``, as in a Git repo with no graph, also printed
    "Not a git repo".
    """
    return (
        "git rev-parse --git-dir >/dev/null 2>&1"
        f" && {cli} status"
        " --repo \"$(git rev-parse --show-toplevel 2>/dev/null)\""
        " || echo 'Not a git repo, skipping'"
    )


def _claude_update_hook_command(program: _HookProgram) -> str:
    """The edit hook: hand the event JSON to ``hook-update``, then drain the rest.

    Draining means a large payload never meets a closed pipe (#493). It never
    fails the edit: not when the CLI is missing, not when an older CLI has no
    ``hook-update``, not when the update itself fails.
    """
    if program == _PATH_HOOK_PROGRAM:
        return f"{_PATH_GUARD} && code-review-graph hook-update; cat >/dev/null || true"
    return (
        _hook_chain(lambda cli: f"{cli} hook-update", program)
        + "; cat >/dev/null || true"
    )


def _claude_session_hook_command(
    program: _HookProgram, body: Callable[[str], str] = _session_status_body
) -> str:
    """The session hook: print the graph status of the repository it starts in."""
    if program == _PATH_HOOK_PROGRAM:
        return f"cat >/dev/null || true; {_PATH_GUARD} || exit 0; " + body("code-review-graph")
    return "cat >/dev/null || true; " + _hook_chain(body, program)


# The plugin's hook for a worktree Claude Code enters: build its graph in the
# background, but only in a Git checkout, so no other folder gets a graph.
_PLUGIN_WORKTREE_BUILD_COMMAND = (
    f"cat >/dev/null || true; {_PATH_GUARD} || exit 0; "
    "if git rev-parse --git-dir >/dev/null 2>&1; then"
    " code-review-graph build >/dev/null 2>&1 & fi"
)


def _codex_hook_command(subcommand: str, program: _HookProgram | None = None) -> str:
    """Forward the event JSON to a payload-scoped subcommand when the CLI exists."""
    program = program or _hook_program()
    if program == _PATH_HOOK_PROGRAM:
        return (
            f"cat | {{ if {_PATH_GUARD}; "
            f"then code-review-graph {subcommand}; else cat >/dev/null; fi; }}"
        )
    chain = _hook_chain(lambda cli: f"{cli} {subcommand}", program, "cat >/dev/null")
    return f"cat | {{ {chain}; }}"


def _shell_cli_function(name: str, program: _HookProgram, indent: str = "") -> str:
    """Define shell function ``name``: ``program`` if it is there, else the copy on PATH.

    Hook scripts call it in place of ``code-review-graph``. When neither copy
    is there it fails with 127, as a missing command would.
    """
    return (
        f"{indent}{name}() {{\n"
        f"{indent}    if {program.guard}; then {program.command} \"$@\"\n"
        f"{indent}    elif {_PATH_GUARD}; then code-review-graph \"$@\"\n"
        f"{indent}    else return 127\n"
        f"{indent}    fi\n"
        f"{indent}}}\n"
    )


def generate_hooks_config(
    repo_root: Path, program: _HookProgram | None = None
) -> dict[str, Any]:
    """Generate Claude Code hooks configuration.

    Hooks use the v1.x+ schema: each entry needs a ``matcher`` and a nested
    ``hooks`` array. Timeouts are in seconds. ``PreCommit`` is not a valid
    Claude Code event — pre-commit checks are handled by ``install_git_hook``.

    The ``repo_root`` parameter is retained for backward compatibility but is
    not embedded in hook commands. The edit hook passes the event JSON to
    ``hook-update``, which updates the repository that holds the edited file
    rather than the one the session started in (#311). The session hook
    runs ``status``, which finds the project as the CLI does (#1255).

    ``program`` is the copy the hooks run, by default the one running now (see
    :func:`_hook_program`). When it is gone, as on a collaborator's machine
    that shares ``settings.json``, they run the copy on PATH, and exit
    silently when there is none (#549).
    """
    program = program or _hook_program()
    return {
        "hooks": {
            "PostToolUse": [
                {
                    "matcher": "Edit|Write",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _claude_update_hook_command(program),
                            "timeout": 30,
                        },
                    ],
                },
            ],
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _claude_session_hook_command(program),
                            "timeout": 10,
                        },
                    ],
                },
            ],
        }
    }


def generate_plugin_hooks_config() -> dict[str, Any]:
    """Return what ``hooks/hooks.json``, the Claude Code plugin's hooks, holds.

    The plugin cannot know which copy a user has, so its hooks run the one on
    PATH. Beside the hooks ``install`` writes, it builds a graph in a
    worktree Claude Code enters.
    """
    hooks = generate_hooks_config(Path("."), program=_PATH_HOOK_PROGRAM)["hooks"]
    worktree = {
        "matcher": "EnterWorktree",
        "hooks": [{"type": "command", "command": _PLUGIN_WORKTREE_BUILD_COMMAND}],
    }
    return {
        "hooks": {
            "SessionStart": hooks["SessionStart"],
            "PostToolUse": [worktree, *hooks["PostToolUse"]],
        }
    }


def generate_steering_hooks_config(program: _HookProgram | None = None) -> dict[str, Any]:
    """Generate the opt-in Claude Code hook that runs ``code-review-graph enrich``.

    It adds graph context beside each search and read, which changes what the
    model sees on every one of them, so ``install`` writes it only when asked.
    ``|| true`` matters: exit code 2 from a PreToolUse hook stops the tool call,
    and a failed lookup must never do that. Claude Code is the only client whose
    hook output ``enrich`` writes. ``program`` is as for :func:`generate_hooks_config`.
    """
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Grep|Glob|Bash|Read",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{_codex_hook_command('enrich', program)} || true",
                            "timeout": 5,
                        },
                    ],
                },
            ],
        }
    }


# Codex builds a graph only when the user asks (see its skill), so its edit
# hook updates one that exists and builds none. Up to 2.4.0 it ran plain
# ``hook-update``, which built one on first use.
_CODEX_UPDATE_SUBCOMMAND = "hook-update --existing-only"


def generate_codex_hooks_config(
    repo_root: Path, program: _HookProgram | None = None
) -> dict[str, Any]:
    """Generate native Codex hooks configuration for the active Codex home.

    ``program`` is as for :func:`generate_hooks_config`.
    """
    program = program or _hook_program()
    return {
        "hooks": {
            "PostToolUse": [
                {
                    "matcher": "Write|Edit|Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _codex_hook_command(
                                _CODEX_UPDATE_SUBCOMMAND, program
                            ),
                            "timeout": 30,
                            "statusMessage": "Updating code-review-graph",
                        },
                    ],
                },
            ],
            "SessionStart": [
                {
                    "matcher": "startup|resume",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _codex_hook_command("hook-status", program),
                            "timeout": 10,
                            "statusMessage": "Checking code-review-graph status",
                        },
                    ],
                },
            ],
        }
    }


# --- Git pre-commit hook ---------------------------------------------------
#
# The generated block is delimited by explicit begin/end markers, the same way
# the managed instruction block is, so uninstall can cut out exactly what this
# project wrote. Nothing may infer the block's extent from its contents: the
# body nests an ``if``/``elif``/``else`` inside an outer ``if``, so any rule
# based on shell keywords (for example "stop at the first ``fi``") leaves half
# a block behind and turns the user's pre-commit hook into a syntax error.

_GIT_HOOK_BEGIN_MARKER = "# >>> code-review-graph pre-commit hook >>>"
_GIT_HOOK_END_MARKER = "# <<< code-review-graph pre-commit hook <<<"

# The human-readable line every release of the block has carried. Kept because
# it is the only thing an unmarked block written by an older release has in
# common with the current one.
_GIT_HOOK_NOTE = (
    "# Installed by code-review-graph. Remove this file to disable pre-commit graph checks."
)

_GIT_HOOK_SHEBANG = "#!/bin/sh\n"

# The marked body up to 2.4.0, which ran whichever copy PATH found. Kept so the
# unmarked copy of it in ``_LEGACY_GIT_HOOK_BLOCKS`` is still recognised.
_GIT_HOOK_BODY = """\
if command -v code-review-graph >/dev/null 2>&1; then
    crg_hook_git_dir=$(git rev-parse --absolute-git-dir 2>/dev/null) || crg_hook_git_dir=""
    crg_hook_root=$(git rev-parse --show-toplevel 2>/dev/null) || crg_hook_root=""
    if [ -z "$crg_hook_git_dir" ] || [ -z "$crg_hook_root" ]; then
        echo "code-review-graph: skipping automatic checks; cannot determine the Git worktree." >&2
    elif [ -f "$crg_hook_git_dir/commondir" ] && [ "$CRG_HOOK_WORKTREES" != "1" ]; then
        # Only a linked worktree's git dir carries a commondir file (Git 2.5+),
        # so this needs no rev-parse options newer than --absolute-git-dir.
        echo "code-review-graph: skipping automatic checks in a linked worktree;" \\
            "set CRG_HOOK_WORKTREES=1 to keep a graph for this worktree too." >&2
    else
        code-review-graph update --repo "$crg_hook_root" || true
        code-review-graph detect-changes --brief --repo "$crg_hook_root" || true
    fi
fi
"""



def _any_copy_guard(program: _HookProgram) -> str:
    """A shell test that is true when ``program`` or the copy on PATH is there."""
    if program == _PATH_HOOK_PROGRAM:
        return _PATH_GUARD
    return f"{{ {program.guard} || {_PATH_GUARD}; }}"


def _hook_cli_function(name: str, program: _HookProgram, indent: str) -> str:
    """Define ``name`` to run ``program``, or the copy on PATH when it is gone."""
    if program == _PATH_HOOK_PROGRAM:
        return f'{indent}{name}() {{ code-review-graph "$@"; }}\n'
    return _shell_cli_function(name, program, indent)


# The most seconds the pre-commit hook waits for its graph update before it
# shows the risk summary. The update goes on in the background after that, so a
# commit never waits long; up to 2.4.0.1 it ran ``update --quiet`` and waited
# for all of it.
_PRE_COMMIT_MAX_WAIT_SECONDS = 5


def _git_hook_body(program: _HookProgram | None = None) -> str:
    """Return the pre-commit body: start the graph update, then show the risk summary.

    ``hook-sync`` updates the graph in the background and waits
    ``_PRE_COMMIT_MAX_WAIT_SECONDS`` at most for it, so the summary reads a
    fresh graph when the update is quick and the commit never waits long.

    It runs ``program``, by default the copy running now (see ``_hook_program``),
    or the copy on PATH when that one is gone.
    """
    program = program or _hook_program()
    return (
        f"if {_any_copy_guard(program)}; then\n"
        + _hook_cli_function("crg_hook_cli", program, "    ")
        + """\
    crg_hook_git_dir=$(git rev-parse --absolute-git-dir 2>/dev/null) || crg_hook_git_dir=""
    crg_hook_root=$(git rev-parse --show-toplevel 2>/dev/null) || crg_hook_root=""
    if [ -z "$crg_hook_git_dir" ] || [ -z "$crg_hook_root" ]; then
        echo "code-review-graph: skipping automatic checks; cannot determine the Git worktree." >&2
    elif [ -f "$crg_hook_git_dir/commondir" ] && [ "$CRG_HOOK_WORKTREES" != "1" ]; then
        # Only a linked worktree's git dir carries a commondir file (Git 2.5+),
        # so this needs no rev-parse options newer than --absolute-git-dir.
        echo "code-review-graph: skipping automatic checks in a linked worktree;" \\
            "set CRG_HOOK_WORKTREES=1 to keep a graph for this worktree too." >&2
    else
        crg_hook_cli hook-sync --max-wait {wait} --repo "$crg_hook_root" || true
        crg_hook_cli detect-changes --brief --repo "$crg_hook_root" || true
    fi
fi
""".replace("{wait}", str(_PRE_COMMIT_MAX_WAIT_SECONDS))
    )


def _git_hook_block(program: _HookProgram | None = None) -> str:
    """Return the whole marked pre-commit block, as ``install`` writes it."""
    return (
        f"{_GIT_HOOK_BEGIN_MARKER}\n{_GIT_HOOK_NOTE}\n"
        f"{_git_hook_body(program)}{_GIT_HOOK_END_MARKER}\n"
    )


# Verbatim blocks shipped before the markers existed. Append-only, for the same
# reason ``_legacy_instructions`` is: an entry dropped here is a block that can
# no longer be upgraded or removed cleanly. Each is matched by its full text,
# which is the only boundary an unmarked block has.
_LEGACY_GIT_HOOK_BLOCKS: tuple[str, ...] = (
    # v2.2.3 - v2.3.2: detect-changes only, before the hook also ran an update.
    f"{_GIT_HOOK_NOTE}\n"
    "if command -v code-review-graph >/dev/null 2>&1; then\n"
    "    code-review-graph detect-changes --brief || true\n"
    "fi\n",
    # v2.3.3 - v2.3.8: update plus detect-changes, before the linked-worktree
    # guard (#313).
    f"{_GIT_HOOK_NOTE}\n"
    "if command -v code-review-graph >/dev/null 2>&1; then\n"
    "    code-review-graph update || true\n"
    "    code-review-graph detect-changes --brief || true\n"
    "fi\n",
    # The worktree-aware hook, shipped with no begin/end markers.
    f"{_GIT_HOOK_NOTE}\n{_GIT_HOOK_BODY}",
)


def _known_git_hook_blocks() -> tuple[str, ...]:
    """Every unmarked hook block this project has generated, longest first.

    Longest first matters: a shorter variant contained in a longer one must
    never win the match and strand the tail.
    """
    return tuple(sorted(set(_LEGACY_GIT_HOOK_BLOCKS), key=len, reverse=True))


def _git_hook_markers_balanced(
    text: str,
    begin_marker: str = _GIT_HOOK_BEGIN_MARKER,
    end_marker: str = _GIT_HOOK_END_MARKER,
) -> bool:
    """Return whether every begin marker in ``text`` has its own end marker.

    A begin marker with no end marker after it, or a second begin marker
    opening before the first one closes, means the block was hand-edited. There
    is then no trustworthy boundary, so callers must refuse rather than guess
    where the block stops.
    """
    begins = text.count(begin_marker)
    if begins != text.count(end_marker):
        return False
    cursor = 0
    for _ in range(begins):
        begin = text.find(begin_marker, cursor)
        closing = text.find(end_marker, begin)
        if closing < 0:
            return False
        nested = text.find(begin_marker, begin + len(begin_marker))
        if 0 <= nested < closing:
            return False
        cursor = closing + len(end_marker)
    return True


def _git_hook_block_span(
    text: str,
    start: int = 0,
    begin_marker: str = _GIT_HOOK_BEGIN_MARKER,
    end_marker: str = _GIT_HOOK_END_MARKER,
) -> tuple[int, int] | None:
    """Return ``(begin, end)`` offsets of one marked block, or None.

    ``end`` is just past the block's trailing newline, so slicing the span out
    leaves no blank line behind.
    """
    begin = text.find(begin_marker, start)
    if begin < 0:
        return None
    closing = text.find(end_marker, begin)
    if closing < 0:
        # Someone deleted the closing marker; guessing where the block stops is
        # how user content gets eaten, so refuse.
        return None
    end = closing + len(end_marker)
    if end < len(text) and text[end] == "\n":
        end += 1
    return begin, end


def _upgrade_git_hook_block(
    existing: str, program: _HookProgram | None = None
) -> str | None:
    """Return ``existing`` with a block we wrote replaced by the current one.

    Returns None when the hook carries our marker but no block this project
    recognises, meaning it was hand-edited and must be left alone. An
    unbalanced marker pair is one such case: falling through to the unmarked
    matcher there would strip the body and leave the orphan marker line
    sitting in the user's hook.
    """
    if _GIT_HOOK_BEGIN_MARKER in existing and not _git_hook_markers_balanced(existing):
        return None
    current = _git_hook_block(program)
    span = _git_hook_block_span(existing)
    if span is not None:
        begin, end = span
        return existing[:begin] + current + existing[end:]
    for block in _known_git_hook_blocks():
        if block in existing:
            return existing.replace(block, current, 1)
    return None


# A top-level ``exit`` line: no indent, at most one argument, an optional
# trailing ``;`` and comment.
_TOP_LEVEL_EXIT_RE = re.compile(r"exit(?:[ \t]+(?P<arg>[^\s#;]+))?[ \t]*;?[ \t]*(?:#.*)?")

# A line ending in one of these goes on to the next line.
_SHELL_LINE_CONTINUATIONS = ("\\", "&&", "||", "|")


def _is_shell_filler(line: str) -> bool:
    """Return whether ``line`` is blank or only a comment."""
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _trailing_exit(text: str) -> tuple[int, bool] | None:
    """Find the top-level ``exit`` a shell hook ends with, if any.

    Returns ``(offset, safe)``: where the ``exit`` line starts, and whether
    code put just before it leaves the hook's exit status alone. A bare
    ``exit`` or ``exit $?`` passes on the last command's status, so it is not
    safe. None when the hook does not end with such a line, or when the
    ``exit`` belongs to the command on the line before (``check ||`` then
    ``exit 1``).
    """
    lines = text.splitlines(keepends=True)
    offset = len(text)
    for index in range(len(lines) - 1, -1, -1):
        offset -= len(lines[index])
        if _is_shell_filler(lines[index]):
            continue
        match = _TOP_LEVEL_EXIT_RE.fullmatch(lines[index].rstrip("\r\n"))
        if match is None:
            return None
        for before in reversed(lines[:index]):
            if not _is_shell_filler(before):
                if before.strip().endswith(_SHELL_LINE_CONTINUATIONS):
                    return None
                break
        arg = match.group("arg")
        return offset, bool(arg) and "$?" not in arg
    return None


def _add_hook_block(existing: str, block: str) -> str | None:
    """Return a user's shell hook with ``block`` added where it will run.

    That is the end, or just before a top-level ``exit`` the hook ends with,
    since the shell stops there. None when the block would change what the
    hook exits with (see ``_trailing_exit``): the caller leaves it alone.
    """
    trailing = _trailing_exit(existing)
    if trailing is None:
        return existing.rstrip("\n") + "\n" + block
    offset, safe = trailing
    if not safe:
        return None
    return existing[:offset] + block + existing[offset:]


def _lift_block_above_exit(text: str, begin_marker: str, end_marker: str) -> str:
    """Move a marked block that sits after a hook's final ``exit`` to just before it.

    Earlier releases appended the block after it, where it never ran. Text
    the user wrote after the block, or an ``exit`` that is not safe to move
    past, keeps the block where it is.
    """
    span = _git_hook_block_span(text, 0, begin_marker, end_marker)
    if span is None or text[span[1]:].strip():
        return text
    begin, end = span
    trailing = _trailing_exit(text[:begin])
    if trailing is None or not trailing[1]:
        return text
    offset = trailing[0]
    return text[:offset] + text[begin:end] + text[offset:begin] + text[end:]


def _exit_warning(hook_path: Path, command: str) -> None:
    logger.warning(
        "%s ends with an 'exit' that passes on the last command's status, so a "
        "block added after it would never run; leaving it alone. Call "
        "'code-review-graph %s' from it before the 'exit'.",
        hook_path,
        command,
    )


def _git_hooks_dir(repo_root: Path) -> Path | None:
    """Return the directory git runs hooks from, or None when there is none.

    Resolved via ``git rev-parse --git-path hooks`` so linked worktrees,
    submodules and ``core.hooksPath`` are honoured, with the legacy
    ``.git/hooks`` lookup as the fallback when git itself is unavailable.
    """
    from .incremental import _enclosing_home, detect_vcs

    if _enclosing_home(repo_root) is not None and detect_vcs(repo_root) != "git":
        logger.warning(
            "No git hooks directory found at %s — skipping git hook install.", repo_root
        )
        return None

    try:
        result = run_git(
            ["rev-parse", "--git-path", "hooks"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=str(repo_root),
            timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            # Output is relative to repo_root (".git/hooks", a core.hooksPath
            # value such as ".husky") or absolute (linked worktrees).
            return repo_root / result.stdout.strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("git unavailable (%s); falling back to .git/hooks resolution.", exc)

    git_dir = repo_root / ".git"
    if not git_dir.is_dir():
        logger.warning(
            "No git hooks directory found at %s — skipping git hook install.", repo_root
        )
        return None
    return git_dir / "hooks"


def install_git_hook(repo_root: Path) -> Path | None:
    """Install a git pre-commit hook that prints a risk summary before each commit.

    Called automatically by ``code-review-graph install``.
    The hooks directory is resolved via ``git rev-parse --git-path hooks`` so
    the hook lands where git actually runs it — including linked worktrees
    and submodules (where ``.git`` is a file, not a directory) and repos with
    ``core.hooksPath`` set (issue #313). ``core.hooksPath`` users with their
    own hook manager (husky, pre-commit) may prefer integrating the
    ``code-review-graph`` commands into that manager manually instead.

    Creates ``pre-commit`` if it doesn't exist, or appends to an existing
    one — the hook is appended, not overwritten, preserving any hooks
    already there. A hook that ends with a top-level ``exit`` gets the block
    just before that line, where it still runs. Falls back to the legacy
    ``.git/hooks`` resolution when git itself is unavailable. Returns None
    when no hooks directory can be determined. A block written by any past
    release is upgraded in place, and a hand-edited one is left alone. The
    installed hook skips automatic checks in linked worktrees, where an
    implicit update could build a duplicate graph for a different branch;
    ``CRG_HOOK_WORKTREES=1`` opts a worktree back in.
    Detection relies only on ``git rev-parse --absolute-git-dir`` (Git 2.13),
    not on newer options.
    """
    hooks_dir = _git_hooks_dir(repo_root)
    if hooks_dir is None:
        return None

    hook_path = hooks_dir / "pre-commit"
    program = _hook_program()

    if install_plan.exists(hook_path):
        try:
            existing = install_plan.read_text(hook_path, encoding="utf-8")
        except UnicodeDecodeError:
            existing = None
        # A shell block appended to a Python or Node hook breaks every commit.
        if existing is None or not _is_shell_hook(existing):
            logger.warning(
                "%s is not a shell script; leaving it alone. Call "
                "'code-review-graph detect-changes --brief' from it to get the risk summary.",
                hook_path,
            )
            return hook_path
        if _GIT_HOOK_BEGIN_MARKER in existing and not _git_hook_markers_balanced(existing):
            logger.warning(
                "%s has a code-review-graph begin marker with no matching end "
                "marker; leaving it alone.",
                hook_path,
            )
            return hook_path
        if _GIT_HOOK_BEGIN_MARKER in existing or _GIT_HOOK_NOTE in existing:
            # Upgrade only a block this project generated; custom hook logic
            # and surrounding user commands remain intact.
            upgraded = _upgrade_git_hook_block(existing, program)
            if upgraded is None:
                logger.warning(
                    "%s has a hand-edited code-review-graph block; leaving it alone.",
                    hook_path,
                )
                return hook_path
            upgraded = _lift_block_above_exit(
                upgraded, _GIT_HOOK_BEGIN_MARKER, _GIT_HOOK_END_MARKER
            )
            if upgraded == existing:
                logger.info("%s already holds the current hook block.", hook_path)
                return hook_path
            install_plan.write_text(hook_path, upgraded)
        else:
            added = _add_hook_block(existing, _git_hook_block(program))
            if added is None:
                _exit_warning(hook_path, "detect-changes --brief")
                return hook_path
            install_plan.write_text(hook_path, added)
    else:
        install_plan.write_text(hook_path, _GIT_HOOK_SHEBANG + _git_hook_block(program))

    install_plan.chmod(hook_path, 0o755)  # nosec B103 - a hook must be executable
    logger.info("Wrote git pre-commit hook: %s", hook_path)
    return hook_path


# --- Git sync hooks ---------------------------------------------------------
#
# ``pre-commit`` only refreshes the graph right before a commit. The working
# tree also changes on a branch checkout and on a merge or rebase (including
# ``git pull`` in either mode), none of which runs ``pre-commit``. These hooks
# update the graph once after each of those, when the working tree has reached
# its final state:
#
# - post-checkout, on branch checkouts only, and not while a rebase is in
#   progress: a rebase checks out the new base before replaying local commits,
#   so updating there would drop the user's own changes from the graph. When
#   nothing is left to replay, Git never runs post-rewrite, so that checkout
#   is the final tree and post-checkout updates after all.
# - post-merge, after a merge or a merge-mode ``git pull``.
# - post-rewrite, after a rebase has replayed every commit and after
#   ``commit --amend``. ``pre-commit`` updates before an amend too, but
#   ``--no-verify`` skips it.
#
# They run ``hook-sync``, which starts the update in the background and returns
# at once, so Git never waits for a parse (see ``hook_update.start_sync_update``).
# Up to 2.4.0.1 they ran ``update --quiet`` and Git waited; the markers still
# find those blocks, so ``install`` upgrades them and ``uninstall`` removes them.
# ``pre-commit`` runs ``hook-sync`` too, but waits a few seconds at most for it,
# so its risk summary reads a fresh graph when the update is quick.
#
# They share the pre-commit block's rules: explicit begin/end markers, appended
# to an existing hook rather than overwriting it, and skipped in linked
# worktrees unless ``CRG_HOOK_WORKTREES=1``.

_GIT_SYNC_HOOK_BEGIN_MARKER = "# >>> code-review-graph sync hook >>>"
_GIT_SYNC_HOOK_END_MARKER = "# <<< code-review-graph sync hook <<<"
_GIT_SYNC_HOOK_NOTE = (
    "# Installed by code-review-graph. Keeps the graph in sync after checkout, merge and rebase."
)
_GIT_SYNC_HOOK_NAMES = ("post-checkout", "post-merge", "post-rewrite")

# What the block runs: the background update. Up to 2.4.0.1 it was
# ``update --quiet``, which Git waited for.
_GIT_SYNC_HOOK_COMMAND = "hook-sync"

# Extra shell conditions per hook, checked before anything else runs.
_GIT_SYNC_HOOK_CONDITIONS = {
    # $3 is 1 for a branch checkout and 0 for a file checkout.
    "post-checkout": '[ "$3" = "1" ] && ',
    "post-merge": "",
    # Git passes "rebase" or "amend" as $1; both update. Up to 2.4.0 it was
    # '[ "$1" = "rebase" ] && ', and the markers still find that block.
    "post-rewrite": "",
}


def _git_sync_hook_block(hook_name: str, program: _HookProgram | None = None) -> str:
    """Return the marked block that ``hook_name`` runs to update the graph.

    It runs ``program``, by default the copy running now (see ``_hook_program``),
    or the copy on PATH when that one is gone.
    """
    program = program or _hook_program()
    condition = _GIT_SYNC_HOOK_CONDITIONS[hook_name]
    rebase_guard = ""
    if hook_name == "post-checkout":
        # post-rewrite updates the graph once the rebase has replayed local
        # commits. Git skips post-rewrite when nothing is left to replay (no
        # local commits, or all already upstream), so this checkout is then
        # the final tree. The todo list is written before this checkout runs.
        rebase_guard = """\
    elif [ -d "$crg_hook_git_dir/rebase-merge" ] && grep -Eq \\
            '^[[:space:]]*(p|pick|r|reword|e|edit|s|squash|f|fixup|m|merge)[[:space:]]' \\
            "$crg_hook_git_dir/rebase-merge/git-rebase-todo" 2>/dev/null; then
        :
    elif [ -d "$crg_hook_git_dir/rebase-apply" ]; then
        :
"""
    head = f"if {condition}{_any_copy_guard(program)}; then\n" + _hook_cli_function(
        "crg_hook_cli", program, "    "
    )
    body = f"""\
{head}    crg_hook_git_dir=$(git rev-parse --absolute-git-dir 2>/dev/null) || crg_hook_git_dir=""
    crg_hook_root=$(git rev-parse --show-toplevel 2>/dev/null) || crg_hook_root=""
    if [ -z "$crg_hook_git_dir" ] || [ -z "$crg_hook_root" ]; then
        echo "code-review-graph: skipping graph sync; cannot determine the Git worktree." >&2
    elif [ -f "$crg_hook_git_dir/commondir" ] && [ "$CRG_HOOK_WORKTREES" != "1" ]; then
        echo "code-review-graph: skipping graph sync in a linked worktree;" \\
            "set CRG_HOOK_WORKTREES=1 to keep a graph for this worktree too." >&2
{rebase_guard}    else
        crg_hook_cli {_GIT_SYNC_HOOK_COMMAND} --repo "$crg_hook_root" || true
    fi
fi
"""
    return (
        f"{_GIT_SYNC_HOOK_BEGIN_MARKER}\n{_GIT_SYNC_HOOK_NOTE}\n"
        f"{body}{_GIT_SYNC_HOOK_END_MARKER}\n"
    )


_SHELL_INTERPRETERS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "ash"})


def _is_shell_hook(text: str) -> bool:
    """Return whether a shell block can be appended to this hook script.

    Git runs a hook with no shebang through ``/bin/sh``, so that counts as
    shell. Otherwise the interpreter named by the shebang decides, looking
    through ``/usr/bin/env`` and its options.
    """
    if not text.startswith("#!"):
        return True
    parts = text[2:].split("\n", 1)[0].split()
    if not parts:
        return True
    if Path(parts[0]).name == "env":
        # Past env's own options and any NAME=value settings.
        parts = [part for part in parts[1:] if not part.startswith("-") and "=" not in part]
        if not parts:
            return False
    return Path(parts[0]).name in _SHELL_INTERPRETERS


def install_git_sync_hooks(repo_root: Path) -> list[Path]:
    """Install post-checkout, post-merge and post-rewrite hooks that run ``hook-sync``.

    Called automatically by ``code-review-graph install`` next to
    :func:`install_git_hook`, and resolves the hooks directory the same way.
    Each block is appended to an existing hook, never overwriting it (just
    before a final top-level ``exit``, so it runs), and a block written by an
    earlier release is replaced in place. A hook whose
    markers are unbalanced was edited by hand and is left alone, and so is a
    hook written in a language other than shell. The update runs in the
    background, so Git returns at once, and a failed update never fails the
    git command that triggered it.
    """
    hooks_dir = _git_hooks_dir(repo_root)
    if hooks_dir is None:
        return []

    written: list[Path] = []
    program = _hook_program()
    for name in _GIT_SYNC_HOOK_NAMES:
        hook_path = hooks_dir / name
        block = _git_sync_hook_block(name, program)
        if install_plan.exists(hook_path):
            try:
                existing = install_plan.read_text(hook_path, encoding="utf-8")
            except UnicodeDecodeError:
                existing = None
            if existing is None or not _is_shell_hook(existing):
                logger.warning(
                    "%s is not a shell script; leaving it alone. Call "
                    "'code-review-graph %s' from it to keep the graph in sync.",
                    hook_path,
                    _GIT_SYNC_HOOK_COMMAND,
                )
                continue
            if (
                _GIT_SYNC_HOOK_BEGIN_MARKER in existing
                or _GIT_SYNC_HOOK_END_MARKER in existing
            ):
                span = _git_hook_block_span(
                    existing, 0, _GIT_SYNC_HOOK_BEGIN_MARKER, _GIT_SYNC_HOOK_END_MARKER
                )
                if span is None or not _git_hook_markers_balanced(
                    existing, _GIT_SYNC_HOOK_BEGIN_MARKER, _GIT_SYNC_HOOK_END_MARKER
                ):
                    logger.warning(
                        "%s has unbalanced code-review-graph markers; leaving it alone.",
                        hook_path,
                    )
                    continue
                begin, end = span
                updated = _lift_block_above_exit(
                    existing[:begin] + block + existing[end:],
                    _GIT_SYNC_HOOK_BEGIN_MARKER,
                    _GIT_SYNC_HOOK_END_MARKER,
                )
                if updated != existing:
                    install_plan.write_text(hook_path, updated)
            else:
                added = _add_hook_block(existing, block)
                if added is None:
                    _exit_warning(hook_path, _GIT_SYNC_HOOK_COMMAND)
                    continue
                install_plan.write_text(hook_path, added)
        else:
            install_plan.write_text(hook_path, _GIT_HOOK_SHEBANG + block)
        install_plan.chmod(hook_path, 0o755)  # nosec B103 - a hook must be executable
        logger.info("Wrote git %s hook: %s", name, hook_path)
        written.append(hook_path)
    return written


# --- Hook ownership --------------------------------------------------------
#
# A hook entry is this project's to replace only when the command is one this
# project writes. Ownership must never be claimed by an unbounded substring
# search: ``bash /opt/acrg-tools/run.sh`` contains ``crg-`` inside a directory
# name and has nothing to do with this project, and a user's own
# ``code-review-graph build --repo /srv/mono && notify-team`` is their hook,
# not ours. Both survived before this file started merging by command, and both
# have to keep surviving. Where a command cannot be recognised with certainty
# it is kept, and the user is told.

# Shell scripts this project installs. Ownership of a script command is decided
# by the script's own file name, never by a substring of the path around it.
_GENERATED_HOOK_SCRIPTS = frozenset(
    {"crg-update.sh", "crg-session-start.sh", "crg-pre-commit.sh"}
)

_HOOK_SCRIPT_RUNNERS = frozenset({"bash", "sh"})

# Exactly the subcommand-and-flag combinations a released hook has run.
# Anything else after ``code-review-graph`` -- another subcommand, another
# flag, no flag at all -- was written by someone else.
_GENERATED_HOOK_BODIES = (
    "update --quiet --skip-flows",
    "update --quiet",
    "update --skip-flows",
    "status --json",
    "status",
    "detect-changes --brief",
)


def _hook_body_pattern() -> str:
    """Alternate the released bodies, longest first, spaces relaxed."""
    return "|".join(
        r"\s+".join(re.escape(token) for token in body.split())
        for body in sorted(_GENERATED_HOOK_BODIES, key=len, reverse=True)
    )


# The CLI one-liners every release has written, as one anchored pattern. Each
# optional piece is a prelude some release added around the body.
_GENERATED_HOOK_COMMAND_RE = re.compile(
    r"\A(?:"
    r"(?:cat\s*>\s*/dev/null\s*\|\|\s*true;\s*)?"
    r"(?:command\s+-v\s+code-review-graph\s*>/dev/null\s+2>&1\s*\|\|\s*exit\s+0;\s*)?"
    r"(?:git\s+rev-parse\s+--git-dir\s*>/dev/null\s+2>&1\s*&&\s*)?"
    r"code-review-graph\s+(?:" + _hook_body_pattern() + r")"
    r"(?:\s+--repo\s+(?:\"[^\"]*\"|'[^']*'|[^\s\"'|&;<>]+))?"
    r"(?:\s*\|\|\s*(?:true|echo\s+'Not a git repo, skipping'))?"
    # The Codex hook that forwards the event JSON to a payload-scoped subcommand.
    r"|cat\s*\|\s*\{\s*if\s+command\s+-v\s+code-review-graph\s*>/dev/null\s+2>&1;\s*"
    r"then\s+code-review-graph\s+hook-(?:update(?:\s+--existing-only)?|status);\s*"
    r"else\s+cat\s*>/dev/null;\s*fi;\s*\}"
    # The project edit hook that forwards the event JSON to ``hook-update``.
    r"|command\s+-v\s+code-review-graph\s*>/dev/null\s+2>&1\s*&&\s*"
    r"code-review-graph\s+hook-update;\s*cat\s*>/dev/null(?:\s*\|\|\s*true)?"
    r")\Z"
)

# The opt-in steering hook (see generate_steering_hooks_config). It has a
# pattern of its own so that adding or removing it touches nothing else: the
# installer's other command shapes, filed under its matcher, are the user's.
_STEERING_HOOK_COMMAND_RE = re.compile(
    r"\Acat\s*\|\s*\{\s*if\s+command\s+-v\s+code-review-graph\s*>/dev/null\s+2>&1;\s*"
    r"then\s+code-review-graph\s+enrich;\s*"
    r"else\s+cat\s*>/dev/null;\s*fi;\s*\}\s*\|\|\s*true\Z"
)

# Hooks that start the copy which ran ``install`` (see ``_hook_program``). The
# copy is the only part that varies, so each shape is the generated command
# with that part opened up: the running interpreter by its quoted absolute
# path, or ``uvx``. Nothing else about the command may differ.
_PINNED_EXE_RE = r"'(?:[^']|'\"'\"')*'"
_PINNED_GUARD_RE = (
    rf"(?:\[ -x (?P<exe>{_PINNED_EXE_RE}) \]|{re.escape(_UVX_HOOK_PROGRAM.guard)})"
)
# How the pinned interpreter runs this package: ``-P -m``, the bootstrap
# 2.4.0.1 wrote on Python 3.10, or the plain ``-m`` that hooks carried before.
_PINNED_CLI_ARGS_RE = "|".join(
    re.escape(_sh_words(args))
    for args in (SAFE_PATH_CLI_ARGS, PY310_CLI_ARGS, ("-m", "code_review_graph"))
)
_PINNED_COMMAND_RE = (
    rf"(?(exe)(?P=exe) (?:{_PINNED_CLI_ARGS_RE})|{re.escape(_UVX_HOOK_PROGRAM.command)})"
)
_PINNED_SENTINEL = _HookProgram("\x00guard\x00", "\x00command\x00")


def _pinned_shape(text: str) -> re.Pattern[str]:
    """Compile ``text``, made with ``_PINNED_SENTINEL``, into a pattern for any copy."""
    pattern = (
        re.escape(text)
        .replace(re.escape(_PINNED_SENTINEL.guard), _PINNED_GUARD_RE, 1)
        .replace(re.escape(_PINNED_SENTINEL.command), _PINNED_COMMAND_RE, 1)
    )
    return re.compile(rf"\A{pattern}\Z")


# Each is compiled on its own: the copy's group name may appear once per pattern.
# The project hooks go in Claude Code, Qoder and CodeBuddy settings, the Codex
# ones in Codex's hooks.json.
_PINNED_PROJECT_HOOK_COMMAND_RES = tuple(
    _pinned_shape(text)
    for text in (
        _claude_update_hook_command(_PINNED_SENTINEL),
        _claude_session_hook_command(_PINNED_SENTINEL),
        _claude_session_hook_command(_PINNED_SENTINEL, _v2401_session_status_body),
        _claude_session_hook_command(_PINNED_SENTINEL, _legacy_session_status_body),
    )
)
_PINNED_CODEX_HOOK_COMMAND_RES = tuple(
    _pinned_shape(_codex_hook_command(subcommand, _PINNED_SENTINEL))
    for subcommand in (_CODEX_UPDATE_SUBCOMMAND, "hook-update", "hook-status")
)
_PINNED_STEERING_HOOK_COMMAND_RE = _pinned_shape(
    f"{_codex_hook_command('enrich', _PINNED_SENTINEL)} || true"
)


def _is_pinned_project_hook_command(command: Any) -> bool:
    """Return whether ``command`` is a project edit or session hook that names its copy."""
    return isinstance(command, str) and any(
        pattern.match(command) for pattern in _PINNED_PROJECT_HOOK_COMMAND_RES
    )


def _is_pinned_codex_hook_command(command: Any) -> bool:
    """Return whether ``command`` is a Codex hook that names its copy."""
    return isinstance(command, str) and any(
        pattern.match(command) for pattern in _PINNED_CODEX_HOOK_COMMAND_RES
    )


def _is_pinned_hook_command(command: Any) -> bool:
    """Return whether ``command`` is any hook ``install`` writes that names its copy."""
    return _is_pinned_project_hook_command(command) or _is_pinned_codex_hook_command(command)

# Loose spellings that merely *mention* this project. Used only to tell the
# user about a hook that was kept because it could not be recognised; never to
# claim one.
_HOOK_MENTION_MARKERS = ("code-review-graph", "code_review_graph", "crg-")

# Matchers this project has written, per hook event. A group filed under any
# other matcher belongs to whoever wrote it, even when a command inside it
# resembles ours -- a user's PostToolUse hook on matcher ``Write`` is theirs.
_GENERATED_HOOK_MATCHERS: dict[str, frozenset[str | None]] = {
    "PostToolUse": frozenset({"Edit|Write", "Edit|Write|Bash", "Write|Edit|Bash"}),
    "SessionStart": frozenset({"", None, "startup|resume"}),
    "AfterTool": frozenset({"write_file|replace"}),
    "PreToolUse": frozenset({"Grep|Glob|Bash|Read"}),
}


# Characters that begin a second command or a redirection. A word carrying one
# of these unquoted is not part of a path, so the line is a compound command
# somebody wrote, not a plain call to one of our scripts.
_SHELL_OPERATOR_RE = re.compile(r"[|&;<>`]|\$\(")

# A word that opens a fresh argument -- an option, an absolute POSIX path, a
# Windows drive or UNC path -- and so cannot be the continuation of the
# previous word's path.
_NEW_ARGUMENT_RE = re.compile(r"\A(?:[-/\\]|[A-Za-z]:[\\/])")


def _shell_words(command: str) -> list[tuple[str, str]] | None:
    """Split ``command`` into shell words as ``(raw, unquoted)`` pairs.

    ``str.split`` is the wrong tool: it cannot see through ``"..."`` and it
    breaks ``/Users/jo smith/hooks/crg-update.sh`` -- one path on a home
    directory with a space in it -- into two words. ``shlex`` understands
    quoting, and non-POSIX mode leaves backslashes alone so a Windows path
    survives the trip. Returns None for a line no shell could parse, such as
    one with an unterminated quote; nothing about such a line is certain
    enough to act on.
    """
    lexer = shlex.shlex(command, posix=False, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        raw_words = list(lexer)
    except ValueError:
        return None
    return [(word, _unquote_word(word)) for word in raw_words]


def _unquote_word(word: str) -> str:
    """Strip one layer of matching surrounding quotes from a shell word."""
    for quote in ('"', "'"):
        if len(word) >= 2 and word.startswith(quote) and word.endswith(quote):
            return word[1:-1]
    return word


def _is_generated_hook_script(command: str) -> bool:
    """Return whether ``command`` just runs a hook script this project writes.

    Ownership is the script's own file name, so the answer must not depend on
    how the path leading to it is spelled: quoted or bare, absolute or
    relative, ``/`` or ``\\``, with a space in the home directory, with a
    trailing argument. What still disqualifies a command is a second program:
    a chained or redirected command, or one of our scripts passed as an
    argument to somebody else's.
    """
    words = _shell_words(command)
    if not words:
        return False
    # A quoted word's contents are literal, so an operator character inside
    # one is part of the path and not a chained command.
    if any(raw == value and _SHELL_OPERATOR_RE.search(value) for raw, value in words):
        return False
    values = [value for _raw, value in words]
    start = (
        1
        if len(values) > 1 and _launcher_basename(values[0]) in _HOOK_SCRIPT_RUNNERS
        else 0
    )
    # An unquoted path with a space in it arrives as several words, so grow the
    # candidate one word at a time. Stop as soon as the next word opens a new
    # argument, or the previous one already ended in a script of its own,
    # because then the words are two arguments rather than one path.
    for end in range(start + 1, len(values) + 1):
        if end > start + 1:
            if _NEW_ARGUMENT_RE.match(values[end - 1]):
                break
            if values[end - 2].lower().endswith(".sh"):
                break
        if _launcher_basename(" ".join(values[start:end])) in _GENERATED_HOOK_SCRIPTS:
            return True
    return False


def _is_generated_hook_command(command: Any) -> bool:
    """Return whether ``command`` is a hook command this project writes.

    Only the exact command shapes released versions emit count. Anything else
    that merely mentions this project -- a different subcommand, extra flags, a
    second command chained on with ``&&``, an unrelated path that happens to
    contain ``crg-`` -- belongs to the user and is left in place.
    """
    if not isinstance(command, str):
        return False
    stripped = command.strip()
    if not stripped:
        return False
    return (
        bool(_GENERATED_HOOK_COMMAND_RE.match(stripped))
        or _is_pinned_hook_command(stripped)
        or _is_generated_hook_script(stripped)
    )


def _is_steering_hook_command(command: Any) -> bool:
    """Return whether ``command`` is the steering hook this project writes."""
    if not isinstance(command, str):
        return False
    stripped = command.strip()
    return bool(
        _STEERING_HOOK_COMMAND_RE.match(stripped)
        or _PINNED_STEERING_HOOK_COMMAND_RE.match(stripped)
    )


def _report_kept_hook(command: Any) -> None:
    """Say that a hook mentioning this project was deliberately left alone.

    Certainty is the condition for touching someone's configuration. When a
    command mentions this project but is not a shape it writes, the hook stays
    and the user is told, rather than being deleted on a guess.
    """
    if not isinstance(command, str):
        return
    if not any(marker in command for marker in _HOOK_MENTION_MARKERS):
        return
    safe = "".join(char for char in command if char.isprintable())[:160]
    print(f"  kept a hook command this installer did not write: {safe}")


def _allowed_hook_matchers(event_name: str, new_entries: Sequence[Any]) -> frozenset[Any]:
    """Return the matchers under which a group may be claimed for this event."""
    allowed: set[Any] = set(_GENERATED_HOOK_MATCHERS.get(event_name, frozenset()))
    for entry in new_entries:
        if isinstance(entry, dict):
            matcher = entry.get("matcher")
            if isinstance(matcher, str) or matcher is None:
                allowed.add(matcher)
    return frozenset(allowed)


def _merge_hook_entries(
    existing: Any,
    new_entries: list[Any],
    event_name: str = "",
    owns: Callable[[Any], bool] = _is_generated_hook_command,
) -> list[Any]:
    """Return ``existing`` with our own hook groups replaced by ``new_entries``.

    Comparing whole entries (or exact command strings) only ever recognises the
    hook the running version would write, so any change to the command left the
    previous release's hook in place and appended a second one beside it, and
    the repository then ran two code-review-graph hooks on one event.

    Ownership is therefore decided by the command, bounded twice over: the
    command has to be one of the shapes this project emits, and the group has
    to sit under a matcher this project has written for this event. A group
    that also holds a hook someone else wrote keeps that hook, and the
    replacement lands where the old group sat rather than at the end, so a hook
    that ran first goes on running first. ``owns`` narrows the commands claimed.
    """
    allowed = _allowed_hook_matchers(event_name, new_entries)
    kept: list[Any] = []
    insert_at: int | None = None
    for group in existing if isinstance(existing, list) else []:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            kept.append(group)
            continue
        matcher = group.get("matcher")
        if not (isinstance(matcher, str) or matcher is None) or matcher not in allowed:
            kept.append(group)
            for hook in group["hooks"]:
                if isinstance(hook, dict):
                    _report_kept_hook(hook.get("command"))
            continue
        nested = group["hooks"]
        survivors = [
            hook
            for hook in nested
            if not (isinstance(hook, dict) and owns(hook.get("command")))
        ]
        for hook in survivors:
            if isinstance(hook, dict):
                _report_kept_hook(hook.get("command"))
        if len(survivors) == len(nested):
            kept.append(group)
            continue
        if not survivors:
            if insert_at is None:
                insert_at = len(kept)  # the whole group was ours
            continue
        kept.append({**group, "hooks": survivors})
        if insert_at is None:
            insert_at = len(kept)
    if insert_at is None:
        insert_at = len(kept)
    return kept[:insert_at] + list(new_entries) + kept[insert_at:]


def _merge_flat_hook_entries(existing: Any, new_entries: list[Any]) -> list[Any]:
    """The same replacement rule for a flat, one-level hook list (Cursor)."""
    kept: list[Any] = []
    insert_at: int | None = None
    for hook in existing if isinstance(existing, list) else []:
        if isinstance(hook, dict) and _is_generated_hook_command(hook.get("command")):
            if insert_at is None:
                insert_at = len(kept)
            continue
        if isinstance(hook, dict):
            _report_kept_hook(hook.get("command"))
        kept.append(hook)
    if insert_at is None:
        insert_at = len(kept)
    return kept[:insert_at] + list(new_entries) + kept[insert_at:]


def _report_settings_left_alone(label: str, path: Path, problem: str) -> None:
    print(
        f"  {label}: {path} {problem} — left unchanged to avoid data loss. "
        f"Please add the hooks manually."
    )


def _read_settings_for_merge(
    path: Path, label: str, events: Iterable[str],
) -> tuple[str, dict[str, Any]] | None:
    """Return a hook settings file's text and parsed object, or None to leave it.

    Merging onto an empty dict whenever a file fails strict JSON replaces all of
    it with our hooks, so one comment or trailing comma used to cost the user
    every setting they had, with no backup. JSONC is read as JSONC, and a file
    that cannot be merged is named and left alone, as
    :func:`install_platform_configs` does for MCP entries.
    """
    if not install_plan.exists(path):
        return "", {}
    try:
        # Bytes, because text mode would rewrite CRLF line endings on the way
        # through, and strict UTF-8, because replacing a bad byte and writing the
        # file back would corrupt it.
        raw = install_plan.read_bytes(path).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        _report_settings_left_alone(label, path, f"could not be read ({exc})")
        return None
    if jsonc.has_unclosed_comment(raw):
        # Our hooks would land inside the comment: written, reported, never run.
        _report_settings_left_alone(label, path, "has a /* comment that is never closed")
        return None
    stripped = _strip_jsonc(raw)
    if not stripped.strip():
        return raw, {}
    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, RecursionError):
        _report_settings_left_alone(label, path, "contains unparseable JSON")
        return None
    if not isinstance(parsed, dict):
        _report_settings_left_alone(label, path, "is valid JSON but not a top-level object")
        return None
    hooks = parsed.get("hooks", {})
    if not isinstance(hooks, dict):
        _report_settings_left_alone(label, path, "has a 'hooks' setting that is not an object")
        return None
    wrong_shape = sorted(
        event for event in events if event in hooks and not isinstance(hooks[event], list)
    )
    if wrong_shape:
        _report_settings_left_alone(
            label, path, f"has hook settings that are not lists ({', '.join(wrong_shape)})",
        )
        return None
    return raw, parsed


def _splice_merged_settings(
    raw: str, before: dict[str, Any], merged: dict[str, Any],
) -> str | None:
    """Apply only what changed to a commented settings file, or return None.

    Replacing a value deletes any comment inside it, so a change that would do
    that is refused rather than made.
    """
    try:
        if not jsonc.tokenize(raw):
            # Comments but no JSON document yet: keep them above what we write.
            body = json.dumps(merged, indent=2, ensure_ascii=False)
            return raw.rstrip("\n") + "\n" + body + "\n"
        text = raw
        changes: list[tuple[tuple[str, ...], Any]] = []
        for key, value in merged.items():
            if key == "hooks" and "hooks" in before:
                changes.extend(
                    (("hooks", event), entries)
                    for event, entries in value.items()
                    if event not in before["hooks"] or before["hooks"][event] != entries
                )
            elif key not in before or before[key] != value:
                changes.append(((key,), value))
        for member_path, value in changes:
            exists = (
                member_path[-1] in before["hooks"]
                if len(member_path) == 2
                else member_path[0] in before
            )
            if exists and jsonc.value_has_comments(text, member_path):
                return None
            text = jsonc.set_member(text, member_path, value)
        # A duplicate key, for one, can make the edit land on the wrong member.
        if json.loads(_strip_jsonc(text)) != merged:
            return None
    except (ValueError, KeyError, IndexError, RecursionError):
        return None
    return text


def _write_merged_settings(
    path: Path, raw: str, merged: dict[str, Any], label: str,
) -> bool:
    """Write merged hook settings, keeping a backup and every comment.

    Returns False when the file was left alone instead. A file that already
    holds these settings is not touched, so reinstalling neither rewrites it nor
    leaves a backup that is the same as the file. An existing backup is kept:
    it is the copy from before the first install, and a later install that
    changes the file must not replace it with our own earlier edit.
    """
    spliced: str | None = None
    if raw.strip() and not jsonc.has_comments(raw):
        try:
            unchanged = json.loads(_strip_jsonc(raw)) == merged
        except (ValueError, RecursionError):
            unchanged = False
        if unchanged:
            return True
    if jsonc.has_comments(raw):
        stripped = _strip_jsonc(raw)
        before = json.loads(stripped) if stripped.strip() else {}
        if merged == before:
            return True
        spliced = _splice_merged_settings(raw, before, merged)
        if spliced is None:
            _report_settings_left_alone(
                label, path, "has comments this installer cannot keep through the edit",
            )
            return False
    backup_path = path.with_name(f"{path.name}.bak")
    if raw.strip() and install_plan.lexists(backup_path):
        logger.info("Kept the existing backup %s", backup_path)
    elif raw.strip():
        try:
            install_plan.copy_file(path, backup_path)
        except OSError as exc:
            _report_settings_left_alone(label, path, f"could not be backed up ({exc})")
            return False
        logger.info("Backed up existing settings to %s", backup_path)
    if spliced is not None:
        install_plan.write_bytes(path, spliced.encode("utf-8"))
    else:
        install_plan.write_text(path, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
    return True


def _merge_hooks_into_settings(
    settings_dir: Path,
    hooks_config: dict[str, Any],
    label: str = "Claude Code",
    owns: Callable[[Any], bool] = _is_generated_hook_command,
) -> Path | None:
    """Merge hook entries into a project settings file without clobbering users.

    ``owns`` says which commands are ours to replace. Returns the settings
    path, or None when the file had to be left alone.
    """
    settings_path = settings_dir / "settings.json"

    new_hooks = hooks_config.get("hooks", {})
    loaded = _read_settings_for_merge(settings_path, label, new_hooks)
    if loaded is None:
        return None
    raw, existing = loaded

    merged_hooks = dict(existing.get("hooks", {}))
    for hook_name, hook_entries in new_hooks.items():
        if hook_name in merged_hooks:
            merged_hooks[hook_name] = _merge_hook_entries(
                merged_hooks[hook_name], hook_entries, hook_name, owns
            )
        else:
            merged_hooks[hook_name] = hook_entries

    existing["hooks"] = merged_hooks

    if not _write_merged_settings(settings_path, raw, existing, label):
        return None
    logger.info("Wrote hooks config: %s", settings_path)
    return settings_path


def install_hooks(repo_root: Path, platform: str = "claude") -> Path | None:
    """Write hooks config to platform-specific settings.json.

    Merges new hook entries into existing settings, preserving both
    non-hook configuration and user-defined hooks.  A backup of the
    original file is created before any modifications.

    Args:
        repo_root: Repository root directory.
        platform: Target platform ("claude" or "qoder").

    Returns:
        The settings path, or None when the file had to be left alone.
    """
    if platform == "qoder":
        settings_dir = repo_root / ".qoder"
    else:
        settings_dir = repo_root / ".claude"
    return _merge_hooks_into_settings(
        settings_dir, generate_hooks_config(repo_root), PLATFORMS[platform]["name"],
    )


def install_steering_hook(repo_root: Path) -> Path | None:
    """Add the opt-in steering hook to the project's Claude Code settings.

    Returns the settings path, or None when the file had to be left alone.
    """
    return _merge_hooks_into_settings(
        repo_root / ".claude",
        generate_steering_hooks_config(),
        owns=_is_steering_hook_command,
    )


def install_codebuddy_hooks(repo_root: Path) -> Path | None:
    """Install runtime-resolved POSIX hooks in .codebuddy/settings.json.

    CodeBuddy uses the same nested hook schema and POSIX-shell execution
    model as the existing project hooks. The shared generator deliberately
    resolves the checkout at hook runtime instead of embedding the installer's
    absolute path, so committed settings work for every collaborator.
    """
    hooks_config = generate_hooks_config(repo_root)
    # CodeBuddy's Bash tool can create or rewrite files without going through
    # Edit/Write, so its PostToolUse contract also observes Bash. The command
    # itself still resolves the repository dynamically at hook runtime.
    hooks_config["hooks"]["PostToolUse"][0]["matcher"] = "Edit|Write|Bash"
    return _merge_hooks_into_settings(
        repo_root / ".codebuddy",
        hooks_config,
        PLATFORMS["codebuddy"]["name"],
    )


def install_codex_hooks(repo_root: Path) -> Path | None:
    """Write native Codex hooks config to the active Codex home.

    Merges code-review-graph hook entries into any existing hooks.json,
    preserving user-defined hook entries and other top-level settings.
    A backup of the original file is created before modifications.

    Returns the hooks path, or None when the file had to be left alone.
    """
    codex_dir = _codex_home()
    hooks_path = codex_dir / "hooks.json"

    hooks_config = generate_codex_hooks_config(repo_root)
    new_hooks = hooks_config.get("hooks", {})
    loaded = _read_settings_for_merge(hooks_path, PLATFORMS["codex"]["name"], new_hooks)
    if loaded is None:
        return None
    raw, existing = loaded

    merged_hooks = dict(existing.get("hooks", {}))
    for hook_name, hook_entries in new_hooks.items():
        if hook_name in merged_hooks:
            merged_hooks[hook_name] = _merge_hook_entries(
                merged_hooks[hook_name], hook_entries, hook_name
            )
        else:
            merged_hooks[hook_name] = hook_entries

    existing["hooks"] = merged_hooks
    if not _write_merged_settings(hooks_path, raw, existing, PLATFORMS["codex"]["name"]):
        return None
    logger.info("Wrote Codex hooks config: %s", hooks_path)
    return hooks_path


def install_codex_skill() -> Path | None:
    """Install the bundled global Codex skill in the active Codex home."""

    from .codex_skill import install_codex_skill as _install

    return _install()


_CLAUDE_MD_SECTION_MARKER = "<!-- code-review-graph MCP tools -->"

# Closes the managed block so reinstall can replace it without guessing where it
# ends. Releases before this shipped only the opening marker; those blocks are
# matched by their full text instead, see _legacy_instructions.
_CLAUDE_MD_SECTION_END_MARKER = "<!-- /code-review-graph MCP tools -->"

# Shared across every platform instruction file so the wording stays identical.
_INSTRUCTION_INTRO = """**This project has a knowledge graph. Start with the code-review-graph
MCP tools to narrow scope, then read the source.** The graph is cheaper than scanning files and
gives you structural context (callers, dependents, test coverage) that file search cannot."""

_INSTRUCTION_GUARDRAILS = """### Verify in the source

- Answer from `include_source=True, expand_neighbors=True`; read a file only if truncated.
- Do not change code from graph output alone: for any non-trivial change,
  read the implementation and the relevant tests before concluding.
- Verify the exact source when touching behavior, database logic, migrations, retries, fallbacks,
  recovery, or compatibility code.
- When the graph and the source disagree, the source wins. The graph may be stale.
- An empty graph result can mean "not indexed" or "not statically visible", not "does not exist"."""

_CLAUDE_MD_SECTION = f"""{_CLAUDE_MD_SECTION_MARKER}
## MCP Tools: code-review-graph

{_INSTRUCTION_INTRO}

### When to use graph tools FIRST

- **Exploring code**: `semantic_search_nodes_tool(include_source=True, expand_neighbors=True)`
- **Understanding impact**: `get_impact_radius_tool` instead of manually tracing imports
- **Code review**: `detect_changes_tool` + `get_review_context_tool` instead of reading entire files
- **Finding relationships**: `query_graph_tool` with callers_of/callees_of/imports_of/tests_for
- **Architecture questions**: `get_architecture_overview_tool` + `list_communities_tool`

{_INSTRUCTION_GUARDRAILS}

### Key Tools

| Tool | Use when |
| ------ | ---------- |
| `detect_changes_tool` | Reviewing code changes — gives risk-scored analysis |
| `get_review_context_tool` | Need source snippets for review — token-efficient |
| `get_impact_radius_tool` | Understanding blast radius of a change |
| `get_affected_flows_tool` | Finding which execution paths are impacted |
| `query_graph_tool` | Tracing callers, callees, imports, tests, dependencies |
| `semantic_search_nodes_tool` | Finding functions/classes by name or keyword |
| `get_architecture_overview_tool` | Understanding high-level codebase structure |
| `refactor_tool` | Planning renames, finding dead code |

### Workflow

1. The graph auto-updates on file changes (via hooks).
2. Use `detect_changes_tool` for code review.
3. Use `get_affected_flows_tool` to understand impact.
4. Use `query_graph_tool` pattern=\"tests_for\" to check coverage.
{_CLAUDE_MD_SECTION_END_MARKER}
"""

# Copilot-specific instruction file content: uses VS Code tool references and
# includes YAML front matter so Copilot Chat applies it across the workspace.
_COPILOT_SECTION = f"""---
applyTo: '**'
description: >-
  Use code-review-graph MCP tools for token-efficient
  codebase exploration and code review.
---

{_CLAUDE_MD_SECTION_MARKER}
## MCP Tools: code-review-graph

{_INSTRUCTION_INTRO}

### When to use graph tools FIRST

- **Exploring code**: `semantic_search_nodes_tool` or `query_graph_tool`
- **Understanding impact**: `get_impact_radius_tool`
- **Code review**: `detect_changes_tool` + `get_review_context_tool`
- **Finding relationships**: `query_graph_tool` callers_of/callees_of
- **Architecture questions**: `get_architecture_overview_tool`

{_INSTRUCTION_GUARDRAILS}

### Key Tools

| Tool | Use when |
| ------ | ---------- |
| `detect_changes_tool` | Risk-scored change analysis |
| `get_review_context_tool` | Token-efficient source snippets |
| `get_impact_radius_tool` | Blast radius of a change |
| `get_affected_flows_tool` | Impacted execution paths |
| `query_graph_tool` | Trace callers, callees, imports, tests |
| `semantic_search_nodes_tool` | Find functions/classes by keyword |
| `get_architecture_overview_tool` | High-level structure |
| `refactor_tool` | Rename planning, dead code |

### Workflow

1. The graph auto-updates on file changes (via hooks).
2. Use `detect_changes_tool` for code review.
3. Use `get_affected_flows_tool` to understand impact.
4. Use `query_graph_tool` pattern=\"tests_for\" to check coverage.
{_CLAUDE_MD_SECTION_END_MARKER}
"""

# Maps instruction file path → (marker, section) for files that need content
# different from the default _CLAUDE_MD_SECTION. Legacy paths remain here so
# uninstall can identify sections written by older releases.
_PLATFORM_INSTRUCTION_CUSTOM_SECTIONS: dict[str, tuple[str, str]] = {
    ".github/instructions/code-review-graph.instructions.md": (
        _CLAUDE_MD_SECTION_MARKER,
        _COPILOT_SECTION,
    ),
    ".github/code-review-graph.instruction.md": (_CLAUDE_MD_SECTION_MARKER, _COPILOT_SECTION),
}


def _known_instruction_sections() -> tuple[str, ...]:
    """Every block text this project has ever generated, longest first.

    Longest first matters: a shorter variant that happens to be contained in a
    longer one must never win the match and leave the tail behind.
    """
    current = (_CLAUDE_MD_SECTION, _COPILOT_SECTION)
    return tuple(sorted({*current, *LEGACY_INSTRUCTION_SECTIONS}, key=len, reverse=True))


def _upgrade_managed_block(existing: str, section: str) -> str | None:
    """Replace a previously generated block with ``section``.

    Only text that exactly equals a known generated block is ever rewritten, so
    anything the user wrote around it survives byte for byte. Blocks predating
    the end marker have no closing boundary, which is why nothing here searches
    for one; guessing where such a block stops would eat user content.

    Returns the new file content, or None when the marker is present but no
    known block is, meaning someone edited the block by hand.
    """
    stale = [
        block
        for block in _known_instruction_sections()
        if block != section and block in existing
    ]
    if not stale:
        return None
    # Anchor on the longest match, then drop any duplicate blocks an older
    # release left behind. Splitting around the anchor keeps the cleanup away
    # from the text being written in, which a plain str.replace would not.
    head = stale[0]
    index = existing.index(head)
    before, after = existing[:index], existing[index + len(head) :]
    for block in stale[1:]:
        before = before.replace(block, "")
        after = after.replace(block, "")
    if section in before or section in after:
        # The current block is already there; the stale ones were duplicates.
        return before + after
    return before + section + after


def _inject_instructions(file_path: Path, marker: str, section: str) -> str:
    """Create, or upgrade in place, the managed instruction block in a file.

    Returns one of:

    - ``"created"``: the block was written for the first time, creating the
      file or appending to one that had no block.
    - ``"updated"``: an older generated block was replaced with the current one.
    - ``"unchanged"``: the file already holds the current block, byte for byte.
      Nothing is written, so repeated installs do not touch the file.
    - ``"conflict"``: the marker is present but the block matches nothing this
      project generated, so it was hand-edited. The file is left alone and the
      caller is expected to tell the user about it.
    """
    existing = ""
    if install_plan.exists(file_path):
        existing = install_plan.read_text(file_path, encoding="utf-8", errors="replace")

    if marker in existing:
        upgraded = _upgrade_managed_block(existing, section)
        if upgraded is None:
            if section in existing:
                logger.info("%s already holds the current instructions.", file_path.name)
                return "unchanged"
            logger.warning(
                "%s has a hand-edited code-review-graph section; leaving it alone.",
                file_path,
            )
            return "conflict"
        install_plan.write_text(file_path, upgraded)
        logger.info("Updated the MCP tools section in %s", file_path)
        return "updated"

    separator = "\n" if existing and not existing.endswith("\n") else ""
    extra_newline = "\n" if existing else ""
    install_plan.write_text(file_path, existing + separator + extra_newline + section)
    logger.info("Appended MCP tools section to %s", file_path)
    return "created"


def inject_claude_md(repo_root: Path) -> str:
    """Create or upgrade the MCP tools section in CLAUDE.md.

    Returns the outcome string documented on ``_inject_instructions``.
    """
    return _inject_instructions(
        repo_root / "CLAUDE.md",
        _CLAUDE_MD_SECTION_MARKER,
        _CLAUDE_MD_SECTION,
    )


# Cross-platform instruction files and which platforms own each one.
# Used to filter writes when the user passes --platform <X>: only files
# whose owner set includes the target (or "all") are written.
_PLATFORM_INSTRUCTION_FILES: dict[str, tuple[str, ...]] = {
    "AGENTS.md": (
        "cursor", "opencode", "mimo", "antigravity", "codex", "hermes", "dsh", "atomcode",
    ),
    "GEMINI.md": ("antigravity", "gemini-cli"),
    ".cursorrules": ("cursor",),
    ".windsurfrules": ("windsurf",),
    "QODER.md": ("qoder",),
    ".kiro/steering/code-review-graph.md": ("kiro",),
    ".github/instructions/code-review-graph.instructions.md": ("copilot", "copilot-cli"),
    "CODEBUDDY.md": ("codebuddy",),
}

# Superseded paths written by older releases. Reinstall removes only the exact
# generated section and leaves any user-authored content intact.
_LEGACY_PLATFORM_INSTRUCTION_FILES: dict[str, tuple[str, ...]] = {
    ".github/code-review-graph.instruction.md": ("copilot", "copilot-cli"),
}


def _remove_legacy_instruction_file(path: Path) -> None:
    """Strip an exact generated section from a superseded instruction file."""
    if not install_plan.exists(path):
        return
    content = install_plan.read_text(path, encoding="utf-8", errors="replace")
    if _CLAUDE_MD_SECTION_MARKER not in content:
        return
    # Longest first, so removing a long block cannot leave the tail of a shorter
    # variant it contains. Anything not generated by this project is left alone.
    for section in _known_instruction_sections():
        content = content.replace(section, "")
    if _CLAUDE_MD_SECTION_MARKER in content:
        return
    if content.strip():
        install_plan.write_text(path, content.rstrip() + "\n")
        logger.info("Removed legacy instruction section from %s", path)
    else:
        install_plan.unlink(path)
        logger.info("Removed legacy instruction file %s", path)


# --- Gemini CLI hooks + skills (workspace-level: .gemini/) ---

_GEMINI_CLI_HOOK_FILENAMES = ("crg-session-start.sh", "crg-update.sh")


def install_gemini_cli_hooks(repo_root: Path) -> Path | None:
    """Install Gemini CLI hooks in .gemini/settings.json and write hook scripts.

    Hooks schema reference:
    - https://geminicli.com/docs/hooks/reference/

    This is workspace-scoped (project) configuration: .gemini/settings.json

    Returns the settings path, or None when the file had to be left alone.
    """
    settings_dir = repo_root / ".gemini"
    settings_path = settings_dir / "settings.json"

    label = PLATFORMS["gemini-cli"]["name"]
    loaded = _read_settings_for_merge(settings_path, label, ("SessionStart", "AfterTool"))
    if loaded is None:
        return None
    raw, existing = loaded

    repo_arg = repo_root.resolve().as_posix()
    cli_function = _hook_cli_function("crg", _hook_program(), "")
    session_start_script = """\
#!/usr/bin/env bash
# code-review-graph: session start status (Gemini CLI hook)
# Must output ONLY JSON on stdout. Logs go to stderr. Never blocks the session.
set -euo pipefail

cat > /dev/null || true

__CRG_FUNCTION__
msg="$(crg status --repo "__CRG_REPO__" 2>&1 | head -n 1 || true)"

CRG_MSG="$msg" python3 -c '
import json,os
m=os.environ.get("CRG_MSG","")
print(json.dumps({"systemMessage":m,"suppressOutput":True}))
' 2>/dev/null || echo '{"suppressOutput": true}'
exit 0
"""
    session_start_script = session_start_script.replace(
        "__CRG_REPO__", repo_arg
    ).replace("__CRG_FUNCTION__\n", cli_function)

    update_script = """\
#!/usr/bin/env bash
# code-review-graph: incremental update after write/replace (Gemini CLI hook)
# Must output ONLY JSON on stdout. Low-noise: no systemMessage.
set -euo pipefail

cat > /dev/null || true

__CRG_FUNCTION__
crg update --skip-flows --repo "__CRG_REPO__" >/dev/null 2>&1 || true
echo '{"suppressOutput": true}'
exit 0
"""
    update_script = update_script.replace("__CRG_REPO__", repo_arg).replace(
        "__CRG_FUNCTION__\n", cli_function
    )

    hooks_obj = existing.get("hooks", {})

    def _ensure_group(
        event_name: str, matcher: str, hook_command: str, name: str, timeout: int,
    ) -> None:
        # Replace whatever shape a previous release wrote for this event rather
        # than appending a second code-review-graph hook beside it.
        arr = hooks_obj.get(event_name, [])
        hooks_obj[event_name] = _merge_hook_entries(
            arr,
            [
                {
                    "matcher": matcher,
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command,
                            "name": name,
                            "timeout": timeout,
                        }
                    ],
                }
            ],
            event_name,
        )

    _ensure_group(
        event_name="SessionStart",
        matcher="",
        hook_command=f"bash .gemini/hooks/{_GEMINI_CLI_HOOK_FILENAMES[0]}",
        name="code-review-graph status",
        timeout=10_000,
    )
    _ensure_group(
        event_name="AfterTool",
        matcher="write_file|replace",
        hook_command=f"bash .gemini/hooks/{_GEMINI_CLI_HOOK_FILENAMES[1]}",
        name="code-review-graph update",
        timeout=30_000,
    )

    existing["hooks"] = hooks_obj
    if not _write_merged_settings(settings_path, raw, existing, label):
        # The unchanged settings may still run the scripts already there.
        return None
    logger.info("Wrote Gemini CLI hooks config: %s", settings_path)

    hooks_dir = settings_dir / "hooks"
    for filename, content in zip(
        _GEMINI_CLI_HOOK_FILENAMES, (session_start_script, update_script)
    ):
        script_path = hooks_dir / filename
        install_plan.write_text(script_path, content)
        install_plan.chmod(script_path, 0o755)  # nosec B103 - a hook must be executable
    return settings_path


def install_gemini_cli_skills(repo_root: Path) -> Path:
    """Install Gemini CLI Agent Skills in .gemini/skills/<skill>/SKILL.md."""
    skills_root = repo_root / ".gemini" / "skills"

    for filename, skill in _SKILLS.items():
        slug = filename.rsplit(".", 1)[0]
        skill_path = skills_root / slug / "SKILL.md"
        content = (
            "---\n"
            f"name: {slug}\n"
            f"description: {skill['description']}\n"
            "---\n\n"
            f"{skill['body']}\n"
        )
        install_plan.write_text(skill_path, content)
        logger.info("Wrote Gemini CLI skill: %s", skill_path)

    return skills_root


def install_codebuddy_skills(repo_root: Path) -> Path:
    """Install project skills in .codebuddy/skills/<name>/SKILL.md."""
    skills_root = repo_root / ".codebuddy" / "skills"

    for filename, skill in _SKILLS.items():
        slug = filename.rsplit(".", 1)[0]
        skill_path = skills_root / slug / "SKILL.md"
        content = (
            "---\n"
            f"name: {slug}\n"
            f"description: {skill['description']}\n"
            "---\n\n"
            f"{skill['body']}\n"
        )
        install_plan.write_text(skill_path, content)
        logger.info("Wrote CodeBuddy skill: %s", skill_path)

    return skills_root


def inject_platform_instructions(repo_root: Path, target: str = "all") -> list[str]:
    """Inject 'use graph first' instructions into platform rule files.

    Writes AGENTS.md, GEMINI.md, .cursorrules, and/or .windsurfrules
    depending on ``target``:

    - ``"all"`` (default): writes every file — matches pre-filter behavior.
    - ``"claude"``: writes nothing (CLAUDE.md is handled by ``inject_claude_md``).
    - any other platform key (``cursor``, ``windsurf``, ``antigravity``,
      ``opencode``, ``codex``): writes only the files associated with that platform.

    Returns list of filenames that were created or updated. Use
    ``inject_instruction_files`` when the caller also needs to know which files
    were left alone because someone edited the block by hand.
    """
    outcomes = inject_instruction_files(repo_root, target=target, include_claude_md=False)
    return [name for name, outcome in outcomes.items() if outcome in ("created", "updated")]


def instruction_file_wanted(
    owners: Iterable[str], target: str, platforms: Iterable[str] | None = None
) -> bool:
    """Return whether an instruction file read by ``owners`` is written for ``target``.

    ``platforms`` narrows ``"all"`` to the platforms ``install`` selected.
    """
    if target != "all":
        return target in owners
    return platforms is None or not set(owners).isdisjoint(platforms)


def inject_instruction_files(
    repo_root: Path,
    target: str = "all",
    *,
    include_claude_md: bool = True,
    platforms: Iterable[str] | None = None,
) -> dict[str, str]:
    """Write every instruction file for ``target`` and report what happened.

    Maps each filename to ``"created"``, ``"updated"``, ``"unchanged"`` or
    ``"conflict"``, as documented on ``_inject_instructions``. This is the entry
    point the install command uses so it can tell the user which files it
    upgraded and which ones need manual attention. ``platforms`` narrows
    ``"all"`` to the platforms ``install`` selected.
    """
    selected = None if platforms is None else frozenset(platforms)
    outcomes: dict[str, str] = {}
    if include_claude_md and instruction_file_wanted(("claude",), target, selected):
        outcomes["CLAUDE.md"] = inject_claude_md(repo_root)
    for filename, owners in _PLATFORM_INSTRUCTION_FILES.items():
        if not instruction_file_wanted(owners, target, selected):
            continue
        path = repo_root / filename
        if filename in _PLATFORM_INSTRUCTION_CUSTOM_SECTIONS:
            marker, section = _PLATFORM_INSTRUCTION_CUSTOM_SECTIONS[filename]
        else:
            marker, section = _CLAUDE_MD_SECTION_MARKER, _CLAUDE_MD_SECTION
        outcomes[filename] = _inject_instructions(path, marker, section)
    for filename, owners in _LEGACY_PLATFORM_INSTRUCTION_FILES.items():
        if target != "all" and target not in owners:
            continue
        _remove_legacy_instruction_file(repo_root / filename)
    return outcomes


# --- Cursor hooks ---


def generate_cursor_hooks_config() -> dict[str, Any]:
    """Generate Cursor hooks.json configuration.

    Returns a dict conforming to the Cursor hooks schema (version 1) with
    hooks for afterFileEdit, sessionStart, and beforeShellExecution.
    Each hook points to a shell script in ~/.cursor/hooks/.

    Returns:
        Dict suitable for writing as ~/.cursor/hooks.json.
    """
    hooks_dir = str(Path.home() / ".cursor" / "hooks")
    return {
        "version": 1,
        "hooks": {
            "afterFileEdit": [
                {
                    "command": f"{hooks_dir}/crg-update.sh",
                    "timeout": 5,
                },
            ],
            "sessionStart": [
                {
                    "command": f"{hooks_dir}/crg-session-start.sh",
                    "timeout": 5,
                },
            ],
            "beforeShellExecution": [
                {
                    "matcher": "^git\\s+commit",
                    "command": f"{hooks_dir}/crg-pre-commit.sh",
                    "timeout": 10,
                },
            ],
        },
    }


def _cursor_hook_scripts() -> dict[str, str]:
    """Return a mapping of filename -> shell script content for Cursor hooks.

    Three scripts are generated:
    - crg-update.sh: runs ``code-review-graph update --skip-flows`` after file edits
    - crg-session-start.sh: runs ``code-review-graph status`` on session start
    - crg-pre-commit.sh: runs ``code-review-graph detect-changes --brief`` before
      git commit commands

    All scripts:
    - Read stdin (Cursor passes JSON context) and discard it
    - Run the copy of code-review-graph that ran ``install``, or the one on
      PATH when it is gone
    - Fail gracefully (exit 0) so they never block the editor
    - Emit valid JSON on stdout per the Cursor hooks protocol
    """
    cli_function = _hook_cli_function("crg", _hook_program(), "")
    update_script = """\
#!/usr/bin/env bash
# code-review-graph: auto-update graph after file edits (Cursor hook)
# Fails gracefully — never blocks the editor.
set -euo pipefail

# Consume stdin (Cursor sends JSON context)
cat > /dev/null

__CRG_FUNCTION__
# Run update; swallow errors so the hook always succeeds.
output=$(crg update --skip-flows 2>&1) || true

# Emit valid JSON on stdout per Cursor hooks protocol.
python3 -c "
import json, sys
print(json.dumps({'message': 'graph updated', 'passed': True}))
" 2>/dev/null || echo '{"passed":true}'

exit 0
"""

    session_start_script = """\
#!/usr/bin/env bash
# code-review-graph: show graph status on session start (Cursor hook)
# Fails gracefully — never blocks the editor.
set -euo pipefail

# Consume stdin
cat > /dev/null

__CRG_FUNCTION__
# Capture status output
output=$(crg status 2>&1) || output="graph not built yet"

# Emit valid JSON on stdout
python3 -c "
import json, sys
msg = sys.stdin.read()
print(json.dumps({'message': msg, 'passed': True}))
" <<< "$output" 2>/dev/null || echo '{"passed":true}'

exit 0
"""

    pre_commit_script = """\
#!/usr/bin/env bash
# code-review-graph: detect changes before git commit (Cursor hook)
# Fails gracefully — never blocks the editor.
set -euo pipefail

# Consume stdin
cat > /dev/null

__CRG_FUNCTION__
# Run detect-changes; swallow errors
output=$(crg detect-changes --brief 2>&1) || output=""

# Emit valid JSON on stdout
python3 -c "
import json, sys
msg = sys.stdin.read()
print(json.dumps({'message': msg, 'passed': True}))
" <<< "$output" 2>/dev/null || echo '{"passed":true}'

exit 0
"""

    scripts = {
        "crg-update.sh": update_script,
        "crg-session-start.sh": session_start_script,
        "crg-pre-commit.sh": pre_commit_script,
    }
    return {
        name: script.replace("__CRG_FUNCTION__\n", cli_function)
        for name, script in scripts.items()
    }


def install_cursor_hooks() -> Path | None:
    """Install Cursor hooks configuration and scripts at user level.

    Writes ``~/.cursor/hooks.json`` (merging code-review-graph hooks
    into any existing configuration) and creates executable shell scripts
    in ``~/.cursor/hooks/``.

    Returns:
        Path to the hooks.json file that was written, or None when the file
        had to be left alone, in which case no scripts are written either.
    """
    cursor_dir = Path.home() / ".cursor"
    hooks_json_path = cursor_dir / "hooks.json"
    hooks_script_dir = cursor_dir / "hooks"

    # --- Merge hooks.json ---
    new_config = generate_cursor_hooks_config()
    label = PLATFORMS["cursor"]["name"]
    loaded = _read_settings_for_merge(hooks_json_path, label, new_config["hooks"])
    if loaded is None:
        return None
    raw, existing = loaded

    # Preserve version (use ours if absent)
    existing.setdefault("version", new_config["version"])

    # Merge hook arrays per event type
    existing_hooks = existing.get("hooks", {})

    for event, entries in new_config["hooks"].items():
        # Cursor's schema is one flat list per event. Replace our own hooks
        # instead of keeping a previous release's command beside the new one.
        existing_hooks[event] = _merge_flat_hook_entries(
            existing_hooks.get(event, []), entries
        )

    existing["hooks"] = existing_hooks

    if not _write_merged_settings(hooks_json_path, raw, existing, label):
        return None
    logger.info("Wrote Cursor hooks config: %s", hooks_json_path)

    # --- Write hook scripts ---
    scripts = _cursor_hook_scripts()

    for filename, content in scripts.items():
        script_path = hooks_script_dir / filename
        install_plan.write_text(script_path, content)
        # Make executable (owner rwx, group rx, other rx)
        install_plan.chmod(
            script_path,
            stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH,
        )
        logger.info("Wrote Cursor hook script: %s", script_path)

    return hooks_json_path


def bundled_skills_dir() -> Traversable | None:
    """Return the directory holding this release's bundled Qoder workflows.

    Wheels carry them at ``code_review_graph/_bundled_skills`` (force-included
    from the repository's top-level ``skills/``). Editable installs and source
    checkouts have no such resource, so the same files are read from beside the
    package. Returns ``None`` when neither exists.

    A :class:`~importlib.abc.Traversable`, not a :class:`~pathlib.Path`, so a
    package imported from a zip keeps working; both callers only iterate it and
    read text from it.

    Install and uninstall must agree on this answer: the installer writes one
    ``.qoder/skills/<name>/SKILL.md`` per entry here, and uninstall has no other
    way to know which of a user's ``.qoder`` skills are ours.
    """
    candidate = resources.files("code_review_graph").joinpath("_bundled_skills")
    if candidate.is_dir():
        return candidate
    # Editable installs keep the same files beside the source package. Never
    # treat the target project's unrelated skills as CRG's bundled workflows.
    fallback = Path(__file__).resolve().parent.parent / "skills"
    if fallback.is_dir():
        return fallback
    return None


def bundled_skill_names() -> tuple[str, ...]:
    """Return the names of the bundled workflows, sorted, or ``()`` if absent.

    This is the list ``uninstall`` deletes from ``.qoder/skills``. It must stay
    the same answer :func:`install_qoder_skills` acts on; deriving it from the
    target project's own ``skills/`` directory instead removed nothing, because
    a normal repository has no such directory (#909).
    """
    source = bundled_skills_dir()
    if source is None:
        return ()
    try:
        entries = sorted(source.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return ()
    return tuple(
        entry.name
        for entry in entries
        if entry.is_dir() and entry.joinpath("SKILL.md").is_file()
    )


def install_qoder_skills(repo_root: Path) -> Path | None:
    """Install skills to Qoder's project-level skills directory.

    Qoder expects skills in .qoder/skills/{skillName}/SKILL.md format within the project.
    Loads the shipped skills from package resources. Source checkouts use their
    own top-level skills/ directory when wheel resources are not present.

    Args:
        repo_root: Target repository root directory.

    Returns:
        Path to the Qoder skills directory, or None if installation failed.
    """
    # Qoder skills directory (project-level)
    qoder_skills_dir = repo_root / ".qoder" / "skills"

    source_skills_dir = bundled_skills_dir()
    if source_skills_dir is None:
        logger.warning("Bundled code-review-graph skills are unavailable.")
        return None

    installed_count = 0
    for skill_dir in source_skills_dir.iterdir():
        if skill_dir.is_dir():
            skill_file = skill_dir / "SKILL.md"
            if skill_file.is_file():
                target_file = qoder_skills_dir / skill_dir.name / "SKILL.md"
                install_plan.write_text(target_file, skill_file.read_text(encoding="utf-8"))
                logger.info("Installed Qoder skill: %s", skill_dir.name)
                installed_count += 1

    if installed_count > 0:
        logger.info("Installed %d skill(s) to %s", installed_count, qoder_skills_dir)
        return qoder_skills_dir
    return None


def install_hermes_skills(repo_root: Path) -> Path:
    """Install skills into Hermes Agent's user-level skills directory.

    Hermes discovers skills at ``<HERMES_HOME>/skills/<category>/<name>/SKILL.md``
    and uses the same ``name``/``description`` frontmatter as Claude Code, so
    :func:`generate_skills` writes them directly under a ``code-review-graph``
    category.
    """
    return generate_skills(repo_root, skills_dir=_hermes_home() / "skills" / "code-review-graph")


# --- OpenCode plugin ---


def _detect_opencode_major_version() -> int | None:
    """Return the installed OpenCode major version, when it can be detected."""
    executable = shutil.which("opencode")
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    output = f"{result.stdout}\n{result.stderr}".strip()
    # Accept SemVer suffixes: 1.19.4-beta.1 is still major 1, and misreading it
    # as "unknown" would write the 2.x template for a 1.x host.
    match = re.search(r"(?:^|\s)v?(\d+)\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.+-]*)?(?:\s|$)", output)
    return int(match.group(1)) if match else None


def _opencode_v1_plugin_content() -> str:
    """Return TypeScript source for the OpenCode 1.x user-level plugin."""
    return """\
import type { Plugin } from "@opencode-ai/plugin"
import { execFile } from "node:child_process"
import { promisify } from "node:util"

/**
 * code-review-graph plugin for OpenCode 1.x.
 *
 * Keeps the knowledge graph up-to-date and surfaces status
 * information automatically during coding sessions.
 *
 * Installed by: code-review-graph install --platform opencode
 */

const execFileAsync = promisify(execFile)

// Say in OpenCode's log why a command failed. No CLI at all is not a failure.
function logFailure(args: string[], error: unknown): void {
  const failure = error as { code?: unknown; stderr?: unknown; message?: unknown } | null
  if (failure?.code === "ENOENT") return
  const detail = String(failure?.stderr || failure?.message || error).trim()
  console.error(`[code-review-graph] ${args[0]} failed: ${detail}`)
}

async function runQuiet(args: string[], cwd: string, timeoutMs: number): Promise<string> {
  try {
    const { stdout } = await execFileAsync("code-review-graph", args, {
      cwd,
      timeout: timeoutMs,
    })
    return String(stdout ?? "").trim()
  } catch (error) {
    logFailure(args, error)
    return ""
  }
}

// One update at a time, per plugin instance. A second run started while one is
// going reads its in-progress marker as a crashed build and does a full rebuild.
// Edits that land during a run share a single follow-up run.
function makeUpdater(cwd: string): () => Promise<void> {
  let running = false
  let pending = false
  return async () => {
    if (running) {
      pending = true
      return
    }
    running = true
    try {
      do {
        pending = false
        await runQuiet(["update", "--skip-flows"], cwd, 60_000)
      } while (pending)
    } finally {
      running = false
    }
  }
}

const CodeReviewGraphPlugin: Plugin = async ({ directory, worktree }) => {
  // Prefer the worktree root. OpenCode reports "/" as the worktree outside Git,
  // so SVN and graph-only projects must use `directory`. The CRG CLI discovers
  // the repository root when that is a subdirectory.
  const baseDir = worktree && worktree !== "/" ? worktree : directory
  const requestUpdate = makeUpdater(baseDir)

  return {
    event: async ({ event }) => {
      if (event.type === "file.edited") {
        await requestUpdate()
      }

      if (event.type === "session.created") {
        const output = await runQuiet(["status"], baseDir, 15_000)
        if (output) {
          console.log("[code-review-graph]", output)
        }
      }
    },

    "tool.execute.before": async (input, output) => {
      const command = output?.args?.command
      if (
        input.tool === "bash" &&
        typeof command === "string" &&
        /^git\\s+commit/i.test(command)
      ) {
        const text = await runQuiet(["detect-changes", "--brief"], baseDir, 30_000)
        if (text) {
          console.log("[code-review-graph] Pre-commit analysis:\\n" + text)
        }
      }
    },
  }
}

export default CodeReviewGraphPlugin
"""


def _opencode_v2_plugin_content() -> str:
    """Return TypeScript source for the OpenCode user-level plugin.

    The plugin exports an OpenCode 2.x (V2) definition object with an ``id``
    and a ``setup`` function because the V2 loader rejects any other
    default-export shape with ``SchemaError(Expected object at ["default"])``.
    The plugin package is imported only for types so older 2.x hosts do not
    need to resolve it at runtime. ``setup`` mirrors the Claude Code hook behaviors:

    1. successful ``edit``/``write``/``patch`` tool calls (there is no V2
       ``file.edited`` hook) — runs ``code-review-graph update --skip-flows``
    2. ``session.created`` events via ``ctx.event.subscribe`` — runs
       ``code-review-graph status``
    3. ``ctx.tool.hook("execute.before")`` — when the tool is a shell
       command starting with ``git commit``, runs ``code-review-graph
       detect-changes --brief``

    All handlers use try/catch (or a swallowing helper) so errors never
    break the editor session. Subprocesses run via ``node:child_process``
    ``execFile`` with argv arrays — never by interpolating a command string
    into Bun's ``$`` template, which would escape it into one executable
    name.
    """
    return """\
import type { Plugin } from "@opencode/plugin"
import { execFile } from "node:child_process"
import { promisify } from "node:util"

/**
 * code-review-graph plugin for OpenCode.
 *
 * Keeps the knowledge graph up-to-date and surfaces status
 * information automatically during coding sessions.
 *
 * Installed by: code-review-graph install --platform opencode
 */

const execFileAsync = promisify(execFile)

// Say in OpenCode's log why a command failed. No CLI at all is not a failure.
function logFailure(args: string[], error: unknown): void {
  const failure = error as { code?: unknown; stderr?: unknown; message?: unknown } | null
  if (failure?.code === "ENOENT") return
  const detail = String(failure?.stderr || failure?.message || error).trim()
  console.error(`[code-review-graph] ${args[0]} failed: ${detail}`)
}

// Run code-review-graph quietly. A failure is logged, never thrown, so it
// never blocks the session.
async function runQuiet(args: string[], cwd: string, timeoutMs: number): Promise<string> {
  try {
    const { stdout } = await execFileAsync("code-review-graph", args, {
      cwd,
      timeout: timeoutMs,
    })
    return String(stdout ?? "").trim()
  } catch (error) {
    logFailure(args, error)
    return ""
  }
}

// One update at a time, per plugin instance. A second run started while one is
// going reads its in-progress marker as a crashed build and does a full rebuild.
// Edits that land during a run share a single follow-up run.
function makeUpdater(cwd: string): () => Promise<void> {
  let running = false
  let pending = false
  return async () => {
    if (running) {
      pending = true
      return
    }
    running = true
    try {
      do {
        pending = false
        await runQuiet(["update", "--skip-flows"], cwd, 60_000)
      } while (pending)
    } finally {
      running = false
    }
  }
}

export default {
  id: "code-review-graph",
  async setup(ctx) {
    const baseDir = ctx.location.directory
    const controller = new AbortController()
    const requestUpdate = makeUpdater(baseDir)

    // Show graph status when a new session starts.
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          if (event.type !== "session.created") continue
          // Only handle sessions for this plugin instance's location.
          const sessionDir = event.location?.directory
          if (sessionDir !== undefined && sessionDir !== baseDir) continue
          const output = await runQuiet(["status"], sessionDir ?? baseDir, 15_000)
          if (output) {
            console.log("[code-review-graph]", output)
          }
        }
      } catch {
        // Aborted on unload — ignore.
      }
    })()

    // Auto-update graph after file edits. V2 has no `file.edited` hook,
    // so trigger off successful edit/write/patch tool calls instead.
    await ctx.tool.hook("execute.after", async (event) => {
      if (event.status !== "completed") return
      const tool = String(event.tool ?? "").toLowerCase()
      if (tool !== "edit" && tool !== "write" && tool !== "patch") return
      void requestUpdate()
    })

    // Detect changes before git commit commands.
    await ctx.tool.hook("execute.before", async (event) => {
      const tool = String(event.tool ?? "").toLowerCase()
      if (tool !== "bash" && tool !== "shell" && tool !== "execute") return
      const input = (event.input ?? {}) as Record<string, unknown>
      const cmd = input.command ?? input.cmd ?? input.content ?? ""
      if (typeof cmd !== "string" || !/^git\\s+commit/i.test(cmd)) return
      try {
        const output = await runQuiet(["detect-changes", "--brief"], baseDir, 30_000)
        if (output) {
          console.log("[code-review-graph] Pre-commit analysis:\\n" + output)
        }
      } catch {
        // Swallow — never block a commit.
      }
    })

    return () => controller.abort()
  },
} satisfies Parameters<typeof Plugin.define>[0]
"""


# Both templates start the CLI through this one function.
_OPENCODE_RUN_QUIET = """\
async function runQuiet(args: string[], cwd: string, timeoutMs: number): Promise<string> {
  try {
    const { stdout } = await execFileAsync("code-review-graph", args, {
      cwd,
      timeout: timeoutMs,
    })
    return String(stdout ?? "").trim()
  } catch (error) {
    logFailure(args, error)
    return ""
  }
}
"""

# The same function when the plugin names the copy that ran ``install``.
_OPENCODE_PINNED_RUN_QUIET = """\
// The copy of code-review-graph that ran install, then the one on PATH.
const CRG_COMMANDS: string[][] = __CRG_COMMANDS__

async function runQuiet(args: string[], cwd: string, timeoutMs: number): Promise<string> {
  for (const [file, ...prefix] of CRG_COMMANDS) {
    try {
      const { stdout } = await execFileAsync(file, [...prefix, ...args], {
        cwd,
        timeout: timeoutMs,
      })
      return String(stdout ?? "").trim()
    } catch (error) {
      // Try the next copy only when this one is not there at all.
      if ((error as { code?: unknown } | null)?.code !== "ENOENT") {
        logFailure(args, error)
        return ""
      }
    }
  }
  return ""
}
"""


def _opencode_plugin_content(
    major_version: int = 2, launcher: Sequence[str] = ("code-review-graph",)
) -> str:
    """Return the plugin template for an OpenCode major version.

    ``launcher`` is the command line that starts the CLI. Any other than the
    copy on PATH is tried first, and the copy on PATH only when it is gone.
    """
    if major_version == 1:
        content = _opencode_v1_plugin_content()
    elif major_version >= 2:
        content = _opencode_v2_plugin_content()
    else:
        raise ValueError(f"Unsupported OpenCode major version: {major_version}")
    if list(launcher) == ["code-review-graph"]:
        return content
    commands = json.dumps([list(launcher), ["code-review-graph"]], ensure_ascii=False)
    return content.replace(
        _OPENCODE_RUN_QUIET,
        _OPENCODE_PINNED_RUN_QUIET.replace("__CRG_COMMANDS__", commands),
        1,
    )


def _opencode_plugin_path() -> Path:
    """Return where OpenCode loads our global plugin from.

    OpenCode keeps its global config in ``$XDG_CONFIG_HOME/opencode``
    (default ``~/.config/opencode``).
    """
    return _xdg_config_home() / "opencode" / "plugins" / "crg-plugin.ts"


def install_opencode_plugin(opencode_major: int | None = None) -> Path:
    """Install the OpenCode user-level plugin for code-review-graph.

    Writes ``crg-plugin.ts`` to OpenCode's global plugins folder (see
    ``_opencode_plugin_path``).  Creates the directories if they don't
    exist.  If the file already exists it is overwritten (the plugin is
    self-contained and idempotent).

    Returns:
        Path to the plugin file that was written.
    """
    if opencode_major is None:
        opencode_major = _detect_opencode_major_version()
    if opencode_major is None:
        # OpenCode may be installed outside PATH while the user is preparing
        # configuration for a later install. Prefer the current major rather
        # than silently emitting the legacy 1.x shape in that case.
        opencode_major = 2
        logger.warning(
            "Could not detect the installed OpenCode version; "
            "defaulting to the OpenCode 2.x plugin template"
        )

    plugin_path = _opencode_plugin_path()

    install_plan.write_text(
        plugin_path, _opencode_plugin_content(opencode_major, _hook_launcher())
    )
    logger.info("Wrote OpenCode %s.x plugin: %s", opencode_major, plugin_path)

    return plugin_path
