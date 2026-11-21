"""HTTP(S) на стандартной библиотеке, чтобы на сервер не ставить ничего лишнего.

IPv4 пробуется первым: на Hetzner IPv6 до Telegram зависает.
"""
from __future__ import annotations

import http.client
import socket
import ssl
from urllib.parse import urlsplit


def _connect(host: str, port: int, timeout: float) -> socket.socket:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    infos.sort(key=lambda info: info[0] != socket.AF_INET)
    error: OSError | None = None
    for family, kind, proto, _, address in infos:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(min(timeout, 10))
            sock.connect(address)
            sock.settimeout(timeout)
            return sock
        except OSError as exc:
            error = exc
            sock.close()
    raise error or OSError(f"нет адреса для {host}")


def request(url: str, body: bytes | None = None, headers: dict | None = None,
            timeout: float = 30, proxy: str | None = None) -> tuple[int, bytes]:
    """Один запрос: GET без тела, POST с телом. Возвращает (код, тело)."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    secure = parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    if proxy:
        via = urlsplit(proxy)
        if secure:
            conn = http.client.HTTPSConnection(via.hostname, via.port or 8080, timeout=timeout,
                                               context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(via.hostname, via.port or 8080, timeout=timeout)
        conn.set_tunnel(host, port)
    elif secure:
        context = ssl.create_default_context()
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
        conn.sock = context.wrap_socket(_connect(host, port, timeout), server_hostname=host)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.sock = _connect(host, port, timeout)
    try:
        conn.request("GET" if body is None else "POST", path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()
