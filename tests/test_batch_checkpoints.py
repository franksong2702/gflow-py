import pytest

from gflow.exceptions import GFlowError, NotFoundError, ValidationError
from gflow.mcp._batch import BatchStore, plan_steps, revise
from gflow.mcp.server import create_server


def plan(prompt="private description"):
    return plan_steps([
        dict(op="generate_image", step_id="key", prompt=prompt),
        dict(op="generate_video", step_id="clip", prompt="move", start_frame="$prev"),
        dict(op="generate_image", step_id="other", prompt="independent"),
    ])


async def test_offline_restart_and_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    store = BatchStore("work", "project", "../opaque-key")
    record = revise(plan(), None)
    record["steps"][0].update(status="completed", job_id="job1", media_ids=["m"])
    store.save(record)
    assert "private description" not in store.path.read_text()
    assert "opaque-key" not in str(store.path)
    assert store.path.stat().st_mode & 0o077 == 0
    server = create_server(profile="work", client_factory=lambda: pytest.fail("network"))
    status = (await server.get_tool("flow_batch_status")).fn
    result = await status(project_id="project", batch_key="../opaque-key")
    assert result["current_step"] == "clip"
    assert result["steps"][0]["media_ids"] == ["m"]
    for profile, project in [("work", "elsewhere"), ("other", "project")]:
        with pytest.raises(NotFoundError):
            BatchStore(profile, project, "../opaque-key").status()
    store.path.write_text("{}")
    with pytest.raises(GFlowError, match="unreadable"):
        store.load()


def test_targeted_revision_and_stale_writers():
    record = revise(plan(), None)
    for step in record["steps"]:
        step.update(status="completed", media_ids=["asset"])
    with pytest.raises(ValidationError):
        revise(plan("edit"), record)
    updated = revise(plan("edit"), record, 1)
    assert [r["status"] for r in updated["steps"]] == ["pending", "pending", "completed"]
    assert updated["steps"][2]["media_ids"] == ["asset"]
    with pytest.raises(ValidationError):
        revise(plan(), updated, 1)
    updated["steps"][0]["status"] = "uncertain"
    with pytest.raises(ValidationError):
        revise(plan(), updated, 2)


@pytest.mark.parametrize("extra", [{"base_image": "$later"}, {"path": "/tmp"}, {"step_id": "prev"}, {"count": True}])
def test_reject_invalid_steps(extra):
    with pytest.raises(ValidationError):
        plan_steps([{**dict(op="generate_image", step_id="img", prompt="p"), **extra}])


def test_legacy_implicit_duration_can_recover_without_repricing_new_jobs():
    step = dict(op="generate_video", step_id="clip", prompt="move")
    old = revise(plan_steps([dict(step, duration=8)]), None)
    old["steps"][0].update(status="running", media_ids=["video"])
    assert revise(plan_steps([step], old), old) is old
    explicit = plan_steps([dict(step, duration=4)], old)
    assert explicit == plan_steps([step])
    with pytest.raises(ValidationError):
        revise(explicit, old)
    with pytest.raises(ValidationError):
        revise(plan_steps([dict(step, prompt="changed")], old), old)
