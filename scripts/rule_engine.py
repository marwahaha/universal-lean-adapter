#!/usr/bin/env python3
"""Hybrid ruleset engine for iterative rule generation (JSONL rules + custom regex/Python fixers).

A ruleset directory r_i contains:
  - standard apply_rules.py files: versions.json, renames.jsonl, modules.jsonl,
    binder_changes.jsonl, arg_rules.jsonl
  - custom_rules.jsonl: regex / error_regex rewrite rules induced by the LLM
  - custom_fixers.py / custom_fixers_NNN.py (optional): deterministic Python fixers
    `apply_fixers(src, errors)`, applied in sorted order (earlier accepted fixers persist).

LLM-written code is untrusted: fixers always run in an isolated subprocess (`python -I`, scrubbed
environment, timeout). LLM-written regexes run in-process with a timeout when the optional `regex`
module is installed, otherwise in the same kind of isolated subprocess.
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
import apply_rules

MAX_RULESET_BYTES = 48_000_000  # strictly < 50 MB
FIXER_TIMEOUT_S = float(os.environ.get("RULE_ENGINE_FIXER_TIMEOUT_S", "30"))
REGEX_TIMEOUT_S = float(os.environ.get("RULE_ENGINE_REGEX_TIMEOUT_S", "10"))
REGEX_SANITY_TIMEOUT_S = 3.0
# Probe strings used to reject catastrophic-backtracking patterns before they enter a ruleset.
_REGEX_PROBES = (
    "theorem foo (a b : Nat) : a + b = b + a := by\n  simp [Nat.add_comm]\n",
    "a" * 40 + "!", " " * 40 + "x", "(" * 30 + "x", "\n" * 30 + "!",
)
_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT")

try:  # Optional dependency: supports per-call regex timeouts.
    import regex as _regex_mod  # type: ignore
except ImportError:  # pragma: no cover - depends on environment
    _regex_mod = None

# Executed with `python -I -c`; argv[1] is this directory. Fixer prints go to stderr so stdout is pure JSON.
_ISOLATED_RUNNER = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
real_out = sys.stdout
sys.stdout = sys.stderr
data = json.loads(sys.stdin.read())
import rule_engine
res = rule_engine._isolated_entry(data)
real_out.write(json.dumps(res, default=str))
real_out.flush()
"""


def init_ruleset(out_dir: Path, *, mode: str = "empty", from_v: str = "v4.33.1",
                 to_v: str = "v4.34.0", base_rules_dir: Path | None = None) -> Path:
    """Initialize r_0 in out_dir as 'empty', 'auto' (Mathlib-mined), or 'full'."""
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if mode in ("auto", "full"):
        src = base_rules_dir or (REPO / "rules" / f"{from_v}-{to_v}")
        if not src.is_dir():
            raise FileNotFoundError(f"Base ruleset not found for mode={mode}: {src}")
        keep = None if mode == "full" else {
            "renames.jsonl", "modules.jsonl", "binder_changes.jsonl",
            "names-new.txt.gz", f"imports-{from_v}.json", f"imports-{to_v}.json", "versions.json",
        }
        for item in src.iterdir():
            if item.is_file() and (keep is None or item.name in keep):
                shutil.copy2(item, out_dir / item.name)
    for fname in ("renames.jsonl", "modules.jsonl", "binder_changes.jsonl", "arg_rules.jsonl", "custom_rules.jsonl"):
        p = out_dir / fname
        if not p.exists():
            p.write_text("", encoding="utf-8")
    vpath = out_dir / "versions.json"
    if not vpath.exists():
        vpath.write_text(json.dumps({"from": from_v, "to": to_v}, indent=2) + "\n", encoding="utf-8")
    return out_dir


def load_custom_rules(ruleset_dir: Path) -> list[dict]:
    p = ruleset_dir / "custom_rules.jsonl"
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def _apply_regex_outside_comments(src: str, pattern, replacement: str,
                                  timeout_kw: dict | None = None) -> tuple[str, int]:
    rx = re.compile(pattern, re.M) if isinstance(pattern, str) else pattern
    kw = timeout_kw or {}
    out, last, count = [], 0, 0
    for s, e in apply_rules.code_spans(src):
        for m in rx.finditer(src, s, e, **kw):
            out.append(src[last:m.start()])
            out.append(m.expand(replacement))
            last = m.end()
            count += 1
    out.append(src[last:])
    return "".join(out), count


