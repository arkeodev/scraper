"""
Outbound HTTP restricted to public internet addresses.

Every request the application makes on behalf of a user, including the ones made
by the browser, goes through a local proxy that refuses to connect to
non-public addresses. The check runs on the address actually connected to, so
redirects and DNS changes between requests cannot bypass it.
"""

import ipaddress
import logging
import select
import socket
import socketserver
import threading
from functools import lru_cache
from typing import Optional
from urllib.parse import urlsplit

import requests

REQUEST_TIMEOUT = 10
CONNECT_TIMEOUT = 10
IDLE_TIMEOUT = 30
MAX_HEADER_BYTES = 64 * 1024
NAT64_NETWORK = ipaddress.ip_network("64:ff9b::/96")


class BlockedAddressError(OSError):
    """Raised when a host resolves to an address that is not public."""


def is_public_address(address: str) -> bool:
    """Return True if the IP address is reachable on the public internet."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if ip.version == 6:
        if ip in NAT64_NETWORK or ip.sixtofour or ip.teredo:
            return False
        ip = ip.ipv4_mapped or ip
    return ip.is_global and not ip.is_multicast


def connect_public(host: str, port: int) -> socket.socket:
    """Connect to the host, refusing it if any of its addresses is not public."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not all(is_public_address(info[4][0]) for info in infos):
        raise BlockedAddressError("Host does not resolve to a public address")

    last_error: Optional[OSError] = None
    for family, kind, proto, _, address in infos:
        upstream = socket.socket(family, kind, proto)
        upstream.settimeout(CONNECT_TIMEOUT)
        try:
            upstream.connect(address)
            return upstream
        except OSError as e:
            upstream.close()
            last_error = e
    raise last_error or OSError("Host has no addresses")


class _ProxyHandler(socketserver.BaseRequestHandler):
    """Handles one CONNECT tunnel or one plain HTTP request."""

    def handle(self) -> None:
        self.request.settimeout(IDLE_TIMEOUT)
        try:
            head, body = self._read_head()
            method, target, version = head[0].split(" ")
            is_tunnel = method == "CONNECT"
            url = urlsplit(f"//{target}" if is_tunnel else target)
            port = url.port or 80
            if not url.hostname or (not is_tunnel and url.scheme != "http"):
                raise ValueError("Unsupported proxy request")
        except (OSError, ValueError):
            self._reply("400 Bad Request")
            return

        try:
            upstream = connect_public(url.hostname, port)
        except BlockedAddressError:
            logging.warning("Blocked a request to a non-public address")
            self._reply("403 Forbidden")
            return
        except OSError:
            self._reply("502 Bad Gateway")
            return

        with upstream:
            try:
                if is_tunnel:
                    self._reply("200 Connection Established", close=False)
                else:
                    path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                    upstream.sendall(
                        self._origin_head(f"{method} {path} {version}", head[1:])
                    )
                if body:
                    upstream.sendall(body)
                self._relay(upstream)
            except OSError:
                return

    def _read_head(self) -> tuple[list[str], bytes]:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.request.recv(8192)
            if not chunk or len(data) > MAX_HEADER_BYTES:
                raise ValueError("Incomplete or oversized request header")
            data += chunk
        head, body = data.split(b"\r\n\r\n", 1)
        return head.decode("latin-1").split("\r\n"), body

    @staticmethod
    def _origin_head(request_line: str, headers: list[str]) -> bytes:
        # One request per connection, so a reused connection cannot carry a
        # request for a host that has not been checked.
        dropped = ("connection:", "proxy-connection:", "proxy-authorization:")
        kept = [h for h in headers if not h.lower().startswith(dropped)]
        lines = [request_line, *kept, "Connection: close", "", ""]
        return "\r\n".join(lines).encode("latin-1")

    def _reply(self, status: str, close: bool = True) -> None:
        headers = "Content-Length: 0\r\nConnection: close\r\n" if close else ""
        try:
            self.request.sendall(f"HTTP/1.1 {status}\r\n{headers}\r\n".encode())
        except OSError:
            logging.debug("Proxy client disconnected before the reply")

    def _relay(self, upstream: socket.socket) -> None:
        peers = {self.request: upstream, upstream: self.request}
        while True:
            readable, _, _ = select.select(list(peers), [], [], IDLE_TIMEOUT)
            if not readable:
                return
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                peers[source].sendall(data)


class _ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True


@lru_cache(maxsize=1)
def public_only_proxy_url() -> str:
    """Start the proxy on first use and return its URL."""
    server = _ProxyServer(("127.0.0.1", 0), _ProxyHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def public_only_session() -> requests.Session:
    """Return a requests session that can only reach public addresses."""
    session = requests.Session()
    # Environment proxy settings would take precedence and skip the check.
    session.trust_env = False
    session.proxies = dict.fromkeys(("http", "https"), public_only_proxy_url())
    return session
