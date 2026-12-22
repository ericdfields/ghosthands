#!/bin/bash
# guest-hygiene -- sweep restored desktop state in the Tart guest before a run.
#
# Fixes the 2026-12-21 failure where TextEdit reopened an autosaved unsaved
# document, so a "type hello" run appended to stale text and could never pass.
# Auto-detects the guest IP from tart when it is not passed in.
#
#   scripts/guest-hygiene.sh            # dry run: show the sweep
#   scripts/guest-hygiene.sh --apply    # sweep the guest
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

REPO="$(cd "$(dirname "$0")/.." && pwd)"
VM="${TART_VM:-mac-gui}"

# Prefer the VM's current IP; env overrides win.
if [ -z "${GH_GUEST_SSH_HOST:-}" ]; then
  IP="$(tart ip "$VM" 2>/dev/null || true)"
  [ -n "$IP" ] && export GH_GUEST_SSH_HOST="$IP"
fi

cd "$REPO"
exec python3 -m ghosthands.guest_hygiene "$@"
