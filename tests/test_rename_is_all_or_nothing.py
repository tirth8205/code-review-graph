"""A rename that cannot write one file changes no file at all.

``apply_refactor`` used to log a failed write and carry on, so the files
written before it kept the new name and the rest kept the old one: the
definition was renamed while an importer still asked for the old name, and
the code raised ``ImportError``. The result still said ``status: "ok"`` and
the ``refactor_id`` was dropped, so the rename could not be tried again.

These tests pin that a failed write puts back every file already written,
reports an error, names any file it could not put back, and keeps the
refactor so it can be applied once the file is writable. The failure is made
by replacing ``Path.write_bytes``, so the tests do not depend on file
permissions and run the same on Windows.

Added in PR #1222.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.refactor import _pending_refactors, _refactor_lock, apply_refactor
from code_review_graph.tools.refactor_tools import apply_refactor_func, refactor_func

_REAL_WRITE_BYTES = Path.write_bytes


@pytest.fixture(autouse=True)
def _clear_pending():
    with _refactor_lock:
        _pending_refactors.clear()
    yield
    with _refactor_lock:
        _pending_refactors.clear()


def _repo(tmp_path: Path) -> tuple[Path, dict[str, bytes]]:
    root = tmp_path / "repo"
    root.mkdir()
    files = {
        "util.py": b"def helper():\n    return 1\n",
        "app.py": b"from util import helper\r\n\r\n\r\ndef run():\r\n    return helper()\r\n",
        "zz.py": b"\xef\xbb\xbffrom util import helper\n\n\ndef zz_run():\n"
                 b"    return helper() * 2\n",
    }
    for name, data in files.items():
        (root / name).write_bytes(data)
    store = GraphStore(root / ".code-review-graph" / "graph.db")
    try:
        full_build(root, store)
    finally:
        store.close()
    return root, files


def _imports_cleanly(root: Path) -> str:
    """Import the scratch modules in a fresh interpreter and call them."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root)
    env.pop("PYTHONSTARTUP", None)
    proc = subprocess.run(
        [sys.executable, "-c", "import app, zz; print(app.run(), zz.zz_run())"],
        cwd=str(root), env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_a_locked_importer_leaves_every_file_as_it_was(tmp_path, monkeypatch):
    root, files = _repo(tmp_path)
    preview = refactor_func(
        mode="rename", old_name="helper", new_name="helper2", repo_root=str(root),
    )
    assert preview["status"] == "ok", preview

    def locked_zz(self, data):
        if self.name == "zz.py":
            raise PermissionError(13, "Permission denied", str(self))
        return _REAL_WRITE_BYTES(self, data)

    monkeypatch.setattr(Path, "write_bytes", locked_zz)
    result = apply_refactor_func(preview["refactor_id"], repo_root=str(root))

    assert result["status"] == "error", result
    assert "zz.py" in result["error"]
    # zz.py sorts last, so the other two files were written and then put back.
    assert "the 2 file(s) already written were restored" in result["error"]
    assert result["edits_applied"] == 0
    assert result["files_not_restored"] == []
    for name, data in files.items():
        assert (root / name).read_bytes() == data, name
    assert _imports_cleanly(root) == "1 2"

    monkeypatch.setattr(Path, "write_bytes", _REAL_WRITE_BYTES)
    retry = apply_refactor_func(preview["refactor_id"], repo_root=str(root))

    assert retry["status"] == "ok", retry
    assert sorted(Path(p).name for p in retry["files_modified"]) == [
        "app.py", "util.py", "zz.py",
    ]
    assert (root / "zz.py").read_bytes().startswith(b"\xef\xbb\xbffrom util import helper2\n")
    assert b"\r\n" in (root / "app.py").read_bytes()
    assert _imports_cleanly(root) == "1 2"


def test_a_file_that_cannot_be_put_back_is_named(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    names = ("a.py", "b.py", "c.py")
    for name in names:
        (tmp_path / name).write_bytes(b"from x import old_func\n")
    with _refactor_lock:
        _pending_refactors["stuck"] = {
            "refactor_id": "stuck",
            "type": "rename",
            "old_name": "old_func",
            "new_name": "new_func",
            "edits": [
                {
                    "file": str(tmp_path / name), "line": 1, "old": "old_func",
                    "new": "new_func", "confidence": "high",
                }
                for name in names
            ],
            "stats": {"high": 3, "medium": 0, "low": 0},
            "created_at": time.time(),
        }

    writes: list[str] = []

    def failing(self, data):
        writes.append(self.name)
        if self.name == "c.py":
            raise OSError(28, "No space left on device", str(self))
        if self.name == "a.py" and writes.count("a.py") > 1:
            raise OSError(28, "No space left on device", str(self))
        return _REAL_WRITE_BYTES(self, data)

    monkeypatch.setattr(Path, "write_bytes", failing)
    result = apply_refactor("stuck", tmp_path)

    assert result["status"] == "error", result
    assert result["files_not_restored"] == [str(tmp_path / "a.py")]
    assert "a.py" in result["error"]
    assert result["edits_applied"] == 0
    assert (tmp_path / "b.py").read_bytes() == b"from x import old_func\n"
    with _refactor_lock:
        assert "stuck" in _pending_refactors
