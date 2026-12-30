"""A default export the parser cannot name is not a named export of its module.

``import run from "./handler"`` names whatever ``handler.ts`` exports as its
default. When that export has no name (``export default () => 1``), the call
must not land on a different ``run`` the module also has: the importer chose
the name, and it says nothing about the default export.

The same holds when another module passes the default on, as with
``export { default as run } from "./handler"``. A default that may well be the
named function (``export default memo(run)``, ``module.exports = run``) still
reaches it, also through such a module. That function is one of the module that
holds the default, never a ``run`` of a module that only passes it on.

From the first and second review of promotion PR #1403.
"""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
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


ANONYMOUS = "export function run() { return 0; }\nexport default () => 1;\n"
NAMED_IMPORT = 'import { run } from "./index";\n'
DEFAULT_IMPORT = 'import run from "./index";\n'


def _calls_through(root: Path, files: dict[str, str], importer: str) -> list[str]:
    _write(root, {**files, "app.ts": f"{importer}export function start() {{ return run(); }}\n"})
    return _calls(root, "app.ts")


@pytest.mark.parametrize(
    ("index", "importer", "target"),
    [
        pytest.param(
            'export { default as run } from "./handler";\n',
            NAMED_IMPORT, "handler.ts::default", id="default under a name",
        ),
        pytest.param(
            'export * from "./again";\n',
            NAMED_IMPORT, "handler.ts::default", id="through a second module",
        ),
        pytest.param(
            'export { default as run } from "./both";\n',
            NAMED_IMPORT, "both.ts::default", id="default passed on twice",
        ),
        pytest.param(
            'export { default } from "./handler";\nexport * from "./handler";\n',
            DEFAULT_IMPORT, "index.ts::default", id="default",
        ),
        pytest.param(
            'export { default as default } from "./handler";\nexport * from "./handler";\n',
            DEFAULT_IMPORT, "index.ts::default", id="default as default",
        ),
        pytest.param(
            'import run from "./handler";\nexport * from "./handler";\nexport default run;\n',
            DEFAULT_IMPORT, "handler.ts::default", id="imported, then exported",
        ),
        pytest.param(
            'export * as default from "./handler";\nexport function run() { return 2; }\n',
            DEFAULT_IMPORT, "index.ts::default", id="whole module as default",
        ),
        pytest.param(
            'export * as run from "./handler";\n',
            NAMED_IMPORT, "index.ts::run", id="whole module under a name",
        ),
    ],
)
def test_a_re_exported_default_does_not_reach_a_named_export(tmp_path, index, importer, target):
    files = {
        "handler.ts": ANONYMOUS,
        "again.ts": 'export { default as run } from "./handler";\n',
        "both.ts": 'export { default } from "./handler";\nexport * from "./handler";\n',
        "index.ts": index,
    }

    assert _calls_through(tmp_path, files, importer) == [target]


@pytest.mark.parametrize(
    ("name", "handler"),
    [
        pytest.param(
            "handler.ts", "export function run() { return 0; }\nexport default memo(run);\n",
            id="wrapped",
        ),
        pytest.param(
            "handler.js", "function run() { return 0; }\nmodule.exports = run;\n", id="CommonJS",
        ),
    ],
)
@pytest.mark.parametrize(
    ("index", "importer"),
    [
        pytest.param(
            'export { default as run } from "./handler";\n', NAMED_IMPORT, id="under a name",
        ),
        pytest.param(
            'export { default } from "./handler";\nexport * from "./handler";\n',
            DEFAULT_IMPORT, id="as the default",
        ),
        pytest.param(
            'import run from "./handler";\nexport default run;\n',
            DEFAULT_IMPORT, id="imported, then exported",
        ),
    ],
)
def test_a_re_exported_default_that_may_be_the_named_function_reaches_it(
    tmp_path, name, handler, index, importer,
):
    files = {name: handler, "index.ts": index}

    assert _calls_through(tmp_path, files, importer) == [f"{name}::run"]


WRAPPED = "function run() { return 1; }\nexport default memo(run);\n"
COMMONJS = "function run() { return 1; }\nmodule.exports = run;\n"
COMMONJS_UNNAMED = "module.exports = () => 1;\n"
OTHER = "export function run() { return 2; }\n"


