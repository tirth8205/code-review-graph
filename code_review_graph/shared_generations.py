"""Immutable node and edge snapshots, with checkout-local Git reference bindings."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from sqlite3 import Connection
from typing import TYPE_CHECKING, Any

from .constants import normalize_file_path
from .errors import GraphStoreError

if TYPE_CHECKING:
    from .shared_sqlite import CheckoutConnection

_NODE_COLUMNS = (
    "kind", "name", "qualified_name", "file_path", "line_start", "line_end",
    "language", "parent_name", "params", "return_type", "is_test", "file_hash",
    "extra", "modifiers", "symbol", "docstring", "name_tokens", "signature",
)
_EDGE_COLUMNS = (
    "kind", "source_qualified", "target_qualified", "file_path", "line",
    "extra", "confidence", "confidence_tier", "target_resolution",
)
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS crg_generation_payloads (
        id INTEGER PRIMARY KEY, digest BLOB NOT NULL UNIQUE, data TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS crg_graph_generations (
        id INTEGER PRIMARY KEY, digest BLOB NOT NULL UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS crg_generation_members (
        generation_id INTEGER NOT NULL REFERENCES crg_graph_generations(id),
        payload_id INTEGER NOT NULL REFERENCES crg_generation_payloads(id),
        multiplicity INTEGER NOT NULL CHECK (multiplicity > 0),
        PRIMARY KEY (generation_id, payload_id)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS crg_generation_bindings (
        checkout BLOB NOT NULL, ref TEXT NOT NULL,
        head TEXT NOT NULL, built_at TEXT NOT NULL,
        generation_id INTEGER NOT NULL REFERENCES crg_graph_generations(id),
        PRIMARY KEY (checkout, ref)
    ) WITHOUT ROWID""",
)


def _checkout_key(root: Path) -> bytes:
    return hashlib.sha256(os.fsencode(os.path.normcase(str(root.resolve())))).digest()


def git_ref(branch: str, head: str) -> str:
    if branch and branch != "HEAD":
        return f"refs/heads/{branch}"
    return f"detached:{head}" if head else "unborn"


def _path_fields(kind: str, row_kind: str) -> tuple[int, ...]:
    if kind == "edges":
        return (1, 2, 3)
    if row_kind == "File":
        return (1, 2, 3, _NODE_COLUMNS.index("symbol"), _NODE_COLUMNS.index("signature"))
    return (2, 3)


def _payloads(conn: Connection, root: Path) -> tuple[Counter[bytes], dict[bytes, str]]:
    prefix = normalize_file_path(root).rstrip("/") + "/"
    counts: Counter[bytes] = Counter()
    payloads: dict[bytes, str] = {}
    for kind, columns in (("nodes", _NODE_COLUMNS), ("edges", _EDGE_COLUMNS)):
        for row in conn.execute(f"SELECT {', '.join(columns)} FROM {kind}"):
            data: list[Any] = list(row)
            for index in _path_fields(kind, data[0]):
                value = data[index]
                if isinstance(value, str) and value.startswith(prefix):
                    # Strings outside this checkout, including unresolved
                    # names, stay literal. Extra metadata is opaque.
                    data[index] = [value[len(prefix):]]
            encoded = json.dumps((kind, data), ensure_ascii=True, separators=(",", ":"))
            digest = hashlib.sha256(encoded.encode()).digest()
            counts[digest] += 1
            payloads.setdefault(digest, encoded)
    return counts, payloads


def initialize(conn: Connection) -> None:
    """Install the generation schema and age tracking without changing bindings."""
    for statement in _SCHEMA:
        conn.execute(statement)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS crg_generation_unbound (
            generation_id INTEGER PRIMARY KEY, since REAL NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS crg_generation_members_payload "
        "ON crg_generation_members(payload_id)",
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS crg_generation_bindings_generation "
        "ON crg_generation_bindings(generation_id)",
    )
    conn.execute(
        "INSERT OR IGNORE INTO crg_generation_unbound "
        "SELECT g.id, ? FROM crg_graph_generations g WHERE NOT EXISTS "
        "(SELECT 1 FROM crg_generation_bindings b WHERE b.generation_id=g.id)",
        (time.time(),),
    )


