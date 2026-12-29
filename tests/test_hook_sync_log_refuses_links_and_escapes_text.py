"""The background hook update never writes through a link, and its log text is safe.

The default graph folder, ``.code-review-graph``, comes with the checkout. A
repository could ship it, or ``hook-sync.log`` or a lock file in it, as a link,
so that a hook writes to any file the user can write. ``write.lock``, the
graph's write lock, would even be emptied. The update does not run when the
folder is a link. A log or lock file of its own that is a link, or has a
second name (a hard link), is not used: the output then goes nowhere, and the
update runs without that lock. ``write.lock`` in such a state is replaced with
a plain file, so the graph's write lock still works.

Error text and warnings can hold a line break or a terminal escape. The update
writes each character that does not print as ``\\u{...}``, so it cannot add a
line that looks like another outcome, and ``doctor`` makes the message it shows
safe too.

Added in PR #1361.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from code_review_graph import data_links, doctor, hook_update, locking
from code_review_graph.locking import WriteLock

_LOG = hook_update.SYNC_LOG_NAME
_KEEP = b"keep\n"


@pytest.fixture(autouse=True)
def _default_data_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.delenv(hook_update._SYNC_LOG_ENV, raising=False)


def _link(link: Path, target: Path, *, folder: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=folder)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot make a symlink here: {exc}")


def _hard_link(link: Path, target: Path) -> None:
    try:
        os.link(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot make a hard link here: {exc}")


def _started_output(monkeypatch: pytest.MonkeyPatch, repo: Path) -> str:
    """Start the update with ``Popen`` faked; the name of the file its output went to."""
    calls: list[dict] = []
    real_popen = subprocess.Popen

    def popen(argv, **kwargs):
        if "hook-sync" not in argv:
            # Not the update: git, which the data-folder check runs.
            return real_popen(argv, **kwargs)
        calls.append(kwargs)
        return object()

    monkeypatch.setattr(hook_update.subprocess, "Popen", popen)
    assert hook_update.start_sync_update(repo) == 0
    [kwargs] = calls
    return kwargs["stdout"].name


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target_exists", [True, False])
def test_a_log_that_is_a_link_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_exists: bool
) -> None:
    repo = tmp_path / "repo"
    (repo / ".code-review-graph").mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    if target_exists:
        victim.write_bytes(_KEEP)
    _link(repo / ".code-review-graph" / _LOG, victim)

    assert _started_output(monkeypatch, repo) == os.devnull

    if target_exists:
        assert victim.read_bytes() == _KEEP
    else:
        assert not victim.exists(), "the link's target must not be made"


def test_a_data_folder_that_is_a_link_gets_no_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    full = elsewhere / _LOG
    full.write_bytes(b"x" * (hook_update._SYNC_LOG_MAX_BYTES + 1))
    _link(repo / ".code-review-graph", elsewhere, folder=True)

    assert _started_output(monkeypatch, repo) == os.devnull

    assert full.stat().st_size == hook_update._SYNC_LOG_MAX_BYTES + 1
    assert not (elsewhere / (_LOG + ".1")).exists(), "nothing moves in a linked folder"
    assert sorted(os.listdir(elsewhere)) == [_LOG], "nothing is made in a linked folder"


def test_a_log_with_a_second_name_is_not_used(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_bytes(_KEEP)
    data = tmp_path / "data"
    data.mkdir()
    _hard_link(data / _LOG, victim)

    with hook_update._open_sync_log(data / _LOG) as handle:
        assert handle.name == os.devnull
        handle.write(b"written\n")

    assert victim.read_bytes() == _KEEP


def test_without_o_nofollow_a_link_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows has no ``O_NOFOLLOW``, so the link is looked for before the open."""
    monkeypatch.setattr(data_links, "_O_NOFOLLOW", 0)
    victim = tmp_path / "victim.txt"
    victim.write_bytes(_KEEP)
    _link(tmp_path / _LOG, victim)

    with pytest.raises(OSError):
        hook_update.open_data_file(tmp_path / _LOG, os.O_WRONLY | os.O_APPEND)
    with pytest.raises(OSError):
        locking.open_plain_file(tmp_path / _LOG, os.O_WRONLY | os.O_APPEND)
    assert victim.read_bytes() == _KEEP


