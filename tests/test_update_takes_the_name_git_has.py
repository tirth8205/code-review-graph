"""An ``update`` holds a file under the name Git has for it, as a ``build`` does (#1418).

A disk that ignores letter case or accent form opens one file by many names. A
watcher stores the name the disk gives, src/new.py, though Git tracks the file
as Src/new.py. An update took that for a file Git left out: it dropped the file,
and as the graph was already at the last commit nothing brought it back.
"""

import os
import subprocess
import unicodedata
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import pytest

from code_review_graph import incremental
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing

LETTER_CASE = ("src", "Src")
ACCENT_FORM = (unicodedata.normalize("NFD", "caf\u00e9"), "caf\u00e9")


class StoppedError(BaseException):
    """The process ended here. Nothing in the package may catch it."""


class Project(NamedTuple):
    root: Path
    store: GraphStore
    #: One folder: its name on disk, and the name Git has for it.
    disk: str
    git: str


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, stdin=subprocess.DEVNULL,
        encoding="utf-8",
    ).stdout


def _write(root: Path, name: str, text: str) -> None:
    (root / name).parent.mkdir(exist_ok=True)
    (root / name).write_text(text, encoding="utf-8")


def _commit(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "change")


def _one_folder(tmp_path: Path, names: tuple[str, str]) -> bool:
    """Whether the disk takes both names for the same folder."""
    probe = tmp_path / "probe"
    (probe / names[0]).mkdir(parents=True)
    return (probe / names[1]).exists()


def _watch(project: Project, *names: str) -> None:
    """Store files the way a watcher does."""
    result = incremental_update(
        project.root, project.store, changed_files=list(names), reconcile_stale=False,
    )
    assert result["errors"] == []
    run_post_processing(project.store)


def _update(project: Project) -> dict:
    """Update as the command does: against the commit of the last sync."""
    result = incremental_update(
        project.root, project.store, base=project.store.get_metadata("git_head_sha"),
    )
    run_post_processing(project.store)
    return result


@pytest.fixture(params=["letter case", "accent form", "two links"])
def project(request, tmp_path) -> Iterator[Project]:
    """Two files a watcher stored under the disk's name, then a commit it saw."""
    disk, git = ACCENT_FORM if request.param == "accent form" else LETTER_CASE
    one_folder = _one_folder(tmp_path, (disk, git))
    linked = request.param == "two links"
    if linked and one_folder:
        pytest.skip("needs a disk that tells letter case apart")
    if not linked and not one_folder:
        pytest.skip(f"needs a disk that ignores {request.param}")
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    # Where the names are two folders, two links to each file stand in for the
    # one file, and Git is told to look at one of them only.
    _write(root, ".gitignore", f".code-review-graph/\n{f'{disk}/' if linked else ''}\n")
    _write(root, "main.py", "def main():\n    return 0\n")
    _write(root, f"{git}/one.py", "def one():\n    return 1\n")
    _commit(root)
    if linked:
        (root / disk).mkdir()
        os.link(root / git / "one.py", root / disk / "one.py")
    else:
        (root / git).rename(root / disk)
        assert _git(root, "status", "--porcelain") == ""
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(root, store)
        run_post_processing(store)
        project = Project(root, store, disk, git)
        _write(root, f"{disk}/helper.py", "def helper():\n    return 2\n")
        _write(
            root, f"{disk}/new.py",
            f"from .one import one\nfrom .helper import helper\n"
            f"from {disk}.helper import helper as again\n\n\n"
            "def fresh():\n    return one() + helper() + again()\n",
        )
        if linked:
            for name in ("helper.py", "new.py"):
                os.link(root / disk / name, root / git / name)
        _watch(project, f"{disk}/helper.py", f"{disk}/new.py")
        _commit(root)
        tracked = _git(root, "ls-files", "-z").split("\0")
        assert {f"{git}/helper.py", f"{git}/new.py"} <= set(tracked)
        _write(
            root, "main.py",
            f"from {disk}.new import fresh\nfrom {git}.helper import helper\n\n\n"
            "def main():\n    return fresh() + helper()\n",
        )
        _watch(project, "main.py")
        assert store.get_metadata("git_head_sha") == _git(root, "rev-parse", "HEAD").strip()
        assert _files(project) == {
            "main.py", f"{git}/one.py", f"{disk}/helper.py", f"{disk}/new.py",
        }
        yield project


def _files(project: Project) -> set[str]:
    return {
        Path(path).relative_to(project.root).as_posix() for path in project.store.get_all_files()
    }


def _rows(store: GraphStore) -> dict[str, Counter]:
    """Every node and edge, but for the ids and the times."""
    return {
        table: Counter(
            tuple(value for name, value in zip(row.keys(), row, strict=True)
                  if name not in ("id", "community_id", "updated_at"))
            for row in store._conn.execute(f"SELECT * FROM {table}")
        )
        for table in ("nodes", "edges")
    }


def _assert_same_as_a_build(project: Project, tmp_path: Path) -> None:
    with GraphStore(tmp_path / "fresh.db") as fresh:
        assert full_build(project.root, fresh)["errors"] == []
        run_post_processing(fresh)
        assert _files(project) == _files(project._replace(store=fresh))
        updated, built = _rows(project.store), _rows(fresh)
        assert updated["nodes"] == built["nodes"]
        assert updated["edges"] == built["edges"]