def bind_manifest(conn: Connection, root: Path, ref: str, digest: str, paths: int) -> None:
    """Attach verified inputs to the checkout/ref in its publication transaction."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS crg_graph_inputs (
            digest TEXT PRIMARY KEY, path_count INTEGER NOT NULL
        ) WITHOUT ROWID
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS crg_graph_input_bindings (
            checkout BLOB NOT NULL, ref TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY (checkout, ref)
        ) WITHOUT ROWID
    """)
    conn.execute("INSERT OR IGNORE INTO crg_graph_inputs VALUES (?, ?)", (digest, paths))
    conn.execute(
        "INSERT INTO crg_graph_input_bindings VALUES (?, ?, ?) "
        "ON CONFLICT(checkout, ref) DO UPDATE SET digest=excluded.digest",
        (_checkout_key(root), ref, digest),
    )
    if conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='crg_artifact_unbound'",
    ).fetchone():
        conn.execute(
            "DELETE FROM crg_artifact_unbound WHERE kind='manifest' AND digest=?", (digest,),
        )


def publish(
    conn: Connection, root: Path, ref: str, head: str, built_at: str,
    *, seeded_generation: int | None = None,
) -> str:
    """Intern immutable rows and move only this checkout/reference binding."""
    checkout = _checkout_key(root)
    previous = conn.execute(
        "SELECT generation_id FROM crg_generation_bindings WHERE checkout=? AND ref=?",
        (checkout, ref),
    ).fetchone()
    if seeded_generation is not None:
        generation = seeded_generation
        key = conn.execute(
            "SELECT digest FROM crg_graph_generations WHERE id=?", (generation,),
        ).fetchone()[0]
    else:
        counts, payloads = _payloads(conn, root)
        digest = hashlib.sha256(b"crg-graph-rows-v1\0")
        for payload, count in sorted(counts.items()):
            digest.update(payload)
            digest.update(count.to_bytes(8, "big"))
        key = digest.digest()
        row = conn.execute(
            "SELECT id FROM crg_graph_generations WHERE digest=?", (key,),
        ).fetchone()
        if row is None:
            generation = conn.execute(
                "INSERT INTO crg_graph_generations (digest) VALUES (?)", (key,),
            ).lastrowid
            conn.executemany(
                "INSERT OR IGNORE INTO crg_generation_payloads (digest, data) VALUES (?, ?)",
                payloads.items(),
            )
            conn.executemany(
                "INSERT INTO crg_generation_members "
                "SELECT ?, id, ? FROM crg_generation_payloads WHERE digest=?",
                ((generation, count, payload) for payload, count in counts.items()),
            )
        else:
            generation = row[0]
    conn.execute(
        "INSERT INTO crg_generation_bindings VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(checkout, ref) DO UPDATE SET "
        "generation_id=excluded.generation_id, head=excluded.head, built_at=excluded.built_at",
        (checkout, ref, head, built_at, generation),
    )
    conn.execute("DELETE FROM crg_generation_unbound WHERE generation_id=?", (generation,))
    if conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='crg_artifact_unbound'",
    ).fetchone():
        conn.execute(
            "DELETE FROM crg_artifact_unbound WHERE kind='parser' AND digest IN "
            "(SELECT file_hash FROM nodes WHERE kind='File' AND file_hash IS NOT NULL)",
        )
    if previous is not None and previous[0] != generation:
        if conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='crg_graph_input_bindings'",
        ).fetchone():
            conn.execute(
                "DELETE FROM crg_graph_input_bindings WHERE checkout=? AND ref=?",
                (checkout, ref),
            )
        conn.execute(
            "INSERT OR IGNORE INTO crg_generation_unbound "
            "SELECT ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM crg_generation_bindings WHERE generation_id=?)",
            (previous[0], time.time(), previous[0]),
        )
    return key.hex()


