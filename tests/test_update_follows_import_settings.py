"""An update re-resolves the imports a changed import setting moves.

``tsconfig.json`` and ``jsconfig.json`` (with the files they extend),
``package.json`` and ``pnpm-workspace.yaml`` decide where a bare import
leads. Before this, a change to one of them left every importer's old
IMPORTS_FROM and CALLS edges in place until the next full build, because the
importers' own bytes had not changed.

Every test drives a real update path (the ``update`` git diff, or a watch
batch with ``reconcile_stale=False``), compares the graph with a fresh full
build of the same tree, and checks that only the files under the setting's
reach were parsed again.

Added in PR #1362.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from code_review_graph import incremental, js_config_scope
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.tsconfig_resolver import MAX_EXTENDS_DEPTH, TsconfigResolver

UPDATE_MODES = ("git", "watch")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.email=t@test", "-c", "user.name=t",
         "-c", "commit.gpgsign=false", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def _write(repo: Path, rel_path: str, content: str | dict) -> None:
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(content, indent=2) if isinstance(content, dict) else content
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path: Path, files: dict[str, str | dict]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel_path, content in files.items():
        _write(repo, rel_path, content)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo.resolve()


class _Parsed:
    """Records the repository-relative paths every parse reads."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.paths: list[str] = []

    def clear(self) -> None:
        self.paths.clear()

    @property
    def sources(self) -> set[str]:
        """Parsed files that resolve imports, as opposed to the settings."""
        return {
            path for path in self.paths
            if path.endswith((".ts", ".tsx", ".js", ".mjs", ".vue"))
        }


@pytest.fixture
def parsed(monkeypatch):
    # Serial parsing keeps every parse in this process, where the spy sees it.
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    recorder = _Parsed(Path("."))
    original = CodeParser.parse_bytes

    def spy(self, path, source):
        try:
            recorder.paths.append(Path(path).resolve().relative_to(recorder.repo).as_posix())
        except ValueError:
            recorder.paths.append(str(path))
        return original(self, path, source)

    monkeypatch.setattr(CodeParser, "parse_bytes", spy)
    return recorder


def _build(repo: Path, recorder: _Parsed) -> GraphStore:
    recorder.repo = repo
    store = GraphStore(repo.parent / "graph.db")
    assert full_build(repo, store)["errors"] == []
    recorder.clear()
    return store


def _update(repo: Path, store: GraphStore, mode: str, changed: list[str]) -> dict:
    if mode == "git":
        # What ``update`` and the git hooks run: a diff from the stored commit.
        result = incremental_update(repo, store, base=store.get_metadata("git_head_sha"))
    else:
        # What a watch batch runs: the paths the events named.
        result = incremental_update(repo, store, changed_files=changed, reconcile_stale=False)
    assert result["errors"] == []
    return result


def _edges(store: GraphStore) -> set[tuple[str, str, str]]:
    return {
        (edge.kind, edge.source_qualified, edge.target_qualified)
        for edge in store.get_all_edges()
        if edge.kind in ("IMPORTS_FROM", "CALLS")
    }


def _assert_matches_full_build(repo: Path, store: GraphStore) -> None:
    fresh = GraphStore(repo.parent / "fresh.db")
    try:
        assert full_build(repo, fresh)["errors"] == []
        expected = _edges(fresh)
    finally:
        fresh.close()
    actual = _edges(store)
    assert actual == expected, (
        f"missing from the update: {sorted(expected - actual)}\n"
        f"extra in the update: {sorted(actual - expected)}"
    )


def _imports(store: GraphStore, repo: Path, rel_path: str) -> set[str]:
    """IMPORTS_FROM targets of one file, repository-relative where they can be."""
    targets = set()
    for edge in store.get_edges_by_source((repo / rel_path).as_posix()):
        if edge.kind != "IMPORTS_FROM":
            continue
        target = edge.target_qualified
        prefix = repo.as_posix() + "/"
        targets.add(target[len(prefix):] if target.startswith(prefix) else target)
    return targets


def _calls(store: GraphStore, repo: Path, rel_path: str) -> set[str]:
    prefix = repo.as_posix() + "/"
    return {
        edge.target_qualified.removeprefix(prefix)
        for edge in store.get_all_edges()
        if edge.kind == "CALLS" and edge.file_path == (repo / rel_path).as_posix()
    }


UTIL = "export function helper(): number { return 1; }\n"
OTHER_UTIL = "export function helper(): number { return 2; }\n"
IMPORTER = (
    'import { helper } from "@lib/util";\n'
    "export function run(): number { return helper(); }\n"
)


def _alias_repo(tmp_path: Path) -> Path:
    return _repo(tmp_path, {
        "tsconfig.json": {"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/lib/*"]}}},
        "src/lib/util.ts": UTIL,
        "src/other/util.ts": OTHER_UTIL,
        "src/app/main.ts": IMPORTER,
        "src/app/plain.ts": 'import { helper } from "../lib/util";\nexport const x = helper();\n',
        # A folder with its own config that does not extend the root one.
        "tools/tsconfig.json": {"compilerOptions": {"baseUrl": ".", "paths": {"@t/*": ["t/*"]}}},
        "tools/t/a.ts": "export const a = 1;\n",
        "tools/use.ts": 'import { a } from "@t/a";\nexport const b = a;\n',
        "package.json": {"name": "root", "version": "1.0.0", "scripts": {"test": "x"}},
        "data/rows.json": {"rows": [1, 2, 3]},
    })


