"""Enumerate a commit and its selected gitlinks without touching the index."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .changes import _is_safe_git_ref
from .constants import GIT_TIMEOUT
from .data_links import refuse_link
from .errors import CodeReviewGraphError
from .git_runner import run_git

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_BATCH_BYTES = 8 * 1024 * 1024
_MAX_DEPTH = 32


class SnapshotError(CodeReviewGraphError):
    """The requested version cannot be materialized or read in full."""


def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    # Also clear editor and hook overrides for the index, object directory and config.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_ALLOW_PROTOCOL"] = ""
    try:
        result = run_git(
            ["--no-replace-objects", *args], cwd=repo, env=env, input=data,
            capture_output=True, timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SnapshotError(f"Cannot read local Git objects: {type(exc).__name__}") from exc
    if result.returncode:
        raise SnapshotError(f"Git could not read the requested object (exit {result.returncode})")
    return result.stdout


def _path(name: str) -> str:
    parts = name.split("/")
    if (
        "\\" in name or "::" in name
        or any(part.casefold() in {"", ".", "..", ".git"} for part in parts)
        or os.name == "nt" and (":" in name or any(p.endswith((".", " ")) for p in parts))
    ):
        raise SnapshotError(f"Unsupported Git path: {name!r}")
    return name


def _below(directory: Path, name: str) -> Path:
    for part in _path(name).split("/"):
        directory /= part
        refuse_link(directory)
    return directory


@dataclass(frozen=True)
class Blob:
    path: str
    mode: str
    oid: str
    size: int


@dataclass(frozen=True)
class _Repository:
    root: Path
    git_dir: Path
    commit: str
    mount: str

    def read(self, *args: str, data: bytes | None = None) -> bytes:
        # A deinitialized module can still have all its objects. Its configured
        # core.worktree might no longer exist, so give Git a known cwd.
        try:
            return _git(
                self.root, f"--git-dir={self.git_dir}", f"--work-tree={self.root}",
                *args, data=data,
            )
        except SnapshotError as exc:
            message = f"Cannot read {self.mount or '.'!r} at {self.commit}: {exc}"
            raise SnapshotError(message) from exc

    def _decode(self, raw: bytes, field: str) -> str:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SnapshotError(f"Non-UTF-8 {field} at {self.commit}") from exc

    def entries(self) -> Iterator[Blob]:
        raw = self.read("ls-tree", "-rlz", "--full-tree", self.commit)
        if raw and not raw.endswith(b"\0"):
            raise SnapshotError(f"Truncated Git tree for {self.commit}")
        for entry in raw.split(b"\0")[:-1]:
            header, name = entry.split(b"\t", 1)
            mode, kind, oid, size = header.decode("ascii").split()
            rel = _path(self._decode(name, "Git path"))
            path = f"{self.mount}/{rel}" if self.mount else rel
            if not _OID.fullmatch(oid):
                raise SnapshotError(f"Invalid object name at {path!r}")
            if mode == "160000" and kind == "commit":
                yield Blob(path, mode, oid, 0)
            elif mode == "120000" and kind == "blob":
                continue
            elif mode in ("100644", "100755") and kind == "blob" and size.isdigit():
                yield Blob(path, mode, oid, int(size))
            else:
                raise SnapshotError(f"Unsupported or missing object {oid} at {path!r}")

    def modules(self) -> dict[str, str]:
        raw = self.read(
            "config", "--no-includes", "-z", "--blob", f"{self.commit}:.gitmodules",
            "--get-regexp", r"^submodule\..*\.path$",
        )
        result: dict[str, str] = {}
        for entry in raw.split(b"\0")[:-1]:
            key, _, path = self._decode(entry, ".gitmodules entry").partition("\n")
            if path in result:
                raise SnapshotError(f"Ambiguous module path {path!r}")
            result[path] = key.removeprefix("submodule.").removesuffix(".path")
        return result

    def child(self, link: Blob, names: dict[str, str]) -> _Repository:
        rel = link.path.removeprefix(self.mount + "/")
        name = names.get(rel)
        if not name:
            raise SnapshotError(f"No module name for {link.path!r} at {link.oid}")
        try:
            module = _below(self.git_dir, "modules/" + name)
        except SnapshotError as exc:
            message = f"Invalid .gitmodules for {link.path!r} at {link.oid}: {exc}"
            raise SnapshotError(message) from exc
        if not module.is_dir():
            # A linked worktree can borrow objects already present in the main clone.
            raw = self.read("rev-parse", "--git-common-dir")
            common = self.root / os.fsdecode(raw.removesuffix(b"\n"))
            module = _below(common, "modules/" + name)
        if not module.is_dir():
            # Older Git stores a full .git directory inside the submodule.
            module = _below(self.root, link.path) / ".git"
            refuse_link(module)
        if not module.is_dir():
            raise SnapshotError(f"Missing local module {link.path!r} at {link.oid}")
        child = _Repository(self.root, module, link.oid, link.path)
        if child.read("cat-file", "-t", link.oid).strip() != b"commit":
            raise SnapshotError(f"Not a commit: {link.path!r} at {link.oid}")
        return child

    def blobs(self, files: Sequence[Blob]) -> Iterator[tuple[Blob, bytes]]:
        start = 0
        while start < len(files):
            end = start + 1
            size = files[start].size
            while end < min(len(files), start + 1024) and size + files[end].size <= _BATCH_BYTES:
                size += files[end].size
                end += 1
            batch = files[start:end]
            request = b"".join(item.oid.encode("ascii") + b"\n" for item in batch)
            raw = self.read("cat-file", "--batch", data=request)
            pos = 0
            for item in batch:
                header = f"{item.oid} blob {item.size}\n".encode("ascii")
                left = pos + len(header)
                right = left + item.size
                if not raw.startswith(header, pos) or raw[right:right + 1] != b"\n":
                    raise SnapshotError(f"Missing or invalid blob {item.oid} at {item.path!r}")
                payload = raw[left:right]
                algorithm = "sha1" if len(item.oid) == 40 else "sha256"
                digest = hashlib.new(algorithm, usedforsecurity=False)
                digest.update(f"blob {item.size}\0".encode("ascii"))
                digest.update(payload)
                if digest.hexdigest() != item.oid:
                    raise SnapshotError(f"Corrupt blob {item.oid} at {item.path!r}")
                yield item, payload
                pos = right + 1
            if pos != len(raw):
                raise SnapshotError(f"Unexpected batch output for {self.commit}")
            start = end


@dataclass
class GitSnapshot:
    commit: str
    scope: str | list[str]
    links: list[dict] = field(default_factory=list)
    sources: dict[_Repository, list[Blob]] = field(default_factory=dict)

    @property
    def files(self) -> list[Blob]:
        return [item for files in self.sources.values() for item in files]

    def materialize(self, root: Path) -> None:
        root.mkdir(mode=0o700)
        for repo, files in self.sources.items():
            for item, payload in repo.blobs(files):
                path = root / item.path
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as output:
                    output.write(payload)

    def _visit(self, repo: _Repository, ancestors: tuple[str, ...]) -> None:
        if repo.commit in ancestors or len(ancestors) > _MAX_DEPTH:
            raise SnapshotError(f"Cyclic or deep submodule {repo.mount!r} at {repo.commit}")
        files = self.sources[repo] = []
        links = []
        for entry in repo.entries():
            if entry.mode == "160000":
                links.append(entry)
            else:
                files.append(entry)
        if not repo.mount and isinstance(self.scope, list):
            missing = set(self.scope) - {item.path for item in links}
            if missing:
                raise SnapshotError(f"Not a direct submodule at {repo.commit}: {sorted(missing)!r}")
        names = None
        for link in links:
            expand = self.scope == "recursive" or (not repo.mount and (
                self.scope == "direct" or isinstance(self.scope, list) and link.path in self.scope
            ))
            self.links.append({"path": link.path, "commit": link.oid, "expanded": expand})
            if expand:
                if names is None:
                    try:
                        names = repo.modules()
                    except SnapshotError as exc:
                        message = f"Invalid .gitmodules for {link.path!r} at {link.oid}"
                        raise SnapshotError(message) from exc
                self._visit(repo.child(link, names), (*ancestors, repo.commit))


def resolve_snapshot(root: Path, ref: str, scope: str | list[str]) -> GitSnapshot:
    if not _is_safe_git_ref(ref) or not (root / ".git").exists():
        raise SnapshotError(f"Expected a Git checkout and a commit ref, got {ref!r}")
    try:
        raw_dir = _git(root, "rev-parse", "--absolute-git-dir").removesuffix(b"\n")
        git_dir = Path(os.fsdecode(raw_dir))
        raw = _git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    except SnapshotError as exc:
        raise SnapshotError(f"Cannot resolve Git commit {ref!r}: {exc}") from exc
    commit = raw.decode("ascii").strip()
    if not _OID.fullmatch(commit):
        raise SnapshotError(f"Not a commit: {ref!r}")
    snapshot = GitSnapshot(commit, sorted(set(scope)) if isinstance(scope, list) else scope)
    snapshot._visit(_Repository(root, git_dir, commit, ""), ())
    return snapshot
