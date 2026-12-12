#!/usr/bin/env bash
# Private-store paths (owner decision 2026-12-12): intake's private data lives on
# Google Drive, outside churchmap-handoff so Muse can never read it.
#
#   CHURCHMAP_DRIVE         the Muse handoff folder (status.csv, outbox/, returns/)
#   CHURCHMAP_PRIVATE_DIR   the private root: inputs, seeds/, registries/
#   CHURCHMAP_SEEDS_DIR     private dbt seeds (default: the repo seeds dir, whose
#                           private files are symlinks into $CHURCHMAP_PRIVATE_DIR/seeds)
#   CHURCHMAP_REGISTRY_DIR  status.csv, received.csv, dispatch_history.jsonl, manifests/
#
# Source this from intake scripts. The Mac worker uses the same two names:
# CHURCHMAP_DRIVE and CHURCHMAP_PRIVATE_DIR. Every path can be overridden.
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DRIVE_HANDOFF="${CHURCHMAP_DRIVE:-/mnt/g/My Drive/churchmap-handoff}"
PRIVATE_DEFAULT="$(dirname "$DRIVE_HANDOFF")/churchmap-private"
PRIVATE_DIR="${CHURCHMAP_PRIVATE_DIR:-$PRIVATE_DEFAULT}"

export CHURCHMAP_DRIVE="$DRIVE_HANDOFF"
if [[ -d "$PRIVATE_DIR" ]]; then
    export CHURCHMAP_PRIVATE_DIR="$PRIVATE_DIR"
    export CHURCHMAP_SEEDS_DIR="${CHURCHMAP_SEEDS_DIR:-$REPO/analytics/dbt/seeds}"
    export CHURCHMAP_REGISTRY_DIR="${CHURCHMAP_REGISTRY_DIR:-$PRIVATE_DIR/registries}"
fi
