"""One-command shots: at most one paid click, resumable, under a daily ceiling. Offline."""
from datetime import datetime
import json

from click.testing import CliRunner
import pytest

from gflow import _daily_budget, _extension_host, _pacing, _web_shoot
from gflow._batch import BatchStore
from gflow._batch_lock import BUSY, exclusive
from gflow._extension_generation import Shot
from gflow.cli.main import cli
from gflow.cli.web import _advice
from gflow.exceptions import CreditCapExceededError, GFlowError, ValidationError

PROJECT = "10000000-0000-4000-8000-000000000001"
MEDIA = "20000000-0000-4000-8000-000000000002"
EDITOR = "30000000-0000-4000-8000-000000000003"
TASK = dict(assets=["a.png"], duration=5, credits=15, prompt="A puppy waits")


def card(title, **extra):
    return dict(dict(title=title, media=None, complete=True, pending=False, failed=False,
                     player=False, download=False), **extra)


class Flow:
    """The page: every accepted click adds one card."""
    def __init__(self, downloads):
        self.cards, self.clicks, self.price, self.lost, self.downloads = [card("Old")], 0, 15, False, downloads
        self.settled, self.stopped = 0, False
        self.queue, self.prompt_ok, self.saves = [[card("A pup", pending=True)], [card("New")]], True, True

    def control(self, profile, project, action, **kw):
        if action == "results":
            if self.clicks > self.settled and self.queue:
                self.cards = self.queue.pop(0) + [card("Old")]
                self.settled += not self.queue
            return dict(results=self.cards)
        if action == "find":
            if not self.prompt_ok:
                raise ValidationError("mismatch")
            return dict(state="found", title=kw["title"], editor=EDITOR, media=None)
        assert (action, kw["editor"]) == ("editor-download", EDITOR)
        if self.saves:
            (self.downloads / f"{kw['title']}_{MEDIA[:8]}.mp4").write_text("clip")

    def request(self, *a, **kw):
        return dict(quote_id="q", estimated_credits=self.price)

    def generate(self, profile, project, **task):
        shot = Shot(profile, dict(task, project=project))

        def exchange():
            shot.reserve(task["credits"])
            shot.granted = True
            self.clicks += 1
            shot.note_click(stopped=self.stopped)
            if self.lost:
                raise OSError
            return dict(clicked=True)
        return shot.run(exchange)


