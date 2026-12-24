"""Desktop Chrome, isolated disposable browser context, no real media or account."""
import base64
import hashlib
import os
from pathlib import Path

import pytest
import pytest_asyncio
from playwright.async_api import async_playwright

from gflow import _web_batch
from gflow._batch import BatchStore
from gflow._batch_engine import run
from gflow._batch_lock import exclusive
from gflow._extension_page import ExtensionPage
from gflow._mcp_pause import PauseStore
from gflow._web_batch import WebDriver
from gflow.exceptions import GFlowError, RiskChallengedError
from test_web_batch import STEP, START, END, MID

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("GFLOW_TEST_EXTENSION_DOM") != "1", reason="Opt-in isolated Chrome")]
HTML = (Path(__file__).parent / "fixtures/web/portrait.html").read_text()
DATA = b"offline transport sentinel, not media"
IMAGE = dict(step_id="still", op="generate_image", model="3", aspect_ratio="9:16",
             refs=[START, END], prompt="fixture\nsecond line")
SINGLE = {**STEP, "duration": 13}
del SINGLE["end_frame"]


@pytest_asyncio.fixture
async def scene(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    blocked = []

    async def deny(route):
        blocked.append(True)
        await route.abort()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=True,
                                          args=["--use-mock-keychain", "--disable-background-networking"])
        try:
            ctx = await browser.new_context(offline=True, service_workers="block")
            await ctx.route("**/*", deny)
            tab = await ctx.new_page()
            tab.set_default_timeout(2000)
            await tab.set_content(HTML)
            await tab.evaluate("ids => assets(ids)", [END, START])
            yield tab, BatchStore("test", "project", "shot")
            assert not blocked
        finally:
            await browser.close()


async def advance(scene, step=STEP, price=30, resume=False, driver=None, cap=None):
    tab, store = scene
    with exclusive(store.path):
        return await run(WebDriver(driver or ExtensionPage(tab, store), price), store, "project",
                         [step], resume, None, price if cap is None else cap)


async def seed(tab, video=True, **extra):
    mime = "video/mp4" if video else "image/png"
    await tab.evaluate("out => { window.output=out }", {
        "id": MID, "video": video, "sha": hashlib.sha256(DATA).hexdigest(),
        "url": f"data:{mime};base64," + base64.b64encode(DATA).decode(), **extra})


@pytest.mark.parametrize("step,price", [(IMAGE, 0), (SINGLE, 48), (STEP, 30)])
async def test_real_dom_and_download(scene, monkeypatch, step, price):
    tab, store = scene
    video = step is not IMAGE
    await seed(tab, video)
    state = await advance(scene, step, price)
    assert state["status"] == "running" and state["budget"]["estimated_committed"] == price
    assert store.load()["steps"][0]["media_ids"] == [MID]
    assert step["prompt"] not in store.path.read_text()
    await advance(scene, step, price, True)
    await tab.evaluate("finish()")
    await advance(scene, step, price, True)
    assert store.load()["steps"][0]["phase"] == "download_pending"
    # No material is generated. Stub only the codec probe, keep real byte/hash checks.
    def probe(path, seconds):
        assert path.read_bytes() == DATA and seconds == step.get("duration")
    monkeypatch.setattr(_web_batch, "_verify", probe)
    for _ in range(2):
        assert (await advance(scene, step, price, True))["status"] == "completed"
    dest = store.path.with_suffix(".mp4" if video else ".png")
    assert dest.read_bytes() == DATA
    dest.unlink()
    await advance(scene, step, price, True)
    assert dest.read_bytes() == DATA
    assert await tab.evaluate("requests.length") == 1
    assert await tab.evaluate("requests[0].at(-1)") == step["prompt"]
    assert (await tab.evaluate("requests[0].slice(4,-1).map(slot=>slot[1])")) == (
        [START] if step is SINGLE else [START, END])


