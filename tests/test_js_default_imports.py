"""A default import is named by the file that imports it.

``import run from "./handler"`` gives a local name to whatever ``handler.ts``
exports as its default. Calls through that name belong to the exported function
or class, not to a ``run`` that ``handler.ts`` does not have.

Added in PR #1328.
"""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser

HANDLER = "export default function createHandler() { return 1; }\n"


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _targets(root: Path, name: str, *kinds: str) -> list[str]:
    """Targets of the edges of *kinds* that leave file *name*, relative to *root*."""
    _nodes, edges = CodeParser().parse_file(root / name)
    prefix = f"{root.resolve().as_posix()}/"
    return [edge.target.removeprefix(prefix) for edge in edges if edge.kind in kinds]


@pytest.mark.parametrize(
    ("source", "target"),
    [
        pytest.param(HANDLER, "createHandler", id="function"),
        pytest.param(
            "export default async function createHandler() { return 1; }\n",
            "createHandler",
            id="async function",
        ),
        pytest.param(
            "function createHandler() { return 1; }\nexport default createHandler;\n",
            "createHandler",
            id="exported after its definition",
        ),
        pytest.param(
            "const createHandler = () => 1;\nexport default createHandler;\n",
            "createHandler",
            id="arrow function",
        ),
        pytest.param(
            "function createHandler() { return 1; }\nexport { createHandler as default };\n",
            "createHandler",
            id="export clause",
        ),
        pytest.param(
            "export function run() { return 0; }\n" + HANDLER,
            "createHandler",
            id="next to a named export called like the import",
        ),
        # Without a name there is nothing better than the name of the importer.
        pytest.param("export default () => 1;\n", "run", id="anonymous"),
        pytest.param("export default wrap(() => 1);\n", "run", id="wrapped"),
    ],
)
def test_calls_through_a_default_import_reach_the_exported_function(tmp_path, source, target):
    _write(
        tmp_path,
        {
            "handler.ts": source,
            "app.ts": 'import run from "./handler";\nexport function start() { return run(); }\n',
        },
    )

    assert _targets(tmp_path, "app.ts", "CALLS") == [f"handler.ts::{target}"]


@pytest.mark.parametrize(
    "importer",
    [
        'import run from "./index";',
        'import { default as run } from "./index";',
        'import { createServer as run } from "./index";',
        'import run from "./again";',
        'import run from "./imported";',
    ],
)
def test_a_default_export_is_followed_through_other_modules(tmp_path, importer):
    _write(
        tmp_path,
        {
            "handler.ts": HANDLER,
            "index.ts": 'export { default, default as createServer } from "./handler";\n',
            "again.ts": 'export { createServer as default } from "./index";\n',
            "imported.ts": 'import handler from "./handler";\nexport default handler;\n',
            "app.ts": f"{importer}\nexport function start() {{ return run(); }}\n",
        },
    )

    assert _targets(tmp_path, "app.ts", "CALLS") == ["handler.ts::createHandler"]


@pytest.mark.parametrize(
    "definition",
    [
        "export default function Graph() { return 1; }\n",
        "function Graph() { return 1; }\nexport default Graph;\n",
        "const Graph = () => 1;\nexport default Graph;\n",
        "export function Graph() { return 1; }\nexport default Graph;\n",
        "export const Graph = () => 1;\nexport default Graph;\n",
    ],
)
def test_a_definition_wins_over_an_imported_type_of_the_same_name(tmp_path, definition):
    _write(
        tmp_path,
        {
            "types.ts": "export interface Graph { nodes: string[] }\n",
            "view.ts": f'import type {{ Graph }} from "./types";\n{definition}',
            "app.ts": 'import Graph from "./view";\nexport function start() { return Graph(); }\n',
        },
    )

    assert _targets(tmp_path, "app.ts", "CALLS") == ["view.ts::Graph"]


