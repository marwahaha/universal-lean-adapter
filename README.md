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

Batches hold files from **one topological level only** (modules at the same depth never import each other). The batch size cap starts at `--batch-base-size` and doubles after every batch, across levels too (capped by `--max-batch-size`); each batch takes `min(cap, files left in the level)`.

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

**Publish every batch to Hugging Face (public dataset repo):**
```sh
pip install -U huggingface_hub     # in the Python the loop runs with (the container overlay on the HPC)
hf auth login                      # once; or export HF_TOKEN=... (never put it in secrets.json)
HF_REPO=<user-or-org>/lean-upgrade-v4.34 sbatch scripts/rule_gen_loop.slurm
```
After each batch one commit lands with: that level's source + `.olean` tarballs (`releases/b_<i>_r_<j>/`), the batch's `batch_summary.json`, `step2_logs.jsonl`, `llm_logs.jsonl.gz` (every fixer and rule-gen request/response with tokens, cost and outcome) and `promotion_report.json`, the ruleset the batch used (`rulesets/r_<j>/`, uploaded once), the cumulative `graph_status.jsonl.gz` (see below), and a regenerated `README.md` naming the last applied ruleset and its hit rate. Uploads run in a background thread: a Hub outage never stops the loop; unfinished pushes are retried before the next batch, at the end of the run, and by `--resume` (state in `OUT/hf_state.json`). To push an existing run by hand: `python3 scripts/hf_push.py --repo <id> --run-dir out/rule_gen_v434 [--dry-run]`.

### Streaming with a rule lab (no per-file LLM repair)

`LAB_BUCKET=b sbatch scripts/rule_gen_loop.slurm -- --init-rules auto` runs two processes in one job:

- **Streamer** (`rule_gen_loop.py --no-llm --watch-ruleset OUT/lab/current`): goes through the corpus level by level and publishes every file that compiles unchanged or after the current rules (releases, `graph_status.jsonl.gz`, Hugging Face). A file still broken is marked `needs_fix` (its dependents `blocked`) and appended to `OUT/broken.jsonl`, the bucket. Before each batch it switches to the lab's newest ruleset.
- **Rule lab** (`scripts/rule_lab.py --watch`): when b broken files are waiting, it takes them, groups them by error (a missing name keeps the name; other messages are grouped with names blanked out) and asks the `rule_gen` model for general rules per group, largest first. The prompt includes the code around each error and, for a missing name, similar names that exist in the target Mathlib plus the Mathlib commit that removed it. A proposal is applied to the whole bucket, and only the files it changes are compiled. It is kept if nothing that compiled breaks and files got fixed (or lost more errors than they gained); otherwise the model is told what happened and tries again (`--attempts`). Kept rules are published to `OUT/lab/current`. Per bucket it prints a table (explained below); `OUT/lab/attempts.jsonl`, `buckets.jsonl` and `llm_logs.jsonl` keep everything.

**Reading the lab's table.** Example:

```
bucket_007: 30 files, compiling 0 -> 6 with l_027, 7 rule set(s) kept, $0.3017
  group                                                        files try decision    chg  fix  brk   err-/+
  Unknown constant `Nat.foo`                                      10   1 rejected     12    0    0    -6/+6
  _ has already been declared                                     10   1 kept          8    3    0    -8/+0
  Type mismatch                                                    6   1 no_rule
```

The first line summarizes the bucket: it had 30 readable files; 0 of them compiled with the lab's ruleset when the bucket was taken and 6 after; the lab's ruleset is now `l_027`; 7 proposals were kept; the model calls cost $0.30.

Each row below it is one proposal (one LLM call) for one error group:

| Column | Meaning |
|---|---|
| `group` | The error the proposal targets. Errors about a missing name keep the name (`Unknown constant \`Nat.foo\``). Other messages have their quoted names replaced by `_`, so the same kind of error across files lands in one group. A file with several kinds of error is in several groups. |
| `files` | How many still-broken files of the bucket have this error when the group is tried. |
| `try` | Which attempt for this group (up to `--attempts`, default 3). After a rejected proposal the model is told what went wrong and tries again. |
| `decision` | `kept`: the rules joined the lab's ruleset (and the streamer picks them up). `rejected`: compiled, but broke a file or did not help enough (see below). `unsafe`: not compiled, because the rules would delete or rename a declaration, change a statement (only plain renames may), or add `sorry`/`admit`/`axiom`/`native_decide`. `no_rule`: the model answered that no general rule fits (the group is not tried again in this bucket). `invalid`: nothing usable (malformed rule, unsafe regex, or rules already present). `llm_error`: the call failed. |
| `chg` | Files of the whole bucket (not only this group) whose text the candidate rules change. Only these are compiled. `0` means the rules matched nothing. |
| `fix` | Of those, files that did not compile before and compile now. |
| `brk` | Of those, files that compiled before and fail now. Any break means `rejected`. |
| `err-/+` | Error count over the changed files: errors that went away / errors that are new (counted per error kind, before vs after). `-8/+0` is clean progress; `-3/+30` means the rules made things much worse. |

