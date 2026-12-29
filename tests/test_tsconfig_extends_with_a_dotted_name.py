"""A relative ``extends`` whose last name holds a dot still finds its config.

Regression for #1199, fixed in #1200: ``"extends": "../../tsconfig.base"``
has the suffix ``.base``, so ``.json`` was never added and the base config
was dropped without a word. Every ``baseUrl`` and ``paths`` alias declared
there was lost, so imports such as ``@acme/shared`` stayed bare names and
calls through them reached no definition. tsc tries the path as written,
then with ``.json`` added, and so must we.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.tsconfig_resolver import TsconfigResolver

_SHARED = {"@acme/shared": ["libs/shared/src/index.ts"]}


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, data: object) -> Path:
    return _write(path, json.dumps(data))


def _monorepo(root: Path, extends: str = "../../tsconfig.base") -> tuple[Path, Path]:
    """A root base config with the alias and an app that extends it.

    Returns (importer, aliased file).
    """
    (root / ".git").mkdir()
    (root / ".code-review-graph").mkdir()
    _write_json(root / "tsconfig.base.json", {
        "compilerOptions": {"baseUrl": ".", "paths": _SHARED},
    })
    _write_json(root / "apps" / "web" / "tsconfig.json", {"extends": extends})
    target = _write(
        root / "libs" / "shared" / "src" / "index.ts",
        "export function greet(name: string): string {\n  return name\n}\n",
    )
    importer = _write(
        root / "apps" / "web" / "src" / "main.ts",
        "import { greet } from '@acme/shared'\n\n"
        "export function run(): string {\n  return greet('web')\n}\n",
    )
    return importer, target


def test_import_edge_reaches_the_aliased_file(tmp_path):
    importer, target = _monorepo(tmp_path)

    _, edges = CodeParser(tmp_path).parse_file(importer)

    targets = [e.target for e in edges if e.kind == "IMPORTS_FROM"]
    assert "@acme/shared" not in targets
    assert target.resolve() in {Path(t).resolve() for t in targets}


def test_calls_through_the_alias_reach_the_definition(tmp_path):
    importer, target = _monorepo(tmp_path)

    _, edges = CodeParser(tmp_path).parse_file(importer)

    calls = [e.target.rpartition("::") for e in edges if e.kind == "CALLS"]
    assert any(
        name == "greet" and sep and Path(file).resolve() == target.resolve()
        for file, sep, name in calls
    ), calls


def test_full_build_links_the_importer_to_the_aliased_file(tmp_path):
    importer, target = _monorepo(tmp_path)

    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        importers = {
            Path(e.source_qualified).resolve()
            for e in store.get_all_edges()
            if e.kind == "IMPORTS_FROM" and Path(e.target_qualified).resolve() == target.resolve()
        }

    assert importers == {importer.resolve()}


def test_a_paths_only_base_in_a_config_folder(tmp_path):
    # The shape from #1199: "configs/tsconfig.paths", with paths and no baseUrl,
    # so the targets resolve from the folder that declares them.
    target = _write(tmp_path / "libs" / "util" / "src" / "strings.ts", "export {}\n")
    _write_json(tmp_path / "configs" / "tsconfig.paths.json", {
        "compilerOptions": {"paths": {"@acme/util/*": ["../libs/util/src/*"]}},
    })
    _write_json(
        tmp_path / "apps" / "api" / "tsconfig.json",
        {"extends": "../../configs/tsconfig.paths"},
    )
    importer = _write(tmp_path / "apps" / "api" / "src" / "server.ts", "export {}\n")

    result = TsconfigResolver().resolve_alias("@acme/util/strings", str(importer))

    assert result is not None
    assert Path(result) == target.resolve()


def test_every_dotted_link_of_a_chain_is_followed(tmp_path):
    target = _write(tmp_path / "libs" / "shared" / "src" / "index.ts", "export {}\n")
    _write_json(tmp_path / "tsconfig.base.json", {
        "compilerOptions": {"baseUrl": ".", "paths": _SHARED},
    })
    _write_json(tmp_path / "configs" / "tsconfig.app.json", {"extends": "../tsconfig.base"})
    _write_json(
        tmp_path / "apps" / "api" / "tsconfig.json",
        {"extends": "../../configs/tsconfig.app"},
    )
    importer = _write(tmp_path / "apps" / "api" / "src" / "main.ts", "export {}\n")

    result = TsconfigResolver().resolve_alias("@acme/shared", str(importer))

    assert result is not None
    assert Path(result) == target.resolve()


def test_jsconfig_with_a_dotted_extends(tmp_path):
    target = _write(tmp_path / "libs" / "shared" / "src" / "index.ts", "export {}\n")
    _write_json(tmp_path / "jsconfig.base.json", {
        "compilerOptions": {"baseUrl": ".", "paths": _SHARED},
    })
    _write_json(tmp_path / "apps" / "web" / "jsconfig.json", {"extends": "../../jsconfig.base"})
    importer = _write(tmp_path / "apps" / "web" / "src" / "main.js", "export {}\n")

    result = TsconfigResolver().resolve_alias("@acme/shared", str(importer))

    assert result is not None
    assert Path(result) == target.resolve()


def test_a_folder_named_like_the_base_does_not_hide_it(tmp_path):
    # tsc only takes the path as written when it is a file; a folder of that
    # name sends it on to the ".json" file.
    importer, target = _monorepo(tmp_path)
    (tmp_path / "tsconfig.base").mkdir()

    result = TsconfigResolver().resolve_alias("@acme/shared", str(importer))

    assert result is not None
    assert Path(result) == target.resolve()
