"""Bot Telegram: cek situs publik lewat setiap IP edge (DOWN hanya bila semua IP gagal)."""

import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from app.bot import telegram_bot as bot

URL = "https://situs.example/health"


def _fake(monkeypatch, ips, outcome):
    monkeypatch.setattr(bot, "_edge_ips", lambda host: list(ips))
    calls = []

    def once(url, ip=None):
        calls.append(ip)
        return outcome[ip]

    monkeypatch.setattr(bot, "_probe_once", once)
    return calls


def test_all_ips_ok(monkeypatch):
    calls = _fake(
        monkeypatch,
        ["192.0.2.1", "192.0.2.2"],
        {"192.0.2.1": (True, "HTTP 200"), "192.0.2.2": (True, "HTTP 200")},
    )
    assert bot._probe(URL) == (True, "HTTP 200")
    assert sorted(calls) == ["192.0.2.1", "192.0.2.2"]


def test_partial_failure_is_up_with_note(monkeypatch):
    _fake(
        monkeypatch,
        ["192.0.2.1", "192.0.2.2"],
        {"192.0.2.1": (False, "reset"), "192.0.2.2": (True, "HTTP 200")},
    )
    ok, info = bot._probe(URL)
    assert ok
    assert "sebagian jalur gagal (IP 192.0.2.1 gagal)" in info


def test_all_fail_is_down(monkeypatch):
    _fake(
        monkeypatch,
        ["192.0.2.1", "192.0.2.2"],
        {"192.0.2.1": (False, "reset"), "192.0.2.2": (False, "timeout")},
    )
    ok, info = bot._probe(URL)
    assert not ok
    assert info.startswith("semua 2 IP gagal")


def test_plain_http_and_ip_literal_not_pinned(monkeypatch):
    calls = _fake(monkeypatch, ["192.0.2.1"], {None: (True, "HTTP 200")})
    assert bot._probe("http://127.0.0.1:1/health")[0]
    assert bot._probe("https://127.0.0.1/health")[0]
    assert calls == [None, None]


def test_edge_ips_skip_ipv6_without_route(monkeypatch):
    infos = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443)),
    ]
    monkeypatch.setattr(bot.socket, "getaddrinfo", lambda *a, **k: infos)
    monkeypatch.setattr(bot, "_has_route", lambda ip: False)
    assert bot._edge_ips("situs.example") == ["192.0.2.1"]
    monkeypatch.setattr(bot, "_has_route", lambda ip: True)
    assert bot._edge_ips("situs.example") == ["192.0.2.1", "2001:db8::1"]


def test_probe_once_pins_ip_and_keeps_host():
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen["host"] = self.headers.get("Host")
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    try:
        port = server.server_address[1]
        ok, info = bot._probe_once(f"http://situs.example:{port}/health", "127.0.0.1")
    finally:
        server.server_close()
    assert (ok, info) == (True, "HTTP 204")
    assert seen["host"] == f"situs.example:{port}"
