"""Versioned, project-bound production. The ledger is independent of legacy storyboards."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from . import _extension_host as bridge
from ._batch import BatchStore, Row, digest
from ._batch_lock import exclusive
from ._extension_generation import validate_shot
from ._mcp_pause import PauseStore, check_profile, pause_state
from ._story_export import assemble
from ._storyboard import file_hash, require
from ._web_batch import _owner, check_new_batch
from .paths import _atomic_write_json

SCHEMA = "gflow.production/1"


def _id(value: str) -> None:
    require(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value), "Invalid production or step key.")


def _validate_step(project: str, step: Row, video: bool, frames: set[str]) -> None:
    _id(step["id"])
    require(step["review"] in ("agent", "producer"))
    if video:
        require(set(step) == {"id", "frames", "seconds", "prompt", "review"})
        require(type(step["seconds"]) is int and set(step["frames"]) <= frames)
        names = step["frames"]
    else:
        require(set(step) == {"id", "references", "prompt", "review"})
        names = step["references"]
    bridge.validate(project, names, step.get("seconds"))
    _prompt(step["id"], step["prompt"], names)


def _prompt(key: str, prompt: str, names: list[str]) -> None:
    require(isinstance(prompt, str) and bool(prompt.strip()) and "[Shot ID:" not in prompt)
    validate_shot(
        dict(
            key=key,
            assets=names,
            credits=0,
            cap=0,
            confirm=True,
            prompt=prompt + "\n[Shot ID: " + "0" * 32 + "]",
        )
    )


def read_plan(path: Path, project: str) -> Row:
    plan = json.loads(path.read_text(encoding="utf-8"))
    require(set(plan) == {"schema", "project_id", "frames", "shots"} and plan["schema"] == SCHEMA)
    require(plan["project_id"] == project, "Wrong bound project.")
    ids: set[str] = set()
    frames: set[str] = set()
    for group in ("frames", "shots"):
        require(isinstance(plan[group], list) and plan[group])
        for step in plan[group]:
            _validate_step(project, step, group == "shots", frames)
            require(step["id"] not in ids, "Duplicate step.")
            ids.add(step["id"])
        if group == "frames":
            frames = ids.copy()
    require(frames == {f for v in plan["shots"] for f in v["frames"]}, "Unused frame.")
    return plan


class Production:
    def __init__(self, profile: str, project: str, plan: Path, key: str):
        _id(key)
        self.plan = read_plan(plan, project)
        self.profile, self.project = profile, project
        self.store = BatchStore(profile, project, key, source="cli")
        self.identity = digest([SCHEMA, profile, project, key])
        self.path = self.store.path.parent / (self.identity + ".production")
        self.root = plan.parent / ("production-" + self.identity[:16])
        self.frames = [f["id"] for f in self.plan["frames"]]
        self.shots = [v["id"] for v in self.plan["shots"]]
        self.steps = {s["id"]: s for s in self.plan["frames"] + self.plan["shots"]}
        self.data: Row = dict(
            plan=digest([str(plan), self.plan]),
            revision=0,
            selected={},
            attempts=[],
            prompts={},
            inputs={},
            initial={},
            quotes=[],
            approvals=[],
            decisions=[],
            current=None,
        )

    def load(self) -> None:
        if os.path.lexists(self.path):
            saved = json.loads(self.path.read_text())
            require(saved["checksum"] == digest([self.identity, saved["data"]]), "Damaged production.")
            require(saved["data"]["plan"] == self.data["plan"], "Plan changed. Use a versioned retake.")
            self.data = saved["data"]
        require(not self.root.is_symlink())
        for row in self.data["attempts"]:
            if row.get("sha256"):
                require(file_hash(Path(row["path"])) == row["sha256"], "Restore the archived original.")

    def save(self) -> None:
        self.data["revision"] += 1
        payload = dict(data=self.data, checksum=digest([self.identity, self.data]))
        _atomic_write_json(self.path, payload, durable=True)

    def pending(self) -> list[str]:
        for group in (self.frames, self.shots):
            todo = [k for k in group if k not in self.data["selected"]]
            if todo:
                return todo
        return []

    def chosen(self, key: str) -> Row:
        return self.data["attempts"][self.data["selected"][key]]

    def latest(self) -> Row:
        require(self.data["attempts"], "No takes yet.")
        return self.data["attempts"][-1]

    def spent(self) -> int:
        return sum(a["price"] for a in self.data["attempts"] if a["state"] != "not_submitted")

    def status(self) -> Row:
        d = self.data
        todo = self.pending()
        state = "quote" if todo else "ready_to_export"
        if d.get("offer"):
            state = "ready" if d.get("approved") == d["offer"]["approval"] else "await_approval"
        if d["current"]:
            state = self.latest()["state"]
        paused, _ = pause_state(PauseStore(self.profile))
        pending = bool(_owner(self.store))
        if paused or (pending and state != "archive"):
            state = "stop"
        from ._production_io import stopped_receipt

        recovery = stopped_receipt(self) if d["current"] and self.latest()["state"] == "stop" else None
        offer = None
        if state in ("ready", "await_approval"):
            offer = dict(
                d["offer"],
                remaining=d["offer"]["total"] - self.spent(),
                items=[i for i in d["offer"]["items"] if i["id"] in todo],
            )
        return dict(
            schema=SCHEMA,
            recovery=recovery,
            paused=paused,
            project_pending=pending,
            revision=d["revision"],
            state=state,
            next_step=todo[0] if todo else None,
            selected={k: self.chosen(k)["version"] for k in d["selected"]},
            offer=offer,
            approvals=d["approvals"],
            ceiling=d.get("ceiling"),
            initial_prices=d["initial"],
            initial_total=sum(d["initial"].values()) if len(d["initial"]) == len(self.steps) else None,
            committed=self.spent(),
            matched=sum(a["price"] for a in d["attempts"] if a.get("settled")),
            retake_committed=sum(
                a["price"] for a in d["attempts"] if a["version"] > 1 and a["state"] != "not_submitted"
            ),
            attempts=[
                dict(
                    {k: v for k, v in a.items() if k not in ("task", "nonce", "media", "spec")},
                    tracking_tag=a["spec"]["tag"],
                )
                for a in d["attempts"]
            ],
            decisions=d["decisions"],
            submitted=False,
            retry=False,
        )

    def select(self, key: str, take: int, reviewer: str, note: str) -> None:
        require(key in self.frames and reviewer == "producer" and note and note.strip())
        require(not self.data["current"], "Resolve the current take first.")
        options = [
            (i, a)
            for i, a in enumerate(self.data["attempts"])
            if a["id"] == key and a["version"] == take and a["state"] == "rejected"
        ]
        require(len(options) == 1 and options[0][1]["settled"])
        i, row = options[0]
        if key in self.data["selected"]:
            self.chosen(key)["state"] = "rejected"
        self.invalidate(key, None)
        self.data["selected"][key] = i
        row["state"] = "approved"
        self.data["decisions"].append(
            dict(step=key, version=take, reviewer=reviewer, decision="selected", note=note)
        )
        self.save()

    def quote(self, args: Row) -> None:
        from ._production_io import prepare

        require(not self.data["current"] and self.pending(), "Finish review or reconcile first.")
        require(args.get("tag_prompts") is True, "Approve tracking tags first.")
        require(
            self.pending()[0] in self.frames or args.get("allow_upload") is True,
            "Approve frame uploads first.",
        )
        self.data.pop("approved", None)
        self.data.pop("offer", None)
        self.save()
        entries = [prepare(self, k) for k in self.pending()]
        for entry in entries:
            self.data["initial"].setdefault(entry["id"], entry["price"])
        required = sum(e["price"] for e in entries)
        approval = digest([self.identity, self.data["plan"], self.data["revision"], entries, self.spent()])
        offer = dict(
            approval=approval,
            remaining=required,
            total=self.spent() + required,
            items=[
                dict(
                    id=e["id"],
                    version=e["version"],
                    price=e["price"],
                    seconds=e["seconds"],
                    review=e["review"],
                    prompt_sha256=hashlib.sha256(e["spec"]["prompt"].encode()).hexdigest(),
                    frame_versions={
                        k: self.chosen(k)["version"] for k in self.steps[e["id"]].get("frames", [])
                    },
                )
                for e in entries
            ],
        )
        self.data.update(offer=offer, prepared=entries)
        self.data["quotes"].append(offer)
        self.save()

    def authorize(self, args: Row) -> None:
        d = self.data
        offer = d.get("offer") or {}
        require(not d["current"] and offer and not d.get("approved"), "A fresh offer is required.")
        require(
            args.get("reviewer") == "producer" and (args.get("note") or "").strip(),
            "Record explicit producer approval and a decision reference.",
        )
        require(
            args["approval"] == offer["approval"]
            and type(args["cap"]) is int
            and args["cap"] == offer["total"],
            "Confirm this exact cumulative ceiling.",
        )
        d["approvals"].append(
            dict(
                digest=offer["approval"],
                previous=d.get("ceiling"),
                ceiling=args["cap"],
                reviewer="producer",
                note=args["note"],
            )
        )
        d.update(approved=offer["approval"], ceiling=args["cap"])
        self.save()

    def run(self, approval: str, cap: int, step: str) -> None:
        from ._production_io import dispatch

        d = self.data
        offer = d.get("offer") or {}
        require(not d["current"] and offer and approval == offer["approval"], "Review a current offer.")
        require(type(cap) is int and cap == offer["total"], "Confirm the exact cumulative ceiling.")
        require(d.get("approved") == approval and d.get("ceiling") == cap, "Producer approval required.")
        require(self.pending()[0] == step == d["prepared"][0]["id"], "Wrong next step.")
        entry = d["prepared"][0]
        require(self.spent() + entry["price"] <= cap)
        dispatch(self, entry, approval, cap)

    def decide(self, step: str, reviewer: str, accept: bool, note: str, prompt: str | None) -> None:
        d = self.data
        require(reviewer in ("agent", "producer") and note and note.strip(), "Record a review decision.")
        require(
            reviewer == "producer" or self.steps[step]["review"] == "agent", "Producer decision required."
        )
        if d["current"]:
            row = self.latest()
            require(row["id"] == step and row["state"] == "review" and row["settled"])
        else:
            require(not accept and step in d["selected"] and reviewer == "producer")
            row = self.chosen(step)
        if accept:
            require(prompt is None)
            d["selected"][step] = len(d["attempts"]) - 1
            row["state"] = "approved"
        else:
            self.invalidate(step, prompt)
            row["state"] = "rejected"
        d["decisions"].append(
            dict(step=step, version=row["version"], reviewer=reviewer, decision=row["state"], note=note)
        )
        d["current"] = None
        self.save()

    def invalidate(self, step: str, prompt: str | None) -> None:
        d = self.data
        if prompt is not None:
            _prompt(step, prompt, [])
            d["prompts"][step] = prompt
        for k in self.shots:
            if step in self.steps[k]["frames"] and k in d["selected"]:
                self.chosen(k)["state"] = "superseded"
                del d["selected"][k]
        d["selected"].pop(step, None)
        d.pop("approved", None)
        d.pop("offer", None)
        d.pop("prepared", None)

    def export(self, output: Path) -> Row:
        require(not self.pending() and not self.data["current"], "All reviews must pass before export.")
        parts = [
            (Path(self.chosen(k)["path"]), self.steps[k]["seconds"], self.chosen(k)["sha256"])
            for k in self.shots
        ]
        return assemble(parts, output.absolute())


def _change(prod: Production, action: str, args: Row) -> Row:
    from ._production_io import archive, recover, void

    if action == "quote":
        prod.quote(args)
    elif action == "authorize":
        prod.authorize(args)
    elif action == "run":
        prod.run(args["approval"], args["cap"], args["step"])
    elif action == "select":
        prod.select(args["step"], args["take"], args["reviewer"], args["note"])
    elif action == "void":
        void(prod, args)
    elif action == "archive":
        archive(prod, args)
    elif action == "reconcile":
        recover(prod, args)
    elif action == "export":
        return prod.export(args["output"])
    else:
        require(action in ("approve", "retake"))
        prod.decide(args["step"], args["reviewer"], action == "approve", args["note"], args.get("prompt"))
    return dict(prod.status(), submitted=action == "run")


def execute(
    profile: str, project: str, plan: Path, key: str, action: str, revision: int | None, **args: Any
) -> Row:
    prod = Production(profile, project, plan.resolve(strict=True), key)
    with exclusive(prod.path):
        prod.load()
        if action == "status":
            return prod.status()
        require(revision == prod.data["revision"], "Stale state. Read production status.")
        check_profile(profile, render=True)
        if action not in ("archive", "void"):
            check_new_batch(prod.store)
        return _change(prod, action, args)
