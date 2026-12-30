"""A default export the parser cannot name is not a named export of its module.

``import run from "./handler"`` names whatever ``handler.ts`` exports as its
default. When that export has no name (``export default () => 1``), the call
must not land on a different ``run`` the module also has: the importer chose
the name, and it says nothing about the default export.

From review of promotion PR #1403.
"""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing

APP = 'import run from "./handler";\nexport function start() { return run(); }\n'


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")


def _calls(root: Path, name: str) -> list[str]:
    """Targets of the CALLS edges that leave file *name*, relative to *root*."""
    _nodes, edges = CodeParser().parse_file(root / name)
    prefix = f"{root.resolve().as_posix()}/"
    return [edge.target.removeprefix(prefix) for edge in edges if edge.kind == "CALLS"]


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(
            "export function run() { return 0; }\nexport default () => 1;\n",
            id="arrow function",
        ),
        pytest.param(
            "function run() { return 0; }\nexport default function () { return 1; }\n",
            id="anonymous function",
        ),
        pytest.param(
            "export function run() { return 0; }\nexport default wrap(() => 1);\n",
            id="wrapped",
        ),
        pytest.param(
            'export * from "./named";\nexport default () => 1;\n',
            id="named export from another module",
        ),
        pytest.param(
            'export { default } from "./anonymous";\nexport function run() { return 0; }\n',
            id="default re-exported from another module",
        ),
        pytest.param(
            "export function run(n = 1) { return n; }\nexport default () => run(2);\n",
            id="arrow function that calls it",
        ),
        pytest.param(
            "export function run() { return 0; }\n"
            "export default (async () => run()) as Handler;\n",
            id="arrow function that calls it, with a type",
        ),
        pytest.param(
            "export function run() { return 0; }\n"
            "export default function () { return run(); }\n",
            id="anonymous function that calls it",
        ),
        pytest.param(
            "export function run() { return 0; }\n"
            "export default class { go() { return run(); } }\n",
            id="anonymous class that calls it",
        ),
        pytest.param(
            "export function run() { return 0; }\n"
            "export default { go() { return run(); } };\n",
            id="object that calls it",
        ),
    ],
)
def test_the_call_does_not_reach_a_named_export(tmp_path, handler):
    _write(
        tmp_path,
        {
            "handler.ts": handler,
            "named.ts": "export function run() { return 0; }\n",
            "anonymous.ts": "export default () => 1;\n",
            "app.ts": APP,
        },
    )

    assert _calls(tmp_path, "app.ts") == ["handler.ts::default"]


def test_the_graph_has_no_call_to_the_named_export(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    _write(
        repo,
        {
            "handler.ts": "export function run() { return 0; }\nexport default () => 1;\n",
            "app.ts": APP,
        },
    )

    with GraphStore(tmp_path / "graph.db") as store:
        full_build(repo, store)
        run_post_processing(store)
        # The bare-name pass runs here too, and must not bind the call either.
        store.resolve_bare_call_targets()
        named = f"{(repo / 'handler.ts').resolve().as_posix()}::run"
        assert [e for e in store.get_edges_by_target(named) if e.kind == "CALLS"] == []


@pytest.mark.parametrize(
    ("files", "importer", "target"),
    [
        pytest.param(
            {
                "Button.tsx": (
                    'import { memo } from "react";\n'
                    "export function Button() { return <b />; }\n"
                    "export default memo(Button);\n"
                ),
            },
            'import Button from "./Button";\nexport function App() { return Button(); }\n',
            "Button.tsx::Button",
            id="default that wraps the function",
        ),
        pytest.param(
            {"handler.js": "function run() { return 1; }\nmodule.exports = run;\n"},
            'import run from "./handler";\nexport function start() { return run(); }\n',
            "handler.js::run",
            id="CommonJS module",
        ),
    ],
)
def test_a_default_that_may_be_the_named_function_still_reaches_it(
    tmp_path, files, importer, target,
):
    _write(tmp_path, {**files, "app.tsx": importer})

    assert _calls(tmp_path, "app.tsx") == [target]
