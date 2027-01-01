"""Exercise Git snapshots with local repositories and the checkout's CLI."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def _disable_grammar() -> None:
    # Change only the spawned worker, not the parent that prewarms the parser.
    patch("code_review_graph.parser._load_tree_sitter_parser", return_value=None).start()


class GitSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.repo = self.home / "parent"
        self.repo.mkdir()
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("GIT_", "CRG_"))
        }
        self.env.update(
            HOME=str(self.home), CRG_HOME=str(self.home / "state"),
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
            GIT_ALLOW_PROTOCOL="file", CRG_SERIAL_PARSE="1",
        )
        self.git(self.repo, "init", "-b", "main")
        self.main = self.repo / "main.py"
        self.main.write_text("def first_parent():\n    return 1\n", encoding="utf-8")
        self.commit(self.repo, "initial parent")

    def git(self, path: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=Example", "-c", "user.email=example.invalid", *args],
            cwd=path, env=self.env, text=True, capture_output=True, check=True, timeout=10,
        ).stdout.strip()

    def commit(self, path: Path, message: str) -> str:
        self.git(path, "add", ".")
        self.git(path, "commit", "-m", message)
        return self.git(path, "rev-parse", "HEAD")

    def cli(self, *args: str, code: int = 0) -> str:
        result = subprocess.run(
            [sys.executable, "-B", "-P", "-m", "code_review_graph", *args,
             "--repo", str(self.repo)],
            cwd=self.home, env=self.env, text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, code, (args, result.stderr, result.stdout))
        return result.stderr if code else result.stdout

    def pins(self) -> tuple[str, str, str]:
        child = self.home / "child"
        child.mkdir()
        self.git(child, "init", "-b", "main")
        util = child / "util.py"
        util.write_text(
            "def old_function():\n    return 1\n\ndef caller():\n    return old_function()\n",
            encoding="utf-8",
        )
        c1 = self.commit(child, "old library")
        self.git(self.repo, "submodule", "add", "--name", "engine", str(child), "lib")
        p1 = self.commit(self.repo, "pin first library version")
        self.git(self.repo, "tag", "v1")
        lib = self.repo / "lib"
        util = lib / "util.py"
        util.write_text("def new_function():\n    return 2\n", encoding="utf-8")
        c2 = self.commit(lib, "rename function")
        self.commit(self.repo, "bump pin")
        self.main.write_text("def latest_parent():\n    return 3\n", encoding="utf-8")
        self.commit(self.repo, "parent-only change")
        util.write_text(util.read_text() + "\ndef dirty_only():\n    return 4\n", encoding="utf-8")
        self.main.write_text("def dirty_parent():\n    return 5\n", encoding="utf-8")
        return p1, c1, c2

    def state(self) -> tuple:
        return tuple(
            (self.git(repo, "rev-parse", "HEAD"), self.git(repo, "ls-files", "--stage"),
             self.git(repo, "status", "--porcelain"), (repo / path).read_bytes())
            for repo, path in [(self.repo, "main.py"), (self.repo / "lib", "util.py")]
        )

    def functions(self, path: Path) -> set[str]:
        db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            return {row[0] for row in db.execute("SELECT name FROM nodes WHERE kind='Function'")}
        finally:
            db.close()

    def test_parent_only(self) -> None:
        p1, c1, _ = self.pins()
        self.env["CRG_RECURSE_SUBMODULES"] = "1"
        (self.repo / "extra.py").write_text("def stray(): pass\n", encoding="utf-8")
        (self.repo / ".code-review-graphignore").write_text("main.py\n", encoding="utf-8")
        graph_dir = self.repo / ".code-review-graph"
        result = json.loads(self.cli("build", "--ref", "v1"))
        sid = result["snapshot_id"]
        self.assertRegex(sid, r"^[0-9a-f]{64}$")
        self.assertEqual(result["resolved_commit"], p1)
        self.assertEqual(result["submodules"], [{"path": "lib", "commit": c1, "expanded": False}])
        snapshot = graph_dir / "snapshots" / sid
        self.assertEqual(self.functions(snapshot / "graph.db"), {"first_parent"})
        self.assertFalse((graph_dir / "graph.db").exists())
        self.assertFalse((snapshot / "source" / "lib").exists())
        self.assertFalse((snapshot / "source" / "extra.py").exists())
        self.assertEqual(json.loads(self.cli("build", "--ref", p1)), result)
        self.assertEqual(json.loads(self.cli("status", "--snapshot", sid, "--json")), result)

    def test_read_by_id_after_ref_moves(self) -> None:
        p1, _, _ = self.pins()
        result = json.loads(self.cli("build", "--ref", "v1", "--submodules"))
        sid = result["snapshot_id"]
        self.git(self.repo, "tag", "-f", "v1", "HEAD")
        newer = json.loads(self.cli("build", "--ref", "v1", "--submodules"))
        self.assertNotEqual(sid, newer["snapshot_id"])
        self.assertNotEqual(p1, newer["resolved_commit"])
        # Reintroduce the old name, but not its caller, after both builds.
        (self.repo / "lib/util.py").write_text(
            "def old_function():\n    return 42\n", encoding="utf-8",
        )
        self.env["CRG_READ_ONLY"] = "1"
        snapshot = self.repo / ".code-review-graph" / "snapshots" / sid
        before = (snapshot / "graph.db").read_bytes()
        selector = ("--snapshot", sid)
        search = ("search", "old_function", "--include-source", *selector)
        hits = json.loads(self.cli(*search))
        self.assertEqual(hits["snapshot_id"], sid)
        hit = next(node for node in hits["results"] if node["name"] == "old_function")
        self.assertEqual(hit["source"], "def old_function():\n    return 1")
        self.assertEqual(hit["file_path"], "lib/util.py")
        calls = json.loads(self.cli("query", "callers_of", hit["qualified_name"], *selector))
        self.assertEqual(calls["snapshot_id"], sid)
        self.assertEqual([n["name"] for n in calls["results"]], ["caller"])
        self.assertEqual(calls["results"][0]["file_path"], "lib/util.py")
        self.assertEqual(calls["results"][0]["call_site"]["line"], 5)
        by_name = json.loads(self.cli("query", "callers_of", "old_function", *selector))
        self.assertEqual(by_name["results"], calls["results"])
        self.assertEqual(by_name["target"], "lib/util.py::old_function")
        self.assertIn("callers_of('lib/util.py::old_function')", by_name["summary"])
        self.cli("search", "no_such_symbol", *selector, "--detail-level", "terse", code=4)
        self.assertEqual(before, (snapshot / "graph.db").read_bytes())
        self.assertFalse((snapshot.parent.parent / "graph.db").exists())
        self.assertEqual(set(p.name for p in snapshot.iterdir()),
                         {"manifest.json", "source", "graph.db"})
        source = snapshot / "source/lib/util.py"
        source.write_text("def wrong(): pass\n", encoding="utf-8")
        self.assertIn("Snapshot source changed", self.cli(*search, code=1))
        source.unlink()
        self.assertIn("Invalid snapshot source", self.cli(*search, code=1))

    def test_nested_pins_and_unavailable_object(self) -> None:
        self.pins()
        leaf = self.home / "leaf"
        leaf.mkdir()
        self.git(leaf, "init", "-b", "main")
        (leaf / "leaf.py").write_text("def inner_function(): pass\n", encoding="utf-8")
        pinned = self.commit(leaf, "nested version")
        lib = self.repo / "lib"
        self.git(lib, "submodule", "add", "--name", "layer", str(leaf), "deps/nested")
        self.commit(lib, "pin nested version")
        self.commit(self.repo, "pin outer version")
        (self.repo / ".gitmodules").write_text("[not-the-committed-file]\n", encoding="utf-8")
        args = ("build", "--ref", "HEAD", "--submodules")
        direct = json.loads(self.cli(*args))
        nested = json.loads(self.cli(*args, "recursive"))
        self.assertNotEqual(direct["snapshot_id"], nested["snapshot_id"])
        base = self.repo / ".code-review-graph/snapshots"
        for result, expanded in ((direct, False), (nested, True)):
            self.assertEqual(result["submodules"][1], {
                "path": "lib/deps/nested", "commit": pinned, "expanded": expanded,
            })
            functions = self.functions(base / result["snapshot_id"] / "graph.db")
            self.assertEqual("inner_function" in functions, expanded)
        missing = "a" * len(pinned)
        self.git(lib, "update-index", "--cacheinfo", f"160000,{missing},deps/nested")
        self.git(lib, "commit", "-m", "reference a commit not in this clone")
        self.git(self.repo, "add", "lib")
        self.git(self.repo, "commit", "-m", "pin unavailable grandchild")
        self.cli(*args)
        before = set(base.iterdir())
        error = self.cli(*args, "recursive", code=1)
        self.assertIn("lib/deps/nested", error)
        self.assertIn(missing, error)
        self.assertEqual(before, set(base.iterdir()))

    def test_two_instances_one_commit(self) -> None:
        self.pins()
        self.git(self.repo, "submodule", "add", str(self.home / "child"), "other lib")
        self.git(self.repo / "lib", "checkout", "-f", "HEAD~1")
        self.commit(self.repo, "two mounts of the same commit")
        args = ("build", "--ref", "HEAD", "--submodule", "lib", "--submodule", "other lib")
        result = json.loads(self.cli(*args))
        self.assertEqual(len({link["commit"] for link in result["submodules"]}), 1)
        sid = result["snapshot_id"]
        query = ("query", "callers_of")
        selector = ("--snapshot", sid)
        ambiguous = json.loads(self.cli(*query, "old_function", *selector))
        self.assertEqual(ambiguous["status"], "ambiguous")
        self.cli(*query, "old_function", *selector, "--detail-level", "terse", code=3)
        for mount in ["lib", "other lib"]:
            path = f"{mount}/util.py"
            calls = json.loads(self.cli(*query, f"{path}::old_function", *selector))
            self.assertEqual([n["file_path"] for n in calls["results"]], [path])

    def test_snapshot_settings_and_recovery(self) -> None:
        from code_review_graph import snapshot_store, uncertainty

        self.main.write_text("def large_body():\n" + "    pass\n" * 80, encoding="utf-8")
        self.commit(self.repo, "long function")
        args = ("build", "--ref", "HEAD", "--skip-flows")
        self.assertEqual(self.cli(*args, "--quiet"), "")
        sid = json.loads(self.cli(*args))["snapshot_id"]
        self.assertEqual(self.cli("status", "--snapshot", sid, "--quiet"), "")
        result = json.loads(self.cli("search", "large_body", "--snapshot", sid, "--include-source"))
        hit = next(r for r in result["results"] if r["name"] == "large_body")
        self.assertTrue(hit["source_truncated"])
        self.assertLess(len(hit["source"].splitlines()), 81)
        store, root, identity = snapshot_store.open_snapshot(self.repo, sid)
        with store, patch.object(uncertainty, "_live_git_head") as live:
            self.assertEqual(uncertainty._staleness(store, root, None), (None, False))
            live.assert_not_called()
            self.assertIsNone(store._conn.execute("SELECT 1 FROM flows LIMIT 1").fetchone())
            self.assertIsNone(store._conn.execute("SELECT 1 FROM communities LIMIT 1").fetchone())
        for key in ["grammar", "parser_epoch", "version", "scan_depth", "scan_dirs",
                    "doc_links", "schema", "postprocess"]:
            self.assertIn(key, identity)
            self.assertNotEqual(snapshot_store._identifier({**identity, key: None}), sid)
        with patch.object(snapshot_store, "LATEST_VERSION", identity["schema"] + 1):
            with self.assertRaisesRegex(snapshot_store.SnapshotError, "incompatible"):
                snapshot_store.open_snapshot(self.repo, sid)
        # A stopped writer left a private directory but no publication record.
        folder = root.parent
        (folder / "manifest.json").unlink()
        self.assertIn("incomplete", self.cli(*args, code=1))
        folder.rename(self.home / "interrupted")
        self.assertEqual(json.loads(self.cli(*args))["snapshot_id"], sid)

    def test_equivalent_nested_scan_settings_reuse_a_snapshot(self) -> None:
        def build(value):
            self.env["CRG_NESTED_OUTPUT_SCAN"] = value
            return json.loads(self.cli("build", "--ref", "HEAD", "--skip-flows"))["snapshot_id"]

        self.assertEqual(build("0"), build(" False "))
        self.assertEqual(build("1"), build("yes"))

    def test_cache_configuration_and_incomplete_publication(self) -> None:
        folder = self.repo / "module"
        (folder / "vendor").mkdir(parents=True)
        (folder / "Cargo.toml").write_text('[package]\nname = "example"\n', encoding="utf-8")
        (folder / "vendor" / "extra.py").write_text("def extra(): pass\n", encoding="utf-8")
        self.commit(self.repo, "nested dependencies")
        args = ("build", "--ref", "HEAD", "--skip-flows")
        first = json.loads(self.cli(*args))["snapshot_id"]
        self.env["CRG_NESTED_OUTPUT_SCAN"] = "0"
        second = json.loads(self.cli(*args))["snapshot_id"]
        self.assertNotEqual(first, second)
        base = self.repo / ".code-review-graph/snapshots"
        self.assertNotIn("extra", self.functions(base / first / "graph.db"))
        self.assertIn("extra", self.functions(base / second / "graph.db"))
        graph = base / second / "graph.db"
        marker = graph.with_name("manifest.json")
        original = marker.read_bytes()
        marker.rename(marker.with_suffix(".tmp"))
        self.assertIn("incomplete", self.cli("status", "--snapshot", second, code=1))
        self.assertIn("incomplete", self.cli(*args, code=1))
        self.assertFalse(marker.exists())
        marker.write_bytes(original)
        graph.write_bytes((base / first / "graph.db").read_bytes())
        self.assertIn("metadata", self.cli("search", "extra", "--snapshot", second, code=1))
        self.assertFalse((base.parent / "graph.db").exists())

    def test_build_failure_cannot_publish(self) -> None:
        from code_review_graph.git_snapshot import SnapshotError
        from code_review_graph.snapshot_store import build_snapshot

        base = self.repo / ".code-review-graph/snapshots"
        with patch.dict(os.environ, self.env, clear=True):
            with patch("code_review_graph.python_resolver.resolve_python_imports",
                       side_effect=RuntimeError("resolver fault")):
                with self.assertRaisesRegex(SnapshotError, "resolver"):
                    build_snapshot(self.repo, "HEAD", "none", "minimal")
            self.assertEqual(list(base.glob("*/manifest.json")), [])
            with patch("code_review_graph.search.rebuild_fts_index",
                       side_effect=sqlite3.OperationalError("index fault")):
                with self.assertRaisesRegex(SnapshotError, "postprocessing"):
                    build_snapshot(self.repo, "HEAD", "none", "minimal")
            self.assertEqual(list(base.glob("*/manifest.json")), [])
            build_snapshot(self.repo, "HEAD", "none", "minimal")
            self.assertEqual(len(list(base.glob("*/manifest.json"))), 1)

    def test_resolver_warnings_are_fatal_only_for_snapshots(self) -> None:
        from code_review_graph import incremental
        from code_review_graph.git_snapshot import SnapshotError
        from code_review_graph.graph import GraphStore

        with GraphStore(self.home / "test.db") as store:
            for run, target, failure in [
                (incremental._run_python_resolver, "python_resolver.resolve_python_imports",
                 RuntimeError("resolver fault")),
                (incremental._run_helm_resolver, "helm.resolve_helm_values",
                 sqlite3.OperationalError("resolver fault")),
            ]:
                with self.subTest(target=target), patch(
                    "code_review_graph." + target, side_effect=failure,
                ):
                    store.snapshot_id = None
                    with self.assertLogs(incremental.logger, level="WARNING") as logged:
                        self.assertIsNone(run(store))
                    self.assertIn("resolver fault", logged.output[0])
                    store.snapshot_id = "a" * 64
                    with self.assertRaisesRegex(SnapshotError, "resolver fault"):
                        run(store)

    def test_missing_grammar_prevents_publication(self) -> None:
        from code_review_graph.git_snapshot import SnapshotError
        from code_review_graph.snapshot_store import build_snapshot

        for i in range(10):
            (self.repo / f"item{i}.py").write_text("def f(): pass\n", encoding="utf-8")
        self.commit(self.repo, "enough inputs for parallel parsing")
        self.cli("build", "--skip-flows")
        data = self.repo / ".code-review-graph"
        ordinary = (data / "graph.db").read_bytes()
        for serial in ["1", "0"]:
            with self.subTest(serial=serial), patch.dict(os.environ, self.env, clear=True):
                os.environ.update(CRG_SERIAL_PARSE=serial, CRG_PARSE_EXECUTOR="thread")
                with patch(
                    "code_review_graph.parser._load_tree_sitter_parser", return_value=None,
                ) as load:
                    with self.assertRaisesRegex(SnapshotError, "grammar"):
                        level = "full" if serial == "1" else "minimal"
                        build_snapshot(self.repo, "HEAD", "none", level)
                    self.assertTrue(load.called)
                self.assertEqual(list(data.glob("snapshots/*/manifest.json")), [])
                self.assertEqual((data / "graph.db").read_bytes(), ordinary)
        result = json.loads(self.cli("build", "--ref", "HEAD", "--skip-flows"))
        self.assertEqual(result["files_count"], 11)

    def test_cli_reports_build_and_cleanup_failures_together(self) -> None:
        import io
        from contextlib import redirect_stderr

        from code_review_graph.cli import main
        from code_review_graph.git_snapshot import GitSnapshot, SnapshotError

        stderr = io.StringIO()
        argv = ["crg", "build", "--repo", str(self.repo), "--ref", "HEAD"]
        with patch.dict(os.environ, self.env, clear=True), patch.object(sys, "argv", argv), patch(
            "code_review_graph.snapshot_store.shutil",
        ) as cleanup, patch.object(
            GitSnapshot, "materialize", side_effect=SnapshotError("missing blob"),
        ), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            cleanup.rmtree.side_effect = OSError("cleanup denied")
            main()
        self.assertEqual(error.exception.code, 1)
        self.assertRegex(stderr.getvalue(), r"missing blob.*[0-9a-f]{64}.*cleanup denied")

    def test_cleanup_error_keeps_original_failure(self) -> None:
        from code_review_graph.git_snapshot import SnapshotError
        from code_review_graph.snapshot_store import build_snapshot

        with patch.dict(os.environ, self.env, clear=True), patch(
            "code_review_graph.git_snapshot.GitSnapshot.materialize",
            side_effect=SnapshotError("incomplete object"),
        ), patch("code_review_graph.snapshot_store.shutil") as cleanup:
            cleanup.rmtree.side_effect = OSError("cleanup denied")
            with self.assertRaisesRegex(SnapshotError, "incomplete object") as error:
                build_snapshot(self.repo, "HEAD", "none", "minimal")
            cleanup.rmtree.assert_called_once()
        self.assertIn("cleanup denied", str(error.exception.__notes__))
        base = self.repo / ".code-review-graph/snapshots"
        self.assertEqual(list(base.glob("*/manifest.json")), [])
        self.assertIn("incomplete", self.cli("build", "--ref", "HEAD", "--skip-flows", code=1))

    def test_concurrent_first_writers_see_a_complete_ignore_file(self) -> None:
        from code_review_graph import incremental
        from code_review_graph.snapshot_store import build_snapshot

        base = self.repo / ".code-review-graph/snapshots"
        original = incremental.open_no_follow
        other = []

        def open_file(path, *args, **kwargs):
            fd = original(path, *args, **kwargs)
            if Path(path).name == ".gitignore" and not other:
                # Let another build finish while this writer has yet to write a byte.
                try:
                    with patch.object(incremental, "open_no_follow", original):
                        other.append(build_snapshot(self.repo, "HEAD", "direct", "minimal"))
                except BaseException:
                    os.close(fd)
                    raise
            return fd

        with patch.dict(os.environ, self.env, clear=True), patch.object(
            incremental, "open_no_follow", side_effect=open_file,
        ):
            result = build_snapshot(self.repo, "HEAD", "none", "minimal")
        self.assertNotEqual(other[0]["snapshot_id"], result["snapshot_id"])
        self.assertEqual(len(list(base.glob("*/manifest.json"))), 2)
        self.assertEqual((base / ".gitignore").read_text().splitlines()[-1], "*")

    def test_snapshot_root_spelling_does_not_change_ownership(self) -> None:
        from code_review_graph.snapshot_store import build_snapshot, snapshot_status
        from code_review_graph.tools.query import semantic_search_nodes

        relative = Path(os.path.relpath(self.repo))
        with patch.dict(os.environ, self.env, clear=True):
            result = build_snapshot(relative, "HEAD", "none", "minimal")
            sid = result["snapshot_id"]
            self.assertEqual(snapshot_status(self.repo, sid), result)
            answer = semantic_search_nodes("first_parent", repo_root=str(relative), snapshot_id=sid)
            self.assertEqual(answer["results"][0]["file_path"], "main.py")

    def test_tree_and_batch_boundaries(self) -> None:
        from code_review_graph.git_snapshot import (
            Blob,
            GitSnapshot,
            SnapshotError,
            _path,
            _Repository,
        )

        head = self.git(self.repo, "rev-parse", "HEAD")
        repo = _Repository(self.repo, self.repo / ".git", head, "lib")
        for ancestors in [(head,), ("other",) * 33]:
            with self.assertRaisesRegex(SnapshotError, "Cyclic or deep"):
                GitSnapshot(head, "recursive")._visit(repo, ancestors)
        for name in ("/root", "./a", "a/../b", ".Git/config", "a\\b", "//host/share", "a::b"):
            with self.assertRaisesRegex(SnapshotError, "Unsupported Git path"):
                _path(name)

        oid = self.git(self.repo, "rev-parse", "HEAD:main.py")
        body = self.main.read_bytes()
        item = Blob("main.py", "100644", oid, len(body))
        frame = f"{oid} blob {len(body)}\n".encode() + body + b"\n"
        for bad in [frame[:-1], frame.replace(body, b"x" * len(body)), frame + b"extra"]:
            with patch.object(_Repository, "read", return_value=bad):
                with self.assertRaises(SnapshotError):
                    list(repo.blobs([item]))
        for count, limit, sizes in [(1025, 8 * 1024 * 1024, [1024, 1]),
                                    (3, 2 * len(body), [2, 1]), (2, 1, [1, 1])]:
            batches = []

            def reply(*args, data):
                batches.append(len(data.splitlines()))
                return frame * batches[-1]

            with patch.object(_Repository, "read", side_effect=reply), patch(
                "code_review_graph.git_snapshot._BATCH_BYTES", limit,
            ):
                self.assertEqual(list(repo.blobs([item] * count)), [(item, body)] * count)
            self.assertEqual(batches, sizes)

    def test_invalid_utf8_reports_the_source_commit(self) -> None:
        from code_review_graph.git_snapshot import SnapshotError, _Repository

        head = self.git(self.repo, "rev-parse", "HEAD")
        repo = _Repository(self.repo, self.repo / ".git", head, "")
        for operation, raw in [
            (repo.entries, b"100644 blob " + b"0" * 40 + b" 2\tbad-\xff.py\0"),
            (repo.modules, b"submodule.x.path\nbad-\xff\0"),
        ]:
            with self.subTest(operation=operation.__name__), patch.object(
                _Repository, "read", return_value=raw,
            ):
                with self.assertRaisesRegex(SnapshotError, head):
                    list(operation())

    def test_invalid_module_configuration_identifies_mount_and_pin(self) -> None:
        _, _, pin = self.pins()
        config = self.repo / ".gitmodules"
        for name in ("bad::name", None):
            with self.subTest(name=name):
                if name is None:
                    config.unlink()
                else:
                    config.write_text(f'[submodule "{name}"]\npath = lib\n', encoding="utf-8")
                self.git(self.repo, "add", "--", ".gitmodules")
                self.git(self.repo, "commit", "-m", "invalid module configuration")
                error = self.cli("build", "--ref", "HEAD", "--submodules", code=1)
                self.assertIn(f"Invalid .gitmodules for 'lib' at {pin}", error)
                if name is not None:
                    self.assertIn(f"Unsupported Git path: 'modules/{name}'", error)
                self.assertFalse((self.repo / ".code-review-graph/snapshots").exists())

    def test_unavailable_module_at_boundary(self) -> None:
        p1, c1, _ = self.pins()
        self.git(self.repo, "submodule", "deinit", "-f", "lib")
        args = ("build", "--ref", p1)
        self.cli(*args, "--submodule", "lib")
        module = self.repo / ".git/modules/engine"
        module.rename(self.home / "absent")
        result = json.loads(self.cli(*args))
        self.assertEqual(result["submodules"], [{"path": "lib", "commit": c1, "expanded": False}])
        message = self.cli(*args, "--submodules", code=1)
        self.assertIn("lib", message)
        self.assertIn(c1, message)

    def test_snapshot_requires_a_verified_index_even_when_worktree_can_continue(self) -> None:
        from code_review_graph import data_links
        from code_review_graph.errors import DataFolderError
        from code_review_graph.snapshot_store import build_snapshot

        data = self.repo / ".code-review-graph"
        data.mkdir()
        original = data_links.run_git
        with patch.dict(os.environ, self.env, clear=True):
            for failure in (OSError("unavailable"), subprocess.CompletedProcess([], 128)):
                with self.subTest(failure=failure):
                    def fail_listing(args, **kwargs):
                        if args[0] != "ls-files":
                            return original(args, **kwargs)
                        if isinstance(failure, OSError):
                            raise failure
                        return failure

                    with patch.object(data_links, "run_git", side_effect=fail_listing) as git:
                        data_links.check_default_data_dir(self.repo, data)
                        self.assertEqual(git.call_args.args[0][0], "ls-files")
                        with self.assertRaisesRegex(DataFolderError, "could not verify"):
                            build_snapshot(self.repo, "HEAD", "none", "minimal")
                    self.assertFalse((data / "snapshots").exists())
            result = build_snapshot(self.repo, "HEAD", "none", "minimal")
            marker = data / "snapshots" / result["snapshot_id"] / "manifest.json"
            self.assertTrue(marker.is_file())

    def test_git_overrides_cannot_hide_tracked_cache_files(self) -> None:
        data = self.repo / ".code-review-graph"
        data.mkdir()
        (data / "ordinary.txt").write_text("keep\n", encoding="utf-8")
        self.commit(self.repo, "tracked project data, not a private cache")
        self.env["GIT_INDEX_FILE"] = str(self.home / "no-index")
        message = self.cli("build", "--ref", "HEAD", code=1)
        self.assertIn("tracks files", message)
        self.assertNotIn("CRG_DATA_DIR", message)
        self.assertFalse((data / "snapshots").exists())

    def test_empty_tree_symlinks_and_git_overrides(self) -> None:
        self.git(self.repo, "rm", "main.py")
        empty = self.commit(self.repo, "empty tree")
        self.main.write_text("def committed(): pass\n", encoding="utf-8")
        self.main.chmod(0o755)
        if os.name != "nt":
            (self.repo / "alias.py").symlink_to("main.py")
        head = self.commit(self.repo, "script and alias")
        self.git(self.repo, "replace", empty, head)
        self.env.update(GIT_DIR=str(self.home / "unrelated"), CRG_DATA_DIR=str(self.home / "out"))
        result = json.loads(self.cli("build", "--ref", empty))
        self.assertEqual(result["files_count"], 0)
        self.assertEqual(result["resolved_commit"], empty)
        second = json.loads(self.cli("build", "--ref", "HEAD"))
        path = self.repo / ".code-review-graph/snapshots" / second["snapshot_id"]
        self.assertEqual(self.functions(path / "graph.db"), {"committed"})
        self.assertFalse((path / "source/main.py").stat().st_mode & 0o111)
        self.assertFalse(os.path.lexists(path / "source/alias.py"))
        self.assertFalse((self.home / "out").exists())

    def test_only_the_reserved_snapshot_subtree_rejects_worktree_storage(self) -> None:
        from code_review_graph.data_links import refuse_snapshot_data_dir
        from code_review_graph.errors import DataFolderError

        data = self.repo / ".code-review-graph"
        for path in (data / "snapshots", data / "Snapshots" / "id" / "source"):
            with self.assertRaises(DataFolderError):
                refuse_snapshot_data_dir(path)
        refuse_snapshot_data_dir(self.repo / "snapshots")
        refuse_snapshot_data_dir(data / "snapshots-backup")

    def test_read_only_snapshot_cannot_be_used_as_a_worktree_database(self) -> None:
        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        path = self.repo / ".code-review-graph/snapshots" / sid
        db = path / "graph.db"
        original = db.read_bytes()
        self.main.write_text("def local_only(): pass\n", encoding="utf-8")
        self.env["CRG_DATA_DIR"] = str(path)
        self.assertIn("snapshot", self.cli("build", code=1).lower())
        self.assertEqual(db.read_bytes(), original)
        self.assertEqual(self.functions(db), {"first_parent"})

    def test_refusals_do_not_create_graph_state(self) -> None:
        self.cli("build", "--submodules", code=2)
        self.cli("build", "--ref", "HEAD", "--submodule", "lib", "--submodules", code=2)
        self.cli("build", "--ref", "HEAD", "--data-dir", str(self.home / "cache"), code=2)
        self.cli("build", "--ref", "HEAD", "--submodule", "bad-path", code=1)
        self.cli("build", "--ref", "missing-version", code=1)
        self.cli("status", "--snapshot", "../not-an-id", code=1)
        self.cli("search", "f", "--snapshot", "a" * 64, code=1)
        self.env["CRG_READ_ONLY"] = "1"
        self.assertIn("READ_ONLY", self.cli("build", "--ref", "HEAD", code=1))
        self.assertFalse((self.repo / ".code-review-graph").exists())
        self.assertFalse((self.home / "cache").exists())
        self.assertFalse((self.home / "state/registry.json").exists())

    def test_snapshot_options_are_checked_before_data_directory_selection(self) -> None:
        reserved = self.repo / ".code-review-graph/snapshots/pending"
        for command in [("build", "--ref", "HEAD"), ("status", "--snapshot", "a" * 64)]:
            with self.subTest(command=command):
                error = self.cli(*command, "--data-dir", str(reserved), code=2)
                self.assertIn("--data-dir", error)
        for option in ["--follow-symlinks", "--enrich", "--skip-postprocess", "--wait"]:
            with self.subTest(option=option):
                self.assertIn("--ref", self.cli("build", "--ref", "HEAD", option, code=2))
        self.assertIn("--ref", self.cli(
            "build", "--ref", "HEAD", "--embedding-provider", "local",
            "--embedding-model", "example", code=2,
        ))
        for args in [(), ("--snapshot", "a" * 64, "--detail-level", "terse")]:
            self.assertIn("--include-source", self.cli(
                "search", "x", "--include-source", *args, code=2,
            ))
        self.assertFalse(reserved.parent.parent.exists())
        self.assertFalse((self.home / "state/registry.json").exists())

    def test_snapshot_read_from_subdirectory(self) -> None:
        self.main.write_text("def live_only(): pass\n", encoding="utf-8")
        self.cli("build", "--skip-flows")
        working = self.repo / ".code-review-graph/graph.db"
        self.assertEqual(self.functions(working), {"live_only"})
        before = working.read_bytes()
        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        self.repo = self.repo / "pkg"
        self.repo.mkdir()
        for args in [("status",), ("query", "callers_of", "first_parent"),
                     ("query", "file_summary", "main.py"), ("search", "first_parent")]:
            with self.subTest(command=args):
                answer = json.loads(self.cli(*args, "--snapshot", sid))
                self.assertEqual(answer["snapshot_id"], sid)
                if args[0] == "search" or "file_summary" in args:
                    names = {row["name"] for row in answer["results"]}
                    self.assertIn("first_parent", names)
                    self.assertNotIn("live_only", names)
        for args in [("status",), ("query", "file_summary", "main.py"),
                     ("search", "first_parent")]:
            with self.subTest(command=args, snapshot=""):
                error = self.cli(*args, "--snapshot", "", code=1)
                self.assertIn("snapshot identifier", error)
        self.assertFalse((self.repo / ".code-review-graph").exists())
        self.assertEqual(working.read_bytes(), before)

    @unittest.skipIf(os.name == "nt", "requires symlink creation")
    def test_imports_do_not_depend_on_links_outside_the_source_tree(self) -> None:
        from code_review_graph.parser import CodeParser

        source = self.repo / "source"
        source.mkdir()
        entry = source / "app.ts"
        target = source / "target.ts"
        target.write_text("export const x = 1;\n", encoding="utf-8")
        (source / "tsconfig.json").write_text(json.dumps({
            "compilerOptions": {"paths": {"alias": ["../external.ts"]}},
        }), encoding="utf-8")
        entry.write_text('import { x } from "../external.ts";\n', encoding="utf-8")

        def imports() -> list[str]:
            parser = CodeParser(source, snapshot=True)
            _, edges = parser.parse_bytes(entry, entry.read_bytes())
            return [edge.target for edge in edges if edge.kind == "IMPORTS_FROM"]

        original = imports()
        self.assertTrue(original)
        (self.repo / "external.ts").symlink_to(target)
        with self.subTest(kind="graph"):
            self.assertEqual(imports(), original)
        parser = CodeParser(source, snapshot=True)
        self.assertEqual(parser._resolve_module_to_file(
            "./target", str(entry), "typescript",
        ), target.as_posix())
        for language, name, suffix in [
            ("typescript", "alias", ".ts"), ("dart", "../outside.dart", ".dart"),
            ("java", "Outside", ".java"), ("kotlin", "Outside", ".kt"),
        ]:
            with self.subTest(language=language):
                if language != "typescript":
                    outside = "Outside" if name == "Outside" else "outside"
                    inner = source / ("internal" + suffix)
                    inner.touch()
                    (self.repo / (outside + suffix)).symlink_to(inner)
                self.assertIsNone(parser._resolve_module_to_file(name, str(entry), language))

    @unittest.skipIf(os.name == "nt", "requires symlink creation")
    def test_composer_mapping_must_start_inside_snapshot(self) -> None:
        from code_review_graph.parser import CodeParser

        source = self.repo / "source"
        lib = source / "lib"
        lib.mkdir(parents=True)
        target = lib / "Item.php"
        target.write_text("<?php class Item {}", encoding="utf-8")
        (self.repo / "external").symlink_to(lib, target_is_directory=True)
        manifest = json.dumps({
            "autoload": {"psr-4": {"Local\\": "lib", "Outer\\": "../external"}},
        })
        entry = str(source / "app.php")
        for first in (False, True):
            with self.subTest(snapshot_first=first):
                # Change the cache key (file size) between pairs, not between reads.
                contents = manifest + ("\n" if first else "")
                (source / "composer.json").write_text(contents, encoding="utf-8")
                for snapshot in (first, not first):
                    parser = CodeParser(source, snapshot=snapshot)
                    mappings = dict(parser._find_php_composer_psr4(lib, source))
                    self.assertEqual(mappings["Local"], (str(lib),))
                    self.assertEqual(mappings.get("Outer", ()), () if snapshot else (str(lib),))
                    local = parser._resolve_module_to_file(r"Local\Item", entry, "php")
                    outer = parser._resolve_module_to_file(r"Outer\Item", entry, "php")
                    self.assertEqual(local, target.as_posix())
                    self.assertEqual(outer, None if snapshot else target.as_posix())

    def test_dart_package_lookup_stops_at_snapshot_root(self) -> None:
        from code_review_graph.parser import CodeParser

        source = self.repo / "source"
        source.mkdir()
        entry = source / "main.dart"
        entry.write_text('import "package:example/helper.dart";\n', encoding="utf-8")
        outer = self.repo / "pubspec.yaml"
        outer.write_text("name: example\n", encoding="utf-8")
        for root in (self.repo, source):
            (root / "lib").mkdir()
            (root / "lib/helper.dart").write_text("int value() => 1;\n", encoding="utf-8")

        def imports(*, snapshot: bool) -> list[str]:
            parser = CodeParser(source, snapshot=snapshot)
            _, edges = parser.parse_bytes(entry, entry.read_bytes())
            return [edge.target for edge in edges if edge.kind == "IMPORTS_FROM"]

        # A discarded target alone would not prove that the manifest went unread.
        with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read:
            self.assertEqual(imports(snapshot=False), [(self.repo / "lib/helper.dart").as_posix()])
            self.assertIn(outer, [call.args[0] for call in read.call_args_list])
            read.reset_mock()
            self.assertEqual(imports(snapshot=True), ["package:example/helper.dart"])
            self.assertNotIn(outer, [call.args[0] for call in read.call_args_list])
            outer.rename(source / "pubspec.yaml")
            self.assertEqual(imports(snapshot=True), [(source / "lib/helper.dart").as_posix()])

    def test_nested_tsconfig_inheritance_and_dependency_scan_stop_at_the_same_root(self) -> None:
        from code_review_graph.tsconfig_resolver import TsconfigResolver

        outside = self.home / "outside.json"
        outside.write_text('{"compilerOptions":{"verbatimModuleSyntax":true}}', encoding="utf-8")
        base = self.repo / "base.json"
        base.write_text(json.dumps({
            "extends": "../outside.json", "compilerOptions": {"paths": {"local": ["./lib"]}},
        }), encoding="utf-8")
        target = self.repo / "lib.ts"
        target.touch()
        config = self.repo / "tsconfig.json"
        config.write_text('{"extends":"./base.json"}', encoding="utf-8")
        entry = str(self.repo / "app.ts")
        for boundary in (None, self.repo):
            with self.subTest(boundary=boundary):
                resolver = TsconfigResolver(boundary)
                self.assertEqual(resolver.resolve_alias("local", entry), str(target))
                self.assertEqual(resolver.keeps_empty_imports(entry), boundary is None)
                expected = (str(config), str(base))
                if boundary is None:
                    expected += (str(outside),)
                self.assertEqual(resolver.files_read_by(config), expected)
                self.assertEqual(resolver.config_files_for(entry), (str(self.repo), expected))

    def test_snapshot_base_url_fallback_does_not_escape_the_source_root(self) -> None:
        from code_review_graph.tsconfig_resolver import TsconfigResolver

        root = self.repo / "source"
        root.mkdir()
        local = root / "local.ts"
        local.touch()
        outside = self.repo / "external.ts"
        outside.touch()
        config = root / "tsconfig.json"
        importer = str(root / "app.ts")
        for base in (".", ".."):
            config.write_text(json.dumps({"compilerOptions": {"baseUrl": base}}), encoding="utf-8")
            for boundary in (None, root):
                with self.subTest(base=base, boundary=boundary):
                    resolver = TsconfigResolver(boundary)
                    if base == ".":
                        self.assertEqual(resolver.resolve_alias("local", importer), str(local))
                    else:
                        expected = str(outside) if boundary is None else None
                        self.assertEqual(resolver.resolve_alias("external", importer), expected)

    @unittest.skipIf(os.name == "nt", "requires symlink creation")
    def test_snapshot_base_url_rejects_resolved_paths_outside_the_root(self) -> None:
        from code_review_graph.tsconfig_resolver import TsconfigResolver

        root = self.repo / "source"
        root.mkdir()
        outside = self.repo / "outside"
        outside.mkdir()
        target = outside / "item.ts"
        target.touch()
        (root / "linked").symlink_to(outside, target_is_directory=True)
        (root / "tsconfig.json").write_text(
            '{"compilerOptions":{"baseUrl":"."}}', encoding="utf-8",
        )
        importer = str(root / "app.ts")
        self.assertEqual(
            TsconfigResolver().resolve_alias("linked/item", importer), str(target),
        )
        self.assertIsNone(TsconfigResolver(root).resolve_alias("linked/item", importer))

    def test_ancestor_typescript_config_is_not_part_of_a_snapshot(self) -> None:
        (self.repo / "lib.ts").write_text("export type T = number;\n", encoding="utf-8")
        (self.repo / "a.ts").write_text('import { type T } from "./lib";\n', encoding="utf-8")
        self.commit(self.repo, "no tracked TypeScript config")
        config = self.repo / "tsconfig.json"
        config.write_text('{"compilerOptions":{"verbatimModuleSyntax":true}}', encoding="utf-8")

        def import_context() -> str | None:
            sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
            db = self.repo / ".code-review-graph/snapshots" / sid / "graph.db"
            connection = sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)
            try:
                rows = connection.execute(
                    "SELECT target_qualified, extra FROM edges WHERE kind='IMPORTS_FROM'"
                ).fetchall()
            finally:
                connection.close()
            # Both are imports. Only the committed config makes this a runtime edge.
            self.assertEqual([Path(r[0]).name for r in rows], ["lib.ts"])
            return json.loads(rows[0][1]).get("import_context")

        self.assertEqual(import_context(), "type_only")
        self.commit(self.repo, "record TypeScript config")
        self.assertIsNone(import_context())
        config.write_text('{"extends":"../../../../config.json"}', encoding="utf-8")
        self.commit(self.repo, "external config is not a snapshot input")
        (self.repo / "config.json").write_text(
            '{"compilerOptions":{"verbatimModuleSyntax":true}}', encoding="utf-8",
        )
        self.assertEqual(import_context(), "type_only")

    def test_parallel_parser_keeps_snapshot_boundary(self) -> None:
        for i in range(10):
            (self.repo / f"util{i}.py").write_text(f"def func_{i}(): pass\n", encoding="utf-8")
        self.env.update(CRG_SERIAL_PARSE="0", CRG_PARSE_WORKERS="1", CRG_PARSE_EXECUTOR="thread")
        self.test_ancestor_typescript_config_is_not_part_of_a_snapshot()

    def test_process_pool_keeps_snapshot_boundary(self) -> None:
        from concurrent.futures import ProcessPoolExecutor

        from code_review_graph.snapshot_store import build_snapshot

        for i in range(10):
            (self.repo / f"util{i}.py").write_text(f"def func_{i}(): pass\n", encoding="utf-8")
        self.commit(self.repo, "parallel inputs")
        self.env.update(CRG_SERIAL_PARSE="0", CRG_PARSE_EXECUTOR="process")
        with patch.dict(os.environ, self.env, clear=True), patch(
            "concurrent.futures.ProcessPoolExecutor", wraps=ProcessPoolExecutor,
        ) as pool:
            result = build_snapshot(self.repo, "HEAD", "none", "minimal")
            pool.assert_called_once()
        self.assertEqual(result["files_count"], 11)
        self.test_ancestor_typescript_config_is_not_part_of_a_snapshot()

    def test_missing_grammar_in_process_worker(self) -> None:
        from concurrent.futures import ProcessPoolExecutor

        from code_review_graph.git_snapshot import SnapshotError
        from code_review_graph.snapshot_store import build_snapshot

        for i in range(10):
            (self.repo / f"util{i}.py").write_text(f"def func_{i}(): pass\n", encoding="utf-8")
        self.commit(self.repo, "worker inputs")
        self.env.update(CRG_SERIAL_PARSE="0", CRG_PARSE_EXECUTOR="process")
        with patch.dict(os.environ, self.env, clear=True), patch(
            "concurrent.futures.ProcessPoolExecutor",
            side_effect=lambda **kw: ProcessPoolExecutor(initializer=_disable_grammar, **kw),
        ) as pool:
            with self.assertRaisesRegex(SnapshotError, "grammar"):
                build_snapshot(self.repo, "HEAD", "none", "minimal")
            pool.assert_called_once()
        base = self.repo / ".code-review-graph/snapshots"
        self.assertEqual(list(base.glob("*/manifest.json")), [])

    def test_linked_checkout_without_path_format_option(self) -> None:
        from code_review_graph import git_snapshot

        self.pins()
        linked = self.home / "linked"
        self.git(self.repo, "worktree", "add", "--detach", str(linked), "v1")
        original = git_snapshot._git

        def older_git(root, *args, **kwargs):
            if "--path-format=absolute" in args:
                raise git_snapshot.SnapshotError("unsupported option")
            if "--git-common-dir" in args:
                return os.fsencode(os.path.relpath(self.repo / ".git", root)) + b"\n"
            return original(root, *args, **kwargs)

        with patch.object(git_snapshot, "_git", side_effect=older_git):
            snapshot = git_snapshot.resolve_snapshot(linked, "v1", "direct")
        self.assertIn("lib/util.py", [blob.path for blob in snapshot.files])

    def test_linked_checkout_reads_common_module_objects(self) -> None:
        p1, c1, _ = self.pins()
        linked = self.home / "review"
        self.git(self.repo, "worktree", "add", "--detach", str(linked), p1)
        module = self.repo / ".git/modules/engine"
        self.repo = linked
        args = ("build", "--ref", "HEAD", "--submodules")
        absent = module.rename(self.home / "absent")
        self.assertIn(f"Missing local module 'lib' at {c1}", self.cli(*args, code=1))
        self.assertFalse((linked / ".code-review-graph/snapshots").exists())
        absent.rename(module)
        result = json.loads(self.cli(*args))
        self.assertEqual(result["submodules"], [{"path": "lib", "commit": c1, "expanded": True}])
        self.assertFalse((linked / "lib/util.py").exists())

    def test_invalid_manifest_stops_before_opening_the_database(self) -> None:
        from code_review_graph import snapshot_store

        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        marker = self.repo / ".code-review-graph/snapshots" / sid / "manifest.json"
        record = json.loads(marker.read_bytes())
        identity = record["identity"]
        invalid = ({"complete": False}, {"identity": {**identity, "resolved_commit": "0" * 40}})
        for change in invalid:
            with self.subTest(field=next(iter(change))), patch.object(
                snapshot_store, "GraphStore",
            ) as db:
                marker.write_text(json.dumps({**record, **change}), encoding="utf-8")
                with self.assertRaisesRegex(snapshot_store.SnapshotError, "incompatible"):
                    snapshot_store.open_snapshot(self.repo, sid)
                db.assert_not_called()
        marker.write_text(json.dumps(record), encoding="utf-8")
        with patch.object(snapshot_store, "_SNAPSHOT_FORMAT", identity["format"] + 1):
            with self.assertRaisesRegex(snapshot_store.SnapshotError, "incompatible"):
                snapshot_store.open_snapshot(self.repo, sid)
        self.assertEqual(snapshot_store.snapshot_status(self.repo, sid)["snapshot_id"], sid)

    def test_snapshot_rejects_sidecars_and_foreign_ownership(self) -> None:
        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        folder = self.repo / ".code-review-graph/snapshots" / sid
        marker = folder / "manifest.json"
        self.assertIn("files", json.loads(marker.read_bytes())["identity"])
        db = folder / "graph.db"
        link = self.home / "second-name.db"
        os.link(db, link)
        self.assertIn("missing or linked", self.cli("status", "--snapshot", sid, code=1))
        db.unlink()
        self.assertIn("missing or linked", self.cli("status", "--snapshot", sid, code=1))
        link.rename(db)
        self.assertEqual(json.loads(self.cli("status", "--snapshot", sid))["snapshot_id"], sid)
        sidecar = folder / "graph.db-wal"
        sidecar.touch()
        self.assertIn("Unfinished", self.cli("status", "--snapshot", sid, code=1))
        self.assertTrue(sidecar.exists())
        sidecar.unlink()
        from code_review_graph.graph import GraphStore

        with GraphStore(folder / "graph.db") as store:
            store.set_metadata("snapshot_owner", str(self.home / "other"))
        self.assertIn("metadata", self.cli("status", "--snapshot", sid, code=1))

    def test_embedded_module_and_failed_build_leave_both_checkouts_alone(self) -> None:
        p1, c1, _ = self.pins()
        child = self.repo / "lib"
        (child / ".git").unlink()
        (self.repo / ".git/modules/engine").rename(child / ".git")
        self.git(self.repo, "config", "--file", str(child / ".git/config"),
                 "--unset", "core.worktree")
        self.cli("build", "--skip-flows")
        graph = self.repo / ".code-review-graph/graph.db"
        before = self.state(), graph.read_bytes()
        result = json.loads(self.cli("build", "--ref", p1, "--submodules"))
        self.assertEqual(result["submodules"][0]["commit"], c1)
        self.cli("build", "--ref", p1, "--submodule", "absent", code=1)
        self.assertEqual((self.state(), graph.read_bytes()), before)

    def test_reader_and_second_writer_refuse_unpublished_graph(self) -> None:
        from code_review_graph.git_snapshot import GitSnapshot, SnapshotError
        from code_review_graph.snapshot_store import build_snapshot, snapshot_status

        original = GitSnapshot.materialize
        seen = []

        def during_build(snapshot, root):
            original(snapshot, root)
            seen.append(root.parent.name)
            with self.assertRaisesRegex(SnapshotError, "incomplete"):
                snapshot_status(self.repo, seen[0])
            with self.assertRaisesRegex(SnapshotError, "incomplete"):
                build_snapshot(self.repo, "HEAD", "none", "minimal")
            self.assertTrue((root / "main.py").is_file())

        with patch.dict(os.environ, self.env, clear=True), patch.object(
            GitSnapshot, "materialize", during_build,
        ):
            result = build_snapshot(self.repo, "HEAD", "none", "minimal")
            self.assertEqual(seen, [result["snapshot_id"]])
            self.assertEqual(build_snapshot(self.repo, "HEAD", "none", "minimal"), result)

    def test_terse_submodule_paths_are_relative_to_parent(self) -> None:
        self.pins()
        result = json.loads(self.cli("build", "--ref", "v1", "--submodule", "lib"))
        args = ("--snapshot", result["snapshot_id"], "--detail-level", "terse")
        caller = self.cli("query", "callers_of", "old_function", *args)
        self.assertEqual(caller.strip(), "lib/util.py:5  caller")
        lines = self.cli("search", "old_function", *args).splitlines()
        self.assertIn("lib/util.py:1  old_function", lines)
        self.assertNotIn(".code-review-graph", "\n".join(lines))

    @unittest.skipIf(os.name == "nt", "Windows does not allow colons in file names")
    def test_posix_filename_with_colon(self) -> None:
        directory = self.repo / "src"
        directory.mkdir()
        (directory / "a:b.py").write_text("def versioned(): pass\n", encoding="utf-8")
        self.commit(self.repo, "colon in file name")
        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        result = json.loads(self.cli("search", "versioned", "--snapshot", sid))
        self.assertEqual(result["results"][0]["qualified_name"], "src/a:b.py::versioned")

    def test_snapshot_search_preserves_literal_query(self) -> None:
        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        text = (self.repo / ".code-review-graph/snapshots" / sid / "source/main.py").as_posix()
        result = json.loads(self.cli("search", text, "--snapshot", sid))
        self.assertEqual(result["query"], text)

    def test_snapshot_call_walk_keeps_lookup_keys_separate_from_display_names(self) -> None:
        from code_review_graph.tools.query import _query_store, _walk_call_sites, query_graph

        self.main.write_text(
            "def leaf(): pass\n\ndef middle(): leaf()\n\ndef start(): middle()\n",
            encoding="utf-8",
        )
        self.commit(self.repo, "two hops")
        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        store, root = _query_store(str(self.repo), sid)
        with store:
            prefix = (root / "main.py").as_posix() + "::"
            start = store.get_node(prefix + "start")
            self.assertIsNotNone(start)
            walk = _walk_call_sites(
                store, "callees_of", start, 2, "all", store.get_node,
                lambda name: name.removeprefix(prefix),
            )
            self.assertEqual([site[0] for site in walk.sites], [prefix + "middle", prefix + "leaf"])
            self.assertEqual(walk.sites[1][1]["via"], "middle")

        answer = query_graph(
            "callees_of", "start", str(self.repo), depth=2, max_results=1, snapshot_id=sid,
        )
        self.assertEqual((answer["result_count"], answer["results_omitted"]), (2, 1))
        row, = answer["results"]
        edge, = answer["edges"]
        self.assertEqual(row["qualified_name"], "main.py::middle")
        self.assertEqual(edge["source"], "main.py::start")
        self.assertEqual(edge["target"], row["qualified_name"])
        self.assertEqual(edge["line"], row["call_site"]["line"])

    def test_query_answer_projects_only_paths_from_the_selected_store(self) -> None:
        from code_review_graph.tools.query import _query_answer, _query_store

        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        store, root = _query_store(str(self.repo), sid)
        with store:
            self.assertTrue(store.read_only)
            self.assertEqual(store.snapshot_id, sid)
            self.assertEqual(root, self.repo / ".code-review-graph/snapshots" / sid / "source")
            path = (root / "main.py").as_posix()
            other = (root.parent / "source-copy/main.py").as_posix()
            site = {"file": path, "via_package": path, "importer": path}
            hit = {"file_path": path, "source": path, "call_site": {"file": other},
                   "nested": [site]}
            result = {"query": path, "results": [hit]}
            original = json.loads(json.dumps(result))
            answer = _query_answer(root, sid, result)
            self.assertEqual(answer["snapshot_id"], sid)
            self.assertEqual(answer["query"], path)
            self.assertEqual(answer["results"], [
                {"file_path": "main.py", "source": path, "call_site": {"file": other},
                 "nested": [{"file": "main.py", "via_package": "main.py", "importer": "main.py"}]},
            ])
            self.assertEqual(result, original)
            self.assertEqual(_query_answer(root, None, result), original)

    def test_snapshot_route_candidates_select_distinct_callers(self) -> None:
        from code_review_graph.tools.query import query_graph

        directory = self.repo / ("d" * 140) / ("m" * 115)
        directory.mkdir(parents=True)
        prefix = directory.relative_to(self.repo).as_posix()
        paths = [f"{prefix}/{name}.py" for name in ("a", "b")]
        self.assertTrue(all(len(path) > 256 for path in paths))
        (directory / "a.py").write_text("def shared(): return 0\n", encoding="utf-8")
        (directory / "b.py").write_text(
            "def finish(): return 1\n\ndef shared(): return finish()\n", encoding="utf-8",
        )
        self.commit(self.repo, "two functions with the same name")
        sid = json.loads(self.cli("build", "--ref", "HEAD", "--skip-flows"))["snapshot_id"]
        for level in ("standard", "minimal"):
            with self.subTest(level=level):
                result = query_graph(
                    "path_to", "shared", str(self.repo), to="finish",
                    detail_level=level, snapshot_id=sid,
                )
                self.assertEqual(result["status"], "ambiguous")
                self.assertEqual(result["endpoint"], "target")
                self.assertEqual(result["snapshot_id"], sid)
                names = [row["qualified_name"] for row in result["candidates"]]
                self.assertEqual(names, [f"{path}::shared" for path in paths])
                if level == "standard":
                    self.assertEqual([row["file_path"] for row in result["candidates"]], paths)
                else:
                    self.assertTrue(all(
                        set(row) == {"qualified_name", "kind"} for row in result["candidates"]
                    ))
                self.assertNotIn(".code-review-graph", json.dumps(result))
                for name, count in zip(names, (0, 1), strict=True):
                    route = query_graph(
                        "path_to", name, str(self.repo), to="finish", snapshot_id=sid,
                    )
                    self.assertEqual(route["status"], "ok")
                    self.assertEqual(route["target"], name)
                    self.assertEqual(route["result_count"], count)
                    if count:
                        hop, = route["results"]
                        self.assertEqual((hop["from"], hop["to"]), (name, f"{paths[1]}::finish"))
                        self.assertEqual(hop["file_path"], paths[1])

        for endpoint, status in (("shared", "ambiguous"), ("not_here_xyz", "not_found")):
            result = query_graph(
                "path_to", "finish", str(self.repo), to=endpoint,
                detail_level="terse", snapshot_id=sid,
            )
            self.assertEqual((result["status"], result["endpoint"]), (status, "to"))
            if status == "ambiguous":
                candidate_paths = {row.split(":", 1)[0] for row in result["candidates"]}
                self.assertEqual(candidate_paths, set(paths))

    def test_edge_candidates_use_the_same_logical_names_as_endpoints(self) -> None:
        from code_review_graph.graph import GraphEdge, edge_to_dict
        from code_review_graph.tools.query import _snapshot_name

        caller = (self.repo / "caller.py").as_posix()
        candidates = [f"{self.repo.as_posix()}/lib{i}.py::f" for i in range(21)]
        for kind in ("ambiguous", "unresolved"):
            key = f"{kind}_targets"
            edge = GraphEdge(1, "CALLS", caller + "::run", "f", caller, 2, {key: candidates})
            row = edge_to_dict(edge, show_name=lambda name: _snapshot_name(name, self.repo))
            self.assertEqual(row["source"], "caller.py::run")
            self.assertEqual(row[key], [f"lib{i}.py::f" for i in range(20)])
            self.assertEqual(row[f"{kind}_target_count"], 21)
            self.assertTrue(row[f"{kind}_targets_truncated"])

    def test_snapshot_callees_keep_long_unresolved_names(self) -> None:
        from code_review_graph.tools.query import query_graph

        name = "unresolved_" + "x" * 280
        self.main.write_text(f"def caller(): return {name}()\n", encoding="utf-8")
        self.commit(self.repo, "long unresolved call")
        sid = json.loads(self.cli("build", "--ref", "HEAD", "--skip-flows"))["snapshot_id"]
        answer = query_graph("callees_of", "caller", str(self.repo), snapshot_id=sid)
        row, = answer["results"]
        edge, = answer["edges"]
        self.assertEqual(row["qualified_name"], name)
        self.assertEqual((edge["source"], edge["target"]), ("main.py::caller", name))

    def test_snapshot_tools_use_logical_paths_before_display_limits(self) -> None:
        from code_review_graph.tools.query import query_graph, semantic_search_nodes

        directory = self.repo / ("d" * 140) / ("m" * 115)
        directory.mkdir(parents=True)
        module = directory / "api.py"
        module.write_text(
            "def entry(): return 1\n\ndef client(): return entry()\n\ndef app(): return client()\n",
            encoding="utf-8",
        )
        self.commit(self.repo, "deep call chain")
        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        path = module.relative_to(self.repo).as_posix()
        start, end = f"{path}::client", f"{path}::entry"
        for level in ("standard", "minimal"):
            with self.subTest(route=level):
                route = json.loads(self.cli("query", "path_to", "client", "--to", "entry",
                                            "--snapshot", sid, "--detail-level", level))
                self.assertEqual((route["target"], route["to"]), (start, end))
                for hop in (route["results"][0], route["weakest_hop"]):
                    self.assertEqual((hop["from"], hop["to"]), (start, end))
        with self.subTest(api="neighbors"):
            answer = semantic_search_nodes(
                "entry", repo_root=str(self.repo), snapshot_id=sid,
                include_source=True, expand_neighbors=True,
            )
            hit = next(h for h in answer["results"] if h["name"] == "entry")
            neighbor = hit["callers"][0]
            self.assertEqual(neighbor["qualified_name"], start)
            self.assertEqual((hit["file_path"], neighbor["file_path"]), (path, path))
            self.assertIn("return entry()", neighbor["source"])
            self.assertEqual(hit["qualified_name"], end)
            self.assertEqual(answer["snapshot_id"], sid)
        for level in ("standard", "minimal"):
            with self.subTest(api="callers", level=level):
                calls = query_graph(
                    "callers_of", end, str(self.repo), depth=2,
                    snapshot_id=sid, detail_level=level,
                )
                self.assertEqual(calls["target"], end)
                self.assertEqual(calls["results"][1]["via"], start)
                if level == "standard":
                    self.assertEqual(
                        [row["qualified_name"] for row in calls["results"]],
                        [start, f"{path}::app"],
                    )
                    self.assertEqual(calls["edges"][0]["file_path"], path)
                self.assertEqual(calls["snapshot_id"], sid)
        minimal = semantic_search_nodes(
            "entry", repo_root=str(self.repo), snapshot_id=sid, detail_level="minimal",
        )
        self.assertEqual(minimal["results"][0]["file_path"], path)
        self.assertNotIn(".code-review-graph", json.dumps(minimal))

    def test_qualified_names_round_trip_below_long_checkout_path(self) -> None:
        directory = self.repo / ("m" * 96)
        directory.mkdir()
        module = directory / "api.py"
        module.write_text(
            "def versioned_entry(): return 1\n\ndef client(): return versioned_entry()\n",
            encoding="utf-8",
        )
        self.commit(self.repo, "deep module")
        sid = json.loads(self.cli("build", "--ref", "main"))["snapshot_id"]
        result = json.loads(self.cli("search", "versioned_entry", "--snapshot", sid))
        hit = next(node for node in result["results"] if node["name"] == "versioned_entry")
        self.assertEqual(hit["qualified_name"], f"{directory.name}/api.py::versioned_entry")
        query = ("query", "callers_of", hit["qualified_name"], "--snapshot", sid)
        result = json.loads(self.cli(*query))
        caller = f"{directory.name}/api.py::client"
        self.assertEqual(result["results"][0]["qualified_name"], caller)
        self.assertEqual(result["edges"][0]["source"], caller)
        self.assertEqual(result["edges"][0]["target"], hit["qualified_name"])
        self.assertEqual(self.cli(*query, "--detail-level", "terse").strip(),
                         f"{directory.name}/api.py:3  client")

    def test_worktree_options_cannot_select_an_unpublished_snapshot(self) -> None:
        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        folder = self.repo / ".code-review-graph/snapshots" / sid
        marker = folder / "manifest.json"
        marker.rename(marker.with_suffix(".tmp"))
        for command in ["status", "build", "update"]:
            self.assertIn("snapshot", self.cli(command, "--data-dir", str(folder), code=1))
        self.assertFalse((self.home / "state/registry.json").exists())

    def test_snapshot_metadata_pins_commit_and_completion(self) -> None:
        from code_review_graph.build_state import (
            BUILD_COMPLETE,
            BUILD_IN_PROGRESS,
            BUILD_STATE_KEY,
        )
        from code_review_graph.graph import GraphStore

        result = json.loads(self.cli("build", "--ref", "HEAD"))
        sid = result["snapshot_id"]
        db = self.repo / ".code-review-graph" / "snapshots" / sid / "graph.db"
        self.assertEqual(
            json.loads(self.cli("status", "--snapshot", sid))["snapshot_id"], sid,
        )
        cases = [
            ("git_head_sha", "0" * 40, result["resolved_commit"]),
            (BUILD_STATE_KEY, BUILD_IN_PROGRESS, BUILD_COMPLETE),
        ]
        for key, bad, good in cases:
            with self.subTest(key=key):
                with GraphStore(db) as store:
                    store.set_metadata(key, bad)
                self.assertIn(
                    "metadata", self.cli("status", "--snapshot", sid, code=1),
                )
                with GraphStore(db) as store:
                    store.set_metadata(key, good)
                self.assertEqual(
                    json.loads(self.cli("status", "--snapshot", sid))["snapshot_id"], sid,
                )

    def test_ambiguous_module_path_refuses_selection(self) -> None:
        from code_review_graph.git_snapshot import SnapshotError, resolve_snapshot

        p1, _, c2 = self.pins()
        self.cli("build", "--ref", p1, "--submodule", "lib")
        base = self.repo / ".code-review-graph" / "snapshots"
        before = set(base.glob("*/manifest.json"))
        self.assertTrue(before)
        config = self.repo / ".gitmodules"
        config.write_text(
            '[submodule "engine"]\n\tpath = lib\n'
            '[submodule "other"]\n\tpath = lib\n',
            encoding="utf-8",
        )
        self.git(self.repo, "add", "--", ".gitmodules")
        self.git(self.repo, "commit", "-m", "duplicate module path")
        head = self.git(self.repo, "rev-parse", "HEAD")
        error = self.cli("build", "--ref", head, "--submodules", code=1)
        self.assertIn(f"Invalid .gitmodules for 'lib' at {c2}", error)
        with patch.dict(os.environ, self.env, clear=True):
            with self.assertRaises(SnapshotError) as raised:
                resolve_snapshot(self.repo, head, "direct")
        self.assertEqual(str(raised.exception.__cause__), "Ambiguous module path 'lib'")
        self.assertEqual(set(base.glob("*/manifest.json")), before)

    @unittest.skipIf(os.name == "nt", "requires symlink creation")
    def test_read_only_status_refuses_replaced_snapshot_links(self) -> None:
        from code_review_graph import snapshot_store
        from code_review_graph.errors import DataFolderError

        sid = json.loads(self.cli("build", "--ref", "HEAD"))["snapshot_id"]
        data = self.repo / ".code-review-graph"
        base = data / "snapshots"
        folder = base / sid
        db = folder / "graph.db"
        marker = folder / "manifest.json"
        source = folder / "source"
        before = (db.read_bytes(), marker.read_bytes(), (source / "main.py").read_bytes())
        self.assertEqual(
            json.loads(self.cli("status", "--snapshot", sid))["snapshot_id"], sid,
        )
        cases = [
            ("base", base, self.home / "moved-snapshots"),
            ("folder", folder, self.home / "moved-snapshot"),
            ("manifest", marker, self.home / "moved-manifest.json"),
            ("source", source, self.home / "moved-source"),
            ("database", db, self.home / "moved-graph.db"),
        ]
        for name, path, moved in cases:
            with self.subTest(component=name):
                path.rename(moved)
                try:
                    path.symlink_to(moved, target_is_directory=moved.is_dir())
                    error = self.cli("status", "--snapshot", sid, code=1)
                    self.assertTrue(error.startswith(
                        f"Error: {path} is a link, so code-review-graph will not use it",
                    ), error)
                    if name == "database":
                        with patch.dict(os.environ, self.env, clear=True), patch.object(
                            snapshot_store, "GraphStore", side_effect=AssertionError(
                                "snapshot database opened before link refusal",
                            ),
                        ) as opened:
                            with self.assertRaisesRegex(DataFolderError, "is a link"):
                                snapshot_store.open_snapshot(self.repo, sid)
                            opened.assert_not_called()
                finally:
                    if os.path.lexists(path):
                        path.unlink()
                    if os.path.lexists(moved):
                        moved.rename(path)
                self.assertEqual(
                    json.loads(self.cli("status", "--snapshot", sid))["snapshot_id"], sid,
                )
        self.assertEqual(
            (db.read_bytes(), marker.read_bytes(), (source / "main.py").read_bytes()), before,
        )
        hits = json.loads(self.cli("search", "first_parent", "--snapshot", sid))
        self.assertIn("first_parent", [hit["name"] for hit in hits["results"]])

    @unittest.skipIf(os.name == "nt", "requires symlink creation")
    def test_snapshot_source_symlinks_are_refused_with_matching_hashes(self) -> None:
        body = "def first_parent():\n    return 1\n"
        (self.repo / "copy.py").write_text(body, encoding="utf-8")
        self.commit(self.repo, "identical source copy")
        sid = json.loads(self.cli("build", "--ref", "HEAD", "--skip-flows"))["snapshot_id"]
        snapshot = self.repo / ".code-review-graph" / "snapshots" / sid
        source = snapshot / "source"
        target = source / "main.py"
        db = snapshot / "graph.db"
        search = ("search", "first_parent", "--include-source", "--snapshot", sid)

        def snippet() -> str:
            hits = json.loads(self.cli(*search))
            hit = next(n for n in hits["results"] if n["file_path"] == "main.py")
            return hit["source"]

        self.assertEqual(snippet(), "def first_parent():\n    return 1")
        original = target.read_bytes()
        db_before = db.read_bytes()
        worktree_before = (self.repo / "main.py").read_bytes()
        outside = self.home / "outside_main.py"
        outside.write_bytes(original)
        try:
            for link_to, expected in [
                ("copy.py", "Invalid snapshot source"),
                (outside, "Cannot read snapshot source"),
            ]:
                with self.subTest(link=str(link_to)):
                    target.unlink()
                    target.symlink_to(link_to)
                    try:
                        self.assertTrue(target.is_symlink())
                        self.assertEqual(target.read_bytes(), original)
                        if isinstance(link_to, str):
                            self.assertEqual(target.resolve(), (source / "copy.py").resolve())
                        else:
                            self.assertEqual(target.resolve(), outside.resolve())
                        error = self.cli(*search, code=1)
                        self.assertTrue(error.startswith(f"Error: {expected}: "), error)
                        self.assertIn("main.py", error)
                    finally:
                        if os.path.lexists(target):
                            target.unlink()
                        target.write_bytes(original)
        finally:
            outside.unlink(missing_ok=True)
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(snippet(), "def first_parent():\n    return 1")
        self.assertEqual(db.read_bytes(), db_before)
        self.assertEqual((self.repo / "main.py").read_bytes(), worktree_before)
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")

    def test_pinned_checkout(self) -> None:
        p1, c1, c2 = self.pins()
        self.assertEqual(self.git(self.repo, "rev-parse", "v1:lib"), c1)
        self.assertNotEqual(c1, c2)
        self.assertEqual(self.git(self.repo / "lib", "rev-parse", "HEAD"), c2)
        self.env["CRG_RECURSE_SUBMODULES"] = "1"
        self.cli("build", "--skip-flows")
        db = self.repo / ".code-review-graph" / "graph.db"
        current = self.functions(db)
        self.assertEqual(current, {"dirty_parent", "new_function", "dirty_only"})
        print(f"worktree: {sorted(current)}; v1:lib={c1[:10]}, lib HEAD={c2[:10]}", flush=True)
        before = self.state(), db.read_bytes()
        result = json.loads(self.cli("build", "--ref", "v1", "--submodule", "lib"))
        sid = result["snapshot_id"]
        self.assertEqual(result["resolved_commit"], p1)
        self.assertEqual(result["submodules"], [{"path": "lib", "commit": c1, "expanded": True}])
        snapshot = db.parent / "snapshots" / sid
        found = self.functions(snapshot / "graph.db")
        self.assertEqual(found, {"first_parent", "old_function", "caller"})
        print(f"snapshot: {sorted(found)}; parent={p1[:10]}, pin={c1[:10]}", flush=True)
        self.assertEqual((self.state(), db.read_bytes()), before)
