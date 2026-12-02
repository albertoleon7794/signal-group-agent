#!/usr/bin/env bash
# Deploy this branch to the agent and its worker: scripts/deploy.ts (dry run unless --execute).
# Run it as the agent's user (phase A, the deploy) and as the read user, if any (phase B); --help explains every step.
# Needs bun on PATH. Pre-B9 installs only: once the persistent signal-worker.service exists (the B9 bootstrap),
# scripts/deploy.ts refuses phase A and points at ./worker-deploy, which deploys with a handover (B9.12).
set -euo pipefail
umask 002
command -v bun >/dev/null || { echo "error: bun is not on PATH for $(id -un); install bun for this user (or add it to PATH) and re-run" >&2; exit 127; }
exec bun "$(cd "$(dirname "$0")" && pwd -P)/scripts/deploy.ts" "$@"
