"""An ``update`` drops a file that Git ignores and no longer tracks, as a ``build`` does (#1418).

``git rm --cached lib.py`` plus an ignore rule leaves lib.py on disk, outside
the project. A build asks Git which files there are and left it out; an update
only looked at the disk, so it kept the file until the next build.
"""

import json
import logging
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from code_review_graph import incremental
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.postprocessing import run_post_processing

FILES = {
    ".gitignore": ".code-review-graph/\n",
    "lib.py": "def helper():\n    return 1\n",
    "main.py": "from lib import helper\n\n\ndef run():\n    return helper()\n",
    "other.py": "def other():\n    return 2\n",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, stdin=subprocess.DEVNULL,
    )


def _write(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str = "change") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)


def _ignore(repo: Path, *rules: str) -> None:
    with (repo / ".gitignore").open("a", encoding="utf-8") as handle:
        handle.writelines(f"{rule}\n" for rule in rules)


@pytest.fixture
def repo(tmp_path):
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, FILES)
    _commit(root, "init")
    return root


@pytest.fixture
def store(repo, tmp_path):
    graph = GraphStore(tmp_path / "graph.db")
    full_build(repo, graph)
    run_post_processing(graph)
    yield graph
    graph.close()


def _update(repo: Path, store: GraphStore, **options) -> dict:
    """Update as the command does: against the commit of the last sync."""
    result = incremental_update(
        repo, store, base=store.get_metadata("git_head_sha"), **options,
    )
    assert result["errors"] == []
    run_post_processing(store)
    return result


def _files(repo: Path, store: GraphStore) -> set[str]:
    return {Path(path).relative_to(repo).as_posix() for path in store.get_all_files()}


def _edges(store: GraphStore) -> Counter:
    return Counter(
        tuple(row) for row in store._conn.execute(
            "SELECT kind, source_qualified, target_qualified, file_path, line, "
            "confidence_tier FROM edges"
        )
    )


def _assert_same_as_a_build(repo: Path, store: GraphStore, tmp_path: Path) -> None:
    with GraphStore(tmp_path / "fresh.db") as fresh:
        assert full_build(repo, fresh)["errors"] == []
        run_post_processing(fresh)
        assert _files(repo, store) == _files(repo, fresh)
        assert _edges(store) == _edges(fresh)


def test_untracked_and_ignored_file_leaves_the_graph(repo, store, tmp_path):
    _git(repo, "rm", "-q", "--cached", "lib.py")
    _ignore(repo, "lib.py")
    _commit(repo, "stop tracking lib")

    result = _update(repo, store)

    assert result["stale_files_removed"] == 1
    assert _files(repo, store) == {"main.py", "other.py"}
    # main.py did not change, but its call no longer has a target in the graph.
    _assert_same_as_a_build(repo, store, tmp_path)
    assert (repo / "lib.py").read_text(encoding="utf-8") == FILES["lib.py"]


def test_file_leaves_before_the_change_is_committed(repo, store, tmp_path):
    _git(repo, "rm", "-q", "--cached", "lib.py")
    _ignore(repo, "lib.py")

    _update(repo, store)

    assert _files(repo, store) == {"main.py", "other.py"}
    _assert_same_as_a_build(repo, store, tmp_path)

    # Git's diff lists it until the commit. It must not come back, edited or
    # not, nor have its importers read again each time.
    assert _update(repo, store)["files_updated"] == 0
    (repo / "lib.py").write_text("def helper():\n    return 7\n", encoding="utf-8")
    assert _update(repo, store)["files_updated"] == 0
    _assert_same_as_a_build(repo, store, tmp_path)


def test_edited_file_leaves_too(repo, store, tmp_path):
    _git(repo, "rm", "-q", "--cached", "lib.py")
    _ignore(repo, "lib.py")
    (repo / "lib.py").write_text("def renamed():\n    return 1\n", encoding="utf-8")

    _update(repo, store)

    assert _files(repo, store) == {"main.py", "other.py"}
    _assert_same_as_a_build(repo, store, tmp_path)