@pytest.mark.parametrize("case", ["lost", "duplicate", "existing", "risk", "changed", "pause"])
async def test_no_second_click(scene, case):
    tab, store = scene
    await seed(tab, lost=case == "lost")
    if case == "existing":
        await tab.evaluate("id=>document.querySelector('article').dataset.result=id", MID)
    if case in ("risk", "duplicate"):
        await tab.evaluate("""mode=>document.querySelector('#send').addEventListener('click',e=>{
          if (mode==='risk') document.body.insertAdjacentHTML('beforeend','<p role="alert">RISK_CHALLENGED</p>');
          else e.target.dispatchEvent(new CustomEvent('local-receipt',{detail:output.id}));
        })""", case)

    class Interrupt(ExtensionPage):
        async def click(self, expected):
            assert self.store.load()["steps"][0]["status"] == "uncertain"
            assert self.store.load()["budget"]["estimated_committed"] == 30
            if case == "changed":
                await tab.evaluate("document.querySelector('textarea').value='edited'")
            if case == "pause":
                PauseStore("test").record("quota")
            return await super().click(expected)

    with pytest.raises(RiskChallengedError if case == "risk" else GFlowError):
        await advance(scene, driver=Interrupt(tab, store))
    assert store.status()["status"] == "uncertain"
    if case == "risk":
        assert PauseStore("test").active() == "risk"
    for resume in (True, False):
        assert (await advance(scene, resume=resume))["status"] == "uncertain"
    assert await tab.evaluate("requests.length") == (0 if case in ("changed", "pause") else 1)
    assert not store.load()["steps"][0]["media_ids"]


async def test_no_over_budget_or_foreign_download(scene):
    tab, store = scene
    await seed(tab, sha="0"*64)
    with pytest.raises(GFlowError):
        await advance(scene, cap=29)
    assert not store.load() and not await tab.evaluate("requests")
    assert not await tab.locator("textarea").input_value()
    assert not await tab.locator('img[alt="素材图片"]').count()
    await advance(scene)
    await tab.evaluate("finish()")
    await advance(scene, resume=True)
    assert (await advance(scene, resume=True))["status"] == "uncertain"
    assert not store.path.with_suffix(".mp4").exists()
    assert await tab.evaluate("requests.length") == 1


async def test_interrupted_download_survives_new_page(scene, monkeypatch):
    tab, store = scene
    await seed(tab)
    await advance(scene)
    await tab.evaluate("finish()")
    await advance(scene, resume=True)

    class Interrupted(ExtensionPage):
        async def download(self, receipt, destination):
            destination.write_bytes(b"partial")
            raise TimeoutError

    with pytest.raises(GFlowError):
        await advance(scene, resume=True, driver=Interrupted(tab, store))
    assert store.load()["steps"][0]["phase"] == "download_pending"
    assert not list(store.path.parent.glob("*.mp4"))
    assert await tab.evaluate("requests.length") == 1
    # Recreate only the bound output, with no composer, gallery or submit control.
    markup = await tab.locator("article[data-result]").evaluate("el=>el.outerHTML")
    ctx = tab.context
    await tab.close()
    fresh = await ctx.new_page()
    fresh.set_default_timeout(2000)
    await fresh.set_content('<h1 data-project="project">offline</h1>' + markup)
    await fresh.evaluate("() => {document.querySelector('button').onclick=()=>document.querySelector('a').hidden=false}")
    monkeypatch.setattr(_web_batch, "_verify", lambda path, seconds: None)
    assert (await advance((fresh, store), resume=True))["status"] == "completed"
    assert store.path.with_suffix(".mp4").read_bytes() == DATA
    assert store.load()["budget"]["estimated_committed"] == 30


async def test_resume_after_receipt_before_checkpoint(scene, monkeypatch):
    tab, store = scene
    await seed(tab)
    original = store.save

    def fail(record, **kwargs):
        if record["steps"][0]["status"] == "running":
            raise OSError("simulated checkpoint failure")
        original(record, **kwargs)

    monkeypatch.setattr(store, "save", fail)
    with pytest.raises(GFlowError):
        await advance(scene)
    monkeypatch.setattr(store, "save", original)
    assert (await advance(scene))["status"] == "uncertain"
    assert not store.load()["steps"][0]["media_ids"]
    state = await advance(scene, resume=True)
    assert state["status"] == "running"
    assert store.load()["steps"][0]["media_ids"] == [MID]
    assert state["budget"]["estimated_committed"] == 30
    assert await tab.evaluate("requests.length") == 1