# ---------------------------------------------------------------------------
# tsconfig and jsconfig
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_changed_paths_alias_moves_the_import_edge(tmp_path, parsed, mode):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "src/app/main.ts") == {"src/lib/util.ts"}

        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        result = _update(repo, store, mode, ["tsconfig.json"])

        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        assert _calls(store, repo, "src/app/main.ts") == {"src/other/util.ts::helper"}
        assert result["config_changes"] == ["tsconfig.json"]
        # The folder with its own config is out of reach.
        assert "tools/use.ts" not in parsed.sources
        assert "src/app/main.ts" in parsed.sources
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_settings_the_resolver_does_not_read_reparse_nothing(tmp_path, parsed, mode):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        _write(repo, "tsconfig.json", {
            "compilerOptions": {
                "baseUrl": ".", "paths": {"@lib/*": ["src/lib/*"]}, "strict": True,
            },
            "include": ["src"],
        })
        _write(repo, "package.json", {
            "name": "root", "version": "1.0.0", "scripts": {"test": "y", "lint": "z"},
            "devDependencies": {"typescript": "^5.9.0"},
        })
        changed = ["tsconfig.json", "package.json"]
        result = _update(repo, store, mode, changed)

        # The new dependency counts, but no file imports ``typescript``.
        assert parsed.sources == set()
        assert result["config_changes"] == ["package.json"]
        _write(repo, "package.json", {
            "name": "root", "version": "2.0.0", "scripts": {"test": "w"},
            "devDependencies": {"typescript": "^5.9.3"},
        })
        parsed.clear()
        _update(repo, store, mode, ["package.json"])
        assert parsed.sources == set()
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_unrelated_json_reparses_no_source(tmp_path, parsed, mode, monkeypatch):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        lookups: list[str] = []
        original = TsconfigResolver.config_files_for

        def counted(self, file_path):
            lookups.append(file_path)
            return original(self, file_path)

        monkeypatch.setattr(TsconfigResolver, "config_files_for", counted)
        _write(repo, "data/rows.json", {"rows": [4, 5, 6], "more": True})
        _write(repo, "src/app/settings.json", {"theme": "dark"})
        result = _update(repo, store, mode, ["data/rows.json", "src/app/settings.json"])

        assert parsed.sources == set()
        assert result["config_changes"] == []
        assert result["dependent_files"] == []
        # No recorded config reads these files, so no folder's config is
        # looked up to find out.
        assert lookups == []
        record = js_config_scope.load_record(store)
        assert "data/rows.json" not in record
        assert "src/app/settings.json" not in record
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_a_seen_change_is_acted_on_once(tmp_path, parsed, mode):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        _update(repo, store, mode, ["tsconfig.json"])
        assert "src/app/main.ts" in parsed.sources

        # The edit is still in the diff from the stored commit, and a watch
        # can report the same save twice: neither re-parses again.
        parsed.clear()
        result = _update(repo, store, mode, ["tsconfig.json"])
        assert parsed.sources == set()
        assert result["config_changes"] == []
    finally:
        store.close()


def test_committed_change_reaches_the_importer_through_the_hook_path(tmp_path, parsed):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        _git(repo, "commit", "-qam", "move the alias")
        _update(repo, store, "git", [])

        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        assert store.get_metadata("git_head_sha") == _git(repo, "rev-parse", "HEAD")
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def _extends_repo(tmp_path: Path) -> Path:
    return _repo(tmp_path, {
        "tsconfig.base.json": {
            "compilerOptions": {"baseUrl": ".", "paths": {"@shared/*": ["libs/a/*"]}},
        },
        "libs/a/x.ts": "export function pick(): number { return 1; }\n",
        "libs/b/x.ts": "export function pick(): number { return 2; }\n",
        # api reads the base through a middle config: a two-step chain.
        "apps/api/tsconfig.json": {"extends": "./tsconfig.mid.json"},
        "apps/api/tsconfig.mid.json": {"extends": "../../tsconfig.base.json"},
        "apps/api/src/main.ts": (
            'import { pick } from "@shared/x";\nexport const v = pick();\n'
        ),
        # web has its own config and does not read the base at all.
        "apps/web/tsconfig.json": {
            "compilerOptions": {"baseUrl": ".", "paths": {"@shared/*": ["../../libs/a/*"]}},
        },
        "apps/web/src/main.ts": (
            'import { pick } from "@shared/x";\nexport const v = pick();\n'
        ),
    })


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_base_change_reaches_files_through_an_extends_chain(tmp_path, parsed, mode):
    repo = _extends_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "apps/api/src/main.ts") == {"libs/a/x.ts"}
        _write(repo, "tsconfig.base.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@shared/*": ["libs/b/*"]}},
        })
        result = _update(repo, store, mode, ["tsconfig.base.json"])

        assert _imports(store, repo, "apps/api/src/main.ts") == {"libs/b/x.ts"}
        assert _imports(store, repo, "apps/web/src/main.ts") == {"libs/a/x.ts"}
        assert "apps/api/src/main.ts" in parsed.sources
        assert "apps/web/src/main.ts" not in parsed.sources
        assert result["config_changes"] == ["tsconfig.base.json"]
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_middle_of_a_chain_can_change_too(tmp_path, parsed, mode):
    repo = _extends_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        # ``paths`` resolve against the ``baseUrl`` the base sets: the root.
        _write(repo, "apps/api/tsconfig.mid.json", {
            "extends": "../../tsconfig.base.json",
            "compilerOptions": {"paths": {"@shared/*": ["libs/b/*"]}},
        })
        _update(repo, store, mode, ["apps/api/tsconfig.mid.json"])

        assert _imports(store, repo, "apps/api/src/main.ts") == {"libs/b/x.ts"}
        assert "apps/web/src/main.ts" not in parsed.sources
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_deleted_extends_target_drops_the_alias_edge(tmp_path, parsed, mode):
    repo = _extends_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        (repo / "tsconfig.base.json").unlink()
        _update(repo, store, mode, ["tsconfig.base.json"])

        assert _imports(store, repo, "apps/api/src/main.ts") == {"@shared/x"}
        assert "apps/web/src/main.ts" not in parsed.sources
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_deleted_tsconfig_drops_the_alias_edge(tmp_path, parsed, mode):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        (repo / "tsconfig.json").unlink()
        result = _update(repo, store, mode, ["tsconfig.json"])

        assert _imports(store, repo, "src/app/main.ts") == {"@lib/util"}
        assert "tools/use.ts" not in parsed.sources
        assert result["config_changes"] == ["tsconfig.json"]
        # Kept in the record as gone, so putting it back is noticed.
        assert js_config_scope.load_record(store)["tsconfig.json"] == {}
        _assert_matches_full_build(repo, store)

        # Still deleted on the next update: nothing more to do.
        parsed.clear()
        _update(repo, store, mode, ["tsconfig.json"])
        assert parsed.sources == set()
    finally:
        store.close()


