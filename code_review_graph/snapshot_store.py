"""Build private graphs and publish a manifest only after SQLite closes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import __version__, incremental, parser_epoch
from .build_state import BUILD_COMPLETE, BUILD_IN_PROGRESS, BUILD_STATE_KEY
from .constants import read_only_requested
from .data_links import (
    DATABASE_SIDE_FILES,
    check_default_data_dir,
    refuse_link,
    refuse_snapshot_data_dir,
)
from .doc_links import doc_links_enabled
from .git_snapshot import GitSnapshot, SnapshotError, resolve_snapshot
from .graph import GraphStore
from .migrations import LATEST_VERSION

# Earlier builds could reuse Composer mappings from the worktree.
_SNAPSHOT_FORMAT = 3


def _identity(snapshot: GitSnapshot, level: str) -> dict[str, Any]:
    return {
        "format": _SNAPSHOT_FORMAT,
        "resolved_commit": snapshot.commit,
        "scope": snapshot.scope,
        "submodules": snapshot.links,
        "files": [asdict(item) for item in snapshot.files],
        "schema": LATEST_VERSION,
        "parser_epoch": parser_epoch.PARSER_EPOCH,
        "grammar": parser_epoch.running_grammar_version(),
        "version": __version__,
        "postprocess": level,
        "doc_links": doc_links_enabled(),
        "nested_scan": "1" if incremental.nested_output_scan_enabled() else "0",
        "scan_depth": incremental._MODULE_SCAN_DEPTH,
        "scan_dirs": incremental._MODULE_SCAN_MAX_DIRS,
    }


def _identifier(identity: dict) -> str:
    data = json.dumps(identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _folder(root: Path, sid: str, *, create: bool = False) -> Path:
    if not re.fullmatch("[0-9a-f]{64}", sid):
        raise SnapshotError("Expected a full snapshot identifier (64 lowercase hex digits)")
    refuse_snapshot_data_dir(root)
    if not (root / ".git").exists():
        raise SnapshotError(f"Expected a Git checkout at {root}")
    data = root / ".code-review-graph"
    check_default_data_dir(root, data, snapshot=True)
    base = data / "snapshots"
    refuse_link(base)
    if create:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        ignore = base / ".gitignore"
        if not os.path.lexists(ignore):
            # Publish a complete file without replacing another writer's file.
            with tempfile.TemporaryDirectory(dir=base) as staging:
                incremental._write_data_dir_gitignore(Path(staging))
                try:
                    os.link(Path(staging) / ".gitignore", ignore)
                except FileExistsError:
                    pass
        refuse_link(ignore)
        if not ignore.is_file() or ignore.read_text(encoding="utf-8").splitlines()[-1:] != ["*"]:
            raise SnapshotError(f"Cannot guarantee that Git ignores {base}")
    directory = base / sid
    refuse_link(directory)
    return directory


def _check_closed(db: Path) -> None:
    refuse_link(db)
    if not db.is_file() or db.stat().st_nlink != 1:
        raise SnapshotError(f"Snapshot database missing or linked: {db}")
    if any(os.path.lexists(str(db) + suffix) for suffix in DATABASE_SIDE_FILES):
        raise SnapshotError(f"Unfinished SQLite snapshot: {db}")


def _metadata(root: Path, directory: Path, identity: dict) -> dict[str, str]:
    return {
        "snapshot_id": directory.name,
        "snapshot_owner": str(root),
        "repo_root": str(directory / "source"),
        "git_head_sha": identity["resolved_commit"],
        BUILD_STATE_KEY: BUILD_COMPLETE,
    }


def open_snapshot(root: Path, sid: str) -> tuple[GraphStore, Path, dict]:
    """Return a validated read-only graph, its physical source root and identity."""
    root = incremental._canonical_repo_root(root)
    directory = _folder(root, sid)
    source = directory / "source"
    db = directory / "graph.db"
    manifest = directory / "manifest.json"
    refuse_link(manifest)
    refuse_link(source)
    if not manifest.is_file() or not source.is_dir() or manifest.stat().st_nlink != 1:
        raise SnapshotError(f"Snapshot {sid} is missing or incomplete")
    try:
        record = json.loads(manifest.read_bytes())
        identity = record["identity"]
        if (
            record["complete"] is not True or _identifier(identity) != sid
            or identity["format"] != _SNAPSHOT_FORMAT or identity["schema"] != LATEST_VERSION
        ):
            raise SnapshotError(f"Invalid or incompatible snapshot {sid}")
        expected = _metadata(root, directory, identity)
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise SnapshotError(f"Invalid snapshot manifest for {sid}") from exc
    _check_closed(db)
    store = GraphStore(db, read_only=True)
    try:
        if not all(store.get_metadata(k) == v for k, v in expected.items()):
            raise SnapshotError(f"Snapshot metadata does not match {sid} in {root}")
        incremental.assert_graph_serves_root(source, store)
        store.snapshot_id = sid
        return store, source, identity
    except BaseException:
        store.close()
        raise


def snapshot_answer(root: Path, sid: str, result: dict) -> dict:
    """Project stored file paths only. Names are formatted before display limits."""
    prefix = incremental._canonical_repo_root(root).as_posix() + "/"
    path_keys = {"file_path", "file", "via_package", "importer"}

    def project(value: Any) -> Any:
        if isinstance(value, list):
            return [project(item) for item in value]
        if isinstance(value, dict):
            return {
                k: v.removeprefix(prefix) if k in path_keys and isinstance(v, str) else project(v)
                for k, v in value.items()
            }
        return value

    return {**project(result), "snapshot_id": sid}


def snapshot_status(root: Path, sid: str) -> dict:
    store, _, identity = open_snapshot(root, sid)
    with store:
        stats = store.get_stats()
        return {
            "snapshot_id": sid,
            "resolved_commit": identity["resolved_commit"],
            "submodules": identity["submodules"],
            "files_count": stats.files_count,
            "total_nodes": stats.total_nodes,
            "total_edges": stats.total_edges,
        }


def build_snapshot(root: Path, ref: str, scope: str | list[str], level: str) -> dict:
    from .tools.build import _run_postprocess

    if read_only_requested():
        raise SnapshotError("CRG_READ_ONLY forbids building snapshots")
    root = incremental._canonical_repo_root(root)
    snapshot = resolve_snapshot(root, ref, scope)
    identity = _identity(snapshot, level)
    sid = _identifier(identity)
    directory = _folder(root, sid, create=True)
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        return snapshot_status(root, sid)

    source = directory / "source"
    db = directory / "graph.db"
    manifest = directory / "manifest.json"
    try:
        snapshot.materialize(source)
        with GraphStore(db) as store:
            store.snapshot_id = sid
            store.set_metadata(BUILD_STATE_KEY, BUILD_IN_PROGRESS)
            result = incremental.full_build(source, store, snapshot=snapshot)
            if result["errors"]:
                first = result["errors"][0]
                reason = first["error"]
                if reason == incremental._GRAMMAR_NOT_LOADED:
                    raise SnapshotError(f"Cannot parse {first['file']!r}: {reason}")
                raise SnapshotError(f"Snapshot parse failed: {first['file']!r}")
            warnings = _run_postprocess(
                store, result, level, full_rebuild=True, repo_root=str(source),
            )
            if warnings:
                raise SnapshotError(f"Snapshot postprocessing failed: {warnings[0]}")
            store.set_metadata_many(_metadata(root, directory, identity))
        _check_closed(db)
        record = {"identity": identity, "requested_ref": ref, "complete": True}
        pending = directory / "manifest.tmp"
        with pending.open("x", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        pending.rename(manifest)
    except BaseException as exc:
        # A signal can arrive just after rename. Never erase a published graph.
        if not os.path.lexists(manifest):
            try:
                shutil.rmtree(directory)
            except OSError as cleanup:
                exc.add_note(f"Cannot remove incomplete snapshot {sid}: {cleanup}")
        raise
    return snapshot_status(root, sid)
