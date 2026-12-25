"""Synthetic SPA with the real project/editor distinction, no network or account."""
import os
from pathlib import Path
from uuid import UUID

import pytest

import test_extension_page

scene = test_extension_page.scene

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("GFLOW_TEST_EXTENSION_DOM") != "1", reason="Opt-in isolated Chrome")]
SOURCE = (Path(__file__).parents[1]/"extension/editor.js").read_text().replace("export ", "", 1)
URL = "https://flow.google.com/u/1/project/" + str(UUID(int=11))


@pytest.mark.parametrize("mode", ["six", "wrong-id", "duplicate", "changed", "risk", "only-upscale", "find", "find-two", "find-none",
                                  "retake", "retake-unknown"])
async def test_editor_trip(scene, mode):
    page, _ = scene
    result = await page.evaluate("""async ([expectedURL,mode,keys])=>{
      const location={href:expectedURL};
      const calls=[];
      const chrome={runtime:{sendMessage:async()=>true}};
      const prompt="Example\\n[Shot ID: 00000000000000000000000000000001]";
      function project(){
        location.href=expectedURL;
        document.body.innerHTML='<button aria-label="设置触发器">Settings</button>';
        for(const [i,key] of keys.entries()){
          const name='Clip '+i;
          const card=document.createElement("div");
          card.setAttribute("role","group");
          card.setAttribute("aria-label",name);
          card.innerHTML='<button hidden aria-label="重复使用提示"></button><span>Video</span>';
          card.onclick=()=>editor(name,key);
          document.body.append(card);
          if(mode==="duplicate")document.body.append(card.cloneNode(true));
          if(mode.startsWith("retake")){
            card.setAttribute("aria-label","Clip 0");
            card.setAttribute("data-media-id","media-"+i);
            card.onclick=()=>editor("Clip 0",key);
          }
        }
      }
      function editor(name,key){
        location.href=expectedURL+"/edit/"+key;
        document.body.innerHTML='<h1>'+name+'</h1><button aria-label="完成场景编辑">Done</button>'+
          '<button id="orig" aria-label="下载媒体内容">Download</button>'+
          '<button id="back" aria-label="返回按钮，用于前往上一页">Back</button>'+
          '<button id="expand" aria-label="展开提示">More</button>';
        const button=document.querySelector("#orig");
        document.querySelector("#back").onclick=project;
        document.querySelector("#expand").onclick=e=>{
          e.target.setAttribute("aria-label","收起提示");
          const text=document.createElement("div");
          text.style.whiteSpace="pre-wrap";text.textContent=(name==="Clip 5" && mode!=="find-none") || (mode==="find-two" && name==="Clip 2") ? prompt:"different";document.body.append(text);
        };
        button.onclick=()=>{
          button.setAttribute("aria-controls","m");
          button.setAttribute("aria-expanded","true");
          document.body.insertAdjacentHTML("beforeend",'<div role="menu" id="m"><button role="menuitem">4K</button><button role="menuitem" id="item">720p 原始尺寸</button></div>');
          if(mode==="six"){
            button.removeAttribute("aria-controls");
            setTimeout(()=>button.setAttribute("aria-controls","m"),120);
          }
          if(mode==="changed")location.href=expectedURL+"/edit/"+keys[2];
          if(mode==="risk")document.body.insertAdjacentHTML("beforeend",'<div role="alert">异常活动</div>');
          if(mode==="only-upscale")document.querySelector("#item").remove();
          for(const b of document.querySelectorAll("[role=menuitem]"))b.onclick=()=>{calls.push([key,b.innerText]);b.parentElement.remove()};
        };
      }
      project();
    """ + SOURCE + """
      const results=[];
      for(const [i,editor] of keys.entries()){
        const args=mode.startsWith("retake")?{title:"Clip 0",editor:keys[2],download:true,card:mode==="retake"?"media-2":"media-9"}:mode.startsWith("find")?{prompt}:{title:'Clip '+i,editor:mode==="wrong-id"?keys[1]:editor,download:true};
        results.push(await editorTrip({...args,expectedURL,id:"test"}));
        if(mode!=="six")break;
      }
      return {results,calls,returned:location.href===expectedURL};
    }""", [URL, mode, [str(UUID(int=i+1)) for i in range(6)]])
    if mode == "six":
        assert result["returned"]
        assert result["calls"] == [[str(UUID(int=i+1)), "720p 原始尺寸"] for i in range(6)]
        assert all(r["state"] == "requested" for r in result["results"])
    elif mode == "retake":
        assert result["returned"] and result["results"][0]["state"] == "requested"
        assert result["calls"] == [[str(UUID(int=3)), "720p 原始尺寸"]]
    elif mode == "find-none":
        assert result["returned"] and result["results"][0]["state"] == "not-found" and not result["calls"]
    elif mode == "find":
        assert result["results"][0]["editor"] == str(UUID(int=6))
        assert result["returned"] and result["results"][0]["state"] == "found" and not result["calls"]
    else:
        assert not result["calls"]
        assert result["results"][0]["error"] == ("risk" if mode == "risk" else "unverified")


@pytest.mark.parametrize("mode", ["refuse", "drop", "duplicate"])
async def test_no_static_file_input(scene, mode):
    page, _ = scene
    story = (Path(__file__).parents[1]/"extension/story.js").read_text().replace("export ", "", 1)
    result = await page.evaluate("""async ([expectedURL, mode])=>{
      const location=new URL(expectedURL);
      const chrome={runtime:{sendMessage:async()=>true}};
      const crypto={subtle:{digest:async()=>new Uint8Array(32)}};
      let drops=0;
      document.body.innerHTML="<main>Project</main>";
      document.body.ondragenter=()=>{
        for(let i=0;i<(mode==="drop"?1:mode==="duplicate"?2:0);i++){
          const zone=document.createElement("div");
          zone.setAttribute("role","region");
          zone.setAttribute("aria-label","拖放文件以上传");
          zone.innerText="Upload";
          zone.ondragover=e=>e.preventDefault();
          zone.ondrop=e=>{
            drops++;
            const file=e.dataTransfer.files[0];
            document.body.insertAdjacentHTML("beforeend",'<div role="group" aria-label="'+file.name+'"><img alt="显示用户图片的图块" data-media-id="img"></div>');
          };
          document.body.append(zone);
        }
      };
    """+story+"""
      const reply=await story({expectedURL,project:location.pathname.split("/").pop(),id:"job",
        action:"upload",sha:"0".repeat(64),chunks:["YWJj"],size:3});
      return {drops,reply};
    }""",[URL, mode])
    if mode == "drop":
        assert result == {"drops": 1, "reply": {"state":"found", "media":"img"}}
    else:
        assert result == {"drops": 0, "reply": {"error":"unverified", "stage":"upload_zone"}}