def test_default_exports_that_go_in_circles_end(tmp_path):
    _write(
        tmp_path,
        {
            "a.ts": 'export { default } from "./b";\n',
            "b.ts": 'export { default } from "./a";\n',
            "app.ts": 'import run from "./a";\nexport function start() { return run(); }\n',
        },
    )

    assert _targets(tmp_path, "app.ts", "CALLS") == ["a.ts::run"]


def test_classes_and_components_are_found_too(tmp_path):
    _write(
        tmp_path,
        {
            "server.ts": "export default class HttpServer { listen() { return 1; } }\n",
            "button.tsx": "export default function PrimaryButton() { return <b />; }\n",
            "app.tsx": (
                'import Server from "./server";\n'
                'import Button from "./button";\n'
                "export function connect(server: Server) { return server.listen(); }\n"
                "export function App() { connect(new Server()); return <Button />; }\n"
            ),
        },
    )

    targets = _targets(tmp_path, "app.tsx", "CALLS", "REFERENCES")
    assert "server.ts::HttpServer" in targets
    assert "server.ts::HttpServer.listen" in targets
    assert "button.tsx::PrimaryButton" in targets
    assert not [target for target in targets if target.endswith(("::Server", "::Button"))]


def test_an_update_follows_a_renamed_default_export(tmp_path):
    repo = tmp_path / "repo"
    _write(
        repo,
        {
            "handler.ts": HANDLER,
            "index.ts": 'export { default } from "./handler";\n',
            "app.ts": 'import run from "./index";\nexport function start() { return run(); }\n',
        },
    )

    def callers(name: str) -> list[str]:
        edges = store.get_edges_by_target(f"{(repo / 'handler.ts').as_posix()}::{name}")
        return [edge.source_qualified for edge in edges if edge.kind == "CALLS"]

    with GraphStore(tmp_path / "graph.db") as store:
        full_build(repo, store)
        start = f"{(repo / 'app.ts').as_posix()}::start"
        assert callers("createHandler") == [start]

        _write(repo, {"handler.ts": HANDLER.replace("createHandler", "makeHandler")})
        incremental_update(repo, store, changed_files=["handler.ts"])

        assert callers("createHandler") == []
        assert callers("makeHandler") == [start]


def test_export_star_does_not_pass_on_a_default_export(tmp_path):
    # ``export *`` never re-exports ``default``: the barrel's own default wins.
    _write(
        tmp_path,
        {
            "handler.ts": HANDLER,
            "index.ts": 'export * from "./handler";\nexport default function main() {}\n',
            "only.ts": 'export * from "./handler";\n',
            "app.ts": (
                'import run from "./index";\n'
                'import other from "./only";\n'
                "export function start() { run(); other(); }\n"
            ),
        },
    )

    assert _targets(tmp_path, "app.ts", "CALLS") == ["index.ts::main", "only.ts::other"]


@pytest.mark.parametrize(
    "binding",
    [
        'import * as utils from "./utils";',
        'const utils = require("./utils");',
    ],
)
def test_a_default_exported_module_object_is_not_one_of_its_functions(tmp_path, binding):
    _write(
        tmp_path,
        {
            "utils.ts": "export function utils() { return 1; }\n",
            "index.ts": f"{binding}\nexport default utils;\n",
            "app.ts": 'import run from "./index";\nexport function start() { return run(); }\n',
        },
    )

    assert _targets(tmp_path, "app.ts", "CALLS") == ["index.ts::run"]


def test_a_default_re_export_keeps_its_name_when_the_origin_is_unknown(tmp_path):
    # ``factory.ts`` makes ``createHandler`` in a way the parser cannot follow.
    _write(
        tmp_path,
        {
            "factory.ts": "export const { createHandler } = make();\n",
            "index.ts": 'export { createHandler as default } from "./factory";\n',
            "app.ts": 'import run from "./index";\nexport function start() { return run(); }\n',
        },
    )

    assert _targets(tmp_path, "app.ts", "CALLS") == ["factory.ts::createHandler"]
