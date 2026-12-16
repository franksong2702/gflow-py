"""Offline verification against previously reviewed video files, without relying on titles."""
from __future__ import annotations

import argparse
from pathlib import Path

from gflow._storyboard import file_hash, parse, publish, require


def verify(plan: Path, folder: Path, after_ns: int, dest: Path) -> list[int]:
    _, _, shots = parse(plan)
    expected = {file_hash(Path(v["output"])): (i, v) for i, v in enumerate(shots, 1)}
    require(len(expected) == len(shots), "Repeated source hashes cannot establish separate shots.")
    sizes = {Path(v["output"]).stat().st_size for v in shots}
    fresh: dict[str, Path] = {}
    for src in folder.glob("*.mp4"):
        if src.is_symlink() or not src.is_file():
            continue
        stat = src.stat()
        if stat.st_mtime_ns < after_ns or stat.st_size not in sizes:
            continue
        sha = file_hash(src)
        if sha in expected:
            require(sha not in fresh, "Duplicate originals in this acceptance window.")
            fresh[sha] = src
    dest.mkdir(mode=0o700, exist_ok=True)
    matched = []
    for sha, src in fresh.items():
        i, shot = expected[sha]
        target = dest / f"{i:02d}.mp4"
        if target.exists():
            require(file_hash(target) == sha, "Conflicting previous verification.")
        else:
            publish(src, target, shot["duration"], sha)
        matched.append(i)
    return sorted(matched)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for name in ("plan", "downloads", "marker", "dest"):
        p.add_argument(name, type=Path)
    args = p.parse_args()
    match = verify(args.plan, args.downloads, args.marker.stat().st_mtime_ns, args.dest)
    print("New SHA-256 matches", match)
    if len(match) != len(parse(args.plan)[2]):
        raise SystemExit(1)