def test_tsconfig_put_back_by_git_checkout_is_followed(tmp_path, parsed):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        (repo / "tsconfig.json").unlink()
        _update(repo, store, "git", [])
        assert _imports(store, repo, "src/app/main.ts") == {"@lib/util"}

        # Back as committed: git lists nothing, so only the record can tell.
        _git(repo, "checkout", "--", "tsconfig.json")
        parsed.clear()
        result = _update(repo, store, "git", [])

        assert result["config_changes"] == ["tsconfig.json"]
        assert _imports(store, repo, "src/app/main.ts") == {"src/lib/util.ts"}
        assert _calls(store, repo, "src/app/main.ts") == {"src/lib/util.ts::helper"}
        assert "tools/use.ts" not in parsed.sources
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_new_nested_config_takes_over_its_folder(tmp_path, parsed, mode):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        _write(repo, "src/app/tsconfig.json", {
            "compilerOptions": {"baseUrl": "..", "paths": {"@lib/*": ["other/*"]}},
        })
        result = _update(repo, store, mode, ["src/app/tsconfig.json"])

        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        assert parsed.sources <= {"src/app/main.ts", "src/app/plain.ts"}
        assert result["config_changes"] == ["src/app/tsconfig.json"]
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def _angular_repo(tmp_path: Path) -> Path:
    # tsconfig.json comes first in a folder, so tsconfig.app.json is not read.
    return _repo(tmp_path, {
        "tsconfig.json": {"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/lib/*"]}}},
        "tsconfig.app.json": {
            "extends": "./tsconfig.json",
            "compilerOptions": {"paths": {"@lib/*": ["src/other/*"]}},
        },
        "src/lib/util.ts": UTIL,
        "src/other/util.ts": OTHER_UTIL,
        "src/app/main.ts": IMPORTER,
    })


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_config_hidden_by_an_earlier_name_reparses_nothing(tmp_path, parsed, mode):
    repo = _angular_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        _write(repo, "tsconfig.app.json", {
            "extends": "./tsconfig.json",
            "compilerOptions": {"paths": {"@lib/*": ["src/elsewhere/*"]}},
        })
        result = _update(repo, store, mode, ["tsconfig.app.json"])

        assert parsed.sources == set()
        assert result["config_changes"] == ["tsconfig.app.json"]
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_deleting_the_first_name_hands_over_to_the_next(tmp_path, parsed, mode):
    repo = _angular_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "src/app/main.ts") == {"src/lib/util.ts"}
        _write(repo, "tsconfig.app.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        (repo / "tsconfig.json").unlink()
        _update(repo, store, mode, ["tsconfig.json", "tsconfig.app.json"])

        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_jsconfig_alias_change_in_a_js_project(tmp_path, parsed, mode):
    repo = _repo(tmp_path, {
        "jsconfig.json": {"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}},
        "src/util.js": "export function helper() { return 1; }\n",
        "lib/util.js": "export function helper() { return 2; }\n",
        "src/main.js": 'import { helper } from "@/util";\nexport const v = helper();\n',
    })
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "src/main.js") == {"src/util.js"}
        _write(repo, "jsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["lib/*"]}},
        })
        _update(repo, store, mode, ["jsconfig.json"])

        assert _imports(store, repo, "src/main.js") == {"lib/util.js"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


JSONC_BASE = (
    '{\n  // shared\n  "compilerOptions": {"baseUrl": ".", '
    '"paths": {"@lib/*": ["src/lib/*"]}}\n}\n'
)
JSONC_OTHER = '{"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}}}\n'


def _jsonc_repo(tmp_path: Path) -> Path:
    # ``.jsonc`` has no parser, so the graph never stores the extends target.
    return _repo(tmp_path, {
        "base.jsonc": JSONC_BASE,
        "tsconfig.json": {"extends": "./base.jsonc"},
        "src/lib/util.ts": UTIL,
        "src/other/util.ts": OTHER_UTIL,
        "src/app/main.ts": IMPORTER,
    })


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_extends_target_with_a_jsonc_name_is_followed(tmp_path, parsed, mode):
    repo = _jsonc_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        assert "base.jsonc" in js_config_scope.load_record(store)
        assert _imports(store, repo, "src/app/main.ts") == {"src/lib/util.ts"}
        _write(repo, "base.jsonc", JSONC_OTHER)
        _update(repo, store, mode, ["base.jsonc"])

        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_creating_a_missing_extends_target_is_followed(tmp_path, parsed, mode):
    repo = _jsonc_repo(tmp_path)
    (repo / "base.jsonc").unlink()
    _git(repo, "commit", "-qam", "drop the base")
    store = _build(repo, parsed)
    try:
        # Kept as gone, so its creation is noticed.
        assert js_config_scope.load_record(store)["base.jsonc"] == {}
        assert _imports(store, repo, "src/app/main.ts") == {"@lib/util"}
        _write(repo, "base.jsonc", JSONC_OTHER)
        _update(repo, store, mode, ["base.jsonc"])

        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def test_undone_edit_to_an_unstored_extends_target_is_followed(tmp_path, parsed):
    repo = _jsonc_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        _write(repo, "base.jsonc", JSONC_OTHER)
        _update(repo, store, "git", [])
        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}

        # Undone before a commit: git lists nothing now, and the graph holds
        # no hash of the file, so only the record can tell.
        _write(repo, "base.jsonc", JSONC_BASE)
        parsed.clear()
        result = _update(repo, store, "git", [])

        assert _imports(store, repo, "src/app/main.ts") == {"src/lib/util.ts"}
        assert result["config_changes"] == ["base.jsonc"]
        assert "src/app/main.ts" in parsed.sources
        _assert_matches_full_build(repo, store)

        parsed.clear()
        _update(repo, store, "git", [])
        assert parsed.sources == set()
    finally:
        store.close()


def test_change_found_with_no_path_listed_is_still_acted_on(tmp_path, parsed):
    # A watch batch whose event for the target was lost: the record check
    # alone finds the edit, before the update would return with nothing to do.
    repo = _jsonc_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        _write(repo, "base.jsonc", JSONC_OTHER)
        result = _update(repo, store, "watch", [])

        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        assert result["config_changes"] == ["base.jsonc"]
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def test_target_no_config_extends_any_more_leaves_the_record(tmp_path, parsed):
    repo = _jsonc_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        _update(repo, store, "watch", ["tsconfig.json"])
        assert "base.jsonc" not in js_config_scope.load_record(store)

        # An edit to it now moves nothing, and looks up no config.
        _write(repo, "base.jsonc", JSONC_OTHER + " ")
        parsed.clear()
        result = _update(repo, store, "watch", ["base.jsonc"])
        assert parsed.sources == set()
        assert result["config_changes"] == []
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def test_failed_reparse_of_a_reached_file_is_retried(tmp_path, parsed, monkeypatch):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        spy = CodeParser.parse_bytes

        def fails_on_main(self, path, source):
            if Path(path).name == "main.ts":
                raise RuntimeError("parser crashed")
            return spy(self, path, source)

        monkeypatch.setattr(CodeParser, "parse_bytes", fails_on_main)
        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        result = incremental_update(repo, store, changed_files=["tsconfig.json"],
                                    reconcile_stale=False)

        assert [error["file"] for error in result["errors"]] == ["src/app/main.ts"]
        # The old edges stay until the file parses; it is kept to try again.
        assert _imports(store, repo, "src/app/main.ts") == {"src/lib/util.ts"}
        assert json.loads(store.get_metadata("dependents_reparse_pending")) == [
            "src/app/main.ts",
        ]

        monkeypatch.setattr(CodeParser, "parse_bytes", spy)
        parsed.clear()
        _update(repo, store, "git", [])
        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        assert "src/app/main.ts" in parsed.sources
        assert json.loads(store.get_metadata("dependents_reparse_pending")) == []
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("event", ["modified", "deleted"])
def test_watch_handler_passes_an_extends_target_on(tmp_path, parsed, event):
    # ``.jsonc`` has no parser, so only the setting check lets the event through.
    watchdog_events = pytest.importorskip("watchdog.events")
    from code_review_graph.incremental import _create_watch_handler

    repo = _jsonc_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        handler = _create_watch_handler(repo, store, None)
        target = repo / "base.jsonc"
        if event == "modified":
            _write(repo, "base.jsonc", JSONC_OTHER)
            handler.process([watchdog_events.FileModifiedEvent(str(target))])
            expected = {"src/other/util.ts"}
        else:
            target.unlink()
            handler.process([watchdog_events.FileDeletedEvent(str(target))])
            expected = {"@lib/util"}
        handler.raise_if_failed()

        assert _imports(store, repo, "src/app/main.ts") == expected
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_graph_without_a_record_still_follows_the_change(tmp_path, parsed, mode):
    # A graph built before the record existed, or one whose record is broken.
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        store.set_metadata(js_config_scope.FINGERPRINTS_KEY, "not json")
        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        _update(repo, store, mode, ["tsconfig.json"])

        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        # Started again from the settings the graph holds.
        assert set(js_config_scope.load_record(store)) == {
            "tsconfig.json", "tools/tsconfig.json", "package.json",
        }
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# package.json and pnpm-workspace.yaml
# ---------------------------------------------------------------------------


def _workspace_repo(tmp_path: Path, extra: dict | None = None) -> Path:
    files: dict[str, str | dict] = {
        "package.json": {"name": "root", "private": True, "workspaces": ["packages/*", "apps/*"]},
        "packages/shared/package.json": {"name": "@acme/shared", "main": "./src/index.ts"},
        "packages/shared/src/index.ts": "export function share(): number { return 1; }\n",
        "packages/common/package.json": {"name": "@acme/common-old", "main": "./src/index.ts"},
        "packages/common/src/index.ts": "export function share(): number { return 2; }\n",
        "apps/web/package.json": {"name": "@acme/web"},
        "apps/web/src/route.ts": (
            "import { share } from '@acme/shared'\n"
            "export function handler(): number { return share() }\n"
        ),
        "apps/web/src/next.ts": (
            "import { share } from '@acme/next'\n"
            "export function later(): number { return share() }\n"
        ),
        "apps/web/src/local.ts": "import { handler } from './route'\nexport const v = handler()\n",
        "apps/docs/package.json": {"name": "@acme/docs"},
        "apps/docs/src/page.ts": "export const page = 1\n",
    }
    files.update(extra or {})
    return _repo(tmp_path, files)


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_workspace_package_rename_moves_the_import_edges(tmp_path, parsed, mode):
    repo = _workspace_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "apps/web/src/route.ts") == {
            "packages/shared/src/index.ts",
        }
        assert _imports(store, repo, "apps/web/src/next.ts") == {"@acme/next"}

        _write(repo, "packages/shared/package.json", {
            "name": "@acme/next", "main": "./src/index.ts",
        })
        result = _update(repo, store, mode, ["packages/shared/package.json"])

        assert _imports(store, repo, "apps/web/src/route.ts") == {"@acme/shared"}
        assert _imports(store, repo, "apps/web/src/next.ts") == {
            "packages/shared/src/index.ts",
        }
        assert _calls(store, repo, "apps/web/src/next.ts") == {
            "packages/shared/src/index.ts::share",
        }
        assert {"apps/web/src/route.ts", "apps/web/src/next.ts"} <= parsed.sources
        assert "apps/docs/src/page.ts" not in parsed.sources
        assert "packages/common/src/index.ts" not in parsed.sources
        assert result["config_changes"] == ["packages/shared/package.json"]
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_package_taking_a_used_name_makes_it_ambiguous(tmp_path, parsed, mode):
    repo = _workspace_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        # Two members with one name: no edge may claim either.
        _write(repo, "packages/common/package.json", {
            "name": "@acme/shared", "main": "./src/index.ts",
        })
        _update(repo, store, mode, ["packages/common/package.json"])
        assert _imports(store, repo, "apps/web/src/route.ts") == {"@acme/shared"}
        _assert_matches_full_build(repo, store)

        # And back: the name is unique again.
        _write(repo, "packages/common/package.json", {
            "name": "@acme/common-old", "main": "./src/index.ts",
        })
        _update(repo, store, mode, ["packages/common/package.json"])
        assert _imports(store, repo, "apps/web/src/route.ts") == {
            "packages/shared/src/index.ts",
        }
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_deleted_member_manifest_drops_the_edge(tmp_path, parsed, mode):
    repo = _workspace_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        (repo / "packages/shared/package.json").unlink()
        _update(repo, store, mode, ["packages/shared/package.json"])

        assert _imports(store, repo, "apps/web/src/route.ts") == {"@acme/shared"}
        assert "apps/docs/src/page.ts" not in parsed.sources
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def test_member_manifest_put_back_by_git_checkout_is_followed(tmp_path, parsed):
    repo = _workspace_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        (repo / "packages/shared/package.json").unlink()
        _update(repo, store, "git", [])
        assert _imports(store, repo, "apps/web/src/route.ts") == {"@acme/shared"}

        _git(repo, "checkout", "--", "packages/shared/package.json")
        result = _update(repo, store, "git", [])
        assert result["config_changes"] == ["packages/shared/package.json"]
        assert _imports(store, repo, "apps/web/src/route.ts") == {
            "packages/shared/src/index.ts",
        }
        _assert_matches_full_build(repo, store)

        # A git update does not store the put-back file again, so only the
        # record knows its name: another member taking it must still reach
        # the files that import it.
        _write(repo, "packages/common/package.json", {
            "name": "@acme/shared", "main": "./src/index.ts",
        })
        _update(repo, store, "git", [])
        assert _imports(store, repo, "apps/web/src/route.ts") == {"@acme/shared"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def _alias_target_repo(tmp_path: Path) -> Path:
    # No workspaces: the npm alias alone leads ``b-lib`` to packages/b.
    return _repo(tmp_path, {
        "package.json": {"name": "root", "private": True},
        "packages/a/package.json": {
            "name": "@acme/a", "dependencies": {"b-lib": "npm:@acme/b@^1.0.0"},
        },
        "packages/a/src/x.ts": (
            "import { b } from 'b-lib'\nexport function x(): number { return b() }\n"
        ),
        "packages/b/package.json": {
            "name": "@acme/b", "version": "1.0.0", "main": "./src/index.ts",
        },
        "packages/b/src/index.ts": "export function b(): number { return 1 }\n",
    })


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_deleted_alias_target_is_found_by_its_last_name(tmp_path, parsed, mode):
    repo = _alias_target_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "packages/a/src/x.ts") == {"packages/b/src/index.ts"}

        # In one batch: the alias goes, and so does the manifest it named.
        # Neither file on disk names @acme/b now; the record still does.
        _write(repo, "packages/a/package.json", {"name": "@acme/a"})
        (repo / "packages/b/package.json").unlink()
        _update(repo, store, mode, ["packages/a/package.json", "packages/b/package.json"])

        assert _imports(store, repo, "packages/a/src/x.ts") == {"b-lib"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def test_alias_in_a_manifest_put_back_by_git_checkout_still_counts(tmp_path, parsed):
    repo = _alias_target_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        (repo / "packages/a/package.json").unlink()
        _update(repo, store, "git", [])
        _git(repo, "checkout", "--", "packages/a/package.json")
        _update(repo, store, "git", [])
        assert _imports(store, repo, "packages/a/src/x.ts") == {"packages/b/src/index.ts"}
        _assert_matches_full_build(repo, store)

        # Out of the alias's range now. The graph no longer stores
        # packages/a/package.json, so only the record finds the alias.
        _write(repo, "packages/b/package.json", {
            "name": "@acme/b", "version": "2.0.0", "main": "./src/index.ts",
        })
        _update(repo, store, "git", [])
        assert _imports(store, repo, "packages/a/src/x.ts") == {"b-lib"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_changed_entry_point_moves_the_edge(tmp_path, parsed, mode):
    repo = _workspace_repo(tmp_path, {
        "packages/shared/src/v2.ts": "export function share(): number { return 3; }\n",
    })
    store = _build(repo, parsed)
    try:
        _write(repo, "packages/shared/package.json", {
            "name": "@acme/shared", "exports": {".": "./src/v2.ts"},
        })
        _update(repo, store, mode, ["packages/shared/package.json"])

        assert _imports(store, repo, "apps/web/src/route.ts") == {"packages/shared/src/v2.ts"}
        assert "apps/docs/src/page.ts" not in parsed.sources
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_new_dependency_reaches_only_files_below_its_manifest(tmp_path, parsed, mode):
    # An unscoped member name resolves only where the importer declares it.
    repo = _workspace_repo(tmp_path, {
        "packages/utils/package.json": {"name": "utils", "main": "./src/index.ts"},
        "packages/utils/src/index.ts": "export function tidy(): number { return 1; }\n",
        "apps/docs/src/tidy.ts": "import { tidy } from 'utils'\nexport const t = tidy()\n",
    })
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "apps/docs/src/tidy.ts") == {"utils"}
        _write(repo, "apps/docs/package.json", {
            "name": "@acme/docs", "dependencies": {"utils": "workspace:*"},
        })
        _update(repo, store, mode, ["apps/docs/package.json"])

        assert _imports(store, repo, "apps/docs/src/tidy.ts") == {"packages/utils/src/index.ts"}
        assert parsed.sources == {"apps/docs/src/tidy.ts"}
        _assert_matches_full_build(repo, store)

        # Dropped again: the file that reached the member loses the edge.
        _write(repo, "apps/docs/package.json", {"name": "@acme/docs"})
        parsed.clear()
        _update(repo, store, mode, ["apps/docs/package.json"])
        assert _imports(store, repo, "apps/docs/src/tidy.ts") == {"utils"}
        assert parsed.sources == {"apps/docs/src/tidy.ts"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_workspace_globs_change_adds_a_member(tmp_path, parsed, mode):
    repo = _repo(tmp_path, {
        "package.json": {"name": "root", "private": True},
        "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n",
        "packages/a/package.json": {"name": "@acme/a"},
        "packages/a/src/index.ts": "import { lib } from '@acme/lib'\nexport const a = lib()\n",
        "libs/lib/package.json": {"name": "@acme/lib", "main": "./src/index.ts"},
        "libs/lib/src/index.ts": "export function lib(): number { return 1; }\n",
    })
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "packages/a/src/index.ts") == {"@acme/lib"}
        _write(repo, "pnpm-workspace.yaml", "packages:\n  - 'packages/*'\n  - 'libs/*'\n")
        _update(repo, store, mode, ["pnpm-workspace.yaml"])

        assert _imports(store, repo, "packages/a/src/index.ts") == {"libs/lib/src/index.ts"}
        _assert_matches_full_build(repo, store)

        # Comments and other keys in the file change nothing.
        _write(repo, "pnpm-workspace.yaml",
               "# members\npackages:\n  - 'packages/*'\n  - 'libs/*'\nonlyBuiltDependencies: []\n")
        parsed.clear()
        _update(repo, store, mode, ["pnpm-workspace.yaml"])
        assert parsed.sources == set()
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_version_bump_reaches_only_npm_alias_importers(tmp_path, parsed, mode):
    repo = _workspace_repo(tmp_path, {
        "apps/docs/package.json": {
            "name": "@acme/docs", "dependencies": {"shared-v2": "npm:@acme/shared@^2.0.0"},
        },
        "apps/docs/src/alias.ts": "import { share } from 'shared-v2'\nexport const s = share()\n",
        "packages/shared/package.json": {
            "name": "@acme/shared", "version": "1.0.0", "main": "./src/index.ts",
        },
    })
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "apps/docs/src/alias.ts") == {"shared-v2"}
        _write(repo, "packages/shared/package.json", {
            "name": "@acme/shared", "version": "2.1.0", "main": "./src/index.ts",
        })
        _update(repo, store, mode, ["packages/shared/package.json"])

        assert _imports(store, repo, "apps/docs/src/alias.ts") == {"packages/shared/src/index.ts"}
        assert parsed.sources == {"apps/docs/src/alias.ts"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_many_importers_reparse_in_worker_processes(tmp_path, monkeypatch, mode):
    # Eight or more files go to the parse pool, which has its own resolvers.
    monkeypatch.delenv("CRG_SERIAL_PARSE", raising=False)
    files: dict[str, str | dict] = {
        "tsconfig.json": {"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/lib/*"]}}},
        "src/lib/util.ts": UTIL,
        "src/other/util.ts": OTHER_UTIL,
    }
    for index in range(12):
        files[f"src/app/main{index}.ts"] = IMPORTER
    repo = _repo(tmp_path, files)
    store = GraphStore(repo.parent / "graph.db")
    try:
        assert full_build(repo, store)["errors"] == []
        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        result = _update(repo, store, mode, ["tsconfig.json"])

        assert {f"src/app/main{index}.ts" for index in range(12)} <= set(result["dependent_files"])
        for index in range(12):
            assert _imports(store, repo, f"src/app/main{index}.ts") == {"src/other/util.ts"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def test_a_failure_here_never_fails_the_update(tmp_path, parsed, monkeypatch, caplog):
    repo = _alias_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        before = store.get_metadata(js_config_scope.FINGERPRINTS_KEY)

        def broken(*_args, **_kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(js_config_scope, "_affected_files", broken)
        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        result = _update(repo, store, "watch", ["tsconfig.json"])

        assert result["config_changes"] == []
        assert "Could not work out which imports" in caplog.text
        # Left alone, so the next update sees the change and acts on it.
        assert store.get_metadata(js_config_scope.FINGERPRINTS_KEY) == before
        monkeypatch.undo()
        monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
        _update(repo, store, "watch", ["tsconfig.json"])
        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_alias_range_change_reaches_its_importers(tmp_path, parsed, mode):
    repo = _workspace_repo(tmp_path, {
        "apps/docs/package.json": {
            "name": "@acme/docs", "dependencies": {"shared-v": "npm:@acme/shared@^2.0.0"},
        },
        "apps/docs/src/alias.ts": "import { share } from 'shared-v'\nexport const s = share()\n",
        "packages/shared/package.json": {
            "name": "@acme/shared", "version": "1.4.0", "main": "./src/index.ts",
        },
    })
    store = _build(repo, parsed)
    try:
        assert _imports(store, repo, "apps/docs/src/alias.ts") == {"shared-v"}
        _write(repo, "apps/docs/package.json", {
            "name": "@acme/docs", "dependencies": {"shared-v": "npm:@acme/shared@^1.2.0"},
        })
        _update(repo, store, mode, ["apps/docs/package.json"])

        assert _imports(store, repo, "apps/docs/src/alias.ts") == {"packages/shared/src/index.ts"}
        assert parsed.sources == {"apps/docs/src/alias.ts"}
        _assert_matches_full_build(repo, store)

        # And out of range again.
        _write(repo, "apps/docs/package.json", {
            "name": "@acme/docs", "dependencies": {"shared-v": "npm:@acme/shared@^3.0.0"},
        })
        parsed.clear()
        _update(repo, store, mode, ["apps/docs/package.json"])
        assert _imports(store, repo, "apps/docs/src/alias.ts") == {"shared-v"}
        assert parsed.sources == {"apps/docs/src/alias.ts"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
@pytest.mark.parametrize("odd_name", [["not", "a", "string"], {"bad": True}])
def test_manifest_with_a_name_that_is_not_text_stops_nothing(tmp_path, parsed, mode, odd_name):
    # A test fixture can hold any JSON. A name that is a list or an object
    # used to raise here, so no setting change was followed until a build.
    repo = _workspace_repo(tmp_path, {
        "tests/fixtures/odd/package.json": {"name": odd_name},
        "tsconfig.json": {"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/lib/*"]}}},
        "src/lib/util.ts": UTIL,
        "src/other/util.ts": OTHER_UTIL,
        "src/app/main.ts": IMPORTER,
    })
    store = _build(repo, parsed)
    try:
        _write(repo, "packages/shared/package.json", {
            "name": "@acme/next", "main": "./src/index.ts",
        })
        result = _update(repo, store, mode, ["packages/shared/package.json"])
        assert result["config_changes"] == ["packages/shared/package.json"]
        assert _imports(store, repo, "apps/web/src/next.ts") == {
            "packages/shared/src/index.ts",
        }
        _assert_matches_full_build(repo, store)

        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        result = _update(repo, store, mode, ["tsconfig.json"])
        assert result["config_changes"] == ["tsconfig.json"]
        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


def _barrel_repo(tmp_path: Path, second_barrel: str) -> Path:
    # packages/ui/index.ts passes Button on through its own tsconfig alias,
    # which points outside packages/ui. apps/web/main.ts calls Button through
    # it, and apps/web/view.ts through a second barrel, apps/web/lib.ts, that
    # only re-exports. view.ts is two steps from the reached index.ts, and its
    # old call target is not under packages/ui.
    return _repo(tmp_path, {
        "package.json": {"name": "root", "private": True, "workspaces": ["packages/*", "apps/*"]},
        "packages/ui/package.json": {"name": "@acme/ui", "main": "index.ts"},
        "packages/ui/tsconfig.json": {
            "compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["../../shared/v1/*"]}},
        },
        "shared/v1/button.ts": "export function Button(): number { return 1; }\n",
        "shared/v2/button.ts": "export function Button(): number { return 2; }\n",
        "packages/ui/index.ts": 'export { Button } from "@/button";\n',
        "apps/web/package.json": {"name": "web", "dependencies": {"@acme/ui": "workspace:*"}},
        "apps/web/main.ts": (
            'import { Button } from "@acme/ui";\n'
            "export function page(): number { return Button(); }\n"
        ),
        "apps/web/lib.ts": second_barrel,
        "apps/web/view.ts": (
            'import { Button } from "./lib";\n'
            "export function view(): number { return Button(); }\n"
        ),
        "apps/docs/package.json": {"name": "docs"},
        "apps/docs/page.ts": "export const page = 1;\n",
    })


@pytest.mark.parametrize("mode", UPDATE_MODES)
@pytest.mark.parametrize("second_barrel", [
    'export { Button } from "@acme/ui";\n',
    'export * from "@acme/ui";\n',
])
def test_importer_of_a_reached_barrel_follows_the_new_target(
    tmp_path, parsed, mode, second_barrel,
):
    repo = _barrel_repo(tmp_path, second_barrel)
    store = _build(repo, parsed)
    try:
        assert _calls(store, repo, "apps/web/main.ts") == {"shared/v1/button.ts::Button"}
        assert _calls(store, repo, "apps/web/view.ts") == {"shared/v1/button.ts::Button"}
        # A file that only re-exports still records what it imports.
        assert _imports(store, repo, "apps/web/lib.ts") == {"packages/ui/index.ts"}

        _write(repo, "packages/ui/tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["../../shared/v2/*"]}},
        })
        result = _update(repo, store, mode, ["packages/ui/tsconfig.json"])

        assert result["config_changes"] == ["packages/ui/tsconfig.json"]
        # The barrels' bytes did not change, but what they pass on did, so the
        # files that call through them are parsed too: main.ts and lib.ts one
        # step from index.ts, view.ts two steps.
        assert {"apps/web/main.ts", "apps/web/lib.ts", "apps/web/view.ts"} <= parsed.sources
        assert "apps/docs/page.ts" not in parsed.sources
        assert _calls(store, repo, "apps/web/main.ts") == {"shared/v2/button.ts::Button"}
        assert _calls(store, repo, "apps/web/view.ts") == {"shared/v2/button.ts::Button"}
        _assert_matches_full_build(repo, store)

        # Seen once: the next update parses nothing again.
        parsed.clear()
        result = _update(repo, store, mode, ["packages/ui/tsconfig.json"])
        assert parsed.sources == set()
        assert result["config_changes"] == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["barrel.ts", "barrel.js"])
def test_a_re_export_records_an_import(tmp_path, name):
    _write(tmp_path, "a.ts", "export function a(): number { return 1; }\n")
    _write(tmp_path, "t.ts", "export type T = number;\n")
    text = (
        'export { a } from "./a";\n'
        'export * from "./a";\n'
        'export * as ns from "./a";\n'
        "export { a as b };\n"
        "export const c = 1;\n"
    )
    if name.endswith(".ts"):
        text += 'export type { T } from "./t";\n'
    _write(tmp_path, name, text)
    parser = CodeParser(tmp_path)

    _nodes, edges = parser.parse_bytes(tmp_path / name, text.encode())

    imports = [
        (Path(edge.target).name, edge.line, edge.extra.get("import_context"))
        for edge in edges if edge.kind == "IMPORTS_FROM"
    ]
    expected = [("a.ts", 1, None), ("a.ts", 2, None), ("a.ts", 3, None)]
    if name.endswith(".ts"):
        expected.append(("t.ts", 6, "type_only"))
    assert imports == expected


def test_resolver_reports_the_files_a_chain_reads(tmp_path):
    _write(tmp_path, "tsconfig.base.json", {"compilerOptions": {"baseUrl": "."}})
    _write(tmp_path, "apps/api/tsconfig.json", {"extends": "../../tsconfig.base"})
    _write(tmp_path, "apps/api/src/main.ts", "export const x = 1;\n")
    resolver = TsconfigResolver()

    folder, consulted = resolver.config_files_for(str(tmp_path / "apps/api/src/main.ts"))

    assert Path(folder) == (tmp_path / "apps/api").resolve()
    real = Path(str(tmp_path.resolve()))
    assert [Path(path) for path in consulted] == [
        real / "apps/api/tsconfig.json",
        # Both spellings tsc tries, the missing one included.
        real / "tsconfig.base",
        real / "tsconfig.base.json",
    ]
    assert resolver.config_files_for(str(tmp_path.parent / "elsewhere.ts")) == (None, ())


@pytest.mark.parametrize("text", ["[]", '"x"', '{"compilerOptions": []}', "{"])
def test_resolver_reads_a_malformed_config_as_empty(tmp_path, text):
    _write(tmp_path, "tsconfig.json", text)
    importer = tmp_path / "main.ts"
    importer.write_text("export const x = 1;\n", encoding="utf-8")
    resolver = TsconfigResolver()

    assert resolver.resolve_alias("@lib/util", str(importer)) is None
    assert resolver.keeps_empty_imports(str(importer)) is False


@pytest.mark.parametrize(("path", "kind"), [
    ("tsconfig.json", "tsconfig"),
    ("apps/api/TSConfig.App.json", "tsconfig"),
    ("tsconfig.base.json", "tsconfig"),
    ("jsconfig.json", "tsconfig"),
    ("package.json", "package"),
    ("apps/web/Package.json", "package"),
    ("node_modules/x/package.json", None),
    ("pnpm-workspace.yaml", "workspace"),
    ("data/rows.json", None),
    ("src/main.ts", None),
])
def test_setting_kind(path, kind):
    assert js_config_scope.setting_kind(path) == kind


@pytest.mark.parametrize(("path", "steers"), [
    ("tsconfig.json", True),
    ("base.jsonc", True),
    ("configs/ts.json5", True),
    ("tsconfig.base", True),
    ("data/rows.json", True),
    ("src/main.ts", False),
    ("README.md", False),
])
def test_may_steer_imports(path, steers):
    assert js_config_scope.may_steer_imports(path) is steers


@pytest.mark.parametrize("text", [
    # Each level holds the one before ten times: a 300-byte file whose lists,
    # written out, would hold a million items.
    "\n".join([
        'a0: &a0 ["x"]',
        *(
            f"a{level}: &a{level} [" + ", ".join([f"*a{level - 1}"] * 10) + "]"
            for level in range(1, 7)
        ),
        "packages: [*a6]",
    ]) + "\n",
    # One long text item named a thousand times: a 12 KB file whose list,
    # written out, would hold 10 MB.
    "a: &a " + "x" * 10_000 + "\npackages: [" + ", ".join(["*a"] * 1000) + "]\n",
    # Merge keys that double at each step: loading it takes minutes.
    "\n".join([
        "m0: &m0 {a: 1}",
        *(f"m{k}: &m{k} {{<<: [*m{k - 1}, *m{k - 1}], k{k}: 1}}" for k in range(1, 40)),
        "packages: ['a']",
    ]) + "\n",
])
def test_workspace_aliases_are_not_written_out(tmp_path, monkeypatch, text):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a file with aliases must not be loaded")

    monkeypatch.setattr(js_config_scope._yaml, "safe_load", refuse)
    path = tmp_path / "pnpm-workspace.yaml"
    path.write_text(text, encoding="utf-8")

    first = js_config_scope.fingerprint(path, "workspace")
    path.write_text(text + "# edit\n", encoding="utf-8")

    # Hashed whole, so any edit counts as a change.
    assert first != js_config_scope.fingerprint(path, "workspace")


def test_large_workspace_file_is_not_parsed(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a large file must not be parsed")

    monkeypatch.setattr(js_config_scope._yaml, "safe_load", refuse)
    path = tmp_path / "pnpm-workspace.yaml"
    path.write_text("packages: ['a/*']\n" + "#" * js_config_scope._MANIFEST_MAX_BYTES)

    first = js_config_scope.fingerprint(path, "workspace")
    path.write_text("packages: ['bb/*']\n" + "#" * js_config_scope._MANIFEST_MAX_BYTES)

    assert first != js_config_scope.fingerprint(path, "workspace")


def test_very_long_extends_chain_does_not_fail_a_build(tmp_path, parsed, caplog):
    # More links than Python's call depth allows: the chain is cut at
    # MAX_EXTENDS_DEPTH, with no warning, and the build stores every file.
    files: dict[str, str | dict] = {"tsconfig.json": {"extends": "./configs/c1.json"}}
    for index in range(1, 1200):
        files[f"configs/c{index}.json"] = {"extends": f"./c{index + 1}.json"}
    files["src/a.ts"] = UTIL
    files["src/b.ts"] = 'import { helper } from "./a";\nexport const b = helper();\n'
    repo = _repo(tmp_path, files)

    with caplog.at_level("WARNING", logger="code_review_graph.js_config_scope"):
        store = _build(repo, parsed)
    try:
        assert "extends chain" not in caplog.text
        record = js_config_scope.load_record(store)
        assert "tsconfig.json" in record
        assert len(record) == MAX_EXTENDS_DEPTH + 1
        assert _imports(store, repo, "src/b.ts") == {"src/a.ts"}
    finally:
        store.close()


def test_configs_along_one_extends_chain_are_read_once(tmp_path, monkeypatch):
    # Forty tsconfig files, each extending the next. Each chain used to be
    # walked from the start: 40 + 39 + ... + 1 reads.
    files: dict[str, str | dict] = {}
    for index in range(40):
        files[f"tsconfig.c{index:02d}.json"] = (
            {"extends": f"./tsconfig.c{index + 1:02d}.json"} if index < 39 else {}
        )
    repo = _repo(tmp_path, files)
    reads: list[str] = []
    real_strip = TsconfigResolver._strip_jsonc_comments

    def counting_strip(self, text):
        reads.append(text)
        return real_strip(self, text)

    monkeypatch.setattr(TsconfigResolver, "_strip_jsonc_comments", counting_strip)

    record = js_config_scope.read_settings(repo, list(files))

    assert len(record) == 40
    # Once for each file's own shape, and once more for the chains.
    assert len(reads) <= 2 * len(files)


def test_read_settings_never_fails(tmp_path, monkeypatch, caplog):
    def broken(*_args, **_kwargs):
        raise RecursionError("too deep")

    monkeypatch.setattr(js_config_scope, "_refresh_extends_targets", broken)
    _write(tmp_path, "package.json", {"name": "root"})

    with caplog.at_level("WARNING", logger="code_review_graph.js_config_scope"):
        record = js_config_scope.read_settings(tmp_path, ["package.json"])

    assert set(record) == {"package.json"}
    assert "Could not read every import setting" in caplog.text


def test_full_build_starts_the_record_from_disk(tmp_path, parsed):
    repo = _workspace_repo(tmp_path, {
        "tsconfig.json": {"compilerOptions": {"baseUrl": "."}},
        "node_modules/dep/package.json": {"name": "dep"},
    })
    store = _build(repo, parsed)
    try:
        record = js_config_scope.load_record(store)
        assert set(record) == {
            "package.json", "tsconfig.json", "apps/web/package.json",
            "apps/docs/package.json", "packages/shared/package.json",
            "packages/common/package.json",
        }
        assert record["packages/shared/package.json"]["name"] == "@acme/shared"
    finally:
        store.close()


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_setting_saved_during_a_full_build_is_followed(tmp_path, parsed, mode, monkeypatch):
    # Saved after the build parsed main.ts, before it stored the record. The
    # record must hold the shape the edges came from, or no update sees it.
    repo = _alias_repo(tmp_path)
    original = incremental._run_python_resolver

    def save_midway(store):
        _write(repo, "tsconfig.json", {
            "compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/other/*"]}},
        })
        return original(store)

    monkeypatch.setattr(incremental, "_run_python_resolver", save_midway)
    store = _build(repo, parsed)
    monkeypatch.setattr(incremental, "_run_python_resolver", original)
    try:
        assert _imports(store, repo, "src/app/main.ts") == {"src/lib/util.ts"}
        result = _update(repo, store, mode, ["tsconfig.json"])

        assert result["config_changes"] == ["tsconfig.json"]
        assert "src/app/main.ts" in parsed.sources
        assert _imports(store, repo, "src/app/main.ts") == {"src/other/util.ts"}
        _assert_matches_full_build(repo, store)
    finally:
        store.close()


@pytest.mark.parametrize(("name", "kind"), [
    ("tsconfig.json", "tsconfig"),
    ("package.json", "package"),
    ("pnpm-workspace.yaml", "workspace"),
])
def test_large_setting_file_is_not_read(tmp_path, monkeypatch, name, kind):
    # Every update checks every recorded setting, so a large one must stay cheap.
    def refuse(*_args, **_kwargs):
        raise AssertionError("a large setting file must not be parsed")

    for parts in ("_tsconfig_parts", "_manifest_parts", "_workspace_parts"):
        monkeypatch.setattr(js_config_scope, parts, refuse)
    monkeypatch.setattr(js_config_scope, "_MANIFEST_MAX_BYTES", 64)
    path = tmp_path / name
    path.write_text("{}" + " " * 100, encoding="utf-8")

    first = js_config_scope.fingerprint(path, kind)
    path.write_text("{}" + " " * 200, encoding="utf-8")

    assert first != js_config_scope.fingerprint(path, kind)


class _CountingConnection:
    """Counts the SQL statements that contain *marker*."""

    def __init__(self, conn: sqlite3.Connection, marker: str) -> None:
        self._conn = conn
        self._marker = marker
        self.count = 0

    def execute(self, sql: str, *args):
        if self._marker in sql:
            self.count += 1
        return self._conn.execute(sql, *args)


def test_one_folder_is_queried_once_however_many_names_lead_to_it(
    tmp_path, parsed, monkeypatch,
):
    repo = _workspace_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        aliases = {f"shared-{index}": "npm:@acme/shared@^1.0.0" for index in range(20)}
        _write(repo, "apps/docs/package.json", {"name": "@acme/docs", "dependencies": aliases})
        counting = _CountingConnection(store._conn, "target_qualified < ? AND kind IN")
        monkeypatch.setattr(store, "_conn", counting)

        js_config_scope.affected_files(store, repo, ["apps/docs/package.json"])

        # The shared folder, in at most four spellings; once, not once per name.
        assert 0 < counting.count <= 4
    finally:
        monkeypatch.undo()
        store.close()


def test_many_changed_names_reparse_the_folder_without_a_lookup_each(
    tmp_path, parsed, monkeypatch,
):
    repo = _workspace_repo(tmp_path)
    store = _build(repo, parsed)
    try:
        many = js_config_scope._MAX_CHANGED_NAMES + 1
        names = {f"dep-{index}": "^1.0.0" for index in range(many)}
        _write(repo, "apps/docs/package.json", {"name": "@acme/docs", "dependencies": names})
        counting = _CountingConnection(store._conn, "kind = 'IMPORTS_FROM' AND")
        monkeypatch.setattr(store, "_conn", counting)

        scope = js_config_scope.affected_files(store, repo, ["apps/docs/package.json"])

        assert counting.count == 0
        assert scope.files == {"apps/docs/src/page.ts"}
    finally:
        monkeypatch.undo()
        store.close()


@pytest.mark.parametrize("bad", [
    "packages: !!bool maybe\n",  # KeyError inside the loader
    "packages: !!timestamp soon\n",  # AttributeError inside the loader
])
def test_odd_workspace_yaml_is_invalid_and_the_rest_is_read(tmp_path, caplog, bad):
    _write(tmp_path, "pnpm-workspace.yaml", bad)
    _write(tmp_path, "package.json", {"name": "root"})
    _write(tmp_path, "tsconfig.json", {"compilerOptions": {"baseUrl": "."}})

    with caplog.at_level("WARNING", logger="code_review_graph.js_config_scope"):
        record = js_config_scope.read_settings(
            tmp_path, ["pnpm-workspace.yaml", "package.json", "tsconfig.json"],
        )

    assert record["pnpm-workspace.yaml"] == {"ws": "invalid"}
    assert record["package.json"]["name"] == "root"
    assert record["tsconfig.json"]["ts"] != "invalid"


@pytest.mark.parametrize("mode", UPDATE_MODES)
def test_odd_workspace_yaml_does_not_stop_an_update(tmp_path, parsed, mode):
    repo = _repo(tmp_path, {
        "package.json": {"name": "root", "private": True},
        "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n",
        "packages/a/package.json": {"name": "@acme/a"},
        "packages/a/src/index.ts": UTIL,
    })
    store = _build(repo, parsed)
    try:
        _write(repo, "pnpm-workspace.yaml", "packages: !!bool maybe\n")
        _write(repo, "packages/a/src/index.ts", OTHER_UTIL)
        if mode == "git":
            _git(repo, "commit", "-qam", "odd")

        _update(repo, store, mode, ["pnpm-workspace.yaml", "packages/a/src/index.ts"])

        record = js_config_scope.load_record(store)
        assert record["pnpm-workspace.yaml"] == {"ws": "invalid"}
        assert "packages/a/src/index.ts" in parsed.sources
    finally:
        store.close()
