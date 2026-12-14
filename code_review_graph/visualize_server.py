"""The local web server behind ``visualize --serve``.

It answers a fixed list of paths and nothing else:

* ``/`` and ``/graph.html``: the page;
* ``/d3.v7.min.js``: the D3 copy written next to the page;
* ``/graph.data.js``: the page's data file, only when this run wrote one
  (``--sidecar``).

A URL is never turned into a file path, so no other file in the data folder
(``graph.db``, exports, the wiki) can be read through the server, and there
is no folder listing. Only ``GET`` and ``HEAD`` are answered.

Each request must also:

* name a loopback host in ``Host`` (``localhost``, ``127.0.0.1`` or
  ``[::1]``), so a web page that points its own host name at 127.0.0.1 is
  refused. Any port is accepted, because a forwarded port
  (``ssh -L 9000:localhost:8765``, an editor's port forward, a local proxy on
  port 80) names another one. A tunnel or proxy that passes on an outside host
  name is refused; it must send a loopback ``Host``;
* send no ``Origin``, or the ``http://`` origin of the ``Host`` it names, so a
  page on another local port is refused;
* not come from another web page. Browsers mark such loads with
  ``Sec-Fetch-Site: cross-site`` or ``same-site`` (a page on another
  localhost port is ``same-site``). The loads allowed from another site are
  opening the page itself in a tab or a frame (editors' built-in browsers
  show a localhost page in a frame). Neither lets that site read the page.

Every answer, refusals included, carries
``Cross-Origin-Resource-Policy: same-origin`` and ``nosniff``, so a browser
that sends no ``Sec-Fetch-*`` headers still will not hand D3 or the data file
to a page from another origin.

The server binds 127.0.0.1 only and reads each file when it is asked for, so
running ``visualize`` again while it serves shows the new page on reload.
"""

from __future__ import annotations

import os
import socketserver
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

from .http_origin_guard import is_loopback_host, loopback_origin_allowed, split_host_port
from .visualization import D3_LOCAL_FILENAME, sidecar_filename

#: The port ``visualize --serve`` listens on.
DEFAULT_PORT = 8765
#: The only address the server binds.
BIND_HOST = "127.0.0.1"

_METHODS = ("GET", "HEAD")
_ORIGIN_SCHEMES = frozenset({"http"})
_OWN_SITE = frozenset({"same-origin", "none"})
_OTHER_SITE = frozenset({"same-site", "cross-site"})
#: How another site may open the page: in a tab, or in a frame.
_PAGE_DESTS = frozenset({"document", "iframe", "frame"})
_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}
#: Sent with every answer, refusals included.
RESPONSE_HEADERS: tuple[tuple[str, str], ...] = (
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("X-Content-Type-Options", "nosniff"),
    ("Cache-Control", "no-store"),
    ("Referrer-Policy", "no-referrer"),
)


@dataclass(frozen=True)
class Verdict:
    """The answer to one request: a status and, for 200, the file to send."""

    status: int
    file: Path | None = None


def page_routes(html_path: Path, *, sidecar: bool) -> dict[str, Path]:
    """Return the fixed URL path to file map for the page at *html_path*.

    The data file is listed only when *sidecar* is true, so one left behind
    by an earlier ``--sidecar`` run is not served.
    """
    folder = html_path.parent
    routes = {
        "/": html_path,
        "/" + quote(html_path.name): html_path,
        "/" + D3_LOCAL_FILENAME: folder / D3_LOCAL_FILENAME,
    }
    if sidecar:
        name = sidecar_filename(html_path)
        routes["/" + quote(name)] = folder / name
    return routes


def _site_allowed(headers: Mapping[str, str], *, opens_page: bool) -> bool:
    """Apply the ``Sec-Fetch-*`` rule; a request without them passes."""
    site = headers.get("sec-fetch-site")
    if site is None or site in _OWN_SITE:
        return True
    if site not in _OTHER_SITE:
        return False
    return (
        opens_page
        and headers.get("sec-fetch-mode") == "navigate"
        and headers.get("sec-fetch-dest", "document") in _PAGE_DESTS
    )


def judge_request(
    method: str,
    target: str,
    headers: Mapping[str, str],
    *,
    routes: Mapping[str, Path],
) -> Verdict:
    """Decide the answer to one request without touching the disk.

    *headers* has lower-case names; a header sent more than once comes joined
    with ``", "``, which none of the checks accepts. The ``Host`` check comes
    first, so a refused host learns nothing about paths or methods.
    """
    host, host_port = split_host_port(headers.get("host") or "")
    if not is_loopback_host(host):
        return Verdict(403)
    origin = headers.get("origin")
    if origin is not None and not loopback_origin_allowed(
        origin, port=host_port or "80", schemes=_ORIGIN_SCHEMES
    ):
        return Verdict(403)
    path = target.split("?", 1)[0].split("#", 1)[0]
    file = routes.get(path)
    if not _site_allowed(headers, opens_page=file is not None and file.suffix == ".html"):
        return Verdict(403)
    if method not in _METHODS:
        return Verdict(405)
    if file is None:
        return Verdict(404)
    return Verdict(200, file)


class _PageHandler(BaseHTTPRequestHandler):
    """Answers from the server's fixed routes; never from the folder."""

    server: _PageServer
    timeout = 30

    def _answer(self) -> None:
        headers = {
            name.lower(): ", ".join(self.headers.get_all(name) or [])
            for name in self.headers.keys()
        }
        verdict = judge_request(self.command, self.path, headers, routes=self.server.routes)
        if verdict.status != 200 or verdict.file is None:
            self._send_plain(verdict.status)
            return
        try:
            body = verdict.file.read_bytes()
        except OSError:
            # Not written (yet), removed, or a folder: the route has no file.
            self._send_plain(404)
            return
        self.send_response(200)
        self.send_header(
            "Content-Type",
            _CONTENT_TYPES.get(verdict.file.suffix, "application/octet-stream"),
        )
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # Every common method goes through the same checks; only GET and HEAD
    # can be answered with a file.
    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = _answer  # noqa: N815
    do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = _answer  # noqa: N815

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        """Answer a malformed or unknown request in plain text, with the same headers."""
        self.close_connection = True
        self._send_plain(code)

    def _send_plain(self, status: int) -> None:
        phrase = self.responses.get(status, ("",))[0]
        body = f"{int(status)} {phrase}\n".encode("ascii", "replace")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if status == 405:
            self.send_header("Allow", ", ".join(_METHODS))
        self._send_common_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_common_headers(self) -> None:
        for name, value in RESPONSE_HEADERS:
            self.send_header(name, value)


class _PageServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second program bind the same port.
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: tuple[str, int], routes: Mapping[str, Path]) -> None:
        self.routes = dict(routes)
        super().__init__(address, _PageHandler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind also does a reverse DNS lookup of the
        # address, which can stall on some networks and is not needed here.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def make_server(
    html_path: Path, *, sidecar: bool, port: int = DEFAULT_PORT
) -> ThreadingHTTPServer:
    """Bind the page server on 127.0.0.1:*port* (0 picks a free port)."""
    return _PageServer((BIND_HOST, port), page_routes(Path(html_path), sidecar=sidecar))


def serve_page(html_path: Path, *, sidecar: bool, port: int = DEFAULT_PORT) -> None:
    """Serve the page at *html_path* until Ctrl+C."""
    with make_server(html_path, sidecar=sidecar, port=port) as server:
        bound_port = server.server_address[1]
        print(f"Serving at http://localhost:{bound_port}/{quote(Path(html_path).name)}")
        print("Press Ctrl+C to stop.")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nServer stopped.")