async def test_pause_during_page_action_is_not_a_draft_error(scene):
    tab, store = scene

    class Paused(ExtensionPage):
        def _permit(self):
            PauseStore("test").record("risk")
            return super()._permit()

    with pytest.raises(RiskChallengedError):
        await advance(scene, driver=Paused(tab, store))
    assert not store.load() and not await tab.evaluate("requests")


async def test_rejection_does_not_clear_other_edits(scene):
    tab, store = scene

    class Edited(ExtensionPage):
        async def discard(self):
            await tab.locator("textarea").fill("unrelated edit")
            await super().discard()

    with pytest.raises(GFlowError):
        await advance(scene, driver=Edited(tab, store), price=27)
    assert not store.load() and not await tab.evaluate("requests")
    assert await tab.locator("textarea").input_value() == "unrelated edit"


async def test_rich_text_editor_and_existing_gallery_id(scene):
    tab, store = scene
    await seed(tab, id="10000000-0000-4000-8000-000000000009")
    await tab.evaluate("""() => {
        assets([output.id]);
        const box=document.querySelector("textarea");
        box.hidden=true;
        box.insertAdjacentHTML("afterend",'<div role="textbox" contenteditable="true" aria-label="您希望创作什么？"><p><br></p></div>');
        box.nextElementSibling.oninput=e=>box.value=e.target.innerText;
    }""")
    with pytest.raises(GFlowError):
        await advance(scene)
    assert await tab.evaluate("requests[0].at(-1)") == STEP["prompt"]
    assert not store.load()["steps"][0]["media_ids"]
    assert (await advance(scene, resume=True))["status"] == "uncertain"
    assert await tab.evaluate("requests.length") == 1