def _custom_rules_pass(text: str, rules: list[dict], errs_joined: str, *,
                       rx_mod=re, timeout: float | None = None) -> tuple[str, list[dict]]:
    """Apply regex / error_regex custom rules. With the `regex` module, each match call is time-bounded."""
    kw = {"timeout": timeout} if (timeout is not None and rx_mod is not re) else {}
    edits: list[dict] = []
    for cr in rules:
        kind = cr.get("kind", "regex")
        pat, rep = cr.get("pattern"), cr.get("replacement")
        if not isinstance(pat, str) or not isinstance(rep, str):
            continue
        rid = cr.get("id", pat[:40])
        try:
            if kind == "error_regex":
                ep = cr.get("error_pattern", "")
                if not ep or not rx_mod.compile(ep).search(errs_joined, **kw):
                    continue
            new_text, hits = _apply_regex_outside_comments(text, rx_mod.compile(pat, rx_mod.M), rep, kw)
        except TimeoutError:
            edits.append({"kind": "custom_rule_error", "id": rid, "error": "regex timeout"})
            continue
        except Exception:  # bad pattern / bad group reference in LLM-written rule -> skip it
            continue
        if hits and new_text != text:
            text = new_text
            edits.append({"kind": kind, "id": rid, "hits": hits})
    return text, edits


def list_fixer_scripts(ruleset_dir: Path) -> list[Path]:
    """Legacy custom_fixers.py first, then numbered custom_fixers_NNN.py in order of acceptance."""
    out = []
    legacy = ruleset_dir / "custom_fixers.py"
    if legacy.is_file():
        out.append(legacy)
    out.extend(sorted(p for p in ruleset_dir.glob("custom_fixers_*.py") if p.is_file()))
    return out


def _run_fixer_scripts_inproc(scripts: list[str], src: str, errors: list[str]) -> tuple[str, list[dict]]:
    """Runs ONLY inside the isolated child process."""
    text, edits = src, []
    for i, path in enumerate(scripts):
        try:
            spec = importlib.util.spec_from_file_location(f"custom_fixers_mod_{i}", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            fn = getattr(mod, "apply_fixers", None)
            if not callable(fn):
                continue
            res = fn(text, errors)
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], str):
                if res[0] != text:
                    text = res[0]
                    fx = [e if isinstance(e, dict) else {"kind": "custom_fixers", "detail": str(e)}
                          for e in (res[1] or [])]
                    edits.extend(fx or [{"kind": "custom_fixers", "script": Path(path).name}])
        except BaseException as exc:  # includes SystemExit from LLM-written code
            edits.append({"kind": "custom_fixers_error", "script": Path(path).name,
                          "error": f"{type(exc).__name__}: {exc}"[:300]})
    return text, edits


def _isolated_entry(data: dict) -> dict:
    """Entry point executed inside the isolated child process."""
    if data.get("op") == "fixers":
        text, edits = _run_fixer_scripts_inproc(data["scripts"], data["src"], data.get("errors") or [])
    else:
        text, edits = _custom_rules_pass(data["src"], data["rules"], data.get("errs_joined", ""))
    return {"text": text, "edits": edits}


def _scrubbed_env() -> dict:
    return {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}


def _run_isolated(payload: dict, timeout: float) -> tuple[dict | None, str | None]:
    """Run `_isolated_entry(payload)` in `python -I` with a scrubbed env (no API keys) and a timeout."""
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _ISOLATED_RUNNER, str(HERE)],
            input=json.dumps(payload), capture_output=True, text=True,
            timeout=timeout, env=_scrubbed_env(), cwd=tempfile.gettempdir(),
        )
    except subprocess.TimeoutExpired:
        return None, f"timeout after {timeout}s"
    except OSError as exc:
        return None, f"spawn failed: {exc}"
    if proc.returncode != 0:
        return None, f"exit {proc.returncode}: {proc.stderr.strip()[-300:]}"
    try:
        res = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, "invalid JSON from isolated runner"
    if not isinstance(res, dict) or not isinstance(res.get("text"), str):
        return None, "malformed result from isolated runner"
    return res, None


def _run_custom_fixer_scripts(scripts: list[Path], src: str, errors: list[str],
                              timeout: float = FIXER_TIMEOUT_S) -> tuple[str, list[dict]]:
    """Run fixer scripts sequentially in an isolated subprocess; on failure return src unchanged."""
    res, err = _run_isolated(
        {"op": "fixers", "scripts": [str(p) for p in scripts], "src": src, "errors": [str(e) for e in errors]},
        timeout,
    )
    if res is None:
        return src, [{"kind": "custom_fixers_error", "error": err}]
    edits = [e for e in res.get("edits") or [] if isinstance(e, dict)]
    return res["text"], edits


