"""Destructive-regression tests for the safe uninstall workflow.

Every test uses a fake home and repository.  The real user configuration must
never be reachable from this suite.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph import skills, uninstall


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _write_json(path: Path, value: object) -> None:
    _write(path, json.dumps(value, indent=2) + "\n")


def _read_jsonc(path: Path) -> object:
    return json.loads(skills._strip_jsonc(path.read_text(encoding="utf-8")))


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    # conftest pins HERMES_HOME to its own temp dir so no test can reach the
    # real config. Re-point it inside this fake home so the Hermes platform
    # is exercised within the user-scope boundary uninstall enforces.
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    # The same holds for DSH_HOME, which conftest also pins.
    monkeypatch.setenv("DSH_HOME", str(home / ".dsh"))
    return home


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git" / "hooks").mkdir(parents=True)
    return repo


@pytest.mark.parametrize("platform_name", tuple(skills.PLATFORMS))
def test_uninstall_removes_mcp_entry_for_every_current_platform_spec(
    platform_name: str,
    fake_repo: Path,
    fake_home: Path,
) -> None:
    """The uninstall inventory follows PLATFORMS, including future path changes."""
    spec = skills.PLATFORMS[platform_name]
    config_path = spec["config_path"](fake_repo)
    if spec["format"] == "toml":
        _write(
            config_path,
            "theme = \"dark\"\n\n"
            "[mcp_servers.code-review-graph]\n"
            "command = \"code-review-graph\"\n\n"
            "[mcp_servers.other]\ncommand = \"other\"\n",
        )
    elif spec["format"] == "dsh-patch":
        _write(
            config_path,
            "- id: model\n"
            "  config: {theme: dark}\n"
            "- insert:\n"
            "    - id: mcp-code-review-graph\n"
            "      name: '@deepseek-ai/dsh-mcp-client'\n"
            "      config: {serverName: code-review-graph, transport: stdio,\n"
            "               command: code-review-graph, args: [serve]}\n",
        )
    elif spec["format"] == "yaml":
        _write(
            config_path,
            "theme: dark\n\n"
            f"{spec['key']}:\n"
            "  code-review-graph:\n"
            "    command: code-review-graph\n"
            "  other:\n"
            "    url: https://example.test/mcp\n",
        )
    else:
        if spec["format"] == "array":
            container: object = [
                {"name": "code-review-graph", "command": "code-review-graph"},
                {"name": "other", "url": "https://example.test/mcp"},
            ]
        else:
            container = {
                "code-review-graph": {"command": "code-review-graph"},
                "other": {"url": "https://example.test/mcp"},
            }
        _write_json(config_path, {spec["key"]: container, "theme": "dark"})

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert report.errors == []
    if spec["format"] == "toml":
        text = config_path.read_text(encoding="utf-8")
        assert "[mcp_servers.code-review-graph]" not in text
        assert "[mcp_servers.other]" in text
        assert 'theme = "dark"' in text
    elif spec["format"] == "dsh-patch":
        assert config_path.read_text(encoding="utf-8") == (
            "- id: model\n  config: {theme: dark}\n"
        )
    elif spec["format"] == "yaml":
        import yaml

        data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert set(data[spec["key"]]) == {"other"}
        assert data["theme"] == "dark"
    else:
        data = _read_jsonc(config_path)
        container = data[spec["key"]]
        if spec["format"] == "array":
            assert [entry["name"] for entry in container] == ["other"]
        else:
            assert set(container) == {"other"}
        assert data["theme"] == "dark"


def test_uninstall_mimo_jsonc_removes_only_crg_entry(
    fake_repo: Path, fake_home: Path
) -> None:
    config = fake_repo / ".mimocode" / "mimocode.jsonc"
    _write(
        config,
        '{\n'
        '  // preserve MiMo settings\n'
        '  "$schema": "https://mimo.xiaomi.com/mimocode/config.json",\n'
        '  "theme": "dark",\n'
        '  "mcp": {\n'
        '    "code-review-graph": {"type": "local", "command": ["crg"]},\n'
        '    "other": {"type": "local", "command": ["other"]}\n'
        '  }\n'
        '}\n',
    )
    json_config = config.with_suffix(".json")
    _write(json_config, '{"theme": "light"}\n')

    report = uninstall.run(repo=fake_repo, keep_data=True, platforms=["mimo"])

    assert report.errors == []
    assert "preserve MiMo settings" in config.read_text(encoding="utf-8")
    assert _read_jsonc(config) == {
        "$schema": "https://mimo.xiaomi.com/mimocode/config.json",
        "theme": "dark",
        "mcp": {"other": {"type": "local", "command": ["other"]}},
    }
    assert json_config.read_text(encoding="utf-8") == '{"theme": "light"}\n'


def _mimo_entry_in_both_files(repo: Path) -> tuple[Path, Path]:
    """Install into ``mimocode.json``, then into a ``mimocode.jsonc`` added later.

    MiMo Code loads both files, so both registrations are live.
    """
    json_config, jsonc_config = skills._mimo_config_paths(repo)
    assert skills.install_platform_configs(repo, target="mimo") == ["MiMo Code"]
    _write(
        jsonc_config,
        '{\n'
        '  // added by the user after the first install\n'
        '  "theme": "dark",\n'
        '  "mcp": {\n'
        '    "other": {"type": "local", "command": ["other"]}\n'
        '  }\n'
        '}\n',
    )
    assert skills.install_platform_configs(repo, target="mimo") == ["MiMo Code"]
    for path in (json_config, jsonc_config):
        assert "code-review-graph" in _read_jsonc(path)["mcp"]  # type: ignore[index]
    return json_config, jsonc_config


@pytest.mark.parametrize("platforms", [["mimo"], None], ids=["unbind", "full"])
def test_uninstall_mimo_cleans_both_config_files(
    fake_repo: Path, fake_home: Path, platforms: list[str] | None
) -> None:
    """Review of #688: an entry left in either MiMo file stays registered."""
    json_config, jsonc_config = _mimo_entry_in_both_files(fake_repo)

    report = uninstall.run(repo=fake_repo, keep_data=True, platforms=platforms)

    assert report.errors == []
    assert _read_jsonc(json_config) == {"mcp": {}}
    assert "// added by the user after the first install" in jsonc_config.read_text(
        encoding="utf-8"
    )
    assert _read_jsonc(jsonc_config) == {
        "theme": "dark",
        "mcp": {"other": {"type": "local", "command": ["other"]}},
    }
    # "mimocode.json" is a prefix of "mimocode.jsonc", so match up to the bracket.
    for path in (json_config, jsonc_config):
        assert any(line.startswith(f"{path} (") for line in report.edited_paths)


