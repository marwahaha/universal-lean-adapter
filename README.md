# lean-upgrade (`universal-lean-adapter`)

A version-aware system for upgrading Lean 4 / Mathlib projects—and large corpora such as Formalpedia—from one Lean release to the next.

## Objectives

1. **Verified, Non-Destructive Migration:** Upgrade legacy Lean 4 / Mathlib files across releases (`v4.33.1 -> v4.34.0`, `v4.34.0 -> v4.34.1`, `v4.34.1 -> v4.35.0`, or custom pairs) with strict acceptance gates: zero compiler errors on the target toolchain, preserved theorem/lemma headers (or `Meta.isDefEq` AST checks), and no newly introduced `sorry`, `admit`, `axiom`, `native_decide`, or unsafe kernel bypasses.
2. **Iterative Rule Induction (`rule-gen-update`):** Starting from an initial ruleset $r_0$ (e.g. `empty`), walk Formalpedia in topological dependency order using doubling batches ($|b_1| = 100, 200, 400, \dots$), repair broken files via an API LLM (`OpenMath` / `nrp.ai`), synthesize generalizable deterministic rulesets $r_1, r_2, \dots$, A/B regression-test each rule against previously passing files, and skip LLM calls whenever $r_{i-1}$ already handles a batch.
3. **High-Throughput Lean Execution & Zero-Unpack Scale:** Keep Mathlib `.olean` environments warm in persistent Lean workers (`PersistentWorker.lean` + `lean_worker_pool.py`), parallelize across topological depth layers, skip unnecessary leaf `.olean` builds, support reading directly from SquashFS (`.sqsh`) archives without unpacking the full corpus, and optionally preload `shim/olean_pack.so` to avoid `mmap` / file-descriptor limits.
4. **Full Telemetry & `<50MB` Reproducible Releases:** Log per-file and per-batch `lean_calls`, `kernel_wall_s`, `heartbeats` (`IO.getNumHeartbeats`), `wall_s`, `max_rss_kb`, `tokens`, and `$ cost`, and package migrated sources and `.olean`s by topological level (`level_000/`, `level_001/`, ...) into strictly `< 50 MB` `.tar.gz` tarballs.

---

## Documentation

- [docs/PROCESS.md](docs/PROCESS.md): core rules-first + prover fallback pipeline, statuses, and results
- [docs/EVAL_PAIRS.md](docs/EVAL_PAIRS.md): cross-version evaluation and Formalpedia statement/proof checks
- [docs/ADDING_A_VERSION.md](docs/ADDING_A_VERSION.md): generating deterministic rules for a new Lean/Mathlib pair
- [docs/TRAINING.md](docs/TRAINING.md): fine-tuning `Goedel-Prover-V2-8B` on diagnostic windows
- [docs/BENCHMARK.md](docs/BENCHMARK.md): Formalpedia pinned tier benchmark manifests
- [docs/REPORT_CARD.md](docs/REPORT_CARD.md): automated Formalpedia tier report card (`scripts/run_report_card.py`)
- [docs/FUTURE_WORK.md](docs/FUTURE_WORK.md): next version pairs and roadmap

---

## Quick Start: Iterative Rule-Gen Pipeline (`rule-gen-update`)

### 1. Step 0 — Build the Formalpedia Dependency Graph & Stats

Step 0 scans `Definitions/`, `Theorems/`, and `Solutions/` without invoking Lean, producing `graph.jsonl`, `edges.tsv.gz`, `topo_order.txt`, `stats.{json,md}`, and `batches/b_001.txt ...`.

**Local / unpacked directory:**
```sh
python3 scripts/fp_step0_graph.py \
  --src /path/to/formalpedia/envs/0df444a \
  --out out/step0_fp -j 16 --batch-base-size 100 --write-batches
```

**NYU HPC Slurm with `.sqsh` archive (zero unpacking via Singularity `--bind`):**
```sh
mkdir -p slurm_out
DATASET_SQSH=/scratch/.../0df444a.sqsh sbatch scripts/fp_step0_graph.slurm
tail -f slurm_out/slurm_<jobid>.out
```

*(If running outside Singularity without mounting, pass `--src /path/to/0df444a.sqsh`; `squashfs_reader.py` automatically detects root/`0df444a/`/`envs/0df444a/` prefixes and uses `PySquashfsImage` or chunked `unsquashfs`.)*

### 2. Set Up Lean Workspaces & API Keys

```sh
# Create Lake workspaces with prebuilt Mathlib .oleans for source and target versions
env/setup_env.sh --source-version v4.33.1 ~/work/envs /path/to/0df444a v4.33.1 v4.34.0

# Configure gitignored API keys and endpoints (OpenMath / nrp.ai)
cp secrets.example.json secrets.json
# Edit secrets.json with your fixer and rule_gen base_url, api_key, model, and pricing
```