def _binding(conn: Connection, root: Path, ref: str) -> tuple[int, str, str]:
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='crg_generation_bindings'",
    ).fetchone()
    binding = table and conn.execute(
        "SELECT generation_id, head, built_at FROM crg_generation_bindings "
        "WHERE checkout=? AND ref=?",
        (_checkout_key(root), ref),
    ).fetchone()
    if binding is None:
        raise GraphStoreError(f"No published graph generation for {ref} in {root}")
    return binding[0], binding[1], binding[2]


def read(
    conn: Connection, root: Path, ref: str,
) -> tuple[str, str, Iterator[tuple[str, dict[str, Any]]]]:
    """Read only a generation bound to this checkout and Git reference."""
    prefix = normalize_file_path(root).rstrip("/") + "/"
    generation, head, built_at = _binding(conn, root, ref)
    rows = conn.execute(
        "SELECT p.data, m.multiplicity FROM crg_generation_members m "
        "JOIN crg_generation_payloads p ON p.id=m.payload_id "
        "WHERE m.generation_id=? ORDER BY p.digest",
        (generation,),
    )

    def materialize() -> Iterator[tuple[str, dict[str, Any]]]:
        for raw, count in rows:
            kind, data = json.loads(raw)
            for index in _path_fields(kind, data[0]):
                if index < len(data) and isinstance(data[index], list):
                    data[index] = prefix + data[index][0]
            row = dict(zip(_NODE_COLUMNS if kind == "nodes" else _EDGE_COLUMNS, data))
            for _ in range(count):
                yield kind, row.copy()

    return head, built_at, materialize()


def generation_id(conn: Connection, root: Path, ref: str, expected_head: str) -> int:
    """Resolve the generation that the selected binding currently pins."""
    generation, head, _ = _binding(conn, root, ref)
    if head != expected_head:
        raise GraphStoreError(f"Seed generation for {ref} in {root} changed; refresh the base")
    return generation


def reference_file_hashes(conn: Connection, root: Path, ref: str) -> dict[str, str]:
    """Read the file markers without opening flow or search projections."""
    generation, _, _ = _binding(conn, root, ref)
    prefix = _checkout_prefix(root)
    path_sql = _restored_value(_NODE_COLUMNS.index("file_path"), ":prefix")
    hash_index = _NODE_COLUMNS.index("file_hash")
    return dict(conn.execute(
        f"""
        SELECT {path_sql}, COALESCE(json_extract(p.data, '$[1][{hash_index}]'), '')
        FROM crg_generation_members m JOIN crg_generation_payloads p ON p.id=m.payload_id
        WHERE m.generation_id=:generation AND json_extract(p.data, '$[0]')=:table
          AND json_extract(p.data, '$[1][0]')='File'
        """,
        {"prefix": prefix, "generation": generation, "table": "nodes"},
    ))


def reference_has_vectors(conn: Connection, root: Path, ref: str) -> bool:
    """Whether the pinned checkout projection already holds vector links."""
    return conn.execute(
        "SELECT 1 FROM crg_generation_projection_vectors WHERE checkout=? AND ref=? LIMIT 1",
        (_checkout_key(root), ref),
    ).fetchone() is not None


def _restored_fields(columns: tuple[str, ...], prefix: str) -> str:
    return ", ".join(
        f"{_restored_value(index, prefix)} AS {name}" for index, name in enumerate(columns)
    )


def _restored_value(index: int, prefix: str) -> str:
    value = f"$[1][{index}]"
    # Only checkout-relative path markers are encoded as JSON arrays.
    return (
        f"CASE json_type(p.data, '{value}') WHEN 'array' "
        f"THEN {prefix} || json_extract(p.data, '{value}[0]') "
        f"ELSE json_extract(p.data, '{value}') END"
    )


def _checkout_prefix(root: Path) -> str:
    return normalize_file_path(root).rstrip("/") + "/"


