"""Allow running as: python -m code_review_graph"""
import os
import sys

# Without -P, ``python -m`` puts the folder it starts in first on sys.path. MCP
# entries and hooks written by older releases start this way in the repository
# being worked on, so a module there could be imported in place of an
# installed one. Drop that entry before the CLI and what it loads are
# imported. ``install`` now writes ``-P`` (see ``constants.python_cli_args``).
# Python 3.10 has no safe_path; getattr lets cli.py say 3.11 is needed.
if not getattr(sys.flags, "safe_path", False) and sys.path:
    try:
        _start_folder = os.path.realpath(os.getcwd())
    except OSError:
        _start_folder = ""
    if sys.path[0] == "" or os.path.realpath(sys.path[0]) == _start_folder:
        del sys.path[0]

from .cli import main  # noqa: E402

main()
