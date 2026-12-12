"""Static checks for FastMCP behind a Host-preserving proxy on loopback.

Avoid importing the optional MCP stack here. Invalid FastMCP settings can
prevent that stack from importing in precisely the environment being checked.
"""

from __future__ import annotations

import json
import os
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import urlsplit

_ORIGINS = ("GFLOW_MCP_OAUTH_BASE_URL", "GFLOW_MCP_PUBLIC_URL")
_ALLOWED = "FASTMCP_HTTP_ALLOWED_HOSTS"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _pattern(value: str) -> str:
    # FastMCP 4.2.x normalizes both sides before matching. Ports are ignored.
    value = value.strip().lower()
    if not value or any(c in value for c in "/@") or any(c.isspace() for c in value):
        raise ValueError
    if value.startswith("[") and "]" in value:
        return value[1:value.index("]")]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def _origin_host(value: str) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname
    if not host or parsed.username is not None or parsed.password is not None:
        raise ValueError
    if parsed.scheme != "https" and not (parsed.scheme == "http" and host in _LOOPBACK):
        raise ValueError
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.port == 0:
        raise ValueError
    if any(c.isspace() or c in "*?\\%" for c in host):
        raise ValueError
    return host


def check_mcp_hosts() -> dict[str, Any]:
    """Compare advertised origins to this process's FastMCP host settings."""
    hosts: set[str] = set()
    for name in _ORIGINS:
        value = os.environ.get(name, "").strip()
        if value:
            try:
                hosts.add(_origin_host(value))
            except ValueError:
                return {"mcp_host_status": "invalid", "mcp_host_hint": f"Check {name} (bare HTTPS origin)."}
    if not hosts:
        return {
            "mcp_host_status": "not_configured",
            "mcp_host_hint": f"Run with the service environment containing {_ORIGINS[0]} or {_ORIGINS[1]}.",
        }
    try:
        entries = json.loads(os.environ.get(_ALLOWED, "[]"))
        if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
            raise ValueError
        patterns = [_pattern(e) for e in entries]
    except ValueError:
        return {
            "mcp_host_status": "invalid",
            "mcp_host_hint": f"Set {_ALLOWED} to a JSON array of hostnames without schemes or paths.",
        }

    missing = sorted(h for h in hosts - _LOOPBACK if not any(fnmatchcase(h, p) for p in patterns))
    if missing:
        return {
            "mcp_host_status": "missing",
            "mcp_host_missing": missing,
            "mcp_host_hint": f"Forwarded Host may return HTTP 421. Add missing names to {_ALLOWED} in the service environment.",
        }
    return {"mcp_host_status": "matched"}
