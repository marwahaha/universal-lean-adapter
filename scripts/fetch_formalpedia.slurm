#!/bin/bash
#
# Fetch the current Formalpedia snapshot from GitHub and pack it into a SquashFS image,
# without ever unpacking its ~3M files onto the filesystem (no inode-quota pressure).
#
#   GitHub tarball  --(curl)-->  formalpedia-main.tar.gz  --(gzip -dc | sqfstar)-->  envs_0df444a.sqf
#
# The image is only installed if its .lean counts match the snapshot's own MANIFEST.json.
#
# Usage (from repository root):
#   mkdir -p slurm_out
#   sbatch scripts/fetch_formalpedia.slurm
#   tail -f slurm_out/fp_fetch_<jobid>.out
#
# Then run Step 0 on the new image as usual:
#   sbatch scripts/fp_step0_graph.slurm
#
# Re-running is safe: a fully downloaded tarball is reused, and a failed build never
# replaces the existing image.
#
# Knobs (environment variables):
#   OUT_SQF          image to produce      (default: <repo parent>/envs_0df444a.sqf, where the other scripts look)
#   WORK_DIR         where the tarball goes (default: <repo parent>)
#   ENV_DIR          environment to verify  (default: 0df444a)
#   SQFS_TOOLS       prefix with bin/sqfstar; installed there via micromamba if missing
#                    (default: $SCRATCH/sqfs-tools)
#   MIN_FRACTION     required share of the manifest counts (default: 0.99)
#   KEEP_TARBALL=1   keep the tarball after a verified build (default: delete it)
#   FORCE_DOWNLOAD=1 ignore a previously completed download
#
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --cpus-per-task=8
#SBATCH --time=12:00:00
#SBATCH --mem=32GB
#SBATCH --job-name=fp-fetch
#SBATCH --mail-type=ALL
#SBATCH --mail-user=pa2439@nyu.edu
#SBATCH --output=slurm_out/fp_fetch_%j.out
#SBATCH --account=torch_pr_929_tandon_advanced

set -euo pipefail

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [fp_fetch] $*"; }
die() { log "ERROR: $*"; exit 1; }

if [ -z "${REPO:-}" ] && [ -f "${SLURM_SUBMIT_DIR:-}/scripts/fp_step0_graph.py" ]; then REPO="$SLURM_SUBMIT_DIR"; fi
REPO="${REPO:-$SCRATCH/universal-lean-adapter}"
PARENT="$(dirname "$REPO")"
OUT_SQF="${OUT_SQF:-$PARENT/envs_0df444a.sqf}"
WORK_DIR="${WORK_DIR:-$PARENT}"
ENV_DIR="${ENV_DIR:-0df444a}"
SQFS_TOOLS="${SQFS_TOOLS:-$SCRATCH/sqfs-tools}"
MIN_FRACTION="${MIN_FRACTION:-0.99}"
URL="${URL:-https://codeload.github.com/prove2me/formalpedia/tar.gz/refs/heads/main}"
NPROC="${SLURM_CPUS_PER_TASK:-$(nproc)}"

TARBALL="$WORK_DIR/formalpedia-main.tar.gz"
DONE_MARK="$TARBALL.complete"
NEW_SQF="$OUT_SQF.new"
mkdir -p "$WORK_DIR" "$(dirname "$OUT_SQF")"
log "repo=$REPO out=$OUT_SQF work=$WORK_DIR env=$ENV_DIR cpus=$NPROC"

# ---------------------------------------------------------------------------------------------
# 0. squashfs-tools >= 4.6 (sqfstar) without root or container: micromamba into $SQFS_TOOLS
# ---------------------------------------------------------------------------------------------
export PATH="$SQFS_TOOLS/bin:$PATH"
if ! command -v sqfstar >/dev/null 2>&1; then
    log "sqfstar not found; installing squashfs-tools into $SQFS_TOOLS via micromamba"
    MM_DIR="$SCRATCH/.micromamba-bin"
    mkdir -p "$MM_DIR"
    if [ ! -x "$MM_DIR/bin/micromamba" ]; then
        curl -Ls --fail https://micro.mamba.pm/api/micromamba/linux-64/latest | tar -xj -C "$MM_DIR" bin/micromamba
    fi
    MAMBA_ROOT_PREFIX="$SCRATCH/.micromamba" "$MM_DIR/bin/micromamba" create -y -q \
        -p "$SQFS_TOOLS" -c conda-forge "squashfs-tools>=4.6" pigz
fi
command -v sqfstar >/dev/null 2>&1 || die "sqfstar still unavailable"
command -v unsquashfs >/dev/null 2>&1 || die "unsquashfs unavailable"
log "using $(sqfstar -version 2>&1 | head -1)"
DECOMP=(gzip -dc)
command -v pigz >/dev/null 2>&1 && DECOMP=(pigz -dc -p "$NPROC")

# ---------------------------------------------------------------------------------------------
# 1. Download. codeload generates the archive on the fly (no byte ranges, and the repo changes
#    daily), so a broken transfer restarts from scratch instead of resuming.
# ---------------------------------------------------------------------------------------------
if [ "${FORCE_DOWNLOAD:-0}" = "1" ]; then rm -f "$DONE_MARK"; fi
if [ -f "$DONE_MARK" ] && [ -s "$TARBALL" ]; then
    log "reusing completed download $TARBALL ($(du -h "$TARBALL" | cut -f1))"