def _apply_custom_rules_guarded(text: str, rules: list[dict], errs_joined: str,
                                timeout: float = REGEX_TIMEOUT_S) -> tuple[str, list[dict]]:
    if not rules:
        return text, []
    if _regex_mod is not None:
        return _custom_rules_pass(text, rules, errs_joined, rx_mod=_regex_mod, timeout=timeout)
    res, err = _run_isolated({"op": "custom_rules", "src": text, "rules": rules, "errs_joined": errs_joined},
                             timeout)
    if res is None:
        return text, [{"kind": "custom_rule_error", "error": err}]
    return res["text"], [e for e in res.get("edits") or [] if isinstance(e, dict)]


def regex_rule_is_sane(rule: dict, timeout: float = REGEX_SANITY_TIMEOUT_S) -> bool:
    """Reject patterns that fail to compile or blow up (timeout) on adversarial probe strings."""
    pats = [rule.get("pattern")] + ([rule["error_pattern"]] if rule.get("error_pattern") else [])
    try:
        for p in pats:
            re.compile(p)
    except (re.error, TypeError):
        return False
    rules = [{**rule, "kind": "regex"}]
    if rule.get("error_pattern"):
        rules.append({"kind": "regex", "pattern": rule["error_pattern"], "replacement": ""})
    _, edits = _apply_custom_rules_guarded("\n".join(_REGEX_PROBES), rules, "", timeout=timeout)
    return not any(e.get("kind") == "custom_rule_error" for e in edits)


def apply_ruleset(src: str, ruleset_dir: Path, errors: list[str] | None = None) -> tuple[str, list[dict], list[dict]]:
    """Apply standard JSONL rules + custom_rules.jsonl + optional isolated custom fixers.

    Failures of LLM-written code are recorded as `custom_rule_error` / `custom_fixers_error` edits
    and leave the text unchanged.
    """
    rules = apply_rules.Rules(str(ruleset_dir), {"removed_alias", "new_deprecation", "type_match"})
    text, edits, amb = apply_rules.apply(src, rules)
    errs_joined = "\n".join(str(e) for e in (errors or ()))

    text, cr_edits = _apply_custom_rules_guarded(text, load_custom_rules(ruleset_dir), errs_joined)
    edits.extend(cr_edits)

    scripts = list_fixer_scripts(ruleset_dir)
    if scripts:
        new_text, fx_edits = _run_custom_fixer_scripts(scripts, text, [str(e) for e in (errors or [])])
        if new_text != text:
            text = new_text
            edits.extend(fx_edits or [{"kind": "custom_fixers"}])
        else:
            edits.extend(e for e in fx_edits if e.get("kind") == "custom_fixers_error")

    return text, edits, amb


def ruleset_summary(ruleset_dir: Path) -> dict:
    counts = {}
    total_bytes = 0
    for p in sorted(ruleset_dir.iterdir()):
        if p.is_file():
            total_bytes += p.stat().st_size
            if p.suffix == ".jsonl":
                counts[p.name] = sum(1 for l in p.read_text(encoding="utf-8").splitlines() if l.strip())
    return {
        "dir": str(ruleset_dir),
        "bytes": total_bytes,
        "under_50mb": total_bytes < MAX_RULESET_BYTES,
        "counts": counts,
        "has_custom_fixers_py": bool(list_fixer_scripts(ruleset_dir)),
        "custom_fixer_scripts": [p.name for p in list_fixer_scripts(ruleset_dir)],
    }


def _dedup_append_jsonl(path: Path, new_rows: list[dict], key_fn) -> int:
    seen = set()
    existing = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            k = key_fn(row)
            if k not in seen:
                seen.add(k)
                existing.append(row)
    added = 0
    for row in new_rows:
        k = key_fn(row)
        if k not in seen:
            seen.add(k)
            existing.append(row)
            added += 1
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in existing), encoding="utf-8")
    return added


