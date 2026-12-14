import argparse
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from math import comb
from pathlib import Path

from data import load_pairs, sft_only_files
from _external import require  # reward / prepare_round7 come from $LEAN_MIGRATE_ROOT/train
require("reward")
from reward import QueueVerifier, migration_verifier, score, verify_windows
from windows import diagnostic_windows, window_prompt

GENERATION_BATCH_PROMPTS = 32


def prompt_ids(tokenizer, prompt):
    if isinstance(prompt, list):
        return tokenizer.apply_chat_template(prompt, tokenize=True, add_generation_prompt=True)
    return tokenizer.encode(prompt)


def retry_windows(row, result, llm, params, lora, verifier, scripts, max_prompt, generations, key):
    candidate, info = result
    errors = info.get("errors_after", ())
    if info["reward"] >= 0.9 or not errors:
        return info["reward"]
    spans = diagnostic_windows(candidate, errors)
    tokenizer = llm.get_tokenizer()
    prompts = []
    system_prompt = row.get("system_prompt")
    for start, end in spans:
        prompt = window_prompt(candidate, errors, start, end, other_windows=spans, residual=system_prompt is not None)
        if system_prompt is not None:
            prompt = [{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}]
        ids = prompt_ids(tokenizer, prompt)
        if len(ids) <= max_prompt:
            prompts.append((start, end, ids))
    if not prompts:
        return info["reward"]
    edits = generations.get(key) if generations is not None else None
    if edits is None:
        retry = params.clone()
        retry.n = 1
        generated = llm.generate([{"prompt_token_ids": ids} for _, _, ids in prompts], retry, lora_request=lora)
        if len(generated) != len(prompts):
            raise RuntimeError("vLLM did not return one result for each retry window.")
        edits = [(a, b, item.outputs[0].text) for (a, b, _), item in zip(prompts, generated)]
        if generations is not None:
            generations.save({key: edits})
    _, final = verify_windows(row["before"], row["file"], edits, verifier, scripts, source=candidate)
    return max(info["reward"], final["reward"])


def pass_at_k(n, correct, k):
    if not 1 <= k <= n or not 0 <= correct <= n:
        raise ValueError("Require 1 <= k <= n and 0 <= correct <= n.")
    return 1 - comb(n - correct, k) / comb(n, k)


def load_checkpoint(path, value="rewards", *, key_fields=("split", "file")):
    completed = {}
    if not path.is_file():
        return completed
    with path.open("rb+") as stream:
        while line := stream.readline():
            if not line.endswith(b"\n"):
                stream.truncate(stream.tell() - len(line))
                break
            record = json.loads(line)
            key = tuple(record[field] for field in key_fields)
            if key in completed:
                raise ValueError(f"Duplicate evaluation checkpoint: {key}")
            completed[key] = record[value]
    return completed


