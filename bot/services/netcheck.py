"""Is the C2 endpoint a build can actually reach?

A payload embeds its C2 address when the exe is linked. If that address is a
one-off quick tunnel, it stops resolving the moment the tunnel process dies —
the build keeps working, collects, posts three times and gives up. From the
chat that looks like "logs stopped coming at all", with nothing to point at.

This module answers the one question the panel has to ask before it links a
build: does the address it is about to bake into an exe exist right now, and
will it exist tomorrow?
"""

from __future__ import annotations

import asyncio
import socket
import urllib.error
import urllib.request
from urllib.parse import urlparse

# Hosts that are alive only while one process runs. A build pointing here works
# for minutes and is dead forever after, so it must never ship silently.
QUICK_TUNNEL_MARKERS: tuple[str, ...] = (
    "trycloudflare.com",
    "loca.lt",
    "ngrok.io",
    "ngrok-free.app",
    "ngrok.app",
    "pinggy.io",
    "pinggy.link",
    "serveo.net",
    "localhost.run",
    "bore.pub",
    "tunnelto.dev",
)


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def is_quick(url: str) -> bool:
    host = host_of(url)
    return bool(host) and any(marker in host for marker in QUICK_TUNNEL_MARKERS)


def _resolve(host: str) -> bool:
    try:
        socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        return True
    except (socket.gaierror, OSError):
        return False


def _get(url: str, timeout: float) -> tuple[int, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "panel-c2-check"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read(120).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), ""
    except (urllib.error.URLError, OSError, ValueError):
        return 0, ""


async def check(url: str, timeout: float = 6.0) -> dict:
    """One verdict on a C2 address: reachable, temporary, or dead.

    `issue` is the reason a build must not ship quietly, or "" when the endpoint
    answered `/health` with 200.
    """
    url = (url or "").rstrip("/")
    result = {
        "url": url,
        "host": host_of(url),
        "quick": False,
        "dns": False,
        "status": 0,
        "health": "",
        "issue": "",
    }
    if not url:
        result["issue"] = "C2_PUBLIC_URL пустой — exe соберётся без адреса и не пошлёт ничего"
        return result

    result["quick"] = is_quick(url)
    result["dns"] = await asyncio.to_thread(_resolve, result["host"])
    if not result["dns"]:
        result["issue"] = "домен не резолвится"
        return result

    status, body = await asyncio.to_thread(_get, url + "/health", timeout)
    result["status"] = status
    result["health"] = body.strip()[:80]
    if status != 200:
        result["issue"] = f"/health ответил {status or 'ничем'}"
        return result

    if result["quick"]:
        # Alive this minute, but the address dies with the tunnel process: the
        # exe in a victim's folder outlives it by days.
        result["issue"] = "адрес одноразового туннеля — умрёт вместе с процессом"
        return result

    return result


def healthy(result: dict) -> bool:
    return not result.get("issue")
