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


def asset_name(sha: str) -> str:
    """Gallery name the extension gives an uploaded PNG."""
    return "gf-" + sha[:24] + ".png"


def envelope(task: Row, profile: str, project: str, token: str) -> Row:
    check_profile(profile, render=True)
    if task.get("project") != project or os.getenv("GFLOW_EXTENSION_GENERATE") != "1":
        raise ValidationError("Wrong project or disabled extension.")
    action = task.get("action")
    message: Row = dict(id=token, project=project, op="story", action=action)
    if action in ("billing-check", "results"):
        return message
    if action in ("billing-start", "billing-end", "billing-cancel") and re.fullmatch("[a-f0-9]{32}", str(task.get("nonce"))):
        return dict(message, nonce=task["nonce"])
    if action in ("references", "find", "editor-download"):
        return _editor_message(task, message)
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
    if action == "billing-check" and not reply.get("error") and state == "readable":
        return dict(state="readable", submitted=False)
    if action == "billing-cancel" and not reply.get("error") and state == "cleared":
        return dict(state="cleared")
    if action in ("billing-start", "billing-end"):
        return _billing_receipt(action, reply)
    if not reply.get("error"):
        if action == "results" and state == "listed":
            return dict(results=_results(reply.get("results")))
        if action in ("references", "find", "editor-download"):
            return _editor_receipt(message, reply)
        if action in ("upload", "lookup") and state == "found" and _valid_id(media or ""):
            return dict(state=state, media=media)
        if action in ("watch", "original") and media == message["media"]:
            if state in (("pending", "ready") if action == "watch" else ("requested",)):
                return dict(state=state)
    raise ValidationError("Unable to verify the asset or original in the active project.")


def _results(rows) -> list[Row]:
    flags = ("complete", "pending", "failed", "player", "download")
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValidationError("Unverified result list.")
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"title", "media", *flags}
                or not isinstance(row["title"], str) or len(row["title"]) > 100
                or any(type(row[k]) is not bool for k in flags)
                or not (row["media"] is None or _valid_id(row["media"]))):
            raise ValidationError("Unverified result list.")
    return rows


def _named_card(message: Row, title, prompt) -> Row:
    """One named card, checked in its editor against the full prompt. No tag needed."""
    if any(not isinstance(v, str) or not v.strip() for v in (title, prompt)):
        raise ValidationError("Name the card and its full prompt.")
    return dict(message, prompt=prompt, title=title)


def _picked(task: Row, message: Row) -> Row:
    """A media ID from the result list picks one of several cards with the same title."""
    if "card" not in task:
        return message
    if not _valid_id(task["card"]):
        raise ValidationError("Invalid card ID.")
    return dict(message, card=task["card"])


def _editor_message(task: Row, message: Row) -> Row:
    if message["action"] == "references":
        names = task.get("names")
        if isinstance(names, list) and names and all(isinstance(n, str) and n.strip() for n in names):
            return dict(message, names=names)
    if message["action"] == "find":
        prompt = task.get("prompt")
        if "title" in task:
            return _named_card(_picked(task, message), task["title"], prompt)
        if isinstance(prompt, str) and re.search(r"\n\[Shot ID: [0-9a-f]{32}\]\Z", prompt):
            if "media" in task:
                if not _valid_id(task["media"]):
                    raise ValidationError("Invalid verified media ID.")
                return dict(message, prompt=prompt, media=task["media"])
            return dict(message, prompt=prompt)
    if message["action"] == "editor-download":
        title = task.get("title")
        if isinstance(title, str) and title.strip() and _valid_id(task.get("editor", "")):
            return dict(_picked(task, message), editor=task["editor"], title=title, download=True)
    raise ValidationError("Invalid editor request.")


def _editor_receipt(message: Row, reply: Row) -> Row:
    action = message["action"]
    if action == "references":
        ids = reply.get("ids")
        if (isinstance(ids, list) and len(ids) == len(message["names"])
                and all(_valid_id(i) for i in ids) and len(set(ids)) == len(ids)):
            return dict(ids=ids)
    if action == "find" and reply.get("state") in ("pending", "not-found"):
        return dict(state=reply["state"])
    editor, title = reply.get("editor", ""), reply.get("title")
    if _valid_id(editor) and isinstance(title, str) and 0 < len(title) <= 255:
        if action == "find" and reply.get("state") == "found":
            return dict(state="found", editor=editor, title=title, media=reply.get("media"))
        if action == "editor-download" and reply.get("state") == "requested":
            if (editor, title) == (message["editor"], message["title"]):
                return dict(state="requested")
    raise ValidationError("Unverified editor response.")

def _billing_receipt(action: str, reply: Row) -> Row:
    if not reply.get("error"):
        if action == "billing-start" and reply.get("state") == "baseline":
            return dict(state="baseline")
        debit, second = reply.get("debit"), reply.get("second")
        if (action == "billing-end" and reply.get("state") == "matched" and type(debit) is int
                and 0 < debit < 2**53 and type(second) is int and second > 0 and second % 1000 == 0):
            return dict(state="matched", debit=debit, second=second)
    raise ValidationError("Cannot verify activity. Stop and reconcile.", retriable=False,
                          charged="maybe", next_action="reconcile")
