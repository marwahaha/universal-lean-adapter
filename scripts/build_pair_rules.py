#!/usr/bin/env python3
"""Generate or scaffold a rules/<from>-<to>/ directory for any Lean/Mathlib version pair.

Full extraction from prebuilt Lake workspaces:
  scripts/build_pair_rules.py --from v4.30.0 --to v4.33.1 \\
      --old-ws WS/v4.30.0 --new-ws WS/v4.33.1 --out rules/v4.30.0-v4.33.1

Empty scaffold (e.g., to test rules-free fallback or unit tests before mining):
  scripts/build_pair_rules.py --from v4.30.0 --to v4.33.1 --out rules/v4.30.0-v4.33.1 --empty
"""
import argparse
import gzip
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent


def write_empty_scaffold(out_dir: Path, from_v: str, to_v: str):
    """Create minimal valid rule artifacts so dag_build.py and upgrade.py can run."""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "versions.json").write_text(json.dumps({"from": from_v, "to": to_v}, indent=2) + "\n")
    for name in ("renames.jsonl", "modules.jsonl", "binder_changes.jsonl", "removed.txt"):
        target = out_dir / name
        if not target.exists():
            target.write_text("")
    for ver in (from_v, to_v):
        imp = out_dir / f"imports-{ver}.json"
        if not imp.exists():
            imp.write_text("{}\n")
    names_gz = out_dir / "names-new.txt.gz"
    if not names_gz.exists():
        with gzip.open(names_gz, "wt", encoding="utf-8") as fh:
            fh.write("")


def dump_workspace(ws: Path, version: str, dumps: Path):
    """Run Lean metadata dumpers inside a prebuilt Lake workspace."""
    env = dict(os.environ)
    env["DEPRECATIONS_OUT"] = str((dumps / f"deprecations-{version}.jsonl").resolve())
    env["NAMES_OUT"] = str((dumps / f"names-{version}.txt").resolve())
    env["TYPES_OUT"] = str((dumps / f"types-{version}.tsv").resolve())
    for script in ("Deprecations.lean", "Names.lean", "Types.lean"):
        subprocess.run(
            ["lake", "env", "lean", str(REPO / "lean" / script)],
            cwd=str(ws), env=env, check=True,
        )


def build_rules_from_workspaces(from_v: str, to_v: str, old_ws: Path, new_ws: Path,
                                out_dir: Path, module_renames: Path | None = None):
    """Extract deprecations, names, binders, and import graphs into out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pair-rules-") as tmp:
        dumps = Path(tmp)
        dump_workspace(old_ws, from_v, dumps)
        dump_workspace(new_ws, to_v, dumps)
        if module_renames and module_renames.is_file():
            (dumps / "module-renames.txt").write_text(module_renames.read_text())

        subprocess.run(
            [sys.executable, str(HERE / "build_rules.py"),
             "--old", from_v, "--new", to_v, "--notes", str(dumps), "--out", str(out_dir)],
            check=True,
        )
        for ver, ws in ((from_v, old_ws), (to_v, new_ws)):
            subprocess.run(
                [sys.executable, str(HERE / "import_closure.py"), "graph",
                 str(ws), str(out_dir / f"imports-{ver}.json")],
                check=True,
            )
        names_sorted = sorted((dumps / f"names-{to_v}.txt").read_text().splitlines())
        with gzip.open(out_dir / "names-new.txt.gz", "wt", encoding="utf-8") as fh:
            fh.write("\n".join(names_sorted) + ("\n" if names_sorted else ""))
        binders = subprocess.check_output(
            [sys.executable, str(HERE / "binder_changes.py"),
             str(dumps / f"types-{from_v}.tsv"), str(dumps / f"types-{to_v}.tsv")],
            text=True,
        )
        (out_dir / "binder_changes.jsonl").write_text(binders)
    (out_dir / "versions.json").write_text(json.dumps({"from": from_v, "to": to_v}, indent=2) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="from_v", required=True)
    ap.add_argument("--to", dest="to_v", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--old-ws", type=Path)
    ap.add_argument("--new-ws", type=Path)
    ap.add_argument("--module-renames", type=Path)
    ap.add_argument("--empty", action="store_true", help="Write a minimal empty rule scaffold")
    args = ap.parse_args()
    if args.empty:
        write_empty_scaffold(args.out, args.from_v, args.to_v)
        print(json.dumps({"out": str(args.out), "mode": "empty", "from": args.from_v, "to": args.to_v}))
        return
    if not args.old_ws or not args.new_ws:
        ap.error("--old-ws and --new-ws are required unless --empty is passed")
    build_rules_from_workspaces(args.from_v, args.to_v, args.old_ws, args.new_ws, args.out, args.module_renames)
    print(json.dumps({"out": str(args.out), "mode": "extracted", "from": args.from_v, "to": args.to_v}))


if __name__ == "__main__":
    main()
