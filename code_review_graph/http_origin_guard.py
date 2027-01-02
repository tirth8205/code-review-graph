"""Host/Origin validation for the opt-in ``serve --http`` MCP endpoint.

The module-level checks (``split_host_port``, ``is_loopback_host`` and
``loopback_origin_allowed``) also back the ``visualize --serve`` page server in
``visualize_server.py``.

``code-review-graph serve --http`` starts a FastMCP streamable-http server bound
to loopback (127.0.0.1:5555 by default). A loopback bind is not by itself an
access control for a browser: a page the user visits can point a hostname it
controls at 127.0.0.1 (DNS rebinding) and then drive the MCP tools, which read
the user's source tree.

The defense is to check the two headers the browser controls but cannot forge
away:

* ``Host`` — a rebound request arrives with the attacker's hostname, not
  ``127.0.0.1``/``localhost``, so an allow-list on ``Host`` rejects it.
* ``Origin`` — cross-site requests carry the initiating site's origin. Ordinary
  MCP clients are not browsers and send no ``Origin`` at all, so requiring the
  origin (when present) to be the loopback endpoint costs them nothing.

The guard is a **pure ASGI** middleware rather than a
``starlette.middleware.base.BaseHTTPMiddleware`` subclass: streamable-http keeps
long-lived streaming/SSE responses open, and ``BaseHTTPMiddleware`` buffers
through an anyio task pair that interferes with them.

Binding an address that is not loopback (``--host 0.0.0.0``) needs
``--allow-remote`` (see :func:`is_loopback_bind`), and the guard stays on there
too. Such a server cannot know every name it is reached by, and a container or
proxy can map its port, so the rules are looser but still stop rebinding: a
rebound request always carries a DNS name the page controls, never an IP
address. ``Host`` must name localhost, an IP address, the name passed to
``--host`` or a name passed to ``--allow-host``, with any port, and an
``Origin`` must name the same host and port as ``Host``.

The class keeps the name :class:`LoopbackOriginGuard` so existing imports keep
working, though it now guards every bind.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable

from starlette.middleware import Middleware
from starlette.types import ASGIApp, Receive, Scope, Send

#: Common spellings retained for callers that import this public constant.
#: Numeric validation itself uses :mod:`ipaddress` so all of 127.0.0.0/8 is
#: protected, not only 127.0.0.1.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

_ALLOWED_ORIGIN_SCHEMES = frozenset({"http", "https"})
_FORBIDDEN_AUTHORITY_CHARS = frozenset("/\\?#@")
_NAME_LABEL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_")


def is_loopback_host(host: str) -> bool:
    """Return ``True`` when ``host`` is a loopback bind address."""
    value = host.strip().lower()
    if value == "localhost":
        return True
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    # ``::ffff:127.0.0.1`` is loopback, but older patch releases of Python say
    # otherwise; check the IPv4 address inside so every version agrees.
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def is_loopback_bind(host: str) -> bool:
    """Return ``True`` when binding ``host`` keeps the server on this machine.

    Stricter than :func:`is_loopback_host`: a value with spaces around it is
    not loopback here, since the address actually bound is the raw value.
    """
    return host == host.strip() and is_loopback_host(host)


def _is_ip_address(host: str) -> bool:
    """Return ``True`` when ``host`` (as :func:`split_host_port` gives it) is an IP."""
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def normalize_allowed_host(value: str) -> str:
    """Return ``value`` as a lowercase name for ``--allow-host``.

    Only a plain name or IP address is taken: no port, no wildcard, no path.

    Raises:
        ValueError: ``value`` is not a plain host name or IP address.
    """
    name = value.strip().lower()
    if _is_ip_address(name):
        return name
    labels = name.split(".")
    if not name or not all(
        label
        and set(label) <= _NAME_LABEL_CHARS
        and not label.startswith("-")
        and not label.endswith("-")
        for label in labels
    ):
        raise ValueError(
            f"not a valid allowed host name: {value!r} (give a plain name such as "
            "crg or crg.example.com, with no port or wildcard)"
        )
    return name


def _normalize_port(value: str) -> str | None:
    """Return a canonical valid TCP port, or ``None`` when invalid."""
    if not (value.isascii() and value.isdigit()):
        return None
    # Look at the length first: ``int`` raises on a number thousands of digits long.
    digits = value.lstrip("0") or "0"
    if len(digits) > 5 or int(digits) > 65535:
        return None
    return digits


def split_host_port(value: str) -> tuple[str, str | None]:
    """Split a ``Host``/authority value into a lowercased host and optional port.

    Handles bracketed IPv6 literals (``[::1]:5555``) as well as the usual
    ``127.0.0.1:5555`` and bare ``localhost`` forms.

    Invalid authorities return ``("", None)``. In particular, bracketed IPv6
    must end after ``]`` or continue with exactly ``:<numeric-port>``.
    """
    value = value.strip()
    if (
        not value
        or any(char.isspace() for char in value)
        or any(char in _FORBIDDEN_AUTHORITY_CHARS for char in value)
    ):
        return "", None

    if value.startswith("["):
        closing = value.find("]")
        if closing <= 1:
            return "", None
        literal = value[1:closing]
        rest = value[closing + 1 :]
        try:
            address = ipaddress.ip_address(literal)
        except ValueError:
            return "", None
        if address.version != 6:
            return "", None
        if not rest:
            port = None
        elif rest.startswith(":"):
            port = _normalize_port(rest[1:])
            if port is None:
                return "", None
        else:
            return "", None
        return f"[{address.compressed}]", port

    if "[" in value or "]" in value or value.count(":") > 1:
        return "", None

    host, separator, raw_port = value.rpartition(":")
    if separator:
        if not host:
            return "", None
        port = _normalize_port(raw_port)
        if port is None:
            return "", None
    else:
        host = value
        port = None

    try:
        host = ipaddress.ip_address(host).compressed
    except ValueError:
        host = host.lower()
    return host, port


def loopback_authority_allowed(
    value: str | None,
    *,
    port: str,
    implicit_port: str | None = None,
) -> bool:
    """Return ``True`` when ``value`` names a loopback host on ``port``.

    ``implicit_port`` stands in for a value that gives no port; ``None``
    accepts a value with no port at all.
    """
    if not value:
        return False
    host, given_port = split_host_port(value)
    effective_port = given_port if given_port is not None else implicit_port
    if effective_port is not None and effective_port != port:
        return False
    return is_loopback_host(host)


def loopback_origin_allowed(
    origin: str,
    *,
    port: str,
    schemes: frozenset[str] = _ALLOWED_ORIGIN_SCHEMES,
) -> bool:
    """Return ``True`` when ``origin`` is a loopback origin on ``port``.

    ``null`` and any scheme outside ``schemes`` are refused.
    """
    scheme, separator, authority = origin.partition("://")
    scheme = scheme.lower()
    if not separator or scheme not in schemes:
        return False
    return loopback_authority_allowed(
        authority,
        port=port,
        implicit_port="443" if scheme == "https" else "80",
    )


class LoopbackOriginGuard:
    """Reject cross-origin and rebound-``Host`` requests.

    On a loopback bind, ``Host`` and ``Origin`` must name loopback on the bound
    port. On any other bind, ``Host`` must name localhost, an IP address, the
    bound host name or one of ``allowed_hosts``, with any port, and ``Origin``
    must match ``Host``.

    Args:
        app: The wrapped ASGI application.
        host: The address the server is bound to.
        port: The port the server is bound to.
        allowed_hosts: Extra names accepted in ``Host`` on a bind that is not
            loopback (``serve --allow-host``). A loopback bind ignores them.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        host: str,
        port: int,
        allowed_hosts: Iterable[str] = (),
    ) -> None:
        self.app = app
        self.loopback = is_loopback_bind(host)
        self.port = str(port)
        names = {normalize_allowed_host(name) for name in allowed_hosts}
        bound = host.strip().lower()
        # A bind by name (``--host devbox.lan``) accepts that name in Host too.
        if bound and not _is_ip_address(bound):
            names.add(bound)
        self.allowed_names = frozenset(names)

    def _authority_allowed(
        self,
        value: str | None,
        *,
        implicit_port: str | None = None,
    ) -> bool:
        return loopback_authority_allowed(
            value, port=self.port, implicit_port=implicit_port
        )

    def _host_allowed(self, value: str | None) -> bool:
        if self.loopback:
            return self._authority_allowed(value)
        if not value:
            return False
        # Any port: a container or proxy may map the bound port to another.
        host, _port = split_host_port(value)
        if not host:
            return False
        return is_loopback_host(host) or _is_ip_address(host) or host in self.allowed_names

    def _origin_allowed(self, origin: str, host_header: str) -> bool:
        scheme, separator, authority = origin.partition("://")
        scheme = scheme.lower()
        if not separator or scheme not in _ALLOWED_ORIGIN_SCHEMES:
            return False
        if self.loopback:
            return self._authority_allowed(
                authority,
                implicit_port="443" if scheme == "https" else "80",
            )
        return split_host_port(authority) == split_host_port(host_header)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        host_values: list[str] = []
        origin_values: list[str] = []
        for key, value in scope["headers"]:
            name = key.decode("latin-1").lower()
            if name == "host":
                host_values.append(value.decode("latin-1"))
            elif name == "origin":
                origin_values.append(value.decode("latin-1"))

        # DNS rebinding: the browser resolves a name the page controls to this
        # server but still sends that name in Host. Duplicate Host headers are
        # rejected rather than letting the last header overwrite an earlier one.
        if len(host_values) != 1 or not self._host_allowed(host_values[0]):
            await self._forbid(send, "Forbidden: unrecognized Host header")
            return
        host_header = host_values[0]

        # Cross-site browser requests carry Origin; non-browser MCP clients omit
        # it, so an absent Origin is not treated as suspicious. Duplicate Origin
        # headers are rejected rather than letting a trailing loopback value win.
        if len(origin_values) > 1 or (
            origin_values and not self._origin_allowed(origin_values[0], host_header)
        ):
            await self._forbid(send, "Forbidden: cross-origin request")
            return

        await self.app(scope, receive, send)

    @staticmethod
    async def _forbid(send: Send, message: str) -> None:
        body = message.encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def build_http_middleware(
    host: str, port: int, *, allowed_hosts: Iterable[str] = ()
) -> list[Middleware]:
    """Return the ASGI middleware stack for the ``serve --http`` transport.

    Shared by the server entry point and the tests so both exercise the same
    configuration.
    """
    return [
        Middleware(
            LoopbackOriginGuard, host=host, port=port, allowed_hosts=tuple(allowed_hosts)
        )
    ]
