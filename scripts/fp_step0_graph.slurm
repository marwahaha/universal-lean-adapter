#!/bin/bash
#
# Step 0: Build the Formalpedia dependency graph, topological sort, doubling-batch
# schedule, and structural statistics (scripts/fp_step0_graph.py).
#
# Usage (from repository root):
#   mkdir -p slurm_out
#   sbatch scripts/fetch_formalpedia.slurm      # once: builds <repo parent>/envs_0df444a.sqf from GitHub
#   sbatch scripts/fp_step0_graph.slurm         # finds that image automatically and mounts it read-only
#   # Elsewhere: DATASET_SQSH=/path/to/envs_0df444a.sqf sbatch scripts/fp_step0_graph.slurm
#   # or pass a .sqsh/.sqf path or an unpacked directory: sbatch scripts/fp_step0_graph.slurm /path/to/corpus
#
# Progress: timestamped lines in slurm_out/slurm_<jobid>.out. Follow with:
#   tail -f slurm_out/slurm_<jobid>.out
#
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --cpus-per-task=16
#SBATCH --time=06:00:00
#SBATCH --mem=64GB
#SBATCH --job-name=fp-step0-graph
#SBATCH --mail-type=ALL
#SBATCH --mail-user=pa2439@nyu.edu
#SBATCH --output=slurm_out/slurm_%j.out
#SBATCH --account=torch_pr_929_tandon_advanced

set -euo pipefail

# Repo root: the submit dir when sbatch is run from the repo root, else $SCRATCH/universal-lean-adapter.
if [ -z "${REPO:-}" ] && [ -f "${SLURM_SUBMIT_DIR:-}/scripts/fp_step0_graph.py" ]; then REPO="$SLURM_SUBMIT_DIR"; fi
REPO="${REPO:-$SCRATCH/universal-lean-adapter}"
# Formalpedia SquashFS image; defaults to envs_0df444a.sqf one level above the repo when present.
DATASET_SQSH="${DATASET_SQSH:-}"
if [ -z "$DATASET_SQSH" ] && [ -f "$(dirname "$REPO")/envs_0df444a.sqf" ]; then
    DATASET_SQSH="$(dirname "$REPO")/envs_0df444a.sqf"
fi
SQSH_SUBDIR="${SQSH_SUBDIR:-}"                                    # optional subdir inside the image (auto-detected if empty; not needed for fetch_formalpedia.slurm images)
DEFAULT_SRC="${DEFAULT_SRC:-$SCRATCH/formalpedia/envs/0df444a}"   # fallback unpacked path if DATASET_SQSH is unset
OUT_DIR="${OUT_DIR:-$REPO/out/step0_fp}"
BATCH_BASE_SIZE="${BATCH_BASE_SIZE:-100}"
OVERLAY="${OVERLAY:-$SCRATCH/envs/overlay-15GB-500K.ext3}"
SIF="${SIF:-/share/apps/images/cuda12.1.1-cudnn8.9.0-devel-ubuntu22.04.2.sif}"

SRC="$DEFAULT_SRC"
if [ $# -gt 0 ] && [ "$1" != "--" ]; then
    SRC="$1"
    shift
fi
[ "${1:-}" = "--" ] && shift
EXTRA_ARGS=("$@")

BIND_ARGS=()
if [ -n "$DATASET_SQSH" ]; then
    if [ ! -f "$DATASET_SQSH" ]; then
        echo "ERROR: DATASET_SQSH not found: $DATASET_SQSH"
        exit 1
    fi
    BIND_ARGS=(--bind "$DATASET_SQSH:/dataset:image-src=/")
    SRC="/dataset${SQSH_SUBDIR:+/${SQSH_SUBDIR#/}}"
elif [ ! -e "$SRC" ]; then
    echo "ERROR: no Formalpedia image at $(dirname "$REPO")/envs_0df444a.sqf and source path not found: $SRC (build the image with: sbatch scripts/fetch_formalpedia.slurm)"
    exit 1
fi

WORKERS="${SLURM_CPUS_PER_TASK:-16}"
CMD=(
    python3 "$REPO/scripts/fp_step0_graph.py"
    --src "$SRC"
    --out "$OUT_DIR"
    -j "$WORKERS"
    --batch-base-size "$BATCH_BASE_SIZE"
    --write-batches
    --progress-every 15
)
# Formalpedia commit of the image (written by fetch_formalpedia.slurm / scripts/corpus_source.py record).
if [ -n "$DATASET_SQSH" ] && [ -f "$DATASET_SQSH.source.json" ]; then
    CMD+=(--source-info "$DATASET_SQSH.source.json")
elif [ -n "$DATASET_SQSH" ]; then
    echo "WARNING: $DATASET_SQSH.source.json missing: the Formalpedia commit will not be recorded"
fi
if [ ${#EXTRA_ARGS[@]} -gt 0 ]; then
    CMD+=("${EXTRA_ARGS[@]}")
fi
echo "Starting Step 0 FP graph build: src=$SRC sqsh=${DATASET_SQSH:-none} out=$OUT_DIR workers=$WORKERS"

# The inner script is single-quoted (nothing is expanded by this shell); REPO and the command are
# passed as positional args so `$` or quotes inside any argument are never re-interpreted.
# ${BIND_ARGS[@]+...} keeps `set -u` happy on bash < 4.4 when the array is empty.
singularity exec --fakeroot --overlay "$OVERLAY:ro" ${BIND_ARGS[@]+"${BIND_ARGS[@]}"} "$SIF" /bin/bash -c '
set -euo pipefail
source /ext3/env.sh || true
export PYTHONUNBUFFERED=1
cd "$1"
shift
exec "$@"
' bash "$REPO" "${CMD[@]}"