def seed_rows(
    conn: Connection, base: Path, ref: str, expected_head: str, destination: Path,
) -> int:
    """Copy immutable rows into the connection's native checkout in SQLite."""
    generation = generation_id(conn, base, ref, expected_head)
    prefix = _checkout_prefix(destination)
    for kind, columns in (("nodes", _NODE_COLUMNS), ("edges", _EDGE_COLUMNS)):
        conn.execute(
            f"""
            WITH RECURSIVE copies(number) AS (
                VALUES (1)
                UNION ALL SELECT number + 1 FROM copies
                LIMIT (SELECT COALESCE(MAX(multiplicity), 0) FROM crg_generation_members
                       WHERE generation_id=:generation)
            )
            INSERT INTO {kind} ({', '.join(columns)}, updated_at)
            SELECT {_restored_fields(columns, ':prefix')}, 0
            FROM crg_generation_members m
            JOIN crg_generation_payloads p ON p.id=m.payload_id
            JOIN copies ON copies.number<=m.multiplicity
            WHERE m.generation_id=:generation AND json_extract(p.data, '$[0]')=:kind
            ORDER BY {columns.index('file_path') + 1}, p.digest
            """,
            {"generation": generation, "prefix": prefix, "kind": kind},
        )
    return generation


def restore_rows(conn: Connection, rows: Iterator[tuple[str, dict[str, Any]]]) -> None:
    """Materialize a published generation in a native checkout schema."""
    for kind, row in rows:
        fields = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(
            f"INSERT INTO {kind} ({fields}, updated_at) VALUES ({marks}, 0)",
            tuple(row.values()),
        )


def _publish_vector_projection(conn: Connection, checkout: bytes, ref: str) -> None:
    conn.execute(
        "DELETE FROM crg_generation_projection_vectors WHERE checkout=? AND ref=?",
        (checkout, ref),
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(embeddings)")}
    if "payload_id" in columns:
        conn.execute(
            "INSERT INTO crg_generation_projection_vectors "
            "SELECT ?, ?, e.qualified_name, e.provider, e.text_hash, e.payload_id "
            "FROM embeddings e JOIN nodes n USING (qualified_name)",
            (checkout, ref),
        )


def publish_projections(conn: Connection, root: Path, ref: str) -> None:
    """Record the native search and flow state for the just-published binding."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS crg_generation_projections (
            checkout BLOB NOT NULL, ref TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY (checkout, ref)
        ) WITHOUT ROWID
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS crg_generation_projection_vectors (
            checkout BLOB NOT NULL, ref TEXT NOT NULL, qualified_name TEXT NOT NULL,
            provider TEXT NOT NULL, text_hash TEXT NOT NULL, payload_id INTEGER NOT NULL,
            PRIMARY KEY (checkout, ref, qualified_name)
        ) WITHOUT ROWID
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS crg_generation_vector_payload "
        "ON crg_generation_projection_vectors(payload_id)",
    )
    checkout = _checkout_key(root)
    _publish_vector_projection(conn, checkout, ref)
    names = dict(conn.execute("SELECT id, qualified_name FROM nodes"))
    flows = []
    for row in conn.execute(
        "SELECT id, name, entry_point_id, depth, node_count, file_count, "
        "criticality, path_json, created_at, updated_at FROM flows ORDER BY id",
    ):
        flow = list(row)
        path = json.loads(flow[7])
        if flow[2] not in names or any(node not in names for node in path):
            raise GraphStoreError(f"Flow {flow[0]} references missing graph nodes")
        flow[2] = names[flow[2]]
        flow[7] = [names[node] for node in path]
        flows.append(flow)
    communities = [list(row) for row in conn.execute(
        "SELECT id, name, level, parent_id, cohesion, size, dominant_language, "
        "description, created_at FROM communities ORDER BY id",
    )]
    members = [list(row) for row in conn.execute(
        "SELECT community_id, qualified_name FROM nodes "
        "WHERE community_id IS NOT NULL ORDER BY qualified_name",
    )]
    detector = conn.execute(
        "SELECT value FROM metadata WHERE key='community_detector'",
    ).fetchone()
    fts = conn.execute(
        "SELECT value FROM metadata WHERE key='postprocess_level'",
    ).fetchone()
    conn.execute(
        "INSERT INTO crg_generation_projections VALUES (?, ?, ?) "
        "ON CONFLICT(checkout, ref) DO UPDATE SET data=excluded.data",
        (_checkout_key(root), ref, json.dumps(
            {
                "flows": flows, "fts": bool(fts and fts[0] in ("full", "minimal")),
                "communities": communities, "community_members": members,
                "community_detector": detector[0] if detector else None,
            },
            separators=(",", ":"),
        )),
    )


def manifest_at(conn: Connection, root: Path, ref: str, head: str) -> str | None:
    """Find a verified manifest still bound to the requested generation."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='crg_graph_input_bindings'",
    ).fetchone():
        return None
    row = conn.execute(
        "SELECT i.digest FROM crg_graph_input_bindings i "
        "JOIN crg_generation_bindings g USING (checkout, ref) "
        "WHERE g.checkout=? AND g.ref=? AND g.head=?",
        (_checkout_key(root), ref, head),
    ).fetchone()
    return row[0] if row else None


