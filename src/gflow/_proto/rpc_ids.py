"""Boq batchexecute RPC identifiers. scripts/ci/rpc_drift.py checks these against flow.google.com's JS."""

from __future__ import annotations

# ── Boq RPC Identifiers (`AiSandboxAngularFrontend`) ─────────────────────────

RPC_WHOAMI = "o30O0e"
RPC_CREDITS = "nzlxg"
RPC_MODELS = "HTrJv"

RPC_LIST_PROJECTS = "UpteDb"
RPC_GET_PROJECT = "ngNC2"
RPC_CREATE_PROJECT = "jHPbke"
RPC_DELETE_PROJECT = "QI2zvc"
RPC_UPDATE_PROJECT = "o8DA4"
RPC_PROJECT_TILES = "Zzl0ze"

RPC_GET_MEDIA = "as29s"
RPC_UPLOAD_IMAGE = "maseQ"
RPC_SAVE_VIDEO_FRAME = "jeNy9c"

RPC_GENERATE_IMAGE = "ogiZ0b"
RPC_GENERATE_IMAGE_ASYNC = "Z9cAtf"
RPC_POLL_IMAGE_STATUS = "iFxMud"
RPC_UPSAMPLE_IMAGE_ASYNC = "LcEY2c"
RPC_UPSAMPLE_IMAGE_SYNC = "SPrCad"
RPC_DECOMPOSE_IMAGE_LAYERS = "b7qELb"

RPC_VIDEO_TEXT = "YhhmEf"
RPC_VIDEO_START_FRAME = "eb1hJf"
RPC_VIDEO_START_END_FRAMES = "nprQif"
RPC_VIDEO_REFERENCES = "MZZa6b"
RPC_VIDEO_EXTEND = "fZytfe"
RPC_VIDEO_EDIT = "jIps6"
RPC_VIDEO_UPSAMPLE = "p0UkFb"
RPC_VIDEO_EXPERIMENTAL = "IJhj9c"  # Omni 1.2 Flash / Omni 1.1

RPC_POLL_STATUS = "jwpduf"

RPC_CREATE_SCENE = "rqZuUc"
RPC_GET_SCENE = "uwAyfb"
RPC_ADD_SCENE_CLIPS = "oWTRd"
RPC_UPDATE_SCENE_CLIP = "dtQlBe"
RPC_REORDER_SCENE_CLIPS = "GoMJte"
RPC_UPDATE_SCENE_META = "BpMsoe"
RPC_EXPORT_SCENE_START = "GjQLTd"
RPC_EXPORT_SCENE_POLL = "IxdSwd"

# Tool enum for Google Flow ("PINHOLE" = 22)
FLOW_TOOL_ID = 22
