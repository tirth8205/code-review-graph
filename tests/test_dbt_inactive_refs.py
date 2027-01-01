"""Disabled Jinja expressions must not participate in the dbt graph."""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser


@pytest.mark.parametrize("disabled", [
    "{# {{ ref('old') }} #}",
    "{#-\n{{ source('legacy', 'orders') }}\n-#}",
    "{% raw %}{{ ref('old') }}{% endraw %}",
    "{%- raw -%}{{ ref('old') }}{%- endraw -%}",
])
def test_parse_sql_inactive_refs_do_not_replace_ddl(disabled):
    sql = disabled + "\nCREATE TABLE live (id int);"
    nodes, _ = CodeParser()._parse_sql(Path("setup.sql"), sql.encode())
    assert [n.name for n in nodes if n.kind == "Class"] == ["live"]


def test_dbt_active_refs_skips_nested_markers_and_preserves_offsets():
    text = "{# {% raw %} #}\n{% raw %}{# {% endraw %}\n{{ ref('real') }}"
    [match] = CodeParser._dbt_active_refs(text)
    assert match.start() == text.index("{{")
    assert match.group(2) == "real"


def test_commenting_out_ref_removes_stored_edge(tmp_path):
    (tmp_path / ".git").mkdir()
    path = tmp_path / "orders.sql"
    live = "-- depends_on: {{ ref('active') }}\n"
    path.write_text("{{ ref('old') }}\n" + live, encoding="utf8")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        assert not full_build(tmp_path, store)["errors"]
        path.write_text("{#\n{{ ref('old') }}\n#}\n" + live, encoding="utf8")
        assert not incremental_update(tmp_path, store, changed_files=[path.name])["errors"]
        assert [(e.target_qualified, e.line) for e in store.get_edges_by_source(path.as_posix())
                if e.kind == "IMPORTS_FROM"] == [("active", 4)]
