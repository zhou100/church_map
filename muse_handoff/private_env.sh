#!/usr/bin/env bash
# Private-store paths (owner decision 2026-12-12): intake's private data lives on
# Google Drive, outside churchmap-handoff so Muse can never read it.
#
#   CHURCHMAP_DRIVE         the Muse handoff folder (status.csv, outbox/, returns/)
#   CHURCHMAP_PRIVATE_DIR   the private root: inputs, seeds/, registries/
#   CHURCHMAP_PRIVATE_DRIVE explicit alias for the private root (older configs)
#   CHURCHMAP_SEEDS_DIR     private dbt seeds (default: the repo seeds dir, whose
#                           private files are symlinks into $CHURCHMAP_PRIVATE_DIR/seeds)
#   CHURCHMAP_REGISTRY_DIR  status.csv, received.csv, dispatch_history.jsonl, manifests/
#
# Source this from intake scripts. The Mac worker uses the same two names:
# CHURCHMAP_DRIVE and CHURCHMAP_PRIVATE_DIR. Every path can be overridden.
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export CHURCHMAP_DRIVE="${CHURCHMAP_DRIVE:-/mnt/g/My Drive/churchmap-handoff}"

# Private root, in order: explicit CHURCHMAP_PRIVATE_DIR, CHURCHMAP_PRIVATE_DRIVE,
# Google Drive for desktop on macOS, then the handoff folder's sibling (WSL).
if [[ -z ${CHURCHMAP_PRIVATE_DIR:-} && -n ${CHURCHMAP_PRIVATE_DRIVE:-} ]]; then
    export CHURCHMAP_PRIVATE_DIR="$CHURCHMAP_PRIVATE_DRIVE"
fi
if [[ -z ${CHURCHMAP_PRIVATE_DIR:-} ]]; then
    for _d in "$HOME"/Library/CloudStorage/GoogleDrive-*/"My Drive"/churchmap-private; do
        if [[ -d $_d ]]; then
            export CHURCHMAP_PRIVATE_DIR="$_d"
            break
        fi
    done
    unset _d
fi
if [[ -z ${CHURCHMAP_PRIVATE_DIR:-} ]]; then
    CHURCHMAP_PRIVATE_DIR="$(dirname "$CHURCHMAP_DRIVE")/churchmap-private"
    export CHURCHMAP_PRIVATE_DIR
fi

export CHURCHMAP_SEEDS_DIR="${CHURCHMAP_SEEDS_DIR:-$REPO/analytics/dbt/seeds}"
export CHURCHMAP_REGISTRY_DIR="${CHURCHMAP_REGISTRY_DIR:-$CHURCHMAP_PRIVATE_DIR/registries}"