@pytest.mark.parametrize(
    ("holder", "text", "own_target"),
    [
        pytest.param("handler.js", WRAPPED, "handler.js::run", id="wrapped"),
        pytest.param("handler.js", COMMONJS, "handler.js::run", id="CommonJS"),
        pytest.param("handler.js", COMMONJS_UNNAMED, None, id="unnamed CommonJS"),
        pytest.param("handler.vue", "<script>\nexport default {};\n</script>\n", None, id="Vue"),
        pytest.param("handler.json", "{}\n", None, id="JSON"),
    ],
)
@pytest.mark.parametrize(
    ("files", "importer", "passes_on"),
    [
        pytest.param(
            {"index.ts": f'export {{ default }} from "./HOLDER";\n{OTHER}'},
            DEFAULT_IMPORT, "index.ts", id="its own",
        ),
        pytest.param(
            {"index.ts": 'export { default } from "./HOLDER";\nexport * from "./other";\n'},
            DEFAULT_IMPORT, "index.ts", id="from a third module",
        ),
        pytest.param(
            {
                "index.ts": 'export { default } from "./mid";\nexport * from "./other";\n',
                "mid.ts": 'export { default } from "./HOLDER";\n',
            },
            DEFAULT_IMPORT, "index.ts", id="default passed on twice",
        ),
        pytest.param(
            {
                "index.ts": 'export { default as run } from "./mid";\n',
                "mid.ts": f'export {{ default }} from "./HOLDER";\n{OTHER}',
            },
            NAMED_IMPORT, "mid.ts", id="under a name, its own",
        ),
        pytest.param(
            {
                "index.ts": 'export { default as run } from "./mid";\n',
                "mid.ts": 'export { default } from "./HOLDER";\nexport { run } from "./other";\n',
            },
            NAMED_IMPORT, "mid.ts", id="under a name, from a third module",
        ),
    ],
)
def test_a_namesake_of_the_module_that_passes_the_default_on_is_not_it(
    tmp_path, holder, text, own_target, files, importer, passes_on,
):
    files = {name: body.replace("HOLDER", holder) for name, body in files.items()}
    files |= {holder: text, "other.ts": OTHER}

    # The default is the holder's own ``run``, or nothing the parser can name.
    assert _calls_through(tmp_path, files, importer) == [own_target or f"{passes_on}::default"]


def test_a_component_folder_does_not_lead_to_a_type_of_that_name(tmp_path):
    _write(
        tmp_path,
        {
            "Button.tsx": "function Button() { return <b />; }\nexport default memo(Button);\n",
            "types.ts": "export interface Button { label: string }\n",
            "index.ts": 'export { default } from "./Button";\nexport * from "./types";\n',
            "App.tsx": (
                'import Button from "./index";\n'
                "export function App() { return <Button />; }\n"
            ),
        },
    )

    assert _calls(tmp_path, "App.tsx") == ["Button.tsx::Button"]


def test_a_re_exported_default_without_a_namesake_keeps_the_name_it_is_given(tmp_path):
    files = {
        "handler.ts": "export default () => 1;\n",
        "index.ts": 'export { default as run } from "./handler";\n',
    }

    assert _calls_through(tmp_path, files, NAMED_IMPORT) == ["handler.ts::run"]


def test_modules_that_pass_a_default_round_in_a_circle_end(tmp_path):
    files = {
        "index.ts": 'export { default as run } from "./other";\n',
        "other.ts": 'export { run } from "./index";\nexport default () => 1;\n',
    }
    assert _calls_through(tmp_path, files, NAMED_IMPORT) == ["other.ts::default"]

    files = {
        "index.ts": 'export { default } from "./other";\nexport function run() { return 0; }\n',
        "other.ts": 'export { default } from "./index";\n',
    }
    assert _calls_through(tmp_path, files, DEFAULT_IMPORT) == ["index.ts::run"]


@pytest.mark.parametrize(
    ("index", "importer"),
    [
        pytest.param(
            'export { default as run } from "./handler";\n', NAMED_IMPORT, id="under a name",
        ),
        pytest.param(
            'export { default } from "./handler";\nexport * from "./handler";\n',
            DEFAULT_IMPORT, id="as the default",
        ),
    ],
)
@pytest.mark.parametrize(
    ("default", "target"),
    [
        pytest.param("export default memo(run);\n", "run", id="wrapped"),
        pytest.param("export default function make() {}\n", "make", id="named"),
    ],
)
def test_an_update_links_the_call_once_the_default_can_be_followed(
    tmp_path, monkeypatch, index, importer, default, target,
):
    # Until then the call points at no node, so no edge ties its file to the handler.
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    start = "export function start() { return run(); }\n"
    _write(repo, {"handler.ts": ANONYMOUS, "index.ts": index, "app.ts": importer + start})

    def calls() -> list[str]:
        source = f"{(repo / 'app.ts').resolve().as_posix()}::start"
        return [e.target_qualified for e in store.get_edges_by_source(source) if e.kind == "CALLS"]

    with GraphStore(tmp_path / "graph.db") as store:
        full_build(repo, store)
        assert calls() == ["default"]

        _write(repo, {"handler.ts": ANONYMOUS.replace("export default () => 1;\n", default)})
        incremental_update(repo, store, changed_files=["handler.ts"])
        assert calls() == [f"{(repo / 'handler.ts').resolve().as_posix()}::{target}"]

        _write(repo, {"handler.ts": ANONYMOUS})
        incremental_update(repo, store, changed_files=["handler.ts"])
        assert calls() == ["default"]
