"""Match only the requested RPC in a batchexecute response."""

import json
import re
from collections.abc import Iterator
from typing import Any


def frames(rpc_id: str, body: str) -> Iterator[list[Any]]:
    text = body.lstrip().removeprefix(")]}'").lstrip()
    for line in text.splitlines():
        if not line.lstrip().startswith("["):
            continue
        try:
            envelope = json.loads(line)
        except (ValueError, RecursionError):
            continue
        for frame in envelope:
            if isinstance(frame, list) and len(frame) >= 3 and frame[:2] == ["wrb.fr", rpc_id]:
                yield frame


_RISK_CODES = {"UNUSUAL_ACTIVITY": 49, "UNUSUAL_ACTIVITY_TOO_MUCH_TRAFFIC": 50, "USER_BANNED": 76}
_RISK_NAME = re.compile(rf"(?<![\w-])(?:PUBLIC_ERROR_)?({'|'.join(_RISK_CODES)})(?![\w-])", re.IGNORECASE)


def named_risk(detail: Any) -> int | None:
    """Public risk code whose exact name is in the status message. Unknown detail types are not evidence."""
    message = detail[1] if isinstance(detail, list) and len(detail) > 1 else None
    found = _RISK_NAME.search(message) if isinstance(message, str) else None
    return _RISK_CODES[found[1].upper()] if found else None
