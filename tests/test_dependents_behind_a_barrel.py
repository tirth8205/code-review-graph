"""An edit behind a re-export barrel re-parses the barrel, not all who import it.

PR #1362 gave a JS or TS re-export (``export * from "./m"``) an IMPORTS_FROM
edge. An ordinary edit then reached every importer of a popular barrel as a
second-step dependent, and past the 500-file cap an arbitrary 500 were kept,
which could drop a real direct caller of the edited file.
"""
import subprocess
from pathlib import Path

import code_review_graph.incremental as incremental_module
from code_review_graph.constants import IMPORT_REEXPORT_KEY
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import find_dependents, full_build, incremental_update


def _repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    return root


def _edges(store: GraphStore) -> set[tuple[str, str, str]]:
    return {(e.kind, e.source_qualified, e.target_qualified) for e in store.get_all_edges()}


def _assert_matches_full_build(repo: Path, store: GraphStore) -> None:
    fresh = GraphStore(repo.parent / "fresh.db")
    try:
        assert not full_build(repo, fresh)["errors"]
        assert _edges(store) == _edges(fresh)
    finally:
        fresh.close()


def test_reexport_edges_are_marked(tmp_path):
    repo = _repo(tmp_path / "repo", {
        "m.ts": "export function f() { return 1; }\n",
        "star.ts": 'export * from "./m";\n',
        "named.ts": 'export { f } from "./m";\n',
        "plain.ts": 'import { f } from "./m";\nexport const v = f();\n',
    })
    store = GraphStore(tmp_path / "graph.db")
    try:
        assert not full_build(repo, store)["errors"]
        marked = {
            Path(e.file_path).name: bool(e.extra.get(IMPORT_REEXPORT_KEY))
            for e in store.get_all_edges() if e.kind == "IMPORTS_FROM"
        }
        assert marked == {"star.ts": True, "named.ts": True, "plain.ts": False}
    finally:
        store.close()


def test_body_edit_behind_a_barrel_skips_the_barrels_importers(tmp_path):
    files = {
        "m.ts": "export function f(n: number) { return n; }\n",
        "other.ts": "export function g(n: number) { return n; }\n",
        "barrel.ts": 'export * from "./m";\nexport * from "./other";\n',
        "caller.ts": 'import { f } from "./barrel";\nexport function c() { return f(1); }\n',
    }
    for i in range(6):
        files[f"o{i}.ts"] = (
            'import { g } from "./barrel";\n'
            f"export function u{i}() {{ return g({i}); }}\n"
        )
    repo = _repo(tmp_path / "repo", files)
    store = GraphStore(tmp_path / "graph.db")
    try:
        assert not full_build(repo, store)["errors"]
        (repo / "m.ts").write_text("// note\n" + files["m.ts"], encoding="utf-8")

        result = incremental_update(repo, store, changed_files=["m.ts"])

        assert not result["errors"]
        # The barrel and the file that calls f; not the six that use only g.
        assert sorted(result["dependent_files"]) == ["barrel.ts", "caller.ts"]
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def _hub_repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    # m.ts has two direct dependents, a.ts and d.ts; forty files import a.ts.
    files = {
        "m.ts": "export function f(n: number) { return n; }\n",
        "a.ts": 'import { f } from "./m";\nexport function a(n: number) { return f(n); }\n',
        "d.ts": 'import { f } from "./m";\nexport function d() { return f(2); }\n',
    }
    for i in range(40):
        files[f"x{i:02d}.ts"] = (
            'import { a } from "./a";\n'
            f"export function x{i}() {{ return a({i}); }}\n"
        )
    return _repo(tmp_path / "repo", files), files


def test_the_cap_keeps_direct_dependents_before_second_step_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(incremental_module, "_MAX_DEPENDENT_FILES", 3)
    repo, _files = _hub_repo(tmp_path)
    store = GraphStore(tmp_path / "graph.db")
    try:
        assert not full_build(repo, store)["errors"]

        found = find_dependents(store, str(repo / "m.ts"))

        assert found.truncated
        assert len(found) == 3
        assert found[:2] == [str(repo / "a.ts"), str(repo / "d.ts")]
        assert found[2] == str(repo / "x00.ts")
    finally:
        store.close()


def test_a_capped_update_still_reparses_every_direct_caller(tmp_path, monkeypatch):
    monkeypatch.setattr(incremental_module, "_MAX_DEPENDENT_FILES", 3)
    repo, files = _hub_repo(tmp_path)
    store = GraphStore(tmp_path / "graph.db")
    try:
        assert not full_build(repo, store)["errors"]
        (repo / "m.ts").write_text(files["m.ts"].replace("f(", "h("), encoding="utf-8")

        result = incremental_update(repo, store, changed_files=["m.ts"])

        assert not result["errors"]
        assert {"a.ts", "d.ts"} <= set(result["dependent_files"])
        _assert_matches_full_build(repo, store)
    finally:
        store.close()
