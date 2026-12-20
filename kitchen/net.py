"""Shared outbound HTTP helpers: SSRF protection, consistent User-Agent, size caps, and typed error mapping."""

from __future__ import annotations

import ipaddress
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .db import KitchenError

USER_AGENT = "Muskelagent-Kitchen/2.0 (+https://github.com/muskelagent)"
DEFAULT_TIMEOUT = 12.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB


def validate_public_url(url: str) -> str:
    """Validate that a URL is public http(s) and does not target loopback or private networks."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise KitchenError("validation_error", "Bitte eine gültige http(s)-URL angeben.")
    host = parsed.hostname
    if host.lower() in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise KitchenError("validation_error", "Lokale Adressen sind für externe Abrufe nicht erlaubt.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise KitchenError("validation_error", "Private oder lokale IP-Adressen sind nicht erlaubt.")
    except ValueError:
        try:
            for info in socket.getaddrinfo(host, None):
                ip = ipaddress.ip_address(info[4][0])
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                    raise KitchenError("validation_error", "Ziel-Host löst auf eine private/lokale IP auf.")
        except socket.gaierror:
            pass
    return parsed.geturl()


def fetch_text(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    accept: str = "text/html,application/xhtml+xml,application/ld+json,application/json;q=0.9,*/*;q=0.8",
    max_bytes: int = MAX_RESPONSE_BYTES,
    validate_public: bool = True,
) -> str:
    target = validate_public_url(url) if validate_public else url.strip()
    req = urllib.request.Request(
        target,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raw = raw[:max_bytes]
            charset = resp.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, errors="replace")
    except urllib.error.HTTPError as err:
        raise KitchenError("fetch_error", f"Server antwortete mit HTTP {err.code}.", {"url": target, "status": err.code}) from err
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise KitchenError("fetch_error", f"Abruf fehlgeschlagen: {err}", {"url": target}) from err


def fetch_json(url: str, *, timeout: float = DEFAULT_TIMEOUT, validate_public: bool = True) -> dict[str, Any]:
    text = fetch_text(url, timeout=timeout, accept="application/json", validate_public=validate_public)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as err:
        raise KitchenError("fetch_error", f"Ungültige JSON-Antwort: {err}", {"url": url}) from err
    if not isinstance(data, dict):
        raise KitchenError("fetch_error", "Unerwartetes Antwortformat (kein JSON-Objekt).", {"url": url})
    return data
