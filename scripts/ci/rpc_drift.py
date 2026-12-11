"""Zero-cost daily check that every `RPC_*` ID in `src/gflow/_proto/rpc_ids.py` still appears in flow.google.com's public JS."""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urljoin

FLOW_SHELL_URL = "https://flow.google.com/"
PROTO_PATH = Path(__file__).resolve().parents[2] / "src" / "gflow" / "_proto" / "rpc_ids.py"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)

_RPC_CONST_RE = re.compile(r'^(RPC_[A-Z0-9_]+)\s*=\s*"([A-Za-z0-9_-]{4,16})"', re.MULTILINE)
_SCRIPT_RE = re.compile(r'<script[^>]+src="([^"]*/_/js/[^"]*)"')
_BL_RE = re.compile(r'(boq_labs-ai-sandbox-frontend_[0-9._p]+)')
_MOD_SEG_RE = re.compile(r"/m=[^/?#]+")
FEATURE_MODULES = ("XRV0Af", "wO1vlb", "wj3Fuc", "zxMy9c")


def extract_proto_rpcs(proto_source: str) -> dict[str, str]:
    """Return `{const_name: rpc_id}` for every `RPC_*` constant in `_proto/rpc_ids.py`."""
    return {name: rpc_id for name, rpc_id in _RPC_CONST_RE.findall(proto_source)}


def extract_script_urls(shell_html: str, base_url: str = FLOW_SHELL_URL) -> list[str]:
    seen: list[str] = []
    for raw in _SCRIPT_RE.findall(shell_html):
        url = urljoin(base_url, raw.replace("&amp;", "&"))
        if url not in seen:
            seen.append(url)
        if _MOD_SEG_RE.search(url):
            feat_url = _MOD_SEG_RE.sub("/m=" + ",".join(FEATURE_MODULES), url, count=1)
            if feat_url not in seen:
                seen.append(feat_url)
    return seen


def extract_build_label(text: str) -> str | None:
    m = _BL_RE.search(text)
    return m.group(1) if m else None


def check_rpcs_in_bundles(rpcs: dict[str, str], bundle_texts: list[str]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    corpus = "\n".join(bundle_texts)
    present: list[dict[str, str]] = []
    missing: list[dict[str, str]] = []
    for name, rpc_id in rpcs.items():
        # Match quoted JS string literal `"<id>"` or `'<id>'`
        if f'"{rpc_id}"' in corpus or f"'{rpc_id}'" in corpus:
            present.append({"name": name, "rpc_id": rpc_id})
        else:
            missing.append({"name": name, "rpc_id": rpc_id})
    return present, missing


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON summary.")
    parser.add_argument("--proto", type=Path, default=PROTO_PATH, help="Path to _proto/rpc_ids.py.")
    args = parser.parse_args(argv)

    rpcs = extract_proto_rpcs(args.proto.read_text(encoding="utf-8"))
    if not rpcs:
        print("PARSE-CHANGED: no RPC_* constants found in _proto/rpc_ids.py", file=sys.stderr)
        return 2

    shell_html = _fetch(FLOW_SHELL_URL)
    urls = extract_script_urls(shell_html, FLOW_SHELL_URL)
    if not urls:
        print("PARSE-CHANGED: flow.google.com shell contains no /_/js/ script tags", file=sys.stderr)
        return 2

    bundles = [_fetch(u) for u in urls[:6]]
    build_label = extract_build_label(shell_html) or extract_build_label("\n".join(bundles))
    present, missing = check_rpcs_in_bundles(rpcs, bundles)

    report = {
        "build_label": build_label,
        "bundles_checked": len(bundles),
        "total_rpcs": len(rpcs),
        "present_count": len(present),
        "missing_count": len(missing),
        "missing": missing,
    }
    if args.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(
            f"RPC drift check (bl={build_label or 'unknown'}): "
            f"{len(present)}/{len(rpcs)} present, {len(missing)} missing"
        )
        for item in missing:
            print(f"  MISSING: {item['name']} = {item['rpc_id']}")
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
