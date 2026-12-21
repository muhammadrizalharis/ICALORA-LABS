"""Penjaga SSRF untuk mengambil URL dari pihak luar (hasil pencarian, metadata publikasi).

URL teks-penuh berasal dari Brave/SearXNG/Tavily/OpenAlex/Crossref/Unpaywall, artinya bisa
dikendalikan penyerang (PDF yang terindeks, redirect). Backend berjalan di jaringan host,
jadi tanpa penjaga ia bisa dipakai menjangkau layanan loopback/LAN.

Aturan:
- hanya http/https, port 80/443, tanpa userinfo (``user:pass@``);
- host di-resolve dan SEMUA alamatnya harus publik (bukan privat, loopback, link-local,
  CGNAT 100.64/10, ULA, multicast, reserved; alamat IPv4 tertanam di IPv6 ikut diperiksa);
- koneksi dibuka ke alamat yang sudah divalidasi (bukan resolve ulang), sehingga DNS
  rebinding tidak bisa membelokkan ke alamat internal; SNI/sertifikat tetap memakai nama host;
- redirect tidak diikuti otomatis: pemanggil memvalidasi ulang setiap lompatan.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
from collections.abc import Iterable
from urllib.parse import urlsplit

import anyio
import certifi
import httpcore
import httpx

ALLOWED_PORTS = frozenset({80, 443})
MAX_REDIRECTS = 5
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SSL_CONTEXT: ssl.SSLContext | None = None


class BlockedURL(ValueError):
    """URL/alamat tujuan ditolak penjaga SSRF."""


class BlockedConnect(httpcore.ConnectError):
    """Koneksi ditolak di tingkat soket (alamat hasil resolve tidak publik)."""


def is_public_ip(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        embedded = [addr.ipv4_mapped, addr.sixtofour]
        if addr.teredo:
            embedded.append(addr.teredo[1])
        if addr in _NAT64:
            embedded.append(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
        if any(e is not None and not is_public_ip(str(e)) for e in embedded):
            return False
    return bool(
        addr.is_global
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
        and not addr.is_loopback
        and not addr.is_link_local
    )


def _port_of(parts) -> int:
    try:
        port = parts.port
    except ValueError as exc:
        raise BlockedURL("port tidak valid") from exc
    return port or (443 if parts.scheme == "https" else 80)


def check_url(url: str) -> tuple[str, int]:
    """Validasi statis (tanpa DNS): skema, port, userinfo, alamat IP literal. Kembalikan
    (host, port)."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError as exc:
        raise BlockedURL("URL tidak valid") from exc
    if parts.scheme not in ("http", "https"):
        raise BlockedURL("skema bukan http/https")
    if parts.username is not None or parts.password is not None:
        raise BlockedURL("URL berisi kredensial")
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise BlockedURL("host kosong")
    port = _port_of(parts)
    if port not in ALLOWED_PORTS:
        raise BlockedURL("port selain 80/443")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise BlockedURL("host lokal") from None
    else:
        if not is_public_ip(host):
            raise BlockedURL("alamat IP tidak publik")
    return host, port


async def resolve_public(host: str, port: int) -> list[str]:
    """Resolve host; tolak bila ada satu saja alamat yang tidak publik."""
    try:
        infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise BlockedURL("host tidak bisa di-resolve") from exc
    addrs: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = str(sockaddr[0])
        if not is_public_ip(ip):
            raise BlockedURL("host mengarah ke alamat tidak publik")
        if ip not in addrs:
            addrs.append(ip)
    if not addrs:
        raise BlockedURL("host tanpa alamat")
    return addrs


async def assert_public_url(url: str) -> None:
    """Validasi lengkap sebelum URL dipakai (termasuk diteruskan ke layanan lain)."""
    host, port = check_url(url)
    await resolve_public(host, port)


def is_blocked(exc: BaseException | None) -> bool:
    """True bila galat (atau penyebab berantainya) berasal dari penjaga SSRF."""
    seen = 0
    while exc is not None and seen < 10:
        if isinstance(exc, (BlockedURL, BlockedConnect)):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """Backend jaringan httpcore: resolve, validasi, lalu sambung ke IP yang divalidasi."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if port not in ALLOWED_PORTS:
            raise BlockedConnect("port selain 80/443 diblokir")
        try:
            addrs = await resolve_public(host, port)
        except BlockedURL as exc:
            raise BlockedConnect(str(exc)) from exc
        last: Exception | None = None
        for ip in addrs:
            try:
                return await self._inner.connect_tcp(
                    ip, port, timeout=timeout, local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        assert last is not None
        raise last

    async def connect_unix_socket(self, path: str, timeout: float | None = None,
                                  socket_options: Iterable | None = None):
        raise BlockedConnect("unix socket diblokir")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _ssl_context() -> ssl.SSLContext:
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        _SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
    return _SSL_CONTEXT


class GuardedTransport(httpx.AsyncHTTPTransport):
    """Transport httpx yang semua koneksinya lewat `GuardedBackend` (tanpa proxy env)."""

    def __init__(self, limits: httpx.Limits | None = None) -> None:
        limits = limits or httpx.Limits(max_connections=32, max_keepalive_connections=8)
        ctx = _ssl_context()
        super().__init__(verify=ctx, trust_env=False, limits=limits)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ctx,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=GuardedBackend(),
        )


async def _check_request(request: httpx.Request) -> None:
    check_url(str(request.url))


def guarded_client(*, timeout: httpx.Timeout | float, headers: dict | None = None
                   ) -> httpx.AsyncClient:
    """AsyncClient untuk URL tak tepercaya: tanpa redirect otomatis, tanpa proxy env, setiap
    permintaan dicek statis (event hook) dan setiap koneksi dicek alamat IP-nya."""
    return httpx.AsyncClient(
        timeout=timeout,
        headers=headers,
        transport=GuardedTransport(),
        follow_redirects=False,
        trust_env=False,
        event_hooks={"request": [_check_request]},
    )
