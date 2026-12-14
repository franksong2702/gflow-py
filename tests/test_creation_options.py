"""Synthetic catalogs only. No account, browser or external requests."""
import json
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from fastmcp.exceptions import ToolError

from gflow.capabilities import capabilities
from gflow.exceptions import RiskChallengedError
from gflow.mcp.server import create_server
from gflow.preflight import preflight_steps
from gflow.types import AccountCredits, MediaItem, ModelVariant


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request",
                        AsyncMock(side_effect=AssertionError("network")))


def model(key, price=3, enabled=True):
    kind = "image" if key.startswith("BELUGA") else "video"
    return ModelVariant(key, "fake", "Fake", kind, enabled=enabled,
                        credits_by_tier={} if price is None else {1: price, 2: 50})


def step(**kwargs):
    return {"op": "generate_video", "prompt": "private", **kwargs}


def options(row):
    return {r["model"]: r for r in row["options"]}


async def test_offline_options_use_same_duration_and_never_open_client():
    factory = Mock(side_effect=AssertionError("session opened"))
    server = create_server(client_factory=factory)
    discover = (await server.get_tool("flow_capabilities")).fn
    check = (await server.get_tool("flow_preflight")).fn
    for inputs in ({"start_frame": "frame"}, {"refs": ["frame"]}):
        shot = step(model="lite", duration=6, **inputs)
        r = await discover(kind="video", step=shot)
        assert r == await check(steps=[shot], offline=True)
        row = r["steps"][0]
        choices = options(row)
        assert not row["ok"] and not choices["lite"]["compatible"]
        assert choices["lite"]["errors"] and choices["omni"]["duration_seconds"] == 6
        assert choices["omni"]["estimated_credits"] is None and row["quote_id"] is None
    r = await discover(step=step(model="fast"))
    assert options(r["steps"][0])["omni"]["duration_seconds"] == 8
    assert not options((await discover(step=step()))["steps"][0])["fast"]["compatible"]
    factory.assert_not_called()


def test_limits_and_discovery_are_explicit():
    rows = capabilities()["capabilities"]
    image = next(r for r in rows if r["model"] == "3")["implemented"]
    assert image["max_references"] == 14 and not image["native_resolution_selector"]
    video = next(r for r in rows if r["model"] == "omni" and r["mode"] == "REFERENCES")["implemented"]
    assert {"16:9", "9:16"} <= set(video["aspect_ratios"])
    assert "720p" in video["resolution_inputs"] and video["max_references"] == 3
    for n in (14, 15):
        row = preflight_steps([step(op="generate_image", refs=["a"]*n)], compare_models=True)["steps"][0]
        assert options(row)["3"]["compatible"] == row["ok"] == (n == 14)


@pytest.fixture
def endpoint():
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get_credits = AsyncMock(return_value=AccountCredits(100, 100, service_tier=1, paygate_tier=2))
    client.list_models = AsyncMock(return_value=[model("macaron_cookie_t2v_4s")])
    for op in ("generate_image", "generate_video", "extend_video", "edit_video"):
        setattr(client, op, AsyncMock(return_value=[MediaItem("mid", "proj", status="running")]))
    client.poll_media = AsyncMock(return_value=[MediaItem("mid", "proj", image_url="https://example.org/a")])
    server = create_server(client_factory=lambda: client)

    async def call(name, **args):
        return await (await server.get_tool("flow_" + name)).fn(**args)

    return client, call


async def test_compare_reads_once_and_never_writes(endpoint):
    client, call = endpoint
    client.list_models.return_value = [model("macaron_cookie_t2v_8s_portrait", 7),
                                      model("macaron_cookie_t2v_8s", 1)]
    r = await call("capabilities", step=step(model="fast", aspect_ratio="9:16"), offline=False)
    row = r["steps"][0]
    assert not row["ok"] and row["catalog_status"] == "not_listed"
    other = options(row)["omni"]
    assert other["compatible"] and other["estimated_credits"] == 7
    assert "private" not in json.dumps(r)
    client.get_credits.assert_awaited_once()
    client.list_models.assert_awaited_once()
    client.generate_video.assert_not_called()