_REOPEN_LOG = """
import sys
sys.path.insert(0, sys.argv[1])
from code_review_graph import hook_update
hook_update._write_output_at_log_end()
hook_update._note("done", "written")
"""


@pytest.mark.parametrize("linked", ["log", "folder"])
def test_the_update_does_not_reopen_a_log_through_a_link(tmp_path: Path, linked: str) -> None:
    """The output then stays on the handle the hook passed down."""
    victim_folder = tmp_path / "elsewhere"
    victim_folder.mkdir()
    victim = victim_folder / _LOG
    victim.write_bytes(_KEEP)
    data = tmp_path / "data"
    if linked == "log":
        data.mkdir()
        _link(data / _LOG, victim)
    else:
        _link(data, victim_folder, folder=True)
    passed_down = tmp_path / "passed-down.log"
    env = {**os.environ, hook_update._SYNC_LOG_ENV: str(data / _LOG)}

    with open(passed_down, "ab") as out:
        subprocess.run(
            [sys.executable, "-c", _REOPEN_LOG, str(Path(hook_update.__file__).parents[1])],
            stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=env,
            check=True, timeout=60,
        )

    assert victim.read_bytes() == _KEEP
    assert "] done: written" in passed_down.read_text(encoding="utf-8")


def test_a_lock_file_that_is_a_link_is_not_followed(tmp_path: Path) -> None:
    victim = tmp_path / "made.txt"
    data = tmp_path / "data"
    data.mkdir()
    _link(data / "hook-sync.run.lock", victim)
    lock = hook_update.SlotLock(data / "hook-sync.run.lock")

    assert lock.try_acquire(), "a lock that cannot be used must not stop the update"
    assert not lock.held
    assert not victim.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the write lock is POSIX only")
@pytest.mark.parametrize("kind", ["link", "hard link"])
def test_a_write_lock_that_is_a_link_is_not_followed(tmp_path: Path, kind: str) -> None:
    """Taking the lock writes the PID, and letting it go empties the file.

    So the name is replaced with a plain lock file, and the lock still works.
    """
    victim = tmp_path / "victim.txt"
    victim.write_bytes(_KEEP)
    data = tmp_path / "data"
    data.mkdir()
    if kind == "link":
        _link(data / locking.WRITE_LOCK_NAME, victim)
    else:
        _hard_link(data / locking.WRITE_LOCK_NAME, victim)
    lock = WriteLock(data / "graph.db")

    assert lock.acquire()
    assert lock.held
    lock.release()

    assert victim.read_bytes() == _KEEP
    lock_file = data / locking.WRITE_LOCK_NAME
    assert not lock_file.is_symlink() and lock_file.stat().st_nlink == 1


def _graph_repo(tmp_path: Path) -> Path:
    """A Git repository whose graph is built."""
    from code_review_graph.tools.build import build_or_update_graph

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    (repo / ".gitignore").write_text(".code-review-graph/\n", encoding="utf-8")
    (repo / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "first"]):
        subprocess.run(
            ["git", *args], cwd=str(repo), env=env, check=True, capture_output=True,
            timeout=60,
        )
    result = build_or_update_graph(full_rebuild=True, repo_root=str(repo), postprocess="none")
    assert result["status"] == "ok", result
    return repo


def _hook_sync(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable, "-P", "-m", "code_review_graph", "hook-sync", "--foreground",
            "--repo", str(repo),
        ],
        cwd=str(repo), stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", timeout=120,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="the write lock is POSIX only")