### 3. Steps 1–3 — Run the Topological Rule-Gen Loop

**Local execution:**
```sh
python3 scripts/rule_gen_loop.py \
  --step0-dir out/step0_fp \
  --src /path/to/0df444a \
  --old-ws ~/work/envs/v4.33.1 \
  --new-ws ~/work/envs/v4.34.0 \
  --out out/rule_gen_v434 \
  --secrets secrets.json \
  --init-rules empty \
  --batch-base-size 100 \
  -j 16 --persistent-workers 8
```

**NYU HPC Slurm with `.sqsh` mounted read-only:**
```sh
DATASET_SQSH=/scratch/.../0df444a.sqsh sbatch scripts/rule_gen_loop.slurm
tail -f slurm_out/slurm_<jobid>.out
```

Key flags for `rule_gen_loop.py`:
- `--init-rules {empty,auto,full}`: start $r_0$ empty (default), from Mathlib auto-mined rules, or from `rules/<from>-<to>/`.
- `--max-llm-attempts N`: bounded fixer retries per broken file (default `3`).
- `--defer-failed / --no-defer-failed`: move unresolved files and blocked dependents to the next batch to retry under newly synthesized $r_i$ (up to `--max-deferrals`).
- `--regression-sample-size N`: number of previously passing files from $b_1 \dots b_{i-1}$ used to A/B-gate each newly proposed rule.
- `--resume`: continue an interrupted run from `OUT/loop_state.json` (written after every batch) instead of wiping `r_000`; refuses to resume if batch parameters changed.
- LLM failures (HTTP errors, dropped connections, malformed JSON) are retried with `Retry-After`-aware backoff and then recorded per file (`llm_error`) rather than aborting the run. LLM-generated `custom_fixers_NNN.py` and regex rules run isolated (subprocess, scrubbed env, timeout).
- `--skip-new-leaf-oleans`: skip emitting `v4.34.0` `.olean`s for leaf modules (`in_degree == 0`) during rule-discovery runs (old `v4.33.1` leaf `.olean`s are already skipped unless `--emit-all-old-oleans` is set).

Outputs under `out/rule_gen_v434/`:
- `batches/b_<i>/step2_logs.jsonl`, `promotion_report.json`, `batch_summary.json`
- `rulesets/r_<i>/` (`renames.jsonl`, `modules.jsonl`, `binder_changes.jsonl`, `arg_rules.jsonl`, `custom_rules.jsonl`, optional `custom_fixers.py`)
- `releases/b_<i>_r_<j>/` (level-organized `<50MB` source tarballs, separate `<50MB` `.olean` tarballs, ruleset + logs tarball, and `manifest.json`)
- `run_summary.json`

---

## Quick Start: Classic Rules + Local Prover Pipeline

```sh
# 1. Rules + compiler-error fixers only
scripts/upgrade.py --from v4.33.1 --to v4.34.0 \
  --ws ~/work/envs/v4.34.0 --src /path/to/project --out out --targets MyLib -j 30

# 2. With a model fallback (any command turning {in} rows into {out} candidates)
ALPHA_HOST=user@gpu-login scripts/upgrade.py --from v4.33.1 --to v4.34.0 \
  --ws ~/work/envs/v4.34.0 --src /path/to/project --out out --targets MyLib \
  --model-cmd 'scripts/alpha_model.sh {in} {out} {from} {to}' --rounds 2
```

Results are written to `out/report.json`, `out/failing.jsonl`, `out/model_verified.<round>.jsonl`, and `out/src/`.

## Running Tests

```sh
PYTHONPATH=. python3 -m unittest discover -s tests
```

---

## Module Layout

### Iterative Rule-Gen & Packaging (`rule-gen-update`)
| Path | What |
|---|---|
| `scripts/fp_step0_graph.py`, `fp_step0_graph.slurm` | Step 0: scan Formalpedia (dir or `.sqsh`), build dependency graph, topo sort, stats, and doubling batches |
| `notebooks/step0_analysis.ipynb` | Explore Step 0 output: depth/parallelism profile, hubs and blast radius, Mathlib import sets, missing deps/cycles, batch validation, per-module neighbourhood (`pip install pandas matplotlib networkx`) |
| `scripts/rule_gen_loop.py`, `rule_gen_loop.slurm` | Steps 1–3: parallel depth-layered `v4.33.1` compile, `v4.34.0` rules + LLM repair, rule synthesis, A/B gating, releases |
| `scripts/rule_engine.py` | Manage rulesets $r_i$ (`empty`/`auto`/`full`), apply JSONL + regex/error-regex + `custom_fixers.py`, A/B regression filter |
| `scripts/llm_api.py`, `secrets.example.json` | OpenAI-compatible API client for `OpenMath` / `nrp.ai` reading gitignored `secrets.json` with token/cost tracking |
| `scripts/pack_topo_tarballs.py` | Group migrated `.lean` and `.olean` files into `level_<DDD>/` directories and pack strictly `< 50 MB` `.tar.gz` chunks |
| `scripts/squashfs_reader.py` | Read headers and selectively extract per-batch `.lean` files from `.sqsh` archives without unpacking the whole dataset |