@pytest.mark.parametrize("price,enabled,params", [
    (4, True, {}), (2, True, {}), (None, True, {}), (3, False, {}), (3, None, {}),
    (3, True, {"aspect_ratio": "9:16"}), (3, True, {"duration_seconds": 8}),
    (3, True, {"resolution": "360p"}),
])
async def test_stale_quote_stops_before_submission(endpoint, price, enabled, params):
    client, call = endpoint
    row = (await call("preflight", steps=[step()]))["steps"][0]
    assert row["estimated_credits"] == 3 and row["quote_id"]
    client.list_models.return_value = [model("macaron_cookie_t2v_4s", price, enabled)]
    with pytest.raises(ToolError) as err:
        await call("generate_video", project_id="proj", prompt="private",
                   expected_quote=row["quote_id"], max_credits=100, **params)
    payload = json.loads(str(err.value))["error"]
    assert payload["charged"] == "no" and payload["details"]["reason"] == "quote_changed"
    client.generate_video.assert_not_called()
    assert not (await call("scheduler_status"))["pending_outputs"]


@pytest.mark.parametrize("shot,key,args", [
    (step(), "macaron_cookie_t2v_4s", {}),
    (step(op="generate_image", refs=["img"]), "BELUGA_THINKING_MED", {"reference_media_ids": ["img"]}),
    (step(start_frame="img", duration=15), "macaron_cookie_i2v_15s",
     {"start_frame_media_id": "img", "duration_seconds": 15}),
    (step(op="extend_video", video_media_id="v"), "macaron_cookie_extend_8s", {"video_media_id": "v"}),
])
async def test_matching_quote_and_replay(endpoint, shot, key, args):
    client, call = endpoint
    client.list_models.return_value = [model(key, 0)]
    row = (await call("preflight", steps=[shot]))["steps"][0]
    assert row["quote_id"] and row["estimated_credits"] == 0
    for _ in range(2):
        r = await call(shot["op"], project_id="proj", prompt="private", max_credits=0,
                       expected_quote=row["quote_id"], idempotency_key="one", **args)
        assert r["status"] == "completed"
    assert client.list_models.await_count == client.get_credits.await_count == 2
    getattr(client, shot["op"]).assert_awaited_once()


async def test_risk_during_refresh_stops(endpoint):
    client, call = endpoint
    row = (await call("preflight", steps=[step()]))["steps"][0]
    client.list_models.side_effect = RiskChallengedError("stop")
    with pytest.raises(ToolError, match="RISK_CHALLENGED"):
        await call("generate_video", prompt="private", expected_quote=row["quote_id"])
    client.generate_video.assert_not_called()
    assert (await call("scheduler_status"))["paused_reason"]


@pytest.mark.parametrize("price,enabled,tier", [(None, True, 1), (3, None, 1), (3, True, None)])
async def test_no_confirmable_quote_when_evidence_is_missing(endpoint, price, enabled, tier):
    client, call = endpoint
    client.list_models.return_value = [model("macaron_cookie_t2v_4s", price, enabled)]
    client.get_credits.return_value = AccountCredits(20, 20, service_tier=tier)
    row = (await call("preflight", steps=[step()]))["steps"][0]
    assert row["quote_id"] is None and not options(row)["omni"]["quotable"]
    client.generate_video.assert_not_called()


async def test_changed_key_at_same_price_is_rejected(endpoint):
    client, call = endpoint
    shot = step(aspect_ratio="9:16")
    row = (await call("preflight", steps=[shot]))["steps"][0]
    assert row["quote_id"] and row["model_key"] == "macaron_cookie_t2v_4s"
    client.list_models.return_value = [model("macaron_cookie_t2v_4s_portrait")]
    with pytest.raises(ToolError, match="quote_changed"):
        await call("generate_video", prompt="private", aspect_ratio="9:16", expected_quote=row["quote_id"])
    client.generate_video.assert_not_called()


