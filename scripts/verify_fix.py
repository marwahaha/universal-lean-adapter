#!/usr/bin/env python3
"""Check a candidate fix for one corpus module on v4.34.0 against prebuilt dependency .oleans.
  scripts/verify_fix.py --env ENV --build BUILD --module Definitions.Def_X CANDIDATE.lean [--before ORIG.lean]
BUILD is a dag_build --out dir that already has the module's corpus dependencies (build them once with
dag_build.py --only). Prints {"module","ok","errors","seconds","reward"?}; with --before, "reward" is
reward.score(before, candidate, before_result, result), which also rejects new sorry/axiom/native_decide and statement edits."""
import argparse, hashlib, json, os, shutil, subprocess, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True); ap.add_argument("--build", required=True)
    ap.add_argument("--module", required=True); ap.add_argument("--before")
    ap.add_argument("--rules", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rules", "v4.33.1-v4.34.0"),
                    help="mechanical rules; statement edits they would make are allowed by the reward")
    ap.add_argument("--cache", default=os.path.expanduser("~/.cache/lm-verify-before"),
                    help="cache of the original file's errors, keyed by content, env, toolchain, build and rules")
    ap.add_argument("--timeout", type=int, default=600); ap.add_argument("candidate")
    a = ap.parse_args()
    env = os.path.abspath(a.env)
    lake = os.path.join(os.environ.get("ELAN_HOME", os.path.expanduser("~/.elan")), "bin", "lake")
    lp = subprocess.run([lake, "env", "printenv", "LEAN_PATH"], cwd=env, capture_output=True, text=True).stdout.strip()

    def check(path):
        root = tempfile.mkdtemp(prefix="vf-")
        try:
            rel = os.path.join(*a.module.split(".")) + ".lean"
            dst = os.path.join(root, "src", rel); os.makedirs(os.path.dirname(dst))
            shutil.copy(path, dst)
            t = time.time()
            try:
                p = subprocess.run([lake, "env", "lean", f"--root={root}/src", "--json", "-o", os.path.join(root, "out.olean"), dst],
                                   cwd=env, capture_output=True, text=True, timeout=a.timeout,
                                   env={**os.environ, "LEAN_PATH": lp + ":" + os.path.abspath(a.build)})
                code, so, se = p.returncode, p.stdout, p.stderr
            except subprocess.TimeoutExpired:
                code, so, se = -1, "", "timeout"
            errs = []
            for l in so.splitlines():
                try: j = json.loads(l)
                except ValueError: continue
                if j.get("severity") == "error":
                    pos = j.get("pos") or {}
                    errs.append({"line": pos.get("line", 0), "col": pos.get("column", 0), "msg": j.get("data", "")[:2000]})
            if code != 0 and not errs:
                errs.append({"line": 0, "col": 0, "msg": f"lean exited {code}: " + (se.strip()[-2000:] or "no output")})
            return {"ok": code == 0 and not errs, "errors": errs, "seconds": round(time.time() - t, 2), "timeout": code == -1}
        finally:
            shutil.rmtree(root, ignore_errors=True)

    r = {"module": a.module, **check(a.candidate)}
    if a.before:
        from reward import score
        from apply_rules import Rules
        rules = Rules(a.rules, {"removed_alias", "new_deprecation", "type_match"})
        before = open(a.before).read()
        # the unmodified file's own v4.34.0 errors, cached by content hash (teacher retries reuse them)
        # keyed by everything that changes those errors: module, content, env + its toolchain, build dir, rules
        tc = os.path.join(env, "lean-toolchain")
        toolchain = open(tc).read().strip() if os.path.exists(tc) else ""
        key = hashlib.sha256("\0".join([a.module, before, env, toolchain, os.path.abspath(a.build),
                                        os.path.abspath(a.rules)]).encode()).hexdigest()[:32]
        cp = os.path.join(a.cache, key + ".json")
        if os.path.exists(cp):
            rb = json.load(open(cp))
        else:
            rb = check(a.before)
            os.makedirs(a.cache, exist_ok=True)
            tmp = cp + f".{os.getpid()}"; json.dump(rb, open(tmp, "w")); os.replace(tmp, cp)
        r["errors_before"] = len(rb["errors"])
        r["reward"] = score(before, open(a.candidate).read(), rb, r, rules)
    print(json.dumps(r))

if __name__ == "__main__":
    main()
