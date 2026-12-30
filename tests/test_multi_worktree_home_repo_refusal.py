"""``serve --multi-worktree`` refuses a home kept in Git only when no one named the root.

Follow-up to merge batch #1401, source PR #1264. Started below home with no
``--repo``, root discovery passes over a home ``.git``, but Git itself still
climbs to it. The authorizer then stops with a clear error. These tests pin
when it does that and when it must not:

* ``--repo`` and ``CRG_REPO_ROOT`` name the root only when they name the Git
  root itself. Naming a plain folder inside the home repository is not naming
  the home, so it is refused too, and children are not told the root was named.
* Naming the home repository itself serves it.
* Naming a linked worktree of a home kept in Git does not let a request reach
  the home checkout, and only the named root's child is trusted.
* A real repository below home is still served.
* A repository above home is refused just like one at home.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_review_graph.multi_worktree import MultiWorktreeError, WorktreeAuthorizer


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(path)],
        check=True, capture_output=True,
    )
    return path.resolve()


@pytest.fixture()
def git_home(tmp_path, monkeypatch):
    """A home folder kept in Git, with a plain folder ``sub`` below it."""
    home = _git_repo(tmp_path / "home")
    (home / "sub").mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("CRG_REPO_ROOT", raising=False)
    return home


def test_unnamed_root_below_a_git_home_is_refused(git_home, monkeypatch):
    monkeypatch.chdir(git_home / "sub")
    with pytest.raises(MultiWorktreeError, match="--repo"):
        WorktreeAuthorizer(None)


def _authorize(named: Path, named_by: str, monkeypatch) -> WorktreeAuthorizer:
    if named_by == "--repo":
        return WorktreeAuthorizer(str(named))
    monkeypatch.setenv("CRG_REPO_ROOT", str(named))
    return WorktreeAuthorizer(None)


@pytest.mark.parametrize("named_by", ["--repo", "CRG_REPO_ROOT"])
def test_a_named_subfolder_of_a_git_home_is_refused(git_home, monkeypatch, named_by):
    sub = git_home / "sub"
    monkeypatch.chdir(sub)
    with pytest.raises(MultiWorktreeError, match="--repo"):
        _authorize(sub, named_by, monkeypatch)


@pytest.mark.parametrize("named_by", ["--repo", "CRG_REPO_ROOT"])
def test_naming_the_git_home_itself_serves_it(git_home, monkeypatch, named_by):
    monkeypatch.chdir(git_home / "sub")
    authorizer = _authorize(git_home, named_by, monkeypatch)
    assert authorizer.root_named
    assert authorizer.primary_root == git_home


@pytest.mark.parametrize("named_by", ["--repo", "CRG_REPO_ROOT"])
def test_a_named_subfolder_of_a_normal_repo_is_served_but_not_trusted(
    tmp_path, monkeypatch, named_by,
):
    project = _git_repo(tmp_path / "project")
    (project / "src").mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "elsewhere")
    monkeypatch.delenv("CRG_REPO_ROOT", raising=False)
    authorizer = _authorize(project / "src", named_by, monkeypatch)
    assert authorizer.primary_root == project
    assert not authorizer.root_named


def test_a_repository_below_a_git_home_is_served(git_home, monkeypatch):
    project = _git_repo(git_home / "project")
    monkeypatch.chdir(project)
    authorizer = WorktreeAuthorizer(None)
    assert authorizer.primary_root == project
    assert not authorizer.root_named


def test_a_repository_above_home_is_refused(tmp_path, monkeypatch):
    outer = _git_repo(tmp_path / "outer")
    home = outer / "home"
    (home / "project").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("CRG_REPO_ROOT", raising=False)
    monkeypatch.chdir(home / "project")
    with pytest.raises(MultiWorktreeError, match="--repo"):
        WorktreeAuthorizer(None)


def _commit(repo: Path) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=T",
         "commit", "-q", "--allow-empty", "-m", "base"],
        check=True, capture_output=True,
    )


def test_a_named_worktree_of_a_git_home_cannot_reach_the_home(git_home, monkeypatch):
    _commit(git_home)
    worktree = git_home / "wt"
    subprocess.run(
        ["git", "-C", str(git_home), "worktree", "add", "-q", str(worktree)],
        check=True, capture_output=True,
    )
    authorizer = WorktreeAuthorizer(str(worktree))
    assert authorizer.root_named
    assert authorizer.trusts(worktree.resolve())
    with pytest.raises(MultiWorktreeError, match="home directory"):
        authorizer.authorize(str(git_home))
    assert not authorizer.trusts(git_home)


def test_only_the_named_root_child_is_trusted(tmp_path, monkeypatch):
    project = _git_repo(tmp_path / "project")
    _commit(project)
    other = tmp_path / "other"
    subprocess.run(
        ["git", "-C", str(project), "worktree", "add", "-q", str(other)],
        check=True, capture_output=True,
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "elsewhere")
    monkeypatch.delenv("CRG_REPO_ROOT", raising=False)
    authorizer = WorktreeAuthorizer(str(project))
    assert authorizer.trusts(project)
    assert authorizer.authorize(str(other)) == other.resolve()
    assert not authorizer.trusts(other.resolve())
