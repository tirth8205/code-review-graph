"""Bind C# calls and type references using declaration identity and lexical namespace evidence.

Raw references survive binding: every pass can revoke a previously inferred
edge when declarations or usings change. This is a structural binder, not a
C# compiler; unsupported type expressions and ambiguous declarations stay raw.
A ``REFERENCES`` edge (a type named in a signature) binds through the same type
lookup as a constructor call, and stays on its normalized name when it binds to
nothing, to more than one declaration, or past a base that may declare the name.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

if TYPE_CHECKING:
    from .graph import GraphStore


@contextmanager
def _binding_transaction(store: GraphStore) -> Iterator[None]:
    """Commit a pass's CALLS, TESTED_BY and flow-marker writes together.

    The connection autocommits, so without this an interrupted pass could
    leave a rebound call with a stale mirror or no flow marker, and the next
    pass would see the call already rebound and skip the rest.
    """
    conn = store._conn
    store._begin_immediate()
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _extra(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _parents(name: str):
    while name:
        yield name
        name = name.rpartition(".")[0]
    yield ""


def _join(parent: str, name: str) -> str:
    return f"{parent}.{name}" if parent else name


_CLOSING = {"<": ">", "(": ")", "[": "]"}


def _split(text: str, separator: str) -> list[str] | None:
    """Split on *separator* at nesting depth zero, or ``None`` if unbalanced."""
    parts: list[str] = []
    depth: list[str] = []
    current = ""
    for character in text:
        if character in _CLOSING:
            depth.append(_CLOSING[character])
        elif depth and character == depth[-1]:
            depth.pop()
        elif character == separator and not depth:
            parts.append(current)
            current = ""
            continue
        current += character
    if depth:
        return None
    parts.append(current)
    return parts


def _base_last_name(target: str) -> str | None:
    """The last name a base list entry spells, or ``None`` if it cannot be read.

    The name is read past any type arguments: ``Lib.Base<int>`` and ``X::Base``
    give ``Base``, and ``Outer<int>.Inner`` gives ``Inner``.
    """
    segments = _split(target, ".")
    if segments is None:
        return None
    name = segments[-1].partition("<")[0].rpartition("::")[2].strip()
    return name if name.isidentifier() else None


def _arity(arguments: str) -> int | None:
    """Return how many type arguments *arguments* supplies, ``<`` excluded."""
    if not arguments.endswith(">"):
        return None
    supplied = _split(arguments[:-1], ",")
    if supplied is None or not all(argument.strip() for argument in supplied):
        return None
    return len(supplied)


def _type_key(reference: str) -> str | None:
    """Return the declaration key a type reference names, or ``None``.

    Generic declarations are keyed by arity — ``App.Box`1`` — because that is
    what distinguishes ``Box`` from ``Box<T>``. Erasing the arguments instead
    would let a reference select a declaration it does not name.
    """
    segments = _split(reference, ".")
    if segments is None:
        return None
    keys = []
    for index, segment in enumerate(segments):
        name, separator, arguments = segment.partition("<")
        if not separator:
            if not segment.isidentifier():
                return None
            keys.append(segment)
            continue
        # A constructed containing type carries its own arity, which one key
        # cannot describe; ``Outer<T>.Inner`` stays unresolved.
        if index != len(segments) - 1 or not name.isidentifier():
            return None
        arity = _arity(arguments)
        if arity is None:
            return None
        keys.append(f"{name}`{arity}")
    return ".".join(keys)