@pytest.mark.parametrize("duration,count,price,mode", [
    (10, 2, 30, "tracked"), (10, 2, 30, "ambiguous"), (None, 1, 0, "slow-ready"), (10, 2, 30, "rename"), (None, 1, 0, "dialog"), (None, 1, 0, "late"),
    (None, 2, 0, "rich"), (13, 1, 48, "ok"), (10, 2, 30, "ok"),
    (None, 1, 1, "price"), (None, 1, 0, "deny"), (None, 1, 0, "risk"),
    (None, 1, 0, "stuck"), (10, 2, 30, "summary"), (13, 1, 48, "animation"),
    (None, 1, 0, "typing"), (None, 1, 0, "reopen"),
    (None, 1, 0, "changed"), (None, 1, 0, "alert"), (None, 1, 0, "animation"),
])
async def test_live_entry_on_inert_page(scene, duration, count, price, mode):
    tab, _ = scene
    source = (Path(__file__).parents[1] / "extension/quote.js").read_text().replace("export ", "", 1)
    job = dict(op="generate", project="project", expectedURL="https://flow.google.com/project/project",
               assets=[x + ".png" for x in (START, END)[:count]], credits=price, prompt="offline only",
               kind="video" if duration else "image", id="stub", expectedIds=[START, END][:count])
    if duration:
        job["duration"] = duration
    result = await tab.evaluate("""async ([job,mode])=>{
      const location=new URL(job.expectedURL), commits=[], clicks=[];
      const now=Date.now;
      let elapsed=0;
      Date.now=()=>now()+elapsed;
      if(mode==="rich") document.querySelector("textarea").outerHTML=
        '<div contenteditable="true" aria-label="您希望创作什么？"></div>';
      const editor=document.querySelector('textarea,[contenteditable]');
      if(mode==="rich")editor.value="";
      if(["animation","summary","typing","stuck"].includes(mode)){
        const panel=document.querySelector("#panel");
        document.querySelector("#settings").onclick=()=>{
          if(panel.hidden) panel.hidden=false;
          else setTimeout(()=>{
            if(editor.value && mode==="stuck")return;
            if(editor.value && mode==="summary")document.querySelector("#settings").innerText="x2";
            if(editor.value && mode==="typing")editor.value="interrupted";
            panel.hidden=true;
          },240);
        };
      }
      if(mode==="tracked" || mode==="ambiguous"){
        job.track=true;
        document.body.insertAdjacentHTML("beforeend",'<div role="group" aria-busy="true" aria-label="offline only" data-media-id="old"></div>');
      }
      document.querySelector("#send").onclick=()=>{
        if(job.track) {
          for(const mid of (mode==="tracked"?["new"]:["new","second"]))
            document.body.insertAdjacentHTML("beforeend",'<div role="group" aria-busy="true" aria-label="offline only" data-media-id="'+mid+'"></div>');
        }
        if(mode==="slow-ready") elapsed=18001;
        clicks.push(editor.tagName==="TEXTAREA"?editor.value:editor.innerText);
        if(mode==="late")setTimeout(()=>document.body.insertAdjacentHTML("beforeend",
          '<div role="alert">检测到异常活动</div>'),1000);
        if(mode==="alert")document.body.insertAdjacentHTML("beforeend",'<div role="alert">notice</div>');
      };
      const chrome={runtime:{sendMessage:async m=>{
        if(m.op==="attached" || m.op==="dispatched")return true;
        if(mode==="dialog")document.body.insertAdjacentHTML("beforeend",'<div role="dialog">检测到异常活动</div>');
        commits.push(document.querySelector("#panel").hidden?m.credits:"premature");
        if(mode==="reopen")document.querySelector("#panel").hidden=false;
        if(mode==="risk")document.body.insertAdjacentHTML("beforeend",'<div role="alertdialog">unusual activity</div>');
        if(mode==="changed")editor.value="edited";
        return mode!=="deny";
      }}};
    """ + source + """
      if(mode==="rename"){
        const result=await quote({...job,op:"quote"});
        if(result.credits!==30)throw Error("missing quote");
        job.expectedIds=result.mediaIds;
        document.querySelector("#gallery img").dataset.mediaId="10000000-0000-4000-8000-000000000099";
      }
      return {reply:await quote(job), commits, clicks};
    }""", [job, mode])
    assert result["commits"] == ([] if mode in ("price", "summary", "typing", "stuck", "rename") else [price]), result
    if mode in ("tracked", "ambiguous"):
        assert result["reply"] == ({"clicked": True, "media": "new"} if mode == "tracked" else {"clicked": True})
        assert result["clicks"] == [job["prompt"]]
    elif mode == "late":
        assert result["clicks"] == [job["prompt"]]
        assert result["reply"]["clicked"] and result["reply"]["error"] == "risk"
    elif mode == "alert":
        assert result["clicks"] == [job["prompt"]]
        assert result["reply"]["clicked"] and result["reply"]["error"] == "unverified"
    elif mode in ("ok", "rich", "animation", "slow-ready"):
        assert result["clicks"] == [job["prompt"]]
        assert result["reply"] == {"clicked": True}
    else:
        assert result["clicks"] == []
        assert result["reply"].get("stopped_before_click", False) == (mode in ("dialog", "risk", "changed", "reopen"))
        assert result["reply"]["error"] == ("risk" if mode in ("risk", "dialog") else "price" if mode == "price" else "unverified")