def seed_projections(
    conn: Connection, base: Path, base_ref: str, root: Path, ref: str,
    *, reference_only: bool = False,
) -> None:
    """Copy unchanged search and flow state and bind this checkout's vector links."""
    old_checkout, new_checkout = _checkout_key(base), _checkout_key(root)
    old_prefix = _checkout_prefix(base)
    conn.execute(
        "INSERT INTO crg_generation_projections "
        "SELECT ?, ?, json_insert(data, '$.source_prefix', ?) "
        "FROM crg_generation_projections WHERE checkout=? AND ref=?",
        (new_checkout, ref, old_prefix, old_checkout, base_ref),
    )
    if reference_only:
        conn.execute(
            "INSERT INTO crg_generation_projection_vectors "
            "SELECT :target, :ref, CASE WHEN substr(qualified_name, 1, length(:base_prefix)) "
            "= :base_prefix THEN :prefix || substr(qualified_name, length(:base_prefix)+1) "
            "ELSE qualified_name END, provider, text_hash, payload_id "
            "FROM crg_generation_projection_vectors WHERE checkout=:base AND ref=:base_ref",
            {"target": new_checkout, "ref": ref, "base_prefix": old_prefix,
             "prefix": _checkout_prefix(root), "base": old_checkout, "base_ref": base_ref},
        )
    else:
        _publish_vector_projection(conn, new_checkout, ref)