def resolve_csharp_calls(store: GraphStore, repo_root: Path | None = None) -> dict:
    from .graph import _COLLISION_ENDPOINT_KEY, _bound_collision_extra

    conn = store._conn
    nodes = conn.execute("SELECT * FROM nodes WHERE language = 'csharp'").fetchall()
    files = {n["file_path"] for n in nodes}
    if not files:
        return {"files_indexed": 0, "calls_resolved": 0}
    root = repo_root or Path(os.path.commonpath([str(Path(f).parent) for f in files]))

    @lru_cache(maxsize=None)
    def project(directory: Path) -> str | None:
        try:
            projects = list(directory.glob("*.csproj"))
        except OSError:
            return None
        if projects:
            return str(projects[0]) if len(projects) == 1 else None
        if directory == root or directory.parent == directory:
            # Loose .cs files share the review root. Resolving linked or
            # conditional source ownership properly needs MSBuild compile-item
            # evaluation, which is outside this pass.
            return str(root)
        return project(directory.parent)

    projects = {f: project(Path(f).parent) for f in files}
    types: dict[str, list[str]] = {}
    methods: dict[tuple[str, str], list[str]] = {}
    static_methods: set[str] = set()
    parents: dict[str, str] = {}
    partial_types: dict[str, str] = {}
    type_files: dict[str, str] = {}
    nested_names: set[str] = set()
    # Type paths leave out arity, so ``Base`` and ``Base<T>`` share one.
    nested_by_path: dict[str, set[str]] = {}
    paths_by_name: dict[str, set[str]] = {}
    namespaces = {""}
    for node in nodes:
        extra = _extra(node["extra"])
        namespace = extra.get("csharp_namespace")
        if node["kind"] == "File":
            for name in extra.get("csharp_namespaces", []):
                namespaces.update(_parents(name))
        if not isinstance(namespace, str):
            continue  # Legacy nodes do not establish namespace identity.
        namespaces.update(_parents(namespace))
        qualified = node["qualified_name"]
        parent = node["parent_name"] or ""
        parents[qualified] = parent
        if node["kind"] == "Class":
            arity = extra.get("csharp_arity")
            name = node["name"]
            if isinstance(arity, int) and arity > 0:
                name = f"{name}`{arity}"
            type_key = _join(parent, name)
            types.setdefault(type_key, []).append(qualified)
            type_files[qualified] = node["file_path"]
            paths_by_name.setdefault(node["name"], set()).add(_join(parent, node["name"]))
            if parent != namespace:
                nested_names.add(name)
                nested_by_path.setdefault(parent, set()).add(name)
            if extra.get("csharp_partial"):
                partial_types[qualified] = type_key
        elif node["kind"] in ("Function", "Method", "Test"):
            method_key = (f"{node['file_path']}::{parent}", node["name"])
            methods.setdefault(method_key, []).append(qualified)
            if extra.get("csharp_static"):
                static_methods.add(qualified)

    # Types with a base list. Inherited members are not modelled, so a type
    # that may inherit the called name ends outward lookup unresolved.
    base_rows = conn.execute(
        "SELECT DISTINCT e.source_qualified, e.target_qualified, n.file_path FROM edges e "
        "JOIN nodes n ON n.qualified_name = e.source_qualified "
        "WHERE e.kind IN ('INHERITS', 'IMPLEMENTS') AND n.language = 'csharp'",
    ).fetchall()
    based = {row[0] for row in base_rows}

    imports: dict[tuple[str, int], list[tuple[str, dict]]] = {}
    global_imports: dict[str, list[tuple[str, dict]]] = {}
    # What each using alias names, in any scope of a file or, for a global one,
    # of a project: only base lists read these.
    file_aliases: dict[str, dict[str, set[str]]] = {}
    project_aliases: dict[str, dict[str, set[str]]] = {}
    csharp_files_sql = "SELECT file_path FROM nodes WHERE kind = 'File' AND language = 'csharp'"
    for row in conn.execute(
        f"SELECT * FROM edges WHERE kind = 'IMPORTS_FROM' AND file_path IN ({csharp_files_sql})",
    ):
        extra = _extra(row["extra"])
        scopes = extra.get("csharp_scopes")
        if row["file_path"] not in files or not scopes:
            continue
        directive = (row["target_qualified"], extra)
        scope = scopes[0][1]
        alias = extra.get("csharp_alias")
        if extra.get("csharp_global") and scope == -1:
            # Ambiguous project ownership never exports a using to other files.
            key = projects[row["file_path"]] or row["file_path"]
            global_imports.setdefault(key, []).append(directive)
            aliases_here = project_aliases.setdefault(key, {})
        else:
            imports.setdefault((row["file_path"], scope), []).append(directive)
            aliases_here = file_aliases.setdefault(row["file_path"], {})
        if isinstance(alias, str):
            aliases_here.setdefault(alias, set()).add(row["target_qualified"])

    def base_names(target: str, file: str) -> set[str | None]:
        """The last names a base of a type in *file* may have; ``None`` if unreadable.

        A lone name may be a using alias, so the last name of what the alias
        names counts too: with ``using B = Lib.Base;``, a base ``B`` gives ``B``
        and ``Base``.
        """
        aliases = (
            file_aliases.get(file, {}),
            project_aliases.get(projects.get(file) or file, {}),
        )
        found: set[str | None] = set()
        seen: set[str] = set()
        pending = [target]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            name = _base_last_name(current)
            found.add(name)
            if name is not None and name == current:
                for known in aliases:
                    pending.extend(known.get(name, ()))
        return found

    # Each base's last names, by path, so a base list on any part or arity of a
    # type counts.
    node_paths = {n["qualified_name"]: _join(n["parent_name"] or "", n["name"]) for n in nodes}
    bases_by_path: dict[str, set[str | None]] = {}
    for source, target, file in base_rows:
        if source in node_paths:
            bases_by_path.setdefault(node_paths[source], set()).update(base_names(target, file))
    inherited: dict[str, frozenset[str]] = {}

    def inherited_nested(path: str) -> frozenset[str]:
        """Names of the nested types the bases of the type at *path* may declare.

        Bases are followed to any depth. A base matches every type of its last
        name, in any namespace and of any arity, so one it may mean counts. A
        base that cannot be read may be any type, so it may declare any name.
        """
        if path not in inherited:
            found: set[str] = set()
            seen = {path}
            pending = [path]
            while pending:
                for base in bases_by_path.get(pending.pop(), ()):
                    if base is None:
                        found.update(nested_names)
                        continue
                    for base_path in paths_by_name.get(base, ()):
                        if base_path in seen:
                            continue
                        seen.add(base_path)
                        found.update(nested_by_path.get(base_path, ()))
                        if base_path in inherited:
                            found.update(inherited[base_path])
                        else:
                            pending.append(base_path)
            inherited[path] = frozenset(found)
        return inherited[path]

    def import_target(raw: str, extra: dict) -> str | None:
        absolute = raw.startswith("global::")
        raw = raw.removeprefix("global::")
        if not all(part.isidentifier() for part in raw.split(".")):
            return None
        first = raw.split(".", 1)[0]
        namespace = extra["csharp_scopes"][0][0]
        for parent in ([""] if absolute else _parents(namespace)):
            prefix = _join(parent, first)
            if prefix in namespaces or prefix in types:
                target = _join(parent, raw)
                return target if target in namespaces or target in types else None
        return None

    def directives(file: str, scope: int) -> list[tuple[str, dict]]:
        local = imports.get((file, scope), [])
        if scope == -1:
            return local + global_imports.get(projects[file] or file, [])
        return local

    def type_targets(
        raw: str, owner: str, scopes: list, file: str, *, signature: bool = False,
    ) -> list[str]:
        absolute = raw.startswith("global::")
        # Nullable receivers use the underlying declaration for member lookup;
        # the original annotation remains in the call's stored evidence.
        raw = raw.removeprefix("global::").removesuffix("?")
        alias, separator, reference = raw.partition("::")
        if separator:
            reference_key = _type_key(reference)
            if not alias.isidentifier() or reference_key is None:
                return []
            # Unlike '.', '::' searches only namespace aliases, even when a
            # local, type, or namespace has the same name as the qualifier.
            for _, scope in scopes:
                aliases = [d for d in directives(file, scope) if d[1].get("csharp_alias") == alias]
                if not aliases:
                    continue
                if len(aliases) != 1:
                    return []
                target = import_target(*aliases[0])
                return types.get(_join(target, reference_key), []) if target in namespaces else []
            return []
        # Generic arguments are kept, not erased: the reference resolves by
        # arity, so ``I<int>`` reaches ``I<T>`` and never the separate ``I``.
        key = _type_key(raw)
        if key is None:
            return []
        raw = key
        first, _, tail = raw.partition(".")
        if absolute:
            return types.get(raw, [])
        namespace = scopes[0][0]
        for enclosing in _parents(owner):
            if enclosing == namespace:
                break
            if _join(enclosing, first) in types:
                return types.get(_join(enclosing, raw), [])
            if signature and first in nested_names and first in inherited_nested(enclosing):
                # An inherited nested type hides an outer one. Bases are not
                # searched, so a name a base may declare ends the lookup unresolved.
                # A base no type here can be (``IDisposable``) declares nothing.
                return []
        scope_by_namespace = {name: scope for name, scope in scopes}
        for enclosing in _parents(namespace):
            visible = (
                directives(file, scope_by_namespace[enclosing])
                if enclosing in scope_by_namespace else []
            )
            aliases = [
                (target, extra) for target, extra in visible
                if extra.get("csharp_alias") == first
            ]
            prefix = _join(enclosing, first)
            if prefix in namespaces or prefix in types:
                return [] if aliases else types.get(_join(enclosing, raw), [])
            if aliases:
                if len(aliases) != 1:
                    return []
                alias = import_target(*aliases[0])
                return types.get(_join(alias, tail) if tail else alias, []) if alias else []
            imported = set()
            for target, extra in visible:
                kind = extra.get("csharp_using_kind")
                if kind not in ("namespace", "static"):
                    continue
                imported_scope = import_target(target, extra)
                if imported_scope is None:
                    continue
                # Using a namespace imports its types, never child namespaces.
                if kind == "namespace" and imported_scope not in namespaces:
                    continue
                if kind == "static" and imported_scope not in types:
                    continue
                candidate = _join(imported_scope, first)
                if candidate in types:
                    imported.add(candidate)
            if imported:
                if len(imported) != 1:
                    return []
                prefix = next(iter(imported))
                return types.get(_join(prefix, tail) if tail else prefix, [])
        return []

    def targets(row, extra: dict) -> list[str]:
        scopes = extra.get("csharp_scopes")
        if not scopes or extra.get("receiver_resolution") == "shadowed_callable":
            return []
        # Initializers have a File caller but still belong to a lexical type.
        owner = extra.get("csharp_containing_type") or parents.get(
            row["source_qualified"], scopes[0][0],
        )
        kind = extra.get("csharp_call_kind")
        method = extra["csharp_raw_target"].rsplit("::", 1)[-1]
        receiver = extra.get("receiver_scope", "")
        for enclosing in (_parents(owner) if kind == "unqualified" else (owner,)):
            if kind == "unqualified" and enclosing == scopes[0][0]:
                break  # Only containing types, never namespaces or imported static members.
            if extra.get("receiver") == "this" or kind == "unqualified":
                own_type = f"{row['file_path']}::{enclosing}"
                candidates = [own_type] if own_type in parents else []
                if own_type in partial_types:
                    # Preserve declaration arity when joining partial definitions.
                    candidates = [
                        c for c in types.get(partial_types[own_type], []) if c in partial_types
                        and projects[type_files[c]] == projects[row["file_path"]]
                    ]
            else:
                type_owner = owner
                levels = extra.get("csharp_receiver_levels")
                if isinstance(levels, int) and levels > 0:
                    # A field of an enclosing type names its type from there.
                    if owner.count(".") < levels:
                        return []
                    type_owner = owner.rsplit(".", levels)[0]
                candidates = type_targets(receiver, type_owner, scopes, row["file_path"])
            if len(candidates) > 1:
                owners = {projects[type_files[c]] for c in candidates}
                if (
                    not all(c in partial_types for c in candidates)
                    or len(owners) != 1 or None in owners
                ):
                    return []
            if kind == "constructor":
                return candidates
            found = [qn for c in candidates for qn in methods.get((c, method), [])]
            if found:
                if enclosing != owner and (len(found) != 1 or found[0] not in static_methods):
                    return []
                return found
            if kind == "unqualified" and any(c in based for c in candidates):
                # Simple-name lookup searches inherited members before the
                # containing type, and a base may declare this name.
                return []
        return []

    lookups: dict[tuple, list[str]] = {}

    def reference_targets(row, extra: dict) -> list[str]:
        scopes = extra.get("csharp_scopes")
        if not scopes:
            return []
        owner = extra.get("csharp_containing_type") or parents.get(
            row["source_qualified"], scopes[0][0],
        )
        # Signatures repeat the same few types, so a file's lookups are shared.
        key = (extra["csharp_raw_target"], owner, row["file_path"],
               tuple(tuple(scope) for scope in scopes))
        if key not in lookups:
            # Only the number of type arguments matters to the lookup, and a
            # ``::`` in one (``Box<global::Order>``) does not qualify the type.
            name, separator, arguments = key[0].partition("<")
            lookups[key] = type_targets(
                name + separator + arguments.replace("::", "."),
                owner, scopes, row["file_path"], signature=True,
            )
        return lookups[key]

    resolved = 0
    changed = False
    with _binding_transaction(store):
        for row in conn.execute(
            f"SELECT * FROM edges WHERE kind = 'CALLS' AND file_path IN ({csharp_files_sql})",
        ).fetchall():
            extra = _extra(row["extra"])
            raw = extra.get("csharp_raw_target")
            if row["file_path"] not in files or not isinstance(raw, str):
                continue
            candidates = targets(row, extra)
            # A collision mark can outlive the declarations it named. This lookup
            # checks arity, so drop the mark; a name that still collides is marked
            # again when the store settles collisions (#1359).
            if _COLLISION_ENDPOINT_KEY in extra:
                extra = _bound_collision_extra(extra)
            target = candidates[0] if len(candidates) == 1 else raw
            for key in ("unresolved_targets", "scoped_resolved", "scoped_via"):
                extra.pop(key, None)
            if len(candidates) == 1:
                extra.update(scoped_resolved=True, scoped_via="csharp_namespace")
            else:
                extra["unresolved_targets"] = []
            if _set_call(store, row, target, extra):
                resolved += len(candidates) == 1
                changed = True
        for row in conn.execute(
            f"SELECT * FROM edges WHERE kind = 'REFERENCES' AND file_path IN ({csharp_files_sql})",
        ).fetchall():
            extra = _extra(row["extra"])
            raw = extra.get("csharp_raw_target")
            if row["file_path"] not in files or not isinstance(raw, str):
                continue
            candidates = reference_targets(row, extra)
            # A type that names no declaration, or several, keeps its name.
            target = candidates[0] if len(candidates) == 1 else raw
            for key in ("unresolved_targets", "scoped_resolved", "scoped_via"):
                extra.pop(key, None)
            if len(candidates) == 1:
                extra.update(scoped_resolved=True, scoped_via="csharp_namespace")
            else:
                extra["unresolved_targets"] = []
            changed = _write_binding(store, row, target, extra) is not None or changed
    if changed:
        store._invalidate_cache()
    return {"files_indexed": len(files), "calls_resolved": resolved}


