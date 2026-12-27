"""Which files are kept out of an AI app's answers because they usually hold secrets.

Judged by the path alone. A password written inside ordinary source is not found here.
"""

from __future__ import annotations

from pathlib import Path

_PRIVATE_PARTS = {
    ".git",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".azure",
    ".code-review-graph",
    ".terraform",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".envrc",
    ".pgpass",
    ".htpasswd",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
}
_PRIVATE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".tfstate", ".kdbx"}


def may_show(path: str) -> bool:
    """Whether a file may be named in an answer. *path* is relative to the repository.

    A path that is not plain, such as one with ``..`` or a backslash, may not be.
    """
    if not path or len(path) > 1024 or "\\" in path or ":" in path or not path.isprintable():
        return False
    parts = path.lower().split("/")
    return not any(
        part in {"", ".", ".."}
        or part in _PRIVATE_PARTS
        or part == ".env"
        or part.startswith(".env.")
        or part in {"credentials", "secrets"}
        or part.startswith(("credentials.", "secrets."))
        or Path(part).suffix in _PRIVATE_SUFFIXES
        for part in parts
    )
