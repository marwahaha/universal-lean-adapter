#!/usr/bin/env bash
# Create one Lake workspace per Lean/Mathlib version, with prebuilt Mathlib oleans.
#
#   env/setup_env.sh [--source-version vA] <root> <corpus-src-for-source-version> [versions...]
#
# Layout produced:
#   <root>/<version>/lakefile.toml   requires mathlib@<version>; lean_libs Definitions/Theorems/Solutions
#   <root>/<version>/src  ->         corpus tree for that version (Definitions/, Theorems/, Solutions/)
#
# The source version's src points at the original corpus (e.g. formalpedia/envs/c5ea003 for v4.30.0,
# or envs/0df444a for v4.33.1); other versions get an empty <root>/corpus-<version> that the migrator fills.
# By default, the first version listed is treated as the source version.
# ELAN_HOME may be set per architecture when $HOME is shared across x86_64/aarch64.
set -euo pipefail
SRC_VERSION=""
if [ "${1:-}" = "--source-version" ]; then
  SRC_VERSION=${2:?--source-version requires a Lean tag}
  shift 2
fi
ROOT=${1:?root dir}; SRC_CORPUS=${2:?source corpus dir}; shift 2
VERSIONS=${*:-v4.33.1 v4.34.0}
if [ -z "$SRC_VERSION" ]; then
  read -r SRC_VERSION _ <<< "$VERSIONS"
fi
export ELAN_HOME=${ELAN_HOME:-$HOME/.elan}
export PATH=$ELAN_HOME/bin:$PATH

if ! command -v elan >/dev/null; then
  curl -sSfL https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh -o /tmp/elan-init.$$.sh
  sh /tmp/elan-init.$$.sh -y --no-modify-path --default-toolchain none
  rm -f /tmp/elan-init.$$.sh
fi

for v in $VERSIONS; do
  d=$ROOT/$v; mkdir -p "$d"
  if [ "$v" = "$SRC_VERSION" ]; then src=$SRC_CORPUS; else src=$ROOT/corpus-$v; mkdir -p "$src"/{Definitions,Theorems,Solutions}; fi
  ln -sfn "$(realpath -m "$src")" "$d/src"
  echo "leanprover/lean4:$v" > "$d/lean-toolchain"
  cat > "$d/lakefile.toml" <<TOML
name = "env"
defaultTargets = []

[[require]]
name = "mathlib"
git = "https://github.com/leanprover-community/mathlib4"
rev = "$v"

[[lean_lib]]
name = "Definitions"
srcDir = "src"
globs = ["Definitions.+"]

[[lean_lib]]
name = "Theorems"
srcDir = "src"
globs = ["Theorems.+"]

[[lean_lib]]
name = "Solutions"
srcDir = "src"
globs = ["Solutions.+"]
TOML
  elan toolchain install "leanprover/lean4:$v"
done

# Run sequentially: two concurrent `cache get` runs share ~/.cache/mathlib and can
# report success without unpacking into the second workspace.
for v in $VERSIONS; do
  # `lake update` already runs Mathlib's `cache get` in its post-update hook; fetch again only if that
  # left the oleans missing (`get!` re-downloads and re-unpacks all ~9k files, which takes a while).
  ( cd "$ROOT/$v" && lake update \
      && { test -f .lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean || lake exe cache get!; } )
  test -f "$ROOT/$v/.lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean" \
    || { echo "Mathlib oleans missing for $v" >&2; exit 1; }
done
echo "envs ready under $ROOT: $VERSIONS"
