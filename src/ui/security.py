"""Request guards for the local web app.

The app listens on the user's machine without accounts, so two browser attacks matter:

- Cross-site requests: any web page open in the same browser can submit a form to
  http://127.0.0.1:8000 (restore a backup, register a trade, start a task, shut down).
  Every request that changes something must come from a page of the app itself.
- DNS rebinding: a page on a domain that later resolves to 127.0.0.1 can read the app's
  responses (the backup download included). Only requests addressed to a local name, an IP
  address or a host the user allowed are served.
"""
from __future__ import annotations

import ipaddress
import os
from typing import Iterable, Optional, Set
from urllib.parse import urlsplit

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_LOCAL_NAMES = {"localhost"}


def _hostname(host_header: str) -> str:
    """Host header without port, lower case; IPv6 brackets removed."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        return h[1:].split("]", 1)[0]
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


def _is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def allowed_hosts(extra: Optional[Iterable[str]] = None) -> Set[str]:
    """Names accepted besides local names and IP addresses: `extra` plus HONEY_MONEY_ALLOWED_HOSTS (comma list)."""
    names = {_hostname(h) for h in (extra or []) if h}
    env = os.getenv("HONEY_MONEY_ALLOWED_HOSTS", "")
    names |= {_hostname(h) for h in env.split(",") if h.strip()}
    return {n for n in names if n}


def host_allowed(host_header: str, extra: Set[str]) -> bool:
    name = _hostname(host_header)
    if not name:
        return False
    return name in _LOCAL_NAMES or name.endswith(".localhost") or _is_ip(name) or name in extra


def same_origin(method: str, host_header: str, origin: Optional[str], fetch_site: Optional[str],
                referer: Optional[str], scheme: Optional[str] = None) -> bool:
    """True when a state-changing request comes from a page served by this same app."""
    if method.upper() in _SAFE_METHODS:
        return True
    host = (host_header or "").strip().lower()
    if origin is not None:
        o = origin.strip().lower()
        try:
            url = urlsplit(o)
            return o != "null" and url.netloc == host and (not scheme or url.scheme == scheme)
        except ValueError:
            return False
    if fetch_site is not None:
        return fetch_site.strip().lower() in ("same-origin", "none")
    if referer:
        return same_origin(method, host, referer, None, None, scheme)
    # No browser header at all (command-line clients, tests): nothing a web page can forge.
    return True
