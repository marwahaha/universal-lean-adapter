#!/bin/bash
#
# Build the Lean workspaces Steps 1-3 need (env/setup_env.sh inside the container):
#   $ELAN_DIR                      elan + the leanprover/lean4 toolchains
#   $ENVS_ROOT/<version>/          Lake workspace with Mathlib@<version> and its prebuilt .oleans
# Everything (toolchains, workspaces, Mathlib's download cache) goes to $SCRATCH, nothing to $HOME.
# Versions whose Mathlib.olean already exists are skipped, so a run killed by the time limit can
# simply be resubmitted. FORCE=1 rebuilds them anyway. Needs internet (GitHub + Mathlib cache).
#
# Usage (from repository root):
#   mkdir -p slurm_out
#   sbatch scripts/setup_lean_env.slurm                         # v4.33.1 (source) and v4.34.0
#   VERSIONS="v4.34.0" sbatch scripts/setup_lean_env.slurm      # only some versions
#   FORCE=1 sbatch scripts/setup_lean_env.slurm                 # rebuild existing workspaces
#
# Defaults match scripts/rule_gen_loop.slurm (ELAN_DIR, ENVS_ROOT -> OLD_WS / NEW_WS).
# Progress: tail -f slurm_out/slurm_<jobid>.out
#
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --cpus-per-task=4
#SBATCH --time=03:00:00
#SBATCH --mem=16GB
#SBATCH --job-name=lean-env-setup
#SBATCH --mail-type=ALL
#SBATCH --mail-user=pa2439@nyu.edu
#SBATCH --output=slurm_out/slurm_%j.out
#SBATCH --account=torch_pr_929_tandon_advanced

set -euo pipefail

# Repo root: the submit dir when sbatch is run from the repo root, else $SCRATCH/universal-lean-adapter.
if [ -z "${REPO:-}" ] && [ -f "${SLURM_SUBMIT_DIR:-}/env/setup_env.sh" ]; then REPO="$SLURM_SUBMIT_DIR"; fi
REPO="${REPO:-$SCRATCH/universal-lean-adapter}"
ENVS_ROOT="${ENVS_ROOT:-$SCRATCH/lean-envs}"
ELAN_DIR="${ELAN_DIR:-$SCRATCH/.elan}"
CACHE_DIR="${CACHE_DIR:-$SCRATCH/.cache}"                       # Mathlib download cache (instead of ~/.cache)
SOURCE_VERSION="${SOURCE_VERSION:-v4.33.1}"
VERSIONS="${VERSIONS:-v4.33.1 v4.34.0}"
SRC_LINK="${SRC_LINK:-/dataset}"                                 # where the source workspace's src/ points (the job image mount)
OVERLAY="${OVERLAY:-$SCRATCH/envs/overlay-15GB-500K.ext3}"
SIF="${SIF:-/share/apps/images/cuda12.1.1-cudnn8.9.0-devel-ubuntu22.04.2.sif}"
FORCE="${FORCE:-0}"

if [ ! -f "$REPO/env/setup_env.sh" ]; then
    echo "ERROR: $REPO/env/setup_env.sh not found (submit from the repo root or set REPO)"
    exit 1
fi

TODO=()
for v in $VERSIONS; do
    if [ "$FORCE" != "1" ] && [ -f "$ENVS_ROOT/$v/.lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean" ]; then
        echo "skip $v: Mathlib oleans already in $ENVS_ROOT/$v (FORCE=1 to rebuild)"
    else
        TODO+=("$v")
    fi
done
if [ ${#TODO[@]} -eq 0 ]; then
    echo "all workspaces ready under $ENVS_ROOT: $VERSIONS"
    exit 0
fi

mkdir -p "$ENVS_ROOT" "$ELAN_DIR" "$CACHE_DIR"
echo "[$(date '+%F %T')] setting up ${TODO[*]} under $ENVS_ROOT (elan: $ELAN_DIR, cache: $CACHE_DIR)"

# The inner script is single-quoted; paths are passed as positional args so nothing is re-expanded.
singularity exec --fakeroot --overlay "$OVERLAY:ro" "$SIF" /bin/bash -c '
set -euo pipefail
source /ext3/env.sh || true
export ELAN_HOME="$1" XDG_CACHE_HOME="$2" MATHLIB_CACHE_DIR="$2/mathlib"
REPO_DIR="$3" ENVS="$4" SRC_VERSION="$5" SRC_LINK="$6"
shift 6
export PATH="$ELAN_HOME/bin:$PATH"
cd "$REPO_DIR"
bash env/setup_env.sh --source-version "$SRC_VERSION" "$ENVS" "$SRC_LINK" "$@"
for v in "$@"; do
    printf "%s: " "$v"; (cd "$ENVS/$v" && lake env lean --version)
done
' bash "$ELAN_DIR" "$CACHE_DIR" "$REPO" "$ENVS_ROOT" "$SOURCE_VERSION" "$SRC_LINK" "${TODO[@]}"

echo "[$(date '+%F %T')] done. Mathlib cache ($(du -sh "$CACHE_DIR/mathlib" 2>/dev/null | cut -f1)) can be deleted: rm -rf $CACHE_DIR/mathlib"
