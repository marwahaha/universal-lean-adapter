#!/bin/bash
#
# Fetch the current Formalpedia snapshot from GitHub and pack one environment into a SquashFS
# image, without ever writing its ~3M files to the filesystem (no inode-quota pressure).
#
#   Route "git" (default):  git clone --depth 1 --bare  -->  formalpedia.git (one pack file)
#                           git archive HEAD:envs/0df444a | sqfstar  -->  envs_0df444a.sqf
#   Route "tarball" (fallback if the clone fails):
#                           curl GitHub tarball  -->  formalpedia-main.tar.gz
#                           gzip -dc | (keep envs/0df444a) | sqfstar  -->  envs_0df444a.sqf
#
# Both routes produce the same image layout, with the environment as a folder at the root:
#   0df444a/{Definitions,Theorems,Solutions}/hex_XX/hex_YY/*.lean, 0df444a/graph-*.jsonl, 0df444a/index-*.jsonl
# which Step 0 and the rule-gen loop find automatically (no SQSH_SUBDIR needed).
#
# The image is only installed if its .lean counts match the snapshot's own MANIFEST.json.
# Next to it goes envs_0df444a.sqf.source.json: the Formalpedia commit the image was built from
# (Step 0 and the rule-gen loop record it; see scripts/corpus_source.py).
#
# Usage (from repository root):
#   mkdir -p slurm_out
#   sbatch scripts/fetch_formalpedia.slurm
#   tail -f slurm_out/fp_fetch_<jobid>.out
# then:
#   sbatch scripts/fp_step0_graph.slurm
#
# Re-running is safe: a completed download is reused, and a failed build never replaces the
# existing image.
#
# Knobs (environment variables):
#   ROUTE            auto (git, then tarball) | git | tarball      (default: auto)
#   OUT_SQF          image to produce        (default: <repo parent>/envs_0df444a.sqf, where the other scripts look)
#   WORK_DIR         where the download goes (default: <repo parent>)
#   ENV_DIR          environment to pack     (default: 0df444a)
#   SQFS_TOOLS       prefix with bin/sqfstar; installed there via micromamba if missing
#                    (default: $SCRATCH/sqfs-tools)
#   MIN_FRACTION     required share of the manifest counts (default: 0.99)
#   SQFS_MEM         sqfstar cache size, e.g. 16G (default: 1/4 of the job's memory). sqfstar otherwise
#                    sizes its caches from the node's total RAM and gets OOM-killed by Slurm.
#   KEEP_DOWNLOAD=1  keep the bare clone / tarball after a verified build (default: delete it)
#   FORCE_DOWNLOAD=1 ignore a previously completed download
#   GIT_URL, TARBALL_URL  sources (default: github.com/prove2me/formalpedia, branch main)
#
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --cpus-per-task=8
#SBATCH --time=12:00:00
#SBATCH --mem=64GB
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
ROUTE="${ROUTE:-auto}"
OUT_SQF="${OUT_SQF:-$PARENT/envs_0df444a.sqf}"
WORK_DIR="${WORK_DIR:-$PARENT}"
ENV_DIR="${ENV_DIR:-0df444a}"
SQFS_TOOLS="${SQFS_TOOLS:-$SCRATCH/sqfs-tools}"
MIN_FRACTION="${MIN_FRACTION:-0.99}"
GIT_URL="${GIT_URL:-https://github.com/prove2me/formalpedia.git}"
TARBALL_URL="${TARBALL_URL:-https://codeload.github.com/prove2me/formalpedia/tar.gz/refs/heads/main}"
NPROC="${SLURM_CPUS_PER_TASK:-$(nproc)}"
# SLURM_MEM_PER_NODE is in MB; give sqfstar a quarter of it (min 2G) so the job stays under --mem.
if [ -z "${SQFS_MEM:-}" ]; then
    if [ -n "${SLURM_MEM_PER_NODE:-}" ]; then SQFS_MEM="$(( SLURM_MEM_PER_NODE / 4 > 2048 ? SLURM_MEM_PER_NODE / 4 : 2048 ))M"
    else SQFS_MEM=8G; fi
