import http.server
import socket
import threading

import pytest
import requests

from scraper import safe_http


@pytest.fixture
def local_server():
    """An HTTP server on loopback that redirects /redirect to its own root."""

    class Handler(http.server.BaseHTTPRequestHandler):
        hits: list[str] = []

        def do_GET(self):
            self.hits.append(self.path)
            redirect = self.path == "/redirect"
            self.send_response(302 if redirect else 200)
            if redirect:
                self.send_header("Location", f"http://127.0.0.1:{port}/secret")
            self.send_header("Content-Length", "6")
            self.end_headers()
            self.wfile.write(b"secret")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield port, Handler.hits
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1%en0",
        "fd00::1",
        "::ffff:127.0.0.1",
        "64:ff9b::7f00:1",
        "2002:7f00:1::",
    ],
)
def test_non_public_addresses_are_refused(address):
    assert not safe_http.is_public_address(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(address):
    assert safe_http.is_public_address(address)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "2130706433", "[::1]"])
def test_session_cannot_reach_loopback(local_server, host):
    port, hits = local_server

    response = safe_http.public_only_session().get(f"http://{host}:{port}/", timeout=5)

    assert response.status_code == 403
    assert hits == []


def test_https_to_loopback_is_refused(local_server):
    port, hits = local_server

    with pytest.raises(requests.exceptions.ProxyError):
        safe_http.public_only_session().get(f"https://127.0.0.1:{port}/", timeout=5)

    assert hits == []


def test_redirect_from_allowed_host_to_loopback_is_refused(local_server, monkeypatch):
    port, hits = local_server
    real_connect = safe_http.connect_public

    def connect(host, target_port):
        if host == "public.test":
            return socket.create_connection(("127.0.0.1", port))
        return real_connect(host, target_port)

    monkeypatch.setattr(safe_http, "connect_public", connect)

    response = safe_http.public_only_session().get(
        "http://public.test/redirect", timeout=5
    )

    assert response.status_code == 403
    assert hits == ["/redirect"]


def test_host_with_any_private_address_is_refused(monkeypatch):
    def resolve(host, port, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in ("93.184.215.14", "10.0.0.5")
        ]

    monkeypatch.setattr(safe_http.socket, "getaddrinfo", resolve)

    with pytest.raises(safe_http.BlockedAddressError):
        safe_http.connect_public("mixed.test", 80)