def _write_binding(store: GraphStore, row, target: str, extra: dict) -> tuple[str, str] | None:
    """Store an edge's binding; ``(serialized extra, tier)``, or ``None`` if unchanged."""
    if target == row["target_qualified"] and extra == _extra(row["extra"]):
        return None
    serialized = json.dumps(extra, sort_keys=True)
    tier = "INFERRED" if extra.get("scoped_resolved") else "EXTRACTED"
    store._conn.execute(
        "UPDATE edges SET target_qualified = ?, extra = ?, confidence_tier = ? WHERE id = ?",
        (target, serialized, tier, row["id"]),
    )
    return serialized, tier


def _set_call(store: GraphStore, row, target: str, extra: dict) -> bool:
    written = _write_binding(store, row, target, extra)
    if written is None:
        return False
    serialized, tier = written
    # Match old endpoint and evidence: two calls on one line can have mirrors.
    store._conn.execute(
        "UPDATE edges SET source_qualified = ?, extra = ?, confidence_tier = ? "
        "WHERE kind = 'TESTED_BY' AND source_qualified = ? AND target_qualified = ? "
        "AND file_path = ? AND line = ? AND extra = ?",
        (target, serialized, tier, row["target_qualified"], row["source_qualified"],
         row["file_path"], row["line"], row["extra"]),
    )
    if target != row["target_qualified"]:
        # Persist alongside the edge: callers and entry points outside the
        # parsed files may change, including when restoring a deleted target.
        store._conn.execute(
            "INSERT OR IGNORE INTO metadata (key, value) VALUES ('csharp_flows_dirty', '1')",
        )
    return True


def restore_csharp_references(store: GraphStore, deleted_files: list[str]) -> None:
    """Restore raw incoming calls and references before deletion removes their targets."""
    if not deleted_files:
        return
    deleted = set(deleted_files)
    rows = store._conn.execute(
        "SELECT e.*, n.file_path AS target_file FROM edges e "
        "JOIN nodes n ON e.target_qualified = n.qualified_name "
        "WHERE e.kind IN ('CALLS', 'REFERENCES') AND n.language = 'csharp'",
    ).fetchall()
    changed = False
    with _binding_transaction(store):
        for row in rows:
            extra = _extra(row["extra"])
            raw = extra.get("csharp_raw_target")
            if row["target_file"] not in deleted or not isinstance(raw, str):
                continue
            extra.pop("scoped_resolved", None)
            extra.pop("scoped_via", None)
            extra["unresolved_targets"] = []
            if row["kind"] == "REFERENCES":
                changed = _write_binding(store, row, raw, extra) is not None or changed
            else:
                changed = _set_call(store, row, raw, extra) or changed
    if changed:
        store._invalidate_cache()
