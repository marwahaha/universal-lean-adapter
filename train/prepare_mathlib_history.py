import argparse
import hashlib
import json
import re
from bisect import bisect_right
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

from data import file_key
from _external import require  # reward / prepare_round7 come from $LEAN_MIGRATE_ROOT/train
require("prepare_round7")
require("reward")
from prepare_round7 import module, rows, write
from reward import publish
from windows import DECL, diff_windows, window_prompt

MIGRATION = re.compile(r"\b(?:deprecat\w*|renam\w*|api|fix\w*|adapt\w*|migrat\w*)\b", re.I)
DECL_NAME = re.compile(r"\s+([^\s(:{\[]+)")
BODY = re.compile(r":=|\bwhere\b")
MAX_CHANGED_LINES = 160
MAX_HUNKS = 12
MAX_DIFF_SPAN = 3000


def declarations(lines):
    result = []
    for i, line in enumerate(lines):
        if (kind := DECL.match(line)) and (name := DECL_NAME.match(line, kind.end())):
            result.append((i, name[1]))
    return result


def changed_hunks(old, new):
    prefix = 0
    while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
        prefix += 1
    a, b = len(old), len(new)
    while min(a, b) > prefix and old[a - 1] == new[b - 1]:
        a -= 1
        b -= 1
    if max(a, b) - prefix > MAX_DIFF_SPAN:
        return None
    return [(i + prefix, j + prefix, k + prefix, l + prefix)
            for tag, i, j, k, l in SequenceMatcher(None, old[prefix:a], new[prefix:b], autojunk=False).get_opcodes()
            if tag != "equal"]


def body_site(lines, decls, starts, start, end):
    if not starts or start >= len(lines):
        return None
    index = bisect_right(starts, start) - 1
    if index < 0 or (index + 1 < len(starts) and (end > starts[index + 1] or start == starts[index + 1])):
        return None
    at, name = decls[index]
    for line in lines[at:start]:
        if BODY.search(line):
            return name, None
    if start < end and (body := BODY.search(lines[start])):
        return name, lines[start][:body.end()].strip()
    return None


def adaptation(row):
    if not MIGRATION.search(row["subject"]):
        return "subject", []
    old, new = row["before"].splitlines(), row["after"].splitlines()
    hunks = changed_hunks(old, new)
    if hunks is None or len(hunks) > MAX_HUNKS or sum(max(b - a, d - c) for a, b, c, d in hunks) > MAX_CHANGED_LINES:
        return "large_diff", []
    former, latter = declarations(old), declarations(new)
    if [name for _, name in former] != [name for _, name in latter]:
        return "declarations_changed", []
    old_starts, new_starts = [i for i, _ in former], [i for i, _ in latter]
    body_hunks = []
    for a, b, c, d in hunks:
        if "".join(line.strip() for line in old[a:b]) == "".join(line.strip() for line in new[c:d]):
            continue
        if not any(line.strip() and not line.lstrip().startswith(("--", "/-", "-/")) for line in old[a:b] + new[c:d]):
            continue
        former_site = body_site(old, former, old_starts, a, b)
        latter_site = body_site(new, latter, new_starts, c, d)
        if former_site is not None and former_site == latter_site:
            body_hunks.append((a, b))
    if not body_hunks:
        return "no_body_adaptation", []
    windows = [(a, b, completion) for a, b, completion in diff_windows(row["before"], row["after"])
               if any(a <= x and max(x + 1, y) <= b for x, y in body_hunks)]
    return "selected", windows


def stage(source, output, exclusions, tokenizer):
    excluded = {file_key(m) for m in exclusions.read_text().split()}
    if len(excluded) != 179:
        raise ValueError("Expected all 179 eval modules")
    output.mkdir()
    counts = Counter()
    commits, modules, seen = set(), set(), set()
    with (output / "mathlib-history-windows.jsonl").open("x") as windows:
        for row in rows(source):
            counts["raw_pairs"] += 1
            name = file_key(module(row))
            if name in excluded:
                counts["eval_overlap"] += 1
                continue
            reason, candidates = adaptation(row)
            counts[reason] += 1
            if reason != "selected":
                continue
            spans = [(a, b) for a, b, _ in candidates]
            kept = False
            for a, b, completion in candidates:
                counts["candidate_windows"] += 1
                prompt = window_prompt(row["before"], [], a, b, other_windows=spans)
                eos = tokenizer.eos_token
                target = completion if completion.endswith(eos) else completion + eos
                if (len(tokenizer.encode(prompt)) > 4096
                        or len(tokenizer.encode(target, add_special_tokens=False)) > 4096
                        or len(tokenizer.encode(prompt + target)) > 8192):
                    counts["over_budget"] += 1
                    continue
                key = hashlib.sha256((name + "\0" + prompt + "\0" + completion).encode()).digest()
                if key in seen:
                    counts["duplicate_windows"] += 1
                    continue
                seen.add(key)
                write(windows, {"file": name, "prompt": prompt, "completion": completion,
                                "source": "mathlib_history", "sft_only": True, "commit": row["commit"],
                                "subject": row["subject"], "window_start": a, "window_end": b,
                                "verification": "upstream_history_not_locally_compiled"})
                counts["windows"] += 1
                kept = True
            if kept:
                counts["pairs_with_windows"] += 1
                commits.add(row["commit"])
                modules.add(name)
    report = dict(counts, modules=len(modules), commits=len(commits), excluded_eval_modules=len(excluded),
                  verified_locally=False, max_changed_lines=MAX_CHANGED_LINES, max_hunks=MAX_HUNKS)
    publish(output / "manifest.json", report)
    print("R8 Mathlib history:", json.dumps(report), flush=True)


if __name__ == "__main__":
    from transformers import AutoTokenizer

    cli = argparse.ArgumentParser()
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--exclusions", type=Path, default=Path("eval_exclude_modules.txt"))
    args = cli.parse_args()
    tokenizer = AutoTokenizer.from_pretrained("Goedel-LM/Goedel-Prover-V2-8B", local_files_only=True)
    stage(args.source, args.output, args.exclusions, tokenizer)