@pytest.mark.parametrize("mode", ["rich", "slow", "draft", "alert", "agent", "textarea"])
async def test_standalone_diagnostic(scene, mode):
    tab, _ = scene
    source = (Path(__file__).parents[1] / "extension/diagnostic/probe.js").read_text().replace("export ", "", 1)
    outcome = await tab.evaluate("""async mode=>{
      const location=new URL("https://flow.google.com/project/10000000-0000-4000-8000-000000000001");
      const send=document.querySelector('#send'), clear=document.querySelector('#clear');
      const panel=document.querySelector('#panel');
      const clicks=[];
      document.addEventListener("click",e=>clicks.push(e.target.id),true);
      send.disabled=true;
      send.onclick=()=>{throw Error("unexpected dispatch")};
      if(mode!=="textarea")document.querySelector("textarea").outerHTML=
        '<div contenteditable="true" aria-label="您希望创作什么？"><p><br></p></div>';
      const field=document.querySelector('textarea,[contenteditable]');
      field.value="";
      if(mode==="draft")field.innerText="untouched";
      if(mode==="agent")document.querySelector('[aria-label="Flow 智能体"]').innerText="spark";
      if(mode==="alert")document.body.insertAdjacentHTML("beforeend",'<div role="alert">warning</div>');
      field.oninput=()=>{send.disabled=false;clear.hidden=false};
      clear.onclick=()=>{field.value="";field.innerText="";clear.hidden=true;send.disabled=true;};
      if(mode==="slow")document.querySelector("#settings").onclick=()=>{
        if(panel.hidden)panel.hidden=false;
        else setTimeout(()=>panel.hidden=true,60);
      };
    """ + source + """
      return {result:await diagnose(location.href),clicks,empty:!field.innerText.trim()&&!field.value,
              disabled:send.disabled};
    }""", mode)
    if mode in ("draft", "agent", "alert"):
        assert outcome["clicks"] == [] and outcome["result"]["stage"] == "initial"
        assert outcome["empty"] == (mode != "draft")
    else:
        assert outcome["clicks"] == ["settings", "settings", "clear"], outcome
        assert outcome["result"]["stage"] == "done"
        assert outcome["result"]["same"] and outcome["result"]["closed"]
        assert outcome["result"]["sync"] == (mode != "slow")
        assert outcome["disabled"] and outcome["empty"]


