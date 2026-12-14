"""Single-project, user-local Native Messaging host. Only ping and quote are allowed."""
from __future__ import annotations

import json
import os
import secrets
import select
import socket
import struct
import sys
import time
from pathlib import Path
from typing import Any

from ._batch_lock import exclusive
from ._mcp_pause import check_profile, risk_scope
from ._web_batch import _valid_id
from .exceptions import GFlowError, RiskChallengedError, ValidationError
from .paths import get_home_dir, validate_profile_name

HOST = "org.gflow.quote"
ORIGIN = "chrome-extension://kjgnipeofalchopoachhcfhhhliooaja/"
VERSION = "0.1.1"
LIMIT = 8192
Row = dict[str, Any]


def address() -> Path:
    return get_home_dir().resolve() / "quote.sock"


def validate(project: str, assets: list[str], duration: int | None) -> None:
    if not _valid_id(project) or not isinstance(assets, list) or len(assets) not in (1, 2):
        raise ValidationError("Use a project UUID and one or two existing image names.")
    if any(not isinstance(n, str) or not n.strip() or len(n) > 255 for n in assets) or len(set(assets)) != len(assets):
        raise ValidationError("Use distinct, nonempty image names.")
    if duration is not None and (type(duration) is not int or not 3 <= duration <= (10 if len(assets) == 2 else 15)):
        raise ValidationError("Invalid clip duration.")


def _native_read() -> Row:
    size, = struct.unpack("=I", sys.stdin.buffer.read(4))
    if not 0 < size <= LIMIT:
        raise ValueError
    data = json.loads(sys.stdin.buffer.read(size))
    if not isinstance(data, dict):
        raise ValueError
    return data


def _send(data: Row) -> None:
    raw = json.dumps(data, ensure_ascii=False).encode()
    if len(raw) > LIMIT:
        raise ValueError
    sys.stdout.buffer.write(struct.pack("=I", len(raw)) + raw)
    sys.stdout.buffer.flush()


def _line(conn: socket.socket) -> Row:
    with conn.makefile("rb") as f:
        data = f.readline(LIMIT + 1)
    if len(data) > LIMIT or not data.endswith(b"\n"):
        raise ValueError
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def request(profile: str, project: str | None = None, assets: list[str] | None = None,
            duration: int | None = None) -> Row:
    task: Row = dict(profile=profile, op="ping")
    if project is not None:
        validate(project, assets or [], duration)
        check_profile(profile)
        task.update(op="quote", project=project, assets=assets, duration=duration)
    try:
        with exclusive(address().with_name("quote-request")), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(26)
            conn.connect(str(address()))
            conn.sendall(json.dumps(task, ensure_ascii=False).encode() + b"\n")
            result = _line(conn)
    except (OSError, ValueError, AttributeError):
        raise ValidationError("No extension connection. Click the extension on the target Flow project.") from None
    if result.get("error") == "risk":
        raise RiskChallengedError("Flow reported unusual activity. Check profile status.")
    if result.get("error") or result.get("version") != VERSION:
        raise ValidationError("Extension refused the request. Check profile, project, settings and connection.")
    return result


def paused_reason(profile: str) -> str | None:
    """Local state only. Connecting must never resume a profile or contact Flow."""
    try:
        check_profile(profile)
    except GFlowError as exc:
        return exc.error_code
    return None


def _handle(task: Row, profile: str, project: str) -> Row:
    if task.get("profile") != profile:
        return {"error": "profile"}
    if task.get("op") == "ping":
        return dict(version=VERSION, connected=True, paused_reason=paused_reason(profile))
    if task.get("op") != "quote" or task.get("project") != project:
        return {"error": "project"}
    names, seconds = task.get("assets", []), task.get("duration")
    validate(project, names, seconds)
    with risk_scope(profile):
        token = secrets.token_hex(16)
        _send(dict(id=token, op="quote", project=project, assets=names, duration=seconds))
        if not select.select([sys.stdin], [], [], 22)[0]:
            raise TimeoutError
        reply = _native_read()
        if reply.get("id") != token:
            raise ValueError
        if reply.get("error") == "risk":
            raise RiskChallengedError("Flow reported unusual activity.")
        check_profile(profile)
        price = reply.get("credits")
        if reply.get("error") or type(price) is not int or price < 0:
            return {"error": "unverified"}
        return dict(version=VERSION, source="flow_web_extension", submitted=False,
                    model="Omni 1.2 Flash" if seconds else "Nano Banana 3", duration=seconds,
                    resolution="720p" if seconds else "2K", thinking=None if seconds else "medium",
                    count=1, aspect_ratio="9:16", input_count=len(names), asset_identity="thumbnail_only",
                    estimated_credits=price)


def _serve(server: socket.socket, profile: str, project: str) -> None:
    deadline = time.monotonic() + 900
    previous: object = object()

    def notify() -> None:
        nonlocal previous
        reason = paused_reason(profile)
        if reason != previous:
            _send(dict(ready=True, version=VERSION, paused_reason=reason))
            previous = reason

    while time.monotonic() < deadline:
        notify()
        ready = select.select([server, sys.stdin], [], [], 1)[0]
        if sys.stdin in ready:
            return
        if server not in ready or time.monotonic() >= deadline:
            continue
        with server.accept()[0] as conn:
            conn.settimeout(2)
            try:
                task = _line(conn)
                notify()
                response = _handle(task, profile, project)
            except RiskChallengedError:
                response = {"error": "risk"}
            except GFlowError:
                response = {"error": "blocked"}
            conn.sendall(json.dumps(response).encode() + b"\n")


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[2] != ORIGIN:
        return 1
    profile = validate_profile_name(sys.argv[1])
    hello = _native_read()
    project = hello.get("project", "")
    if not _valid_id(project) or hello.get("version") != VERSION:
        _send({"error": "version" if hello.get("version") != VERSION else "project"})
        return 1
    path = address()
    if path.parent.stat().st_mode & 0o077 or path.parent.stat().st_uid != os.getuid():
        _send({"error": "permissions"})
        return 1
    with exclusive(path), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        if path.is_socket():
            path.unlink()
        server.bind(str(path))
        try:
            path.chmod(0o600)
            server.listen(1)
            _serve(server, profile, project)
        finally:
            path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GFlowError:
        _send({"error": "busy"})
        sys.exit(1)
    except (OSError, ValueError, struct.error):
        sys.exit(1)