class EvalGenerations:
    def __init__(self, path, *, resume):
        self.path = path
        if not resume:
            path.unlink(missing_ok=True)
        self.completed = load_checkpoint(path, "completions", key_fields=("split", "file", "attempt"))

    def get(self, key):
        return self.completed.get(key)

    def save(self, records):
        with self.path.open("a", encoding="utf-8") as stream:
            for (split, file, attempt), completions in records.items():
                stream.write(json.dumps({"split": split, "file": file, "attempt": attempt,
                                         "completions": completions}) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        self.completed.update(records)


def batches_by_prompt_count(rows):
    batch, count = [], 0
    for row, parts in rows:
        if batch and count + len(parts) > GENERATION_BATCH_PROMPTS:
            yield batch
            batch, count = [], 0
        batch.append((row, parts))
        count += len(parts)
    if batch:
        yield batch


def file_completions(name, rows, llm, params, lora, generations):
    pending = []
    for row in rows:
        parts = row.get("windows", [row])
        key = (name, row["file"], 0)
        saved = generations.get(key) if generations is not None else None
        if saved is None:
            pending.append((row, parts))
        else:
            yield row, parts, saved
    tokenizer = llm.get_tokenizer()
    for batch in batches_by_prompt_count(pending):
        prompts = [{"prompt_token_ids": prompt_ids(tokenizer, part["prompt"])}
                   for _, parts in batch for part in parts]
        generated = llm.generate(prompts, params, lora_request=lora)
        if len(generated) != len(prompts):
            raise RuntimeError("vLLM did not return one result for each prompt.")
        results = iter(generated)
        records = {(name, row["file"], 0): [[prediction.text for prediction in next(results).outputs] for _ in parts]
                   for row, parts in batch}
        if any(len(choices) != params.n for saved in records.values() for choices in saved):
            raise RuntimeError(f"Expected {params.n} completions per prompt in {name} evaluation.")
        if generations is not None:
            generations.save(records)
        for row, parts in batch:
            yield row, parts, records[(name, row["file"], 0)]


def evaluate_split(name, rows, skipped, llm, params, lora, verifier, output, scripts=None, *, retry_max_prompt=None,
                   completed=None, generations=None):
    total = len(rows) + skipped
    sums = {k: 0.0 for k in (1, params.n)}

    def accumulate(rewards):
        if len(rewards) != params.n:
            raise ValueError(f"Expected {params.n} rewards in {name} evaluation.")
        count = sum(reward >= 0.9 for reward in rewards)
        for k in sums:
            sums[k] += pass_at_k(params.n, count, k)

    if completed:
        remaining = []
        for row in rows:
            key = (name, row["file"])
            if key in completed:
                accumulate(completed[key])
            else:
                remaining.append(row)
        rows = remaining
    evaluated = total - skipped
    with ThreadPoolExecutor(max_workers=4) as pool:
        for row, parts, completions in file_completions(name, rows, llm, params, lora, generations):
            if len(completions) != len(parts) or any(len(choices) != params.n for choices in completions):
                raise RuntimeError(f"Expected {params.n} completions for {row['file']}.")
            if "windows" in row:
                spans = [(part["window_start"], part["window_end"]) for part in parts]
                samples = [tuple((a, b, text) for (a, b), text in zip(spans, choices))
                           for choices in zip(*completions)]
                def verify(edits):
                    return verify_windows(row["before"], row["file"], edits, verifier, scripts,
                                          source=row.get("repair_source"))
                unique = dict.fromkeys(samples)
                scored = list(pool.map(verify, unique))
                rewards = [retry_windows(row, result, llm, params, lora, verifier, scripts, retry_max_prompt,
                                         generations, (name, row["file"], index))
                           if retry_max_prompt
                           else result[1]["reward"] for index, result in enumerate(scored, start=1)]
            else:
                samples = completions[0]
                measure = lambda text: score((text, row["before"], row["file"]), verifier=verifier)
                unique = dict.fromkeys(samples)
                rewards = list(pool.map(measure, unique))
            by_sample = dict(zip(unique, rewards))
            rewards = [by_sample[text] for text in samples]
            accumulate(rewards)
            output.write(json.dumps({"split": name, "file": row["file"],
                                     "source": row.get("source"), "completions": samples, "rewards": rewards}) + "\n")
            output.flush()
            if generations is not None:
                os.fsync(output.fileno())
    return {
        "files": total, "evaluated": evaluated, "over_token_budget": skipped,
        **{f"pass@{k}": value / total for k, value in sums.items()},
    }


def main():
    cli = argparse.ArgumentParser(description="Score vLLM Lean migrations on paired and unresolved holdouts.")
    cli.add_argument("--model", required=True)
    cli.add_argument("--adapter", type=Path)
    cli.add_argument("--pairs", nargs="+", required=True, type=Path)
    cli.add_argument("--todo", nargs="+", required=True, type=Path)
    cli.add_argument("--source-root", required=True, type=Path)
    cli.add_argument("--verifier-queue", required=True, type=Path)
    cli.add_argument("--verifier-timeout", type=float, default=420)
    cli.add_argument("--output-dir", required=True, type=Path)
    cli.add_argument("--samples", type=int, default=4)
    cli.add_argument("--max-prompt", type=int, default=4096)
    cli.add_argument("--max-completion", type=int, default=4096)
    cli.add_argument("--tensor-parallel-size", type=int, default=1)
    cli.add_argument("--seed", type=int, default=42)
    cli.add_argument("--windows", action="store_true", help="Score stitched diagnostic-local replacements.")
    cli.add_argument("--retry-windows", action="store_true", help="Retry failed window samples once with fresh diagnostics.")
    cli.add_argument("--todo-only", action="store_true", help="Use paired data only for verifier preflight.")
    cli.add_argument("--residual-windows", action="store_true",
                     help="Evaluate saved rules-applied todo candidates as residual SFT chat windows.")
    cli.add_argument("--resume", action="store_true", help="Reuse saved generations and scored predictions.")
    args = cli.parse_args()
    if min(args.samples, args.max_prompt, args.max_completion, args.tensor_parallel_size, args.verifier_timeout) <= 0:
        cli.error("Sample count, token budgets, tensor parallel size and verifier timeout must be positive.")
    if args.residual_windows and not (args.windows and args.todo_only):
        cli.error("--residual-windows requires --windows and --todo-only.")

    residual_prompt = None
    profile = args.output_dir / "residual-eval-profile.json"
    if args.residual_windows:
        from prepare_residual_sft import PATTERNS, system_prompt

        residual_prompt = system_prompt(PATTERNS)
        current = {"system_prompt": residual_prompt, "todo_sha256": [
            hashlib.sha256(path.read_bytes()).hexdigest() for path in args.todo]}
        if profile.is_file() or any((args.output_dir / name).exists()
                                    for name in ("predictions.jsonl", "generations.jsonl")):
            if not profile.is_file() or json.loads(profile.read_text(encoding="utf-8")) != current:
                cli.error("Residual eval cannot resume from a different prompt profile or todo snapshot.")
    elif profile.is_file():
        cli.error("Use a separate output directory for legacy and residual evaluations.")

    from vllm import LLM, SamplingParams
    from vllm.lora.request import LoRARequest

    limits = dict(max_prompt=args.max_prompt, max_completion=args.max_completion,
                  max_length=args.max_prompt + args.max_completion, val_fraction=0, seed=args.seed, dedupe_files=True,
                  reward_only=True, excluded_files=sft_only_files(args.pairs))
    llm = LLM(model=args.model, dtype="bfloat16", tensor_parallel_size=args.tensor_parallel_size,
              max_model_len=limits["max_length"], enable_lora=args.adapter is not None, seed=args.seed)
    lora = LoRARequest("lean-migration", 1, str(args.adapter.resolve(strict=True))) if args.adapter else None
    tokenizer = llm.get_tokenizer()
    verifier = QueueVerifier(args.verifier_queue.resolve(), args.verifier_timeout)
    scripts = None
    if args.windows:
        limits["window_mode"] = "eval"
        verifier = migration_verifier(verifier, args.verifier_timeout)
        scripts = Path(os.environ.get("LEAN_MIGRATE_ROOT", Path.home() / "lean-migrate")) / "code/scripts"
    heldout, _, heldout_skipped = load_pairs(args.pairs, tokenizer, excluded_sources=("override",), **limits)
    todo, _, todo_skipped = load_pairs(args.todo, tokenizer, source_root=args.source_root,
                                     residual_eval_prompt=residual_prompt, **limits)
    reference = min(heldout, key=lambda row: len(row["before"])) if args.windows else heldout[0]
    reference_reward = verifier(reference["before"], reference["completion"], reference["file"])
    if reference_reward < 0.9:
        raise SystemExit(f"Verifier preflight failed for {reference['file']!r}: reward={reference_reward}")
    print(f"Verifier preflight: reference_reward={reference_reward}", flush=True)

    params = SamplingParams(n=args.samples, max_tokens=args.max_completion, temperature=0.7, top_p=0.95, seed=args.seed)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if residual_prompt is not None:
        profile.write_text(json.dumps(current), encoding="utf-8")
    summary = {}
    splits = [("todo", todo, todo_skipped)]
    if not args.todo_only:
        splits.insert(0, ("heldout", heldout, heldout_skipped))
    prediction_path = args.output_dir / "predictions.jsonl"
    generations = EvalGenerations(args.output_dir / "generations.jsonl", resume=args.resume)
    completed = load_checkpoint(prediction_path) if args.resume else {}
    expected = {(name, row["file"]) for name, rows, _ in splits for row in rows}
    if (completed.keys() | {key[:2] for key in generations.completed}) - expected:
        raise ValueError("Evaluation checkpoint contains files outside the current splits.")
    if completed:
        print(f"Continuing evaluation from {len(completed)} scored files.", flush=True)
    with prediction_path.open("a" if args.resume else "w", encoding="utf-8") as output:
        for name, rows, skipped in splits:
            summary[name] = evaluate_split(name, rows, skipped, llm, params, lora, verifier, output, scripts,
                                           retry_max_prompt=args.max_prompt if args.retry_windows else None,
                                           completed=completed, generations=generations)
            print(f"{name}: {json.dumps(summary[name])}", flush=True)
    metrics_tmp = args.output_dir / "metrics.json.tmp"
    metrics_tmp.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    metrics_tmp.replace(args.output_dir / "metrics.json")


if __name__ == "__main__":
    main()
