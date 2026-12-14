# Code Review Issues

> **Status (2026-12-13): all issues below have been addressed** (93 unit tests pass; nothing executed against real Lean/HPC yet).
> Remaining caveats:
> - #3: `reward` / `prepare_round7` were never in this repo. `train/_external.py` now loads them from `$LEAN_MIGRATE_ROOT/train/` with a clear error; the modules themselves still need to be committed or provided.
> - `permute_mk_out` is idempotent only when binder names follow a recognisable convention; `shift_tfae` skips 0-based files whose indices are all ≥ 1.
> - Interrupted candidate trials are restored via `try/finally`; a SIGKILL mid-trial can still leave a candidate in `OUT/src`.
> - The LLM-fix header gate accepts a header equal to the original **or** to its `r_{i-1}`-rewritten form. A fix needing a statement-level rename not yet covered by any rule is still rejected (needs a design decision).

These come from a quick read-only review of the README and the code. Nothing was run.
✅ = confirmed by reading the code at the cited lines. Every other entry was reported by a reviewer and still needs to be checked.

---

## README vs. Repository

- [x] **`overrides/` doesn't exist.** The Module Layout table lists it ("Example hand-written fixes tried before mechanical rules"), but the folder isn't in the repo. Add the folder or remove the row.
- [x] ✅ **`.sqsh` prefix auto-detection doesn't reach `rule_gen_loop.py`.**
  - The README (Step 0 note) says `squashfs_reader.py` detects `0df444a/` and `envs/0df444a/` prefixes automatically.
  - That detection only runs inside the file-listing code ([scripts/squashfs_reader.py:126-132](scripts/squashfs_reader.py#L126-L132)), which `rule_gen_loop` never calls; it goes straight to `extract_subset`.
  - With `--src x.sqsh`, no `--sqsh-prefix`, and an archive wrapped in a prefix folder, every lookup misses silently and every module ends up `source_blocked: missing_file`.
- [x] **`docs/REPORT_CARD.md` isn't linked** from the Documentation list.

---

## Critical

### 1. ✅ The reward can be gamed ([scripts/reward.py](scripts/reward.py))
`reward.py` decides RL rewards. Through `expert_iter.accepted()` it also decides which outputs become SFT data, so every hole below goes straight into the training set.

- **`#exit` isn't forbidden** ([reward.py:26](scripts/reward.py#L26)). A candidate that adds `#exit` after the imports compiles with zero errors. The theorem text is still there, so `headers()` matches, and it scores about 0.99.
- **Partial credit rewards breaking the file** ([reward.py:65-69](scripts/reward.py#L65-L69)). `0.3·fixed/len(eb) − 0.1·new` compares errors by message text. Adding `import Mathlib.Nonexistent` makes Lean stop on one new error, so every original error counts as "fixed": 0.3 − 0.1 = **0.2** for any file. That is more than a no-op scores, and often more than an honest partial fix.
- **The forbidden-word regex is easy to dodge** ([reward.py:36](scripts/reward.py#L36)). The pattern `(?<![\w.])w(?![\w'])` misses all of these:
  - `sorryAx _ false` and `admitGoal`;
  - `g.admit` inside a custom `elab`/`macro`;
  - `decide +native`, `decide (config := {native := true})`, and `decide:=true` (no spaces);
  - `open Lean in … ofReduceBool`, because only the fully qualified `Lean.ofReduceBool` is listed.
- **Fix:**
  - Add `#exit` and the variants above to the forbidden list.
  - Match on tokens, not on the regex.
  - Pay partial credit only when there are no new errors, or not at all.
  - Better still, check axioms with `#print axioms` or `GradeProof.lean` instead of text matching.

### 2. ✅ The comment/string scanner mishandles the char literal `'"'` ([scripts/apply_rules.py:23-44](scripts/apply_rules.py#L23-L44))
- `code_spans` has no case for `'`, so `'"'` opens a "string" that runs to the next `"`. Code and string regions are swapped for the rest of the file.
- Effects:
  - renames are skipped in real code and applied inside string literals;
  - `forbidden_counts` and `headers` in `reward.py` can be dodged with `have := '"'` / `sorry -- "`.
- Raw strings `r#"…"…"#` also end at the first inner `"`.
- Identifiers inside `s!"{…}"` interpolations are never rewritten.
- **Fix:** handle char literals (`'x'`, `'\''`, `'"'`) and raw strings in `code_spans`.

### 3. ✅ Six `train/` scripts fail at import
- [train/rl.py:15](train/rl.py#L15), [train/eval.py:10](train/eval.py#L10), [train/expert_iter.py:12](train/expert_iter.py#L12), [train/reward_worker.py:10](train/reward_worker.py#L10), [train/prepare_residual_sft.py:9](train/prepare_residual_sft.py#L9) and [train/prepare_mathlib_history.py:11-12](train/prepare_mathlib_history.py#L11-L12) import from `reward` and `prepare_round7`.
- Neither `train/reward.py` nor `prepare_round7.py` exists in the repo.
- `scripts/reward.py` doesn't define the names they import: `LocalVerifier`, `QueueVerifier`, `migration_verifier`, `parallel_reward`, `publish`, `lean_source`, `score` and `verify_windows`.
- **Fix:** commit the missing modules, or document the external checkout (`LEAN_MIGRATE_ROOT`?) they depend on.

### 4. ✅ `dag_build.py` waits forever on macOS ([scripts/dag_build.py:41-46](scripts/dag_build.py#L41-L46), [:183](scripts/dag_build.py#L183))
- `files_used()` returns `1 << 30` when `/proc/sys/fs/file-nr` is missing, and `while files_used() > a.fd_budget: sleep` never exits.
- `upgrade.py` always calls `dag_build`, so the whole pipeline stalls without an error on non-Linux machines.
- **Fix:** return 0, or skip budgeting, when `/proc` is absent.

### 5. ✅ LLM-generated `custom_fixers.py` runs inside the main process ([scripts/rule_engine.py:76-88](scripts/rule_engine.py#L76-L88), [:114-122](scripts/rule_engine.py#L114-L122), [:213-216](scripts/rule_engine.py#L213-L216))
- The file is only checked with `compile()`, then loaded with `exec_module` on every `apply_ruleset` call, from up to 16 threads at once.
- It can read `secrets.json` and use the network.
- `while True:` hangs a worker forever.
- `sys.exit()` (a `SystemExit`, which `except Exception` doesn't catch) kills the whole run.
- LLM-written regex rules (`_apply_regex_outside_comments`, [:63](scripts/rule_engine.py#L63)) have no timeout, so a catastrophic-backtracking pattern hangs a batch.
- **Fix:** run fixers in a subprocess with a timeout and no secrets in its environment; use the `regex` module with a timeout for LLM-written patterns.

---

## High

### 6. One LLM failure ends a multi-day run ([scripts/rule_gen_loop.py:436](scripts/rule_gen_loop.py#L436), [:505](scripts/rule_gen_loop.py#L505), [:529](scripts/rule_gen_loop.py#L529), [:536](scripts/rule_gen_loop.py#L536); [scripts/llm_api.py:99-106](scripts/llm_api.py#L99-L106))
- `chat` raises right away on HTTP 400 (for example, a file that exceeds the context window), and also after 4 retries (about 22 s of backoff, too short for a 429 rate limit).
- `ConnectionResetError`, `RemoteDisconnected` and `IncompleteRead` raised during `resp.read()` aren't caught.
- `extract_json_payload` raises `ValueError` when the rule-gen reply isn't valid JSON.
- Any of these propagates through `ex.map(...)` and ends `run_loop`.
- There is no resume: `init_ruleset` wipes `r_000`.
- **Fix:** catch these per file and record the failure; use longer backoff that honors `Retry-After`; add `--resume`.

### 7. The A/B gate tests each rule alone, then promotes them together untested ([scripts/rule_engine.py:252-298](scripts/rule_engine.py#L252-L298))
- Each rule is tested on its own, then all accepted rules are merged without retesting. Example: `A→B` and the regex `B→C(x)` each pass alone but break files together.
- A newly accepted `custom_fixers.py` overwrites the previous one instead of merging with it ([:216](scripts/rule_engine.py#L216)).

### 8. The main rename pass can rewrite a short name from a different namespace ([scripts/apply_rules.py:84-104](scripts/apply_rules.py#L84-L104), [:442](scripts/apply_rules.py#L442))
- With `open Nat Int` and the rule `Int.foo → Int.foo'`, a bare `foo` that meant `Nat.foo` is rewritten.
- `opened_namespaces` scans the whole raw file. An `open X in` that applies to one declaration, or an `open` line inside a comment, turns on short-name rewrites everywhere.
- `apply_args` already does this correctly (around [:334](scripts/apply_rules.py#L334)): it checks `f"{o}.{tok}" in new_names` and uses `scoped_opens`. Use the same logic in the main pass.

### 9. The header check compares theorem text only ([scripts/reward.py:28-29](scripts/reward.py#L28-L29), [:54](scripts/reward.py#L54))
- `variable (hF : False)` with `include hF`, or `variable [Fact False]`, above an unchanged theorem adds a hypothesis that can prove anything.
- `open X in`, `local notation`, `local instance`, or redefining a `def` from the same file can change what a theorem means while its text stays the same.
- Headers are keyed by short name, so two theorems with the same name in different namespaces collide.
- A theorem without `:=` (`where` or `|` equations) makes the lazy `.*?:=` swallow the next declaration.
- `GradeProof.lean` would catch some of this, but it only runs in `eval_pairs --grade-proofs`; the training reward never runs it.

---

## Medium

### Rule-gen pipeline
- [x] **Failing samples are rewritten twice** ([rule_gen_loop.py:466](scripts/rule_gen_loop.py#L466), [:545](scripts/rule_gen_loop.py#L545)).
  - `before` already has r_{i-1} applied, and `ab_filter_rules` applies the ruleset again.
  - Rules that change text again when re-applied are judged on text that never occurs in a real run.
  - Only LLM-repaired files become samples, so a batch with nothing but unresolved failures can never promote a rule.
- [x] **The regression gate assumes r_{i-1} keeps passing files passing, but never checks** ([rule_engine.py:264-265](scripts/rule_engine.py#L264-L265); [rule_gen_loop.py:390-401](scripts/rule_gen_loop.py#L390-L401)).
  - `unchanged_ok` files skip the ruleset entirely.
  - LLM-fixed files never join `passing_history`.
- [x] **Files still deferred after the last batch disappear** ([rule_gen_loop.py:518](scripts/rule_gen_loop.py#L518), [:604](scripts/rule_gen_loop.py#L604)). `deferred_queue` is never drained, so those files get no final status and appear in no release.
- [x] **`.olean` emission failures are ignored** ([rule_gen_loop.py:358](scripts/rule_gen_loop.py#L358), [:393](scripts/rule_gen_loop.py#L393), [:414](scripts/rule_gen_loop.py#L414), [:458](scripts/rule_gen_loop.py#L458)).
  - The `ok` result is thrown away, so the module is still marked ok.
  - Its dependents then fail, which causes spurious `source_error` statuses and wasted LLM "repairs".
- [x] **Cycle nodes get wrong depths** ([fp_step0_graph.py:158-171](scripts/fp_step0_graph.py#L158-L171)).
  - Nodes left over by Kahn's algorithm are added alphabetically.
  - `compute_depths` ignores dependencies that don't have a depth yet, so a module can share a depth with its own dependency and the two run in parallel.
  - Add a warning when cycles are found.
- [x] **One oversized file crashes packing** ([pack_topo_tarballs.py:73-76](scripts/pack_topo_tarballs.py#L73-L76)).
  - `ValueError` propagates out of `run_loop` and no partial manifest is written.
  - The check `>` allows exactly `max_bytes`; use `>=` for "strictly < 50 MB".

### Core migration
- [x] **The FD budget is checked before launch, not enforced** ([dag_build.py:180-186](scripts/dag_build.py#L180-L186)).
  - Lean opens its ~22k `.olean`s seconds after the check.
  - Every `-j` thread (default 96) can pass the check at the same moment, so the node overshoots the budget.
- [x] **The `olean_pack.c` shim can serve outdated bytes** ([shim/olean_pack.c:79](shim/olean_pack.c#L79)).
  - A pack entry is trusted if only the size matches; store and compare dev, inode and mtime.
  - [local_toolchain.py:20](scripts/local_toolchain.py#L20) uses `abspath` rather than `realpath`. A symlinked `dst` then makes the shim miss every lookup, with no warning.
  - `.ready` is created without a lock, so two jobs on the same node can race.
- [x] **Timeouts likely leave orphaned `lean` processes** ([compile.py:21](scripts/compile.py#L21), [upgrade.py:62](scripts/upgrade.py#L62)).
  - `subprocess.run(timeout=…)` kills only `lake`.
  - Use `start_new_session=True` plus `os.killpg`.
  - `compile.py:45` reports `RUSAGE_CHILDREN` maxrss, which is the maximum over all children so far, not per file.
- [x] **`migrate.py` names outputs by file name only** ([migrate.py:30](scripts/migrate.py#L30)). `A/Basic.lean` and `B/Basic.lean` overwrite each other.
- [x] **An interrupted migration leaves the source mirror inconsistent** ([dag_build.py:253-283](scripts/dag_build.py#L253-L283), [:320](scripts/dag_build.py#L320)).
  - If the run dies mid-candidate, a resume sees the cached `.olean` and reports ok, while `OUT/src` keeps the unverified candidate.
  - File writes aren't atomic: they truncate first, then write.
- [x] **Import fixers insert imports in the wrong place.**
  - [decl_imports.py:21-33](scripts/decl_imports.py#L21-L33) only recognizes `^import `. In files that use `module` / `public import` it inserts above the `module` line, and it re-adds imports that are already there.
  - [import_closure.py:11](scripts/import_closure.py#L11), [:42](scripts/import_closure.py#L42) take an `import` line inside a doc comment as the last import.
- [x] **The worker protocol doesn't match responses to requests** ([lean_worker_pool.py:149-187](scripts/lean_worker_pool.py#L149-L187)).
  - A stray JSON line on stdout shifts every later response by one.
  - A response that isn't a dict raises `AttributeError` and leaves the worker out of sync.
  - Echo the module name in each response and check it.
- [x] ✅ **`type_successors.py` crashes on current dumps** ([type_successors.py:11](scripts/type_successors.py#L11)).
  - It unpacks 3 columns, but [Types.lean:20](lean/Types.lean#L20) writes 4.
  - It also matches on `Expr.hash` (possibly only 32 bits), which can produce false `type_match` renames.
- [x] **The `tfae_out_1based` passes run on raw text, and some aren't idempotent.**
  - They don't skip comments or strings.
  - Running `apply_rules.py` (which edits in place) twice turns `h.out 0 2` into `h.out 2 4`.

### Training, eval and scripts
- [x] **Held-out files can leak into training** ([train/data.py:264-270](train/data.py#L264-L270)).
  - `file_key` only normalizes paths that contain `envs/<rev>/`, so `/x/src/Theorems/Foo.lean` never matches `Theorems.Foo`.
  - The holdout exclusions in `training.py`, `expert_iter.py`, `prepare_mathlib_history.py` and `prepare_window_sft.py` can therefore fail silently.
- [x] **Possibly stale baseline cache** ([verify_fix.py:58](scripts/verify_fix.py#L58)). The cache is keyed only on module and source text, not on env, build, toolchain or rules.
- [x] **Unquoted ssh command** ([alpha_model.sh:12-14](scripts/alpha_model.sh#L12-L14)).
  - `$TD`, `$FROM`, `$TO` and `$ADAPTER` go unquoted into a command the remote shell interprets.
  - `mkdir`/`scp` and `sbatch` resolve `$TD` differently, so an absolute `ALPHA_TRAIN_DIR` breaks.

---

## Low

- [x] **Site links aren't checked** ([site/leaderboard.js](site/leaderboard.js)).
  - `model.url` (line 143) and `manifest` (line 126) go into `href` without the `https://` check used for `report` (line 100).
  - `new Date(bad).toISOString()` (line 60) throws, which sends the page to its error state.
  - `progressSource` pulls from a non-main branch, so anyone who can push that branch controls the displayed scores.
- [x] **Slurm scripts:**
  - `"${BIND_ARGS[@]}"` under `set -u` fails on bash < 4.4 when the array is empty.
  - `printf %q` output is embedded in a double-quoted `bash -c` string, so a `$` in any argument is expanded by the outer shell.
- [x] **Out-of-memory risk:** up to 8 cached Mathlib environments × N workers, and `olean_nommap` forces copies.

---

## Checked and Fine

- Graph, topological order and longest-path depth (for graphs without cycles); `in_degree == 0` correctly means a leaf.
- Tarball size: checked after compression, with a 48 MB default.
- `make_tiers.py`: the keyed BLAKE2b split is deterministic, the tiers are nested, and neither the key nor the split leaks.
- `train/windows.py`: no off-by-one errors.
- Persistent worker: timeout, crash and EOF handling, and the cache key.
- `code_spans`: nested `/- -/`, `--` and `\` escapes are handled correctly.
- C shims: no overflows, fd leaks or thread-safety problems found.
- `pages.yml`: minimal permissions, deploys `site/` only.
- `train/launch.sh` and `env/setup_env.sh`: arguments are quoted correctly.
- No API keys are written to logs.
- `leaderboard.js`: never uses `innerHTML`.

---

## Suggested Order

1. Make the reward hard to game (#1, #2, #9) before any more RL or expert-iteration runs.
2. Restore the missing `train/` modules (#3).
3. Fix the macOS hang (#4) and isolate LLM-generated code (#5).
4. Make the rule-gen loop survive LLM failures and support resume (#6) before long HPC runs.