fi
SQFSTAR=(sqfstar -comp zstd -processors "$NPROC" -mem "$SQFS_MEM")

BARE="$WORK_DIR/formalpedia.git"
TARBALL="$WORK_DIR/formalpedia-main.tar.gz"
NEW_SQF="$OUT_SQF.new"
MANIFEST="$WORK_DIR/.fp_manifest.$$.json"
LISTING="$WORK_DIR/.fp_listing.$$"
COMMIT_FILE="$WORK_DIR/.fp_commit.$$"     # "<sha> <commit date>" of the snapshot being built
export GIT_TERMINAL_PROMPT=0
mkdir -p "$WORK_DIR" "$(dirname "$OUT_SQF")"
trap 'rm -f "$MANIFEST" "$LISTING" "$COMMIT_FILE"' EXIT
case "$ROUTE" in auto|git|tarball) ;; *) die "ROUTE must be auto, git or tarball (got '$ROUTE')";; esac
log "route=$ROUTE repo=$REPO out=$OUT_SQF work=$WORK_DIR env=$ENV_DIR cpus=$NPROC sqfstar_mem=$SQFS_MEM"

# ---------------------------------------------------------------------------------------------
# 0. Tools: squashfs-tools >= 4.6 (sqfstar), plus git/pigz if missing. No root or container:
#    installed once with micromamba into $SQFS_TOOLS.
# ---------------------------------------------------------------------------------------------
export PATH="$SQFS_TOOLS/bin:$PATH"
if ! command -v sqfstar >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then
    log "installing squashfs-tools/git/pigz into $SQFS_TOOLS via micromamba"
    MM_DIR="$SCRATCH/.micromamba-bin"
    mkdir -p "$MM_DIR"
    if [ ! -x "$MM_DIR/bin/micromamba" ]; then
        curl -Ls --fail https://micro.mamba.pm/api/micromamba/linux-64/latest | tar -xj -C "$MM_DIR" bin/micromamba
    fi
    MAMBA_ROOT_PREFIX="$SCRATCH/.micromamba" "$MM_DIR/bin/micromamba" create -y -q \
        -p "$SQFS_TOOLS" -c conda-forge "squashfs-tools>=4.6" git pigz
fi
for tool in sqfstar unsquashfs git python3; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool unavailable"
done
log "using $(sqfstar -version 2>&1 | head -1); $(git --version)"
DECOMP=(gzip -dc)
command -v pigz >/dev/null 2>&1 && DECOMP=(pigz -dc -p "$NPROC")

if [ "${FORCE_DOWNLOAD:-0}" = "1" ]; then rm -rf "$BARE" "$TARBALL" "$TARBALL.complete"; fi
rm -f "$NEW_SQF"

# ---------------------------------------------------------------------------------------------
# Route "git": shallow bare clone (a single pack file, no checkout), then stream the one
# environment out of it as a tar. Returns non-zero on any failure so "auto" can fall back.
# ---------------------------------------------------------------------------------------------
route_git() {
    if git -C "$BARE" rev-parse --verify -q "HEAD:envs/$ENV_DIR" >/dev/null 2>&1; then
        log "reusing bare clone $BARE ($(git -C "$BARE" rev-parse --short HEAD), $(du -sh "$BARE" | cut -f1))"
    else
        rm -rf "$BARE"
        log "cloning $GIT_URL (shallow, bare)"
        if ! git clone --bare --depth 1 --single-branch --branch main "$GIT_URL" "$BARE"; then
            log "git clone failed"; rm -rf "$BARE"; return 1   # download failure: tarball may help
        fi
        git -C "$BARE" rev-parse --verify -q "HEAD:envs/$ENV_DIR" >/dev/null \
            || { log "envs/$ENV_DIR not found in the cloned snapshot"; return 1; }
        log "cloned $(git -C "$BARE" rev-parse --short HEAD) ($(du -sh "$BARE" | cut -f1))"
    fi
    git -C "$BARE" show "HEAD:MANIFEST.json" > "$MANIFEST" || { log "MANIFEST.json missing"; return 1; }
    echo "$(git -C "$BARE" rev-parse HEAD) $(git -C "$BARE" log -1 --format=%cI HEAD)" > "$COMMIT_FILE"
    log "building $NEW_SQF from git archive (zstd, $NPROC processors, cache $SQFS_MEM)"
    if ! git -C "$BARE" archive --format=tar --prefix="$ENV_DIR/" "HEAD:envs/$ENV_DIR" \
            | "${SQFSTAR[@]}" "$NEW_SQF"; then
        # The clone is fine, so the tarball would fail the same way: keep the clone and stop (return 2).
        log "image build from git archive failed (if sqfstar was Killed: out of memory; lower SQFS_MEM or raise --mem)"
        rm -f "$NEW_SQF"; return 2
    fi
}