def clone_and_extend_ruleset(prev_dir: Path, next_dir: Path, proposal: dict) -> dict:
    """Copy prev_dir to next_dir and append validated rules from an LLM proposal."""
    if next_dir.exists():
        shutil.rmtree(next_dir)
    shutil.copytree(prev_dir, next_dir)

    added = {}
    if proposal.get("renames"):
        rows = [
            {"old": r["old"], "new": r["new"], "kind": r.get("kind", "removed_alias")}
            for r in proposal["renames"] if isinstance(r, dict) and r.get("old") and r.get("new")
        ]
        added["renames"] = _dedup_append_jsonl(next_dir / "renames.jsonl", rows, lambda r: (r["old"], r["new"]))
    if proposal.get("modules"):
        rows = [
            {"old": r["old"], "new": r["new"]}
            for r in proposal["modules"] if isinstance(r, dict) and r.get("old") and r.get("new")
        ]
        added["modules"] = _dedup_append_jsonl(next_dir / "modules.jsonl", rows, lambda r: (r["old"], r["new"]))
    if proposal.get("arg_rules"):
        rows = [r for r in proposal["arg_rules"] if isinstance(r, dict) and r.get("old") and r.get("kind")]
        added["arg_rules"] = _dedup_append_jsonl(
            next_dir / "arg_rules.jsonl", rows, lambda r: (r["old"], r["kind"]),
        )
    if proposal.get("custom_rules"):
        valid = []
        for r in proposal["custom_rules"]:
            if not isinstance(r, dict) or not r.get("pattern") or r.get("replacement") is None:
                continue
            if not regex_rule_is_sane(r):
                continue
            valid.append({
                "id": r.get("id") or r["pattern"][:40],
                "kind": r.get("kind", "regex"),
                **({"error_pattern": r["error_pattern"]} if r.get("error_pattern") else {}),
                "pattern": r["pattern"],
                "replacement": r["replacement"],
                **({"note": r["note"]} if r.get("note") else {}),
            })
        added["custom_rules"] = _dedup_append_jsonl(
            next_dir / "custom_rules.jsonl", valid, lambda r: (r["kind"], r.get("error_pattern", ""), r["pattern"]),
        )
    if isinstance(proposal.get("custom_fixers_py"), str) and proposal["custom_fixers_py"].strip():
        code = proposal["custom_fixers_py"]
        compile(code, "custom_fixers.py", "exec")  # syntax-check before writing (never exec'd here)
        # Keep earlier accepted fixers: each accepted fixer gets the next numbered module.
        n = len(list(next_dir.glob("custom_fixers_*.py"))) + 1
        while (next_dir / f"custom_fixers_{n:03d}.py").exists():
            n += 1
        (next_dir / f"custom_fixers_{n:03d}.py").write_text(code, encoding="utf-8")
        added["custom_fixers_py"] = 1

    summary = ruleset_summary(next_dir)
    if not summary["under_50mb"]:
        raise ValueError(f"Ruleset {next_dir} exceeded 50MB limit: {summary['bytes']} bytes")
    return {"added": added, "summary": summary}


_ATOM_KEYS = ("renames", "modules", "arg_rules", "custom_rules")


def _merge_atoms(atoms: list[tuple[str, dict]]) -> dict:
    merged: dict = {k: [] for k in _ATOM_KEYS}
    for kind, single in atoms:
        if kind == "custom_fixers_py":
            merged["custom_fixers_py"] = single["custom_fixers_py"]
        else:
            merged[kind].extend(single[kind])
    return merged


