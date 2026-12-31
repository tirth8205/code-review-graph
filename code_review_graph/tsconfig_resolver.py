"""TypeScript tsconfig.json / jsconfig.json path alias resolver.

Resolves TypeScript path aliases (e.g., ``@/ -> src/``) declared in
``compilerOptions.paths``, and non-relative specifiers against
``compilerOptions.baseUrl`` when no ``paths`` pattern matches them, so that
``IMPORTS_FROM`` edges can point to real file paths instead of raw alias
strings. Plain-JS projects (Vue,
Nuxt, Vite) declare the same aliases in ``jsconfig.json``, which shares
the ``compilerOptions`` schema, so it is handled by the same parser.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Extensions probed when resolving an alias target
_PROBE_EXTENSIONS = [".ts", ".tsx", ".js", ".jsx", ".vue", ".mts", ".cts"]

# Config filenames to look for when walking up the directory tree.
# Order defines precedence within a directory: tsconfig.json wins over
# tsconfig.app.json, and both win over jsconfig.json (issue #776).
# jsconfig.json is a tsconfig.json with JS-oriented compiler defaults;
# none of those implicit defaults affect baseUrl/paths resolution, so
# the same parser (JSONC + relative "extends" chains) covers it.
# The nearest directory containing any of these names still wins over
# configs higher up the tree, matching editor/bundler behavior.
_TSCONFIG_NAMES = ["tsconfig.json", "tsconfig.app.json", "jsconfig.json"]

# The ``compilerOptions`` keys this module reads. ``js_config_scope`` re-parses
# importers only when one of these (or ``extends``) changes, so a key read
# here must be listed here too.
RESOLUTION_OPTIONS = ("baseUrl", "paths", "verbatimModuleSyntax", "importsNotUsedAsValues")

# Most ``extends`` links followed from one config. tsc sets no limit, but real
# chains are a few links long; a longer one is cut here, well before Python's
# recursion limit.
MAX_EXTENDS_DEPTH = 64

# One config's relative ``extends``: the paths tsc tries, and the one it opens.
_ExtendsStep = tuple[tuple[str, ...], Optional[str]]


class TsconfigResolver:
    """Resolves TypeScript path aliases (e.g., @/ -> src/) using tsconfig.json."""

    def __init__(self, boundary: Path | None = None) -> None:
        self._boundary = boundary
        self._cache: dict[str, Optional[dict]] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def resolve_alias(self, import_str: str, file_path: str) -> Optional[str]:
        """Resolve a TS path alias to an absolute file path, or None."""
        try:
            config = self._load_tsconfig_for_file(file_path)
            if config is None:
                return None

            paths: dict[str, list[str]] = config.get("paths", {})
            if paths:
                # Like tsc: ``paths`` resolve against ``baseUrl`` when the extends
                # chain sets one, otherwise against the config that declared
                # ``paths``. Both anchors are fixed by _resolve_extends() where
                # they were declared, not where the nearest config sits.
                anchor: str = (
                    config.get("_base_url_dir")
                    or config.get("_paths_dir")
                    or config.get("_tsconfig_dir", "")
                )
                resolved = self._match_and_probe(import_str, paths, Path(anchor))
                # tsc stops at a pattern that matched, even when no target exists.
                if resolved or any(_match_pattern(p, import_str) is not None for p in paths):
                    return resolved

            # Like tsc, a specifier no paths pattern matched resolves against baseUrl.
            base_url_dir: Optional[str] = config.get("_base_url_dir")
            if base_url_dir and _stays_under_base_url(import_str):
                joined = os.path.normpath(Path(base_url_dir) / import_str)
                found = self._probe(Path(joined))
                return str(found) if found else None
            return None
        except (OSError, ValueError, TypeError):
            logger.debug(
                "TsconfigResolver: unexpected error for %s", file_path, exc_info=True,
            )
            return None

    def keeps_empty_imports(self, file_path: str) -> bool:
        """Whether tsc keeps an import whose names are all ``type`` ones.

        It is then emitted as ``import {} from "./b"``, which still loads ``b``.
        """
        try:
            config = self._load_tsconfig_for_file(file_path)
        except (OSError, ValueError):
            return False
        options = config.get("compilerOptions") if config else None
        if not isinstance(options, dict):
            return False
        return options.get("verbatimModuleSyntax") is True or options.get(
            "importsNotUsedAsValues",
        ) in ("preserve", "error")

    def config_files_for(self, file_path: str) -> tuple[Optional[str], tuple[str, ...]]:
        """The folder of the config that governs *file_path*, and the files it reads.

        The files are the config itself and every ``extends`` target it tries,
        found or not, as absolute paths spelled the way they were opened. A
        change to any of them can change how *file_path* resolves imports.
        ``(None, ())`` when no config governs the file.
        """
        config = self._load_tsconfig_for_file(file_path)
        if config is None:
            return None, ()
        return config.get("_tsconfig_dir"), tuple(config.get("_consulted", ()))

    def files_read_by(
        self, config_path: Path, steps: Optional[dict[str, _ExtendsStep]] = None,
    ) -> tuple[str, ...]:
        """*config_path* and every ``extends`` target it tries, found or not.

        Spelled as :meth:`config_files_for` spells them, in the same order.
        Pass one *steps* dict for many configs: each file is then read once,
        however many chains pass through it.
        """
        steps = {} if steps is None else steps
        consulted: dict[str, None] = {}
        seen: set[str] = set()
        current: Optional[str] = os.path.abspath(config_path)
        depth = 0
        while current is not None and current not in seen:
            seen.add(current)
            consulted[current] = None
            if depth >= MAX_EXTENDS_DEPTH:
                break
            step = steps.get(current)
            if step is None:
                step = steps[current] = self._extends_step(Path(current))
            tried, current = step
            consulted.update(dict.fromkeys(tried))
            depth += 1
        return tuple(consulted)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _load_tsconfig_for_file(self, file_path: str) -> Optional[dict]:
        """Find and load tsconfig.json for the given file."""
        start_dir = Path(file_path).parent.resolve()
        current = start_dir
        visited: list[str] = []

        while True:
            dir_str = str(current)
            if dir_str in self._cache:
                result = self._cache[dir_str]
                for visited_dir in visited:
                    self._cache[visited_dir] = result
                return result

            visited.append(dir_str)

            for name in _TSCONFIG_NAMES:
                candidate = current / name
                if candidate.is_file():
                    config = self._parse_tsconfig(candidate)
                    config["_tsconfig_dir"] = dir_str
                    for visited_dir in visited:
                        self._cache[visited_dir] = config
                    return config

            parent = current.parent
            if parent == current or current == self._boundary:
                for visited_dir in visited:
                    self._cache[visited_dir] = None
                return None
            current = parent

    def _extends_step(self, tsconfig_path: Path) -> _ExtendsStep:
        data = self._read_config(tsconfig_path)
        extends = data.get("extends") if data is not None else None
        if not (extends and isinstance(extends, str) and extends.startswith(".")):
            return (), None
        tried, parent_path = _extends_target(tsconfig_path, extends, self._boundary)
        return tried, (str(parent_path) if parent_path is not None else None)

    def _read_config(self, tsconfig_path: Path) -> Optional[dict]:
        """One config file as a dict (JSONC allowed), or None."""
        try:
            raw = tsconfig_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            logger.debug("TsconfigResolver: cannot read %s", tsconfig_path)
            return None
        stripped = self._strip_jsonc_comments(raw)
        try:
            data = json.loads(stripped)
        except (json.JSONDecodeError, RecursionError):
            logger.debug("TsconfigResolver: invalid JSON in %s", tsconfig_path)
            return None
        if not isinstance(data, dict):
            logger.debug("TsconfigResolver: %s is not a JSON object", tsconfig_path)
            return None
        return data

    def _parse_tsconfig(self, tsconfig_path: Path) -> dict:
        """Parse a tsconfig.json file (supports JSONC comments)."""
        seen: set[str] = set()
        consulted: list[str] = []
        config = self._resolve_extends(tsconfig_path, seen, consulted)
        config["_consulted"] = consulted
        return config

    def _resolve_extends(
        self, tsconfig_path: Path, seen: set[str], consulted: Optional[list[str]] = None,
        depth: int = 0,
    ) -> dict:
        """Recursively resolve the tsconfig extends chain.

        ``baseUrl`` and ``paths`` are relative to the config file that declares
        them, so a root ``tsconfig.base.json`` extended from ``apps/api/`` still
        maps ``libs/*`` to ``<root>/libs/*``. The absolute anchors are kept in
        ``_base_url_dir`` and ``_paths_dir`` and inherited unchanged until a
        config down the chain declares its own; ``"baseUrl": null`` unsets the
        inherited ``baseUrl``. As in tsc, a config is located by the path it was
        opened through, normalized without following symlinks, so a base config
        reached through a symlink anchors where the link sits.
        """
        # By the path it was opened through, like its anchors: two symlinks to
        # one file resolve a relative ``extends`` from different directories.
        canonical = os.path.abspath(tsconfig_path)
        if consulted is not None and canonical not in consulted:
            consulted.append(canonical)
        if canonical in seen:
            logger.debug("TsconfigResolver: cycle detected at %s", canonical)
            return {}
        seen = seen | {canonical}
        if depth >= MAX_EXTENDS_DEPTH:
            logger.debug("TsconfigResolver: extends chain cut at %s", canonical)
            return {}

        data = self._read_config(tsconfig_path)
        if data is None:
            return {}

        result: dict = {}

        extends: Optional[str] = data.get("extends")
        if extends and isinstance(extends, str) and extends.startswith("."):
            tried, parent_path = _extends_target(tsconfig_path, extends, self._boundary)
            if consulted is not None:
                consulted.extend(path for path in tried if path not in consulted)
            if parent_path is not None:
                parent_config = self._resolve_extends(
                    parent_path, seen, consulted, depth + 1,
                )
                parent_opts = parent_config.get("compilerOptions", {})
                result.setdefault("compilerOptions", {}).update(parent_opts)
                for anchor in ("_base_url_dir", "_paths_dir"):
                    if anchor in parent_config:
                        result[anchor] = parent_config[anchor]

        child_opts = data.get("compilerOptions", {})
        if not isinstance(child_opts, dict):
            child_opts = {}
        result.setdefault("compilerOptions", {}).update(child_opts)
        config_dir = os.path.abspath(tsconfig_path.parent)
        base_url = child_opts.get("baseUrl")
        if isinstance(base_url, str):
            result["_base_url_dir"] = os.path.normpath(os.path.join(config_dir, base_url))
        elif base_url is None and "baseUrl" in child_opts:
            result.pop("_base_url_dir", None)
        if "paths" in child_opts:
            result["_paths_dir"] = config_dir

        compiler_options = result.get("compilerOptions", {})
        if "baseUrl" in compiler_options:
            result["baseUrl"] = compiler_options["baseUrl"]
        if "paths" in compiler_options:
            result["paths"] = compiler_options["paths"]

        return result

    def _strip_jsonc_comments(self, text: str) -> str:
        """Remove // and /* */ comments and trailing commas from JSONC."""
        result: list[str] = []
        i = 0
        n = len(text)

        while i < n:
            ch = text[i]

            if ch == '"':
                result.append(ch)
                i += 1
                while i < n:
                    c = text[i]
                    result.append(c)
                    if c == "\\" and i + 1 < n:
                        i += 1
                        result.append(text[i])
                    elif c == '"':
                        break
                    i += 1
                i += 1
                continue

            if ch == "/" and i + 1 < n and text[i + 1] == "*":
                i += 2
                while i < n - 1:
                    if text[i] == "*" and text[i + 1] == "/":
                        i += 2
                        break
                    i += 1
                else:
                    i = n
                continue

            if ch == "/" and i + 1 < n and text[i + 1] == "/":
                i += 2
                while i < n and text[i] != "\n":
                    i += 1
                continue

            result.append(ch)
            i += 1

        stripped = "".join(result)
        stripped = re.sub(r",\s*([\]}])", r"\1", stripped)
        return stripped

    def _probe(self, path: Path) -> Path | None:
        # Check the spelling before following links: a worktree link can point
        # back into an otherwise independent snapshot.
        if self._boundary is not None and not path.is_relative_to(self._boundary):
            return None
        resolved = path.resolve()
        if self._boundary is not None and not resolved.is_relative_to(self._boundary):
            return None
        return _probe_path(resolved)

    def _match_and_probe(
        self,
        import_str: str,
        paths: dict[str, list[str]],
        base_dir: Path,
    ) -> Optional[str]:
        """Match import_str against alias patterns and probe the filesystem."""
        def _pattern_specificity(item: tuple[str, list[str]]) -> int:
            pat = item[0]
            return len(pat.partition("*")[0])

        sorted_paths = sorted(paths.items(), key=_pattern_specificity, reverse=True)

        for pattern, replacements in sorted_paths:
            suffix = _match_pattern(pattern, import_str)
            if suffix is None:
                continue

            for replacement in replacements:
                if "*" in replacement:
                    mapped = replacement.replace("*", suffix, 1)
                else:
                    mapped = replacement

                # Normalized before it is resolved, as tsc does: a ``..`` climbs
                # from the anchor as written, not from where a symlink in it
                # leads.
                candidate_base = Path(os.path.normpath(base_dir / mapped))
                found = self._probe(candidate_base)
                if found:
                    return str(found)

        return None


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _extends_target(
    tsconfig_path: Path, extends: str, boundary: Path | None = None,
) -> tuple[tuple[str, ...], Optional[Path]]:
    """The paths tsc tries for a relative ``extends``, and the one it opens.

    Both spellings are listed, found or not: creating the other one can
    change which file the config extends. Like tsc, the path as written is
    tried first, then with ".json" appended, so a dotted stem such as
    ``"../tsconfig.base"`` is found too.
    """
    parent_path = Path(os.path.abspath(tsconfig_path.parent / extends))
    if boundary is not None and not parent_path.is_relative_to(boundary):
        return (), None
    if parent_path == boundary:
        return (), None
    tried = [str(parent_path)]
    if not str(parent_path).endswith(".json"):
        tried.append(f"{parent_path}.json")
        if not parent_path.is_file():
            parent_path = Path(f"{parent_path}.json")
    return tuple(tried), (parent_path if parent_path.is_file() else None)


def _match_pattern(pattern: str, import_str: str) -> Optional[str]:
    """Return the wildcard-matched suffix if pattern matches import_str."""
    if "*" not in pattern:
        return "" if import_str == pattern else None

    prefix, _, suffix_pat = pattern.partition("*")
    if not (import_str.startswith(prefix) and import_str.endswith(suffix_pat)):
        return None

    end = len(import_str) - len(suffix_pat) if suffix_pat else len(import_str)
    return import_str[len(prefix):end]


def _stays_under_base_url(import_str: str) -> bool:
    """Whether joining *import_str* to baseUrl cannot leave baseUrl."""
    return not os.path.isabs(import_str) and ".." not in re.split(r"[\\/]", import_str)


def _probe_path(base: Path) -> Optional[Path]:
    """Probe base and base + extensions for an existing file."""
    if base.is_file():
        return base
    for ext in _PROBE_EXTENSIONS:
        candidate = base.with_suffix(ext) if not base.suffix else Path(str(base) + ext)
        if candidate.is_file():
            return candidate
    if base.is_dir():
        for ext in _PROBE_EXTENSIONS:
            candidate = base / f"index{ext}"
            if candidate.is_file():
                return candidate
    return None