async def test_mcp_schema_passes_expected_quote_without_new_tools(endpoint):
    client, _ = endpoint
    server = create_server(client_factory=lambda: client)
    result = await server.call_tool("flow_preflight", {"steps": [step()]})
    row = result.structured_content["steps"][0]
    client.list_models.return_value = []
    with pytest.raises(ToolError, match="quote_changed"):
        await server.call_tool("flow_generate_video", {"prompt": "private", "expected_quote": row["quote_id"]})
    client.generate_video.assert_not_called()


@pytest.mark.parametrize("checked", [False, True])
async def test_quote_observation_is_scoped_to_mcp_submission(endpoint, checked):
    from gflow._observe import quote_checked

    client, call = endpoint
    observed = []
    def capture(*args, **kwargs):
        observed.append(quote_checked.get())
        return [MediaItem("mid", "proj", status="running")]
    client.generate_video.side_effect = capture
    quote = (await call("preflight", steps=[step()]))["steps"][0]["quote_id"]
    assert quote
    await call("generate_video", project_id="proj", prompt="private",
               expected_quote=quote if checked else None)
    assert observed == [checked] and quote_checked.get() is None


@pytest.mark.parametrize("field,value,mode,seconds", [
    ("start_frame", "frame", "START_FRAME", [4, 6, 8]),
    ("refs", ["ingredient"], "REFERENCES", [8]),
])
def test_documented_lite_duration_is_separate_from_client_support(field, value, mode, seconds):
    report = preflight_steps([step(duration=6, **{field: value})], compare_models=True)
    lite = options(report["steps"][0])["lite"]
    assert report["documentation"] == capabilities()["documentation"]
    assert lite["mode"] == mode and lite["duration_seconds"] == 6
    assert lite["documented"]["seconds"] == seconds
    assert lite["client_seconds"] == [8]
    assert not lite["compatible"] and lite["next_action"] == "review_exclusion"
    assert lite["price_rank"] is lite["credits_per_output"] is None
    assert "catalog_read_at" not in report


async def test_rank_one_replacement_with_count_and_budget(endpoint):
    client, call = endpoint
    client.list_models.return_value = [
        model("macaron_cookie_r2v_8s", 5), model("veo_3_1_r2v_lite", 2),
        model("veo_3_1_r2v_fast_landscape_ultra", 0, enabled=False),
        model("BELUGA_THINKING_MED", 3),
    ]
    shot = step(duration=8, refs=["private-id"], count=2)
    plan = [step(op="generate_image"), shot]
    r = await call("preflight", steps=plan, max_credits=7)
    assert not r["ok"] and r["total_known_credits"] == 13 and r["catalog_read_at"]
    row = r["steps"][1]
    assert row["model_key"] == "macaron_cookie_r2v_8s"
    opts = options(row)
    lite = opts["lite"]
    assert lite["price_rank"] == 1 and lite["reference_count"] == 1
    assert lite["credits_per_output"] == 2 and lite["estimated_credits"] == 4
    assert lite["plan_estimated_credits"] == 7 and lite["plan_budget_status"] == "within_budget"
    assert lite["next_action"] == "preflight_choice"
    assert opts["omni"]["price_rank"] == 2 and opts["omni"]["next_action"] == "reduce_cost"
    assert opts["fast"]["price_rank"] is None and not opts["fast"]["compatible"]
    assert "private" not in json.dumps(r)
    assert client.list_models.await_count == client.get_credits.await_count == 1
    client.generate_video.assert_not_called()
    client.generate_image.assert_not_called()


@pytest.mark.parametrize("prices", [[{}], [{2: 5}], [{1: 2}, {1: 3}]])
async def test_no_confirmed_price_for_missing_tier_or_conflicting_rows(endpoint, prices):
    client, call = endpoint
    key = "macaron_cookie_t2v_4s"
    client.list_models.return_value = [ModelVariant(key, "fake", "Fake", "video", enabled=True,
                                                  credits_by_tier=p) for p in prices]
    row = (await call("preflight", steps=[step()]))["steps"][0]
    o = options(row)["omni"]
    assert row["quote_id"] is None and o["price_rank"] is None and not o["quotable"]
    assert o["next_action"] == "verify_access_or_price"
    if prices == [{}]:
        assert o["estimated_credits"] is None
    else:
        assert o["estimated_credits"] > 0  # conservative cap estimate remains available


