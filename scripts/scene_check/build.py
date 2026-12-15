"""Build a temporary, no-submit unpacked extension from the current page adapter."""
import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / "extension/quote.js"


def probe() -> str:
    source = SOURCE.read_text()
    prefix, marker, _ = source.partition("      // BEGIN paid dispatch")
    if not marker or prefix.count("const submit=ready();") != 1:
        raise ValueError("Review the dispatch boundary before building.")
    start = prefix.index("  async function attached()")
    end = prefix.index("  const priceVisible", start)
    prefix = prefix[:start] + "  async function attached() { guard(); }\n" + prefix[end:]
    prefix = prefix.replace('const render=op==="generate"', 'const render=op==="diagnose"').replace(
        "if(render && credits===approved)", "if(render)")
    # The diagnostic has no commit protocol. Only allow the known preparation clicks.
    prefix = prefix.replace("    el.click();", """    if(!["设置触发器","在提示框中添加素材","开始","结束","添加到提示"].includes(label(el)) &&
       !["radio","option"].includes(el.getAttribute("role")) && el.type!=="radio") stop();
    el.click();""")
    script = prefix + """      if(!submit)stop();
      stage="cleanup";
      const clear=button("清除提示");
      verifyPrompt();
      if(clear.tagName!=="BUTTON" || clear.disabled || clear.closest("form,[inert]") ||
         clear.getAttribute("aria-disabled")==="true")stop();
      clear.click();
      await until(()=>empty() && selected().length===0 &&
        !all("button,[role=button]").some(e=>label(e)==="清除提示"));
      return {stage:"done",evidence,credits,count:assets.length,ready:true,cleared:true};
    }
    stop();
  } catch(e) {
    return {stage,evidence,error:e.message==="risk"?"risk":"unverified"};
  }
}
"""
    if ([line.strip() for line in script.splitlines() if ".click(" in line]
            != ["el.click();", "toggle.click();", "clear.click();"]
            or any(s in script for s in ("chrome.", "fetch(", "requestSubmit", ".submit(", "XMLHttpRequest"))):
        raise ValueError("Unexpected capability in diagnostic.")
    return script


def build(directory: Path, names: list[str], *, tail_only: bool = False) -> None:
    if len(names) != 4 or any(not n.strip() or not n.isprintable() for n in names):
        raise ValueError("Provide two reference names and the first and last frame names.")
    source = probe()
    directory.mkdir(mode=0o700, exist_ok=False)
    manifest = dict(manifest_version=3, name="gflow-py · Scene Check", version="0.2.1",
                    permissions=["activeTab", "scripting"], action=dict(default_title="Check Flow scenes"),
                    background=dict(service_worker="worker.js", type="module"))
    (directory / "manifest.json").write_text(json.dumps(manifest))
    (directory / "probe.js").write_text(source)
    worker = (HERE / "worker.js").read_text()
    if tail_only:
        worker = "const tailOnly=true;\n" + worker
    (directory / "worker.js").write_text("const names=" + json.dumps(names) + ";\n" + worker)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("names", nargs=4)
    parser.add_argument("--tail-only", action="store_true")
    args = parser.parse_args()
    build(args.directory, args.names, tail_only=args.tail_only)