@pytest.fixture
def flow(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GFLOW_CHROME_DOWNLOADS", str(tmp_path / "dl"))
    (tmp_path / "home").mkdir(mode=0o700)
    (tmp_path / "dl").mkdir()
    page = Flow(tmp_path / "dl")
    monkeypatch.setattr(_web_shoot, "bridge", page)
    monkeypatch.setattr(_web_shoot, "_verify", lambda *a: None)
    monkeypatch.setattr("gflow._storyboard._verify", lambda *a: None)
    monkeypatch.setattr(_web_shoot.time, "sleep", lambda s: None)
    _daily_budget.update(50)
    return page


def shoot(tmp_path, key="one", **changes):
    return _web_shoot.Shoot("demo", PROJECT, key, dict(TASK, **changes), tmp_path / f"{key}.mp4").run()


def accept(tmp_path, key="one"):
    job = _web_shoot.Shoot.saved_as("demo", PROJECT, key)
    return job.accept(_web_shoot.file_hash(tmp_path / f"{key}.mp4"))


def test_saved_clip_blocks_the_next_key_until_it_is_accepted(flow, tmp_path):
    result = shoot(tmp_path)
    assert result["status"] == "review"
    flow.queue = [[card("Next"), card("New")]] * 2
    with pytest.raises(GFlowError):
        shoot(tmp_path, "two")
    with pytest.raises(ValidationError, match="exact SHA-256"):
        _web_shoot.Shoot.saved_as("demo", PROJECT, "one").accept("0" * 64)
    assert flow.clicks == 1
    assert accept(tmp_path)["accepted"] and accept(tmp_path)["accepted"]


def test_accept_reports_a_lock_it_could_not_remove(flow, tmp_path, monkeypatch):
    shoot(tmp_path)
    with monkeypatch.context() as m:
        real = _web_shoot.Path.unlink

        def refuse(path, **kw):
            if path.name.endswith(".pending"):
                raise PermissionError
            real(path, **kw)
        m.setattr("pathlib.Path.unlink", refuse)
        with pytest.raises(GFlowError, match="still locked"):
            accept(tmp_path)
    assert accept(tmp_path)["accepted"]


def test_complete_shot_then_repeat_and_next_key(flow, tmp_path):
    result = shoot(tmp_path)
    assert result["media_prefix"] == MEDIA[:8] and (tmp_path / "one.mp4").read_text() == "clip"
    assert result["spent_today"] == 15 and result["remaining_today"] == 35
    assert shoot(tmp_path) == result and flow.clicks == 1
    accept(tmp_path)
    (flow.downloads / f"New_{MEDIA[:8]}.mp4").unlink()
    flow.queue = [[card("Next"), card("New")]] * 2
    shoot(tmp_path, "two")
    assert flow.clicks == 2, "a verified shot must not block the next key"


def test_lost_reply_resumes_without_a_second_click(flow, tmp_path):
    flow.lost = True
    with pytest.raises(GFlowError) as err:
        shoot(tmp_path)
    assert err.value.charged == "maybe" and flow.clicks == 1
    assert shoot(tmp_path)["title"] == "New" and flow.clicks == 1
    assert _daily_budget.status()["spent_today"] == 15


def test_unverified_result_stays_charged_and_blocks_new_keys(flow, tmp_path):
    flow.prompt_ok = False
    with pytest.raises(GFlowError) as err:
        shoot(tmp_path)
    assert err.value.charged == "maybe"
    with pytest.raises(GFlowError):
        shoot(tmp_path, "two")
    assert flow.clicks == 1 and not (tmp_path / "one.mp4").exists()


def test_only_one_new_file_with_the_card_title_is_accepted(flow, tmp_path):
    (flow.downloads / "Newer_20000000.mp4").write_text("other title")
    (flow.downloads / "New_1234.mp4").write_text("other name")
    with pytest.raises(ValidationError, match="do not identify"):
        _web_shoot._downloaded("New", None, _two(flow), None)
    assert _web_shoot._downloaded("New", MEDIA, set(), None)[0].name == f"New_{MEDIA[:8]}.mp4"


def _two(flow):
    for prefix in (MEDIA[:8], "abcdef01"):
        (flow.downloads / f"New_{prefix}.mp4").write_text("clip")
    return set()


def test_older_file_prefix_cannot_be_the_new_clip(flow):
    old = flow.downloads / f"New_{MEDIA[:8]}.mp4"
    old.write_text("old")
    (flow.downloads / f"New_{MEDIA[:8]} (1).mp4").write_text("old again")
    dispatched = old.stat().st_ctime_ns + 2 * 10**9
    with pytest.raises(ValidationError, match="do not identify"):
        _web_shoot._downloaded("New", None, {old}, dispatched)


def test_new_download_is_recognised_whatever_its_timestamp(flow):
    """Linux stamps files from a coarse clock that can lag time.time_ns()."""
    new = flow.downloads / f"New_{MEDIA[:8]}.mp4"
    new.write_text("clip")
    assert _web_shoot._downloaded("New", None, set(), new.stat().st_ctime_ns + 5 * 10**6)[0] == new


def test_no_clip_is_claimed_without_a_reported_click(flow, tmp_path):
    """Somebody else's identical prompt must not release this attempt's guard."""
    flow.stopped = True
    for _ in range(2):
        with pytest.raises(GFlowError, match="no confirmed click") as err:
            shoot(tmp_path)
        assert err.value.details["resume"] is False
    flow.stopped = False
    with pytest.raises(GFlowError):
        shoot(tmp_path, "two")
    assert flow.clicks == 1 and not list(tmp_path.glob("*.mp4"))


OLD, RETAKE, THIRD = (f"{n}0000000-0000-4000-8000-000000000009" for n in (4, 5, 6))


def pick(flow, monkeypatch):
    """Record which card each editor action names."""
    seen, real = [], flow.control

    def control(profile, project, action, **kw):
        if action != "results":
            seen.append((action, kw.pop("card", None)))
        return real(profile, project, action, **kw)
    monkeypatch.setattr(flow, "control", control)
    return seen


def shown(flow, *lists):
    """After the click the page shows these lists in turn, without adding older cards."""
    real, lists = flow.control, list(lists)

    def control(profile, project, action, **kw):
        if action == "results" and flow.clicks:
            return dict(results=lists.pop(0) if len(lists) > 1 else lists[0])
        return real(profile, project, action, **kw)
    flow.control = control


def test_retake_with_an_existing_title_is_claimed_by_id(flow, tmp_path, monkeypatch):
    flow.cards = [card("Old", media=OLD)]
    shown(flow, [card("Old", media=OLD)],
          [card("Old", media=RETAKE, pending=True), card("Old", media=OLD)],
          [card("Old", media=RETAKE), card("Old", media=OLD)])
    picked = pick(flow, monkeypatch)
    assert shoot(tmp_path)["title"] == "Old" and flow.clicks == 1
    assert picked == [("find", RETAKE), ("editor-download", RETAKE)]


def test_a_new_title_needs_no_id(flow, tmp_path, monkeypatch):
    picked = pick(flow, monkeypatch)
    shoot(tmp_path)
    assert picked == [("find", None), ("editor-download", None)]


@pytest.mark.parametrize("before,after", [
    ([None], [None, None]),  # the page shows no IDs at all
    ([OLD], [None, OLD]),  # the new card shows none
    ([None], [RETAKE, OLD]),  # the old card's ID loaded late, so either could be new
    ([OLD], [OLD, OLD]),
])
def test_same_title_without_proof_stops_early(flow, tmp_path, monkeypatch, before, after):
    flow.cards = [card("Old", media=m) for m in before]
    shown(flow, [card("Old", media=m) for m in after])
    naps = []
    monkeypatch.setattr(_web_shoot.time, "sleep", naps.append)
    with pytest.raises(GFlowError, match="nothing tells them apart") as err:
        shoot(tmp_path)
    assert flow.clicks == 1 and naps.count(_web_shoot.POLL_SECONDS) == 2
    assert err.value.charged == "maybe" and "by hand" in _advice(err.value)
    with pytest.raises(GFlowError, match="nothing tells them apart"):
        shoot(tmp_path)
    assert flow.clicks == 1 and not (tmp_path / "one.mp4").exists()


def test_two_new_cards_with_an_existing_title_stop(flow, tmp_path):
    flow.cards = [card("Old", media=OLD)]
    shown(flow, [card("Old", media=m) for m in (RETAKE, THIRD, OLD)])
    with pytest.raises(GFlowError, match="cannot be ruled out"):
        shoot(tmp_path)
    assert flow.clicks == 1


@pytest.mark.parametrize("before,after", [
    ([None], [OLD]),  # an ID that loads late
    ([OLD], [None]),
    ([OLD], [RETAKE]),  # an ID that changes while the count does not
])
def test_an_old_card_with_another_id_is_not_new(before, after):
    cards = [card("Old", media=m) for m in after]
    assert _web_shoot._sort_cards(cards, [["Old", m] for m in before]) == ([], False)


def test_a_shot_saved_with_titles_only_still_resumes(flow, tmp_path):
    flow.lost = True
    with pytest.raises(GFlowError):
        shoot(tmp_path)
    path = _web_shoot.Shoot.saved_as("demo", PROJECT, "one").path
    data = json.loads(path.read_text())
    path.write_text(json.dumps(dict(data, baseline=["Old"])))
    assert shoot(tmp_path)["title"] == "New" and flow.clicks == 1


def test_old_card_scrolling_into_view_is_not_the_result(flow, tmp_path):
    flow.queue = [[card("Old"), card("Older")]]
    with pytest.raises(GFlowError, match="cannot be ruled out"):
        shoot(tmp_path)


@pytest.mark.parametrize("where", ["publish", "close"])
def test_crash_windows_resume_without_a_click(flow, tmp_path, monkeypatch, where):
    def crash(*a, **kw):
        if where == "publish":
            publish(*a, **kw)
        raise KeyboardInterrupt
    publish = _web_shoot.publish
    with monkeypatch.context() as m:
        m.setattr("gflow._web_shoot.publish" if where == "publish" else "gflow._web_batch._finish", crash)
        with pytest.raises(KeyboardInterrupt):
            shoot(tmp_path)
            accept(tmp_path)
    shoot(tmp_path)
    assert flow.clicks == 1
    accept(tmp_path)
    (flow.downloads / f"New_{MEDIA[:8]}.mp4").unlink()
    flow.queue = [[card("Next"), card("New")]] * 2
    shoot(tmp_path, "two")
    assert flow.clicks == 2


def test_daily_limit_is_consistent_around_midnight(flow, monkeypatch):
    clock = iter([datetime(2026, 12, 23, 23, 58), datetime(2026, 12, 24, 0, 0)])
    _daily_budget._path().write_text(json.dumps(dict(cap=50, days={"2026-12-24": 50})))
    monkeypatch.setattr(_daily_budget, "_now", lambda: next(clock))
    _daily_budget.reserve(15)
    with pytest.raises(CreditCapExceededError):
        _daily_budget.reserve(15)
    assert json.loads(_daily_budget._path().read_text())["days"] == {"2026-12-23": 15, "2026-12-24": 50}
    monkeypatch.setattr(_daily_budget, "_now", lambda: datetime(2026, 12, 23, 23, 59, 30))
    with pytest.raises(ValidationError, match="midnight"):
        _daily_budget.reserve(15)


def test_limit_is_mandatory_and_not_raised_silently(flow):
    with pytest.raises(ValidationError, match="operator"):
        _daily_budget.update(51)
    assert _daily_budget.update(30)["daily_cap"] == 30
    assert _daily_budget.update(51, raise_cap=True)["daily_cap"] == 51
    _daily_budget._path().unlink()
    with pytest.raises(ValidationError, match="daily limit first"):
        flow.generate("demo", PROJECT, key="direct", cap=15, confirm=True, **TASK)
    assert flow.clicks == 0


@pytest.mark.parametrize("fresh", [[card("X"), card("Y")], [card("X", failed=True)]])
def test_ambiguous_or_failed_result_stops(flow, tmp_path, fresh):
    flow.queue = [fresh]
    with pytest.raises(GFlowError, match="cannot be ruled out"):
        shoot(tmp_path)


def test_nothing_is_submitted_on_price_change_pending_card_or_daily_limit(flow, tmp_path):
    flow.price = 16
    with pytest.raises(ValidationError, match="Price is 16"):
        shoot(tmp_path)
    flow.price = 15
    flow.cards = [card("Busy", pending=True)]
    with pytest.raises(ValidationError, match="still pending"):
        shoot(tmp_path)
    flow.cards = [card("Old")]
    _daily_budget.update(add=40)
    with pytest.raises(CreditCapExceededError, match="10 left"):
        shoot(tmp_path)
    assert flow.clicks == 0 and not BatchStore("demo", PROJECT, "one").path.exists()


def test_limit_is_checked_again_at_the_click(flow):
    """The host reserves right before the permit, so other callers share the ceiling."""
    _daily_budget.update(add=40)
    with pytest.raises(CreditCapExceededError):
        flow.generate("demo", PROJECT, key="direct", cap=15, confirm=True, **TASK)
    assert flow.clicks == 0


def test_changed_inputs_for_the_same_key_are_refused(flow, tmp_path):
    shoot(tmp_path)
    with pytest.raises(ValidationError, match="different shot"):
        shoot(tmp_path, prompt="Another")
    assert flow.clicks == 1


def test_damaged_daily_record_fails_closed(flow):
    _daily_budget._path().write_text("{")
    with pytest.raises(ValidationError, match="Unreadable"):
        _daily_budget.reserve(1)


def test_budget_command_and_shoot_needs_a_limit(flow, tmp_path):
    _daily_budget._path().unlink()

    def run(*args):
        res = CliRunner().invoke(cli, ["-p", "demo", "web", *args], input="A puppy waits\n")
        return res.exit_code, json.loads(res.output)
    run("bind", PROJECT)
    code, out = run("shoot", "--key", "k", "--asset", "a.png", "--duration", "5", "--credits", "15",
                    "--output", str(tmp_path / "k.mp4"), "--confirm")
    assert code == 2 and "daily limit" in out["message"]
    run("budget", "--set", "50")
    assert run("budget", "--add", "40")[1] == dict(daily_cap=50, spent_today=40, remaining_today=10)


def test_shot_waits_for_the_shared_slot_without_taking_it(flow, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(_web_shoot._pacing, "wait_for_slot", lambda check, **kw: seen.append((flow.clicks, kw)))
    shoot(tmp_path)
    assert seen == [(0, dict(take=False))]
    shoot(tmp_path)
    assert len(seen) == 1, "a resumed shot has nothing to send"


@pytest.fixture
def busy_page(flow, monkeypatch):
    """Send polls through the real client, so they meet the real local lock."""
    page = dict(flow=flow, polls=0)

    def client(profile, project, action, **kw):
        lock = _extension_host.address().with_name("quote-request")
        wait = _extension_host.BUSY_WAIT if action in _extension_host.READ_ONLY else 0
        page["polls"] += flow.clicks
        page.get("before", lambda: None)()
        with exclusive(lock, message=_extension_host.BUSY_MESSAGE, wait=wait):
            return Flow.control(flow, profile, project, action, **kw)
    monkeypatch.setattr(flow, "control", client)
    return page


def hold():
    held = exclusive(_extension_host.address().with_name("quote-request"))
    held.__enter__()
    return lambda: held.__exit__(None, None, None)


def test_a_poll_outlasts_another_command(busy_page, tmp_path, monkeypatch):
    from gflow import _batch_lock
    release, naps = [], []

    def before():
        if busy_page["polls"] == 1 and not naps:
            release.append(hold())

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            release.pop()()
    busy_page["before"] = before
    monkeypatch.setattr(_batch_lock.time, "sleep", lambda s: nap(s) if release else None)
    assert shoot(tmp_path)["status"] == "review"
    assert len(naps) == 3 and busy_page["flow"].clicks == 1


def test_a_lock_held_past_the_wait_is_a_local_error_and_resumes(busy_page, tmp_path, monkeypatch):
    monkeypatch.setattr(_extension_host, "BUSY_WAIT", 0)
    release = []
    busy_page["before"] = lambda: release.append(hold()) if busy_page["polls"] == 1 and not release else None
    with pytest.raises(GFlowError, match="Another local gflow command") as err:
        shoot(tmp_path)
    assert err.value.details["cause"] == BUSY and "Batch" not in str(err.value)
    assert (err.value.charged, err.value.next_action) == ("maybe", "wait")
    assert _advice(err.value) == "wait, then rerun the same command"
    release[0]()
    assert shoot(tmp_path)["status"] == "review" and busy_page["flow"].clicks == 1


def test_a_busy_daily_record_names_itself(flow):
    with exclusive(_daily_budget._path()), pytest.raises(GFlowError, match="daily credit record") as err:
        _daily_budget.reserve(15)
    assert err.value.next_action == "wait" and _daily_budget.status()["spent_today"] == 0


@pytest.mark.parametrize("error,expected", [
    (_pacing.too_soon(12), "wait, then rerun"),
    (_pacing.contention(), "wait, then rerun"),
    (ValidationError("price"), "check Flow by hand"),
])
def test_only_a_spacing_refusal_advises_waiting(error, expected):
    assert expected in _advice(error)
