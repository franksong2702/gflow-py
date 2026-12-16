"""Build a project-bound original download checker with no submission code."""
import json
from pathlib import Path
import re
import shutil
import sys


def build(dest: Path, config: dict) -> None:
    root = Path(__file__).resolve().parent
    names, videos = config["names"], config["videos"]
    titles, hashes = zip(*videos, strict=True)
    if (not names or len(names) != len(set(names)) or len(set(titles)) != len(videos)
            or len(set(hashes)) != len(videos)
            or not all(re.fullmatch("[0-9a-f]{64}", h) for h in (*hashes, config["project"]))):
        raise ValueError("Check the project, images and distinct video identities.")
    dest.mkdir(mode=0o700)
    manifest = dict(manifest_version=3, name="Flow Originals Check", version="0.1.0",
                    permissions=["activeTab", "scripting"], action={"default_title": "Flow Originals Check"},
                    background={"service_worker": "worker.js", "type": "module"})
    (dest / "manifest.json").write_text(json.dumps(manifest))
    (dest / "config.js").write_text("export const config=" + json.dumps(config) + ";")
    shutil.copyfile(root / "worker.js", dest / "worker.js")
    shutil.copyfile(root.parents[1] / "extension/editor.js", dest / "editor.js")


if __name__ == "__main__":
    build(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text()))
