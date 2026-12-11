"""Tests for upgrades inspired by ffroliva/gflow-cli:
1. HTrJv retirement_date & credits_by_tier parsing + Z9cAtf/iFxMud async image polling
2. Optional patchright engine, SPrCad sync 2K/4K image upscale, b7qELb image layer decomposition
3. Structured error `charged` and `next_action` fields
4. Zero-cost rpc_drift.py & flow_changelog_watch.py CI scripts
"""

from __future__ import annotations

import base64
import importlib.util
import json
import struct
from pathlib import Path
from typing import Any

import pytest

from gflow._proto import (
    RPC_DECOMPOSE_IMAGE_LAYERS,
    RPC_POLL_IMAGE_STATUS,
    RPC_UPSAMPLE_IMAGE_SYNC,
    build_decompose_image_layers_req,
    build_poll_image_status_req,
    build_upsample_image_sync_req,
    parse_decompose_image_layers_resp,
    parse_models,
    parse_poll_image_status_resp,
    parse_upsample_image_sync_resp,
)
from gflow._recaptcha import BROWSER_ENGINE_ENV, RecaptchaTokenProvider, _resolve_browser_engine
from gflow.exceptions import (
    AuthError,
    GenerationError,
    NotFoundError,
    QuotaExceededError,
    RateLimitedError,
    RiskChallengedError,
    RpcError,
    ValidationError,
)
from gflow.mcp._errors import exception_to_error_payload


