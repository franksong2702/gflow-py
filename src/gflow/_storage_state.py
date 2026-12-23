"""Load a saved Google session in the shape Chromium accepts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .exceptions import AuthError


def _load_playwright_storage_state(storage_state_path: Path) -> dict[str, Any]:
    """Load `storage_state.json` and sanitize cookie attributes for Chromium CDP `Storage.setCookies`."""
    try:
        raw = json.loads(storage_state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuthError("Unable to read the Google session file.") from exc

    cleaned_cookies: list[dict[str, Any]] = []
    for c in raw.get("cookies", []) if isinstance(raw, dict) else []:
        if not isinstance(c, dict) or not c.get("name") or c.get("value") is None:
            continue
        name = str(c["name"])
        same_site = c.get("sameSite")
        if same_site not in ("Strict", "Lax", "None"):
            same_site = "Lax"
        secure = bool(c.get("secure", False))
        if name.startswith(("__Secure-", "__Host-")) or same_site == "None":
            secure = True
        exp = c.get("expires", -1)
        exp_val = float(exp) if isinstance(exp, (int, float)) else -1.0
        domain = str(c.get("domain") or "")
        if not domain and c.get("url"):
            domain = urlsplit(str(c["url"])).hostname or ".google.com"
        domain = domain or ".google.com"
        path = str(c.get("path") or "/")

        if name.startswith("__Host-"):
            cleaned_cookies.append(
                {
                    "name": name,
                    "value": str(c["value"]),
                    "url": f"https://{domain.lstrip('.')}/",
                    "expires": exp_val,
                    "httpOnly": bool(c.get("httpOnly", True)),
                    "secure": True,
                    "sameSite": same_site,
                }
            )
        else:
            cleaned_cookies.append(
                {
                    "name": name,
                    "value": str(c["value"]),
                    "domain": domain,
                    "path": path,
                    "expires": exp_val,
                    "httpOnly": bool(c.get("httpOnly", False)),
                    "secure": secure,
                    "sameSite": same_site,
                }
            )

    origins = raw.get("origins", []) if isinstance(raw, dict) else []
    return {"cookies": cleaned_cookies, "origins": origins if isinstance(origins, list) else []}
