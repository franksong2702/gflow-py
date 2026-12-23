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


_RISK_NAME = re.compile(r"(?<![\w-])(PUBLIC_ERROR_)?(UNUSUAL_ACTIVITY(_TOO_MUCH_TRAFFIC)?|USER_BANNED)(?![\w-])", re.IGNORECASE)


def names_risk(detail: list) -> bool:
    """A status message that carries the exact name. Unknown detail types are not evidence."""
    message = detail[1] if len(detail) > 1 else None
    return isinstance(message, str) and bool(_RISK_NAME.search(message))
