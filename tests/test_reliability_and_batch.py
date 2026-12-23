"""Tests for the 6 production reliability & batching improvements:

1. `RISK_CHALLENGED` (`retriable=False`) separation for `PUBLIC_ERROR_UNUSUAL_ACTIVITY*` & `USER_BANNED`
2. Single-session multi-file `gflow upload` and `gflow batch` pipeline with `$step_id` / `$prev` variables
3. `RecaptchaTokenProvider` polite mutation pacing (`GFLOW_MIN_MUTATION_INTERVAL`)
4. CLI `--json` structured error envelopes & `MediaItem.media_id` parity
5. `RotateCookies` recent-file mtime dedup & HTTP `429` exponential backoff
6. MCP `structured_tool` warning logging, `_poll_soft` failed-item convergence, & stale `"running"` job timeout
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner
from fastmcp.exceptions import ToolError

from gflow import MediaItem, RiskChallengedError
from gflow._recaptcha import RecaptchaTokenProvider
from gflow._rpc import _classify_rpc_error
from gflow.auth import (
    ROTATE_COOKIES_URL,
    clear_rotation_cooldown,
    get_rotation_cooldown_remaining,
    rotate_google_cookies,
)
from gflow.cli.main import CliState, cli
from gflow.exceptions import (
    ERR_INVALID_INPUT,
    ERR_RATE_LIMITED,
    ERR_RISK_CHALLENGED,
    RateLimitedError,
)
from gflow.mcp._jobs import STALE_RUNNING_JOB_SECONDS, JobStore
from gflow.mcp.server import create_server

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


# ── 1. `RISK_CHALLENGED` non-retriable classification ─────────────────────────


@pytest.mark.parametrize(
    ("code", "detail", "expected_pub_code"),
    [
        (
            7,
            [7, None, [["type.googleapis.com/google.rpc.ErrorInfo", ["PUBLIC_ERROR_UNUSUAL_ACTIVITY"]]]],
            49,
        ),
        (
            8,
            [8, None, [["type.googleapis.com/google.rpc.ErrorInfo", ["PUBLIC_ERROR_UNUSUAL_ACTIVITY_TOO_MUCH_TRAFFIC"]]]],
            50,
        ),
        (
            7,
            [7, None, [["type.googleapis.com/google.rpc.ErrorInfo", ["PUBLIC_ERROR_USER_BANNED"]]]],
            76,
        ),
    ],
)
def test_risk_challenged_codes_are_non_retriable(
    code: int,
    detail: Any,
    expected_pub_code: int,
) -> None:
    err = _classify_rpc_error("ogiZ0b", code, detail)
    assert isinstance(err, RiskChallengedError)
    assert err.error_code == ERR_RISK_CHALLENGED
    assert err.retriable is False
    assert err.details["public_error_code"] == expected_pub_code
    payload = err.to_error_payload()
    assert payload["ok"] is False
    assert payload["error_code"] == ERR_RISK_CHALLENGED
    assert payload["error"]["retriable"] is False


def test_normal_concurrency_limit_remains_retriable_rate_limited() -> None:
    err = _classify_rpc_error(
        "YhhmEf",
        8,
        [8, None, [["type.googleapis.com/google.rpc.ErrorInfo", ["PUBLIC_ERROR_CONCURRENT_LIMIT_REACHED"]]]],
    )
    assert isinstance(err, RateLimitedError)
    assert err.error_code == ERR_RATE_LIMITED
    assert err.retriable is True


# ── 2 & 4. `MediaItem.media_id`, CLI `--json` errors, multi-upload & `batch` ──


def test_media_item_exposes_media_id_alias_and_dict_key() -> None:
    item = MediaItem(id="mid-abc-123", project_id="proj-1", media_type="image")
    assert item.id == "mid-abc-123"
    assert item.media_id == "mid-abc-123"
    d = item.to_dict()
    assert d["id"] == "mid-abc-123"
    assert d["media_id"] == "mid-abc-123"


class _FakeSessionClient:
    """Tracks client session entries to prove single-session reuse across multi-step CLI calls."""

    enter_count = 0
    fail_on_generate_idx: int | None = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self._gen_count = 0
        self._up_count = 0

    async def __aenter__(self) -> _FakeSessionClient:
        _FakeSessionClient.enter_count += 1
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def create_project(self, title: str) -> Any:
        from gflow.types import Project

        self.calls.append(("create_project", title))
        return Project(id="proj-batch-001", title=title)

    async def upload_image(self, project_id: str | None, source: Any, **kwargs: Any) -> MediaItem:
        self._up_count += 1
        self.calls.append(("upload_image", (project_id, str(source))))
        return MediaItem(
            id=f"up-{self._up_count:03d}",
            project_id=project_id or "proj-default",
            media_type="image",
            image_url=f"https://example.com/up-{self._up_count:03d}.png",
        )

    async def upload_images(self, project_id: str | None, sources: list[Any], **kwargs: Any) -> list[MediaItem]:
        return [await self.upload_image(project_id, s) for s in sources]

    async def generate_image(
        self,
        project_id: str | None,
        prompt: str,
        *,
        model: str = "pro",
        aspect_ratio: str = "16:9",
        count: int = 1,
        references: list[Any] | None = None,
        base_image: Any = None,
        seed: int | None = None,
        wait: bool = True,
    ) -> list[MediaItem]:
        self._gen_count += 1
        self.calls.append(
            (
                "generate_image",
                {
                    "project_id": project_id,
                    "prompt": prompt,
                    "references": references,
                    "base_image": base_image,
                    "seed": seed,
                },
            )
        )
        if _FakeSessionClient.fail_on_generate_idx == self._gen_count:
            raise RiskChallengedError(
                "Blocked by PUBLIC_ERROR_UNUSUAL_ACTIVITY",
                details={"rpc_id": "ogiZ0b", "public_error": "PUBLIC_ERROR_UNUSUAL_ACTIVITY"},
            )
        return [
            MediaItem(
                id=f"kf-{self._gen_count:03d}",
                project_id=project_id or "proj-default",
                media_type="image",
                image_url=f"https://example.com/kf-{self._gen_count:03d}.jpg",
            )
        ]

    async def download_media(self, media: Any, output_path: Any = None) -> Path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(TINY_PNG)
        return out


def test_cli_multi_upload_reuses_single_session_and_preserves_single_file_shape(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _FakeSessionClient.enter_count = 0
    _FakeSessionClient.fail_on_generate_idx = None
    fake_instance = _FakeSessionClient()
    monkeypatch.setattr(CliState, "make_client", lambda self: fake_instance)

    f1 = tmp_path / "a.png"
    f2 = tmp_path / "b.png"
    f1.write_bytes(TINY_PNG)
    f2.write_bytes(TINY_PNG)

    runner = CliRunner()
    # Single file -> JSON object (backward compatible)
    res_one = runner.invoke(cli, ["--json", "upload", "-P", "proj-1", str(f1)])
    assert res_one.exit_code == 0, res_one.output
    data_one = json.loads(res_one.output)
    assert isinstance(data_one, dict)
    assert data_one["id"] == "up-001"
    assert data_one["media_id"] == "up-001"
    assert _FakeSessionClient.enter_count == 1

    # Multiple files -> JSON list, all uploaded inside ONE session entry!
    res_multi = runner.invoke(cli, ["--json", "upload", "-P", "proj-1", str(f1), str(f2)])
    assert res_multi.exit_code == 0, res_multi.output
    data_multi = json.loads(res_multi.output)
    assert isinstance(data_multi, list) and len(data_multi) == 2
    assert [d["media_id"] for d in data_multi] == ["up-002", "up-003"]
    assert _FakeSessionClient.enter_count == 2  # Only +1 session for 2 files!


def test_cli_batch_executes_chained_steps_in_one_session_and_reports_partial_progress_on_risk_stop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GFLOW_STATS", "1")
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "gflow_home"))
    _FakeSessionClient.enter_count = 0
    _FakeSessionClient.fail_on_generate_idx = None
    fake_instance = _FakeSessionClient()
    monkeypatch.setattr(CliState, "make_client", lambda self: fake_instance)

    ref_img = tmp_path / "master.png"
    ref_img.write_bytes(TINY_PNG)
    out_kf1 = tmp_path / "out" / "kf1.png"
    out_kf2 = tmp_path / "out" / "kf2.png"

    manifest = {
        "create_project": "Batch Storyboard",
        "steps": [
            {"step_id": "master", "op": "upload", "path": str(ref_img)},
            {
                "step_id": "kf1",
                "op": "generate_image",
                "prompt": "Shot 1 puppy sitting",
                "aspect": "9:16",
                "refs": ["$master"],
                "seed": 101,
                "download": True,
                "output": str(out_kf1),
            },
            {
                "step_id": "kf2",
                "op": "generate_image",
                "prompt": "Shot 2 puppy tilting head",
                "aspect": "9:16",
                "base_image": "$prev",
                "refs": ["${master}"],
                "seed": 102,
                "download": True,
                "output": str(out_kf2),
            },
        ],
    }
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(cli, ["--json", "batch", str(manifest_file)])
    assert res.exit_code == 0, res.output
    body = json.loads(res.output)
    assert body["ok"] is True
    assert body["project_id"] == "proj-batch-001"
    assert body["step_ids"] == {"master": "up-001", "kf1": "kf-001", "kf2": "kf-002"}
    assert out_kf1.is_file() and out_kf2.is_file()
    assert _FakeSessionClient.enter_count == 1
    # Verify kf2 received base_image == kf1 ("kf-001") and refs == ["up-001"]
    gen_calls = [c[1] for c in fake_instance.calls if c[0] == "generate_image"]
    assert gen_calls[0]["references"] == ["up-001"]
    assert gen_calls[0]["base_image"] is None
    assert gen_calls[1]["base_image"] == "kf-001"
    assert gen_calls[1]["references"] == ["up-001"]

    # Now verify CLI `--json` structured error + immediate stop + preserved completed_steps on RISK_CHALLENGED
    fake_fail = _FakeSessionClient()
    _FakeSessionClient.fail_on_generate_idx = 2  # kf2 triggers RISK_CHALLENGED; step #3 must NOT run
    manifest["steps"].append(
        {"step_id": "kf3_never", "op": "generate_image", "prompt": "Should never execute"}
    )
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(CliState, "make_client", lambda self: fake_fail)

    res_err = runner.invoke(cli, ["--json", "batch", "--no-resume", str(manifest_file)])
    assert res_err.exit_code == 6  # RISK_CHALLENGED
    err_json = json.loads(res_err.output)
    assert err_json["ok"] is False
    assert err_json["error_code"] == ERR_RISK_CHALLENGED
    from gflow._mcp_pause import PauseStore
    from gflow.paths import get_active_profile
    from _stats_support import settled_report
    metrics = settled_report(get_active_profile())["workflows"]["cli"]
    assert metrics["executions"] == 2
    assert metrics["outcomes"] == {"returned": 1, "stopped": 1}
    assert PauseStore(get_active_profile()).active() == "risk"
    assert err_json["error"]["retriable"] is False
    details = err_json["error"]["details"]
    assert details["failed_step_index"] == 2
    assert details["failed_step_id"] == "kf2"
    assert details["step_ids"] == {"master": "up-001", "kf1": "kf-001"}
    assert len(details["completed_steps"]) == 2
    assert not any(c[0] == "generate_image" and c[1]["prompt"] == "Should never execute" for c in fake_fail.calls)


def test_cli_json_flag_emits_structured_validation_error(tmp_path: Path) -> None:
    bad_manifest = tmp_path / "empty.json"
    bad_manifest.write_text(json.dumps({"steps": []}), encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(cli, ["--json", "batch", str(bad_manifest)])
    assert res.exit_code == 2
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert payload["error_code"] == ERR_INVALID_INPUT
    assert payload["error"]["retriable"] is False


# ── 3. `RecaptchaTokenProvider` Polite Mutation Pacing ───────────────────────


async def test_recaptcha_provider_polite_pacing_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage_state.json"
    storage.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")

    provider = RecaptchaTokenProvider(storage, min_mutation_interval=0.12)

    async def _fake_ensure_page(project_id: str | None = None) -> object:
        return object()

    async def _fake_mint(page: Any, action: str) -> str:
        return f"tok-{action}"

    monkeypatch.setattr(provider, "_ensure_page", _fake_ensure_page)
    monkeypatch.setattr(provider, "_mint_unlocked", _fake_mint)

    t0 = time.monotonic()
    tok1 = await provider.get_token("UPLOAD_IMAGE")
    t1 = time.monotonic()
    tok2 = await provider.get_token("IMAGE_GENERATION")
    t2 = time.monotonic()

    assert tok1 == "tok-UPLOAD_IMAGE"
    assert tok2 == "tok-IMAGE_GENERATION"
    assert (t1 - t0) < 0.06  # First mutation never sleeps
    assert (t2 - t1) >= 0.11  # Back-to-back mutation politely waits >= min_mutation_interval

    # Env override `GFLOW_MIN_MUTATION_INTERVAL=0` disables sleep
    monkeypatch.setenv("GFLOW_MIN_MUTATION_INTERVAL", "0")
    fast_provider = RecaptchaTokenProvider(storage)
    monkeypatch.setattr(fast_provider, "_ensure_page", _fake_ensure_page)
    monkeypatch.setattr(fast_provider, "_mint_unlocked", _fake_mint)
    t_a = time.monotonic()
    await fast_provider.get_token("UPLOAD_IMAGE")
    await fast_provider.get_token("UPLOAD_IMAGE")
    assert (time.monotonic() - t_a) < 0.06


# ── 5. `RotateCookies` mtime dedup & HTTP 429 exponential backoff ─────────────


async def test_rotate_cookies_mtime_dedup_and_http_429_backoff(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    storage = tmp_path / "storage_state.json"
    storage.write_text(
        json.dumps(
            {
                "cookies": [
                    {"name": "SID", "value": "sid1", "domain": ".google.com", "path": "/"},
                    {"name": "__Secure-1PSID", "value": "psid1", "domain": ".google.com", "path": "/", "secure": True},
                ],
                "origins": [],
            }
        ),
        encoding="utf-8",
    )
    clear_rotation_cooldown()
    post_calls = {"count": 0, "status": 429}

    class _MockAsyncClient:
        def __init__(self, *, cookies: httpx.Cookies, **kwargs: Any) -> None:
            self.cookies = cookies

        async def __aenter__(self) -> _MockAsyncClient:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            assert url == ROTATE_COOKIES_URL
            post_calls["count"] += 1
            if post_calls["status"] == 429:
                return httpx.Response(429, headers={"Retry-After": "120"})
            self.cookies.set("__Secure-1PSIDTS", "rotated_ts", domain=".google.com", path="/")
            return httpx.Response(200, text="[1]")

    monkeypatch.setattr("gflow.auth.httpx.AsyncClient", _MockAsyncClient)

    # 1. Recent file (< 240s old) -> skips network POST completely!
    reused = await rotate_google_cookies(storage, min_fresh_age_seconds=240.0, respect_cooldown=True)
    assert reused is not None
    assert post_calls["count"] == 0

    # Age file beyond dedup window so proactive rotation fires
    old_ts = time.time() - 600.0
    os.utime(storage, (old_ts, old_ts))

    # 2. Upstream returns HTTP 429 with Retry-After=120 -> sets cooldown and skips subsequent proactive calls
    res_429 = await rotate_google_cookies(storage, min_fresh_age_seconds=240.0, respect_cooldown=True)
    assert res_429 is None
    assert post_calls["count"] == 1
    assert 100.0 <= get_rotation_cooldown_remaining(storage) <= 125.0

    res_skipped = await rotate_google_cookies(storage, min_fresh_age_seconds=240.0, respect_cooldown=True)
    assert res_skipped is None
    assert post_calls["count"] == 1  # Did NOT hammer RotateCookies while in cooldown!

    # 3. Direct reactive recovery (`respect_cooldown=False`) still works & clears cooldown on HTTP 200
    post_calls["status"] = 200
    recovered = await rotate_google_cookies(storage, respect_cooldown=False)
    assert recovered is not None
    assert post_calls["count"] == 2
    assert get_rotation_cooldown_remaining(storage) == 0.0
    clear_rotation_cooldown()


# ── 6. MCP warning logs, failed-item poll convergence, & stale running jobs ───


async def test_mcp_structured_tool_logs_warning_and_converges_failed_and_stale_jobs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "gflow_home"))

    # 6a. Stale `"running"` job older than STALE_RUNNING_JOB_SECONDS converges to `"timed_out"` on load
    jobs_path = tmp_path / "gflow_home" / "jobs.json"
    jobs_path.parent.mkdir(parents=True, exist_ok=True)
    stale_epoch = int(time.time()) - (STALE_RUNNING_JOB_SECONDS + 120)
    jobs_path.write_text(
        json.dumps(
            {
                "jobs": {
                    "job_stale001": {
                        "job_id": "job_stale001",
                        "op": "edit_video",
                        "idempotency_key": "stale-edit-key",
                        "created_at_epoch": stale_epoch,
                        "kind": "media",
                        "project_id": "proj-1",
                        "media_ids": ["vid-failed-1"],
                        "status": "running",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    store = JobStore(jobs_path)
    loaded_rec = store.lookup(job_id="job_stale001")
    assert loaded_rec["status"] == "timed_out"

    # 6b. `_poll_soft` immediately returns status="failed" (without hanging 25s) if upstream media item failed,
    #     and `structured_tool` logs a warning with `error_code` & `rpc_id` when a tool errors.
    class _FailMockClient:
        async def __aenter__(self) -> _FailMockClient:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def close(self) -> None:
            return None

        async def poll_media(self, media_ids: list[str], *, wait: bool = False, **kwargs: Any) -> list[MediaItem]:
            return [
                MediaItem(
                    id=mid,
                    project_id="proj-1",
                    media_type="failed",
                    status="failed",
                    error_message="Upstream video edit failed",
                )
                for mid in media_ids
            ]

        async def whoami(self) -> Any:
            raise RiskChallengedError(
                "Blocked by unusual activity",
                details={"rpc_id": "jIps6", "public_error": "PUBLIC_ERROR_UNUSUAL_ACTIVITY"},
            )

        async def get_credits(self) -> Any:
            raise AssertionError("unreachable")

    server = create_server(client_factory=lambda: _FailMockClient(), job_store=store)  # type: ignore[arg-type,return-value]

    t_poll = time.monotonic()
    poll_res = await server.call_tool(
        "flow_poll_media",
        {"job_id": "job_stale001", "wait": True, "timeout_seconds": 15.0},
    )
    elapsed_poll = time.monotonic() - t_poll
    # FastMCP ToolResult content parsing
    raw_txt = poll_res.content[0].text if hasattr(poll_res, "content") else poll_res[0].text  # type: ignore[index]
    poll_data = json.loads(raw_txt)
    assert elapsed_poll < 1.0  # Broke out immediately instead of looping 15s!
    assert poll_data["status"] == "failed"
    assert store.lookup(job_id="job_stale001")["status"] == "failed"

    with caplog.at_level(logging.WARNING, logger="gflow.mcp._errors"):
        with pytest.raises(ToolError) as exc_info:
            await server.call_tool("flow_account_usage", {})
    err_payload = json.loads(str(exc_info.value))
    assert err_payload["error_code"] == ERR_RISK_CHALLENGED
    assert any(
        "flow_account_usage" in rec.message
        and "error_code=RISK_CHALLENGED" in rec.message
        and "rpc_id=jIps6" in rec.message
        for rec in caplog.records
    )


# ── 7. Async `poll_media` risk classification & keepalive 401 circuit breaker ─


@pytest.mark.parametrize(
    ("error_message", "expected_cls", "expected_code", "expected_retriable"),
    [
        ("PUBLIC_ERROR_UNUSUAL_ACTIVITY", RiskChallengedError, ERR_RISK_CHALLENGED, False),
        (
            "PUBLIC_ERROR_UNUSUAL_ACTIVITY_TOO_MUCH_TRAFFIC",
            RiskChallengedError,
            ERR_RISK_CHALLENGED,
            False,
        ),
        ("PUBLIC_ERROR_USER_BANNED", RiskChallengedError, ERR_RISK_CHALLENGED, False),
        ("PUBLIC_ERROR_CONCURRENT_LIMIT_REACHED", RateLimitedError, ERR_RATE_LIMITED, True),
    ],
)
async def test_poll_media_classifies_async_risk_challenge_non_retriable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_message: str,
    expected_cls: type[Exception],
    expected_code: str,
    expected_retriable: bool,
) -> None:
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    from gflow import FlowClient

    class _DummyRpc:
        _on_auth_expired = None

        async def call(self, rpc_id: str, payload: Any, **kwargs: Any) -> Any:
            return {"mock": True}

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        "gflow._client.video.parse_generation_response",
        lambda _raw: [
            MediaItem(
                id="mid-risk-01",
                project_id="proj-1",
                media_type="failed",
                status="failed",
                error_message=error_message,
            )
        ],
    )

    storage = tmp_path / "storage_state.json"
    client = FlowClient(_DummyRpc(), storage_state_path=storage, min_mutation_interval=0.0)  # type: ignore[arg-type]
    with pytest.raises(expected_cls) as exc_info:
        await client.poll_media(["mid-risk-01"], wait=True)
    err = exc_info.value
    assert getattr(err, "error_code") == expected_code
    assert getattr(err, "retriable") is expected_retriable


async def test_keepalive_401_self_heals_or_trips_circuit_breaker_until_relogin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "1")
    import os
    from gflow import FlowClient
    from gflow.auth import (
        clear_rotation_cooldown,
        get_auth_expired_cooldown_remaining,
        get_rotation_cooldown_remaining,
    )
    from gflow.exceptions import AuthError
    from gflow.mcp.server import _ClientManager

    storage = tmp_path / "storage_state.json"
    storage.write_text(
        json.dumps(
            {
                "cookies": [
                    {"name": "SID", "value": "s1", "domain": ".google.com", "path": "/"},
                    {"name": "__Secure-1PSID", "value": "p1", "domain": ".google.com", "path": "/"},
                ],
                "origins": [],
            }
        ),
        encoding="utf-8",
    )
    old_ts = time.time() - 3600
    os.utime(storage, (old_ts, old_ts))
    clear_rotation_cooldown()

    post_calls = 0

    class _Mock401Client:
        def __init__(self, *, cookies: Any = None, **kwargs: Any) -> None:
            self.cookies = cookies

        async def __aenter__(self) -> _Mock401Client:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            nonlocal post_calls
            post_calls += 1
            return httpx.Response(401, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", _Mock401Client)

    class _DummyRpc:
        _on_auth_expired = None

        def __init__(self) -> None:
            self.replaced = 0

        async def replace_cookies(self, jar: Any) -> None:
            self.replaced += 1

        async def close(self) -> None:
            return None

    # Case A: 401 + recovery fails -> circuit breaker trips; subsequent keepalive makes 0 HTTP calls
    recover_calls = 0

    async def _fail_recover(*, profile: str, storage_path: Path) -> httpx.Cookies:
        nonlocal recover_calls
        recover_calls += 1
        raise AuthError("session dead")

    monkeypatch.setattr("gflow.client.recover_google_session", _fail_recover)

    rpc = _DummyRpc()
    flow_client = FlowClient(rpc, storage_state_path=storage, min_mutation_interval=0.0)  # type: ignore[arg-type]
    mgr = _ClientManager(lambda: flow_client, keepalive_interval=540.0)
    mgr._client = flow_client

    await mgr._run_single_rotation()
    assert post_calls == 1
    assert recover_calls == 1
    assert get_auth_expired_cooldown_remaining(storage) > 3600.0
    assert get_rotation_cooldown_remaining(storage) > 3600.0
    assert mgr.renewal_telemetry()["last_rotation_status"] == "auth_expired_backoff"

    # Next rotation tick while still dead does NOT hammer RotateCookies or re-run recovery
    await mgr._run_single_rotation()
    assert post_calls == 1
    assert recover_calls == 1

    # Touching storage_state.json on disk (simulating `gflow login`) immediately clears circuit breaker
    new_ts = old_ts + 120
    os.utime(storage, (new_ts, new_ts))
    assert get_auth_expired_cooldown_remaining(storage) == 0.0

    # Case B: 401 + silent recovery succeeds -> heals client cookies cleanly with zero cooldown
    async def _ok_recover(*, profile: str, storage_path: Path) -> httpx.Cookies:
        nonlocal recover_calls
        recover_calls += 1
        jar = httpx.Cookies()
        jar.set("SID", "healed", domain=".google.com", path="/")
        return jar

    monkeypatch.setattr("gflow.client.recover_google_session", _ok_recover)
    await mgr._run_single_rotation()
    assert post_calls == 2
    assert recover_calls == 2
    assert rpc.replaced == 1
    assert get_auth_expired_cooldown_remaining(storage) == 0.0
    assert mgr.renewal_telemetry()["last_rotation_status"] == "ok"
    clear_rotation_cooldown()


# ── 8. `gflow batch -P` override precedence, `--resume`, & CLI `--json` ────────


def test_cli_batch_project_flag_overrides_manifest_project_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "gflow_home"))
    _FakeSessionClient.enter_count = 0
    _FakeSessionClient.fail_on_generate_idx = None
    fake = _FakeSessionClient()
    monkeypatch.setattr(CliState, "make_client", lambda self: fake)

    ref_img = tmp_path / "ref.png"
    ref_img.write_bytes(TINY_PNG)
    manifest_file = tmp_path / "manifest_override.json"
    manifest_file.write_text(
        json.dumps(
            {
                "project_id": "proj-from-old-account",
                "steps": [
                    {"op": "upload_image", "step_id": "m1", "path": str(ref_img)},
                    {"op": "generate_image", "step_id": "kf1", "prompt": "Hello", "refs": ["$m1"]},
                ],
            }
        ),
        encoding="utf-8",
    )

    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["--profile", "work", "--json", "batch", "-P", "proj-new-account", str(manifest_file)],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["project_id"] == "proj-new-account"
    assert fake.calls[0] == ("upload_image", ("proj-new-account", str(ref_img)))
    assert fake.calls[1][1]["project_id"] == "proj-new-account"


def test_cli_batch_resume_skips_completed_steps_same_and_cross_project(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from gflow.exceptions import QuotaExceededError

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "gflow_home"))

    class _ResumeFakeClient(_FakeSessionClient):
        fail_video = True

        def __init__(self) -> None:
            super().__init__()
            self._vid_count = 0

        async def generate_video(
            self,
            project_id: str | None,
            prompt: str,
            *,
            start_frame: Any = None,
            end_frame: Any = None,
            **kwargs: Any,
        ) -> list[MediaItem]:
            self._vid_count += 1
            self.calls.append(
                (
                    "generate_video",
                    {
                        "project_id": project_id,
                        "prompt": prompt,
                        "start_frame": start_frame,
                        "end_frame": end_frame,
                    },
                )
            )
            if _ResumeFakeClient.fail_video:
                raise QuotaExceededError("Account A out of credits on seg1")
            return [
                MediaItem(
                    id=f"vid-{self._vid_count:03d}",
                    project_id=project_id or "proj-default",
                    media_type="video",
                    video_url=f"https://example.com/vid-{self._vid_count:03d}.mp4",
                )
            ]

    _FakeSessionClient.enter_count = 0
    _FakeSessionClient.fail_on_generate_idx = None
    fake = _ResumeFakeClient()
    monkeypatch.setattr(CliState, "make_client", lambda self: fake)

    ref_img = tmp_path / "char.png"
    ref_img.write_bytes(TINY_PNG)
    kf1_out = tmp_path / "out" / "kf1.jpg"
    seg1_out = tmp_path / "out" / "seg1.mp4"
    manifest_file = tmp_path / "episode_steps.json"
    manifest_file.write_text(
        json.dumps(
            {
                "project_id": "proj-acct-a",
                "steps": [
                    {"op": "upload_image", "step_id": "master_1", "path": str(ref_img)},
                    {
                        "op": "generate_image",
                        "step_id": "kf1",
                        "refs": ["$master_1"],
                        "prompt": "Keyframe 1",
                        "download": True,
                        "output": str(kf1_out),
                    },
                    {
                        "op": "generate_video",
                        "step_id": "seg1",
                        "model": "omni",
                        "duration": 5,
                        "start_frame": "$kf1",
                        "prompt": "Motion 1",
                        "download": True,
                        "output": str(seg1_out),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    runner = CliRunner()
    # 1) First run fails on seg1 after uploading master_1 and downloading kf1.jpg
    r1 = runner.invoke(cli, ["--profile", "acct_a", "--json", "batch", "--resume", str(manifest_file)])
    assert r1.exit_code == 4  # QUOTA_EXCEEDED
    err1 = json.loads(r1.output)
    assert err1["error_code"] == "QUOTA_EXCEEDED"
    assert kf1_out.is_file()
    assert not seg1_out.exists()
    assert (tmp_path / "episode_steps.json.state.json").is_file()

    # 2) Same-account resume: skips BOTH master_1 upload and kf1 image gen, reuses kf-001 media_id for seg1!
    _ResumeFakeClient.fail_video = False
    fake.calls.clear()
    r2 = runner.invoke(cli, ["--profile", "acct_a", "--json", "batch", "--resume", str(manifest_file)])
    assert r2.exit_code == 0, r2.output
    out2 = json.loads(r2.output)
    assert out2["skipped_count"] == 2
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == "generate_video"
    assert fake.calls[0][1]["start_frame"] == "kf-001"
    assert seg1_out.is_file()

    # 3) Fully-rendered resume: skips all 3 steps WITHOUT even entering make_client()!
    before_enters = _FakeSessionClient.enter_count
    fake.calls.clear()
    r3 = runner.invoke(cli, ["--profile", "acct_a", "--json", "batch", "--resume", str(manifest_file)])
    assert r3.exit_code == 0, r3.output
    out3 = json.loads(r3.output)
    assert out3["skipped_count"] == 3
    assert fake.calls == []
    assert _FakeSessionClient.enter_count == before_enters

    # 4) Cross-account resume (`--profile acct_b -P proj-acct-b`) when seg1 needs rendering:
    #    A file from the other profile cannot prove this project has the same result.
    seg1_out.unlink()
    fake.calls.clear()
    r4 = runner.invoke(
        cli,
        ["--profile", "acct_b", "--json", "batch", "--resume", "-P", "proj-acct-b", str(manifest_file)],
    )
    assert r4.exit_code == 0, r4.output
    out4 = json.loads(r4.output)
    assert out4["project_id"] == "proj-acct-b"
    assert out4["skipped_count"] == 0
    op_names = [c[0] for c in fake.calls]
    assert "generate_image" in op_names
    vid_call = next(c[1] for c in fake.calls if c[0] == "generate_video")
    assert vid_call["project_id"] == "proj-acct-b"
    assert vid_call["start_frame"] == out4["step_ids"]["kf1"]


def test_cli_profile_switch_and_skill_commands_support_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "gflow_home"))
    runner = CliRunner()

    res_sw = runner.invoke(cli, ["--json", "profile", "switch", "work"])
    assert res_sw.exit_code == 0, res_sw.output
    sw_data = json.loads(res_sw.output)
    assert sw_data == {"ok": True, "active": "work"}

    res_show_json = runner.invoke(cli, ["--json", "skill", "show"])
    assert res_show_json.exit_code == 0, res_show_json.output
    show_data = json.loads(res_show_json.output)
    assert show_data["name"] == "gflow"
    assert "Google Flow" in show_data["markdown"]

    res_show_raw = runner.invoke(cli, ["skill", "show"])
    assert res_show_raw.exit_code == 0
    assert res_show_raw.output.startswith("---\nname: gflow")


@pytest.mark.asyncio
async def test_recover_google_session_relogin_command_uses_root_profile_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from gflow.auth import recover_google_session
    from gflow.exceptions import AuthError

    monkeypatch.setenv("GFLOW_DISABLE_AUTO_RENEW", "1")
    with pytest.raises(AuthError) as exc_info:
        await recover_google_session(profile="work", storage_path=tmp_path / "missing.json")
    assert exc_info.value.details["relogin_command"] == "gflow --profile work login"
    assert "gflow --profile work login" in str(exc_info.value)


@pytest.mark.asyncio
async def test_recaptcha_provider_retries_once_and_wraps_playwright_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from gflow.exceptions import ERR_UPSTREAM_ERROR, RpcError

    storage = tmp_path / "storage_state.json"
    storage.write_text('{"cookies": [], "origins": []}', encoding="utf-8")
    provider = RecaptchaTokenProvider(storage, min_mutation_interval=0.0)

    sleep_calls: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr("gflow._recaptcha.asyncio.sleep", _fake_sleep)

    # Case 1: Transient browser glitch on attempt 0 recovers on attempt 1
    attempts = 0

    async def _flaky_ensure(*, project_id: str | None = None) -> object:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("Page.evaluate: Event")
        return object()

    async def _ok_mint(page: object, action: str) -> str:
        return "tok-recovered"

    monkeypatch.setattr(provider, "_ensure_page", _flaky_ensure)
    monkeypatch.setattr(provider, "_mint_unlocked", _ok_mint)

    tok = await provider.get_token("IMAGE_GENERATION", project_id="proj-1")
    assert tok == "tok-recovered"
    assert attempts == 2
    assert sleep_calls == [1.0]

    # Case 2: Persistent Playwright error wraps into retriable UPSTREAM_ERROR RpcError
    async def _always_fail(*, project_id: str | None = None) -> object:
        raise RuntimeError("Page.evaluate: Event")

    monkeypatch.setattr(provider, "_ensure_page", _always_fail)
    with pytest.raises(RpcError) as exc_info:
        await provider.get_token("IMAGE_GENERATION", project_id="proj-1")
    assert exc_info.value.error_code == ERR_UPSTREAM_ERROR
    assert exc_info.value.retriable is True
    assert exc_info.value.details["action"] == "IMAGE_GENERATION"
    assert exc_info.value.details["cause"] == "RuntimeError"

    with pytest.raises(RpcError) as exc_info2:
        await provider.call_guarded_rpc("VIDEO_GENERATION", "proj-1", lambda _t: ("rpc", []))
    assert exc_info2.value.error_code == ERR_UPSTREAM_ERROR
    assert exc_info2.value.retriable is True


def test_cli_accepts_trailing_profile_json_and_media_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from gflow.types import ProjectContents

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "gflow_home"))
    runner = CliRunner()

    # Trailing --json on nested subcommand
    res_sw = runner.invoke(cli, ["profile", "switch", "work", "--json"])
    assert res_sw.exit_code == 0, res_sw.output
    assert json.loads(res_sw.output) == {"ok": True, "active": "work"}

    # Trailing --profile and --json on status
    res_st = runner.invoke(cli, ["status", "--profile", "work", "--json"])
    assert res_st.exit_code == 0, res_st.output
    assert json.loads(res_st.output)["profile"] == "work"

    # Trailing --json on batch with invalid manifest still emits structured JSON error
    bad_manifest = tmp_path / "bad.json"
    bad_manifest.write_text('{"steps": []}', encoding="utf-8")
    res_batch = runner.invoke(cli, ["--profile", "work", "batch", str(bad_manifest), "--json"])
    assert res_batch.exit_code == 2
    err_payload = json.loads(res_batch.output)
    assert err_payload["ok"] is False
    assert err_payload["error_code"] == "INVALID_INPUT"

    # gflow media --limit N --json
    fake_items = [
        MediaItem(id=f"m-{i}", project_id="proj-1", media_type="image", status="completed")
        for i in range(5)
    ]

    class _FakeMediaClient:
        async def __aenter__(self) -> _FakeMediaClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get_project_contents(self, project_id: str | None = None) -> ProjectContents:
            return ProjectContents(project_id="proj-1", media=fake_items, scenes=[])

    monkeypatch.setattr("gflow.cli.main.CliState.make_client", lambda self: _FakeMediaClient())
    res_media = runner.invoke(cli, ["media", "--limit", "2", "--json"])
    assert res_media.exit_code == 0, res_media.output
    media_data = json.loads(res_media.output)
    assert len(media_data["media"]) == 2
    assert [m["id"] for m in media_data["media"]] == ["m-0", "m-1"]


@pytest.mark.asyncio
async def test_login_via_browser_auto_prefers_chrome_and_falls_back_to_chromium(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DISPLAY", ":test")
    import sys
    import types

    from gflow.auth import login_via_browser
    from gflow.exceptions import GFlowError

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "gflow_home"))
    tried_channels: list[str | None] = []
    goto_timeouts: list[int | None] = []
    should_fail_goto = False

    class _FakePage:
        url = "https://flow.google.com/"

        def is_closed(self) -> bool:
            return False

        async def goto(self, url: str, *, wait_until: str = "load", timeout: int | None = None) -> None:
            goto_timeouts.append(timeout)
            if should_fail_goto:
                raise TimeoutError("Page.goto: Timeout 60000ms exceeded")

        async def evaluate(self, _script: str) -> str:
            return "SNlM0e_fake_token"

    class _FakeContext:
        def on(self, *args: Any) -> None:
            pass

        def __init__(self) -> None:
            self.pages = [_FakePage()]

        async def new_page(self) -> _FakePage:
            return self.pages[0]

        async def storage_state(self, *, path: str) -> None:
            Path(path).write_text('{"cookies":[],"origins":[]}', encoding="utf-8")

        async def close(self) -> None:
            return None

    class _FakeChromium:
        async def launch_persistent_context(self, **kwargs: Any) -> _FakeContext:
            ch = kwargs.get("channel")
            tried_channels.append(ch)
            if ch == "chrome":
                raise RuntimeError("Chrome executable not found")
            return _FakeContext()

    class _FakePlaywrightCM:
        async def __aenter__(self) -> Any:
            return types.SimpleNamespace(chromium=_FakeChromium())

        async def __aexit__(self, *args: Any) -> None:
            return None

    fake_pw_mod = types.ModuleType("playwright.async_api")
    fake_pw_mod.async_playwright = lambda: _FakePlaywrightCM()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_mod)

    saved = await login_via_browser(profile="default", browser_channel="auto", timeout_seconds=10)
    assert saved.exists()
    assert tried_channels == ["chrome", None]
    assert goto_timeouts == [60_000]

    # Navigation timeout raises a clean, retriable GFlowError
    should_fail_goto = True
    with pytest.raises(GFlowError) as exc_info:
        await login_via_browser(profile="default", browser_channel="chromium", timeout_seconds=10)
    assert exc_info.value.retriable is True
    assert "--fresh" in str(exc_info.value)


def test_recaptcha_resolves_headed_env_and_persistent_profile_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from gflow._recaptcha import RecaptchaTokenProvider, _persistent_profile_enabled

    storage = tmp_path / "storage_state.json"
    storage.write_text('{"cookies":[],"origins":[]}', encoding="utf-8")

    monkeypatch.delenv("GFLOW_HEADED", raising=False)
    monkeypatch.delenv("GFLOW_PERSISTENT_PROFILE", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    monkeypatch.setattr("gflow._recaptcha.sys.platform", "linux")
    from gflow._recaptcha import require_display
    from gflow.exceptions import ValidationError
    assert RecaptchaTokenProvider(storage)._headless is False
    with pytest.raises(ValidationError, match="No display"):
        require_display()
    assert _persistent_profile_enabled() is True

    monkeypatch.setenv("DISPLAY", ":0")
    p_linux_desktop = RecaptchaTokenProvider(storage)
    assert p_linux_desktop._headless is False
    monkeypatch.delenv("DISPLAY", raising=False)

    monkeypatch.setattr("gflow._recaptcha.sys.platform", "darwin")
    assert RecaptchaTokenProvider(storage)._headless is False

    monkeypatch.setattr("gflow._recaptcha.sys.platform", "win32")
    assert RecaptchaTokenProvider(storage)._headless is False

    monkeypatch.setenv("GFLOW_HEADED", "0")
    with pytest.raises(ValidationError, match="Headless mode"):
        RecaptchaTokenProvider(storage)

    monkeypatch.setattr("gflow._recaptcha.sys.platform", "linux")
    monkeypatch.setenv("GFLOW_HEADED", "1")
    monkeypatch.setenv("GFLOW_PERSISTENT_PROFILE", "0")
    p_headed = RecaptchaTokenProvider(storage)
    assert p_headed._headless is False
    assert _persistent_profile_enabled() is False





