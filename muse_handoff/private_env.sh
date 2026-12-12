#!/usr/bin/env bash
# Private-store paths (owner decision 2026-12-12): intake's private data lives on
# Google Drive, outside churchmap-handoff so Muse can never read it.
#
#   CHURCHMAP_PRIVATE_DIR   the moved ~/churchmap-private inputs (123/, 133/, muse-pools/, ...)
#   CHURCHMAP_SEEDS_DIR     private dbt seeds (muse_results.csv, muse_candidates.csv, ...)
#   CHURCHMAP_REGISTRY_DIR  status.csv, received.csv, dispatch_history.jsonl, manifests/
#
# Source this from intake scripts. Set any of the three yourself to override. On the
# desktop the private seed files are symlinks from analytics/dbt/seeds/ into the Drive
# store, so the default seeds path stays the repo dir (where the tracked seeds also
# live). The Mac runner points CHURCHMAP_SEEDS_DIR at its own checkout's seeds dir.
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PRIVATE_DRIVE="${CHURCHMAP_PRIVATE_DRIVE:-/mnt/g/My Drive/churchmap-private}"

if [[ -d "$PRIVATE_DRIVE" ]]; then
    export CHURCHMAP_PRIVATE_DIR="${CHURCHMAP_PRIVATE_DIR:-$PRIVATE_DRIVE}"
    export CHURCHMAP_SEEDS_DIR="${CHURCHMAP_SEEDS_DIR:-$REPO/analytics/dbt/seeds}"
    export CHURCHMAP_REGISTRY_DIR="${CHURCHMAP_REGISTRY_DIR:-$PRIVATE_DRIVE/registries}"
fi