def _make_fake_png(width: int, height: int) -> bytes:
    """Build minimal valid PNG header + IHDR chunk for dimension probing tests."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    return sig + ihdr


def test_htrjv_parses_retirement_date_enabled_and_tier_credits() -> None:
    raw = [
        [
            None,
            None,
            None,
            None,
            [
                [
                    "Veo 3.1 Fast",
                    [
                        [
                            "veo_3_1_t2v_fast_ultra",
                            None,
                            None,
                            None,
                            [[1, [[None, 20]]], [2, [[None, 10]]]],
                            None,
                            None,
                            [1, 2],
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            8,
                        ]
                    ],
                    True,
                    "veo_fast",
                    "veo-fast",
                    None,
                    [2026, 12, 7],
                ]
            ],
            [
                [
                    "Nano Banana Pro",
                    [
                        [
                            "GEM_PIX_2",
                            None,
                            None,
                            None,
                            [[1, [[None, 0]]]],
                        ]
                    ],
                    True,
                    "nano_pro",
                    "pro",
                    None,
                    [2026, 12, 22],
                ]
            ],
        ]
    ]
    models = parse_models(raw)
    assert len(models) == 2
    veo = models[0]
    assert veo.key == "veo_3_1_t2v_fast_ultra"
    assert veo.enabled is True
    assert veo.retirement_date == "2026-12-07"
    assert veo.credits_by_tier == {1: 20, 2: 10}
    assert veo.duration_seconds == 8

    nbp = models[1]
    assert nbp.key == "GEM_PIX_2"
    assert nbp.retirement_date == "2026-12-22"
    assert nbp.credits_by_tier == {1: 0}


def test_ifxmud_poll_image_status_req_and_resp() -> None:
    wf = "11111111-1111-1111-1111-111111111111"
    proj = "22222222-2222-2222-2222-222222222222"
    mid = "33333333-3333-3333-3333-333333333333"
    rpc_id, payload = build_poll_image_status_req([wf])
    assert rpc_id == RPC_POLL_IMAGE_STATUS == "iFxMud"
    assert payload == [[wf]]

    # Running frame (no URL yet)
    running = parse_poll_image_status_resp([[[wf, proj, mid]]], project_id=proj)
    assert len(running) == 1
    assert running[0].status == "running"
    assert running[0].workflow_id == wf
    assert running[0].id == mid

    # Completed frame with lh3 signed URL + dimensions
    url = "https://lh3.googleusercontent.com/asb/signed-token-123"
    done = parse_poll_image_status_resp([[[wf, proj, mid, url, [1530, 2720]]]], project_id=proj)
    assert len(done) == 1
    assert done[0].status == "completed"
    assert done[0].image_url == url
    assert done[0].width == 1530
    assert done[0].height == 2720


def test_sprcad_upsample_image_sync_req_and_dimension_guard() -> None:
    rpc_id, payload = build_upsample_image_sync_req("proj-1", "media-1", scale="2k", recaptcha_token="tok-xyz")
    assert rpc_id == RPC_UPSAMPLE_IMAGE_SYNC == "SPrCad"
    assert payload[0] == "media-1"
    assert payload[1] == 1
    assert payload[2][10] == ["tok-xyz", 1]

    with pytest.raises(ValidationError):
        build_upsample_image_sync_req("proj-1", "media-1", scale="8k")

    ok_png = _make_fake_png(1536, 2752)
    raw_ok = [[{"id": "media-1"}], base64.b64encode(ok_png).decode("ascii")]
    data, ext = parse_upsample_image_sync_resp(raw_ok, scale="2k")
    assert ext == ".png"
    assert data == ok_png

    # Too small for 2K -> raises GenerationError with charged="no"
    small_png = _make_fake_png(768, 1376)
    raw_small = [[], base64.b64encode(small_png).decode("ascii")]
    with pytest.raises(GenerationError) as exc_info:
        parse_upsample_image_sync_resp(raw_small, scale="2k")
    assert exc_info.value.charged == "no"
    assert exc_info.value.next_action == "retry"


def test_b7qelb_decompose_image_layers_req_and_resp() -> None:
    rpc_id, payload = build_decompose_image_layers_req("proj-1", "media-1", prompt="split fg", recaptcha_token="tok-1")
    assert rpc_id == RPC_DECOMPOSE_IMAGE_LAYERS == "b7qELb"
    assert payload[0] == "media-1"
    assert payload[1] == "split fg"
    assert payload[2][10] == ["tok-1", 1]

    raw = [
        [
            ["layer-m0", None, "wf-0", None, None, None, [[None] * 18 + ["image/jpeg"], None, [1080, 810]]],
            ["layer-m1", None, "wf-1", None, None, None, [[None] * 18 + ["image/png"], None, [1080, 810]]],
        ],
        "root-wf",
        "col-1",
    ]
    layers = parse_decompose_image_layers_resp(raw)
    assert len(layers) == 2
    assert layers[0].index == 0
    assert layers[0].media_id == "layer-m0"
    assert layers[0].mime_type == "image/jpeg"
    assert (layers[0].width, layers[0].height) == (1080, 810)
    assert layers[1].mime_type == "image/png"


def test_patchright_browser_engine_resolution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(BROWSER_ENGINE_ENV, raising=False)
    assert _resolve_browser_engine(None) == "playwright"
    assert _resolve_browser_engine("patchright") == "patchright"

    monkeypatch.setenv(BROWSER_ENGINE_ENV, "patchright")
    prov = RecaptchaTokenProvider(tmp_path / "storage_state.json")
    assert prov._browser_engine == "patchright"

    with pytest.raises(ValidationError):
        _resolve_browser_engine("selenium")


def test_structured_error_charged_and_next_action() -> None:
    cases = [
        (AuthError("expired"), "no", "reauth"),
        (QuotaExceededError("no credits"), "no", "wait"),
        (ValidationError("bad arg"), "no", "fix_input"),
        (NotFoundError("missing"), "no", "fix_input"),
        (RateLimitedError("429"), "no", "retry_after"),
        (RiskChallengedError("waf"), "no", "wait"),
        (GenerationError("timeout"), "maybe", "reconcile"),
        (RpcError("non-retriable", retriable=False), "maybe", "reconcile"),
        (RpcError("free read failed", retriable=False, charged="no"), "no", "none"),
    ]
    for exc, expected_charged, expected_action in cases:
        payload = exc.to_error_payload()
        assert payload["error"]["charged"] == expected_charged
        assert payload["error"]["next_action"] == expected_action

    val_payload = exception_to_error_payload(ValueError("oops"))
    assert val_payload["error"]["charged"] == "no"
    assert val_payload["error"]["next_action"] == "fix_input"

    unk_payload = exception_to_error_payload(RuntimeError("boom"))
    assert unk_payload["error"]["charged"] == "maybe"
    assert unk_payload["error"]["next_action"] == "reconcile"


def _load_script_module(rel_path: str, name: str) -> Any:
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(name, root / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_ci_rpc_drift_and_changelog_watch_scripts() -> None:
    drift = _load_script_module("scripts/ci/rpc_drift.py", "gflow_ci_rpc_drift")
    root = Path(__file__).resolve().parents[1]
    rpcs = drift.extract_proto_rpcs((root / "src/gflow/_proto.py").read_text(encoding="utf-8"))
    assert rpcs["RPC_GENERATE_IMAGE"] == "ogiZ0b"
    assert rpcs["RPC_POLL_IMAGE_STATUS"] == "iFxMud"
    assert rpcs["RPC_UPSAMPLE_IMAGE_SYNC"] == "SPrCad"
    assert rpcs["RPC_DECOMPOSE_IMAGE_LAYERS"] == "b7qELb"

    present, missing = drift.check_rpcs_in_bundles(
        {"RPC_A": "ogiZ0b", "RPC_B": "missingId"},
        ['var x={Wa:"ogiZ0b",hb:1};'],
    )
    assert [p["name"] for p in present] == ["RPC_A"]
    assert [m["name"] for m in missing] == ["RPC_B"]

    watch = _load_script_module("scripts/ci/flow_changelog_watch.py", "gflow_ci_changelog_watch")
    bundle = r'var c=[{title:"Nano Banana 3\'s Launch",date:"12/10/2026",id:"nb3-launch"},{title:"Old Entry",date:"11/1/2026",id:"old-1"}];'
    entries = watch.parse_changelog_entries(bundle)
    assert len(entries) == 2
    assert entries[0].title == "Nano Banana 3's Launch"
    assert entries[0].id == "nb3-launch"

    planned = watch.plan_new_entries(
        entries,
        existing_issues=[{"body": f"done\n{watch.issue_marker('old-1')}\n"}],
        baseline_ids=set(),
    )
    assert [e.id for e in planned] == ["nb3-launch"]
