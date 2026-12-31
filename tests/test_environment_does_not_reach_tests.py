"""The caller's own settings never reach a test, a shared fixture or an import.

With ``CRG_DATA_DIR`` or an API key set in the shell, hundreds of tests failed:
the per-test fixture cleared a few names, but a module-wide fixture runs before
it, and some settings are read while the product is imported. ``conftest.py``
now clears them all before either. Each test here runs pytest again as a child,
with a hostile shell and the real ``conftest.py``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
ROOT = TESTS.parent

PROBE = """\
import json, os, subprocess
from pathlib import Path
import pytest
from code_review_graph import constants
from code_review_graph.registry import Registry

SEEN = {}

def look():
    return {
        "env": {k: v for k, v in os.environ.items()
                if k.startswith("CRG_") or k.endswith("_API_KEY") or k == "CODEX_HOME"},
        "registry": str(Registry()._path),
        "git_name": subprocess.run(["git", "config", "--global", "user.name"],
                                   capture_output=True, text=True).stdout.strip(),
        "git_signs": subprocess.run(["git", "config", "commit.gpgsign"],
                                    capture_output=True, text=True).stdout.strip(),
    }

@pytest.fixture(scope="module")
def shared():
    SEEN["shared fixture"] = look()

def test_probe(shared):
    SEEN["test"] = look()
    SEEN["limit read on import"] = constants.MAX_IMPACT_NODES
    Path(os.environ["PROBE_OUT"]).write_text(json.dumps(SEEN))
"""


def _run_probe(
    tmp_path: Path, env: dict[str, str], *args: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    folder = tmp_path / "probe"
    folder.mkdir()
    (folder / "test_probe.py").write_text(PROBE, encoding="utf-8")
    (folder / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    out = tmp_path / "seen.json"
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("CRG_", "PYTEST_"))}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args, "-p", "conftest",
         "--rootdir", str(folder), "-c", str(folder / "pytest.ini"), str(folder)],
        env={**clean, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(TESTS), str(ROOT)]),
             "PROBE_OUT": str(out), **env},
        cwd=folder, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    return result, out


def test_the_callers_settings_reach_neither_a_test_nor_a_shared_fixture(tmp_path: Path) -> None:
    from code_review_graph.constants import MAX_IMPACT_NODES

    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\n\tname = Real Person\n[commit]\n\tgpgsign = true\n", encoding="utf-8"
    )
    hostile = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "CRG_HOME": str(tmp_path / "real-state"),
        "CRG_DATA_DIR": str(tmp_path / "elsewhere"),
        "CRG_REPO_ROOT": str(tmp_path),
        "CRG_MAX_IMPACT_NODES": "3",
        "CRG_SOMETHING_ADDED_LATER": "1",
        "CODEX_HOME": str(tmp_path / "codex"),
        **{f"{name}_API_KEY": "fake" for name in (
            "ANTHROPIC", "CRG_OPENAI", "GEMINI", "GOOGLE", "MINIMAX", "OPENAI", "VOYAGE",
        )},
    }
    kept = {"CRG_FUZZ_INPUTS": "7", "CRG_PROPERTY_EXAMPLES": "8", "CRG_UPDATE_GOLDEN": "0"}
    result, out = _run_probe(tmp_path, {**hostile, **kept})
    assert result.returncode == 0, result.stdout + result.stderr

    seen = json.loads(out.read_text(encoding="utf-8"))
    assert MAX_IMPACT_NODES != 3
    assert seen["limit read on import"] == MAX_IMPACT_NODES
    for place in ("shared fixture", "test"):
        env = seen[place]["env"]
        state = env.pop("CRG_HOME")
        assert not Path(state).is_relative_to(tmp_path), place
        assert Path(seen[place]["registry"]).is_relative_to(state), place
        assert env == kept, place
        assert seen[place]["git_name"] == "CRG Test", place
        assert seen[place]["git_signs"] == "", place


def test_every_test_switch_is_unknown_to_the_product() -> None:
    """A setting the product reads must be cleared, so it cannot be a switch."""
    source = "\n".join(
        path.read_text(encoding="utf-8") for path in (ROOT / "code_review_graph").rglob("*.py")
    )
    product = set(re.findall(r"CRG_[A-Z0-9_]+", source))
    assert "CRG_DATA_DIR" in product, "the scan found nothing"
    conftest = (TESTS / "conftest.py").read_text(encoding="utf-8")
    block = conftest.split("_TEST_SWITCHES = ", 1)[1].split("_CONFIG_DIRS", 1)[0]
    switches = re.findall(r'"(CRG_[A-Z_]+)"', block)
    assert len(switches) == 9
    assert not [name for name in product if name.startswith(tuple(switches))]


@pytest.mark.parametrize(
    ("missing", "message"),
    [
        (("igraph",), "these are not installed: igraph;"),
        (("igraph", "jedi"), "these are not installed: igraph, jedi;"),
        ((), None),
    ],
)
def test_a_run_that_needs_the_extras_stops_without_them(
    tmp_path: Path, missing: tuple[str, ...], message: str | None
) -> None:
    lines = ["import sys", "from importlib.machinery import ModuleSpec", "from types import *"]
    for name in ("igraph", "jedi"):
        # None makes Python treat the module as missing, installed or not.
        lines.append(
            f"sys.modules[{name!r}] = None" if name in missing else
            f"m = ModuleType({name!r}); m.__spec__ = ModuleSpec({name!r}, None); "
            f"sys.modules[{name!r}] = m"
        )
    (tmp_path / "fake_extras.py").write_text("\n".join(lines), encoding="utf-8")
    result, out = _run_probe(tmp_path, {"CRG_REQUIRE_EXTRAS": "1"}, "-p", "fake_extras")
    output = result.stdout + result.stderr
    assert (result.returncode == 0) is (message is None), output
    assert out.exists() is (message is None), "no test may run without the extras"
    if message:
        assert message in output


def test_a_missing_extra_is_fine_when_the_run_did_not_ask(tmp_path: Path) -> None:
    (tmp_path / "fake_extras.py").write_text(
        "import sys\nsys.modules['igraph'] = sys.modules['jedi'] = None\n", encoding="utf-8"
    )
    result, out = _run_probe(tmp_path, {}, "-p", "fake_extras")
    assert result.returncode == 0, result.stdout + result.stderr
    assert out.exists()