else
    rm -f "$DONE_MARK"
    ok=0
    for attempt in 1 2 3; do
        log "downloading $URL (attempt $attempt)"
        if curl -L --fail --retry 5 --retry-delay 30 --connect-timeout 60 \
                --speed-limit 10240 --speed-time 300 -sS -o "$TARBALL.part" "$URL"; then
            mv "$TARBALL.part" "$TARBALL"; ok=1; break
        fi
        log "download attempt $attempt failed"; rm -f "$TARBALL.part"; sleep 60
    done
    [ "$ok" = "1" ] || die "download failed 3 times (GitHub may refuse archives this large; use a sparse git clone instead)"
    touch "$DONE_MARK"
    log "downloaded $(du -h "$TARBALL" | cut -f1)"
fi

# ---------------------------------------------------------------------------------------------
# 2. Build the image straight from the tar stream (single decompression pass, no extraction).
#    A truncated/corrupt gzip makes the pipeline fail here (pipefail), before anything is replaced.
# ---------------------------------------------------------------------------------------------
rm -f "$NEW_SQF"
log "building $NEW_SQF with sqfstar (zstd, $NPROC processors)"
"${DECOMP[@]}" "$TARBALL" | sqfstar -comp zstd -processors "$NPROC" "$NEW_SQF" \
    || { rm -f "$NEW_SQF"; rm -f "$DONE_MARK"; die "image build failed (tarball probably truncated; it will be re-downloaded on the next run)"; }
log "built $NEW_SQF ($(du -h "$NEW_SQF" | cut -f1))"

# ---------------------------------------------------------------------------------------------
# 3. Verify against the snapshot's own MANIFEST.json before installing.
# ---------------------------------------------------------------------------------------------
LISTING="$WORK_DIR/.fp_fetch_listing.$$"
unsquashfs -lc "$NEW_SQF" > "$LISTING"
MANIFEST_PATH="$(grep -m1 -E '/MANIFEST\.json$' "$LISTING" | sed 's#^squashfs-root/##')"
[ -n "$MANIFEST_PATH" ] || { rm -f "$LISTING"; die "MANIFEST.json not found in image"; }
TOP="${MANIFEST_PATH%/MANIFEST.json}"
SUBDIR="${TOP:+$TOP/}envs/$ENV_DIR"
unsquashfs -cat "$NEW_SQF" "$MANIFEST_PATH" > "$WORK_DIR/.fp_manifest.$$"

python3 - "$LISTING" "$WORK_DIR/.fp_manifest.$$" "$SUBDIR" "$ENV_DIR" "$MIN_FRACTION" <<'EOF' || { rm -f "$LISTING" "$WORK_DIR/.fp_manifest.$$"; die "verification failed; existing image left untouched, new image kept as $NEW_SQF"; }
import json, sys
listing, manifest, subdir, env, min_frac = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], float(sys.argv[5])
envs = {e["dir"]: e for e in json.load(open(manifest))["environments"]}
if env not in envs:
    sys.exit(f"environment {env} not in MANIFEST.json (has: {sorted(envs)})")
want = {"Theorems": envs[env]["theorems"], "Definitions": envs[env]["definitions"], "Solutions": envs[env]["solutions"]}
have = dict.fromkeys(want, 0)
shards = 0
prefix = f"squashfs-root/{subdir}/"
for line in open(listing):
    line = line.rstrip("\n")
    if not line.startswith(prefix):
        continue
    rest = line[len(prefix):]
    kind = rest.split("/", 1)[0]
    if kind in have and rest.endswith(".lean"):
        have[kind] += 1
    elif rest.startswith("graph-") and rest.endswith(".jsonl"):
        shards += 1
bad = False
for k in want:
    frac = have[k] / want[k] if want[k] else 1.0
    flag = "OK" if frac >= min_frac else "TOO FEW"
    bad |= frac < min_frac
    print(f"  {k:<12} {have[k]:>10,} / {want[k]:>10,} in manifest ({100 * frac:6.2f}%)  {flag}")
print(f"  graph shards {shards:>10,}   (manifest edges: {envs[env]['edges']:,})")
sys.exit(1 if bad else 0)
EOF
rm -f "$LISTING" "$WORK_DIR/.fp_manifest.$$"
log "verification passed"

# ---------------------------------------------------------------------------------------------
# 4. Install: keep the previous image as .prev (delete it yourself once Step 0 looks right).
# ---------------------------------------------------------------------------------------------
if [ -e "$OUT_SQF" ]; then
    mv -f "$OUT_SQF" "$OUT_SQF.prev"
    log "previous image kept as $OUT_SQF.prev"
fi
mv "$NEW_SQF" "$OUT_SQF"
if [ "${KEEP_TARBALL:-0}" != "1" ]; then
    rm -f "$TARBALL" "$DONE_MARK"
    log "removed tarball (set KEEP_TARBALL=1 to keep it)"
fi

log "DONE -> $OUT_SQF"
log "corpus inside the image: $SUBDIR"
log "next: SQSH_SUBDIR=$SUBDIR sbatch scripts/fp_step0_graph.slurm"
