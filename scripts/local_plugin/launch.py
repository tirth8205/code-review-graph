"""Starts the plugin's MCP server with the Python and packages inside this folder.

The AI app runs ``runtime/bin/python3.12 -I -B launch.py --client NAME``. ``-I``
keeps the user's own Python packages and settings out. Nothing is written to the
plugin folder: compiled files go to the user's cache folder.
"""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSION = "@VERSION@"

for name in list(os.environ):
    # Read when the engine is imported, so this has to come first.
    if name.startswith(("CRG_", "GIT_", "PYTHON")):
        del os.environ[name]
sys.pycache_prefix = str(Path.home() / "Library/Caches/code-review-graph-plugin" / VERSION)
sys.dont_write_bytecode = False
os.environ["PYTHONPYCACHEPREFIX"] = sys.pycache_prefix

if __name__ == "__main__":
    if sys.platform != "darwin" or os.uname().machine != "arm64":
        sys.exit("Code Review Graph: this package is for Macs with Apple silicon.")
    from code_review_graph.plugin_server import main

    sys.exit(main([*sys.argv[1:], "--plugin-version", VERSION]))
