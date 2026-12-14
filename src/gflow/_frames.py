"""Match only the requested RPC in a batchexecute response."""

import json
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