### Core Migration & Deterministic Rules
| Path | What |
|---|---|
| `scripts/upgrade.py` | End-to-end migration driver: DAG rules, candidate verification via persistent workers, model rounds, rebuild, `report.json` |
| `scripts/dag_build.py` | Build a Lean project in import-DAG order with FD-budgeting, rule/fixer probes, and kernel telemetry |
| `scripts/apply_rules.py` | Apply constant, module, binder, and argument rewrite rules outside comments and string literals |
| `scripts/decl_imports.py`, `import_closure.py`, `removal_hints.py` | Compiler-error-driven fixers, transitive import restoration, and Mathlib removal commit hints |
| `scripts/build_rules.py`, `build_pair_rules.py`, `binder_changes.py`, `type_successors.py` | Extract rename, deprecation, binder, and import-graph rule sets from two Mathlib Lake workspaces |
| `scripts/reward.py`, `verify_fix.py`, `compile.py`, `migrate.py` | Compilation wrappers, forbidden-construct checks, theorem-header invariance, and SFT/RL pair verification |
| `rules/<from>-<to>/` | Pre-built rule sets (`v4.33.1-v4.34.0`, `v4.34.0-v4.34.1`, `v4.34.1-v4.35.0`) |
| `--overrides DIR` (flag of `upgrade.py` / `dag_build.py`) | Optional user-supplied directory of hand-written fixes (`Module/Path.lean`), tried before mechanical rules; not shipped in the repo |

### Persistent Lean Workers, Progress & System Shims
| Path | What |
|---|---|
| `lean/PersistentWorker.lean`, `scripts/lean_worker_pool.py` | Persistent `lean --run` worker pool caching imported `Environment`s by import-header hash and reporting `IO.getNumHeartbeats` |
| `scripts/progress.py` | Timestamped, flushed Slurm `tail -f` progress bars with rate, ETA, active modules, and stall `HEARTBEAT` watchdog |
| `shim/olean_pack.c`, `shim/olean_nommap.c`, `scripts/olean_pack.py`, `scripts/local_toolchain.py` | `LD_PRELOAD` `.olean` pack shims and NVMe toolchain staging to prevent kernel `mmap` / file-descriptor exhaustion |
| `env/setup_env.sh` | Set up versioned Lake workspaces with prebuilt Mathlib `.olean` caches |

### Evaluation, Benchmarks & Training
| Path | What |
|---|---|
| `scripts/eval_pairs.py`, `check_statements.py`, `eval_baseline.py` | Cross-version rule evaluation, batched statement checks, and rules-only held-out baselines |
| `scripts/run_report_card.py`, `make_tiers.py`, `publish_eval_progress.py` | Automated Formalpedia tier report-card runner, keyed BLAKE2b tier generator, and progress publisher |
| `scripts/collect.py`, `summarize.py`, `hubs.py`, `sample.py`, `alpha_model.sh`, `replay_model.sh` | Migration run merging, error summaries, blocker-hub ranking, and Slurm sampler hooks |
| `lean/` | Lean utilities (`BatchStatements.lean`, `GradeProof.lean`, `Deprecations.lean`, `Names.lean`, `Types.lean`, `PersistentWorker.lean`) |
| `train/` | SFT (`sft.py`), GRPO (`rl.py`), diagnostic windowing (`windows.py`), Mathlib history prep (`prepare_mathlib_history.py`), and fallback sampling (`fallback_sample.py`). `rl.py`, `eval.py`, `expert_iter.py`, `reward_worker.py`, `prepare_residual_sft.py`, and `prepare_mathlib_history.py` need the external `lean-migrate` checkout (`reward`, `prepare_round7` modules) at `$LEAN_MIGRATE_ROOT` (default `~/lean-migrate`) |
| `tests/` | Unit tests (`test_fp_step0.py`, `test_rule_gen_pipeline.py`, `test_eval_pairs.py`, `test_make_tiers.py`, `test_reward.py`, `test_contest_site.py`) |