def test_uninstall_dry_run_lists_both_mimo_files_and_writes_nothing(
    fake_repo: Path, fake_home: Path
) -> None:
    json_config, jsonc_config = _mimo_entry_in_both_files(fake_repo)
    before = {path: path.read_bytes() for path in (json_config, jsonc_config)}

    report = uninstall.run(repo=fake_repo, keep_data=True, platforms=["mimo"], dry_run=True)

    assert report.errors == []
    assert {path: path.read_bytes() for path in before} == before
    for path in (json_config, jsonc_config):
        assert any(
            line.startswith(f"{path} (would remove")
            for line in report.edited_paths
        ), report.edited_paths


def test_platform_inventory_is_derived_not_hard_coded(
    fake_repo: Path,
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = fake_repo / ".future-editor" / "mcp.json"
    monkeypatch.setitem(
        skills.PLATFORMS,
        "future-editor",
        {
            "name": "Future Editor",
            "config_path": lambda root: root / ".future-editor" / "mcp.json",
            "key": "servers",
            "detect": lambda: True,
            "format": "object",
            "needs_type": False,
        },
    )
    _write_json(config, {"servers": {"code-review-graph": {}, "mine": {}}})

    uninstall.run(repo=fake_repo, keep_data=True)

    assert _read_jsonc(config) == {"servers": {"mine": {}}}


def test_copilot_cli_uninstall_removes_current_and_legacy_entries(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    """Uninstall cleans every CRG key ever written without touching user data."""
    config = fake_home / ".copilot" / "mcp-config.json"
    _write_json(
        config,
        {
            "mcpServers": {
                "code-review-graph": {"type": "local"},
                "current-server": {"command": "keep-current"},
            },
            "servers": {
                "code-review-graph": {},
                "legacy-server": {"command": "keep-legacy"},
            },
            "theme": "dark",
        },
    )

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert report.errors == []
    assert _read_jsonc(config) == {
        "mcpServers": {
            "current-server": {"command": "keep-current"},
        },
        "servers": {
            "legacy-server": {"command": "keep-legacy"},
        },
        "theme": "dark",
    }


def test_source_pr_legacy_mcp_paths_remain_supported(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    repo_legacy = fake_repo / ".opencode.json"
    user_legacy = fake_home / ".cursor" / "mcp.json"
    for path in (repo_legacy, user_legacy):
        _write_json(
            path,
            {"mcpServers": {"code-review-graph": {}, "other": {}}},
        )

    uninstall.run(repo=fake_repo, keep_data=True)

    for path in (repo_legacy, user_legacy):
        assert _read_jsonc(path) == {"mcpServers": {"other": {}}}


@pytest.mark.parametrize("platform_name", ["zed", "opencode"])
def test_jsonc_comments_trailing_commas_and_https_survive(
    platform_name: str,
    fake_repo: Path,
    fake_home: Path,
) -> None:
    spec = skills.PLATFORMS[platform_name]
    path = spec["config_path"](fake_repo)
    _write(
        path,
        "{\n"
        "  // keep top-level comment\n"
        f'  "{spec["key"]}": {{\n'
        "    // remove only the next member\n"
        '    "code-review-graph": {"command": "code-review-graph"},\n'
        "    // keep server comment\n"
        '    "other": {"url": "https://example.test/a//b"},\n'
        "  },\n"
        "  // keep trailing comment\n"
        '  "theme": "dark",\n'
        "}\n",
    )

    uninstall.run(repo=fake_repo, keep_data=True)

    raw = path.read_text(encoding="utf-8")
    assert "keep top-level comment" in raw
    assert "remove only the next member" in raw
    assert "keep server comment" in raw
    assert "keep trailing comment" in raw
    assert "https://example.test/a//b" in raw
    assert "code-review-graph" not in raw
    assert _read_jsonc(path)[spec["key"]]["other"]["url"].startswith("https://")


def test_gemini_shared_settings_removes_mcp_and_owned_hooks(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    settings = fake_repo / ".gemini" / "settings.json"
    _write_json(
        settings,
        {
            "mcpServers": {
                "code-review-graph": {"command": "code-review-graph"},
                "other": {"command": "other"},
            },
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "bash .gemini/hooks/crg-session-start.sh",
                            }
                        ],
                    },
                    {"matcher": "", "hooks": [{"command": "user-session-hook"}]},
                ],
                "AfterTool": [
                    {
                        "matcher": "write_file|replace",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "bash .gemini/hooks/crg-update.sh",
                            }
                        ],
                    }
                ],
            },
            "theme": "dark",
        },
    )
    for filename in ("crg-session-start.sh", "crg-update.sh"):
        _write(fake_repo / ".gemini" / "hooks" / filename, "#!/bin/sh\n")

    uninstall.run(repo=fake_repo, keep_data=True)

    data = _read_jsonc(settings)
    assert set(data["mcpServers"]) == {"other"}
    assert data["hooks"]["SessionStart"] == [
        {"matcher": "", "hooks": [{"command": "user-session-hook"}]}
    ]
    assert "AfterTool" not in data["hooks"]
    assert data["theme"] == "dark"
    assert not (fake_repo / ".gemini" / "hooks" / "crg-session-start.sh").exists()
    assert not (fake_repo / ".gemini" / "hooks" / "crg-update.sh").exists()