def test_file_the_watcher_stored_takes_the_name_git_has(project, tmp_path):
    result = _update(project)

    assert result["errors"] == []
    assert _files(project) == {
        "main.py", *(f"{project.git}/{name}.py" for name in ("one", "helper", "new")),
    }
    _assert_same_as_a_build(project, tmp_path)
    assert _update(project)["files_updated"] == 0


def _fail_to_parse(patch: pytest.MonkeyPatch, name: str) -> None:
    real = CodeParser.parse_bytes

    def parse_bytes(self, path, source):
        if path.name == name:
            raise RuntimeError("cannot read this")
        return real(self, path, source)

    patch.setattr(CodeParser, "parse_bytes", parse_bytes)


@pytest.mark.parametrize("fails_first", [False, True])
def test_edit_the_watcher_stored_under_a_second_name_is_kept_once(
    project, tmp_path, monkeypatch, fails_first,
):
    _update(project)
    first, second = (f"{folder}/one.py" for folder in (project.git, project.disk))
    _write(project.root, second, "def one():\n    return 5\n")
    _watch(project, second)
    assert {first, second} <= _files(project)

    if fails_first:
        with monkeypatch.context() as patch:
            _fail_to_parse(patch, "one.py")
            assert [error["file"] for error in _update(project)["errors"]] == [first]
        assert _files(project) & {first, second} == {first}
    assert _update(project)["errors"] == []

    _assert_same_as_a_build(project, tmp_path)


def test_named_file_the_graph_does_not_hold_goes_in_under_gits_name(project, tmp_path):
    """The name of an edited file may come from the disk as well."""
    project.store.remove_files_permanently([str(project.root / project.disk / "helper.py")])

    incremental_update(
        project.root, project.store, changed_files=[f"{project.disk}/helper.py"],
    )
    run_post_processing(project.store)

    _assert_same_as_a_build(project, tmp_path)


def _stop_parsing(patch: pytest.MonkeyPatch, project: Project) -> None:
    def parse_bytes(self, path, source):
        raise StoppedError

    patch.setattr(CodeParser, "parse_bytes", parse_bytes)


def _stop_before_the_old_name_goes(patch: pytest.MonkeyPatch, project: Project) -> None:
    def remove(self, *args, **options):
        raise StoppedError

    patch.setattr(GraphStore, "remove_files_permanently", remove)


def _stop_after_the_old_name_went(patch: pytest.MonkeyPatch, project: Project) -> None:
    real = GraphStore.remove_files_permanently

    def remove(self, *args, **options):
        real(self, *args, **options)
        raise StoppedError

    patch.setattr(GraphStore, "remove_files_permanently", remove)


@pytest.mark.parametrize(
    "stop", [_stop_parsing, _stop_before_the_old_name_goes, _stop_after_the_old_name_went],
)
def test_update_that_stops_loses_neither_name(project, tmp_path, monkeypatch, stop):
    with monkeypatch.context() as patch:
        stop(patch, project)
        with pytest.raises(StoppedError):
            _update(project)
    held = _files(project)
    for name in ("helper.py", "new.py"):
        assert held & {f"{project.disk}/{name}", f"{project.git}/{name}"}

    _update(project)

    _assert_same_as_a_build(project, tmp_path)
    assert _update(project)["files_updated"] == 0


@pytest.mark.parametrize("failure", ["error", "no grammar"])
def test_file_that_does_not_parse_keeps_its_rows(project, tmp_path, monkeypatch, failure):
    before = {node.name for node in project.store.get_nodes_by_file(
        (project.root / project.disk / "new.py").as_posix(),
    )}
    with monkeypatch.context() as patch:
        if failure == "error":
            _fail_to_parse(patch, "new.py")
        else:
            patch.setattr(
                incremental, "_grammar_failed", lambda _parser, path, _raw: path.name == "new.py",
            )
        failed = _update(project)

    assert [error["file"] for error in failed["errors"]] == [f"{project.git}/new.py"]
    assert _files(project) == {
        "main.py", f"{project.git}/one.py", f"{project.git}/helper.py", f"{project.disk}/new.py",
    }
    assert before == {node.name for node in project.store.get_nodes_by_file(
        (project.root / project.disk / "new.py").as_posix(),
    )}

    # The bytes are the same, yet the next update tries again.
    assert _update(project)["errors"] == []
    _assert_same_as_a_build(project, tmp_path)


def test_submodule_git_spells_another_way_stays(tmp_path):
    if not _one_folder(tmp_path, LETTER_CASE):
        pytest.skip("needs a disk that ignores letter case")
    inner = tmp_path / "inner"
    inner.mkdir()
    _git(inner, "init", "-q")
    _write(inner, "part.py", "def part():\n    return 5\n")
    _commit(inner)
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "Sub")
    _commit(root)
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(root, store)
        project = Project(root, store, "sub", "Sub")
        _watch(project, "sub/part.py")

        _update(project)

        assert _files(project) == {"sub/part.py"}


def test_another_file_with_the_same_letters_is_not_taken_for_it(tmp_path):
    if _one_folder(tmp_path, LETTER_CASE):
        pytest.skip("needs a disk that tells letter case apart")
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, ".gitignore", "src/\n")
    _write(root, "Src/a.py", "def tracked():\n    return 1\n")
    _write(root, "src/a.py", "def ignored():\n    return 2\n")
    _commit(root)

    assert incremental._files_git_leaves_out(root, ["Src/a.py", "src/a.py"]) == {"src/a.py": None}
