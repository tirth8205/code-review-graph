"""Bad dbt configuration must not prevent unrelated SQL indexing."""

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser


def test_dbt_model_paths_falls_back_on_invalid_utf8(tmp_path):
    project = tmp_path / "dbt_project.yml"
    project.write_bytes(b"name: caf\xe9\n")
    parser = CodeParser(tmp_path)
    assert parser._dbt_model_paths(project) == ((tmp_path / "models").resolve(),)


def test_dbt_model_paths_keeps_usable_siblings(tmp_path):
    project = tmp_path / "dbt_project.yml"
    project.write_text(r'model-paths: ["bad\0path", "warehouse"]', encoding="utf8")
    assert CodeParser(tmp_path)._dbt_model_paths(project) == ((tmp_path / "warehouse").resolve(),)


def test_build_indexes_default_models_and_plain_ddl_with_bad_encoding(tmp_path):
    (tmp_path / "dbt_project.yml").write_bytes(b"name: caf\xe9\n")
    models = tmp_path / "models"
    models.mkdir()
    model = models / "summary.sql"
    model.write_text("SELECT 1", encoding="utf8")
    ddl = tmp_path / "schema.sql"
    ddl.write_text("CREATE TABLE customers (id int);", encoding="utf8")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        assert not full_build(tmp_path, store)["errors"]
        assert store.get_node(f"{model.as_posix()}::summary")
        assert store.get_node(f"{ddl.as_posix()}::customers")
