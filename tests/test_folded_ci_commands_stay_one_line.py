"""A folded ``run: >-`` command in a workflow folds into one command line.

PR #1242. In a folded YAML block a line indented further than the others
keeps its line breaks, so the shell gets several commands instead of one.
One extra-indented test path in the Windows job cut its pytest call short:
it ran four files instead of the whole list, and the job still passed.
"""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"
ACTIONS = Path(__file__).parents[1] / ".github" / "actions"


def _folded_runs(node: yaml.Node, found: list[tuple[int, str]]) -> None:
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if (
                isinstance(key, yaml.ScalarNode)
                and key.value == "run"
                and isinstance(value, yaml.ScalarNode)
                and value.style == ">"
            ):
                found.append((value.start_mark.line + 1, value.value))
            else:
                _folded_runs(value, found)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            _folded_runs(item, found)


def test_every_folded_run_command_is_one_line():
    broken = []
    for workflow in sorted([*WORKFLOWS.glob("*.yml"), *ACTIONS.glob("*/action.yml")]):
        found: list[tuple[int, str]] = []
        _folded_runs(yaml.compose(workflow.read_text(encoding="utf-8")), found)
        for line, command in found:
            if "\n" in command.strip():
                broken.append(f"{workflow.name}:{line}")
    assert broken == []


def test_the_windows_job_runs_the_context_history_tests():
    workflow = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    commands = [
        step["run"]
        for step in workflow["jobs"]["windows-native"]["steps"]
        if "pytest" in step.get("run", "")
    ]

    assert len(commands) == 1
    assert "\n" not in commands[0]
    assert "tests/test_context_history.py" in commands[0].split()
