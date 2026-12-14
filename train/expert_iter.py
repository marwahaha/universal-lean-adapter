import argparse
import errno
import fcntl
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

from data import file_key, module_path, rules_rewriter
from _external import require  # reward / prepare_round7 come from $LEAN_MIGRATE_ROOT/train
require("reward")
from reward import QueueVerifier, lean_source, migration_verifier, publish
from windows import FROM_VERSION, TO_VERSION, diagnostic_windows, diagnostics, stitch, window_prompt

PASS = {"ok", "cached", "unchanged_ok", "ok_cleaned", "unchanged_ok_rules_broke"}
SAMPLE_K = 8
SAMPLE_TEMPERATURE = 0.7


class ResidualSamplingSkipped(ValueError):
    pass


def sample_residual(source, errors, llm, tokenizer, sampling_params, lora, *,
                    k=SAMPLE_K, temperature=SAMPLE_TEMPERATURE, seed=42,
                    from_version=FROM_VERSION, to_version=TO_VERSION, version_header=False):
    spans = diagnostic_windows(source, errors) if source.strip() else []
    if not spans:
        raise ResidualSamplingSkipped("no_windows")
    prompts = [tokenizer.encode(window_prompt(source, errors, a, b, other_windows=spans, residual=True,
                                              from_version=from_version, to_version=to_version,
                                              version_header=version_header))
               for a, b in spans]
    if any(len(ids) > 4096 for ids in prompts):
        raise ResidualSamplingSkipped("prompt_over_4096_tokens")
    params = sampling_params(n=k, max_tokens=4096, temperature=temperature, top_p=0.95, seed=seed)
    results = llm.generate([{"prompt_token_ids": ids} for ids in prompts], params, lora_request=lora)
    if len(results) != len(spans) or any(len(result.outputs) != k for result in results):
        raise RuntimeError(f"Expected {k} completions for every window")
    return [stitch(source, [(a, b, lean_source(result.outputs[index].text))
                           for (a, b), result in zip(spans, results)])
            for index in range(k)]


def retry_descriptor_limit(operation, *args, **kwargs):
    for delay in (1, 2, 4, 8, 16, 30, 30, 30, 30, None):
        try:
            return operation(*args, **kwargs)
        except OSError as exc:
            if exc.errno not in (errno.ENFILE, errno.EMFILE) or delay is None:
                raise
            print(f"Expert prep: {errno.errorcode[exc.errno]}; retrying in {delay}s", flush=True)
            time.sleep(delay)


def read_rows(path):
    with path.open() as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def verified_fix_modules(run):
    try:
        modules = (run / "verified-fix-modules.txt").read_text().split()
    except FileNotFoundError:
        return set()
    return {file_key(module) for module in modules}


def freeze(root, run, shards, s2=None):
    train = root / "train"
    excluded = {file_key(s) for s in (train / "eval_exclude_modules.txt").read_text().split()}
    if len(excluded) != 179:
        raise ValueError("Expected all 179 eval modules")
    old = root / "out/migration"
    grace = [root / f"build/v4.34.0/{job}" for job in (219585, 219586)]
    passed = set()
    for directory in grace:
        status = {r["module"]: r["status"] for r in read_rows(directory / "build.jsonl")}
        passed.update(file_key(m) for m, s in status.items() if s in PASS or s.startswith("fixed_by_"))
    todo = {r["module"]: r for d in [old, *grace] for r in read_rows(d / "todo.jsonl")
            if file_key(r["module"]) not in excluded | passed}
    if s2:
        for row in read_rows(s2):
            if file_key(row["module"]) not in excluded:
                if not row.get("after") or not row.get("errors"):
                    raise ValueError(f"Missing current s2 rules text or diagnostics: {row['module']}")
                todo[row["module"]] = {**row, "current_s2": True}
    run.mkdir()
    repo = root / "data/formalpedia"
    revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    for i in range(shards):
        publish(run / f"todo-{i}.json", [todo[m] for m in sorted(todo)[i::shards]])
    publish(run / "config.json", {"shards": shards, "modules": len(todo), "revision": revision})
    print(f"Expert iteration targets: {len(todo)}; shards: {shards}; corpus: {revision}", flush=True)


def get_verifier(root):
    return migration_verifier(QueueVerifier(root / "train/runs/recovery-20261129/verifier", 1800), 660)


