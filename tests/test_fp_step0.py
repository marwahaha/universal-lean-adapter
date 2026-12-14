import gzip
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dag_build
import fp_step0_graph
import lean_worker_pool
import progress
import squashfs_reader
import upgrade


class Step0AndInfraTests(unittest.TestCase):
    def test_step0_builds_topo_order_stats_and_doubling_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)

            # Chain: D1 -> T1 -> S1, plus D2 -> S2, plus standalone S3..S6
            (src / "Definitions" / "D1.lean").write_text("import Mathlib.Data.Nat.Basic\ndef d1 := 1\n")
            (src / "Definitions" / "D2.lean").write_text("import Mathlib.Init\ndef d2 := 2\n")
            (src / "Theorems" / "T1.lean").write_text("import Definitions.D1\ntheorem t1 : True := trivial\n")
            (src / "Solutions" / "S1.lean").write_text("import Theorems.T1\nimport Definitions.D2\ntheorem s1 : True := trivial\n")
            (src / "Solutions" / "S2.lean").write_text("import Definitions.D2\ntheorem s2 : True := trivial\n")
            for i in range(3, 7):
                (src / "Solutions" / f"S{i}.lean").write_text(f"import Mathlib.Init\ntheorem s{i} : True := trivial\n")

            out = root / "step0_out"
            stats = fp_step0_graph.build_step0(
                src, out, ("Definitions", "Theorems", "Solutions"),
                workers=2, batch_base_size=2, write_batches=True, count_lines=True,
            )

            self.assertEqual(stats["totals"]["files"], 9)
            self.assertEqual(stats["totals"]["edges"], 4)
            self.assertEqual(stats["totals"]["missing_dep_edges"], 0)
            self.assertEqual(stats["totals"]["cycle_nodes"], 0)
            self.assertEqual(stats["depth"]["max"], 2)
            # Level-pure doubling batches from base=2 (cap doubles globally):
            # depth 0 has 6 files -> 2, 4; depth 1 (T1, S2) -> 2; depth 2 (S1) -> 1.
            batches = stats["doubling_batches"]["batches"]
            self.assertEqual([b["size"] for b in batches], [2, 4, 2, 1])
            self.assertEqual([b["level"] for b in batches], [0, 0, 1, 2])
            self.assertTrue((out / "batches" / "b_001.txt").is_file())
            self.assertTrue((out / "stats.md").is_file())

            # Verify topological invariant: every dependency appears earlier in topo_order.txt.
            topo_paths = (out / "topo_order.txt").read_text().splitlines()
            self.assertEqual(len(topo_paths), 9)
            pos = {p: i for i, p in enumerate(topo_paths)}
            self.assertLess(pos["Definitions/D1.lean"], pos["Theorems/T1.lean"])
            self.assertLess(pos["Theorems/T1.lean"], pos["Solutions/S1.lean"])
            self.assertLess(pos["Definitions/D2.lean"], pos["Solutions/S1.lean"])
            self.assertLess(pos["Definitions/D2.lean"], pos["Solutions/S2.lean"])

            # Verify gzipped edge list & graph.jsonl
            with gzip.open(out / "edges.tsv.gz", "rt") as efh:
                edges = [tuple(l.strip().split("\t")) for l in efh if l.strip()]
            self.assertEqual(len(edges), 4)
            graph_rows = [json.loads(l) for l in (out / "graph.jsonl").read_text().splitlines()]
            by_mod = {r["module"]: r for r in graph_rows}
            self.assertEqual(by_mod["Solutions.S1"]["depth"], 2)
            self.assertEqual(by_mod["Definitions.D2"]["in_degree"], 2)

    def test_persistent_worker_and_progress_tracker(self):
        import io
        import queue
        import time

        buf = io.StringIO()
        with patch.object(sys, "stderr", buf):
            tr = progress.ProgressTracker("step0_test", total=2, interval_s=0.0, heartbeat_s=0.05)
            tr.start(detail="workers=1")
            tr.begin_item("Solutions.Slow")
            time.sleep(0.12)
            tr.end_item("Solutions.Slow")
            tr.step(2, item="Solutions.Slow")
            tr.finish()
        out = buf.getvalue()
        self.assertIn("still working (nothing finished for", out)
        self.assertNotIn("Solutions.Slow", out)          # file names are not printed
        self.assertIn("2/2 100% | took", out)

        # Verify persistent pool routing + timeout recovery
        class FakePopen:
            def __init__(self, *args, **kwargs):
                self.seen = set()
                self.reqs = queue.Queue()
                self.killed = False
                self.returncode = None
                p_self = self

                class In:
                    def write(self, data):
                        p_self._buf = getattr(p_self, "_buf", "") + data

                    def flush(self):
                        while "\n" in p_self._buf:
                            line, p_self._buf = p_self._buf.split("\n", 1)
                            if line.strip():
                                p_self.reqs.put(json.loads(line))

                    def close(self):
                        p_self.reqs.put(None)
                        p_self.returncode = 0

                class Out:
                    def __iter__(self):
                        while True:
                            req = p_self.reqs.get()
                            if req is None:
                                break
                            hdr = lean_worker_pool.import_header_key(req["text"])
                            hit = hdr in p_self.seen
                            p_self.seen.add(hdr)
                            yield json.dumps({"module": req["module"], "status": "ok", "errors": [], "cache_hit": hit}) + "\n"

                self.stdin, self.stdout, self.stderr = In(), Out(), io.StringIO("")

            def poll(self):
                return self.returncode

            def kill(self):
                self.killed = True
                self.returncode = -9
                self.reqs.put(None)

            def wait(self, timeout=None):
                self.returncode = 0 if self.returncode is None else self.returncode
                return self.returncode

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(lean_worker_pool.subprocess, "Popen", side_effect=FakePopen):
                with lean_worker_pool.LeanWorkerPool(Path(tmp), 1, lean_bin="lean", env={}) as pool:
                    ok1, _, _, _, hit1 = pool.check("A", "import Mathlib\ndef a := 1\n")
                    ok2, _, _, _, hit2 = pool.check("B", "import Mathlib\ndef b := 2\n")
                    self.assertTrue(ok1 and ok2)
                    self.assertFalse(hit1)
                    self.assertTrue(hit2)

    def test_step0_reads_squashfs_without_full_unpack(self):
        files_in_sqsh = {
            "Definitions/D1.lean": "import Mathlib.Init\ndef d1 := 1\n",
            "Solutions/S1.lean": "import Definitions.D1\ntheorem s1 : True := trivial\n",
        }

        class FakeArchive:
            backend = "pysquashfs"

            def list_lean_files(self, targets):
                return [
                    ("Definitions.D1", "Definitions/D1.lean", len(files_in_sqsh["Definitions/D1.lean"])),
                    ("Solutions.S1", "Solutions/S1.lean", len(files_in_sqsh["Solutions/S1.lean"])),
                ]

            def read_text(self, rel_path):
                return files_in_sqsh[rel_path]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sqsh = root / "fp.sqsh"
            sqsh.write_bytes(b"fake-sqsh")
            self.assertTrue(squashfs_reader.is_squashfs_path(sqsh))
            out = root / "step0_sqsh"
            stats = fp_step0_graph.build_step0(
                sqsh, out, ("Definitions", "Theorems", "Solutions"),
                workers=1, sqsh_prefix="envs/0df444a", archive=FakeArchive(),
            )
            self.assertEqual(stats["totals"]["files"], 2)
            self.assertEqual(stats["totals"]["edges"], 1)
            self.assertEqual((out / "topo_order.txt").read_text().splitlines(),
                             ["Definitions/D1.lean", "Solutions/S1.lean"])

            # Verify directory wrapper auto-detection (e.g. /dataset/0df444a/Definitions/...)
            wrapped = root / "mounted_sqsh"
            (wrapped / "0df444a" / "Definitions").mkdir(parents=True)
            (wrapped / "0df444a" / "Definitions" / "D1.lean").write_text("def d1 := 1\n")
            self.assertEqual(squashfs_reader.resolve_corpus_dir(wrapped), wrapped / "0df444a")