# ---------------------------------------------------------------------------------------------
# Route "tarball": download GitHub's archive (generated on the fly: no resume, restart on
# failure), keep only envs/$ENV_DIR renamed to $ENV_DIR/, and capture MANIFEST.json on the way.
# ---------------------------------------------------------------------------------------------
route_tarball() {
    if [ -f "$TARBALL.complete" ] && [ -s "$TARBALL" ]; then
        log "reusing completed download $TARBALL ($(du -h "$TARBALL" | cut -f1))"
    else
        rm -f "$TARBALL.complete"
        local ok=0 attempt
        for attempt in 1 2 3; do
            log "downloading $TARBALL_URL (attempt $attempt)"
            if curl -L --fail --retry 5 --retry-delay 30 --connect-timeout 60 \
                    --speed-limit 10240 --speed-time 300 -sS -o "$TARBALL.part" "$TARBALL_URL"; then
                mv "$TARBALL.part" "$TARBALL"; ok=1; break
            fi
            log "download attempt $attempt failed"; rm -f "$TARBALL.part"; sleep 60
        done
        [ "$ok" = "1" ] || { log "tarball download failed 3 times"; return 1; }
        touch "$TARBALL.complete"
        log "downloaded $(du -h "$TARBALL" | cut -f1)"
    fi
    log "building $NEW_SQF from tarball (zstd, $NPROC processors, cache $SQFS_MEM)"
    if ! "${DECOMP[@]}" "$TARBALL" \
            | python3 -c '
import sys, tarfile
env, manifest_out, commit_out = sys.argv[1], sys.argv[2], sys.argv[3]
pre = "envs/" + env
src = tarfile.open(fileobj=sys.stdin.buffer, mode="r|")
dst = tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT)
for m in src:
    rest = m.name.split("/", 1)[1] if "/" in m.name else ""   # drop the top folder (formalpedia-main/)
    if rest == "MANIFEST.json" and m.isfile():
        with open(manifest_out, "wb") as fh:
            fh.write(src.extractfile(m).read())
    elif rest == pre or rest.startswith(pre + "/"):
        m.name = env + rest[len(pre):]
        dst.addfile(m, src.extractfile(m) if m.isfile() else None)
dst.close()
with open(commit_out, "w") as fh:   # GitHub puts the commit SHA in the archive pax "comment" header
    fh.write(src.pax_headers.get("comment", "").strip() + "\n")
' "$ENV_DIR" "$MANIFEST" "$COMMIT_FILE" \
            | "${SQFSTAR[@]}" "$NEW_SQF"; then
        log "image build from tarball failed (truncated download?); it will be re-downloaded next run"
        rm -f "$NEW_SQF" "$TARBALL.complete"; return 1
    fi
    [ -s "$MANIFEST" ] || { log "MANIFEST.json not found in tarball"; return 1; }
}

