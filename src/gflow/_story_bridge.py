"""Bounded PNG transfer and project-scoped storyboard controls. No path from Chrome."""
import base64
import hashlib
import os
import re
from socket import socket

from ._batch import Row
from ._mcp_pause import check_profile
from ._web_batch import _valid_id
from .exceptions import ValidationError

MAX_PNG = 12 * 1024 * 1024


def png_digest(data: bytes) -> str:
    if len(data) > MAX_PNG or not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        raise ValidationError("Expected a PNG up to 12 MiB.")
    return hashlib.sha256(data).hexdigest()


def envelope(task: Row, profile: str, project: str, token: str) -> Row:
    check_profile(profile, render=True)
    if task.get("project") != project or os.getenv("GFLOW_EXTENSION_GENERATE") != "1":
        raise ValidationError("Wrong project or disabled extension.")
    action = task.get("action")
    message: Row = dict(id=token, project=project, op="story", action=action)
    if action in ("upload", "lookup") and re.fullmatch("[a-f0-9]{64}", str(task.get("sha"))):
        message["sha"] = task["sha"]
    elif action in ("watch", "original") and _valid_id(task.get("media") or ""):
        message["media"] = task["media"]
    else:
        raise ValidationError("Invalid storyboard operation.")
    return message


def transfer(conn: socket, size: int, message: Row, send) -> None:
    if type(size) is not int or not 0 < size <= MAX_PNG:
        raise ValidationError("Invalid upload size.")
    buf = bytearray()
    while len(buf) < size:
        part = conn.recv(min(65536, size - len(buf)))
        if not part:
            raise ValidationError("Truncated upload.")
        buf.extend(part)
    if png_digest(bytes(buf)) != message["sha"]:
        raise ValidationError("Asset changed.")
    for i in range(0, size, 384 * 1024):
        send(dict(op="png", id=message["id"], project=message["project"], offset=i,
                  data=base64.b64encode(buf[i:i+384*1024]).decode("ascii")))
    message["size"] = size


def receipt(message: Row, reply: Row) -> Row:
    action = message["action"]
    state, media = reply.get("state"), reply.get("media")
    if not reply.get("error"):
        if action in ("upload", "lookup") and state == "found" and _valid_id(media or ""):
            return dict(state=state, media=media)
        if action in ("watch", "original") and media == message["media"]:
            if state in (("pending", "ready") if action == "watch" else ("requested",)):
                return dict(state=state)
    raise ValidationError("Unable to verify the asset or original in the active project.")