def throttled(verifier, lock, before, after, module):
    with lock.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        return verifier.details(before, after, module)


def original_source(repo, revision, environments, module):
    path = module_path(module).as_posix()
    for environment in environments:
        blob = f"{revision}:envs/{environment}/{path}"
        result = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", blob],
                                capture_output=True, env={**os.environ, "LC_ALL": "C"})
        if result.returncode == 0:
            return result.stdout.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        if b"does not exist in" not in result.stderr and b"exists on disk, but not in" not in result.stderr:
            result.check_returncode()
    return None


def publish_skipped(run, shard, rows):
    path = run / "skipped.jsonl"
    with (run / "skipped.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        other_shards = [row for row in read_rows(path) if row["shard"] != shard] if path.exists() else []
        pending = path.with_suffix(".jsonl.tmp")
        pending.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in (*other_shards, *rows)),
                           encoding="utf-8")
        pending.replace(path)


def prepare(root, run, shard):
    scripts = root / "code/scripts"
    rewrite = retry_descriptor_limit(rules_rewriter, scripts, root / "code/rules/v4.33.1-v4.34.0")
    revision = json.loads(retry_descriptor_limit((run / "config.json").read_text))["revision"]
    repo = root / "data/formalpedia"
    environments = retry_descriptor_limit(
        subprocess.check_output,
        ["git", "-C", str(repo), "ls-tree", "--name-only", f"{revision}:envs"], text=True
    ).splitlines()
    other_environments = [env for env in environments if env != "0df444a"]
    resolved, skipped = [], []
    s2_fallbacks = 0
    for row in json.loads(retry_descriptor_limit((run / f"todo-{shard}.json").read_text)):
        module = row["module"]
        s2_source = row.get("after") if row.get("current_s2") else None
        usable_s2 = s2_source and any(line > 0 for line, _ in diagnostics(row.get("errors") or []))
        known_environments = ["0df444a"] if usable_s2 else ["0df444a", *other_environments]
        before = retry_descriptor_limit(original_source, repo, revision, known_environments, module)
        if before is None:
            if usable_s2:
                before = s2_source
                s2_fallbacks += 1
                print(f"{module}: missing original; using s2 rules text as verifier baseline", flush=True)
            else:
                skipped.append({"module": module, "shard": shard, "reason": "missing_original_and_usable_s2"})
                continue
        resolved.append((row, before))
    retry_descriptor_limit(publish_skipped, run, shard, skipped)
    print(f"Shard {shard} source check: {s2_fallbacks} s2 fallbacks; {len(skipped)} quarantined", flush=True)

    verifier = retry_descriptor_limit(get_verifier, root)
    cases = []
    for row, before in resolved:
        module = row["module"]
        source = row["after"] if row.get("current_s2") else retry_descriptor_limit(rewrite, before)
        if source == row.get("after"):
            errors = row["errors"]
        else:
            verdict = retry_descriptor_limit(throttled, verifier, run.parent / "verifier.lock", before, source, module)
            errors = verdict.get("errors_after", [])
            if verdict.get("ok") and not errors and not verdict.get("gate"):
                print(f"{module}: now passes with rules", flush=True)
                continue
        if not any(line > 0 for line, _ in diagnostics(errors)):
            print(f"{module}: no positioned compiler diagnostics; not sampled", flush=True)
            continue
        cases.append({"module": module, "before": before, "source": source, "errors_before": errors})
    retry_descriptor_limit(publish, run / f"prepared-{shard}.json", cases)
    print(f"Prepared {len(cases)} modules on shard {shard}", flush=True)


def sample(run, batch, adapters, model, sample_tasks):
    shards = json.loads((run / "config.json").read_text())["shards"]
    all_cases = []
    for shard in range(batch, shards, sample_tasks):
        try:
            cases = json.loads((run / f"prepared-{shard}.json").read_text())
        except FileNotFoundError:
            print(f"Shard {shard}: no prepared input; skipping sampling", flush=True)
            publish(run / f"sampled-{shard}.json", {"skipped": "missing_prepared_input"})
        else:
            all_cases.append((shard, cases))
    llm = tokenizer = None
    if any(cases for _, cases in all_cases):
        from vllm import LLM, SamplingParams
        from vllm.lora.request import LoRARequest

        llm = LLM(model=model, dtype="bfloat16", max_model_len=8192, enable_lora=True)
        tokenizer = llm.get_tokenizer()
    for shard, cases in all_cases:
        if cases:
            sample_shard(run, shard, cases, adapters, llm, tokenizer, SamplingParams, LoRARequest)
        else:
            publish(run / f"sampled-{shard}.json", True)


