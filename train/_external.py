"""Modules that live only in the external lean-migrate checkout, not in this repo.

`reward` (LocalVerifier, QueueVerifier, migration_verifier, parallel_reward, publish, lean_source, ...) and
`prepare_round7` are in $LEAN_MIGRATE_ROOT/train (default ~/lean-migrate/train); that checkout's
code/scripts holds the compile reward and apply_rules. Call require(name) before `from name import ...`.
"""
import importlib.util
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("LEAN_MIGRATE_ROOT", Path.home() / "lean-migrate"))
TRAIN = ROOT / "train"


def require(name):
    """Import `name` from $LEAN_MIGRATE_ROOT/train. Loaded by path, so scripts/reward.py (the compile reward,
    also named `reward`) or any other same-named module on sys.path is never picked up instead."""
    path = TRAIN / f"{name}.py"
    module = sys.modules.get(name)
    if module is not None and Path(getattr(module, "__file__", "") or "").resolve() == path.resolve():
        return module
    if not path.is_file():
        raise ImportError(
            f"{name!r} is not part of this repository: it comes from the external lean-migrate checkout, "
            f"expected at {path}. Set LEAN_MIGRATE_ROOT to that checkout (default ~/lean-migrate).", name=name)
    if str(TRAIN) not in sys.path:
        sys.path.insert(1, str(TRAIN))  # after this script's own directory, so the repo's train/ modules win
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module
