import argparse
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from data import is_sft_only, load_pairs, read_jsonl, rules_rewriter, todo_candidate
from prepare_window_sft import module_key
from _external import require  # reward / prepare_round7 come from $LEAN_MIGRATE_ROOT/train
require("reward")
from reward import QueueVerifier, X86VerifierUnavailable, migration_verifier


PATTERNS = {
    "shim_nhds_compact": "Bridge the changed compact-neighborhood statement with `nhdsSet` when needed.",
    "drop_no_goals": "Remove a tactic only when the preceding proof already closed its goals.",
    "drop_dup_decls": "Do not delete duplicate declarations in this statement-preserving task.",
    "drop_bad_alts": "Match induction and cases alternatives to the constructor names and goals Lean reports.",
    "fix_map_aemeasurable": "Measure.map now takes the function, not its AEMeasurable proof.",
    "fix_pairwise_commute": "Adapt an old pairwise commutation proof to `s.Pairwise Commute` with its extra premise.",
    "fix_ne_commute": "Introduce the inequality argument when Lean expects `a ≠ b → Commute a b`.",
    "drop_bad_named_args": "Remove named arguments that the current declaration no longer takes.",
    "bump_heartbeats": "For a genuine synthesis or elaboration timeout, set the relevant heartbeat option.",
    "requalify_unknown": "Use the unique current fully qualified name of a moved declaration.",
    "qualify_shadowed": "Qualify an existing local declaration when a new Mathlib name shadows it.",
    "simp_coeff_add": "For coefficient function equalities, also simplify evaluation with Finsupp.coe_add and Pi.add_apply.",
    "disch_aesm": "Pass the new AEStronglyMeasurable argument to eLpNorm lemmas, for example hh.aestronglyMeasurable.",
    "rw_to_erw": "Try erw for a rewrite that fails to match through reducible definitions.",
    "swap_convert_bullets": "Match convert side goals by shape, not order; try `all_goals first | rfl | simp` if appropriate.",
}
RESIDUAL_SOURCES = frozenset({"errfix", "imports", "declimports", "override"})


def system_prompt(fixer_kinds):
    return ("The input has already had the Lean 4.33.1 → 4.34.0 rewrite rules applied. "
            "Use the 4.34.0 diagnostics to make only the remaining edit. Preserve declarations and their statements. "
            "Restore missing imports when the diagnostics warrant it. Common residual repairs:\n"
            + "\n".join(f"- {kind}: {PATTERNS[kind]}" for kind in fixer_kinds))


def residual_pair(row, apply_rules, verify, prompt, residual_kinds, todo=None):
    original = row["before"]
    recorded = todo_candidate(todo) if todo else None
    before = recorded[0] if recorded else apply_rules(original)
    if before == row["after"]:
        return "no_residual", None
    if recorded:
        errors = recorded[1]
        origin = "recorded_todo"
    elif before == original:
        errors = row["errors_before"]
        origin = "recorded"
    else:
        try:
            info = verify(original, before, module_key(row))
        except (TimeoutError, X86VerifierUnavailable):
            return "verifier_unavailable", None
        if info.get("gate") == "timeout":
            return "verifier_timeout", None
        errors = info["errors_after"]
        for error in errors:
            msg = error.get("msg", "") if isinstance(error, dict) else error
            if "object file " in msg and "of module " in msg and " does not exist" in msg:
                return "verifier_missing_import", None
        origin = "recompiled"
    if not errors:
        return "no_errors", None
    edits = [edit for edit in row["edits"] if not isinstance(edit, dict) or edit.get("kind") in residual_kinds]
    return origin, {**row, "before": before, "errors_before": errors, "edits": edits, "system_prompt": prompt}


def main():
    cli = argparse.ArgumentParser(description="Build windowed SFT for Lean migration errors left after rules.")
    cli.add_argument("--pairs", type=Path, required=True)
    cli.add_argument("--todo", type=Path, help="Pre-fix todo snapshot from the same corpus revision as --pairs.")
    cli.add_argument("--exclude", type=Path, nargs="+", required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--scripts", type=Path, required=True)
    cli.add_argument("--rules", type=Path, required=True)
    cli.add_argument("--verifier-queue", type=Path, required=True)
    cli.add_argument("--workers", type=int, default=4)
    cli.add_argument("--model", default="Goedel-LM/Goedel-Prover-V2-8B")
    args = cli.parse_args()
    rewrite = rules_rewriter(args.scripts, args.rules)
    from decl_imports import FIXERS
    from transformers import AutoTokenizer

    kinds = [kind for kind, _ in FIXERS]
    prompt = system_prompt(kinds)
    residual_kinds = {"imports", "decl_imports", *kinds}
    denied = {module_key(json.loads(line)) for path in args.exclude for _, line in read_jsonl(path)}
    verifier = migration_verifier(QueueVerifier(args.verifier_queue.resolve(), 720), 720)
    entries = {}
    counts = Counter()
    todo = {}
    if args.todo:
        for _, line in read_jsonl(args.todo):
            row = json.loads(line)
            if todo_candidate(row) and not is_sft_only(row):
                todo[module_key(row)] = row
    for _, line in read_jsonl(args.pairs):
        row = json.loads(line)
        module = module_key(row)
        if module in denied:
            counts["held_out"] += 1
        elif not RESIDUAL_SOURCES.intersection(row["source"].split("+")):
            counts["not_residual_source"] += 1
        elif is_sft_only(row):
            counts["declaration_removal"] += 1
        else:
            entries[module] = row
    print(f"Residual candidates: {len(entries)}; excluded: {dict(counts)}", flush=True)

    def prepare(row):
        return residual_pair(row, rewrite, verifier.details, prompt, residual_kinds, todo.get(module_key(row)))

    args.output.mkdir()
    pairs = args.output / "pairs.jsonl"
    kept = Counter()
    with pairs.open("w", encoding="utf-8", buffering=1) as stream, ThreadPoolExecutor(args.workers) as pool:
        for index, (status, row) in enumerate(pool.map(prepare, entries.values()), 1):
            counts[status] += 1
            if row is not None:
                kept[row["source"]] += 1
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            if index % 25 == 0:
                print(f"Processed {index}/{len(entries)}: {dict(counts)}", flush=True)

    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    train, _, rejected = load_pairs([pairs], tokenizer, max_prompt=4096, max_completion=4096, max_length=8192,
                                    val_fraction=0, seed=42, window_mode="sft", max_per_edit_signature=64)
    trained = {module_key(row) for row in train}
    if trained & denied:
        raise ValueError("Residual SFT leaked an evaluation module")
    manifest = {"counts": dict(counts), "modules_by_source": dict(kept), "train_modules": len(trained),
                "train_windows": len(train), "without_usable_windows": rejected, "evaluation_modules_excluded": len(denied)}
    (args.output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest), flush=True)


if __name__ == "__main__":
    main()
