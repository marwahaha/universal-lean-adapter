"""scripts/lean_stage.py: node-local copies of a toolchain and its library .oleans."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import lean_stage  # noqa: E402


def _fake_toolchain(root: Path) -> Path:
    tc = root / "toolchains" / "leanprover--lean4---v4.33.1"
    (tc / "bin").mkdir(parents=True)
    (tc / "bin" / "lean").write_text("#!/bin/sh\n")
    (tc / "bin" / "lean").chmod(0o755)
    (tc / "lib" / "lean").mkdir(parents=True)
    (tc / "lib" / "lean" / "Init.olean").write_bytes(b"o" * 100)
    (tc / "lib" / "lean" / "libleanshared.so").write_bytes(b"s" * 10)
    (tc / "lib" / "libLean.a").write_bytes(b"a" * 1000)            # static lib: not needed
    (tc / "src" / "lean").mkdir(parents=True)
    (tc / "src" / "lean" / "Init.lean").write_text("-- source")       # sources: not needed
    return tc


def _fake_lib(root: Path) -> Path:
    lib = root / "ws" / ".lake" / "packages" / "mathlib" / ".lake" / "build" / "lib" / "lean"
    (lib / "Mathlib").mkdir(parents=True)
    (lib / "Mathlib.olean").write_bytes(b"m" * 50)
    (lib / "Mathlib" / "Order.olean").write_bytes(b"m" * 50)
    (lib / "Mathlib" / "Order.ilean").write_text("{}")
    return lib


class LeanStageTest(unittest.TestCase):
    def test_stages_toolchain_and_libraries_but_not_build_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tc, lib, build = _fake_toolchain(root), _fake_lib(root), root / "out" / "build_new"
            build.mkdir(parents=True)
            env = {"LEAN_PATH": os.pathsep.join([str(build), str(lib)]), "OTHER": "x"}
            stage = root / "local"
            new_bin, new_env = lean_stage.stage_env(str(tc / "bin" / "lean"), env, stage, keep=[str(build)])

            self.assertTrue(new_bin.startswith(str(stage)))
            local_tc = Path(new_bin).parent.parent
            self.assertTrue((local_tc / "lib" / "lean" / "Init.olean").is_file())
            self.assertTrue((local_tc / "lib" / "lean" / "libleanshared.so").is_file())
            self.assertFalse((local_tc / "lib" / "libLean.a").exists())
            self.assertFalse((local_tc / "src").exists())
            self.assertTrue(os.access(new_bin, os.X_OK))

            lp = new_env["LEAN_PATH"].split(os.pathsep)
            self.assertEqual(lp[0], str(build))                        # build dir stays put
            self.assertTrue(lp[1].startswith(str(stage)))
            self.assertTrue((Path(lp[1]) / "Mathlib" / "Order.olean").is_file())
            self.assertFalse((Path(lp[1]) / "Mathlib" / "Order.ilean").exists())
            self.assertEqual(new_env["OTHER"], "x")
            self.assertEqual(new_env["LEAN_SYSROOT"], str(local_tc))

            # A second job reuses the copy.
            with patch.object(lean_stage, "_copy_tree", side_effect=AssertionError("copied again")):
                again_bin, again_env = lean_stage.stage_env(str(tc / "bin" / "lean"), env, stage, keep=[str(build)])
            self.assertEqual((again_bin, again_env["LEAN_PATH"]), (new_bin, new_env["LEAN_PATH"]))

            # The source changed (e.g. a new Mathlib cache): a fresh copy replaces the stale one.
            (lib / "Mathlib.olean").write_bytes(b"changed")
            os.utime(lib / "Mathlib.olean", ns=(1, 2_000_000_000_000_000_000))
            _, fresh_env = lean_stage.stage_env(str(tc / "bin" / "lean"), env, stage, keep=[str(build)])
            fresh_lib = Path(fresh_env["LEAN_PATH"].split(os.pathsep)[1])
            self.assertNotEqual(fresh_lib, Path(lp[1]))
            self.assertEqual((fresh_lib / "Mathlib.olean").read_bytes(), b"changed")
            self.assertFalse(Path(lp[1]).exists())                     # stale copy removed
            self.assertTrue(Path(new_bin).exists())                    # the toolchain copy is untouched

    def test_not_enough_space_leaves_everything_in_place(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tc, lib = _fake_toolchain(root), _fake_lib(root)
            env = {"LEAN_PATH": str(lib)}
            fake_usage = type("U", (), {"free": 10})()
            with patch.object(lean_stage.shutil, "disk_usage", return_value=fake_usage):
                b, e = lean_stage.stage_env(str(tc / "bin" / "lean"), env, root / "local")
            self.assertEqual((b, e), (str(tc / "bin" / "lean"), env))
            self.assertFalse((root / "local").exists())

    def test_not_a_toolchain_binary_is_left_alone(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "bin" / "lean"
            fake.parent.mkdir()
            fake.write_text("#!/bin/sh\nexit 1\n")
            fake.chmod(0o755)
            env = {"LEAN_PATH": ""}
            self.assertEqual(lean_stage.stage_env(str(fake), env, Path(td) / "local"), (str(fake), env))


if __name__ == "__main__":
    unittest.main()