async def test_unknown_other_step_blocks_plan_total_without_hiding_comparable_prices(endpoint):
    client, call = endpoint
    client.list_models.return_value = [model("macaron_cookie_t2v_4s", 0), model("BELUGA_THINKING_MED", None)]
    r = await call("preflight", steps=[step(), step(op="generate_image")], max_credits=0)
    o = options(r["steps"][0])["omni"]
    assert o["price_rank"] == 1 and o["credits_per_output"] == 0
    assert o["plan_estimated_credits"] is None and o["next_action"] == "check_plan"


@pytest.mark.parametrize("aspect,suffix", [("16:9", ""), ("9:16", "_portrait")])
async def test_requote_selected_alternative_matches_dispatch(endpoint, aspect, suffix):
    client, call = endpoint
    key = "macaron_cookie_i2v_6s" + suffix
    client.list_models.return_value = [model(key, 4)]
    shot = step(model="lite", start_frame="frame", aspect=aspect, duration=6)
    failed = await call("preflight", steps=[shot])
    assert not failed["ok"]
    o = options(failed["steps"][0])["omni"]
    assert o["aspect_ratio"] == aspect and o["model_key"] == key and o["price_rank"] == 1
    selection = dict(shot, model=o["model"])
    r = await call("preflight", steps=[selection], max_credits=4)
    await call("generate_video", prompt="private", model=o["model"], start_frame_media_id="frame",
               aspect_ratio=o["aspect_ratio"], resolution=o["resolution"], duration_seconds=o["duration_seconds"],
               expected_quote=r["steps"][0]["quote_id"], max_credits=4, wait=False)
    args = client.generate_video.await_args.kwargs
    assert args["duration_seconds"] == 6 and args["aspect_ratio"] == aspect and args["model"] == "omni"
    assert args["start_frame"] == "frame"


@pytest.mark.parametrize("tier,paygate,duration,valid", [(1, 2, 15, True), (1, 1, 11, False),
                                                         (None, None, 11, False), (1, 1, 10, True)])
def test_options_respect_omni_entitlement(tier, paygate, duration, valid):
    row = preflight_steps([step(duration=duration)], service_tier=tier, paygate_tier=paygate,
                          require_plan=True, compare_models=True)["steps"][0]
    assert options(row)["omni"]["compatible"] == row["ok"] == valid


async def test_discovery_budget_and_ambiguous_input(endpoint):
    client, call = endpoint
    r = await call("capabilities", step=step(), max_credits=2, offline=False)
    assert not r["ok"] and options(r["steps"][0])["omni"]["plan_budget_status"] == "over_budget"
    unclear = await call("capabilities", step=step(image="private"))
    assert not unclear["ok"] and "start_frame" in unclear["steps"][0]["errors"][0]["message"]
    assert not any(o["compatible"] for o in unclear["steps"][0]["options"])
    broken = await call("preflight", steps=[step(start_frame="$unknown")])
    assert not broken["ok"] and not broken["steps"][0]["options"]
    client.generate_video.assert_not_called()


async def test_known_subtotal_alone_exceeds_cap_with_unknown_other_step(endpoint):
    client, call = endpoint
    client.list_models.return_value = [model("macaron_cookie_t2v_4s", 4), model("BELUGA_THINKING_MED", None)]
    report = await call("preflight", steps=[step(count=2), step(op="generate_image")], max_credits=7)
    assert report["budget"]["status"] == "over_budget"
    candidate = options(report["steps"][0])["omni"]
    assert candidate["plan_estimated_credits"] is None
    assert candidate["plan_budget_status"] == "over_budget"
    assert candidate["next_action"] == "reduce_cost"


