"""``inheritors_of`` must not call a zero real while generic bases go unbound (#935).

The parser stores a constructed base as written: ``class FromGeneric :
GenericBase<string>`` gives an INHERITS edge to ``GenericBase<string>``, and
nothing binds that text to the ``GenericBase`` node yet. Binding it is design
work tracked in #943. Until then ``inheritors_of GenericBase`` finds nothing,
and the confidence note used to say the graph was current, "so this 0 is a
real absence" -- the strongest claim the tool makes, and a wrong one.

This module pins only the claim: when such edges exist the note names the
spelling they use and withdraws "real absence". The stored edge target is
left alone, so #935 stays open as #943's test case.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from code_review_graph.tools.build import build_or_update_graph
from code_review_graph.tools.query import query_graph
from code_review_graph.uncertainty import MAX_CONFIDENCE_CHARS, gap_note

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

CSHARP_BASES = """\
namespace App;

public abstract class PlainBase { }
public abstract class GenericBase<T> { }
public abstract class PairBase<K, V> { }

public class FromPlain : PlainBase { }
public class FromGeneric : GenericBase<string> { }
public class FromPair : PairBase<string, System.Collections.Generic.List<int>> { }
"""

JAVA_BASES = """\
package app;
abstract class PlainBase { }
abstract class GenericBase<T> { }
interface Iface<T> { }
class FromPlain extends PlainBase { }
class FromGeneric extends GenericBase<String> implements Iface<String> { }
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args], cwd=str(repo), check=True,
        capture_output=True, timeout=30,
    )


def _built_repo(root: Path, files: dict[str, str]) -> Path:
    """Commit *files* and build, so the graph is current with HEAD."""
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / ".gitignore").write_text(".code-review-graph/\n", encoding="utf-8")
    # The build time is stored to the second, so a file written in the same
    # second reads as changed after the build. Date the sources back.
    past = time.time() - 120
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        os.utime(path, (past, past))
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "sample")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root), postprocess="none")
    assert result["status"] == "ok", result
    return root


@pytest.fixture
def csharp_repo(tmp_path: Path) -> Path:
    return _built_repo(tmp_path / "cs", {"Bases.cs": CSHARP_BASES})


@pytest.fixture
def java_repo(tmp_path: Path) -> Path:
    return _built_repo(tmp_path / "java", {"app/Bases.java": JAVA_BASES})


def _inheritors(repo: Path, target: str, detail_level: str = "standard") -> dict:
    result = query_graph(
        "inheritors_of", target, repo_root=str(repo), detail_level=detail_level,
    )
    assert result["status"] == "ok", result
    return result


@pytest.mark.parametrize("detail_level", ["standard", "minimal"])
def test_csharp_generic_base_zero_is_not_called_real(csharp_repo, detail_level):
    result = _inheritors(csharp_repo, "GenericBase", detail_level)

    assert result["result_count"] == 0
    confidence = result["confidence"]
    assert "real absence" not in confidence
    assert "'GenericBase<...>'" in confidence
    assert "#943" in confidence
    assert len(confidence) <= MAX_CONFIDENCE_CHARS


@pytest.mark.parametrize("detail_level", ["standard", "minimal"])
@pytest.mark.parametrize("target", ["GenericBase", "Iface"])
def test_java_generic_base_zero_is_not_called_real(java_repo, target, detail_level):
    result = _inheritors(java_repo, target, detail_level)

    assert result["result_count"] == 0
    confidence = result["confidence"]
    assert "real absence" not in confidence
    assert f"'{target}<...>'" in confidence


def test_unbound_edges_are_shown_but_not_counted_as_results(java_repo):
    # The reader sees the raw spelling, but no row claims an inheritor.
    result = _inheritors(java_repo, "GenericBase")

    assert result["results"] == []
    assert [edge["target"] for edge in result["edges"]] == ["GenericBase<String>"]
    assert result["edges"][0]["source"].endswith("::FromGeneric")


def test_plain_base_still_finds_its_inheritor_without_a_note(csharp_repo, java_repo):
    for repo in (csharp_repo, java_repo):
        result = _inheritors(repo, "PlainBase")

        assert [row["name"] for row in result["results"]] == ["FromPlain"]
        assert "confidence" not in result