A proposal is **kept** when `chg > 0`, `brk = 0`, and either `fix > 0` or more errors went away than appeared. So `kept` with `fix 0` (e.g. `-1/+0`) is progress on a file that still has other errors. Empty number columns mean nothing was compiled (`no_rule`, `invalid`, `unsafe`, `llm_error`).

The streamer checks again before it publishes a file fixed by rules (`rule_engine.safe_apply_ruleset`): if the ruleset's custom rules would add `sorry` & co., remove or rename a declaration, or change a statement, their output is dropped for that file (only the standard rename/module rules are kept), the file stays `needs_fix`, and the reason is logged as `rules_rejected` in `step2_logs.jsonl`. So a bad rule that got into a ruleset (for instance one kept before the lab had its safety gate) cannot publish a weakened file.

To check what a run already published, use the read-only audit. It reads the originals the way the job does, so run it in the job's container with the image mounted (a login node has no `unsquashfs` to read the `.sqf` directly):

```bash
singularity exec --overlay $SCRATCH/envs/overlay-15GB-500K.ext3:ro --bind ../envs_0df444a.sqf:/dataset:image-src=/ \
  /share/apps/images/cuda12.1.1-cudnn8.9.0-devel-ubuntu22.04.2.sif /bin/bash -c 'source /ext3/env.sh; \
  python3 scripts/audit_published.py --run-dir out/stream --src /dataset --diff-out out/stream/audit_diffs.txt'
```

Files it could not read are listed as `NOT AUDITED` (exit code 1), not as flagged.

### Files not migrated, and fixing them by hand

After every batch the streamer rebuilds `OUT/failures/` (pushed to Hugging Face with the batch; files that get migrated later are deleted there):

- `failures/index.jsonl`: one row per file not migrated, those blocking the most other files first: category (`needs_fix`, `failed` = timeout/memory cap, `original_broken` = already fails under the old version), `blocks`, Lean's errors after the rules and of the unchanged file, rules applied, Formalpedia link, and the state of a submitted manual fix;
- `failures/src/<path>`: the original source; `failures/after_rules/<path>`: what the current rules make of it, when they change it;
- `failures/README.md`: the rules for a fix, for contributors.

Contributors open a pull request on the dataset that adds `contributions/<path>`. To take fixes in (no Lean needed, safe while the job runs):

```bash
hf download BobBobBobBobBobBobBobBobBobBob/lean-upgrade-v4.34 --repo-type dataset --revision refs/pr/3 \
  --include "contributions/*" --local-dir pr3
python3 scripts/accept_manual_fix.py --run-dir out/stream pr3/contributions --note "PR #3"
```

It rejects fixes that add `sorry` & co., lose a declaration or import new local files, and shows statement changes (e.g. a Mathlib name the rules do not know yet) for review: if you agree, run it again with `--approve-statement-change MODULE` (valid for that exact text). Accepted fixes go to `OUT/manual_fixes/` and `OUT/manual_fixes.jsonl`; the streamer reads that queue between batches, compiles each fix, applies the same checks again and publishes it as `fixed_by_human` (column *By hand* on the card), then re-checks the files that were blocked behind it. A fix that fails is reported in `failures/index.jsonl` (`manual_fix`). Close the pull request afterwards rather than merging it (the fix is published through the pipeline).

A rule may delete or rename one of the file's own declarations only when Lean's error for that file says the name `has already been declared` (the library now provides it: typical for compatibility copies of Mathlib lemmas); statement changes are never allowed. To undo a bad rule in a stopped run, `scripts/revert_published.py --remove-rules ID ... --modules MOD ...` prints what it would change; add `--apply` to do it, then `--resume`.

It applies the same check to every published file that the rules or the LLM changed, and lists each flagged file with its problem, the rules applied to it, and the published files that import it; `--diff-out` gets the diffs.

