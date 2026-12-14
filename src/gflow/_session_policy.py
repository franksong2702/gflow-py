"""Independent opt-ins for session traffic. No credentials or URLs in events."""
import os

import httpx

from ._stats import event
from ._mcp_pause import check_profile


def keepalive_enabled() -> bool:
    return os.getenv("GFLOW_KEEPALIVE", "0").strip() == "1"


def auto_recover_enabled() -> bool:
    return (os.getenv("GFLOW_AUTO_RECOVER", "0").strip() == "1"
            and os.getenv("GFLOW_DISABLE_AUTO_RENEW") != "1")


def request_hook(profile: str | None, operation: str):
    async def record(_request: httpx.Request) -> None:
        if profile:
            check_profile(profile)
        event(profile, f"request_httpx_{operation}")

    return record