@pytest.mark.parametrize("target", ["FromPlain", "PlainBase"])
def test_type_with_no_inheritors_of_any_spelling_is_still_a_real_absence(
    tmp_path, target,
):
    repo = _built_repo(tmp_path / "plain", {
        "Bases.cs": (
            "namespace App;\n"
            "public abstract class PlainBase { }\n"
            "public class FromPlain { }\n"
        ),
    })

    result = _inheritors(repo, target)

    assert result["result_count"] == 0
    assert "real absence" in result["confidence"]


def test_constructed_spelling_does_not_caveat_a_non_generic_csharp_type(tmp_path):
    # ``I<int>`` is a library type here; it cannot bind to the repo's
    # non-generic ``I``, so the zero for ``I`` stays a real absence.
    repo = _built_repo(tmp_path / "arity", {
        "Types.cs": (
            "namespace App;\n"
            "public interface I { }\n"
            "public class Child : I<int> { }\n"
        ),
    })

    result = _inheritors(repo, "I")

    assert result["result_count"] == 0
    assert "real absence" in result["confidence"]


def test_csharp_arity_counts_top_level_arguments_only(csharp_repo):
    # ``PairBase<string, List<int>>`` has two arguments, not three.
    result = _inheritors(csharp_repo, "PairBase")

    assert result["result_count"] == 0
    assert "'PairBase<...>'" in result["confidence"]
    assert "real absence" not in result["confidence"]


def test_partial_answer_is_flagged_when_some_bases_are_unbound(tmp_path):
    # The raw ``extends GenericBase`` is found by name; the constructed one is
    # not. A non-empty answer must still say it can be short.
    repo = _built_repo(tmp_path / "mixed", {
        "app/Bases.java": (
            "package app;\n"
            "abstract class GenericBase<T> { }\n"
            "class Raw extends GenericBase { }\n"
            "class FromGeneric extends GenericBase<String> { }\n"
        ),
    })

    for detail_level in ("standard", "minimal"):
        result = _inheritors(repo, "GenericBase", detail_level)

        assert [row["name"] for row in result["results"]] == ["Raw"]
        confidence = result["confidence"]
        assert "'GenericBase<...>'" in confidence
        assert confidence.startswith("1 inheritance edge(s)")
        assert "real absence" not in confidence


def test_only_bases_that_construct_the_type_are_counted(tmp_path):
    # ``GenericBase<int>.Inner`` is a base named Inner, and
    # ``Wrapper<App.GenericBase<int>>`` constructs Wrapper; neither is an
    # inheritor of GenericBase. A namespace-qualified spelling is.
    repo = _built_repo(tmp_path / "nested", {
        "Types.cs": (
            "namespace App;\n"
            "public class GenericBase<T> { public class Inner { } }\n"
            "public class Child : GenericBase<int>.Inner { }\n"
            "public class Wrapped : Lib.Wrapper<App.GenericBase<int>> { }\n"
            "public class Qualified : App.GenericBase<int> { }\n"
        ),
    })

    result = _inheritors(repo, "GenericBase")

    assert result["result_count"] == 0
    assert result["confidence"].startswith("1 inheritance edge(s) name 'GenericBase<...>'")
    assert [edge["target"] for edge in result["edges"]] == ["App.GenericBase<int>"]


def test_name_is_matched_literally_not_as_a_pattern(tmp_path):
    # ``_`` is a LIKE wildcard; ``My_Base`` must not match ``MyXBase<int>``.
    repo = _built_repo(tmp_path / "literal", {
        "Types.cs": (
            "namespace App;\n"
            "public class My_Base<T> { }\n"
            "public class Child : MyXBase<int> { }\n"
        ),
    })

    result = _inheritors(repo, "My_Base")

    assert result["result_count"] == 0
    assert "real absence" in result["confidence"]


def test_go_gap_note_is_unchanged(tmp_path):
    repo = _built_repo(tmp_path / "go", {
        "shape.go": (
            "package shape\n\n"
            "type Shape interface {\n\tArea() float64\n}\n"
        ),
    })

    result = _inheritors(repo, "Shape")

    assert result["result_count"] == 0
    assert result["confidence"] == gap_note("go", "inheritors_of")
