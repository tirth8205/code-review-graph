"""Which JS and TS files a changed import setting can send elsewhere.

``tsconfig.json`` and ``jsconfig.json`` (with the files they extend),
``package.json`` and ``pnpm-workspace.yaml`` decide where a bare import such
as ``@/lib/x`` or ``@acme/shared`` leads. A file whose own bytes did not
change can still need new IMPORTS_FROM and CALLS edges when one of them
changes, so an incremental update re-parses those files as well.

The work stays bounded two ways:

* Only the parts the resolvers read count. A change to ``scripts``, to
  ``strict`` or to a dependency's version range (unless it is an ``npm:``
  alias) re-parses nothing, and a new dependency re-parses only the files
  that import it. The last shape seen of each setting file, and of each file
  a tsconfig ``extends``, is kept in graph metadata, so an edit is acted on
  once, however many updates later see it in a diff. Every update also
  checks those files on disk: an edit undone before a commit leaves no diff,
  and the graph holds no hash of a target such as ``base.jsonc``. A deleted
  file stays in the record as gone, so a ``git checkout`` that puts it back
  is seen too.
* Only files the setting can reach are re-parsed: those under its folder,
  those whose ``extends`` chain reads it, and those that import the package
  it describes. Never the whole repository unless the setting covers it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Iterable, Optional

from .constants import normalize_file_path
from .npm_alias_resolver import _parse_alias_spec
from .tsconfig_resolver import _TSCONFIG_NAMES, RESOLUTION_OPTIONS, TsconfigResolver
from .workspace_resolver import (
    _DEPENDENCY_FIELDS,
    _ENTRY_FIELDS,
    _clean_pattern,
    _glob_match,
    _workspace_patterns,
)

if TYPE_CHECKING:
    from .graph import GraphStore

try:
    import yaml as _yaml
except ImportError:  # pragma: no cover - pyyaml is a declared dependency
    _yaml = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

#: Graph metadata key holding the last shape seen of each setting file.
FINGERPRINTS_KEY = "js_import_settings"
_RECORD_VERSION = 1

_MANIFEST = "package.json"
_PNPM_WORKSPACE = "pnpm-workspace.yaml"
_CONFIG_PREFIXES = ("tsconfig", "jsconfig")
_JSON_SUFFIXES = (".json", ".jsonc", ".json5")
# Lookup order within one folder: an earlier name hides a later one.
_TSCONFIG_RANK = {name.lower(): rank for rank, name in enumerate(_TSCONFIG_NAMES)}

# File node languages whose bare imports go through the tsconfig, workspace
# and npm alias resolvers (HTML, Vue and Svelte through their scripts).
IMPORT_LANGUAGES = ("javascript", "typescript", "tsx", "vue", "svelte", "html")

# Edges that point at another file's path or symbols, as in
# ``GraphStore.get_direct_dependent_files``.
_EDGE_KINDS = ("IMPORTS_FROM", "CALLS", "INHERITS", "IMPLEMENTS")

# A setting file larger than this is not read: its size and change times stand
# for it, so any edit to it counts as a change. ``npm_alias_resolver`` ignores
# a larger manifest too.
_MANIFEST_MAX_BYTES = 1_048_576

# Most dependency names one manifest edit looks up one by one. Past this, all
# files under its folder are parsed again, which costs less than the lookups.
_MAX_CHANGED_NAMES = 64

# What a setting file that cannot be read as its kind may raise: a crafted
# YAML file raises KeyError or AttributeError from inside the loader.
_PARSE_ERRORS: tuple[type[BaseException], ...] = (
    ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError,
)
if _yaml is not None:
    _PARSE_ERRORS += (_yaml.YAMLError,)
_READ_ERRORS: tuple[type[BaseException], ...] = (OSError, *_PARSE_ERRORS)
_SCOPE_ERRORS: tuple[type[BaseException], ...] = (*_READ_ERRORS, sqlite3.Error)

_GONE: dict[str, Any] = {}


@dataclass
class ConfigScope:
    """What a batch of changed paths means for import resolution."""

    #: Repository-relative paths of the stored files to parse again.
    files: set[str] = field(default_factory=set)
    #: Setting files whose import-relevant parts changed, repository-relative.
    changed: list[str] = field(default_factory=list)
    #: The record to save once the files are stored, or None if unchanged.
    record: Optional[dict[str, dict[str, Any]]] = None


# ---------------------------------------------------------------------------
# Which paths are settings
# ---------------------------------------------------------------------------


def setting_kind(rel_path: str) -> Optional[str]:
    """``"package"``, ``"workspace"``, ``"tsconfig"`` or None for a path.

    Names are matched without case: macOS and Windows open ``Package.json``
    when a resolver asks for ``package.json``. Manifests under
    ``node_modules`` are never workspace members or alias targets.
    """
    posix = normalize_file_path(rel_path)
    folder, _, name = posix.rpartition("/")
    name = name.lower()
    if name.startswith(_CONFIG_PREFIXES) and name.endswith(".json"):
        return "tsconfig"
    if name not in (_MANIFEST, _PNPM_WORKSPACE):
        return None
    if "node_modules" in folder.split("/"):
        return None
    return "package" if name == _MANIFEST else "workspace"


def may_steer_imports(rel_path: str) -> bool:
    """Whether a changed file can be a setting the resolvers read.

    True for the named settings, and for the files a tsconfig ``extends``
    names in practice: JSON files, and ``tsconfig.*`` or ``jsconfig.*``
    files with any ending (``"./tsconfig.base"`` opens that file first).
    """
    if setting_kind(rel_path) is not None:
        return True
    name = PurePosixPath(normalize_file_path(rel_path)).name.lower()
    return name.endswith(_JSON_SUFFIXES) or name.startswith(_CONFIG_PREFIXES)


# ---------------------------------------------------------------------------
# Fingerprints: the parts the resolvers read
# ---------------------------------------------------------------------------


def _digest(value: Any) -> str:
    try:
        text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=repr)
    except (TypeError, ValueError, RecursionError):
        text = repr(value)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _tsconfig_parts(raw: bytes) -> dict[str, Any]:
    # Read the way TsconfigResolver reads it, so the same files count as broken.
    text = raw.decode("utf-8", errors="replace")
    try:
        data = json.loads(TsconfigResolver()._strip_jsonc_comments(text))
    except (ValueError, RecursionError):
        return {"ts": "invalid"}
    if not isinstance(data, dict):
        return {"ts": "invalid"}
    options = data.get("compilerOptions", {})
    if isinstance(options, dict):
        options = {key: options[key] for key in RESOLUTION_OPTIONS if key in options}
    else:
        options = {}
    return {"ts": _digest({"extends": data.get("extends"), "options": options})}


def _dependency_shape(spec: Any) -> Optional[str]:
    """What a dependency's value means to the resolvers.

    A declared name matters, an ``npm:`` alias also by its target, and a
    value that is not text is skipped by the alias resolver.
    """
    if not isinstance(spec, str):
        return None
    spec = spec.strip()
    return spec if spec.startswith("npm:") else ""


def _manifest_parts(raw: bytes) -> dict[str, Any]:
    """The parts of a ``package.json`` the workspace and npm alias resolvers read.

    ``deps`` is kept as written (name to shape) rather than as a digest, so
    adding a dependency re-parses only the files that import that name.
    """
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return _whole_file("package", "invalid")
    deps: dict[str, dict[str, Optional[str]]] = {}
    odd_sections: list[str] = []
    for section in _DEPENDENCY_FIELDS:
        value = data.get(section)
        if isinstance(value, dict):
            deps[section] = {key: _dependency_shape(spec) for key, spec in value.items()}
        elif value is not None:
            odd_sections.append(section)
    name = data.get("name")
    return {
        # Read for every file under the manifest: which package it is in,
        # and whether the folder is a workspace root.
        "local": _digest({
            "name": name, "workspaces": data.get("workspaces"), "odd": odd_sections,
        }),
        # Read for the files under the manifest that import these names.
        "deps": deps,
        # Read for files that import the package: where its entry points are.
        "entry": _digest({key: data.get(key) for key in ("name", "exports", *_ENTRY_FIELDS)}),
        # Read only through npm aliases, which name a version range.
        "version": _digest(data.get("version")),
        "name": name if isinstance(name, str) and name else None,
    }


_MISSING = object()


def _changed_dependencies(old: Any, new: Any) -> Optional[set[str]]:
    """Dependency names whose declaration changed, or None when unknown."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return None if old != new else set()
    names: set[str] = set()
    for section in old.keys() | new.keys():
        before = old.get(section)
        after = new.get(section)
        before = before if isinstance(before, dict) else {}
        after = after if isinstance(after, dict) else {}
        for key in before.keys() | after.keys():
            if before.get(key, _MISSING) != after.get(key, _MISSING):
                names.add(key)
    return names