def test_cursor_shared_hooks_directory_keeps_unrelated_scripts(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    cursor_dir = fake_home / ".cursor"
    config = skills.generate_cursor_hooks_config()
    config["hooks"]["sessionStart"].append({"command": "user-session-hook"})
    _write_json(cursor_dir / "hooks.json", config)
    for filename in skills._cursor_hook_scripts():
        _write(cursor_dir / "hooks" / filename, "#!/bin/sh\n")
    _write(cursor_dir / "hooks" / "my-company-hook.sh", "#!/bin/sh\n")

    uninstall.run(repo=fake_repo, keep_data=True)

    assert (cursor_dir / "hooks").is_dir()
    assert (cursor_dir / "hooks" / "my-company-hook.sh").exists()
    for filename in skills._cursor_hook_scripts():
        assert not (cursor_dir / "hooks" / filename).exists()
    data = _read_jsonc(cursor_dir / "hooks.json")
    assert data["hooks"]["sessionStart"] == [{"command": "user-session-hook"}]


def test_hook_cleanup_handles_owned_entries_and_mixed_nested_groups(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    owned = skills.generate_cursor_hooks_config()["hooks"]["sessionStart"][0]["command"]
    hooks_path = fake_home / ".cursor" / "hooks.json"
    _write_json(
        hooks_path,
        {
            "hooks": {
                "sessionStart": [
                    {"command": owned},
                    {
                        "matcher": "",
                        "hooks": [
                            {"command": owned},
                            {"command": "user-session-hook"},
                        ],
                    },
                ]
            }
        },
    )

    uninstall.run(repo=fake_repo, keep_data=True)

    assert _read_jsonc(hooks_path) == {
        "hooks": {
            "sessionStart": [
                {"matcher": "", "hooks": [{"command": "user-session-hook"}]}
            ]
        }
    }


def test_source_pr_legacy_hook_commands_are_removed_exactly(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    repo_arg = json.dumps(fake_repo.resolve().as_posix())
    legacy_repo_command = (
        "git rev-parse --git-dir >/dev/null 2>&1"
        " && code-review-graph update --skip-flows"
        f" --repo {repo_arg}"
        " || true"
    )
    legacy_codex_command = (
        "git rev-parse --git-dir >/dev/null 2>&1"
        " && code-review-graph status"
        " || echo 'Not a git repo, skipping'"
    )
    _write_json(
        fake_repo / ".claude" / "settings.json",
        {"hooks": {"PostToolUse": [{"hooks": [{"command": legacy_repo_command}]}]}},
    )
    _write_json(
        fake_home / ".codex" / "hooks.json",
        {"hooks": {"SessionStart": [{"hooks": [{"command": legacy_codex_command}]}]}},
    )

    uninstall.run(repo=fake_repo, keep_data=True)

    assert _read_jsonc(fake_repo / ".claude" / "settings.json") == {}
    assert _read_jsonc(fake_home / ".codex" / "hooks.json") == {}


def test_removes_codex_hooks_every_release_wrote(fake_home: Path, fake_repo: Path):
    """The v2.3.9 commands are no longer what the installer generates."""
    released = {
        "PostToolUse": (
            "cat >/dev/null || true; git rev-parse --git-dir >/dev/null 2>&1"
            " && code-review-graph update --skip-flows || true"
        ),
        "SessionStart": (
            "cat >/dev/null || true; git rev-parse --git-dir >/dev/null 2>&1"
            " && code-review-graph status || echo 'Not a git repo, skipping'"
        ),
    }
    path = fake_home / ".codex" / "hooks.json"
    _write_json(
        path,
        {
            "hooks": {
                event: [{"hooks": [{"type": "command", "command": command}]}]
                for event, command in released.items()
            }
        },
    )

    uninstall.run(repo=fake_repo, keep_data=True)

    assert _read_jsonc(path) == {}


@pytest.mark.parametrize("settings_dir", [".claude", ".qoder", ".codebuddy"])
def test_removes_project_edit_hooks_every_release_wrote(
    fake_home: Path, fake_repo: Path, settings_dir: str
):
    """The edit hook moved to hook-update (#311); older ones must still go."""
    repo_arg = json.dumps(fake_repo.resolve().as_posix())
    released = [
        # v2.3.3
        "git rev-parse --git-dir >/dev/null 2>&1"
        f" && code-review-graph update --skip-flows --repo {repo_arg} || true",
        # v2.3.4 - v2.3.6
        "cat >/dev/null || true; git rev-parse --git-dir >/dev/null 2>&1"
        f" && code-review-graph update --skip-flows --repo {repo_arg} || true",
        # v2.3.7 - v2.3.9
        "cat >/dev/null || true; command -v code-review-graph >/dev/null 2>&1 || exit 0;"
        " git rev-parse --git-dir >/dev/null 2>&1 && code-review-graph update"
        ' --skip-flows --repo "$(git rev-parse --show-toplevel 2>/dev/null)" || true',
    ]
    path = fake_repo / settings_dir / "settings.json"
    for command in released:
        _write_json(
            path,
            {
                "model": "kept",
                "hooks": {
                    "PostToolUse": [
                        {
                            "matcher": "Edit|Write",
                            "hooks": [{"type": "command", "command": command}],
                        }
                    ]
                },
            },
        )

        uninstall.run(repo=fake_repo, keep_data=True)

        assert _read_jsonc(path) == {"model": "kept"}, command


def test_shared_skill_directories_keep_user_files_and_unrelated_skills(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    generated_roots = [
        fake_repo / ".claude" / "skills",
        fake_repo / ".gemini" / "skills",
        fake_repo / ".codebuddy" / "skills",
    ]
    generated_slug = next(iter(skills._SKILLS)).removesuffix(".md")
    for root in generated_roots:
        _write(root / generated_slug / "SKILL.md", "generated\n")
        _write(root / generated_slug / "notes.txt", "keep\n")
        _write(root / "user-skill" / "SKILL.md", "keep\n")

    # What install actually writes since #909: the workflows bundled in the
    # distribution, in a repository that has no top-level skills/ of its own.
    bundled = skills.bundled_skill_names()
    assert bundled, "no bundled skills found to exercise the Qoder path"
    for name in bundled:
        _write(fake_repo / ".qoder" / "skills" / name / "SKILL.md", "bundled\n")
    _write(fake_repo / ".qoder" / "skills" / bundled[0] / "notes.txt", "keep\n")

    # What releases before #909 wrote: a copy of the target project's own
    # top-level skills/ directory. Those copies must still be removable.
    _write(fake_repo / "skills" / "project-skill" / "SKILL.md", "source\n")
    _write(fake_repo / ".qoder" / "skills" / "project-skill" / "SKILL.md", "copy\n")
    _write(fake_repo / ".qoder" / "skills" / "project-skill" / "notes.txt", "keep\n")
    _write(fake_repo / ".qoder" / "skills" / "user-skill" / "SKILL.md", "keep\n")

    uninstall.run(repo=fake_repo, keep_data=True)

    for root in generated_roots:
        assert not (root / generated_slug / "SKILL.md").exists()
        assert (root / generated_slug / "notes.txt").exists()
        assert (root / "user-skill" / "SKILL.md").exists()
    for name in bundled:
        assert not (fake_repo / ".qoder" / "skills" / name / "SKILL.md").exists()
    assert (fake_repo / ".qoder" / "skills" / bundled[0] / "notes.txt").exists()
    assert not (fake_repo / ".qoder" / "skills" / "project-skill" / "SKILL.md").exists()
    assert (fake_repo / ".qoder" / "skills" / "project-skill" / "notes.txt").exists()
    assert (fake_repo / ".qoder" / "skills" / "user-skill" / "SKILL.md").exists()


def test_qoder_skills_are_removed_without_a_repository_skills_directory(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    """The shape a real user repository has: install's own bundled workflows.

    Deriving the list from ``<repo>/skills`` removed none of them, because a
    normal project has no such directory (#909).
    """
    assert not (fake_repo / "skills").exists()
    bundled = skills.bundled_skill_names()
    assert bundled, "no bundled skills found to exercise the Qoder path"
    for name in bundled:
        _write(fake_repo / ".qoder" / "skills" / name / "SKILL.md", "bundled\n")

    uninstall.run(repo=fake_repo, keep_data=True)

    for name in bundled:
        assert not (fake_repo / ".qoder" / "skills" / name / "SKILL.md").exists()


def test_instruction_inventory_and_git_hook_are_surgical(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    instruction_paths = ["CLAUDE.md", *skills._PLATFORM_INSTRUCTION_FILES]
    for relative in instruction_paths:
        section = skills._PLATFORM_INSTRUCTION_CUSTOM_SECTIONS.get(
            relative,
            (skills._CLAUDE_MD_SECTION_MARKER, skills._CLAUDE_MD_SECTION),
        )[1]
        _write(
            fake_repo / relative,
            "user instructions\n\n" + section,
        )
    hook = fake_repo / ".git" / "hooks" / "pre-commit"
    _write(
        hook,
        "#!/bin/sh\necho user-hook\n"
        "# Installed by code-review-graph. Remove this file to disable pre-commit graph checks.\n"
        "if command -v code-review-graph >/dev/null 2>&1; then\n"
        "    code-review-graph update || true\n"
        "    code-review-graph detect-changes --brief || true\n"
        "fi\n",
    )

    uninstall.run(repo=fake_repo, keep_data=True)

    for relative in instruction_paths:
        assert (fake_repo / relative).read_text(encoding="utf-8") == "user instructions\n"
    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\necho user-hook\n"


def test_uninstall_cleans_current_and_legacy_copilot_instruction_paths(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    """Both Copilot paths lose only the generated CRG instruction section."""
    paths = (
        fake_repo
        / ".github"
        / "instructions"
        / "code-review-graph.instructions.md",
        fake_repo / ".github" / "code-review-graph.instruction.md",
    )
    for path in paths:
        _write(path, "# User notes\n\n" + skills._COPILOT_SECTION)

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert report.errors == []
    for path in paths:
        assert path.read_text(encoding="utf-8") == "# User notes\n"


def _legacy_claude_section() -> str:
    """The longest recorded pre-guardrails CLAUDE.md-shaped block."""
    return next(
        block
        for block in skills.LEGACY_INSTRUCTION_SECTIONS
        if not block.startswith("---\n")
    )


def test_uninstall_removes_a_section_written_by_an_older_release(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    """Removal used to match only the running version's text, so a block from
    any earlier release survived an explicit uninstall (#314)."""
    path = fake_repo / "CLAUDE.md"
    _write(path, "user instructions\n\n" + _legacy_claude_section())

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert report.errors == []
    assert path.read_text(encoding="utf-8") == "user instructions\n"
    assert report.skipped_paths == []


def test_uninstall_removes_the_current_section_including_its_end_marker(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    path = fake_repo / "CLAUDE.md"
    _write(path, "user instructions\n\n" + skills._CLAUDE_MD_SECTION)

    uninstall.run(repo=fake_repo, keep_data=True)

    remaining = path.read_text(encoding="utf-8")
    assert remaining == "user instructions\n"
    assert skills._CLAUDE_MD_SECTION_END_MARKER not in remaining


def test_uninstall_leaves_a_hand_edited_section_alone_and_reports_it(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    path = fake_repo / "CLAUDE.md"
    content = "user prefix\n\n" + _legacy_claude_section().replace(
        "### Key Tools", "### Key Tools (our notes)"
    )
    _write(path, content)

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert path.read_text(encoding="utf-8") == content
    assert any(str(path) in item and "left unchanged" in item for item in report.skipped_paths)


def test_uninstall_keeps_user_content_on_both_sides_of_the_block(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    head = "# House rules\n\nNever force push.\n\n"
    tail = "\n## Deploy notes\n\nRun the migration first.\n"
    path = fake_repo / "CLAUDE.md"
    _write(path, head + _legacy_claude_section() + tail)

    uninstall.run(repo=fake_repo, keep_data=True)

    remaining = path.read_text(encoding="utf-8")
    assert remaining == (
        "# House rules\n\nNever force push.\n\n## Deploy notes\n\nRun the migration first.\n"
    )
    assert skills._CLAUDE_MD_SECTION_MARKER not in remaining
    # One blank line where the block was, not a pileup left by the removal.
    assert "\n\n\n" not in remaining


def test_uninstall_clears_every_duplicate_stale_block(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    """Repeat installs used to stack blocks (#558); removal must clear them all."""
    older = [
        block
        for block in skills.LEGACY_INSTRUCTION_SECTIONS
        if not block.startswith("---\n")
    ]
    path = fake_repo / "CLAUDE.md"
    _write(path, "user instructions\n\n" + older[0] + "\n" + older[1] + "\n" + older[0])

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert report.errors == []
    assert path.read_text(encoding="utf-8") == "user instructions\n"


def test_install_then_uninstall_restores_the_file_byte_for_byte(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    original = "# House rules\n\nNever force push.\n"
    path = fake_repo / "CLAUDE.md"
    _write(path, original)

    skills.inject_claude_md(fake_repo)
    assert path.read_text(encoding="utf-8") != original

    uninstall.run(repo=fake_repo, keep_data=True)

    assert path.read_text(encoding="utf-8") == original


def test_uninstall_removes_older_sections_from_every_instruction_path(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    older_claude = _legacy_claude_section()
    older_copilot = next(
        block for block in skills.LEGACY_INSTRUCTION_SECTIONS if block.startswith("---\n")
    )
    relatives = ["CLAUDE.md", *skills._PLATFORM_INSTRUCTION_FILES]
    for relative in relatives:
        custom = relative in skills._PLATFORM_INSTRUCTION_CUSTOM_SECTIONS
        _write(
            fake_repo / relative,
            "user instructions\n\n" + (older_copilot if custom else older_claude),
        )

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert report.errors == []
    for relative in relatives:
        assert (fake_repo / relative).read_text(encoding="utf-8") == "user instructions\n"


def test_modified_instruction_section_is_not_guessed_or_truncated(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    path = fake_repo / "CLAUDE.md"
    content = (
        "user prefix\n"
        f"{skills._CLAUDE_MD_SECTION_MARKER}\n"
        "user modified this formerly generated section\n"
        "user suffix that must not be truncated\n"
    )
    _write(path, content)

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert path.read_text(encoding="utf-8") == content
    assert any(str(path) in item and "left unchanged" in item for item in report.skipped_paths)


def test_only_installer_owned_gitignore_block_is_removed(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    gitignore = fake_repo / ".gitignore"
    _write(
        gitignore,
        "dist/\n# Added by code-review-graph\n.code-review-graph/\ncoverage/\n",
    )

    uninstall.run(repo=fake_repo, keep_data=True)

    assert gitignore.read_text(encoding="utf-8") == "dist/\ncoverage/\n"

    # An unmarked entry may have been written by the user before install.
    _write(gitignore, "dist/\n.code-review-graph/\n")
    uninstall.run(repo=fake_repo, keep_data=True)
    assert gitignore.read_text(encoding="utf-8") == "dist/\n.code-review-graph/\n"


def test_dry_run_is_meaningful_and_byte_for_byte_read_only(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    config = fake_repo / ".mcp.json"
    _write_json(config, {"mcpServers": {"code-review-graph": {}}})
    data = fake_repo / ".code-review-graph" / "graph.db"
    data.parent.mkdir()
    data.write_bytes(b"graph")
    plugin = fake_home / ".config" / "opencode" / "plugins" / "crg-plugin.ts"
    _write(plugin, "plugin")
    before = {
        path: path.read_bytes()
        for path in (config, data, plugin)
    }

    report = uninstall.run(repo=fake_repo, dry_run=True)

    assert report.total_actions >= 3
    assert any(str(config) in action for action in report.edited_paths)
    assert any(str(data.parent) in action for action in report.removed_paths)
    for path, content in before.items():
        assert path.read_bytes() == content


@pytest.mark.parametrize("failure_point", ("fsync", "replace"))
def test_failed_atomic_config_write_preserves_original_bytes(
    failure_point: str,
    fake_repo: Path,
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = fake_repo / ".mcp.json"
    _write_json(
        config,
        {"mcpServers": {"code-review-graph": {}, "other": {"command": "mine"}}},
    )
    original = config.read_bytes()

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(f"simulated {failure_point} failure")

    monkeypatch.setattr(uninstall.os, failure_point, fail)

    report = uninstall.run(
        repo=fake_repo,
        keep_data=True,
        keep_user_configs=True,
    )

    assert config.read_bytes() == original
    assert not list(config.parent.glob(f".{config.name}.*.tmp"))
    assert any(
        str(config) in error and f"simulated {failure_point} failure" in error
        for error in report.errors
    )


def test_atomic_config_replace_preserves_file_mode(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    config = fake_repo / ".mcp.json"
    _write_json(config, {"mcpServers": {"code-review-graph": {}, "other": {}}})
    config.chmod(0o640)
    original_mode = stat.S_IMODE(config.stat().st_mode)

    report = uninstall.run(
        repo=fake_repo,
        keep_data=True,
        keep_user_configs=True,
    )

    assert report.errors == []
    assert stat.S_IMODE(config.stat().st_mode) == original_mode
    assert _read_jsonc(config) == {"mcpServers": {"other": {}}}


def test_non_repository_directory_is_refused_without_deleting_data(
    tmp_path: Path,
    fake_home: Path,
) -> None:
    ordinary_directory = tmp_path / "ordinary-directory"
    data = ordinary_directory / ".code-review-graph" / "unrelated.txt"
    config = ordinary_directory / ".mcp.json"
    _write(data, "not owned by CRG")
    _write_json(config, {"mcpServers": {"code-review-graph": {}}})

    report = uninstall.run(
        repo=ordinary_directory,
        keep_user_configs=True,
    )

    assert data.read_text(encoding="utf-8") == "not owned by CRG"
    assert _read_jsonc(config) == {"mcpServers": {"code-review-graph": {}}}
    assert report.total_actions == 0
    assert any(
        str(ordinary_directory) in item and "Git or SVN repository" in item
        for item in report.skipped_paths
    )


def test_repository_subdirectory_normalises_to_vcs_root(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    nested = fake_repo / "src" / "package"
    nested.mkdir(parents=True)
    data = fake_repo / ".code-review-graph" / "graph.db"
    data.parent.mkdir()
    data.write_bytes(b"graph")

    report = uninstall.run(
        repo=nested,
        keep_user_configs=True,
    )

    assert report.errors == []
    assert not data.parent.exists()


def test_symlink_and_out_of_boundary_paths_are_skipped(
    fake_repo: Path,
    fake_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside_data = tmp_path / "outside-data"
    outside_data.mkdir()
    _write(outside_data / "keep.txt", "keep")
    try:
        os.symlink(outside_data, fake_repo / ".code-review-graph", target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows account lacks symbolic-link privilege")
        raise

    outside_config = tmp_path / "outside-config.json"
    _write_json(outside_config, {"servers": {"code-review-graph": {}, "other": {}}})
    monkeypatch.setitem(
        skills.PLATFORMS,
        "malicious-path",
        {
            "name": "Malicious",
            "config_path": lambda root: outside_config,
            "key": "servers",
            "detect": lambda: True,
            "format": "object",
            "needs_type": False,
        },
    )

    report = uninstall.run(repo=fake_repo)

    assert (outside_data / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (fake_repo / ".code-review-graph").is_symlink()
    assert _read_jsonc(outside_config)["servers"] == {
        "code-review-graph": {},
        "other": {},
    }
    assert any("boundary" in item or "symlink" in item for item in report.skipped_paths)


def test_malformed_config_is_unchanged_and_other_cleanup_continues(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    malformed = fake_repo / ".cursor" / "mcp.json"
    _write(malformed, '{"mcpServers": { this is not JSON')
    malformed_toml = fake_home / ".codex" / "config.toml"
    _write(
        malformed_toml,
        'broken = "unterminated\n[mcp_servers.code-review-graph]\ncommand = "crg"\n',
    )
    valid = fake_repo / ".mcp.json"
    _write_json(valid, {"mcpServers": {"code-review-graph": {}, "other": {}}})

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert malformed.read_text(encoding="utf-8") == '{"mcpServers": { this is not JSON'
    assert malformed_toml.read_text(encoding="utf-8").startswith('broken = "unterminated')
    assert _read_jsonc(valid) == {"mcpServers": {"other": {}}}
    assert any(str(malformed) in item and "parse" in item for item in report.skipped_paths)
    assert any(str(malformed_toml) in item and "parse" in item for item in report.skipped_paths)


def test_partial_filesystem_failure_is_reported_and_does_not_stop_cleanup(
    fake_repo: Path,
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = fake_repo / ".code-review-graph.db"
    blocked.write_bytes(b"db")
    removable = fake_repo / ".code-review-graph.db-wal"
    removable.write_bytes(b"wal")
    original_unlink = Path.unlink

    def fail_one(path: Path, *args: object, **kwargs: object) -> None:
        if path == blocked:
            raise PermissionError("simulated denial")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_one)

    report = uninstall.run(repo=fake_repo)

    assert blocked.exists()
    assert not removable.exists()
    assert any(str(blocked) in error and "simulated denial" in error for error in report.errors)


def test_second_run_is_idempotent(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    config = fake_repo / ".mcp.json"
    _write_json(config, {"mcpServers": {"code-review-graph": {}, "other": {}}})

    first = uninstall.run(repo=fake_repo, keep_data=True)
    second = uninstall.run(repo=fake_repo, keep_data=True)

    assert first.total_actions == 1
    assert second.total_actions == 0
    assert second.errors == []
    assert _read_jsonc(config) == {"mcpServers": {"other": {}}}


def test_keep_flags_preserve_data_and_user_configuration(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    repo_data = fake_repo / ".code-review-graph"
    repo_data.mkdir()
    (repo_data / "graph.db").write_bytes(b"db")
    legacy = fake_repo / ".code-review-graph.db"
    legacy.write_bytes(b"db")
    user_data = fake_home / ".code-review-graph"
    user_data.mkdir()
    (user_data / "registry.json").write_text("{}", encoding="utf-8")
    user_config = fake_home / ".qwen" / "settings.json"
    _write_json(user_config, {"mcpServers": {"code-review-graph": {}}})

    uninstall.run(
        repo=fake_repo,
        keep_data=True,
        keep_user_configs=True,
    )

    assert repo_data.exists()
    assert legacy.exists()
    assert user_data.exists()
    assert "code-review-graph" in _read_jsonc(user_config)["mcpServers"]


def test_all_repos_reads_registry_before_removing_user_data(
    fake_repo: Path,
    fake_home: Path,
    tmp_path: Path,
) -> None:
    registered = tmp_path / "registered"
    (registered / ".git").mkdir(parents=True)
    registered_config = registered / ".mcp.json"
    _write_json(registered_config, {"mcpServers": {"code-review-graph": {}}})
    external_data = tmp_path / "external-data"
    external_data.mkdir()
    (external_data / "graph.db").write_bytes(b"keep")
    registry_dir = fake_home / ".code-review-graph"
    registry_dir.mkdir()
    _write_json(
        registry_dir / "registry.json",
        {"repos": [{"path": str(registered), "data_dir": str(external_data)}]},
    )

    report = uninstall.run(repo=fake_repo, all_repos=True)

    assert _read_jsonc(registered_config) == {"mcpServers": {}}
    assert not registry_dir.exists()
    assert (external_data / "graph.db").read_bytes() == b"keep"
    assert any(str(external_data) in item and "retained" in item for item in report.skipped_paths)


def test_cli_dry_run_and_confirmation_are_safe(
    fake_repo: Path,
    fake_home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from code_review_graph import cli

    config = fake_repo / ".mcp.json"
    _write_json(config, {"mcpServers": {"code-review-graph": {}}})

    with patch.object(
        sys,
        "argv",
        ["code-review-graph", "uninstall", "--repo", str(fake_repo), "--dry-run"],
    ):
        cli.main()
    assert "dry-run" in capsys.readouterr().out.lower()
    assert "code-review-graph" in config.read_text(encoding="utf-8")

    with (
        patch.object(
            sys,
            "argv",
            ["code-review-graph", "uninstall", "--repo", str(fake_repo)],
        ),
        patch.object(cli, "_confirm_yes_no", return_value=False),
    ):
        cli.main()
    assert "aborted" in capsys.readouterr().out.lower()
    assert "code-review-graph" in config.read_text(encoding="utf-8")


def test_uninstall_with_no_terminal_says_it_took_the_default(
    fake_repo: Path, fake_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    from code_review_graph import cli

    class _Pipe(io.StringIO):
        def isatty(self) -> bool:
            return False

    config = fake_repo / ".mcp.json"
    _write_json(config, {"mcpServers": {"code-review-graph": {}}})
    with (
        patch.object(sys, "argv", ["code-review-graph", "uninstall", "--repo", str(fake_repo)]),
        patch.object(sys, "stdin", _Pipe()),
    ):
        cli.main()

    out = capsys.readouterr().out
    assert "No terminal: taking the default (no). Use --yes to go ahead." in out
    assert "Aborted." in out
    assert "code-review-graph" in config.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Platform-scoped unbind (``uninstall --platform``)
# ---------------------------------------------------------------------------


def test_normalise_platform_filter() -> None:
    normalise = uninstall._normalise_platform_filter
    assert normalise(None) is None
    assert normalise([]) is None
    assert normalise(["all"]) is None
    assert normalise(["codex", "all"]) is None
    assert normalise(["claude-code"]) == frozenset({"claude"})
    assert normalise(["codex", "claude"]) == frozenset({"codex", "claude"})


def _write_codex_config(path: Path) -> None:
    _write(
        path,
        'theme = "dark"\n\n'
        "[mcp_servers.code-review-graph]\n"
        'command = "code-review-graph"\n\n'
        "[mcp_servers.other]\n"
        'command = "other"\n',
    )


def test_platform_scoped_unbind_removes_only_target_and_keeps_data(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    """Unbinding one platform removes its MCP entry but keeps data + siblings."""
    claude_config = fake_repo / ".mcp.json"
    _write_json(claude_config, {"mcpServers": {"code-review-graph": {}, "other": {}}})
    codex_config = fake_home / ".codex" / "config.toml"
    _write_codex_config(codex_config)

    data_db = fake_repo / ".code-review-graph" / "graph.db"
    _write(data_db, "graph")

    report = uninstall.run(repo=fake_repo, platforms=["claude"])

    assert report.errors == []
    # Claude's binding is gone, its sibling entry survives.
    assert _read_jsonc(claude_config) == {"mcpServers": {"other": {}}}
    # Codex was never named, so its binding is untouched.
    assert "[mcp_servers.code-review-graph]" in codex_config.read_text(encoding="utf-8")
    # Graph data is preserved even though keep_data was not requested.
    assert data_db.exists()


def test_platform_scoped_unbind_targets_user_scope_toml(
    fake_repo: Path,
    fake_home: Path,
) -> None:
    """A user-scope platform (Codex/TOML) unbinds without touching repo configs."""
    claude_config = fake_repo / ".mcp.json"
    _write_json(claude_config, {"mcpServers": {"code-review-graph": {}}})
    codex_config = fake_home / ".codex" / "config.toml"
    _write_codex_config(codex_config)

    uninstall.run(repo=fake_repo, platforms=["codex"])

    text = codex_config.read_text(encoding="utf-8")
    assert "[mcp_servers.code-review-graph]" not in text
    assert "[mcp_servers.other]" in text
    # Claude was not named, so its repo binding stays put.
    assert "code-review-graph" in claude_config.read_text(encoding="utf-8")


def test_uninstall_uses_custom_codex_home_and_preserves_user_skill(
    fake_repo: Path,
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = fake_home / "wsl-codex"
    skill_dir = codex_home / "skills" / "code-review-graph"
    skill_dir.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text("generated\n", encoding="utf-8")
    notes = skill_dir / "notes.txt"
    notes.write_text("user\n", encoding="utf-8")
    (skill_dir / ".code-review-graph-managed.json").write_text(
        json.dumps({"version": 1, "files": {"SKILL.md": "not-the-file-hash"}}),
        encoding="utf-8",
    )
    config = codex_home / "config.toml"
    _write_codex_config(config)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert report.errors == []
    config_text = config.read_text(encoding="utf-8")
    assert "[mcp_servers.code-review-graph]" not in config_text
    assert "[mcp_servers.other]" in config_text
    assert skill_file.exists()
    assert notes.exists()


def test_uninstall_removes_only_managed_codex_skill_files(
    fake_repo: Path,
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from code_review_graph.codex_skill import install_codex_skill

    codex_home = fake_home / "wsl-codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    skill_dir = install_codex_skill()
    notes = skill_dir / "notes.txt"
    notes.write_text("user\n", encoding="utf-8")

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert report.errors == []
    assert notes.read_text(encoding="utf-8") == "user\n"
    assert not (skill_dir / "SKILL.md").exists()
    assert not (skill_dir / "agents" / "openai.yaml").exists()
    assert not (skill_dir / "scripts" / "crg_readonly.py").exists()
    assert not (skill_dir / ".code-review-graph-managed.json").exists()


def test_uninstall_ignores_symlinked_codex_manifest(
    fake_repo: Path,
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = fake_home / "codex"
    skill_dir = codex_home / "skills" / "code-review-graph"
    skill_dir.mkdir(parents=True)
    skill = skill_dir / "SKILL.md"
    skill.write_text("user-owned\n", encoding="utf-8")
    outside = fake_home / "outside.json"
    outside.write_text(
        json.dumps({"version": 1, "files": {
            "SKILL.md": hashlib.sha256(skill.read_bytes()).hexdigest()
        }}),
        encoding="utf-8",
    )
    (skill_dir / ".code-review-graph-managed.json").symlink_to(outside)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    report = uninstall.run(repo=fake_repo, keep_data=True)

    assert report.errors == []
    assert skill.read_text(encoding="utf-8") == "user-owned\n"
    assert outside.is_file()


def test_cli_uninstall_platform_scopes_to_one_binding(
    fake_repo: Path,
    fake_home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from code_review_graph import cli

    claude_config = fake_repo / ".mcp.json"
    _write_json(claude_config, {"mcpServers": {"code-review-graph": {}, "other": {}}})
    codex_config = fake_home / ".codex" / "config.toml"
    _write_codex_config(codex_config)

    with patch.object(
        sys,
        "argv",
        [
            "code-review-graph", "uninstall",
            "--platform", "claude", "--repo", str(fake_repo), "--yes",
        ],
    ):
        cli.main()

    out = capsys.readouterr().out.lower()
    assert "unbind" in out
    assert _read_jsonc(claude_config) == {"mcpServers": {"other": {}}}
    assert "[mcp_servers.code-review-graph]" in codex_config.read_text(encoding="utf-8")


def test_uninstall_removes_the_empty_codex_skills_folder(
    fake_home: Path, fake_repo: Path, monkeypatch,
):
    from code_review_graph import codex_skill

    home = fake_home / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    assert codex_skill.install_codex_skill() is not None
    skills_root = home / "skills"
    assert skills_root.is_dir()

    uninstall.run(repo=fake_repo, keep_data=True)

    assert not skills_root.exists()


# Hooks name the copy that ran install, which may not be the copy uninstalling.
_OTHER_COPY = skills._HookProgram(
    "[ -x '/other venv/bin/python3' ]", "'/other venv/bin/python3' -m code_review_graph"
)
_ANY_COPY = pytest.mark.parametrize(
    "program",
    [_OTHER_COPY, skills._UVX_HOOK_PROGRAM, skills._PATH_HOOK_PROGRAM],
    ids=["other-interpreter", "uvx", "path-as-2.4.0-wrote"],
)


@_ANY_COPY
@pytest.mark.parametrize("settings_dir", [".claude", ".qoder", ".codebuddy"])
def test_removes_project_hooks_that_name_any_copy(
    fake_home: Path, fake_repo: Path, settings_dir: str, program: skills._HookProgram
) -> None:
    path = fake_repo / settings_dir / "settings.json"
    _write_json(path, {"model": "kept", **skills.generate_hooks_config(fake_repo, program)})

    uninstall.run(repo=fake_repo, keep_data=True)

    assert _read_jsonc(path) == {"model": "kept"}


@_ANY_COPY
def test_removes_codex_hooks_that_name_any_copy(
    fake_home: Path, fake_repo: Path, program: skills._HookProgram
) -> None:
    path = fake_home / ".codex" / "hooks.json"
    _write_json(
        path, {"note": "kept", **skills.generate_codex_hooks_config(fake_repo, program)}
    )

    uninstall.run(repo=fake_repo, keep_data=True)

    assert _read_jsonc(path) == {"note": "kept"}


@_ANY_COPY
def test_removes_a_steering_hook_that_names_any_copy(
    fake_home: Path, fake_repo: Path, program: skills._HookProgram
) -> None:
    path = fake_repo / ".claude" / "settings.json"
    _write_json(path, {"model": "kept", **skills.generate_steering_hooks_config(program)})

    report = uninstall.remove_steering_hook(fake_repo)

    assert report.total_actions == 1
    assert _read_jsonc(path) == {"model": "kept"}


def test_a_steering_hook_under_another_matcher_is_the_users(
    fake_home: Path, fake_repo: Path
) -> None:
    config = skills.generate_steering_hooks_config(_OTHER_COPY)
    config["hooks"]["PreToolUse"][0]["matcher"] = "Read"
    path = fake_repo / ".claude" / "settings.json"
    _write_json(path, config)

    uninstall.run(repo=fake_repo, keep_data=True)

    assert _read_jsonc(path) == config


def test_every_report_line_reads_right_in_a_dry_run_and_a_real_run(
    fake_repo: Path, fake_home: Path
) -> None:
    """A dry run printed "would removed ..." for most actions."""
    _write_json(fake_repo / ".mcp.json", {"mcpServers": {"code-review-graph": {}}})
    _write_json(
        fake_repo / ".claude" / "settings.json",
        {"model": "kept", **skills.generate_hooks_config(fake_repo)},
    )
    _write(fake_repo / ".code-review-graph" / "graph.db", "")
    _write(fake_repo / ".claude" / "skills" / "debug-issue" / "SKILL.md", "x\n")
    skills.install_git_hook(fake_repo)

    preview = uninstall.run(repo=fake_repo, keep_data=False, dry_run=True)
    planned = preview.removed_paths + preview.edited_paths
    assert len(planned) >= 5
    for line in planned:
        assert " (would remove" in line, line
        assert "would removed" not in line, line

    done = uninstall.run(repo=fake_repo, keep_data=False)
    applied = done.removed_paths + done.edited_paths
    assert len(applied) == len(planned)
    for line in applied:
        assert " (removed " in line, line
        assert "(remove " not in line and "would" not in line, line


# --- files install made and nothing else uses ---------------------------------


def _git_repo(path: Path) -> Path:
    import subprocess

    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _record(repo: Path, *files: str) -> None:
    """Write the install record, naming every file as one install created."""
    _write_json(
        repo / ".code-review-graph" / "install-manifest.json",
        {"version": 1, "files": sorted(files), "created": sorted(files)},
    )


@pytest.mark.skipif(not __import__("shutil").which("git"), reason="needs git")
def test_uninstall_removes_files_install_made_that_hold_nothing_else(
    tmp_path: Path, fake_home: Path
) -> None:
    """An install and an uninstall used to leave {"mcpServers": {}}, a settings
    file of {} and empty folders behind in a repository that had none of them."""
    repo = _git_repo(tmp_path / "repo")
    _write_json(repo / ".mcp.json", {"mcpServers": {"code-review-graph": {}}})
    _write_json(repo / ".vscode" / "mcp.json", {"servers": {"code-review-graph": {}}})
    _write_json(repo / ".claude" / "settings.json", skills.generate_hooks_config(repo))
    _write(repo / ".claude" / "skills" / "debug-issue" / "SKILL.md", "x\n")
    _record(
        repo, ".mcp.json", ".vscode/mcp.json", ".claude/settings.json",
        ".claude/skills/debug-issue/SKILL.md",
    )

    preview = uninstall.run(repo=repo, dry_run=True)
    assert any(
        ".mcp.json (would remove file install wrote" in line for line in preview.removed_paths
    )
    assert (repo / ".mcp.json").exists()

    uninstall.run(repo=repo)

    assert sorted(path.name for path in repo.iterdir()) == [".git"]


@pytest.mark.skipif(not __import__("shutil").which("git"), reason="needs git")
def test_uninstall_keeps_an_emptied_file_git_tracks_or_that_holds_more(
    tmp_path: Path, fake_home: Path
) -> None:
    import subprocess

    repo = _git_repo(tmp_path / "repo")
    _write_json(repo / ".mcp.json", {"mcpServers": {"code-review-graph": {}}})
    subprocess.run(["git", "-C", str(repo), "add", ".mcp.json"], check=True)
    _write(
        repo / ".vscode" / "mcp.json",
        '{\n  // the team\'s note\n  "servers": {"code-review-graph": {}}\n}\n',
    )
    _write_json(
        repo / ".claude" / "settings.json",
        {"model": "kept", **skills.generate_hooks_config(repo)},
    )
    _record(repo, ".mcp.json", ".vscode/mcp.json", ".claude/settings.json")

    uninstall.run(repo=repo)

    assert _read_jsonc(repo / ".mcp.json") == {"mcpServers": {}}
    assert "the team's note" in (repo / ".vscode" / "mcp.json").read_text(encoding="utf-8")
    assert _read_jsonc(repo / ".claude" / "settings.json") == {"model": "kept"}


def test_uninstall_without_an_install_record_keeps_emptied_files(
    fake_repo: Path, fake_home: Path
) -> None:
    _write_json(fake_repo / ".mcp.json", {"mcpServers": {"code-review-graph": {}}})

    uninstall.run(repo=fake_repo)

    assert _read_jsonc(fake_repo / ".mcp.json") == {"mcpServers": {}}