@pytest.mark.parametrize("reverse", [False, True])
async def test_zero_cost_ties_and_replacement_of_unlisted_original(endpoint, reverse):
    client, call = endpoint
    catalog = [model("macaron_cookie_t2v_8s", 0), model("veo_3_1_t2v_lite", 0),
               model("veo_3_1_t2v", 3), model("BELUGA_THINKING_MED", 2)]
    client.list_models.return_value = list(reversed(catalog)) if reverse else catalog
    report = await call("preflight", steps=[step(op="generate_image", count=2), step(model="fast")], max_credits=4)
    assert not report["ok"] and report["steps"][1]["catalog_status"] == "not_listed"
    opts = options(report["steps"][1])
    assert [opts[k]["price_rank"] for k in ("omni", "lite", "quality", "fast")] == [1, 1, 2, None]
    assert opts["omni"]["plan_estimated_credits"] == 4
    assert opts["lite"]["plan_budget_status"] == "within_budget"
    assert opts["quality"]["plan_budget_status"] == "over_budget"


@pytest.mark.parametrize("end", [None, 7, 12, 13, 17])
@pytest.mark.parametrize("res", ["360p", "720p"])
def test_edit_scalar_is_not_a_total(end, res):
    key = "macaron_cookie_edit" + ("_360p" if res == "360p" else "")
    shot = step(op="edit_video", video_media_id="v", start_time_seconds=2,
                end_time_seconds=end, resolution=res, count=2)
    result = preflight_steps([shot], models=[model(key)], service_tier=1, paygate_tier=2,
                             max_credits=100, compare_models=True)
    row = result["steps"][0]
    assert row["ok"] and result["budget"]["status"] == "unverifiable"
    assert row["quote_id"] is None and row["estimated_credits"] is None
    assert all(o["price_rank"] is None for o in row["options"])


async def test_stale_edit_quote_cannot_dispatch(endpoint):
    client, call = endpoint
    client.list_models.return_value = [model("macaron_cookie_edit", 0)]
    with pytest.raises(ToolError, match="quote_changed"):
        await call("edit_video", project_id="proj", prompt="edit", video_media_id="v",
                   end_time_seconds=9, expected_quote="0" * 64)
    client.edit_video.assert_not_called()


@pytest.mark.parametrize("aspect", ["16:9", "9:16"])
@pytest.mark.parametrize("resolution", ["360p", "720p", "1080p", "4k"])
def test_rank_only_native_sizes(aspect, resolution):
    keys = {"macaron_cookie_t2v_8s", "veo_3_1_t2v_lite"}
    def check():
        return preflight_steps([step(duration=8, aspect=aspect, resolution=resolution)],
                               models=[model(k) for k in keys], valid_keys={"video": keys},
                               service_tier=1, compare_models=True)["steps"][0]
    row = check()
    assert row["ok"] == (resolution == "720p")
    assert all((o["price_rank"] is not None) == (resolution == "720p" and o["model"] in {"lite", "omni"})
               for o in row["options"])
    keys.add("macaron_cookie_t2v_8s_360p")
    if resolution == "360p":
        assert options(check())["omni"]["price_rank"] == 1
        assert options(check())["lite"]["price_rank"] is None


@pytest.mark.parametrize("key,seconds", [
    ("macaron_cookie_t2v_8s", 5), ("macaron_cookie_i2v_8s", 8),
    ("macaron_cookie_t2v_8s_portrait", 8), ("macaron_cookie_t2v_8s_360p", 8),
    ("veo_3_1_t2v_5s", 8), ("unknown_key", 8), ("veo_3_1_t2v_lite", 5), ("veo_3_1_r2v_lite", 8),
])
def test_raw_video_shape_must_match(key, seconds):
    result = preflight_steps([step(model=key, duration=seconds)], service_tier=1,
                             models=[model(key)], valid_keys={"video": {key}})
    assert not result["ok"] and result["steps"][0]["quote_id"] is None


def test_aliases_with_same_ingredient_key_are_disclosed():
    key = "veo_3_1_r2v_fast_landscape_ultra"
    result = preflight_steps([step(duration=8, refs=["still"], model="fast")],
                             models=[model(key)], service_tier=1, compare_models=True)
    choices = options(result["steps"][0])
    assert choices["fast"]["same_key_as"] == ["quality"]
    assert choices["quality"]["same_key_as"] == ["fast"]
    assert choices["quality"]["price_rank"] == choices["fast"]["price_rank"] == 1