def _alias_target(shape: Any) -> Optional[str]:
    if isinstance(shape, str) and shape.startswith("npm:"):
        parsed = _parse_alias_spec(shape)
        if parsed is not None:
            return parsed[0]
    return None


def _workspace_parts(raw: bytes) -> dict[str, Any]:
    if _yaml is None:
        return _whole_file("workspace", hashlib.sha256(raw).hexdigest()[:16])
    try:
        text = raw.decode("utf-8-sig")
        # A file with YAML aliases is hashed whole: an alias repeats what it
        # names, so a small file can load as one taking any time and memory
        # (merge keys double at each step). Any edit to it counts as a change.
        if any(
            isinstance(event, _yaml.AliasEvent)
            for event in _yaml.parse(text, Loader=_yaml.SafeLoader)
        ):
            return _whole_file("workspace", hashlib.sha256(raw).hexdigest()[:16])
        data = _yaml.safe_load(text)
    except (ValueError, RecursionError, _yaml.YAMLError):
        return _whole_file("workspace", "invalid")
    packages = data.get("packages") if isinstance(data, dict) else None
    # Only the text items, as WorkspaceResolver reads them.
    if isinstance(packages, list):
        return {"ws": _digest([item for item in packages if isinstance(item, str)])}
    return {"ws": _digest(None)}