`--init-rules auto` seeds `r_000` with the Mathlib-mined ruleset in `rules/v4.33.1-v4.34.0/` (removed-alias renames, module moves, binder changes). Rules only run on files that fail unchanged, so a ruleset can never break a file that already compiles. **Re-check:** once the ruleset has changed, the streamer goes back over the `needs_fix` and `blocked` files, level by level, before streaming on. It does this at the next level boundary, at the end of the corpus, or after `--recheck-every` batches (default 10), whichever comes first. A `needs_fix` file is compiled again only if the new rules change its text (otherwise it counts as `recheck_skipped`). A `blocked` file is re-checked once all of its dependencies compile, so a fix carries over to its dependents in the same re-check. Re-check batches are published like any other (`"recheck": true` in `batch_summary.json`). `--no-recheck` turns it off. `LAB_WORKERS` (default 2) sets the lab's Lean workers and `LAB_PROFILE` its `secrets.json` profile. To continue after the 2-day limit, submit again with `-- --resume` (the lab's state is kept in `OUT/lab/`). The lab can also run on its own: `python3 scripts/rule_lab.py --run-dir OUT --src SRC --new-ws WS --bucket-size 100 [--flush]`.

Key flags for `rule_gen_loop.py`:
- `--init-rules {empty,auto,full}`: start $r_0$ empty (default), from Mathlib auto-mined rules, or from `rules/<from>-<to>/`.
- `--max-llm-attempts N`: bounded fixer retries per broken file (default `3`).
- **Fixer replies are edits** (`scripts/fixer_edits.py`): the prompt holds the compiler errors and the file (whole and line-numbered up to 30k chars; for larger files its `import`/`open`/`namespace` lines plus ±15 lines around each error, capped at 40k chars). The model answers `{"edits": [{"line", "search", "replace"}]}`, all edits referring to the file as shown; a `search` must occur once, or several times with `line` (its start line) picking the occurrence. Otherwise the next attempt is told which edit failed and where its text occurs. A whole ```` ```lean ```` file is still accepted for small files. Each exchange in `llm_logs.jsonl.gz` has a `finish_reason` and an `outcome`: `accepted`, `compile_failed`, `truncated` (cut off at `max_tokens`), `empty_reply`, `bad_edits`, `no_edits`, `unparseable`, `rejected_forbidden`, `rejected_header`. `python3 scripts/diagnose_batch.py OUT [b_002]` summarizes them.
- `--min-rulegen-unresolved N` (default `5`): Step 3 runs once at least N files were not fixed by the current ruleset (repaired by the LLM or still broken); until then they carry over to later batches (kept in `loop_state.json`). A level that closes with deferred files runs Step 3 anyway, since those files are only retried under a newer ruleset. Repairs reach the rule-gen model as unified diffs.
- `--defer-failed / --no-defer-failed`: retry unresolved files in the next batch **of the same level** (up to `--max-deferrals`). After a level's last batch they get one level-retry batch, but only if a newer ruleset was promoted since they failed; otherwise their failure is final. Dependents of a final failure are `blocked`.
- `--regression-sample-size N`: number of previously passing files from $b_1 \dots b_{i-1}$ added to this batch's broken files to A/B-test a proposed ruleset.
- **Ruleset gate:** a proposed $r_i$ is accepted only if its *resolution rate* (share of the A/B samples that compile after applying it to their original source) is strictly higher than $r_{i-1}$'s. It may break some previously passing files as long as the net rate rises. Otherwise rule generation is retried with feedback (what it broke/fixed) up to `--max-rulegen-attempts` times (default `3`).
- **Hit rate** of a batch = files fixed by the ruleset alone / files that compile under v4.33.1 but break unchanged under v4.34.0 (`hit_rate`, `broken_new` in `batch_summary.json`).
- `--hf-repo ID` / `--hf-private`: publish each batch to a Hugging Face dataset repo (public unless `--hf-private`; see above).
- `--resume`: continue an interrupted run from `OUT/loop_state.json` (written after every batch) instead of wiping `r_000`; refuses to resume if batch parameters changed.
- LLM failures (HTTP errors, dropped connections, malformed JSON) are retried with `Retry-After`-aware backoff and then recorded per file (`llm_error`) rather than aborting the run. LLM-generated `custom_fixers_NNN.py` and regex rules run isolated (subprocess, scrubbed env, timeout).
- `--old-check {lazy,eager}`: `lazy` (default) checks a file under `v4.33.1` only when it fails under `v4.34.0` (to tell "the upgrade broke it" from "it was already broken"); dependencies' `v4.33.1` `.olean`s are then built on demand. `eager` checks every file under both versions. Batch summaries count `old_skipped` and `old_on_demand`.
- `--stage-dir DIR`: copy each toolchain and the read-only library `.olean`s (Mathlib & co.) to node-local `DIR` once per node (`scripts/lean_stage.py`), so imports read local disk instead of `$SCRATCH`. Files are copied by 32 threads, both versions at once. `rule_gen_loop.slurm` sets it to `/state/partition1/lean-stage-$USER` (the node's local disk, kept after the job so the next job on that node reuses the ~22 GB copy; falls back to `$SLURM_TMPDIR`, which is deleted after each job). `STAGE_DIR=` disables it. A copy's name includes a fingerprint of its source, so a new Mathlib cache gets a fresh copy and the stale one is removed. Nothing is staged if there is not enough space.
- Persistent workers write each passing file's `.olean` themselves (no second `lean -o` compile), and files with the same imports are checked back to back so workers reuse loaded environments. Timeouts and worker crashes are counted separately (`timeouts`, `worker_failures`) and never sent to the LLM.
- `--worker-memory-mb MB` / `--worker-threads N`: per-worker `lean -M` / `lean -j`. Lean measures the cap against the worker's resident memory, which includes the mapped `.olean`s of its cached import environments. So before a file, a worker is restarted if it is past 50% of its cap and the file needs different imports, or past 85% with the same imports (`worker_recycles`), and a file that hits the cap on a worker that had served earlier files is re-run once on a fresh worker (`memory_retries`). Only a cap hit on a fresh worker is recorded as `memory_limit` (counted in `memory_limits`, never sent to the LLM), instead of the whole job being OOM-killed. The run stops at startup if the cap is too low to import Mathlib. `rule_gen_loop.slurm` defaults: the job's memory minus 16 GB, split over both versions' workers (`--mem=128GB`, `PERSISTENT_WORKERS=4` → 14336 MB each) and CPUs / `PERSISTENT_WORKERS` threads; override with `WORKER_MEMORY_MB` (0 = no cap) and `WORKER_THREADS`.
- `--skip-new-leaf-oleans`: skip emitting `v4.34.0` `.olean`s for leaf modules (`in_degree == 0`) during rule-discovery runs (old `v4.33.1` leaf `.olean`s are already skipped unless `--emit-all-old-oleans` is set).

Outputs under `out/rule_gen_v434/`:
- `batches/b_<i>/step2_logs.jsonl`, `llm_logs.jsonl.gz`, `promotion_report.json` (one entry per rule-gen attempt), `batch_summary.json` (incl. `level`, `level_retry`, `hit_rate`)
- `graph_status.jsonl.gz`: the Step 0 graph row (`module`, `path`, `depth`, `topo_rank`, `deps`, `mathlib_imports`) of every file processed so far, plus what the upgrade did to it: `status` (last detailed outcome), `new_status` (`ok`/`error`/`blocked`/`olean_emit_failed`/`needs_fix`; `null` while deferred), `old_status` (`null` = not checked), `changed`, `fixed_by` (`rules`/`llm`), `batch`, `ruleset`, `llm_calls`, `rule_edits`. Rewritten after every batch (a file seen again replaces its line); `graph.jsonl` itself is never modified.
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
| `scripts/fp_step0_graph.py`, `fp_step0_graph.slurm` | Step 0: scan Formalpedia (dir or `.sqsh`), build dependency graph, topo sort, stats, and level-pure doubling batches |
| `notebooks/step0_analysis.ipynb` | Explore Step 0 output: depth/parallelism profile, hubs and blast radius, Mathlib import sets, missing deps/cycles, batch validation, per-module neighbourhood (`pip install pandas matplotlib networkx`) |
| `scripts/rule_gen_loop.py`, `rule_gen_loop.slurm` | Steps 1–3: parallel depth-layered `v4.33.1` compile, `v4.34.0` rules + LLM repair, rule synthesis, A/B gating, releases |
| `scripts/hf_push.py` | Commit each finished batch (tarballs, logs, ruleset, README with last ruleset + hit rate) to a public Hugging Face dataset repo; used by `rule_gen_loop.py --hf-repo`, also runnable by hand |
| `scripts/rule_lab.py`, `run_with_lab.sh` | Rule lab: buckets of broken files from a `--no-llm` stream -> rules verified by compiling only the files they change |
| `scripts/audit_published.py` | Read-only audit of a run's changed published files: statement changes, removed declarations, `sorry` & co. |
| `scripts/failures.py` | Builds `OUT/failures/` after every batch: every file not migrated, with errors, original source and the rules' partial output (pushed to HF) |
| `scripts/accept_manual_fix.py` | Takes hand-made fixes of files in `failures/` into a running or resumed stream (checked, queued, published as `fixed_by_human`) |
| `scripts/revert_published.py` | Stopped run: remove bad custom rules from the live rulesets and un-publish files (back to `needs_fix`, importers `blocked`, releases rebuilt, re-check queued). Dry run unless `--apply` |
| `scripts/fixer_edits.py` | Fixer prompts with the errors and the relevant part of the file; applies the model's search/replace edits |
| `scripts/lean_stage.py` | Copy toolchains and Mathlib `.olean`s to node-local disk once per node (parallel copy, freshness check) |
| `scripts/diagnose_batch.py` | Read-only summary of a batch: failing originals grouped by error, every LLM exchange with its outcome |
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
