"""Files that usually hold secrets are never named in an answer."""

from __future__ import annotations

import pytest

from code_review_graph.private_files import may_show


@pytest.mark.parametrize("path", [
    "report.py", "src/app/main.ts", "docs/environment.md", "src/secretsanta.py", "a b/c.py",
    ".github/workflows/ci.yml", "src/key.py",
])
def test_ordinary_source_is_shown(path):
    assert may_show(path)


@pytest.mark.parametrize("path", [
    ".env", "app/.ENV.local", ".envrc", "secrets.py", "config/credentials.json", "Secrets/a.py",
    ".aws/config", "deploy/id_rsa", "certs/server.pem", "certs/server.KEY", "infra/x.tfstate",
    ".git/config", ".npmrc",
])
def test_a_file_that_usually_holds_secrets_is_not(path):
    assert not may_show(path)


@pytest.mark.parametrize("path", [
    "", "../other/report.py", "a/./b.py", "a//b.py", "/etc/hosts", "C:/x.py", "a\\b.py",
    "a\nb.py", "a\u202eb.py", "a/" * 600 + "b.py",
])
def test_a_path_that_is_not_plain_is_not(path):
    assert not may_show(path)
