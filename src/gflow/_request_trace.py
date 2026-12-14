"""Best-effort local RPC diagnostics. Never persist caller-supplied strings."""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal
from uuid import uuid4

from ._proto import rpc_ids
from ._stats import _submit
from .exceptions import EXIT_CODES, GFlowError

_OPERATIONS = {
    value: name.removeprefix("RPC_").lower()
    for name, value in vars(rpc_ids).items() if name.startswith("RPC_")
}


class RequestTrace:
    """One logical call, including any auth recovery and second dispatch."""

    def __init__(self, profile: str | None, transport: Literal["browser", "httpx"]):
        self.profile = profile
        self.transport = transport
        self.group = uuid4().hex
        self.operation = "other"
        self.attempt = 0
        self.status: int | None = None

    def _record(self, phase: str, exc: BaseException | None = None) -> None:
        if not self.profile:
            return
        error = exc.error_code if isinstance(exc, GFlowError) else None
        code = exc.details.get("public_error_code") if isinstance(exc, GFlowError) else None
        row = (time.time(), self.group, self.transport, self.operation, self.attempt, phase,
               self.status if type(self.status) is int and 100 <= self.status <= 599 else None,
               error if error in EXIT_CODES else None,
               code if type(code) is int and 0 <= code <= 999 else None)
        def write(db: sqlite3.Connection) -> None:
            db.execute("INSERT INTO rpc_trace VALUES(?,?,?,?,?,?,?,?,?)", row)

        _submit(self.profile, write, wait=0.005)

    @contextmanager
    def dispatch(self, rpc_id: str) -> Iterator[None]:
        self.operation = _OPERATIONS.get(rpc_id, "other")
        self.attempt += 1
        self.status = None
        self._record("dispatch")
        try:
            yield
        except BaseException as exc:
            self._record("error", exc)
            raise
        else:
            self._record("ok")

    def recovering(self) -> None:
        self._record("recover")
