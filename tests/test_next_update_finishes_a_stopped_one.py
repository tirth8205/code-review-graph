"""An ``update`` that stops half way is finished by the next one (#1418).

A parse worker can die, and a watcher can be ended at any time. Once lib.py is
stored or gone, nothing shows that it changed, so the next update did not look
for its importers. Their edges stayed wrong, and it said the graph was up to date.
"""

import json
import subprocess
from collections import Counter
from collections.abc import Callable
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import pytest

from code_review_graph import incremental
from code_review_graph.forget import forget_files
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.build import build_or_update_graph

IMPORTERS = ("main0.py", "main1.py", "main2.py")
FILES = {
    ".gitignore": ".code-review-graph/\n",
    "util.py": "def deep():\n    return 0\n",
    "lib.py": "from util import deep\n\n\ndef helper():\n    return deep()\n",
    "top.py": "from main0 import run\n\n\ndef start():\n    return run()\n",
    **{
        name: "from lib import helper\n\n\ndef run():\n    return helper()\n"
        for name in IMPORTERS
    },
}


class StoppedError(BaseException):
    """The process ended here. Nothing in the package may catch it."""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, stdin=subprocess.DEVNULL,
    )


def _write(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")


@pytest.fixture
def repo(tmp_path):
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, FILES)
    _commit(root)
    assert build_or_update_graph(full_rebuild=True, repo_root=str(root))["status"] == "ok"
    return root


def _db(repo: Path) -> Path:
    return repo / ".code-review-graph" / "graph.db"


def _files(repo: Path) -> set[str]:
    with GraphStore(_db(repo)) as store:
        return {Path(path).relative_to(repo).as_posix() for path in store.get_all_files()}


def _pending(repo: Path) -> list[str]:
    with GraphStore(_db(repo)) as store:
        return json.loads(store.get_metadata("dependents_reparse_pending") or "[]")


def _rows(db: Path) -> dict[str, Counter]:
    """Every node, edge and flow, but for the ids and the times."""
    with GraphStore(db) as store:
        rows = {
            table: Counter(
                tuple(value for name, value in zip(row.keys(), row, strict=True)
                      if name not in ("id", "community_id", "updated_at"))
                for row in store._conn.execute(f"SELECT * FROM {table}")
            )
            for table in ("nodes", "edges")
        }
        flows: dict[int, list[str]] = {}
        for flow, name in store._conn.execute(
            "SELECT m.flow_id, n.qualified_name FROM flow_memberships m "
            "JOIN nodes n ON n.id = m.node_id ORDER BY m.flow_id, m.position"
        ):
            flows.setdefault(flow, []).append(name)
        rows["flows"] = Counter(tuple(names) for names in flows.values())
    return rows


def _assert_same_as_a_build(repo: Path, folder: Path) -> dict[str, Counter]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CRG_DATA_DIR", str(folder / "fresh"))
        assert build_or_update_graph(full_rebuild=True, repo_root=str(repo))["status"] == "ok"
    updated, fresh = _rows(_db(repo)), _rows(folder / "fresh" / "graph.db")
    for table in fresh:
        assert updated[table] == fresh[table], table
    return fresh


def _stop_at_parse(patch: pytest.MonkeyPatch, number: int) -> None:
    real, seen = CodeParser.parse_bytes, []

    def parse_bytes(self, path, source):
        if len(seen) == number:
            raise StoppedError
        seen.append(path)
        return real(self, path, source)

    patch.setattr(CodeParser, "parse_bytes", parse_bytes)


def _stop_at(step: str) -> Callable[[pytest.MonkeyPatch], None]:
    def stop(*args, **options):
        raise StoppedError

    return lambda patch: patch.setattr(incremental, step, stop)


def _update_and_stop(
    repo: Path, stop: Callable[[pytest.MonkeyPatch], None], **options,
) -> None:
    """Update the way a watcher does, and end it where *stop* says."""
    with pytest.MonkeyPatch.context() as patch, GraphStore(_db(repo)) as store:
        stop(patch)
        with pytest.raises(StoppedError):
            incremental_update(repo, store, **options)


def _stop_tracking(repo: Path, *names: str) -> None:
    _git(repo, "rm", "-q", "--cached", *names)
    _write(repo, {".gitignore": FILES[".gitignore"] + "".join(f"{name}\n" for name in names)})


def _stop_tracking_lib(repo: Path) -> None:
    _stop_tracking(repo, "lib.py")


def _delete_lib(repo: Path) -> None:
    (repo / "lib.py").unlink()