@pytest.mark.parametrize("mode,duration,count,price", [
    ("refresh", None, 2, 0), ("preview", 13, 1, 48), ("normal", 10, 2, 30),
    ("duplicate", None, 1, None), ("wrong", None, 1, None), ("reverse", 10, 2, None),
    ("replaced", None, 1, None), ("missing", None, 1, None),
    ("tail-exact", 10, 2, 30), ("tail-pixel", 10, 2, None),
    ("tail-changed", 10, 2, None), ("tail-duplicate", 10, 2, None),
    ("tail-blocked", 10, 2, None), ("tail-same", 10, 2, None),
    ("tail-conflict", 10, 2, None), ("tail-missing", 10, 2, None),
])
async def test_scene_check(scene, mode, duration, count, price, tmp_path):
    import runpy
    tab, _ = scene
    builder = runpy.run_path(str(Path(__file__).parents[1] / "scripts/scene_check/build.py"))
    package = tmp_path / "check"
    names = [START + ".png", END + ".png"]
    builder["build"](package, names * 2)
    source = (package / "probe.js").read_text().replace("export ", "", 1)
    job = dict(op="diagnose", project="project", expectedURL="https://flow.google.com/project/project",
               assets=names[:count], credits=0, prompt="first\nsecond", kind="video" if duration else "image")
    if duration:
        job["duration"] = duration
    result = await tab.evaluate("""async ([job,mode])=>{
      const location=new URL(job.expectedURL), searches=[], picked=[];
      const $=s=>document.querySelector(s);
      const list=$('[role=listbox]'),dialog=$('dialog'),slots=$('#slots');
      if(mode.startsWith("tail-")){
        const [end,start]=document.querySelectorAll("#gallery img");
        const square=color=>"data:image/svg+xml,"+encodeURIComponent(
          '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24">'+
          '<rect width="24" height="24" fill="white"/><rect width="1" height="1" fill="'+color+'"/></svg>');
        end.src=square("red");
        start.src=mode==="tail-same"?end.src+"#start":square("blue");
        if(mode==="tail-missing")end.removeAttribute("data-media-id");
        await Promise.all([end.decode(),start.decode()]);
        if(mode==="tail-blocked")CanvasRenderingContext2D.prototype.getImageData=()=>{throw Error("blocked")};
        new MutationObserver(()=>{
          const [head,tail]=slots.querySelectorAll("img");
          if(!tail)return;
          tail.removeAttribute("data-media-id");
          if(mode==="tail-conflict")tail.dataset.mediaId=head.dataset.mediaId;
          if(mode==="tail-changed")end.dataset.mediaId="10000000-0000-4000-8000-000000000099";
          if(mode==="tail-duplicate")end.dataset.mediaId=start.dataset.mediaId;
          tail.src=mode==="tail-pixel"?square("green"):end.src+"#alternate";
        }).observe(slots,{childList:true});
      }
      // Unrelated hover details can contain a thumbnail with the very same alt.
      document.querySelector('article').insertAdjacentHTML('beforeend','<img alt="素材图片" width=20 height=20>');
      list.insertAdjacentHTML("beforebegin",'<input aria-label="搜索资源">');
      const input=dialog.querySelector("input");
      const open=dialog.showModal.bind(dialog);
      dialog.showModal=()=>{
        input.value="";
        for(const item of list.children)item.hidden=true;
        open();
      };
      input.oninput=()=>{
        searches.push(input.value);
        for(const item of [...list.children]){
          if(mode==="missing" || !item.textContent.startsWith(input.value))continue;
          item.hidden=false;
          if(mode==="duplicate")list.append(item.cloneNode(true));
          if(mode==="preview"){item.click();item.setAttribute("aria-selected","true");}
        }
      };
      const confirm=$('#confirmAsset'), apply=confirm.onclick;
      confirm.onclick=()=>{
        const tile=[...document.querySelectorAll('#gallery [role=group]')].find(t=>t.ariaLabel===input.value);
        const img=tile.querySelector('img');
        if(mode==="refresh")img.src+="#refresh";
        if(mode==="replaced"){const copy=img.cloneNode();img.replaceWith(copy);copy.src+="#replacement";}
        apply();
        if(mode==="wrong")slots.querySelector("img").src=$('#gallery img').src;
        if(mode==="replaced")slots.querySelector("img").src=tile.querySelector("img").src;
      };
      dialog.addEventListener("close",()=>{
        if(mode==="reverse" && slots.querySelectorAll("img").length===2)slots.prepend(slots.lastChild);
      });
      const clear=$('#clear'), original=clear.onclick;
      clear.onclick=()=>{picked.push(...[...slots.querySelectorAll("img")].map(i=>i.dataset.mediaId));original()};
      let submits=0;
      $('#send').onclick=()=>{submits++};
    """ + source + """
      const reply=await quote(job);
      return {reply,searches,submits,picked,empty:!$('textarea').value && !slots.querySelector('img')};
    }""", [job, mode])
    assert not result["submits"]
    assert result["searches"] == names[:count], result
    if price is None:
        assert result["reply"]["error"] == "unverified" and not result["picked"], result
    else:
        evidence = "exact_pixels" if mode == "tail-exact" else "url"
        assert result["reply"] == dict(stage="done", ready=True, credits=price, count=count,
                                       cleared=True, evidence=evidence), result
        assert result["empty"] and result["picked"] == [START, None if mode == "tail-exact" else END][:count]
    reason = {"tail-pixel": "different", "tail-same": "ambiguous", "tail-blocked": "unreadable"}
    if mode in reason:
        assert result["reply"]["evidence"] == reason[mode]


