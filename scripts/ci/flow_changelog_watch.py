"""Zero-cost daily watcher for new entries on flow.google.com/changelogs.

Reads the public cookieless shell JS bundle from flow.google.com, extracts changelog entries,
and opens at most one GitHub issue per unseen entry (deduplicated via baseline + HTML marker).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

SHELL_URL = "https://flow.google.com/"
CHANGELOG_PAGE = "https://flow.google.com/changelogs"
DETAIL_URL = "https://www.gstatic.com/aitestkitchen/website/flow/changelogs/"
LABEL = "flow-changelog"
MAX_NEW = 5
ISSUE_LIMIT = 1000
BASELINE_PATH = Path(__file__).with_name("flow_changelog_baseline.json")
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)

_SCRIPT_RE = re.compile(r'<script[^>]+src="([^"]*/_/js/[^"]*)"')
_ENTRY_RE = re.compile(
    r'\{\s*title:"((?:[^"\\]|\\.)*)",\s*date:"(\d{1,2}/\d{1,2}/\d{4})",\s*id:"([^"\\]+)"\s*\}'
)
_OPEN_RE = re.compile(r'\{\s*title:"')
_ESCAPE_RE = re.compile(r"\\(x[0-9a-fA-F]{2}|.)")


class FormatChangedError(ValueError):
    """Raised when the public shell bundle no longer parses as expected."""


@dataclass(frozen=True)
class ChangelogEntry:
    id: str
    title: str
    date: str


def find_script_url(shell_html: str, base_url: str = SHELL_URL) -> str | None:
    m = _SCRIPT_RE.search(shell_html)
    return urljoin(base_url, m.group(1).replace("&amp;", "&")) if m else None


def _json_escape(m: re.Match[str]) -> str:
    code = m.group(1)
    if code == "'":
        return "'"
    return "\\u00" + code[1:] if len(code) == 3 else m.group(0)


def _decode_js_string(raw: str) -> str:
    try:
        text = json.loads('"' + _ESCAPE_RE.sub(_json_escape, raw) + '"')
        text.encode("utf-8")
    except (ValueError, UnicodeEncodeError) as err:
        raise FormatChangedError(f"undecodable title: {raw!r}") from err
    return str(text)


def parse_changelog_entries(bundle: str) -> list[ChangelogEntry]:
    found = [
        ChangelogEntry(entry_id, _decode_js_string(title), date_str)
        for title, date_str, entry_id in _ENTRY_RE.findall(bundle)
    ]
    opened = len(_OPEN_RE.findall(bundle))
    if opened != len(found):
        raise FormatChangedError(f"{opened} entries opened, {len(found)} parsed")
    return found


def issue_marker(entry_id: str) -> str:
    return f"<!-- flow-changelog-id: {entry_id} -->"


def issue_title(entry: ChangelogEntry) -> str:
    return f"Flow changelog: {entry.title} ({entry.date})"


def issue_body(entry: ChangelogEntry) -> str:
    return (
        f"Google Flow published a new changelog entry: **{entry.title}** ({entry.date}).\n\n"
        f"- Entry detail: {DETAIL_URL}{entry.id}.html\n"
        f"- All entries: {CHANGELOG_PAGE}\n\n"
        "Check whether this affects any model keys, retirement dates, or Boq RPCs in `gflow-py`.\n\n"
        f"{issue_marker(entry.id)}\n"
    )


def plan_new_entries(
    found: list[ChangelogEntry],
    existing_issues: list[dict[str, object]],
    baseline_ids: set[str],
) -> list[ChangelogEntry]:
    existing_bodies = "\n".join(str(issue.get("body", "")) for issue in existing_issues)
    return [
        entry
        for entry in reversed(found)
        if entry.id not in baseline_ids and issue_marker(entry.id) not in existing_bodies
    ]


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _gh(*args: str, stdin: str | None = None) -> str:
    done = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, check=False)
    if done.returncode:
        sys.stderr.write(done.stderr)
        done.check_returncode()
    return done.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="Print planned issues without creating them.")
    parser.add_argument("--init-baseline", action="store_true", help="Record all current entries into baseline JSON.")
    args = parser.parse_args(argv)

    url = find_script_url(_fetch(SHELL_URL), SHELL_URL)
    if url is None:
        print("PARSE-CHANGED: flow.google.com shell contains no /_/js/ bundle", file=sys.stderr)
        return 2
    try:
        found = parse_changelog_entries(_fetch(url))
    except FormatChangedError as err:
        print(f"PARSE-CHANGED: {err}", file=sys.stderr)
        return 2
    if not found:
        print("PARSE-CHANGED: shell bundle holds no changelog entries", file=sys.stderr)
        return 2

    if args.init_baseline:
        BASELINE_PATH.write_text(json.dumps([e.id for e in found], indent=2) + "\n", encoding="utf-8")
        print(f"Initialized baseline with {len(found)} entries at {BASELINE_PATH}")
        return 0

    baseline_ids = set(json.loads(BASELINE_PATH.read_text(encoding="utf-8"))) if BASELINE_PATH.is_file() else set()
    existing_issues: list[dict[str, object]] = []
    if not args.dry_run:
        existing_issues = json.loads(
            _gh("issue", "list", "--label", LABEL, "--state", "all", "--limit", str(ISSUE_LIMIT), "--json", "body")
        )
        if len(existing_issues) >= ISSUE_LIMIT:
            print(f"GUARDRAIL: issue listing reached limit {ISSUE_LIMIT}", file=sys.stderr)
            return 2

    to_open = plan_new_entries(found, existing_issues, baseline_ids)
    if len(to_open) > MAX_NEW:
        print(f"GUARDRAIL: {len(to_open)} new entries exceeds MAX_NEW={MAX_NEW}; check baseline.", file=sys.stderr)
        return 2

    for entry in to_open:
        if args.dry_run:
            print(f"[DRY-RUN] Would open: {issue_title(entry)} ({entry.id})")
        else:
            _gh("label", "create", LABEL, "--description", "Automated Google Flow changelog watch", "--force")
            _gh("issue", "create", "--title", issue_title(entry), "--label", LABEL, "--body-file", "-", stdin=issue_body(entry))
            print(f"Opened issue: {issue_title(entry)}")
    if not to_open:
        print(f"No new Flow changelog entries (checked {len(found)}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
