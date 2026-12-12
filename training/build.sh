#!/usr/bin/env bash
# Clarified Artistic License, see game/COPYING.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p build/training
if [[ $# == 0 ]]; then
    # Use the exact object files that produced the public executable.
    bash scripts/build_chromium_rl.sh | tee build/training/native.log
    work=$(sed -n 's/^Build logs and intermediates retained: //p' build/training/native.log)
else
    work=$1  # Explicit work directory for a bridge-only rebuild.
fi
test -f "$work/src/Makefile"
make -C "$work/src" -f Makefile -f "$PWD/training/worker.mk" \
    ROOT="$PWD" training-worker