def test_file_git_never_tracked_leaves_once_it_is_ignored(repo, store, tmp_path):
    _write(repo, {
        "scratch.py": "def note():\n    return 3\n",
        "uses.py": "from scratch import note\n\n\ndef read():\n    return note()\n",
    })
    _update(repo, store)
    assert _files(repo, store) == {"lib.py", "main.py", "other.py", "scratch.py", "uses.py"}

    _ignore(repo, "scratch.py")
    _update(repo, store)

    assert _files(repo, store) == {"lib.py", "main.py", "other.py", "uses.py"}
    _assert_same_as_a_build(repo, store, tmp_path)


def test_ignored_folder_leaves_whole(repo, store, tmp_path):
    _write(repo, {f"gen/part{n}.py": f"def part{n}():\n    return {n}\n" for n in range(3)})
    _update(repo, store)
    assert len(_files(repo, store)) == 6

    _ignore(repo, "gen/")
    result = _update(repo, store)

    assert result["stale_files_removed"] == 3
    assert _files(repo, store) == {"lib.py", "main.py", "other.py"}
    _assert_same_as_a_build(repo, store, tmp_path)


def test_file_returns_when_git_tracks_it_again(repo, store, tmp_path):
    _git(repo, "rm", "-q", "--cached", "lib.py")
    _ignore(repo, "lib.py")
    _commit(repo)
    _update(repo, store)

    _git(repo, "add", "-f", "lib.py")
    _update(repo, store)

    assert _files(repo, store) == {"lib.py", "main.py", "other.py"}
    _assert_same_as_a_build(repo, store, tmp_path)


def test_untracked_file_install_wrote_leaves(repo, store, tmp_path):
    """A build leaves out what install wrote until Git tracks it."""
    manifest = repo / ".code-review-graph" / "install-manifest.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"version": 1, "files": ["lib.py"]}), encoding="utf-8")
    _update(repo, store)
    assert _files(repo, store) == {"lib.py", "main.py", "other.py"}

    _git(repo, "rm", "-q", "--cached", "lib.py")
    _update(repo, store)

    assert _files(repo, store) == {"main.py", "other.py"}
    _assert_same_as_a_build(repo, store, tmp_path)


def test_file_that_leaves_no_longer_holds_up_the_cpp_name_upgrade(repo, store):
    _write(repo, {"part.cpp": "void part(int value) {}\n"})
    _commit(repo)
    _update(repo, store)
    # As after an upgrade that could not parse part.cpp.
    store.set_metadata("cpp_identity_version", "older")
    store.set_metadata("cpp_identity_pending", json.dumps(
        {"version": incremental.CPP_IDENTITY_VERSION, "files": ["part.cpp"]},
    ))
    _git(repo, "rm", "-q", "--cached", "part.cpp")
    _ignore(repo, "part.cpp")

    _update(repo, store)

    assert "part.cpp" not in _files(repo, store)
    assert json.loads(store.get_metadata("cpp_identity_pending"))["files"] == []
    assert store.get_metadata("cpp_identity_version") == incremental.CPP_IDENTITY_VERSION


def test_tracked_file_stays_although_a_rule_names_it(repo, store, tmp_path):
    _ignore(repo, "*.py")

    result = _update(repo, store)

    assert result["stale_files_removed"] == 0
    assert _files(repo, store) == {"lib.py", "main.py", "other.py"}
    _assert_same_as_a_build(repo, store, tmp_path)


def test_untracked_file_no_rule_names_stays(repo, store, tmp_path):
    _git(repo, "rm", "-q", "--cached", "lib.py")
    _git(repo, "commit", "-qm", "untrack lib, with no rule")
    _write(repo, {"new.py": "def fresh():\n    return 4\n"})

    result = _update(repo, store)

    assert result["stale_files_removed"] == 0
    assert _files(repo, store) == {"lib.py", "main.py", "new.py", "other.py"}
    _assert_same_as_a_build(repo, store, tmp_path)


def test_submodule_files_stay_when_an_update_does_not_ask_for_them(repo, tmp_path):
    """The hooks run a plain update, whatever the build was asked for."""
    inner = tmp_path / "inner"
    inner.mkdir()
    _git(inner, "init", "-q")
    _write(inner, {"pkg/part.py": "def part():\n    return 5\n"})
    _commit(inner, "init")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "sub")
    _commit(repo, "add the submodule")
    with GraphStore(tmp_path / "sub.db") as store:
        full_build(repo, store, recurse_submodules=True)
        built = _files(repo, store)
        assert "sub/pkg/part.py" in built

        (repo / "other.py").write_text("def other():\n    return 9\n", encoding="utf-8")
        _update(repo, store)

        assert _files(repo, store) == built


