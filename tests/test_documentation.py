"""Regression checks for user-facing command examples."""

import re
from pathlib import Path

ROOT = Path(__file__).parents[1]
README_FILES = (
    "README.md",
    "README.hi-IN.md",
    "README.ja-JP.md",
    "README.ko-KR.md",
    "README.zh-CN.md",
)
# The extras the README lists. ``wiki`` is left out: the wiki generator does
# not use it, so only docs/TROUBLESHOOTING.md names it.
OPTIONAL_GROUPS = (
    "embeddings",
    "google-embeddings",
    "communities",
    "enrichment",
    "eval",
    "all",
)
USER_DOC_FILES = README_FILES + (
    "docs/COMMANDS.md",
    "docs/FAQ.md",
    "docs/USAGE.md",
    "code_review_graph/docs/LLM-OPTIMIZED-REFERENCE.md",
    "docs/TROUBLESHOOTING.md",
)


def test_pip_extra_examples_use_cross_shell_double_quotes():
    """Extras must survive zsh globbing without breaking Windows cmd.exe."""
    for readme_name in README_FILES:
        content = (ROOT / readme_name).read_text(encoding="utf-8")
        for group in OPTIONAL_GROUPS:
            command = f'pip install "code-review-graph[{group}]"'
            assert command in content, f"{readme_name} is missing {command}"


def test_current_user_docs_have_no_unquoted_pip_extras():
    pattern = re.compile(r"pip install code-review-graph\[[A-Za-z0-9-]+\]")
    for doc_name in USER_DOC_FILES:
        content = (ROOT / doc_name).read_text(encoding="utf-8")
        assert pattern.search(content) is None, f"unquoted pip extras in {doc_name}"


def test_github_action_references_use_current_supported_majors():
    """Keep active workflows and copy-paste examples on supported majors.

    A reference names a tag (``@v7``) or a commit with its version after it
    (``@<sha> # v7.0.1``). Anything else would hide the version, so it fails.
    """
    files = [
        ROOT / "action.yml",
        ROOT / "README.md",
        ROOT / "docs/GITHUB_ACTION.md",
        ROOT / ".github/actions/setup/action.yml",
        *(ROOT / ".github/workflows").glob("*.yml"),
    ]
    expected_majors = {"checkout": "7", "cache": "6", "setup-python": "7"}
    seen = dict.fromkeys(expected_majors, 0)
    for path in files:
        content = path.read_text(encoding="utf-8")
        for action, expected in expected_majors.items():
            for reference in re.findall(rf"actions/{action}@.*", content):
                version = re.match(
                    rf"actions/{action}@(?:v|[0-9a-f]{{40}} # v)(\d+)", reference
                )
                assert version is not None and version[1] == expected, (
                    f"{path.relative_to(ROOT)} uses {reference}; expected v{expected}"
                )
                seen[action] += 1
    assert all(seen.values()), f"found no reference to check: {seen}"


def test_pull_request_workflows_pin_every_action_to_a_commit():
    """A tag can be moved to other code; a commit cannot.

    The version after the commit is what a person reads, and what the weekly
    dependency pull request updates.
    """
    for name in (
        "workflows/ci.yml",
        "workflows/pr-review.yml",
        "workflows/pr-review-comment.yml",
        "actions/setup/action.yml",
    ):
        content = (ROOT / ".github" / name).read_text(encoding="utf-8")
        used = re.findall(r"^\s*(?:- )?uses: (.+)$", content, re.MULTILINE)
        outside = [reference for reference in used if not reference.startswith("./")]
        assert outside, f"{name} uses no action from outside, so this checks nothing"
        loose = [
            reference
            for reference in outside
            if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+(\.\d+)*", reference)
        ]
        assert not loose, f"{name}: pin these to a commit, with '# vN' after it: {loose}"


def test_codebuddy_install_docs_cover_project_artifacts():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    usage = (ROOT / "docs/USAGE.md").read_text(encoding="utf-8")

    assert "install --platform codebuddy" in readme
    for artifact in (
        ".mcp.json",
        "CODEBUDDY.md",
        ".codebuddy/settings.json",
        ".codebuddy/skills/<name>/SKILL.md",
    ):
        assert artifact in usage


def test_zed_remote_setup_docs_explain_local_checkout_workaround():
    """Keep the host/config mismatch from #828 discoverable from the platform list."""
    troubleshooting = (ROOT / "docs/TROUBLESHOOTING.md").read_text(encoding="utf-8")
    usage = (ROOT / "docs/USAGE.md").read_text(encoding="utf-8")

    heading = "### 6. Zed native agent cannot see MCP in an SSH project"
    assert heading in troubleshooting
    section = troubleshooting.split(heading, 1)[1].split("\n---", 1)[0]
    for detail in (
        "context_servers",
        "user-level settings",
        "remote host",
        "local checkout",
        "cwd",
        "code-review-graph install --platform zed",
        "code-review-graph build",
        "https://github.com/tirth8205/code-review-graph/issues/828",
    ):
        assert detail in section, f"Zed troubleshooting is missing {detail}"
    assert "TROUBLESHOOTING.md#6-zed-native-agent-cannot-see-mcp-in-an-ssh-project" in usage