def sample_shard(run, shard, cases, adapters, llm, tokenizer, SamplingParams, LoRARequest):
    if cases:
        fixed = verified_fix_modules(run)
        for i, case in enumerate(cases):
            if file_key(case["module"]) in fixed:
                print(f'{case["module"]}: verified hand fix; not sampled', flush=True)
                continue
            for j, adapter in enumerate(adapters):
                path = run / f"candidates-{shard}-{i}-{j}.json"
                if path.exists() or path.with_suffix(".checked").exists():
                    continue
                lora = LoRARequest(f"expert-{j}", j + 1, adapter)
                try:
                    candidates = sample_residual(case["source"], case["errors_before"], llm, tokenizer, SamplingParams,
                                                 lora, seed=42 + shard * 1000 + i * len(adapters) + j)
                except ResidualSamplingSkipped:
                    print(f'{case["module"]}: no windows or prompt over budget', flush=True)
                    candidates = []
                publish(path, {**case, "candidates": list(dict.fromkeys(candidates)), "adapter": adapter})
    publish(run / f"sampled-{shard}.json", True)


def accepted(verdict):
    return verdict.get("ok") is True and not verdict.get("errors_after") and not verdict.get("gate") \
        and verdict["reward"] >= 0.9


def verify(root, run):
    verifier = get_verifier(root)
    scripts = root / "code/scripts"
    rules_rewriter(scripts, root / "code/rules/v4.33.1-v4.34.0")
    spec = importlib.util.spec_from_file_location("lean_compile_reward", scripts / "reward.py")
    gates = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gates)
    output = run.parent / "accepted.jsonl"
    excluded = {file_key(s) for s in (root / "train/eval_exclude_modules.txt").read_text().split()}
    if len(excluded) != 179:
        raise ValueError("Expected all 179 eval modules")
    shards = json.loads((run / "config.json").read_text())["shards"]
    with (run.parent / "accepted.lock").open("a") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        seen = {(r["module"], r["after"]) for r in read_rows(output)} if output.exists() else set()
        with output.open("a") as stream:
            while True:
                done = all((run / f"sampled-{i}.json").exists() for i in range(shards))
                for path in sorted(run.glob("candidates-*.json")):
                    row = json.loads(path.read_text())
                    module = row["module"]
                    if file_key(module) in excluded:
                        raise ValueError(f"Eval leak: {module}")
                    base = gates.forbidden_counts(row["source"])
                    for after in row["candidates"]:
                        key = (module, after)
                        if after == row["source"] or key in seen or \
                                any(n > base.get(w, 0) for w, n in gates.forbidden_counts(after).items()):
                            continue
                        verdict = throttled(verifier, run.parent / "verifier.lock", row["before"], after, module)
                        if accepted(verdict):
                            pair = {"module": module, "before": row["source"], "after": after,
                                    "errors_before": row["errors_before"]}
                            stream.write(json.dumps(pair, ensure_ascii=False) + "\n")
                            stream.flush()
                            os.fsync(stream.fileno())
                            seen.add(key)
                            print(f"Accepted {len(seen)}: {module}", flush=True)
                    path.rename(path.with_suffix(".checked"))
                if done:
                    return
                time.sleep(5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("freeze", "prepare", "sample", "verify"))
    parser.add_argument("--root", type=Path, default=Path.home() / "lean-migrate")
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--shards", type=int, default=32)
    parser.add_argument("--s2", type=Path)
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--sample-tasks", type=int, default=32)
    parser.add_argument("--adapter", action="append")
    parser.add_argument("--model", default="Goedel-LM/Goedel-Prover-V2-8B")
    args = parser.parse_args()
    if args.action == "freeze":
        freeze(args.root, args.run, args.shards, args.s2)
    elif args.action == "prepare":
        prepare(args.root, args.run, args.shard)
    elif args.action == "sample":
        sample(args.run, args.shard, args.adapter, args.model, args.sample_tasks)
    else:
        verify(args.root, args.run)


if __name__ == "__main__":
    main()
