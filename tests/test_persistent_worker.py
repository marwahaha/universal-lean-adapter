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


if __name__ == "__main__":
    unittest.main()