def checkout_view(conn: CheckoutConnection, root: Path, ref: str) -> None:
    """Expose one pinned generation through the native checkout query schema."""
    from .migrations import NODES_FTS_DDL

    generation, _, _ = _binding(conn, root, ref)
    prefix = conn.execute("SELECT quote(?)", (_checkout_prefix(root),)).fetchone()[0]
    checkout = conn.execute("SELECT quote(?)", (_checkout_key(root),)).fetchone()[0]
    quoted_ref = conn.execute("SELECT quote(?)", (ref,)).fetchone()[0]
    conn.execute("CREATE TEMP TABLE crg_seed_communities (name TEXT PRIMARY KEY, community_id)")
    for kind, columns in (("nodes", _NODE_COLUMNS), ("edges", _EDGE_COLUMNS)):
        table = conn.table(kind)
        selection = f"""
            SELECT p.id, {_restored_fields(columns, prefix)}, m.multiplicity, 0 AS updated_at
            FROM crg_generation_members m
            JOIN crg_generation_payloads p ON p.id=m.payload_id
            WHERE m.generation_id={int(generation)} AND json_extract(p.data, '$[0]')='{kind}'
        """
        if kind == "nodes":
            sql = f"""
                WITH graph_rows AS ({selection})
                SELECT graph_rows.*, m.community_id FROM graph_rows
                LEFT JOIN crg_seed_communities m ON graph_rows.qualified_name=m.name
            """
        else:
            sql = f"""
                WITH RECURSIVE copies(number) AS (
                    VALUES (1) UNION ALL SELECT number + 1 FROM copies
                    LIMIT (SELECT COALESCE(MAX(multiplicity), 0) FROM crg_generation_members
                           WHERE generation_id={int(generation)})
                ), graph_rows AS ({selection})
                SELECT graph_rows.id * (SELECT MAX(number) FROM copies) + copies.number AS id,
                       {', '.join(columns)}, updated_at
                FROM graph_rows JOIN copies ON copies.number<=graph_rows.multiplicity
            """
        # The native rewriter would also qualify the payload tag literal 'nodes'.
        Connection.execute(conn, f'CREATE TEMP VIEW "{table}" AS {sql}')
    for kind in ("flows", "flow_memberships", "communities"):
        table = conn.table(kind)
        conn.execute(f'CREATE TEMP TABLE "{table}" AS SELECT * FROM main."{table}" WHERE 0')
    conn.execute(f"""
        CREATE TEMP VIEW "{conn.table('embeddings')}" AS
        SELECT qualified_name, provider, text_hash, payload_id
        FROM crg_generation_projection_vectors
        WHERE checkout={checkout} AND ref={quoted_ref}
    """)
    if load_projections(conn, conn, root, ref, reference_view=True):
        ddl = NODES_FTS_DDL.replace("CREATE VIRTUAL TABLE ", "CREATE VIRTUAL TABLE temp.")
        conn.execute(ddl.replace("content_rowid='rowid'", "content_rowid='id'"))
        conn.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('rebuild')")


def load_projections(
    source: Connection, destination: Connection, root: Path, ref: str,
    *, require_communities: bool = False, destination_root: Path | None = None,
    reference_view: bool = False,
) -> bool:
    """Restore stored flows with IDs remapped to the materialized nodes."""
    table = source.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='crg_generation_projections'",
    ).fetchone()
    row = table and source.execute(
        "SELECT data FROM crg_generation_projections WHERE checkout=? AND ref=?",
        (_checkout_key(root), ref),
    ).fetchone()
    if row is None:
        raise GraphStoreError(f"No published search and flow state for {ref}; build that ref")
    state = json.loads(row[0])

    old_prefix = _checkout_prefix(root)
    new_prefix = _checkout_prefix(destination_root or root)

    def qualified(name: str, prefix: str = state.get("source_prefix", old_prefix)) -> str:
        return new_prefix + name[len(prefix):] if name.startswith(prefix) else name

    if require_communities or destination_root is not None or reference_view:
        if "communities" not in state:
            raise GraphStoreError(f"No published communities for {ref}; build that ref")
        destination.executemany(
            "INSERT INTO communities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            state.get("communities", ()),
        )
        membership_sql = (
            "INSERT INTO crg_seed_communities (community_id, name) VALUES (?, ?)"
            if reference_view else "UPDATE nodes SET community_id=? WHERE qualified_name=?"
        )
        destination.executemany(membership_sql, (
            (group, qualified(name)) for group, name in state.get("community_members", ())
        ))
        if not reference_view and state.get("community_detector") is not None:
            destination.execute(
                "INSERT OR REPLACE INTO metadata VALUES ('community_detector', ?)",
                (state["community_detector"],),
            )
        if require_communities:
            return False
    ids = dict(destination.execute("SELECT qualified_name, id FROM nodes"))
    for flow in state["flows"]:
        path = [ids[qualified(name)] for name in flow[7]]
        flow[2], flow[7] = ids[qualified(flow[2])], json.dumps(path)
        destination.execute("INSERT INTO flows VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", flow)
        destination.executemany(
            "INSERT OR IGNORE INTO flow_memberships VALUES (?, ?, ?)",
            ((flow[0], node, position) for position, node in enumerate(path)),
        )
    if reference_view:
        return bool(state["fts"])
    if source.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='crg_generation_projection_vectors'",
    ).fetchone():
        if destination_root is not None:
            from .shared_vectors import initialize as initialize_vectors

            initialize_vectors(destination)
            links = source.execute(
                "SELECT qualified_name, provider, text_hash, payload_id "
                "FROM crg_generation_projection_vectors WHERE checkout=? AND ref=?",
                (_checkout_key(root), ref),
            )
            destination.executemany(
                "INSERT INTO embeddings (qualified_name, provider, text_hash, payload_id) "
                "VALUES (?, ?, ?, ?)",
                ((qualified(name, old_prefix), provider, key, payload)
                 for name, provider, key, payload in links),
            )
            return bool(state["fts"])
        vectors = source.execute(
            "SELECT e.qualified_name, p.vector, e.text_hash, e.provider "
            "FROM crg_generation_projection_vectors e "
            "JOIN crg_vector_payloads p ON p.id=e.payload_id "
            "WHERE e.checkout=? AND e.ref=?",
            (_checkout_key(root), ref),
        ) if source.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='crg_vector_payloads'",
        ).fetchone() else ()
        destination.execute("""
            CREATE TABLE embeddings (
                qualified_name TEXT PRIMARY KEY, vector BLOB NOT NULL,
                text_hash TEXT NOT NULL, provider TEXT NOT NULL
            )
        """)
        destination.executemany("INSERT INTO embeddings VALUES (?, ?, ?, ?)", vectors)
    return bool(state["fts"])


