"""``serve --multi-worktree`` serves only the repository's own, listed worktrees.

Found by changing the checks one at a time and seeing no test fail; there is no
public issue number. Each test needs one check in ``multi_worktree.py`` and
fails without it, even where a later check would still refuse the folder with
a less useful message.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from code_review_graph import multi_worktree
from code_review_graph.multi_worktree import (
    MultiWorktreeError,
    MultiWorktreeRouter,
    WorktreeAuthorizer,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


def _repository(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "first")
    return root.resolve()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _repository(tmp_path / "repo")


def _worktree(repo: Path, name: str) -> Path:
    path = repo.parent / name
    _git(repo, "worktree", "add", "-q", "-b", name, str(path))
    return path.resolve()


def test_a_copy_of_a_worktree_folder_is_refused(repo: Path) -> None:
    """The copy's ``.git`` file names the same repository, but Git does not list it.

    Nothing else stops it: the copy passes every other check.
    """
    worktree = _worktree(repo, "review")
    copy = repo.parent / "copy"
    shutil.copytree(worktree, copy)
    authorizer = WorktreeAuthorizer(str(repo))

    assert authorizer.authorize(str(worktree)) == worktree
    with pytest.raises(MultiWorktreeError, match="not an active linked worktree"):
        authorizer.authorize(str(copy))


def test_a_worktree_git_no_longer_lists_is_refused(repo: Path) -> None:
    """The list is read again for each request, not kept from the start."""
    worktree = _worktree(repo, "review")
    authorizer = WorktreeAuthorizer(str(repo))
    assert authorizer.authorize(str(worktree)) == worktree

    moved = worktree.rename(repo.parent / "moved")
    with pytest.raises(MultiWorktreeError, match="not an active linked worktree"):
        authorizer.authorize(str(moved))


def test_another_repository_is_refused_by_name(repo: Path, tmp_path: Path) -> None:
    other = _repository(tmp_path / "other")
    with pytest.raises(MultiWorktreeError) as refused:
        WorktreeAuthorizer(str(repo)).authorize(str(other))
    assert str(refused.value) == "repo_root must be the primary repository or a linked worktree"


@pytest.mark.parametrize("raw_root", ["", None, 7, ["/"]])
def test_a_root_that_is_not_a_path_is_refused_as_such(repo: Path, raw_root: object) -> None:
    with pytest.raises(MultiWorktreeError) as refused:
        WorktreeAuthorizer(str(repo)).authorize(raw_root)
    assert str(refused.value) == "repo_root must be a non-empty absolute path"


def test_a_folder_that_is_not_in_git_is_refused(repo: Path, tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(MultiWorktreeError, match="Git command failed: rev-parse"):
        WorktreeAuthorizer(str(repo)).authorize(str(plain))


def test_a_worktree_swapped_for_a_link_does_not_get_a_child(repo: Path, monkeypatch) -> None:
    """A folder can change between the request and the start of its server.

    Here it becomes a link to another worktree. That one is allowed too, so
    only the check that the root is still the same folder can stop the child.
    """
    asked = _worktree(repo, "asked")
    other = _worktree(repo, "other")
    authorizer = WorktreeAuthorizer(str(repo))
    assert authorizer.authorize(str(asked)) == asked
    asked.rename(repo.parent / "moved")
    asked.symlink_to(other, target_is_directory=True)
    assert authorizer.authorize(str(asked)) == other

    started: list[list[str]] = []

    class Subprocess:
        PIPE = subprocess.PIPE

        @staticmethod
        def Popen(command: list[str], **_kwargs: object) -> None:  # noqa: N802
            started.append(command)
            raise OSError("no child may start in this test")

    monkeypatch.setattr(multi_worktree, "subprocess", Subprocess)
    router = MultiWorktreeRouter(authorizer, None, False)
    with pytest.raises(MultiWorktreeError, match="worktree root changed during child startup"):
        router.get_child(asked)
    assert started == []
    assert router.children == {}
    assert router.db_paths == {}


def test_a_root_git_cannot_answer_for_is_refused(repo: Path, monkeypatch) -> None:
    worktree = _worktree(repo, "review")
    authorizer = WorktreeAuthorizer(str(repo))

    def hangs(command: list[str], **kwargs: float) -> None:
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(multi_worktree, "run_git", hangs)
    with pytest.raises(MultiWorktreeError, match="Git command failed: rev-parse"):
        authorizer.authorize(str(worktree))


def test_a_worktree_is_refused_when_home_cannot_be_found(repo: Path, monkeypatch) -> None:
    """It might be the home folder, so the answer is no. The main root is still served."""
    worktree = _worktree(repo, "review")
    authorizer = WorktreeAuthorizer(str(repo))

    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", no_home)
    with pytest.raises(MultiWorktreeError, match="home directory or a folder above it"):
        authorizer.authorize(str(worktree))
    assert authorizer.authorize(str(repo)) == repo


def test_a_worktree_that_is_home_or_holds_it_is_refused(repo: Path, monkeypatch) -> None:
    worktree = _worktree(repo, "users")
    below = worktree / "me"
    below.mkdir()
    authorizer = WorktreeAuthorizer(str(repo))
    for home in (worktree, below):
        monkeypatch.setattr(Path, "home", lambda home=home: home)
        with pytest.raises(MultiWorktreeError, match="home directory or a folder above it"):
            authorizer.authorize(str(worktree))
