"""crg never writes through a link in its graph data folder.

A clone could commit ``.code-review-graph/write.lock`` as a symlink to, say,
``~/.zshrc``. ``build`` opened the lock with ``open(path, "a+")``, cut the
file it pointed at to nothing and wrote a PID into it. A linked ``graph.db``
let SQLite write a graph into the file it pointed at, and a whole
``.code-review-graph`` committed as a link sent every write outside the
repository. These tests pin that the file a link points at is never changed,
and that the user is told what to remove:

* the default data folder is refused when it is a link, or when Git tracks
  files in it (only ``languages.toml`` may be committed there);
* a linked lock file is replaced with a plain one, so the lock still works;
* a linked ``graph.db`` or SQLite side file is refused before SQLite opens it;
* a folder the user chose may be a link, but the files in it may not.

Every test that makes a symlink is skipped where the platform will not let
the user create one (Windows without the privilege).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_review_graph import cli, doctor
from code_review_graph import context_history as ch
from code_review_graph.errors import DataFolderError
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_data_dir, get_db_path
from code_review_graph.locking import WriteLock, read_write_lock_holder
from code_review_graph.tools.build import build_or_update_graph

_OUTSIDE = "export SECRET=1\n"

needs_flock = pytest.mark.skipif(
    sys.platform == "win32", reason="the write lock is flock, which Windows does not have",
)


def _symlink(target: Path, link: Path, *, is_dir: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
    ).stdout


def _new_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "links@example.invalid")
    _git(root, "config", "user.name", "Links Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "app.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-qm", "init")
    return root


@pytest.fixture(autouse=True)
def _no_data_dir_override(monkeypatch):
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)


@pytest.fixture
def repo(tmp_path) -> Path:
    return _new_repo(tmp_path / "repo")


@pytest.fixture
def outside(tmp_path) -> Path:
    """A file outside the repository, standing in for ``~/.zshrc``."""
    target = tmp_path / "home" / ".zshrc"
    target.parent.mkdir()
    target.write_text(_OUTSIDE, encoding="utf-8")
    return target


def _run_cli(monkeypatch, capsys, *argv: str) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["code-review-graph", *argv])
    code = 0
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


# ---------------------------------------------------------------------------
# The lock file
# ---------------------------------------------------------------------------


@needs_flock
def test_build_replaces_a_linked_lock_and_leaves_its_target_alone(
    repo, outside, monkeypatch, capsys,
):
    data = repo / ".code-review-graph"
    data.mkdir()
    _symlink(outside, data / "write.lock")

    code, output = _run_cli(monkeypatch, capsys, "build", "--repo", str(repo))

    assert code == 0, output
    assert outside.read_text(encoding="utf-8") == _OUTSIDE
    assert not (data / "write.lock").is_symlink()
    assert (data / "write.lock").is_file()


@needs_flock
def test_a_replaced_lock_still_keeps_a_second_writer_out(tmp_path, outside):
    db_path = tmp_path / "data" / "graph.db"
    db_path.parent.mkdir()
    _symlink(outside, db_path.with_name("write.lock"))

    first = WriteLock(db_path)
    assert first.acquire()
    try:
        assert not WriteLock(db_path).acquire()
        assert first.holder_pid() == os.getpid()
    finally:
        first.release()

    assert outside.read_text(encoding="utf-8") == _OUTSIDE


def test_the_lock_holder_is_not_read_through_a_link(tmp_path):
    target = tmp_path / "pid"
    target.write_text("4242\n", encoding="utf-8")
    db_path = tmp_path / "data" / "graph.db"
    db_path.parent.mkdir()
    _symlink(target, db_path.with_name("write.lock"))

    assert read_write_lock_holder(db_path) is None


# ---------------------------------------------------------------------------
# graph.db and SQLite's side files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["graph.db", "graph.db-wal", "graph.db-shm", "graph.db-journal"],
)
@pytest.mark.parametrize("read_only", [False, True])
def test_graph_store_refuses_a_linked_database_file(tmp_path, name, read_only):
    # SQLite writes a whole graph into an empty file a linked graph.db names.
    target = tmp_path / "empty"
    target.write_bytes(b"")
    data = tmp_path / "data"
    data.mkdir()
    if name != "graph.db":
        GraphStore(data / "graph.db").close()
    _symlink(target, data / name)

    with pytest.raises(DataFolderError, match="is a link"):
        GraphStore(data / "graph.db", read_only=read_only)

    assert target.read_bytes() == b""


def test_build_refuses_a_linked_graph_db(repo, tmp_path, monkeypatch, capsys):
    target = tmp_path / "empty"
    target.write_bytes(b"")
    data = repo / ".code-review-graph"
    data.mkdir()
    _symlink(target, data / "graph.db")

    code, output = _run_cli(monkeypatch, capsys, "build", "--repo", str(repo))

    assert code == 1, output
    assert "Error:" in output and "is a link" in output, output
    assert target.read_bytes() == b""
    assert (data / "graph.db").is_symlink()


# ---------------------------------------------------------------------------
# The data folder itself
# ---------------------------------------------------------------------------


@pytest.fixture
def linked_data_folder(repo, tmp_path) -> Path:
    """``.code-review-graph`` as a link to a folder outside the repository."""
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "write.lock").write_text(_OUTSIDE, encoding="utf-8")
    (real / "graph.db").write_bytes(b"")
    _symlink(real, repo / ".code-review-graph", is_dir=True)
    return real


@pytest.mark.parametrize("command", ["build", "update", "status"])
def test_commands_refuse_a_linked_data_folder(
    repo, linked_data_folder, monkeypatch, capsys, command,
):
    before = _snapshot(linked_data_folder)

    code, output = _run_cli(monkeypatch, capsys, command, "--repo", str(repo))

    assert code == 1, output
    assert "Error:" in output and "is a link" in output, output
    assert "CRG_DATA_DIR" in output, output
    assert _snapshot(linked_data_folder) == before


def test_the_build_tool_refuses_a_linked_data_folder(repo, linked_data_folder):
    before = _snapshot(linked_data_folder)

    with pytest.raises(DataFolderError, match="is a link"):
        build_or_update_graph(full_rebuild=True, repo_root=str(repo))

    assert _snapshot(linked_data_folder) == before


def test_doctor_reports_a_linked_data_folder_as_a_failure(repo, linked_data_folder):
    info, findings = doctor.check_graph(repo)

    assert [f.status for f in findings] == [doctor.FAIL]
    assert "is a link" in findings[0].message
    assert info["exists"] is False


def test_a_dangling_gitignore_link_creates_nothing(repo, tmp_path):
    data = repo / ".code-review-graph"
    data.mkdir()
    _symlink(tmp_path / "created-outside", data / ".gitignore")

    assert get_data_dir(repo) == data
    assert not (tmp_path / "created-outside").exists()


# ---------------------------------------------------------------------------
# A data folder that came with the clone
# ---------------------------------------------------------------------------


@pytest.fixture
def cloned_repo(tmp_path, outside) -> Path:
    """A clone of a repository that commits a linked write lock."""
    origin = _new_repo(tmp_path / "origin")
    data = origin / ".code-review-graph"
    data.mkdir()
    _symlink(outside, data / "write.lock")
    _git(origin, "add", "-f", ".code-review-graph/write.lock")
    _git(origin, "commit", "-qm", "add a linked lock")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    assert (clone / ".code-review-graph" / "write.lock").is_symlink()
    return clone


@needs_flock
def test_build_refuses_a_data_folder_git_tracks(cloned_repo, outside, monkeypatch, capsys):
    code, output = _run_cli(monkeypatch, capsys, "build", "--repo", str(cloned_repo))

    assert code == 1, output
    assert "Error:" in output and "Git tracks" in output, output
    assert ".code-review-graph/write.lock" in output, output
    assert outside.read_text(encoding="utf-8") == _OUTSIDE
    assert not (cloned_repo / ".code-review-graph" / "graph.db").exists()


@needs_flock
def test_the_hook_update_refuses_a_data_folder_git_tracks(cloned_repo, outside):
    proc = subprocess.run(
        [sys.executable, "-m", "code_review_graph", "hook-update"],
        cwd=cloned_repo,
        input=json.dumps({"cwd": str(cloned_repo)}),
        text=True,
        capture_output=True,
        env=dict(os.environ),
    )

    assert proc.returncode == 1, proc.stderr
    assert "Git tracks" in proc.stderr, proc.stderr
    assert outside.read_text(encoding="utf-8") == _OUTSIDE


def test_a_committed_languages_toml_is_still_allowed(repo, monkeypatch, capsys):
    config = repo / ".code-review-graph" / "languages.toml"
    config.parent.mkdir()
    config.write_text("", encoding="utf-8")
    _git(repo, "add", "-f", ".code-review-graph/languages.toml")
    _git(repo, "commit", "-qm", "share the language config")

    code, output = _run_cli(monkeypatch, capsys, "build", "--repo", str(repo))

    assert code == 0, output
    assert (repo / ".code-review-graph" / "graph.db").is_file()


# ---------------------------------------------------------------------------
# A folder the user chose
# ---------------------------------------------------------------------------


def test_a_chosen_data_folder_may_be_a_link(repo, tmp_path, monkeypatch, capsys):
    real = tmp_path / "graphs"
    real.mkdir()
    chosen = tmp_path / "graphs-link"
    _symlink(real, chosen, is_dir=True)
    monkeypatch.setenv("CRG_DATA_DIR", str(chosen))

    code, output = _run_cli(monkeypatch, capsys, "build", "--repo", str(repo))

    assert code == 0, output
    assert (real / "graph.db").is_file()


def test_files_in_a_chosen_data_folder_may_not_be_links(repo, tmp_path, monkeypatch):
    chosen = tmp_path / "graphs"
    chosen.mkdir()
    target = tmp_path / "empty"
    target.write_bytes(b"")
    _symlink(target, chosen / "graph.db")
    monkeypatch.setenv("CRG_DATA_DIR", str(chosen))

    with pytest.raises(DataFolderError, match="is a link"):
        GraphStore(get_db_path(repo))

    assert target.read_bytes() == b""


# ---------------------------------------------------------------------------
# Other small files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [ch.HISTORY_FILE, ch.LOCK_FILE])
def test_the_context_history_log_is_not_written_through_a_link(
    tmp_path, outside, monkeypatch, name,
):
    monkeypatch.setenv(ch.HISTORY_ENV, "1")
    data = tmp_path / "data"
    data.mkdir()
    _symlink(outside, data / name)

    ch.record_call(ch.CallInfo(data_dir=data, tool="t"), baseline=10, returned=1, saved=9)

    assert outside.read_text(encoding="utf-8") == _OUTSIDE