def test_schema_version_is_current_everywhere_it_is_written_down():
    """The places CI's schema-sync job does not reach.

    schema-sync compares ``migrations.py`` against the VS Code extension only.
    The schema version is also written down in prose that ships — ``docs/`` is
    in the sdist — and in the Action's cache key, and each of those drifted
    behind the migrations at least once.
    """
    from code_review_graph.migrations import LATEST_VERSION

    schema_doc = (ROOT / "docs/schema.md").read_text(encoding="utf-8")
    assert f"The current schema version is {LATEST_VERSION}," in schema_doc, (
        f"docs/schema.md does not state schema version {LATEST_VERSION}"
    )
    assert f"| {LATEST_VERSION} |" in schema_doc, (
        f"docs/schema.md has no migration table row for v{LATEST_VERSION}"
    )

    troubleshooting = (ROOT / "docs/TROUBLESHOOTING.md").read_text(encoding="utf-8")
    assert f"this build understands v{LATEST_VERSION})" in troubleshooting, (
        "the sample newer-database error in docs/TROUBLESHOOTING.md names a "
        f"version other than v{LATEST_VERSION}"
    )

    for name in ("action.yml", "docs/GITHUB_ACTION.md"):
        content = (ROOT / name).read_text(encoding="utf-8")
        segments = set(re.findall(r"schema(\d+)", content))
        assert segments == {str(LATEST_VERSION)}, (
            f"{name} names cache schema segment(s) {sorted(segments)}; "
            f"expected only schema{LATEST_VERSION}"
        )

def test_codex_install_docs_cover_global_skill_and_runtime_scope():
    """The user guide covers the Codex skill; the README links to it."""
    content = (ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
    assert "$CODEX_HOME" in content
    assert "skills/code-review-graph" in content
    assert "WSL" in content or "Windows" in content
    assert "read-only CLI" in content


def test_release_version_is_current_everywhere_it_is_written_down():
    """The package version, in every place a release has to move it.

    A release bumps ``pyproject.toml`` and ``__version__``; the copy-paste
    Action pins, the tag the Docker section clones, the user guide, the
    feature list, the changelog heading and the bug-report form each have to
    move with them, and the form had asked for 2.3.5 through four releases.
    The version may have four numbers, as 2.4.0.1 does.
    """
    from code_review_graph import __version__

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version = "([^"]+)"$', pyproject, re.MULTILINE)
    assert declared is not None and declared.group(1) == __version__, (
        "pyproject.toml and code_review_graph.__version__ disagree"
    )

    for name in README_FILES + ("docs/GITHUB_ACTION.md",):
        content = (ROOT / name).read_text(encoding="utf-8")
        pins = set(re.findall(r"tirth8205/code-review-graph@v([0-9][^\s]*)", content))
        assert pins == {__version__}, (
            f"{name} pins the Action at {sorted(pins)}; expected v{__version__}"
        )

    # The Docker section, in the user guide, builds the image from the newest
    # release tag.
    usage = (ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
    tags = set(re.findall(r"git clone --branch v([0-9][^\s]*) ", usage))
    assert tags == {__version__}, (
        f"docs/USAGE.md clones tag {sorted(tags)} for Docker; expected v{__version__}"
    )

    expected = {
        "docs/USAGE.md": f"Applies to code-review-graph {__version__}.",
        "docs/FEATURES.md": f"## v{__version__} (Current)",
        "CHANGELOG.md": f"## [{__version__}] - ",
        ".github/ISSUE_TEMPLATE/bug_report.yml": f'placeholder: "{__version__}"',
    }
    for name, text in expected.items():
        content = (ROOT / name).read_text(encoding="utf-8")
        assert text in content, f"{name} does not say {text!r}"
    features = (ROOT / "docs/FEATURES.md").read_text(encoding="utf-8")
    assert features.count("(Current)") == 1, "docs/FEATURES.md marks more than one Current"


def test_releasing_doc_names_every_file_a_release_moves():
    """docs/RELEASING.md is the release checklist (crg-4eb.3). It must name
    each file the version check above reads, and be reachable from the
    contributor guide and the docs index."""
    releasing = (ROOT / "docs/RELEASING.md").read_text(encoding="utf-8")
    for name in (
        "pyproject.toml",
        "code_review_graph/__init__.py",
        "uv.lock",
        "CHANGELOG.md",
        "docs/FEATURES.md",
        "docs/USAGE.md",
        "docs/GITHUB_ACTION.md",
        "README.md",
        ".github/ISSUE_TEMPLATE/bug_report.yml",
    ):
        assert f"`{name}`" in releasing, f"docs/RELEASING.md does not name {name}"
    assert "(docs/RELEASING.md)" in (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "(RELEASING.md)" in (ROOT / "docs/INDEX.md").read_text(encoding="utf-8")


RAW_DIAGRAM_URL = "https://raw.githubusercontent.com/tirth8205/code-review-graph/main/diagrams/"


def test_readme_stays_short():
    """The README is a front page. Detail goes in docs/ and is linked, and the
    figures are shown, not folded away in drop-downs."""
    for name in README_FILES:
        content = (ROOT / name).read_text(encoding="utf-8")
        lines = content.count("\n")
        assert lines <= 300, f"{name} has {lines} lines; move detail into docs/"
        assert "<details" not in content, f"{name} hides content in a <details> drop-down"


def test_readme_images_use_raw_main_urls():
    """PyPI shows the README without the repository, so a relative image path
    is a broken image there. Each figure points at the raw file on main."""
    image = re.compile(r'<img\b[^>]*?src="([^"]*)"|!\[[^\]]*\]\(\s*([^)\s]+)', re.IGNORECASE)
    for name in README_FILES:
        content = (ROOT / name).read_text(encoding="utf-8")
        sources = [a or b for a, b in image.findall(content)]
        diagrams = [src for src in sources if "diagrams/" in src]
        assert diagrams, f"{name} shows no figure from diagrams/"
        for src in diagrams:
            assert src.startswith(RAW_DIAGRAM_URL), (
                f"{name}: {src} does not start with {RAW_DIAGRAM_URL}"
            )
            assert (ROOT / "diagrams" / src[len(RAW_DIAGRAM_URL):]).is_file(), (
                f"{name}: {src} names a file that is not in diagrams/"
            )