class CycleAndSqshPrefixTests(unittest.TestCase):
    def test_cycles_get_consistent_depths_and_order(self):
        deps = {
            "Definitions.A": ["Definitions.B"],
            "Definitions.B": ["Definitions.A", "Definitions.L"],
            "Definitions.L": [],
            "Theorems.C": ["Definitions.A"],
            "Solutions.D": ["Theorems.C"],
            "Solutions.Self": ["Solutions.Self"],
        }
        nodes = sorted(deps)
        valid = set(nodes)
        rdeps = {m: [] for m in nodes}
        for m in nodes:
            for d in deps[m]:
                rdeps[d].append(m)
        ordered, cycle_nodes = fp_step0_graph.topological_order(nodes, deps, rdeps)
        self.assertEqual(cycle_nodes, ["Definitions.A", "Definitions.B", "Solutions.Self"])
        self.assertEqual(sorted(ordered), nodes)
        pos = {m: i for i, m in enumerate(ordered)}
        self.assertLess(pos["Definitions.L"], pos["Definitions.A"])
        self.assertLess(pos["Definitions.B"], pos["Theorems.C"])
        self.assertLess(pos["Theorems.C"], pos["Solutions.D"])
        depths = fp_step0_graph.compute_depths(ordered, deps, valid)
        self.assertEqual(depths["Definitions.L"], 0)
        self.assertEqual(depths["Definitions.A"], depths["Definitions.B"])
        self.assertEqual(depths["Definitions.A"], 1)
        self.assertEqual(depths["Theorems.C"], 2)
        self.assertEqual(depths["Solutions.D"], 3)
        self.assertEqual(depths["Solutions.Self"], 0)
        # No module shares a depth with a dependency outside its own cycle.
        cyc = {m: i for i, c in enumerate(fp_step0_graph.find_cycles(nodes, deps, valid)) for m in c}
        for m in nodes:
            for d in deps[m]:
                if not (m in cyc and cyc.get(d) == cyc[m]) and d != m:
                    self.assertGreater(depths[m], depths[d])

    def test_step0_stats_warn_on_cycles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "fp"
            (src / "Definitions").mkdir(parents=True)
            (src / "Definitions" / "A.lean").write_text("import Definitions.B\n")
            (src / "Definitions" / "B.lean").write_text("import Definitions.A\n")
            stats = fp_step0_graph.build_step0(src, root / "out", ("Definitions", "Theorems", "Solutions"), workers=1)
            self.assertEqual(stats["totals"]["cycles"], 1)
            self.assertEqual(stats["cycle_warnings"][0]["members"], ["Definitions.A", "Definitions.B"])

    def test_sqsh_prefix_autodetected_before_extract(self):
        files = {
            "envs/0df444a/Definitions/D1.lean": b"def d1 := 1\n",
            "envs/0df444a/README.lean": b"-- not a target\n",
        }

        class Item:
            def __init__(self, path, data):
                self.path, self._data, self.size = "/" + path, data, len(data)

            def is_dir(self):
                return False

            def read_bytes(self):
                return self._data

        class FakeImg:
            root = SimpleNamespace(find_all=lambda: [Item(p, d) for p, d in files.items()])

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            sq = Path(tmp) / "x.sqsh"
            sq.write_bytes(b"x")
            with patch.dict(sys.modules, {"PySquashfsImage": SimpleNamespace(
                    SquashFsImage=SimpleNamespace(from_file=lambda p: FakeImg()))}):
                arch = squashfs_reader.SquashFSArchive(sq)
            # No list_lean_files() call first: extract_subset/read_text must detect the prefix themselves.
            dest = Path(tmp) / "stage"
            arch.extract_subset(["Definitions/D1.lean"], dest)
            self.assertEqual((dest / "Definitions" / "D1.lean").read_bytes(), b"def d1 := 1\n")
            self.assertEqual(arch.prefix, "envs/0df444a")
            self.assertEqual(arch.read_text("Definitions/D1.lean"), "def d1 := 1\n")
            # Explicit prefix is never overridden.
            with patch.dict(sys.modules, {"PySquashfsImage": SimpleNamespace(
                    SquashFsImage=SimpleNamespace(from_file=lambda p: FakeImg()))}):
                arch2 = squashfs_reader.SquashFSArchive(sq, prefix="other")
            arch2.extract_subset(["Definitions/D1.lean"], Path(tmp) / "stage2")
            self.assertEqual(arch2.prefix, "other")