# ---------------------------------------------------------------------------------------------
# 1+2. Download and build
# ---------------------------------------------------------------------------------------------
USED=""
if [ "$ROUTE" != "tarball" ]; then
    rc=0; route_git || rc=$?
    if [ "$rc" = "0" ]; then USED=git
    elif [ "$rc" = "1" ] && [ "$ROUTE" = "auto" ]; then log "falling back to the tarball route"
    else die "git route failed (clone kept at $BARE; rerun to reuse it)"
    fi
fi
if [ -z "$USED" ]; then
    route_tarball || die "tarball route failed (GitHub may refuse archives this large)"
    USED=tarball
fi
log "built $NEW_SQF via $USED ($(du -h "$NEW_SQF" | cut -f1))"

# ---------------------------------------------------------------------------------------------
# 3. Verify against the snapshot's own MANIFEST.json before installing.
# ---------------------------------------------------------------------------------------------
unsquashfs -lc "$NEW_SQF" > "$LISTING"
python3 - "$LISTING" "$MANIFEST" "$ENV_DIR" "$MIN_FRACTION" <<'EOF' || die "verification failed; existing image left untouched, new image kept as $NEW_SQF"
import json, sys
listing, manifest, env, min_frac = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
envs = {e["dir"]: e for e in json.load(open(manifest))["environments"]}
if env not in envs:
    sys.exit(f"environment {env} not in MANIFEST.json (has: {sorted(envs)})")
want = {"Theorems": envs[env]["theorems"], "Definitions": envs[env]["definitions"], "Solutions": envs[env]["solutions"]}
have = dict.fromkeys(want, 0)
shards = 0
prefix = f"squashfs-root/{env}/"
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
    bad |= frac < min_frac
    print(f"  {k:<12} {have[k]:>10,} / {want[k]:>10,} in manifest ({100 * frac:6.2f}%)  {'OK' if frac >= min_frac else 'TOO FEW'}")
print(f"  graph shards {shards:>10,}   (manifest edges: {envs[env]['edges']:,})")
sys.exit(1 if bad else 0)
EOF
log "verification passed"

# ---------------------------------------------------------------------------------------------
# 4. Install: keep the previous image as .prev (delete it yourself once Step 0 looks right).
# ---------------------------------------------------------------------------------------------
if [ -e "$OUT_SQF" ]; then
    mv -f "$OUT_SQF" "$OUT_SQF.prev"
    if [ -e "$OUT_SQF.source.json" ]; then mv -f "$OUT_SQF.source.json" "$OUT_SQF.prev.source.json"; fi
    log "previous image kept as $OUT_SQF.prev"
fi
mv "$NEW_SQF" "$OUT_SQF"
SRC_COMMIT=""; SRC_DATE=""
read -r SRC_COMMIT SRC_DATE < "$COMMIT_FILE" || true
python3 - "$OUT_SQF.source.json" "$GIT_URL" "$SRC_COMMIT" "$SRC_DATE" "$ENV_DIR" "$USED" "$(basename "$OUT_SQF")" <<'EOF'
import json, re, sys
from datetime import datetime, timezone
out, url, commit, date, env, route, image = sys.argv[1:8]
repo = re.sub(r"^https://github.com/|\.git$", "", url)
json.dump({"repo": repo, "branch": "main", "commit": commit or None, "commit_date": date or None, "env": env,
           "image": image, "route": route,
           "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, open(out, "w"), indent=2)
EOF
if [ -n "$SRC_COMMIT" ]; then
    log "snapshot: $GIT_URL @ $SRC_COMMIT (${SRC_DATE:-date unknown}) -> $OUT_SQF.source.json"
else
    log "WARNING: snapshot commit unknown; record it with: python3 scripts/corpus_source.py record --image $OUT_SQF --commit <sha>"
fi
if [ "${KEEP_DOWNLOAD:-0}" != "1" ]; then
    rm -rf "$BARE" "$TARBALL" "$TARBALL.complete"
    log "removed download (set KEEP_DOWNLOAD=1 to keep it)"
fi

log "DONE -> $OUT_SQF (corpus at $ENV_DIR/ inside the image)"
log "next: sbatch scripts/fp_step0_graph.slurm"
