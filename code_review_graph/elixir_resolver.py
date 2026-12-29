"""Bind literal Elixir module references to unique project declarations (#1322)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .graph import _load_edge_extra

if TYPE_CHECKING:
    from .graph import GraphStore


def resolve_elixir_modules(store: GraphStore, *, excluding: set[str] | None = None) -> None:
    """Recompute imports and remote calls from their original module names.

    An added file can make a formerly unique module ambiguous. Before deleting
    files, exclude them from the index so incoming references survive permanent
    node removal and can bind again if the module returns.
    """
    if not store.has_nodes_for_language("elixir"):
        return

    conn = store._conn
    modules: dict[str, str | None] = {}
    functions: dict[tuple[str, str, int], str] = {}
    for row in conn.execute(
        "SELECT kind, name, parent_name, qualified_name, file_path, extra FROM nodes "
        "WHERE language = 'elixir' AND kind IN ('Class', 'Function', 'Test')"
    ):
        path = row["file_path"]
        if excluding and path in excluding:
            continue
        name = row["name"]
        if row["kind"] == "Class":
            modules[name] = None if name in modules else path
            continue
        arities = _load_edge_extra(row["extra"]).get("elixir_exports")
        if isinstance(arities, list):
            for arity in arities:
                if isinstance(arity, int):
                    functions[row["parent_name"], name, arity] = row["qualified_name"]

    targets: list[tuple[str, int]] = []
    sources: list[tuple[str, int]] = []
    for row in conn.execute(
        "SELECT e.id, e.kind, e.file_path, e.source_qualified, e.target_qualified, e.extra "
        "FROM edges e JOIN nodes f ON f.qualified_name = e.file_path "
        "WHERE f.kind = 'File' AND f.language = 'elixir' "
        "AND e.kind IN ('IMPORTS_FROM', 'CALLS', 'TESTED_BY') "
        "AND e.extra LIKE '%\"elixir_module\"%'"
    ):
        extra = _load_edge_extra(row["extra"])
        module = extra.get("elixir_module")
        if not isinstance(module, str):
            continue
        path = modules.get(module)
        if row["kind"] == "IMPORTS_FROM":
            desired = path if path and path != row["file_path"] else module
        else:
            name, arity = extra.get("elixir_function"), extra.get("elixir_arity")
            if not isinstance(name, str) or not isinstance(arity, int):
                continue
            match = functions.get((module, name, arity)) if path else None
            desired = match or f"{module}.{name}"
        if row["kind"] == "TESTED_BY":
            if desired != row["source_qualified"]:
                sources.append((desired, row["id"]))
        elif desired != row["target_qualified"]:
            targets.append((desired, row["id"]))

    if not targets and not sources:
        return
    store._begin_immediate()
    try:
        conn.executemany("UPDATE edges SET target_qualified = ? WHERE id = ?", targets)
        conn.executemany("UPDATE edges SET source_qualified = ? WHERE id = ?", sources)
        store.commit()
    except BaseException:
        conn.rollback()
        raise