async def test_story_controls(scene):
    tab, _ = scene
    source = (Path(__file__).parents[1] / "extension/story.js").read_text().replace("export ", "", 1)
    result = await tab.evaluate("""async sha=>{
      const location=new URL("https://flow.google.com/project/project");
      const chrome={runtime:{sendMessage:async m=>m.op==="attached"}};
      // about:blank has no secure-context crypto. The bridge separately hashes every PNG.
      const crypto={subtle:{digest:async()=>new Uint8Array(32)}};
      const args={project:"project",expectedURL:location.href,id:"stub",sha,media:"clip"};
      document.body.innerHTML='<input type="file" accept="image/png"><div role="group" data-media-id="clip" aria-busy="true"><video></video><button aria-label="下载媒体内容" aria-controls="menu">get</button></div>';
      const input=document.querySelector("input"), card=document.querySelector("div");
      let uploads=0, picks=0;
      input.onchange=()=>{
        uploads++;
        document.body.insertAdjacentHTML("beforeend",'<div role="group" aria-label="'+input.files[0].name+'"><img alt="显示用户图片的图块" data-media-id="img"></div>');
      };
      const button=document.querySelector("button");
      button.onclick=()=>{
        button.setAttribute("aria-expanded","true");
        document.body.insertAdjacentHTML("beforeend",'<div role="menu" id="menu"><button role="menuitem">720p 原始尺寸</button><button role="menuitem">4K</button></div>');
        document.querySelector("[role=menuitem]").onclick=()=>picks++;
      };
    """ + source + """
      const call=action=>story({...args,action,chunks:["YWJj"],size:3});
      const found=await call("upload");
      const again=await call("upload");
      const pending=await call("watch");
      card.setAttribute("aria-busy","false");
      const ready=await call("watch");
      const requested=await call("original");
      card.after(card.cloneNode(true));
      const duplicate=await call("watch");
      document.body.insertAdjacentHTML("beforeend",'<div role="alert">unusual activity</div>');
      const risk=await call("watch");
      return {uploads,picks,found,again,pending,ready,requested,duplicate,risk};
    }""", "0"*64)
    assert result["uploads"] == result["picks"] == 1
    assert result["found"] == result["again"] == {"state": "found", "media": "img"}
    for key in ("pending", "ready", "requested"):
        assert result[key] == {"state": key, "media": "clip"}
    assert result["duplicate"] == {"error": "unverified"}
    assert result["risk"] == {"error": "risk"}


@pytest.mark.parametrize("mode,stage", [
    ("caption", None), ("region", None), ("overlay", None),
    ("absent", "upload_zone"), ("two", "upload_zone"), ("refused", "upload_drop"), ("silent", "upload_wait"),
])
async def test_story_upload_by_drop(scene, mode, stage):
    """Flow keeps no file input in the page, so the image goes to its labelled drop surface."""
    tab, _ = scene
    source = (Path(__file__).parents[1] / "extension/story.js").read_text().replace("export ", "", 1)
    result = await tab.evaluate("""async ([sha,mode])=>{
      const location=new URL("https://flow.google.com/project/project");
      const chrome={runtime:{sendMessage:async m=>m.op==="attached"}};
      const crypto={subtle:{digest:async()=>new Uint8Array(32)}};
      if(mode==="silent"){const real=setTimeout;window.setTimeout=f=>real(f,0);}
      const surface='<section class="drop"><span>拖放媒体文件</span></section>';
      document.body.innerHTML=mode==="region" ?
        '<div role="region" aria-label="拖放媒体以上传"><span>拖放媒体以上传</span></div>' :
        mode==="two" ? surface+surface : ["absent","overlay"].includes(mode) ? "<main></main>" : surface;
      let depth=0, drops=[];
      document.body.addEventListener("dragenter",()=>{
        if(!depth++ && mode==="overlay") setTimeout(()=>document.body.insertAdjacentHTML("beforeend",surface),300);
      });
      document.body.addEventListener("dragleave",()=>depth--);
      document.body.addEventListener("dragover",e=>{if(mode!=="refused")e.preventDefault();});
      document.body.addEventListener("drop",e=>{
        depth=0;
        drops.push([...e.dataTransfer.files].map(f=>[f.name,f.type,f.size]));
        if(mode!=="silent") setTimeout(()=>document.body.insertAdjacentHTML("beforeend",'<div role="group" aria-label="'+
          e.dataTransfer.files[0].name+'"><img alt="显示用户图片的图块" data-media-id="img"></div>'),200);
      });
    """ + source + """
      const args={project:"project",expectedURL:location.href,id:"stub",sha,action:"upload",chunks:["YWJj"],size:3};
      const reply=await story(args);
      const again=reply.state ? await story(args) : reply;
      return {reply,again,drops,depth};
    }""", ["0"*64, mode])
    name = "gf-" + "0"*24 + ".png"
    assert result["drops"] == ([[[name, "image/png", 3]]] if stage in (None, "upload_wait") else [])
    assert result["depth"] == 0, "no drag may stay open"
    assert result["reply"] == result["again"] == (
        {"error": "unverified", "stage": stage} if stage else {"state": "found", "media": "img"})