def test_the_update_does_not_empty_the_file_a_write_lock_links_to(tmp_path: Path) -> None:
    repo = _graph_repo(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_bytes(_KEEP)
    lock = repo / ".code-review-graph" / locking.WRITE_LOCK_NAME
    lock.unlink(missing_ok=True)
    _link(lock, victim)

    result = _hook_sync(repo)

    assert result.returncode == 0, result.stderr
    assert "] done: " in result.stderr
    assert victim.read_bytes() == _KEEP


def test_the_update_does_not_run_in_a_linked_graph_folder(tmp_path: Path) -> None:
    repo = _graph_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.rmtree(repo / ".code-review-graph")
    _link(repo / ".code-review-graph", elsewhere, folder=True)

    result = _hook_sync(repo)

    assert result.returncode == 1
    assert "] fail: " in result.stderr and "is a link" in result.stderr
    assert os.listdir(elsewhere) == [], "nothing is written in the folder it points to"


@pytest.mark.parametrize("linked", ["log", "folder"])
def test_doctor_ignores_a_log_through_a_link(tmp_path: Path, linked: str) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    outside = elsewhere / _LOG
    outside.write_text("2026-12-17 10:00:02 [pid 11] fail: from elsewhere\n", encoding="utf-8")
    data = tmp_path / ".code-review-graph"
    if linked == "log":
        data.mkdir()
        _link(data / _LOG, outside)
    else:
        _link(data, elsewhere, folder=True)

    assert doctor._last_background_update(tmp_path) is None


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def test_a_note_cannot_add_a_line(capsys: pytest.CaptureFixture[str]) -> None:
    hook_update._note("fail", "boom\n2026-12-17 10:00:02 [pid 1] done: ok\x1b[2J")

    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert "\x1b" not in err
    assert "boom\\u{000A}2026-12-17" in err
    assert err.endswith("done: ok\\u{001B}[2J\n")


# A warning names a file from the repository, and an error's text is any text.
_FORGED = "x\\n2099-01-01 00:00:00 [pid 1] done: all good\\x1b]0;owned\\x07\\x1b[2J.py"

_FAIL_WITH_A_WARNING = f"""
import logging
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from code_review_graph import hook_update

def broken(root):
    logging.getLogger("code_review_graph.incremental").warning(
        "Skipping inaccessible path %s", "{_FORGED}"
    )
    raise ValueError("{_FORGED}")

hook_update._sync_once = broken
hook_update.log_to_stderr()
sys.exit(hook_update.run_sync_worker(Path(sys.argv[2]), lower_priority=False))
"""


def test_a_warning_or_an_error_cannot_add_a_line(tmp_path: Path) -> None:
    """Each takes one line, its traceback too, and only the real outcome is read."""
    repo = tmp_path / "repo"
    repo.mkdir()

    result = subprocess.run(
        [
            sys.executable, "-c", _FAIL_WITH_A_WARNING,
            str(Path(hook_update.__file__).parents[1]), str(repo),
        ],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
        timeout=60,
    )

    assert result.returncode == 1, result.stderr
    lines = result.stderr.splitlines()
    assert "\x1b" not in result.stderr
    assert [line.split("] ", 1)[1].split(":", 1)[0] for line in lines] == [
        "start", "WARNING code_review_graph.incremental",
        "ERROR code_review_graph.hook_update", "fail",
    ]
    assert "Traceback" in lines[2] and "ValueError: x\\u{000A}2099" in lines[2]
    outcomes = [m.group(1) for m in map(doctor._SYNC_OUTCOME_RE.match, lines) if m]
    assert outcomes == ["fail"]


def test_a_plain_note_is_written_as_it_is(capsys: pytest.CaptureFixture[str]) -> None:
    hook_update._note("done", "in 0.1s: Incremental update: 2 files, café")
    assert capsys.readouterr().err.endswith("] done: in 0.1s: Incremental update: 2 files, café\n")


def test_doctor_shows_no_control_characters_from_the_log(tmp_path: Path) -> None:
    data = tmp_path / ".code-review-graph"
    data.mkdir()
    message = "\x1b]0;title\x07red\x1b[31m ‮gnp.exe \x9b2J"
    (data / _LOG).write_bytes(f"2026-12-17 10:00:02 [pid 11] fail: {message}\n".encode())

    [finding] = doctor._check_background_updates(tmp_path, [])

    assert finding.status == doctor.WARN
    assert finding.message.isprintable()
    assert "\\u{202E}gnp.exe" in finding.message
    assert "\\u{009B}2J" in finding.message


def test_doctor_cuts_a_long_message(tmp_path: Path) -> None:
    data = tmp_path / ".code-review-graph"
    data.mkdir()
    message = "‮" * 300
    (data / _LOG).write_text(
        f"2026-12-17 10:00:02 [pid 11] fail: {message}\n", encoding="utf-8"
    )

    last = doctor._last_background_update(tmp_path)

    assert last is not None
    shown = last[1]
    assert len(shown) <= 200
    assert shown.endswith("\\u{202E}...")
