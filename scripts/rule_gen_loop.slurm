#!/bin/bash
#
# Steps 1-3: Topological batch compilation (v4.33.1 -> v4.34.0), LLM repair,
# iterative ruleset induction, A/B regression gating, and <50MB releases.
#
# Usage (from repository root), after scripts/fetch_formalpedia.slurm and scripts/fp_step0_graph.slurm:
#   mkdir -p slurm_out
#   sbatch scripts/rule_gen_loop.slurm          # finds <repo parent>/envs_0df444a.sqf automatically
#   # Elsewhere: DATASET_SQSH=/path/to/envs_0df444a.sqf sbatch scripts/rule_gen_loop.slurm
#   # Push every finished batch to a public Hugging Face dataset repo (needs huggingface_hub in the
#   # container's Python and a login: `hf auth login` once, or export HF_TOKEN before sbatch):
#   HF_REPO=<hf-user-or-org>/lean-upgrade-v4.34 sbatch scripts/rule_gen_loop.slurm
#   # Continue a killed run (also pushes batches whose upload had not finished):
#   sbatch scripts/rule_gen_loop.slurm -- --resume
#
# Progress: timestamped lines in slurm_out/slurm_<jobid>.out. Follow with:
#   tail -f slurm_out/slurm_<jobid>.out
#
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --cpus-per-task=16
#SBATCH --time=2-00:00:00
#SBATCH --mem=64GB
#SBATCH --job-name=lean-rule-gen
#SBATCH --mail-type=ALL
#SBATCH --mail-user=pa2439@nyu.edu
#SBATCH --output=slurm_out/slurm_%j.out
#SBATCH --account=torch_pr_929_tandon_advanced

set -euo pipefail

# Repo root: the submit dir when sbatch is run from the repo root, else $SCRATCH/universal-lean-adapter.
if [ -z "${REPO:-}" ] && [ -f "${SLURM_SUBMIT_DIR:-}/scripts/fp_step0_graph.py" ]; then REPO="$SLURM_SUBMIT_DIR"; fi
REPO="${REPO:-$SCRATCH/universal-lean-adapter}"
STEP0_DIR="${STEP0_DIR:-$REPO/out/step0_fp}"
# Formalpedia SquashFS image; defaults to envs_0df444a.sqf one level above the repo when present.
DATASET_SQSH="${DATASET_SQSH:-}"
if [ -z "$DATASET_SQSH" ] && [ -f "$(dirname "$REPO")/envs_0df444a.sqf" ]; then
    DATASET_SQSH="$(dirname "$REPO")/envs_0df444a.sqf"
fi
SQSH_SUBDIR="${SQSH_SUBDIR:-}"                                    # optional subdir inside the image (auto-detected if empty; not needed for fetch_formalpedia.slurm images)
SRC_CORPUS="${SRC_CORPUS:-$SCRATCH/formalpedia/envs/0df444a}"     # fallback if DATASET_SQSH is unset
ENVS_ROOT="${ENVS_ROOT:-$SCRATCH/lean-envs}"                      # TODO: Lake workspaces root
OLD_WS="${OLD_WS:-$ENVS_ROOT/v4.33.1}"
NEW_WS="${NEW_WS:-$ENVS_ROOT/v4.34.0}"
OUT_DIR="${OUT_DIR:-$REPO/out/rule_gen_v434}"
SECRETS="${SECRETS:-$REPO/secrets.json}"
ELAN_DIR="${ELAN_DIR:-$SCRATCH/.elan}"                            # TODO: elan installation
OVERLAY="${OVERLAY:-$SCRATCH/envs/overlay-15GB-500K.ext3}"
SIF="${SIF:-/share/apps/images/cuda12.1.1-cudnn8.9.0-devel-ubuntu22.04.2.sif}"
HF_REPO="${HF_REPO:-}"                                            # optional: Hugging Face dataset repo id (public)
# Node-local copy of the toolchains + Mathlib .oleans (lean_stage.py); set STAGE_DIR= (empty) to read them from $SCRATCH.
# Default: a node-wide folder that outlives the job (/state/partition1, the node's local disk), so a later
# job on the same node reuses the copy (~22 GB). $SLURM_TMPDIR is deleted after every job: only a fallback.
if [ -z "${STAGE_DIR+x}" ]; then
    if [ -d /state/partition1 ] && [ -w /state/partition1 ]; then
        STAGE_DIR="/state/partition1/lean-stage-$USER"
    else
        STAGE_DIR="${SLURM_TMPDIR:-${TMPDIR:-/tmp}}/lean-stage-$USER"
    fi
fi
PERSISTENT_WORKERS="${PERSISTENT_WORKERS:-8}"
CPUS="${SLURM_CPUS_PER_TASK:-16}"
N_LAB_WORKERS=0
if [ -n "${LAB_BUCKET:-}" ]; then N_LAB_WORKERS="${LAB_WORKERS:-2}"; fi
# Per-worker memory cap (MB, `lean -M`, measured on resident memory incl. mapped Mathlib .oleans): the job's
# memory minus 16 GB for the Python loop, shared by both pools' workers, so one huge file is recorded as
# "memory_limit" instead of the job being OOM-killed. WORKER_MEMORY_MB=0 turns it off.
if [ -z "${WORKER_MEMORY_MB:-}" ]; then
    if [ -n "${SLURM_MEM_PER_NODE:-}" ]; then
        WORKER_MEMORY_MB=$(( (SLURM_MEM_PER_NODE - 16384) / (2 * PERSISTENT_WORKERS + N_LAB_WORKERS) ))
    else
        WORKER_MEMORY_MB=0
    fi