def test_files_of_a_followed_link_stay(repo, tmp_path):
    """Git lists only the link, never the files behind it."""
    outside = tmp_path / "shared"
    _write(outside, {"tool.py": "def tool():\n    return 6\n"})
    try:
        (repo / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this account may not make links")
    _commit(repo, "add a link")
    with GraphStore(tmp_path / "linked.db") as store:
        full_build(repo, store, follow_symlinks=True)
        assert "link/tool.py" in _files(repo, store)
        _git(repo, "rm", "-q", "--cached", "lib.py")
        _ignore(repo, "lib.py")

        _update(repo, store, follow_symlinks=True)

        assert _files(repo, store) == {"link/tool.py", "main.py", "other.py"}


def test_folder_another_repository_ignores_stays_whole(tmp_path):
    """Git lists nothing there, so a build walks the folder. An update must not empty it."""
    outer = (tmp_path / "outer").resolve()
    outer.mkdir()
    _git(outer, "init", "-q")
    _write(outer, {".gitignore": "scratch/\n", "top.py": "def top():\n    return 1\n"})
    _commit(outer, "init")
    inner = outer / "scratch"
    _write(inner, {name: text for name, text in FILES.items() if name != ".gitignore"})
    (inner / ".code-review-graph").mkdir()
    with GraphStore(tmp_path / "inner.db") as store:
        full_build(inner, store)
        assert _files(inner, store) == {"lib.py", "main.py", "other.py"}

        (inner / "other.py").write_text("def other():\n    return 9\n", encoding="utf-8")
        result = _update(inner, store)

        assert result["stale_files_removed"] == 0
        assert _files(inner, store) == {"lib.py", "main.py", "other.py"}


def test_project_without_git_stays_whole(tmp_path):
    root = (tmp_path / "plain").resolve()
    root.mkdir()
    _write(root, {**FILES, ".gitignore": "lib.py\n"})
    with GraphStore(tmp_path / "plain.db") as store:
        full_build(root, store)

        result = incremental_update(root, store, changed_files=[])

        assert result["stale_files_removed"] == 0
        assert _files(root, store) == {"lib.py", "main.py", "other.py"}


def _count_listings(monkeypatch) -> Counter:
    """Count the ``git ls-files`` calls of the calls that follow, by kind."""
    asked: Counter = Counter()
    real = incremental.run_git

    def counting(args, *rest, **options):
        if args[0] == "ls-files":
            asked["untracked" if "--others" in args else "tracked"] += 1
        return real(args, *rest, **options)

    monkeypatch.setattr(incremental, "run_git", counting)
    return asked


def test_update_reads_the_git_index_once_however_many_files(repo, store, monkeypatch):
    _write(repo, {f"many/m{n}.py": f"def m{n}():\n    return {n}\n" for n in range(30)})
    _commit(repo, "many files")
    _update(repo, store)
    assert len(_files(repo, store)) == 33
    asked = _count_listings(monkeypatch)

    _update(repo, store)

    assert asked == {"tracked": 1}


@pytest.mark.parametrize("kind", ["tracked", "untracked"])
@pytest.mark.parametrize("failure", ["exit code", "missing", "timeout"])
def test_every_file_stays_when_git_gives_no_answer(
    repo, store, monkeypatch, caplog, kind, failure,
):
    """An empty answer from a broken Git must never empty the graph."""
    _git(repo, "rm", "-q", "--cached", "lib.py")
    _ignore(repo, "lib.py")
    stored = ["lib.py", "main.py", "other.py"]
    assert incremental._files_git_leaves_out(repo, stored) == {"lib.py": None}
    real = incremental.run_git

    def broken(args, *rest, **options):
        if ("--others" in args) != (kind == "untracked"):
            return real(args, *rest, **options)
        if failure == "missing":
            raise FileNotFoundError("git")
        if failure == "timeout":
            raise subprocess.TimeoutExpired("git", 1)
        text = options.get("text")
        return subprocess.CompletedProcess(args, 128, "" if text else b"", "" if text else b"")

    monkeypatch.setattr(incremental, "run_git", broken)
    with caplog.at_level(logging.WARNING, logger="code_review_graph.incremental"):
        assert incremental._files_git_leaves_out(repo, stored) == {}
    assert "Leaving no file out of the graph" in caplog.text