def prune(
    conn: Connection, *, days: int, percent: int, max_bytes: int, apply: bool,
) -> tuple[int, int, int]:
    """Expire unbound generations, charging shared payload bytes only once."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='crg_generation_unbound'",
    ).fetchone():
        return 0, 0, 0
    active = conn.execute("""
        SELECT COALESCE(SUM(length(CAST(p.data AS BLOB))), 0)
        FROM crg_generation_payloads p WHERE EXISTS (
            SELECT 1 FROM crg_generation_members m JOIN crg_generation_bindings b
            USING (generation_id) WHERE m.payload_id=p.id
        )
    """).fetchone()[0]
    budget = min(max_bytes, active * percent // 100) if days else 0
    # Count references exclusively in dead generations. A payload shared
    # with any active generation cannot contribute to reclaimed bytes.
    exclusive = {
        payload: [size, count]
        for payload, size, count in conn.execute("""
            SELECT p.id, length(CAST(p.data AS BLOB)), count(*)
            FROM crg_generation_payloads p JOIN crg_generation_members m ON m.payload_id=p.id
            WHERE NOT EXISTS (
                SELECT 1 FROM crg_generation_members live JOIN crg_generation_bindings b
                USING (generation_id) WHERE live.payload_id=p.id
            )
            GROUP BY p.id
        """)
    }
    remaining = sum(value[0] for value in exclusive.values())
    cutoff = time.time() - days * 86400
    victims = []
    payloads = []
    reclaimed = 0
    for generation, since in conn.execute("""
        SELECT u.generation_id, u.since FROM crg_generation_unbound u
        WHERE NOT EXISTS (
            SELECT 1 FROM crg_generation_bindings b WHERE b.generation_id=u.generation_id
        ) ORDER BY u.since, u.generation_id
    """):
        if days and percent and max_bytes and since > cutoff and remaining <= budget:
            break
        victims.append((generation,))
        for (payload,) in conn.execute(
            "SELECT payload_id FROM crg_generation_members WHERE generation_id=?", (generation,),
        ):
            if payload in exclusive:
                size_and_count = exclusive[payload]
                size_and_count[1] -= 1
                if size_and_count[1] == 0:
                    remaining -= size_and_count[0]
                    reclaimed += size_and_count[0]
                    payloads.append((payload,))
    if apply:
        for table in ("crg_generation_members", "crg_generation_unbound"):
            conn.executemany(f"DELETE FROM {table} WHERE generation_id=?", victims)
        conn.executemany("DELETE FROM crg_graph_generations WHERE id=?", victims)
        conn.executemany("DELETE FROM crg_generation_payloads WHERE id=?", payloads)
    return len(victims), reclaimed, budget