fi
# Threads per worker (`lean -j`): a fair share of the job's CPUs instead of every worker using all of them.
WORKER_THREADS="${WORKER_THREADS:-$(( CPUS / PERSISTENT_WORKERS > 0 ? CPUS / PERSISTENT_WORKERS : 1 ))}"

[ "${1:-}" = "--" ] && shift
EXTRA_ARGS=("$@")

BIND_ARGS=()
if [ -n "$DATASET_SQSH" ]; then
    if [ ! -f "$DATASET_SQSH" ]; then
        echo "ERROR: DATASET_SQSH not found: $DATASET_SQSH"
        exit 1
    fi
    BIND_ARGS=(--bind "$DATASET_SQSH:/dataset:image-src=/")
    SRC_CORPUS="/dataset${SQSH_SUBDIR:+/${SQSH_SUBDIR#/}}"
elif [ ! -e "$SRC_CORPUS" ]; then
    echo "ERROR: no Formalpedia image at $(dirname "$REPO")/envs_0df444a.sqf and corpus path not found: $SRC_CORPUS (build the image with: sbatch scripts/fetch_formalpedia.slurm)"
    exit 1
fi

for req in "$STEP0_DIR/graph.jsonl" "$OLD_WS" "$NEW_WS" "$SECRETS"; do
    if [ ! -e "$req" ]; then
        echo "ERROR: required path not found: $req"
        exit 1
    fi
done

CMD=(
    python3 "$REPO/scripts/rule_gen_loop.py"
    --step0-dir "$STEP0_DIR"
    --src "$SRC_CORPUS"
    --old-ws "$OLD_WS"
    --new-ws "$NEW_WS"
    --out "$OUT_DIR"
    --secrets "$SECRETS"
    --init-rules empty
    --batch-base-size 100
    -j "${JOBS:-$CPUS}"
    --persistent-workers "$PERSISTENT_WORKERS"
    --worker-memory-mb "$WORKER_MEMORY_MB"
    --worker-threads "$WORKER_THREADS"
)
# Formalpedia commit of the image (written by fetch_formalpedia.slurm / scripts/corpus_source.py record).
if [ -n "$DATASET_SQSH" ] && [ -f "$DATASET_SQSH.source.json" ]; then
    CMD+=(--source-info "$DATASET_SQSH.source.json")
elif [ -n "$DATASET_SQSH" ]; then
    echo "WARNING: $DATASET_SQSH.source.json missing: the Formalpedia commit will not be recorded"
fi
if [ -n "$STAGE_DIR" ]; then
    mkdir -p "$STAGE_DIR"
    BIND_ARGS+=(--bind "$STAGE_DIR")      # visible inside the container at the same path
    CMD+=(--stage-dir "$STAGE_DIR")
fi
if [ -n "$HF_REPO" ]; then
    CMD+=(--hf-repo "$HF_REPO")
fi
if [ ${#EXTRA_ARGS[@]} -gt 0 ]; then
    CMD+=("${EXTRA_ARGS[@]}")
fi
# LAB_BUCKET=b: stream without the LLM (publish what passes; broken files go to OUT/broken.jsonl) and run
# scripts/rule_lab.py next to it, which turns every b broken files into verified rules that the streamer
# picks up at its next batch.
if [ -n "${LAB_BUCKET:-}" ]; then
    CMD+=(--no-llm --watch-ruleset "$OUT_DIR/lab/current")
    LAB_CMD=(python3 "$REPO/scripts/rule_lab.py" --run-dir "$OUT_DIR" --src "$SRC_CORPUS" --new-ws "$NEW_WS"
             --secrets "$SECRETS" --profile "${LAB_PROFILE:-rule_gen}" --bucket-size "$LAB_BUCKET" --watch
             --workers "${LAB_WORKERS:-2}" --worker-memory-mb "$WORKER_MEMORY_MB" --worker-threads "$WORKER_THREADS")
    if [ -n "$STAGE_DIR" ]; then LAB_CMD+=(--stage-dir "$STAGE_DIR"); fi
    CMD=(bash "$REPO/scripts/run_with_lab.sh" "${#LAB_CMD[@]}" "${LAB_CMD[@]}" "${CMD[@]}")
fi
echo "Starting rule-gen-update job: step0=$STEP0_DIR sqsh=${DATASET_SQSH:-none} out=$OUT_DIR hf=${HF_REPO:-off}"
echo "Lean workers: $PERSISTENT_WORKERS per version, memory cap ${WORKER_MEMORY_MB} MB, $WORKER_THREADS thread(s) each; stage dir ${STAGE_DIR:-off}"

# The inner script is single-quoted (nothing is expanded by this shell); ELAN_DIR, REPO and the
# command are passed as positional args so `$` or quotes inside any argument are never re-interpreted.
# ${BIND_ARGS[@]+...} keeps `set -u` happy on bash < 4.4 when the array is empty.
singularity exec --fakeroot --overlay "$OVERLAY:ro" ${BIND_ARGS[@]+"${BIND_ARGS[@]}"} "$SIF" /bin/bash -c '
set -euo pipefail
source /ext3/env.sh || true
export ELAN_HOME="$1"
REPO_DIR="$2"
shift 2
export PATH="$ELAN_HOME/bin:$PATH"
export PYTHONUNBUFFERED=1
if [ -n "${LM_OLEAN_PACKS:-}" ]; then
    SO="$REPO_DIR/shim/olean_pack.so"
    if [ ! -f "$SO" ]; then
        gcc -O2 -shared -fPIC -o "$SO" "$REPO_DIR/shim/olean_pack.c" -ldl -lpthread
    fi
    export LD_PRELOAD="$SO${LD_PRELOAD:+:$LD_PRELOAD}"
fi
cd "$REPO_DIR"
exec "$@"
' bash "$ELAN_DIR" "$REPO" "${CMD[@]}"