async def test_results_reports_cards_without_touching_them(scene):
    tab, _ = scene
    source = (Path(__file__).parents[1] / "extension/story.js").read_text().replace("export ", "", 1)
    reply = await tab.evaluate("""async mid=>{
      const location=new URL("https://flow.google.com/project/project");
      const chrome={runtime:{sendMessage:async()=>{throw Error("read only")}}};
      const reuse='<button aria-label="重复使用提示">r</button>';
      document.body.innerHTML='<div role="group" aria-label="still.png"><img alt="i"></div>'+
        '<div role="group" aria-label="Done">'+reuse+'</div>'+
        '<div role="group" aria-label="Busy" data-media-id="'+mid+'"><i role="progressbar">1%</i></div>'+
        '<div role="group" aria-label="Cut…" aria-invalid="true">'+reuse+'</div>';
      document.querySelectorAll("button").forEach(b=>b.onclick=()=>{throw Error("clicked")});
    """ + source + """
      return story({project:"project",expectedURL:location.href,id:"stub",action:"results"});
    }""", MID)
    base = dict(media=None, pending=False, failed=False, player=False, download=False, complete=True)
    assert reply == {"state": "listed", "results": [
        {**base, "title": "Done"}, {**base, "title": "Busy", "pending": True, "media": MID},
        {**base, "title": "Cut…", "complete": False, "failed": True}]}


async def test_six_sequential_story_shots_in_one_document(scene):
    from uuid import UUID
    tab, _ = scene
    source = (Path(__file__).parents[1] / "extension/quote.js").read_text().replace("export ", "", 1)
    frames = [START, END, str(UUID(int=34)), str(UUID(int=35))]
    await tab.evaluate("ids=>assets(ids)", frames[2:])
    sequence = [(6, "01"), (4, "12"), (3, "23"), (4, "3"), (3, "3"), (3, "2")]
    for i, (seconds, indexes) in enumerate(sequence):
        ids = [frames[int(n)] for n in indexes]
        job = dict(op="quote", project="project", expectedURL="https://flow.google.com/project/project",
                   assets=[f"{n}.png" for n in ids], kind="video", duration=seconds, id="stub",
                   prompt=f"offline fixture {i}\n[Shot ID: {i:032x}]")
        media = str(UUID(int=500+i))
        result = await tab.evaluate("""async ([job,media])=>{
          const location=new URL(job.expectedURL), commits=[];
          const chrome={runtime:{sendMessage:async m=>{
            if(m.op==="commit") commits.push(m.credits);
            return true;
          }}};
          const sendButton=document.querySelector("#send");
          sendButton.onclick=()=>{
            const card=document.createElement("div");
            card.setAttribute("role","group");
            card.setAttribute("aria-label",document.querySelector("textarea").value);
            card.setAttribute("aria-busy","true");
            card.dataset.mediaId=media;
            document.body.append(card);
            document.querySelector("#clear").click();
          };
        """ + source + """
          const q=await quote(job);
          const result=await quote({...job, op:"generate", track:true, credits:q.credits, expectedIds:q.mediaIds});
          return {q,result,commits};
        }""", [job, media])
        assert result["q"] == {"credits": seconds*3, "mediaIds": ids}
        assert result["commits"] == [seconds*3]
        assert result["result"] == {"clicked": True, "media": media}