def ab_filter_rules(prev_dir: Path, candidate_dir: Path, proposal: dict, *,
                    verify_fn, failing_samples: list[dict],
                    regression_samples: list[dict]) -> dict:
    """Promote only rules in `proposal` that help failing_samples and cause 0 regressions on regression_samples.

    `verify_fn(module, source_text) -> (ok: bool, errors: list[str])`

    Every check applies the FULL candidate ruleset to each sample's source (the text a real run would
    feed to `apply_ruleset`) and verifies it; results are memoized on (module, text). Rules are first
    screened one at a time, then the accepted set is re-tested together; if the combination regresses,
    rules are re-added greedily, keeping only those that keep the combined set non-regressing.
    """
    memo: dict[tuple[str, str], tuple[bool, list]] = {}

    def _verify(mod: str, text: str) -> tuple[bool, list]:
        key = (mod, text)
        if key not in memo:
            ok, errs = verify_fn(mod, text)
            memo[key] = (bool(ok), list(errs or []))
        return memo[key]

    def _run(ruleset_dir: Path, row: dict) -> tuple[bool, list]:
        rewritten, _, _ = apply_ruleset(row["source"], ruleset_dir, row.get("errors"))
        return _verify(row["module"], rewritten)

    # Baselines under prev_dir. Regression samples that already fail under r_{i-1} are reported
    # (r_{i-1} breaks a passing file) and excluded from the gate, since no candidate can fix that.
    base_fail_errs = {}
    for row in failing_samples:
        ok, errs = _run(prev_dir, row)
        base_fail_errs[row["module"]] = (ok, len(errs))
    prev_breaks = [row["module"] for row in regression_samples if not _run(prev_dir, row)[0]]
    gate_samples = [row for row in regression_samples if row["module"] not in set(prev_breaks)]

    def _check(ruleset_dir: Path) -> dict:
        for row in gate_samples:
            if not _run(ruleset_dir, row)[0]:
                return {"regressed": row["module"], "worsened": None, "improved": 0}
        improved, worsened = 0, None
        for row in failing_samples:
            ok, errs = _run(ruleset_dir, row)
            was_ok, prev_n = base_fail_errs[row["module"]]
            if (ok and not was_ok) or (not ok and len(errs) < prev_n):
                improved += 1
            elif (was_ok and not ok) or len(errs) > prev_n:
                worsened = worsened or row["module"]
        return {"regressed": None, "worsened": worsened, "improved": improved}

    # Split proposal into individual atomic candidate rules + optional script.
    atoms: list[tuple[str, dict]] = []
    for key in _ATOM_KEYS:
        for r in proposal.get(key) or []:
            atoms.append((key, {key: [r]}))
    if isinstance(proposal.get("custom_fixers_py"), str) and proposal["custom_fixers_py"].strip():
        atoms.append(("custom_fixers_py", {"custom_fixers_py": proposal["custom_fixers_py"]}))

    accepted: list[tuple[str, dict]] = []
    rejected: list[dict] = []
    best_single = 0
    tmp_probe = candidate_dir.parent / (candidate_dir.name + ".ab_probe")

    try:
        # 1. Screen each rule alone: 0 regressions, no failing sample worse, >=1 improved.
        for kind, single in atoms:
            try:
                clone_and_extend_ruleset(prev_dir, tmp_probe, single)
            except Exception as exc:
                rejected.append({"kind": kind, "rule": single, "reason": f"invalid: {exc}"})
                continue
            c = _check(tmp_probe)
            if c["regressed"]:
                rejected.append({"kind": kind, "rule": single, "reason": f"regressed: {c['regressed']}"})
            elif c["worsened"]:
                rejected.append({"kind": kind, "rule": single, "reason": f"worsened: {c['worsened']}"})
            elif c["improved"] > 0:
                accepted.append((kind, single))
                best_single = max(best_single, c["improved"])
            else:
                rejected.append({"kind": kind, "rule": single, "reason": "no_improvement"})

        # 2. Re-test the accepted set together; greedy fallback if the combination regresses.
        combined_check = None
        greedy = False
        if len(accepted) > 1:
            clone_and_extend_ruleset(prev_dir, tmp_probe, _merge_atoms(accepted))
            combined_check = _check(tmp_probe)
            # Fall back if the combination regresses, worsens a sample, or cancels out improvements.
            if (combined_check["regressed"] or combined_check["worsened"]
                    or combined_check["improved"] < best_single):
                greedy = True
                kept: list[tuple[str, dict]] = []
                best = 0
                for kind, single in accepted:
                    clone_and_extend_ruleset(prev_dir, tmp_probe, _merge_atoms(kept + [(kind, single)]))
                    c = _check(tmp_probe)
                    if not c["regressed"] and not c["worsened"] and c["improved"] > 0 and c["improved"] >= best:
                        kept.append((kind, single))
                        best = c["improved"]
                    else:
                        why = c["regressed"] or c["worsened"] or "no_improvement"
                        rejected.append({"kind": kind, "rule": single, "reason": f"combined_regression: {why}"})
                accepted = kept
    finally:
        if tmp_probe.exists():
            shutil.rmtree(tmp_probe)

    accepted_proposal = _merge_atoms(accepted)
    result = clone_and_extend_ruleset(prev_dir, candidate_dir, accepted_proposal)
    return {
        "accepted": accepted_proposal,
        "rejected": rejected,
        "summary": result["summary"],
        "added": result["added"],
        "combined_check": combined_check,
        "greedy_fallback": greedy,
        "prev_ruleset_breaks_passing": prev_breaks,
        "regression_tested": len(gate_samples),
        "verify_calls": len(memo),
    }