def _rename_the_function(repo: Path) -> None:
    _write(repo, {"lib.py": FILES["lib.py"].replace("helper", "other")})


def _edit_a_file_nobody_imports(repo: Path) -> None:
    _write(repo, {"top.py": "from util import deep\n\n\ndef start():\n    return deep()\n"})


STOPS = {
    "first parse": lambda patch: _stop_at_parse(patch, 0),
    "second parse": lambda patch: _stop_at_parse(patch, 1),
    "last parse": lambda patch: _stop_at_parse(patch, 3),
    # All files are stored by now, but their edges do not point anywhere yet.
    "imports": _stop_at("_run_python_resolver"),
    "targets": _stop_at("_refresh_target_resolution"),
    "commit id": _stop_at("_store_vcs_metadata"),
}


@pytest.mark.parametrize("committed", [True, False], ids=["committed", "not committed"])
@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("change", [_stop_tracking_lib, _delete_lib, _rename_the_function])
def test_importers_are_read_again(repo, tmp_path, change, stop, committed):
    change(repo)
    if committed:
        _commit(repo)
    _update_and_stop(repo, STOPS[stop])

    result = build_or_update_graph(repo_root=str(repo))

    assert result["status"] == "ok"
    assert result["build_type"] == "incremental"
    assert all(_assert_same_as_a_build(repo, tmp_path).values())
    # That was all of it: nothing is read a third time.
    assert _pending(repo) == []
    assert build_or_update_graph(repo_root=str(repo))["files_updated"] == 0


@pytest.mark.parametrize("stop", ["imports", "targets", "commit id"])
def test_changed_file_is_read_again(repo, tmp_path, stop):
    _edit_a_file_nobody_imports(repo)
    _update_and_stop(repo, STOPS[stop])

    build_or_update_graph(repo_root=str(repo))

    _assert_same_as_a_build(repo, tmp_path)


def test_watcher_finishes_its_own_update_when_it_starts_again(repo, tmp_path):
    _stop_tracking_lib(repo)
    _commit(repo)
    _update_and_stop(repo, STOPS["first parse"], changed_files=[])
    assert _files(repo) == set(FILES) - {".gitignore", "lib.py"}

    with GraphStore(_db(repo)) as store:
        result = incremental_update(repo, store, changed_files=[])
        run_post_processing(store)

    assert result["files_updated"] == len([*IMPORTERS, "top.py"])
    _assert_same_as_a_build(repo, tmp_path)


@pytest.mark.parametrize("stored", [0, 5])
def test_parse_worker_that_dies_is_made_good(repo, tmp_path, monkeypatch, stored):
    """The update reports the error itself, so no unfinished build is on record."""
    more = [f"more{number}.py" for number in range(8)]
    _write(repo, {name: FILES["main0.py"] for name in more})
    _commit(repo)
    build_or_update_graph(repo_root=str(repo))
    _stop_tracking_lib(repo)
    _commit(repo)

    def results(executor, args_list, max_outstanding):
        for args in args_list[:stored]:
            yield incremental._parse_single_file(args)
        raise BrokenProcessPool("a parse worker died")

    with monkeypatch.context() as patch:
        patch.setattr(incremental, "_bounded_parse_results", results)
        # No pool is needed for this, and none is started.
        patch.setattr(incremental, "_select_executor_kind", lambda: "thread")
        failed = build_or_update_graph(repo_root=str(repo))
    assert failed["status"] == "error"
    assert "a parse worker died" in failed["error"]

    result = build_or_update_graph(repo_root=str(repo))

    assert result["status"] == "ok"
    assert result["files_updated"] == len([*IMPORTERS, *more, "top.py"])
    _assert_same_as_a_build(repo, tmp_path)


def test_importer_that_leaves_as_well_does_not_come_back(repo, tmp_path):
    _stop_tracking(repo, "lib.py", "main0.py")
    _commit(repo)
    _update_and_stop(repo, STOPS["first parse"])

    build_or_update_graph(repo_root=str(repo))

    assert _files(repo) == {"main1.py", "main2.py", "top.py", "util.py"}
    _assert_same_as_a_build(repo, tmp_path)


def test_file_forgotten_after_the_stop_does_not_come_back(repo):
    _rename_the_function(repo)
    _update_and_stop(repo, STOPS["targets"])
    assert "main2.py" in _pending(repo)
    with GraphStore(_db(repo)) as store:
        forget_files(store, repo, [(repo / "main2.py").as_posix()])

    build_or_update_graph(repo_root=str(repo))

    assert _files(repo) == {"lib.py", "main0.py", "main1.py", "top.py", "util.py"}
