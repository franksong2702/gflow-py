"""Single-project, user-local Native Messaging host. Generation requires an opt-in launcher."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import json
import os
import re
import secrets
import select
import socket
import struct
import sys
import time
from pathlib import Path
from typing import Any

from . import _extension_stats as seen, _pacing, _stats, _story_bridge as story
from ._batch_lock import exclusive
from ._extension_generation import Shot, uncertain, validate_shot
from ._extension_stats import STAGES
from ._mcp_pause import check_profile, persist_risk, risk_scope
from ._web_batch import _valid_id
from ._write_history import CLICK_IMAGE, CLICK_VIDEO, UPLOAD
from .exceptions import GFlowError, RiskChallengedError, ValidationError
from .paths import get_home_dir, validate_profile_name

HOST = "org.gflow.quote"
ORIGIN = "chrome-extension://kjgnipeofalchopoachhcfhhhliooaja/"
VERSION = "0.2.5"
QUOTE_TIMEOUT = 26
# One native host per document connection. Keep only its latest usable quote.
# Neither filenames nor media IDs are persisted or returned to the CLI.
_QUOTE: dict[str, Any] = {}
QUOTE_TTL = 300
# These only read the page, so they may wait for another command's request to end.
# One request holds the lock for at most about 30 s. Everything else fails at once.
READ_ONLY = ("results", "watch", "find")
BUSY_WAIT = 35.0
BUSY_MESSAGE = "Another local gflow command is using the Flow page. This request was not sent. Wait, then try again."
LIMIT = 8192
REPLY_LIMIT = 65536  # A full result list. Requests stay small.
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


def _exact(size: int) -> bytes:
    # Do not prefetch a second frame past select().
    data = bytearray()
    while len(data) < size:
        chunk = os.read(sys.stdin.fileno(), size - len(data))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return bytes(data)


def _native_read() -> Row:
    size, = struct.unpack("=I", _exact(4))
    if not 0 < size <= REPLY_LIMIT:
        raise ValueError
    data = json.loads(_exact(size))
    if not isinstance(data, dict):
        raise ValueError
    return data


def _send(data: Row) -> None:
    raw = json.dumps(data, ensure_ascii=False).encode()
    if len(raw) > (600000 if data.get("op") == "png" else LIMIT):
        raise ValueError
    sys.stdout.buffer.write(struct.pack("=I", len(raw)) + raw)
    sys.stdout.buffer.flush()


def _line(conn: socket.socket, limit: int = LIMIT) -> Row:
    with conn.makefile("rb") as f:
        data = f.readline(limit + 1)
    if len(data) > limit or not data.endswith(b"\n"):
        raise ValueError
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def request(profile: str, project: str | None = None, assets: list[str] | None = None,
            duration: int | None = None, *, expected_project: str | None = None,
            inspect: bool = False, story_ids: list[str] | None = None) -> Row:
    task: Row = dict(profile=profile, op="ping")
    if inspect:
        if project is not None or expected_project is not None or assets or duration is not None:
            raise ValidationError("Inspection takes no generation parameters.")
        check_profile(profile)
        task["op"] = "inspect"
    if expected_project is not None:
        if project is not None or not _valid_id(expected_project):
            raise ValidationError("Specify a valid project for the local connection check.")
        task["expected_project"] = expected_project
    if project is not None:
        validate(project, assets or [], duration)
        check_profile(profile)
        task.update(op="quote", project=project, assets=assets, duration=duration)
        if story_ids is not None:
            task["story_ids"] = story_ids
    return _request(task)


def generate(profile: str, project: str, **kwargs: Any) -> Row:
    task: Row = dict(profile=profile, project=project, op="generate", interval=_pacing.resolve_interval(), **kwargs)
    check_profile(profile, render=True)
    validate(project, task["assets"], task.get("duration"))
    validate_shot(task)
    return _request(task)


def control(profile: str, project: str, action: str, *, data: bytes = b"", **kwargs: Any) -> Row:
    return _request(dict(profile=profile, project=project, op="story", action=action,
                         size=len(data), **kwargs), data)


def _request(task: Row, payload: bytes = b"") -> Row:
    render = task["op"] == "generate"
    if not _stats.enabled():
        task["stats"] = False  # Chrome starts the host without the caller's GFLOW_STATS.
    data = json.dumps(task, ensure_ascii=False).encode() + b"\n"
    if len(data) > LIMIT:
        raise ValidationError("Extension request too large.")
    sent = False
    wait = BUSY_WAIT if task["op"] == "story" and task.get("action") in READ_ONLY else 0.0
    lock = exclusive(address().with_name("quote-request"), message=BUSY_MESSAGE, wait=wait)
    try:
        with lock, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(30)
            conn.connect(str(address()))
            sent = True
            conn.sendall(data)
            if payload:
                if conn.recv(1) != b"+":
                    raise ValueError
                conn.sendall(payload)
            result = _line(conn, REPLY_LIMIT)
    except (OSError, ValueError, AttributeError):
        if render and sent:
            raise uncertain() from None
        raise ValidationError("No extension connection. Click the extension on the target Flow project.") from None
    return _generation_response(result) if render else _checked_response(result)


def _generation_response(result: Row) -> Row:
    if result.get("error") == "risk":
        raise RiskChallengedError("Generation paused. Check the saved shot.", charged="maybe", next_action="reconcile")
    if result.get("error") == "pacing":
        raise _pacing.too_soon(int(result["wait"]))
    if result.get("error") == "not_submitted":
        stage = result.get("step")
        raise ValidationError("No permit granted. Check the draft and " +
                              (stage if stage in STAGES else "generation settings") + ".")
    if result.get("error") == "disabled":
        raise ValidationError("This host has not opted into generation.")
    if result.get("error") == "rejected":
        raise ValidationError("Generation refused. Check the key, project guard, budget and pause state.")
    if (result.get("error") or result.get("version") != VERSION):
        raise uncertain()
    return _checked_response(result)


def _checked_response(result: Row) -> Row:
    if result.get("error") == "risk":
        raise RiskChallengedError("Flow reported unusual activity. Check profile status.")
    if result.get("error"):
        if result.get("stage") == "upload_wait":
            raise ValidationError("No gallery tile was confirmed. The image may already be with Flow. "
                                  "Inspect the gallery before uploading it again.", details={"stage": "upload_wait"})
        if result.get("stage") in STAGES:
            raise ValidationError(f"Page verification stopped at {result['stage']}. No generation requested.",
                                  details={"stage": result["stage"]})
        messages = {
            "timeout": "Flow page timed out. Inspect the draft before requesting another quote.",
            "profile": "Wrong extension profile. Use the profile registered at installation.",
            "project": "The connected Flow project does not match the requested project.",
            "unverified": "Could not verify the page response. Inspect the draft and settings.",
            "finishing": "Previous page action still finishing. Inspect the draft before continuing.",
            "inactive": "Bring the connected Flow project tab to the front, then try again.",
            "slider": "Could not verify the duration. Set it manually in Flow.",
            "blocked": "Stopped by the local pause state. Check extension doctor.",
            "refused": "The local host refused this request. Check the project, the input and whether "
                       "generation is enabled. This is not a pause.",
        }
        raise ValidationError(messages.get(result["error"], "Invalid local quote request."))
    if result.get("version") != VERSION:
        raise ValidationError("Extension refused the request. Check profile, project, settings and connection.")
    return result


def paused_reason(profile: str) -> str | None:
    """Local state only. Connecting must never resume a profile or contact Flow."""
    try:
        check_profile(profile)
    except GFlowError as exc:
        return exc.error_code
    return None


def _observe_reply(profile: str, reply: Row, token: str, shot: Shot | None) -> None:
    try:
        if shot and reply.get("id") == token:
            if reply.get("clicked") is True:
                shot.note_click()
                _note(shot, seen.REPORTED)
            elif reply.get("stopped_before_click") is True:
                shot.note_click(stopped=True)
                _note(shot, seen.STOPPED)
    finally:
        # Even a stale challenge or a failed checkpoint must stop the profile.
        if reply.get("error") == "risk":
            seen.page_risk(profile, reply.get("stage"))
            raise RiskChallengedError("Flow reported unusual activity.")


def _note(shot: Shot, kind: str) -> None:
    """The page reports a click twice. Record how each permitted click ended once."""
    if shot.reserved and not shot.noted:
        shot.noted = True
        _stats.event(shot.store.profile, kind)


def _read_reply(profile: str, token: str, shot: Shot | None = None, *, alive: Callable[[], bool] = lambda: False) -> Row:
    reply = _native_read()
    _observe_reply(profile, reply, token, shot)
    reply_id = reply.get("id")
    if not isinstance(reply_id, str) or not re.fullmatch(r"[0-9a-f]{32}", reply_id):
        return {"error": "unverified"}
    if reply_id != token:
        # Discard stale checks and results without extending the current deadline.
        return {}
    check_profile(profile, render=shot is not None)
    if reply.get("op") == "commit":
        if not shot:
            return {"error": "unverified"}
        shot.reserve(reply.get("credits"))
        if not alive() or time.monotonic() >= shot.quote_deadline:
            raise uncertain()
        shot.granted = True
        _send(dict(op="commit_permit", id=token))
        _stats.event(profile, CLICK_VIDEO if shot.video else CLICK_IMAGE)
        return {}
    if reply.get("op") == "dispatched" and shot and shot.granted:
        return {}
    if reply.get("op") == "check":
        _send(dict(op="permit", id=token))
        return {}
    return reply


def _wait_reply(conn: socket.socket, profile: str, token: str, notify: Callable[[], None],
                shot: Shot | None = None) -> Row:
    deadline = time.monotonic() + QUOTE_TIMEOUT
    finished = False
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            ready = select.select([sys.stdin, conn], [], [], min(remaining, 0.2))[0]
            notify()
            check_profile(profile, render=shot is not None)
            if conn in ready:
                return {"error": "client_closed"}
            if sys.stdin in ready:
                reply = _read_reply(profile, token, shot, alive=lambda: time.monotonic() < deadline and not select.select([conn], [], [], 0)[0])
                if reply:
                    finished = reply.get("id") == token
                    return reply
        return {"error": "timeout"}
    finally:
        # Revoke the document's next action even when the caller disappears.
        if not finished:
            # A broken Chrome pipe must not mask an incoming risk challenge.
            with suppress(OSError):
                _send(dict(op="cancel", id=token))


def _inventory(reply: Row, project: str) -> Row:
    names = reply.get("names")
    if (reply.get("error") or not isinstance(names, list) or len(names) > 16
            or any(not isinstance(n, str) or not n.strip() or len(n) > 100 or not n.isprintable() for n in names)
            or len(names) != len(set(names))):
        return {"error": "unverified"}
    return dict(version=VERSION, project=project, assets=names, submitted=False, source="flow_web_extension")


def _refusal(exc: Exception, reserved: bool) -> Row:
    if isinstance(exc, GFlowError) and exc.details.get("cause") == "PACING":
        return {"error": "pacing", "wait": exc.details["wait_seconds"]}
    return {"error": "uncertain" if reserved else "rejected"}


def _generate(task: Row, profile: str, project: str, conn: socket.socket, notify: Callable[[], None]) -> Row:
    if os.getenv("GFLOW_EXTENSION_GENERATE") != "1":
        return {"error": "disabled"}
    if task.get("project") != project:
        return {"error": "rejected"}
    validate(project, task.get("assets", []), task.get("duration"))
    shot = Shot(profile, task)

    def exchange() -> Row:
        # Replaying an existing key never enters exchange or consumes a new quote.
        if (not _QUOTE or task.get("quote_id") != _QUOTE["id"]
                or time.monotonic() >= _QUOTE["expires"]
                or (profile, project, task["assets"], task.get("duration"), shot.cost) != _QUOTE["params"]):
            return {"stage": "quote_id"}
        ids = _QUOTE["media"]
        if "story_ids" in task and task["story_ids"] != ids:
            return {"stage": "attachments"}
        # Checked again with the permit. Refusing here keeps the quote and the page untouched.
        _pacing.require_slot(shot.gap, take=False)
        shot.quote_deadline = _QUOTE["expires"]
        _QUOTE.clear()
        token = secrets.token_hex(16)
        message: Row = dict(id=token, op="generate", project=project, assets=task["assets"], expectedIds=ids,
                            kind="video" if shot.video else "image", prompt=task["prompt"], credits=shot.cost)
        if "story_ids" in task:
            message["track"] = True
        if shot.video:
            message["duration"] = task["duration"]
        _send(message)
        return _wait_reply(conn, profile, token, notify, shot)
    try:
        return dict(shot.run(exchange), version=VERSION)
    except RiskChallengedError:
        raise
    except (GFlowError, OSError, ValueError) as exc:
        return _refusal(exc, shot.reserved)
    finally:
        _note(shot, seen.UNCERTAIN)


def _bind_quote(profile: str, project: str, names: list[str], seconds: int | None, price: int, ids: Any) -> Row:
    if (not isinstance(ids, list) or len(ids) != len(names)
            or not all(_valid_id(i) for i in ids) or len(set(ids)) != len(ids)):
        return {}
    quote_id = secrets.token_hex(16)
    _QUOTE.update(id=quote_id, params=(profile, project, names, seconds, price),
                  media=ids, expires=time.monotonic() + QUOTE_TTL)
    return dict(quote_id=quote_id, valid_for_seconds=QUOTE_TTL)


def _page_error(reply: Row) -> Row:
    """Pass on known reasons only. Page text never reaches the CLI."""
    if reply["error"] in ("timeout", "client_closed", "slider", "blocked", "finishing", "inactive"):
        return {"error": reply["error"]}
    return {"error": "unverified", **({"stage": reply["stage"]} if reply.get("stage") in STAGES else {})}


_RECORDED = {"upload": UPLOAD, "original": seen.ORIGINAL, "editor-download": seen.ORIGINAL}


def _story(task: Row, profile: str, project: str, conn: socket.socket, notify) -> Row:
    with risk_scope(profile):
        token = secrets.token_hex(16)
        message = story.envelope(task, profile, project, token)
        if message["action"] == "upload":
            try:
                conn.sendall(b"+")
                story.transfer(conn, task.get("size", 0), message, _send)
            except OSError:
                return {"error": "client_closed"}
        _send(message)
        if message["action"] in _RECORDED:
            _stats.event(profile, _RECORDED[message["action"]])
        reply = _wait_reply(conn, profile, token, notify)
        if reply.get("error"):
            return _page_error(reply)
        return dict(version=VERSION, **story.receipt(message, reply))


def _handle(task: Row, profile: str, project: str, conn: socket.socket, notify: Callable[[], None]) -> Row:
    if task.get("profile") != profile:
        return {"error": "profile"}
    if task.get("op") == "story":
        return _story(task, profile, project, conn, notify)
    if task.get("op") == "generate":
        return _generate(task, profile, project, conn, notify)
    if task.get("op") == "ping":
        expected = task.get("expected_project")
        return dict(version=VERSION, connected=True, paused_reason=paused_reason(profile),
                    project_matches=None if expected is None else expected == project)
    if task.get("op") == "inspect":
        with risk_scope(profile):
            token = secrets.token_hex(16)
            _send(dict(id=token, op="inspect", project=project))
            return _inventory(_wait_reply(conn, profile, token, notify), project)
    if task.get("op") != "quote" or task.get("project") != project:
        return {"error": "project"}
    return _quote(task, profile, project, conn, notify)


def _quote(task: Row, profile: str, project: str, conn: socket.socket, notify) -> Row:
    names, seconds = task.get("assets", []), task.get("duration")
    validate(project, names, seconds)
    _QUOTE.clear()
    with risk_scope(profile):
        token = secrets.token_hex(16)
        message: Row = dict(id=token, op="quote", project=project, assets=names,
                            kind="image" if seconds is None else "video")
        if seconds is not None:
            message["duration"] = seconds
        _send(message)
        _stats.event(profile, seen.QUOTE)
        reply = _wait_reply(conn, profile, token, notify)
        if reply.get("error"):
            return _page_error(reply)
        price = reply.get("credits")
        if type(price) is not int or price < 0:
            return {"error": "unverified"}
        if "story_ids" in task and task["story_ids"] != reply.get("mediaIds"):
            return {"error": "unverified", "stage": "attachments"}
        binding = _bind_quote(profile, project, names, seconds, price, reply.get("mediaIds"))
        return dict(version=VERSION, source="flow_web_extension", submitted=False, **binding,
                    model="Omni 1.2 Flash" if seconds else "Nano Banana 3", duration=seconds,
                    resolution="720p" if seconds else "2K", thinking=None if seconds else "medium",
                    count=1, aspect_ratio="9:16", input_count=len(names), asset_identity="gallery_id" if binding else "thumbnail_only",
                    estimated_credits=price)


def _client(conn: socket.socket, profile: str, project: str, notify: Callable[[], None]) -> None:
    conn.settimeout(2)
    try:
        task = _line(conn)
    except (OSError, ValueError, RecursionError):
        return
    try:
        with _stats.muted(task.get("stats") is False):
            notify()
            response = _handle(task, profile, project, conn, notify)
    except RiskChallengedError:
        response = {"error": "risk"}
    except GFlowError as exc:
        reason = "refused" if isinstance(exc, ValidationError) else "blocked"
        response = {"error": "rejected" if task.get("op") == "generate" else reason}
    with suppress(OSError):
        conn.sendall(json.dumps(response, ensure_ascii=False).encode() + b"\n")


def _serve(server: socket.socket, profile: str, project: str) -> None:
    _QUOTE.clear()
    previous: object = object()

    def notify() -> None:
        nonlocal previous
        reason = paused_reason(profile)
        if reason != previous:
            # The installed worker displays this field verbatim. Keep machine codes
            # in the local CLI only. A persisted stop is not a live provider signal.
            label = None
            if reason:
                label = ("本地保护已开启，未查询 Google 状态" if reason == RiskChallengedError.error_code
                         else "无法核实本地暂停状态")
            _send(dict(ready=True, version=VERSION, paused_reason=label, **({"generation": True} if os.getenv("GFLOW_EXTENSION_GENERATE") == "1" else {})))
            previous = reason

    # Chrome owns the port lifetime. Expire the quote without dropping the connection.
    while True:
        if _QUOTE and time.monotonic() >= _QUOTE["expires"]:
            _QUOTE.clear()
        notify()
        ready = select.select([server, sys.stdin], [], [], 1)[0]
        if sys.stdin in ready:
            try:
                late = _native_read()
            except EOFError:
                return
            if late.get("error") == "risk":
                _stats.event(profile, seen.RISK_HOST)
                persist_risk(profile, RiskChallengedError("Flow reported unusual activity."))
            continue
        if server not in ready:
            continue
        with server.accept()[0] as conn:
            _client(conn, profile, project, notify)


def _bound(profile: str, project: str) -> bool:
    """Without a toolbar click, only the project bound with gflow web bind may connect."""
    target = get_home_dir().resolve() / "web-target.json"
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return (not target.is_symlink() and data["profile"] == profile and data["project"] == project
                and data["home"] == str(target.parent))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[2] != ORIGIN:
        return 1
    try:
        profile = validate_profile_name(sys.argv[1])
    except ValidationError:
        _send({"error": "profile"})
        return 1
    hello = _native_read()
    project = hello.get("project", "")
    if not _valid_id(project) or hello.get("version") != VERSION:
        _send({"error": "version" if hello.get("version") != VERSION else "project"})
        return 1
    if hello.get("risk") is True:
        persist_risk(profile, RiskChallengedError("Flow reported unusual activity."))
        _stats.event(profile, seen.RISK_WORKER, wait=1.0)  # this process exits right away
        return 0
    if hello.get("auto") and not _bound(profile, project):
        _send({"error": "project"})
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
            # macOS keeps an abandoned peer queued until accept. Leave room
            # for its successor. _serve still processes one client at a time.
            server.listen(2)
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
    except (OSError, EOFError, ValueError, struct.error):
        sys.exit(1)
    finally:
        # Chrome ends the host when the page disconnects. Keep the last local events.
        _stats.flush()
