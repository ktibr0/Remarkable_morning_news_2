"""Refuse outbound requests to private, loopback and other non-public addresses.

Feed, article and image URLs come from third parties. Without this guard a feed
could make the server fetch internal services (including this app's own API)
and print the response into a PDF. Set APP_ALLOW_PRIVATE_URLS=true to allow
feeds hosted on your own network, such as a local RSS bridge.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from typing import Any
from urllib.parse import urlsplit

import httpx


class BlockedURL(Exception):
    """Raised when a URL points at an address the app must not contact."""


def private_urls_allowed() -> bool:
    return os.getenv("APP_ALLOW_PRIVATE_URLS", "").strip().lower() in {"1", "true", "yes", "on"}


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise BlockedURL(f"only http(s) URLs are allowed: {url}")
    if private_urls_allowed():
        return
    host = parts.hostname
    try:
        addresses = [host] if _is_ip(host) else await _resolve(host, parts.port)
    except OSError as exc:
        raise BlockedURL(f"cannot resolve {host}: {exc}") from exc
    blocked = [address for address in addresses if not _is_public(address)]
    if not addresses or blocked:
        raise BlockedURL(
            f"{host} resolves to a non-public address ({', '.join(blocked) or 'none'}); "
            "set APP_ALLOW_PRIVATE_URLS=true to allow local feeds"
        )


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def _resolve(host: str, port: int | None) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port or 80, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


async def _guard_request(request: httpx.Request) -> None:
    await check_url(str(request.url))


def guarded_client(**kwargs: Any) -> httpx.AsyncClient:
    """An AsyncClient that checks every request, including each redirect hop."""
    hooks = kwargs.pop("event_hooks", {}) or {}
    hooks = {**hooks, "request": [_guard_request, *hooks.get("request", [])]}
    return httpx.AsyncClient(event_hooks=hooks, **kwargs)