def _whole_file(kind: str, stamp: str) -> dict[str, Any]:
    """The shape of a setting read as one value: too large, odd, or broken."""
    if kind == "package":
        return {"local": stamp, "deps": None, "entry": stamp, "version": stamp, "name": None}
    if kind == "workspace":
        return {"ws": stamp}
    return {"ts": stamp}


def fingerprint(path: Path, kind: str) -> dict[str, Any]:
    """The parts of a setting file the resolvers read, each as a short digest.

    An empty dict when the file is gone. A file over 1 MiB is not read: its
    size and change times stand for it. A file that cannot be read as its
    kind gets its invalid shape, so one bad file never stops the rest.
    """
    try:
        if not path.is_file():
            return dict(_GONE)
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            raw = b""
            if stat.st_size <= _MANIFEST_MAX_BYTES:
                raw = handle.read(_MANIFEST_MAX_BYTES + 1)
    except OSError:
        return {"unreadable": True}
    if stat.st_size > _MANIFEST_MAX_BYTES or len(raw) > _MANIFEST_MAX_BYTES:
        return _whole_file(
            kind, f"size {stat.st_size} times {stat.st_mtime_ns} {stat.st_ctime_ns}",
        )
    try:
        if kind == "package":
            return _manifest_parts(raw)
        if kind == "workspace":
            return _workspace_parts(raw)
        return _tsconfig_parts(raw)
    except _PARSE_ERRORS as exc:
        logger.warning("Cannot read import setting %s: %s", path, exc)
        return _whole_file(kind, "invalid")


# ---------------------------------------------------------------------------
# The record kept in graph metadata
# ---------------------------------------------------------------------------


def load_record(store: GraphStore) -> dict[str, dict[str, Any]]:
    return _load_record(store) or {}


