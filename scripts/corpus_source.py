#!/usr/bin/env python3
"""Which Formalpedia commit a corpus snapshot comes from.

fetch_formalpedia.slurm writes a sidecar next to the image it builds:

  envs_0df444a.sqf.source.json  {"repo", "branch", "commit", "commit_date", "env", "fetched_at", ...}

Step 0 copies it into stats.json ("formalpedia"); rule_gen_loop.py refuses to run on a snapshot whose
commit differs from the one Step 0 was built from, and stamps the commit on every batch.

For an image built before sidecars existed, record its commit from the fetch job's log
(`grep -h "cloned\\|reusing bare clone" slurm_out/*.out` shows e.g. "cloned 0e64be5 (33G)"):

  python3 scripts/corpus_source.py record --image ../envs_0df444a.sqf --commit 0e64be5
  python3 scripts/corpus_source.py show --image ../envs_0df444a.sqf
"""
import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_REPO = "prove2me/formalpedia"
SUFFIX = ".source.json"


def sidecar_for(image: Path) -> Path:
    return Path(image).with_name(Path(image).name + SUFFIX)


def load(path: Path | None) -> dict | None:
    if path is None or not Path(path).is_file():
        return None
    info = json.loads(Path(path).read_text(encoding="utf-8"))
    return info if info.get("commit") else None


def find(src: Path, explicit: Path | None = None) -> dict | None:
    """Source info from an explicit sidecar path, else the sidecar next to an image given as --src."""
    if explicit is not None:
        info = load(explicit)
        if info is None:
            raise FileNotFoundError(f"no usable source info in {explicit}")
        return info
    src = Path(src)
    return load(sidecar_for(src)) if src.is_file() else None


def short(info: dict | None) -> str:
    return (info or {}).get("commit", "")[:12] or "unknown"


def tree_url(info: dict) -> str:
    return f"https://github.com/{info.get('repo', DEFAULT_REPO)}/tree/{info['commit']}/envs/{info.get('env', '0df444a')}"


def _resolve(repo: str, commit: str) -> dict:
    """Full SHA and commit date from GitHub (accepts a short SHA); no auth needed."""
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/commits/{commit}",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "corpus-source"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    return {"commit": data["sha"], "commit_date": data["commit"]["committer"]["date"]}


def record(image: Path, commit: str, *, repo: str = DEFAULT_REPO, env: str = "0df444a",
           branch: str = "main", note: str = "", resolve: bool = True) -> dict:
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise ValueError(f"not a git commit id: {commit!r}")
    info = {"repo": repo, "branch": branch, "commit": commit, "commit_date": None, "env": env,
            "image": Path(image).name,
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "note": note}
    if resolve:
        info.update(_resolve(repo, commit))
    elif len(commit) < 40:
        raise ValueError("a short commit id needs --resolve (network) to expand it to the full SHA")
    out = sidecar_for(image)
    out.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    return info


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record", help="write the sidecar for an existing image")
    r.add_argument("--image", type=Path, required=True)
    r.add_argument("--commit", required=True, help="full or short SHA (short ones are expanded via the GitHub API)")
    r.add_argument("--repo", default=DEFAULT_REPO)
    r.add_argument("--env", default="0df444a")
    r.add_argument("--branch", default="main")
    r.add_argument("--note", default="recorded after the build from the fetch job log")
    r.add_argument("--no-resolve", action="store_true", help="offline: needs the full 40-character SHA")
    s = sub.add_parser("show", help="print the sidecar of an image")
    s.add_argument("--image", type=Path, required=True)
    a = ap.parse_args()
    if a.cmd == "record":
        if not a.image.is_file():
            sys.exit(f"image not found: {a.image}")
        info = record(a.image, a.commit, repo=a.repo, env=a.env, branch=a.branch, note=a.note,
                      resolve=not a.no_resolve)
        print(f"wrote {sidecar_for(a.image)}")
    else:
        info = load(sidecar_for(a.image))
        if info is None:
            sys.exit(f"no source info for {a.image} (expected {sidecar_for(a.image)})")
    print(json.dumps(info, indent=2))
    if info.get("commit"):
        print(tree_url(info))


if __name__ == "__main__":
    main()
