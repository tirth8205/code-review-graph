"""Implicit import searches stop below an enclosing home checkout.

Issue #1255, PR #1390.
"""

import os
from pathlib import Path

import pytest

from code_review_graph.parser import CodeParser


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "home"
    (root / "project" / "src").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: root))
    return root.resolve()


def _resolve(parser, home, language):
    ext, module = {"python": ("py", "Shared.Util"), "php": ("php", r"Shared\Util")}[language]
    caller = home / "project" / "src" / f"caller.{ext}"
    caller.touch()
    target = home / "Shared" / f"Util.{ext}"
    target.parent.mkdir(exist_ok=True)
    target.touch()
    return parser._resolve_module_to_file(module, str(caller), language)


@pytest.mark.parametrize("language", ["python", "php"])
@pytest.mark.parametrize("marker", [".git", ".svn", "above"])
def test_home_checkout_does_not_expand_implicit_imports(home, marker, language):
    if marker == "above":
        (home.parent / ".git").mkdir()
    else:
        (home / marker).mkdir()
    assert _resolve(CodeParser(), home, language) is None


@pytest.mark.parametrize("language", ["python", "php"])
def test_explicit_repository_still_wins(home, language):
    (home / ".git").mkdir()
    assert _resolve(CodeParser(home), home, language)
    assert _resolve(CodeParser(home / "project"), home, language) is None


@pytest.mark.parametrize("marker", [".git", ".svn"])
def test_nearest_checkout_below_home_still_wins(home, marker):
    (home / ".git").mkdir()
    repo = home / "project"
    (repo / marker).mkdir()
    parser = CodeParser()
    assert parser._import_repo_boundary(str(repo / "src" / "a.py")) == repo
    assert parser._php_repository_boundary(repo / "src") == repo


def test_composer_in_home_does_not_own_a_nested_loose_file(home):
    (home / ".git").mkdir()
    (home / "composer.json").write_text(
        r'{"autoload":{"psr-4":{"Acme\\":"Shared/"}}}', encoding="utf-8",
    )
    (home / "Shared").mkdir()
    (home / "Shared" / "Util.php").touch()
    caller = home / "project" / "src" / "a.php"
    caller.touch()
    parser = CodeParser()
    assert parser._resolve_module_to_file(r"Acme\Util", str(caller), "php") is None
    (caller.parent / "Local.php").touch()
    assert parser._resolve_module_to_file("Local", str(caller), "php")


def test_python_loose_file_still_imports_its_neighbours(home):
    (home / ".git").mkdir()
    caller = home / "project" / "src" / "a.py"
    caller.touch()
    near = caller.parent / "near.py"
    near.touch()
    found = CodeParser()._resolve_module_to_file("near", str(caller), "python")
    assert found is not None
    assert Path(found).resolve() == near.resolve()


def test_no_home_available_preserves_nearby_repository_lookup(home, monkeypatch):
    def missing(cls):
        raise RuntimeError("home unavailable")

    monkeypatch.setattr(Path, "home", classmethod(missing))
    repo = home / "project"
    (repo / ".git").mkdir()
    parser = CodeParser()
    assert parser._import_repo_boundary(str(repo / "src" / "a.py")) == repo
    assert parser._php_repository_boundary(repo / "src") == repo


def test_launchers_can_redirect_home_without_exposing_the_account_checkout(home, monkeypatch):
    (home / ".git").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home.parent / "redirected"))
    if os.name == "nt":
        monkeypatch.setenv("HOMEDRIVE", home.drive)
        monkeypatch.setenv("HOMEPATH", str(home)[len(home.drive):])
    else:
        import pwd

        account = pwd.getpwuid(os.getuid())
        monkeypatch.setattr(
            pwd, "getpwuid",
            lambda uid: type(account)((*account[:5], str(home), account[6])),
        )
    assert _resolve(CodeParser(), home, "php") is None
    assert _resolve(CodeParser(), home, "python") is None
