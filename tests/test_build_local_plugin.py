"""What every AI app's plugin package and web page has in common, and what is refused.

A stand-in app is always tested, and so is each app in ``scripts/local_plugin/apps``. What
one app alone needs is in its own test file.
"""

from __future__ import annotations

import re
import sys
import zipfile
from pathlib import Path

import pytest

if sys.platform == "win32":
    pytest.skip("the desktop plugin is built on and for macOS", allow_module_level=True)

from tests.local_plugin_packages import App, build, package, read, shared, site

PYTHON_COMMAND = shared.PYTHON_COMMAND


def _manifests(version: str) -> dict[str, dict]:
    entry = shared.server("chatgpt", "${ROOT}", "${ROOT}/" + PYTHON_COMMAND)
    return {"plugin.json": shared.about(version), "mcp.json": {"mcpServers": {"crg": entry}}}


@pytest.fixture
def example(tmp_path: Path) -> App:
    section = tmp_path / "example.html.tmpl"
    section.write_text(
        '<section id="example"><a href="/plugin/@FILE@">@SIZE@ MB</a> @SUM@</section>\n'
    )
    return App("chatgpt", "Example", "Example Company", _manifests, section)


@pytest.fixture(params=[None, *build.APPS], ids=lambda app: app.client if app else "example")
def any_app(request, example) -> App:
    return request.param or example


def _server(folder: Path) -> dict:
    for name in ("mcp.json", ".mcp.json", "mcp_config.json"):
        if (folder / name).exists():
            (entry,) = read(folder / name)["mcpServers"].values()
            return entry
    return read(folder / "manifest.json")["server"]["mcp_config"]


def test_an_app_starts_the_python_inside_its_own_package(any_app, tmp_path):
    folder = package(any_app, tmp_path)
    entry = _server(folder)
    words = [entry["command"], *entry["args"]]
    for wanted in (PYTHON_COMMAND, "launch.py"):
        (word,) = [word for word in words if word.endswith(f"/{wanted}")]
        root = word.removesuffix(f"/{wanted}")
        assert root == "." or re.fullmatch(r"\$\{\w+\}", root)  # Never a path on this Mac.
        assert (folder / wanted).is_file()
    assert "-I" in words
    assert words[-2:] == ["--client", any_app.client]


def test_the_client_name_is_one_the_server_knows(any_app):
    from code_review_graph.plugin_server import CLIENTS

    assert any_app.client in CLIENTS


def test_a_package_has_its_licence_version_and_no_unfilled_text(any_app, tmp_path):
    folder = package(any_app, tmp_path)
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.txt", "README.md", "assets/icon.png"):
        assert (folder / name).is_file()
    for path in folder.rglob("*"):
        if path.suffix in (".md", ".py", ".json"):
            assert not re.search(r"@[A-Z]+@", path.read_text()), path
    assert 'VERSION = "1.2.3"' in (folder / "launch.py").read_text()
    assert len((folder / "README.md").read_text().split()) > 40


def test_a_package_with_a_link_is_refused(tmp_path):
    (tmp_path / "escape").symlink_to("/etc/hosts")
    with pytest.raises(SystemExit, match="holds links"):
        build.check(tmp_path)


def test_a_package_over_the_size_limit_is_refused(tmp_path, monkeypatch):
    (tmp_path / "a").write_bytes(b"12345")
    monkeypatch.setattr(build, "MAX_BYTES", 4)
    with pytest.raises(SystemExit, match="too big"):
        build.check(tmp_path)


def test_the_archive_is_repeatable_and_keeps_programs_runnable(example, tmp_path):
    folder = package(example, tmp_path)
    first = build.pack(folder, tmp_path / "a.zip")
    assert first == build.pack(folder, tmp_path / "b.zip")
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in archive.infolist()}
    assert modes[PYTHON_COMMAND] == 0o755
    assert modes["README.md"] == 0o644


def test_every_download_is_offered_by_the_website_and_is_there(any_app, tmp_path):
    folder = site(tmp_path, any_app)
    offered = "".join(p.read_text() for p in folder.rglob("*") if p.suffix in (".html", ".json"))
    names = set(re.findall(r"/plugin/(code-review-graph-[\w.-]+)", offered))
    assert names == {build.archive_name(any_app, "1.2.3")}
    assert all((folder / name).is_file() for name in names)
    assert any_app.client[0] * 64 in offered  # Its SHA-256.


def test_the_website_loads_nothing_from_other_hosts(tmp_path, example):
    for page in site(tmp_path, *(build.APPS or [example])).rglob("*.html"):
        text = page.read_text()
        loaded = re.findall(r"<(?:img|script|link|iframe)[^>]+(?:src|href)=.([^\"' >]+)", text)
        assert loaded
        assert all(
            url.startswith(("/", "https://code-review-graph.com")) for url in loaded
        ), loaded


def test_every_grammar_the_parser_names_is_kept():
    wanted = build.grammars()
    assert {"python", "typescript", "tsx", "go", "rust", "java"} <= wanted