def _load_record(store: GraphStore) -> Optional[dict[str, dict[str, Any]]]:
    """The saved record, or None when there is none or it cannot be read.

    A file the record does not list counts as gone. A file seen and then
    deleted stays listed as gone (an empty dict) until the next full build.
    """
    raw = store.get_metadata(FINGERPRINTS_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("version") != _RECORD_VERSION:
        return None
    files = data.get("files")
    if not isinstance(files, dict):
        return None
    return {key: value for key, value in files.items() if isinstance(value, dict)}


def save_record(store: GraphStore, record: dict[str, dict[str, Any]]) -> None:
    store.set_metadata(
        FINGERPRINTS_KEY,
        json.dumps({"version": _RECORD_VERSION, "files": record}, sort_keys=True),
    )


def read_settings(repo_root: Path, rel_paths: Iterable[str]) -> dict[str, dict[str, Any]]:
    """A fresh record: the shape of each setting in *rel_paths* on disk now.

    The files their ``extends`` chains read are in it too. A full build
    reads this before it parses anything and saves it once its files are
    stored. A setting saved while the build runs then differs from the
    record, so the next update re-parses what it reaches. Read after the
    parse, the record would hold the new shape and the edges the old one,
    and no update would ever see the change.

    Never fails a build: a setting it cannot read is left out of the record,
    and a file left out counts as changed once an update lists it.
    """
    record: dict[str, dict[str, Any]] = {}
    try:
        for rel_path in rel_paths:
            key = normalize_file_path(rel_path)
            kind = setting_kind(key)
            if kind is not None:
                shape = fingerprint(repo_root / key, kind)
                if shape:
                    record[key] = shape
        _refresh_extends_targets(record, repo_root)
    except _READ_ERRORS as exc:
        logger.warning("Could not read every import setting: %s", exc)
    return record


def _refresh_extends_targets(record: dict[str, dict[str, Any]], repo_root: Path) -> None:
    """Make the record hold the files its configs' ``extends`` chains read.

    A missing target stays in as gone, so creating it is noticed. A file
    with no setting name that no chain reads any more is dropped.
    """
    resolver = TsconfigResolver()
    # One read per config, however many chains pass through it.
    steps: dict[str, tuple[tuple[str, ...], Optional[str]]] = {}
    targets: set[str] = set()
    for config in [path for path in record if setting_kind(path) == "tsconfig"]:
        try:
            read = resolver.files_read_by(repo_root / config, steps)
        except _READ_ERRORS as exc:
            logger.warning("Cannot read the extends chain of %s: %s", config, exc)
            continue
        for path in read:
            rel_path = _repo_relative(repo_root, path)
            if rel_path is not None:
                targets.add(rel_path)
    for path in list(record):
        if setting_kind(path) is None and path not in targets:
            del record[path]
    for path in targets - record.keys():
        record[path] = fingerprint(repo_root / path, setting_kind(path) or "tsconfig")


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def _key(path: str | os.PathLike[str]) -> str:
    """A path spelled for comparison on this system."""
    return os.path.normcase(os.path.normpath(os.fspath(path)))


def _keys(path: str | os.PathLike[str]) -> set[str]:
    """The path as written and with its symlinks followed."""
    keys = {_key(path)}
    try:
        keys.add(_key(os.path.realpath(path)))
    except (OSError, ValueError):
        pass
    return keys


def _under(path_key: str, dir_key: str) -> bool:
    """Whether *path_key* is strictly below *dir_key*."""
    prefix = dir_key if dir_key.endswith(os.sep) else dir_key + os.sep
    return path_key.startswith(prefix)


def _repo_relative(repo_root: Path, path: str) -> Optional[str]:
    """*path* relative to the repository, POSIX-spelled, or None if outside."""
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(repo_root)
        except ValueError:
            return None
    posix = normalize_file_path(candidate)
    if not posix or posix == "." or posix.startswith("../") or posix == "..":
        return None
    return posix


# ---------------------------------------------------------------------------
# Graph queries
# ---------------------------------------------------------------------------


class _Graph:
    """The few graph lookups the scope needs, each run at most once."""

    def __init__(self, store: GraphStore, repo_root: Path) -> None:
        self._store = store
        self._repo_root = repo_root
        self._files: Optional[dict[str, str]] = None
        self._under: dict[str, set[str]] = {}
        self._into: dict[str, set[str]] = {}
        self._of_name: dict[str, set[str]] = {}

    def import_files(self) -> dict[str, str]:
        """Stored file path -> comparison key, for files that resolve imports."""
        if self._files is None:
            marks = ", ".join("?" for _ in IMPORT_LANGUAGES)
            rows = self._store._conn.execute(
                "SELECT DISTINCT file_path FROM nodes "  # nosec B608
                f"WHERE kind = 'File' AND language IN ({marks})",
                IMPORT_LANGUAGES,
            ).fetchall()
            self._files = {row[0]: _key(row[0]) for row in rows}
        return self._files

    def files_under(self, directory: Path) -> set[str]:
        dir_key = _key(directory)
        if dir_key not in self._under:
            self._under[dir_key] = {
                path for path, key in self.import_files().items() if _under(key, dir_key)
            }
        return self._under[dir_key]

    def importers_into(self, directory: Path) -> set[str]:
        """Files with an edge to a file, or a symbol in a file, under *directory*."""
        spelling = os.fspath(directory)
        if spelling not in self._into:
            self._into[spelling] = self._importers_into(directory)
        return self._into[spelling]

    def _importers_into(self, directory: Path) -> set[str]:
        found: set[str] = set()
        spelled = {normalize_file_path(directory), os.fspath(directory)}
        try:
            real = os.path.realpath(directory)
        except (OSError, ValueError):
            real = os.fspath(directory)
        spelled |= {normalize_file_path(real), real}
        marks = ", ".join("?" for _ in _EDGE_KINDS)
        for spelling in spelled:
            separator = "\\" if "\\" in spelling else "/"
            low = spelling.rstrip("/\\") + separator
            high = low[:-1] + chr(ord(separator) + 1)
            found.update(row[0] for row in self._store._conn.execute(
                "SELECT DISTINCT file_path FROM edges "  # nosec B608
                f"WHERE target_qualified >= ? AND target_qualified < ? AND kind IN ({marks})",
                (low, high, *_EDGE_KINDS),
            ))
        return found & self.import_files().keys()

    def importers_of_name(self, name: str) -> set[str]:
        """Files with an unresolved import of package *name* or a subpath of it."""
        if name not in self._of_name:
            rows = self._store._conn.execute(
                "SELECT DISTINCT file_path FROM edges WHERE kind = 'IMPORTS_FROM' "
                "AND (target_qualified = ? OR (target_qualified >= ? AND target_qualified < ?))",
                (name, name + "/", name + "0"),
            )
            self._of_name[name] = {row[0] for row in rows} & self.import_files().keys()
        return self._of_name[name]

    def manifest_paths(self) -> set[str]:
        # Stored paths are absolute, so every manifest has a folder before it.
        rows = self._store._conn.execute(
            "SELECT DISTINCT file_path FROM nodes WHERE kind = 'File' AND file_path LIKE ?",
            ("%/" + _MANIFEST,),
        )
        return {row[0] for row in rows}

    def setting_paths(self) -> set[str]:
        """Repository-relative paths of the stored setting files."""
        rows = self._store._conn.execute(
            "SELECT DISTINCT file_path FROM nodes WHERE kind = 'File' AND ("
            "file_path LIKE ? OR file_path LIKE ? OR file_path LIKE ? OR file_path LIKE ?)",
            ("%/" + _MANIFEST, "%/" + _PNPM_WORKSPACE, "%/tsconfig%.json", "%/jsconfig%.json"),
        )
        found: set[str] = set()
        for (path,) in rows:
            rel_path = _repo_relative(self._repo_root, path)
            if rel_path is not None and setting_kind(rel_path) is not None:
                found.add(rel_path)
        return found


def _read_manifest(path: Path) -> Optional[dict]:
    """A manifest read as the npm alias resolver reads it."""
    try:
        if not path.is_file() or path.stat().st_size > _MANIFEST_MAX_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


class _Scope:
    def __init__(self, store: GraphStore, repo_root: Path) -> None:
        self.repo_root = repo_root
        self.graph = _Graph(store, repo_root)
        self._chains: Optional[tuple[dict[str, set[str]], dict[str, Optional[str]]]] = None
        self._manifests: Optional[list[tuple[Path, dict]]] = None
        #: Manifests the graph may not store: the record's and this batch's.
        self.extra_manifests: set[Path] = set()
        #: Manifest folder -> the package name the record last saw there.
        self.recorded_names: dict[Path, str] = {}

    # -- tsconfig ----------------------------------------------------------

    def chains(self) -> tuple[dict[str, set[str]], dict[str, Optional[str]]]:
        """(setting file key -> files whose chain reads it, file -> its config).

        The config is the file a lookup found, None when none was, and
        ``"?"`` when its chain could not be read.
        """
        if self._chains is None:
            readers: dict[str, set[str]] = {}
            nearest: dict[str, Optional[str]] = {}
            resolver = TsconfigResolver()
            by_folder: dict[str, list[str]] = {}
            for path in self.graph.import_files():
                by_folder.setdefault(os.path.dirname(path), []).append(path)
            consulted_keys: dict[str, set[str]] = {}
            # One lookup per folder: every file in it has the same config.
            for paths in by_folder.values():
                config: Optional[str]
                try:
                    _folder, consulted = resolver.config_files_for(paths[0])
                    # The config itself is always the first file it reads.
                    config = consulted[0] if consulted else None
                except (OSError, ValueError, TypeError, RuntimeError):
                    # Read as governed by every setting: re-parsing too much
                    # costs time, too little leaves wrong edges.
                    logger.debug("Cannot read the tsconfig chain of %s", paths[0], exc_info=True)
                    config, consulted = "?", ()
                for path in paths:
                    nearest[path] = config
                for consulted_path in consulted:
                    if consulted_path not in consulted_keys:
                        consulted_keys[consulted_path] = _keys(consulted_path)
                    for key in consulted_keys[consulted_path]:
                        readers.setdefault(key, set()).update(paths)
            self._chains = (readers, nearest)
        return self._chains

    def tsconfig_files(self, rel_path: str) -> set[str]:
        readers, nearest = self.chains()
        absolute = self.repo_root / rel_path
        found: set[str] = set()
        for key in _keys(absolute):
            found |= readers.get(key, set())
        found |= {path for path, config in nearest.items() if config == "?"}
        rank = _TSCONFIG_RANK.get(PurePosixPath(rel_path).name.lower())
        if rank is None:
            return found
        # A config a lookup finds by name: files below it start or stop using
        # it (created, deleted) unless a nearer config, or one that comes
        # first in the same folder, is found instead.
        folder_keys = _keys(absolute.parent)
        for path in self.graph.files_under(absolute.parent):
            config = nearest.get(path)
            if config is not None and config != "?":
                config_dir = _key(os.path.dirname(config))
                if any(_under(config_dir, key) for key in folder_keys):
                    continue
                found_rank = _TSCONFIG_RANK.get(os.path.basename(config).lower())
                if config_dir in folder_keys and found_rank is not None and found_rank < rank:
                    continue
            found.add(path)
        return found

    # -- package.json ------------------------------------------------------

    def manifests(self) -> list[tuple[Path, dict]]:
        """(folder, manifest) for each ``package.json`` the graph or record names.

        The record counts too: a git update does not store a tracked file
        again when ``git checkout`` puts it back.
        """
        if self._manifests is None:
            paths = {Path(path) for path in self.graph.manifest_paths()}
            paths |= self.extra_manifests
            found: list[tuple[Path, dict]] = []
            for path in sorted(paths):
                if "node_modules" in path.parts:
                    continue
                manifest = _read_manifest(path)
                if manifest is not None:
                    found.append((path.parent, manifest))
            self._manifests = found
        return self._manifests

    def package_dirs(self, names: set[str]) -> set[Path]:
        """Folders whose manifest is named one of *names*, now or when last seen.

        The last seen name counts too: a manifest deleted in this batch can
        still have importers that reach its folder. Only a name that is text
        counts: any JSON can sit in a test fixture's ``package.json``.
        """
        found = {
            directory for directory, manifest in self.manifests()
            if isinstance(manifest.get("name"), str) and manifest["name"] in names
        }
        found |= {
            directory for directory, name in self.recorded_names.items() if name in names
        }
        return found

    def alias_targets(self, alias: str) -> set[str]:
        """Package names any manifest maps *alias* to with ``npm:``."""
        targets: set[str] = set()
        for _directory, manifest in self.manifests():
            for section in _DEPENDENCY_FIELDS:
                deps = manifest.get(section)
                if isinstance(deps, dict):
                    target = _alias_target(_dependency_shape(deps.get(alias)))
                    if target is not None:
                        targets.add(target)
        return targets

    def alias_importers(self, names: set[str], package_dirs: set[Path]) -> set[str]:
        """Files importing *names* through an ``npm:`` alias some manifest declares."""
        found: set[str] = set()
        into: Optional[set[str]] = None
        for declaring_dir, manifest in self.manifests():
            aliases = {
                alias
                for section in _DEPENDENCY_FIELDS
                if isinstance(deps := manifest.get(section), dict)
                for alias, spec in deps.items()
                if _alias_target(_dependency_shape(spec)) in names
            }
            if not aliases:
                continue
            if into is None:
                into = set()
                for directory in package_dirs:
                    into |= self.graph.importers_into(directory)
            below = self.graph.files_under(declaring_dir)
            found |= below & into
            for alias in aliases:
                found |= below & self.graph.importers_of_name(alias)
        return found

    def is_workspace_member(self, folder: Path) -> bool:
        """Whether a workspace root above *folder* lists it, manifest or not.

        Only roots inside the repository count, as in ``WorkspaceResolver``.
        """
        if _key(folder) == _key(self.repo_root):
            return False
        current = folder.parent
        while True:
            try:
                patterns = _workspace_patterns(current)
            except _READ_ERRORS:
                return True
            if patterns:
                try:
                    rel = folder.relative_to(current).as_posix()
                except ValueError:
                    return True
                include = [
                    cleaned for raw in patterns if not raw.strip().startswith("!")
                    if (cleaned := _clean_pattern(raw)) is not None
                ]
                if any(_glob_match(rel, pattern) for pattern in include):
                    return True
            if current == self.repo_root or current.parent == current:
                return False
            current = current.parent

    def package_files(
        self, rel_path: str, old: Optional[dict[str, Any]], new: dict[str, Any],
    ) -> set[str]:
        folder = self.repo_root / PurePosixPath(rel_path).parent
        parts = ("local", "entry", "version")
        unreadable = "unreadable" in (old or {}).keys() | new.keys()
        changed = {
            part for part in parts
            if old is None or unreadable or old.get(part) != new.get(part)
        }
        names = {
            name for name in ((old or {}).get("name"), new.get("name"))
            if isinstance(name, str) and name
        }
        found: set[str] = set()
        if "local" in changed:
            found |= self.graph.files_under(folder)
        else:
            found |= self.dependency_files(
                folder, (old or {}).get("deps"), new.get("deps"),
            )
        if "entry" in changed and self.is_workspace_member(folder):
            # Files that reached the package before, wherever they are, and
            # files that import its name (old or new) and may reach it now.
            found |= self.graph.importers_into(folder)
            for name in names:
                found |= self.graph.importers_of_name(name)
            # A member that shared the name was skipped as ambiguous, and
            # may now be the only one, or the other way round.
            for directory in self.package_dirs(names):
                found |= self.graph.importers_into(directory)
        if changed & {"entry", "version"} and names:
            found |= self.alias_importers(names, self.package_dirs(names) | {folder})
        return found

    def dependency_files(self, folder: Path, old: Any, new: Any) -> set[str]:
        """Files under *folder* that import a dependency whose declaration changed."""
        changed = _changed_dependencies(old, new)
        if changed is None:
            return set(self.graph.files_under(folder))
        if not changed:
            return set()
        below = self.graph.files_under(folder)
        if len(changed) > _MAX_CHANGED_NAMES:
            return set(below)
        found: set[str] = set()
        targets: set[str] = set()
        for name in changed:
            found |= below & self.graph.importers_of_name(name)
            # Where the name led before or leads now: a member of that name,
            # or the package an alias of that name (here or above) points at.
            targets |= {name} | self.alias_targets(name)
            for deps in (old, new):
                if isinstance(deps, dict):
                    for section in deps.values():
                        if isinstance(section, dict):
                            target = _alias_target(section.get(name))
                            if target is not None:
                                targets.add(target)
        # Each folder once, however many changed names lead to it.
        for directory in self.package_dirs(targets):
            found |= below & self.graph.importers_into(directory)
        return found


def affected_files(
    store: GraphStore, repo_root: Path, changed_paths: Iterable[str],
) -> ConfigScope:
    """The stored JS and TS files whose imports *changed_paths* may move.

    *changed_paths* are repository-relative (or absolute) paths that were
    edited, created or deleted. Every file the record holds is checked on
    disk as well. Settings whose import-relevant parts match the record are
    skipped. The returned record notes the new shapes; save it with
    :func:`save_record` only after the files are stored again.

    Never fails an update: if the graph or a file cannot be read, nothing
    extra is re-parsed and the record is left alone, so the next update
    tries again.
    """
    try:
        return _affected_files(store, repo_root, changed_paths)
    except _SCOPE_ERRORS as exc:
        logger.warning("Could not work out which imports a setting change moves: %s", exc)
        return ConfigScope()


def _affected_files(
    store: GraphStore, repo_root: Path, changed_paths: Iterable[str],
) -> ConfigScope:
    scope_result = ConfigScope()
    batch: dict[str, None] = {}
    for path in changed_paths:
        rel_path = _repo_relative(repo_root, path)
        if rel_path is not None:
            batch[rel_path] = None

    scope = _Scope(store, repo_root)
    record = _load_record(store)
    seeded = record is None
    if record is None:
        # Built before the record existed, or the record is broken: start it
        # from the settings the graph holds. The paths in this batch count as
        # unknown, so they are acted on.
        record = read_settings(repo_root, scope.graph.setting_paths())
    for path, shape in record.items():
        if setting_kind(path) == "package":
            manifest = repo_root / path
            scope.extra_manifests.add(manifest)
            if isinstance(shape.get("name"), str):
                scope.recorded_names[manifest.parent] = shape["name"]
    updates: dict[str, dict[str, Any]] = {}
    work: list[tuple[str, str, Optional[dict[str, Any]], dict[str, Any]]] = []

    # The batch, then every other file in the record: a file can change back
    # without git listing it. A file with no setting name counts only when a
    # recorded config extends it, so an unrelated JSON edit costs nothing.
    for rel_path in [*batch, *(path for path in record if path not in batch)]:
        kind = setting_kind(rel_path)
        if kind is None and rel_path not in record:
            continue
        new = fingerprint(repo_root / rel_path, kind or "tsconfig")
        old = None if seeded and rel_path in batch else record.get(rel_path, _GONE)
        if old == new:
            continue
        updates[rel_path] = new
        work.append((rel_path, kind or "tsconfig", old, new))
        if kind == "package":
            scope.extra_manifests.add(repo_root / rel_path)

    if not work:
        if seeded:
            scope_result.record = record
        return scope_result

    found: set[str] = set()
    for rel_path, kind, old, new in work:
        if kind == "tsconfig":
            found |= scope.tsconfig_files(rel_path)
        elif kind == "workspace":
            found |= scope.graph.files_under(repo_root / PurePosixPath(rel_path).parent)
        else:
            found |= scope.package_files(rel_path, old, new)
        scope_result.changed.append(rel_path)

    for path in found:
        rel_path = _repo_relative(repo_root, path)
        if rel_path is not None:
            scope_result.files.add(rel_path)
    # A deleted file stays in as gone ({}): every update checks the record,
    # and git lists nothing when the file is put back.
    record.update(updates)
    if any(kind == "tsconfig" for _rel_path, kind, _old, _new in work):
        _refresh_extends_targets(record, repo_root)
    scope_result.record = record
    if scope_result.changed:
        logger.info(
            "Import settings changed in %s; re-resolving %d file(s)",
            ", ".join(scope_result.changed), len(scope_result.files),
        )
    return scope_result
