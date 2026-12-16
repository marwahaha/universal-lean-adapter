"""Run the real lean/PersistentWorker.lean (needs elan with the v4.33.1 toolchain; skipped otherwise).

Guards two bugs that made Step 1 results meaningless:
  * every file was reported error-free (errors from background elaboration were never collected);
  * every import header after a worker's first failed with "`enableInitializersExecution` must be run
    before calling `importModules`".
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WORKER = REPO / "lean" / "PersistentWorker.lean"
TOOLCHAIN = os.environ.get("LEAN_WORKER_TEST_TOOLCHAIN", "leanprover/lean4:v4.33.1")
ELAN_HOME = Path(os.environ.get("ELAN_HOME", Path.home() / ".elan"))
_tc_dir = ELAN_HOME / "toolchains" / TOOLCHAIN.replace("/", "--").replace(":", "---")


@unittest.skipUnless(shutil.which("lean") and _tc_dir.is_dir(), f"needs elan toolchain {TOOLCHAIN}")
class PersistentWorkerTest(unittest.TestCase):
    def test_reports_errors_and_loads_every_header(self):
        cases = [
            ("Bad1", 'def g : Nat := "x"', "error"),
            ("Ok1", "theorem ok : 1 + 1 = 2 := rfl", "ok"),
            ("Bad2", "theorem t : 1 = 2 := by simp", "error"),
            ("Ok2", "import Lean\ntheorem ok2 : 2 = 2 := by decide", "ok"),          # 2nd header
            ("Bad3", "import Lean\ntheorem t2 : 2 = 3 := by decide", "error"),       # cache hit
            ("Ok3", "import Lean.Elab\ndef c := 3", "ok"),                            # 3rd header
            ("Bad4", "import Lean.Elab\ndef h := undefinedThing", "error"),
        ]
        reqs = "".join(json.dumps({"id": i, "module": m, "text": t}) + "\n" for i, (m, t, _) in enumerate(cases))
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "lean-toolchain").write_text(TOOLCHAIN + "\n")
            proc = subprocess.run(["lean", "--run", str(WORKER)], cwd=td, input=reqs, capture_output=True,
                                  text=True, timeout=900)
        resps = [json.loads(l) for l in proc.stdout.splitlines() if l.startswith("{")]
        self.assertEqual(len(resps), len(cases), proc.stderr[-2000:])
        for (mod, _, want), r in zip(cases, resps):
            self.assertEqual(r["module"], mod)
            self.assertEqual(r["status"], want, f"{mod}: {r['errors']}")
            self.assertFalse(any("enableInitializersExecution" in e for e in r["errors"]), r["errors"])
            if want == "error":
                self.assertTrue(r["errors"], mod)

    def test_pool_writes_oleans_that_dependents_import(self):
        import sys
        sys.path.insert(0, str(REPO / "scripts"))
        import lean_worker_pool
        with tempfile.TemporaryDirectory() as td:
            ws, build = Path(td), Path(td) / "build"
            (ws / "lean-toolchain").write_text(TOOLCHAIN + "\n")
            env = dict(os.environ, LEAN_PATH=str(build))
            with lean_worker_pool.LeanWorkerPool(ws, 1, lean_bin="lean", env=env) as pool:
                a = pool.check_detailed("Defs.A", "def a : Nat := 41", olean=str(build / "Defs" / "A.olean"))
                bad = pool.check_detailed("Defs.Bad", 'def z : Nat := "x"', olean=str(build / "Defs" / "Bad.olean"))
                b = pool.check_detailed("Sol.B", "import Defs.A\ntheorem b : a + 1 = 42 := by decide")
            self.assertTrue(a["ok"] and a["olean_written"], a)
            self.assertTrue((build / "Defs" / "A.olean").is_file())
            self.assertFalse(bad["ok"] or bad["olean_written"], bad)
            self.assertFalse((build / "Defs" / "Bad.olean").exists())
            self.assertTrue(b["ok"], b)                       # imports the worker-written .olean
            self.assertNotIn("olean_written", b)              # not asked for one

    def test_memory_cap_is_reported_and_the_worker_recovers(self):
        import sys
        sys.path.insert(0, str(REPO / "scripts"))
        import lean_worker_pool
        import rule_gen_loop
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "lean-toolchain").write_text(TOOLCHAIN + "\n")
            with lean_worker_pool.LeanWorkerPool(ws, 1, lean_bin="lean", env=dict(os.environ), memory_mb=2000) as pool:
                heavy = pool.check_detailed("Heavy", "set_option maxRecDepth 1000000\nset_option maxHeartbeats 0\n"
                                            "theorem t : (List.replicate 1500000 1).length = 1500000 := by decide",
                                            timeout=600)
                after = pool.check_detailed("Small", "theorem s : 2 + 2 = 4 := by decide", timeout=300)
            self.assertEqual(rule_gen_loop._infra_failure(heavy), "memory_limit", heavy)
            self.assertTrue(after["ok"], after)                # a fresh worker, not the bloated one
            # A cap below what Lean needs to start is stopped up front, not recorded file by file.
            with lean_worker_pool.LeanWorkerPool(ws, 1, lean_bin="lean", env=dict(os.environ), memory_mb=800) as low:
                with self.assertRaises(SystemExit):
                    rule_gen_loop._check_memory_cap(low, low, [], 800)


if __name__ == "__main__":
    unittest.main()
